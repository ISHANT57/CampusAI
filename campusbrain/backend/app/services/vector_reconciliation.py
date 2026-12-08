"""Find and repair drift between Postgres `chunks` and the Qdrant collection.

P1-3. The two stores are written separately (no distributed transaction), so
they can disagree:

  orphan vectors   a point in Qdrant whose chunk row is gone -- an upsert that
                   outlived a failed Postgres commit, or a delete that stopped
                   half way. Search already ignores them (retrieval_service.
                   _only_live_chunks); this removes them so they stop taking
                   result slots and storage.
  missing vectors  a chunk row with no point -- its document can never be
                   found by semantic search. Fixed by re-processing the
                   document (POST /documents/{id}/reindex), not here: the
                   vector has to be re-embedded from the text.

Postgres is the source of truth in both directions. Point id == chunk id
(vector_repository.upsert_chunks), which is what makes the comparison exact.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import text as sql_text
from sqlalchemy.orm import Session

from app.infrastructure import vector_store
from app.repositories.vector_repository import delete_points

_SCROLL_BATCH = 1000


@dataclass
class DriftReport:
    org_id: int
    chunk_count: int
    vector_count: int
    orphan_vector_ids: list[int] = field(default_factory=list)
    missing_vector_chunk_ids: list[int] = field(default_factory=list)
    # Documents owning the missing vectors: what to re-index.
    documents_to_reindex: list[int] = field(default_factory=list)

    @property
    def consistent(self) -> bool:
        return not self.orphan_vector_ids and not self.missing_vector_chunk_ids


def _vector_ids(org_id: int) -> set[int]:
    name = vector_store.collection_name(org_id)
    client = vector_store.get_client()
    if not client.collection_exists(name):
        return set()
    ids: set[int] = set()
    offset = None
    while True:
        points, offset = client.scroll(name, limit=_SCROLL_BATCH, offset=offset,
                                       with_payload=False, with_vectors=False)
        ids.update(int(p.id) for p in points)
        if offset is None:
            return ids


def find_drift(db: Session, org_id: int) -> DriftReport:
    rows = db.execute(sql_text("SELECT id, document_id FROM chunks WHERE org_id = :o"),
                      {"o": org_id}).all()
    chunk_doc = {int(r[0]): int(r[1]) for r in rows}
    vectors = _vector_ids(org_id)
    missing = sorted(set(chunk_doc) - vectors)
    return DriftReport(
        org_id=org_id,
        chunk_count=len(chunk_doc),
        vector_count=len(vectors),
        orphan_vector_ids=sorted(vectors - set(chunk_doc)),
        missing_vector_chunk_ids=missing,
        documents_to_reindex=sorted({chunk_doc[c] for c in missing}),
    )


def delete_orphan_vectors(report: DriftReport) -> int:
    """Delete the orphans in `report`. Only ever points with no chunk row."""
    delete_points(report.org_id, report.orphan_vector_ids)
    return len(report.orphan_vector_ids)
