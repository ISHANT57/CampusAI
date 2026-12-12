"""Report (and optionally repair) Postgres <-> Qdrant drift (M-09, P1-3).

    python scripts/reconcile_vectors.py            # every org: report only
    python scripts/reconcile_vectors.py --org 1    # one org: report only
    python scripts/reconcile_vectors.py --org 1 --delete-orphans --yes
    python scripts/reconcile_vectors.py --org 1 --embed-missing

Orphan vectors (a point with no chunk row) can be deleted here. Missing
vectors (a chunk with no point) are listed with their document ids; fix them
by re-indexing those documents (POST /api/v1/documents/{id}/reindex).

Exit code 0 when every org checked is consistent, 1 otherwise, so this can run
as a scheduled check.
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core.database import SessionLocal  # noqa: E402
from app.models.organization import Organization  # noqa: E402
from app.services.vector_backfill import embed_missing  # noqa: E402
from app.services.vector_reconciliation import delete_orphan_vectors, find_drift  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--org", type=int, help="one org id (default: all)")
    parser.add_argument("--embed-missing", action="store_true",
                    help="embed chunks that have no vector")
    parser.add_argument("--delete-orphans", action="store_true",
                        help="delete vectors that have no chunk row")
    parser.add_argument("--yes", action="store_true", help="apply (previews by default)")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        org_ids = [args.org] if args.org else [o.id for o in db.query(Organization).order_by(Organization.id)]
        all_ok = True
        for org_id in org_ids:
            r = find_drift(db, org_id)
            if args.embed_missing and r.missing_vector_chunk_ids:
                print(f"  embedded {embed_missing(db, org_id)} chunk(s) that had no vector")
                r = find_drift(db, org_id)
            print(f"org {org_id}: {r.chunk_count} chunks, {r.vector_count} vectors, "
                  f"{len(r.orphan_vector_ids)} orphan vectors, "
                  f"{len(r.missing_vector_chunk_ids)} chunks without a vector")
            if r.documents_to_reindex:
                print(f"  re-index documents: {r.documents_to_reindex}")
            if r.orphan_vector_ids and args.delete_orphans:
                if args.yes:
                    print(f"  deleted {delete_orphan_vectors(r)} orphan vectors")
                    r = find_drift(db, org_id)
                else:
                    print("  (preview) re-run with --yes to delete the orphan vectors")
            all_ok = all_ok and r.consistent
        return 0 if all_ok else 1
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
