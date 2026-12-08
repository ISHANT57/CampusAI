"""Copy CampusBrain's vector collections (org_*) from one Qdrant to another.

Used once, to seed the new campusai-* stack from the current production
cluster without re-embedding (re-embedding costs Gemini quota and would need
the original files re-processed). The SOURCE is only read.

    # preview: lists collections, point counts and vector sizes, writes nothing
    python scripts/deploy/copy_qdrant.py --src-url $SRC_URL --src-key $SRC_KEY \
                                         --dst-url $DST_URL --dst-key $DST_KEY
    # copy
    python ... --yes

Safety:
  - default is a dry run
  - refuses to write into a destination collection that already has points
    (no merge, no overwrite: delete it deliberately first if you mean to)
  - after copying, verifies the destination count equals the source count

Point ids and payloads are copied as-is: CampusBrain's payload references
Postgres chunk ids, so the Postgres copy (pg_dump/pg_restore) must come from
the same moment as this copy. See docs/deploy/RUNBOOK.md.

Needs: pip install qdrant-client
"""

from __future__ import annotations

import argparse
import sys

from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams

BATCH = 256


def _client(url: str, key: str | None) -> QdrantClient:
    return QdrantClient(url=url, api_key=key or None, timeout=60)


def _vector_params(client: QdrantClient, name: str) -> VectorParams:
    vectors = client.get_collection(name).config.params.vectors
    if not isinstance(vectors, VectorParams):
        sys.exit(f"{name}: named or multiple vectors are not supported by this script")
    return vectors


def copy_collection(src: QdrantClient, dst: QdrantClient, name: str) -> int:
    params = _vector_params(src, name)
    if dst.collection_exists(name):
        existing = dst.count(name, exact=True).count
        if existing:
            sys.exit(f"{name}: destination already has {existing} points; refusing to write. "
                     "Delete it deliberately first if a fresh copy is intended.")
    else:
        dst.create_collection(name, vectors_config=VectorParams(
            size=params.size, distance=params.distance or Distance.COSINE))

    copied, offset = 0, None
    while True:
        points, offset = src.scroll(name, limit=BATCH, offset=offset,
                                    with_payload=True, with_vectors=True)
        if points:
            dst.upsert(name, points=[PointStruct(id=p.id, vector=p.vector, payload=p.payload)
                                     for p in points], wait=True)
            copied += len(points)
        if offset is None:
            break
    return copied


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--src-url", required=True)
    ap.add_argument("--src-key", default="")
    ap.add_argument("--dst-url", required=True)
    ap.add_argument("--dst-key", default="")
    ap.add_argument("--prefix", default="org_", help="collections to copy (default org_)")
    ap.add_argument("--yes", action="store_true", help="actually copy (default: preview)")
    args = ap.parse_args()

    if args.src_url.rstrip("/") == args.dst_url.rstrip("/"):
        sys.exit("source and destination are the same cluster")

    src, dst = _client(args.src_url, args.src_key), _client(args.dst_url, args.dst_key)
    names = sorted(c.name for c in src.get_collections().collections if c.name.startswith(args.prefix))
    if not names:
        sys.exit(f"no collections starting with {args.prefix!r} in the source")

    for name in names:
        params = _vector_params(src, name)
        count = src.count(name, exact=True).count
        print(f"{name}: {count} points, dim {params.size}, {params.distance}")

    if not args.yes:
        print("\nPreview only. Re-run with --yes to copy.")
        return

    for name in names:
        expected = src.count(name, exact=True).count
        copied = copy_collection(src, dst, name)
        actual = dst.count(name, exact=True).count
        status = "OK" if actual == expected == copied else "MISMATCH"
        print(f"{name}: copied {copied}, destination has {actual}, source {expected}: {status}")
        if status != "OK":
            sys.exit(1)


if __name__ == "__main__":
    main()
