"""Where an org's vectors live: Qdrant (default) or the application's own
Postgres with pgvector (VECTOR_BACKEND=pgvector, pgvector_store). Everything
outside this module goes through these functions, so the rules -- a read never
writes, a dimension change raises and never deletes -- hold for both."""

import logging

# pyrefly: ignore [missing-import]
from qdrant_client import QdrantClient
# pyrefly: ignore [missing-import]
from qdrant_client.models import Distance, PointIdsList, PointStruct, VectorParams
from sqlalchemy.orm import Session

from app.core.config import settings
from app.infrastructure import pgvector_store
from app.infrastructure.embeddings.provider import get_embedding_provider

logger = logging.getLogger("vector_store")

# Qdrant caps how much it will accept in one request; a long document can
# produce thousands of chunks, so deletes go out in batches.
_DELETE_BATCH = 1000
_SCROLL_BATCH = 1000

# Built on first use, so a pgvector deployment never constructs one.
_client: QdrantClient | None = None


def _pg() -> bool:
    return settings.vector_backend == "pgvector"


def get_client() -> QdrantClient:
    """The Qdrant client.

    qdrant_url set (Qdrant Cloud) takes priority over host/port (self-hosted,
    dev or the VPS path) -- verified against qdrant-client's own docs: Cloud
    connections are `QdrantClient(url=..., api_key=...)`, not host/port, and
    Cloud rejects requests with no api_key.
    """
    global _client
    if _client is None:
        if settings.qdrant_url:
            _client = QdrantClient(url=settings.qdrant_url, api_key=settings.qdrant_api_key or None)
        else:
            _client = QdrantClient(host=settings.qdrant_host, port=settings.qdrant_internal_port)
    return _client


def collection_name(org_id: int) -> str:
    # Per-organization collection = vector-level tenant isolation. One org's
    # search can never reach another's vectors because they live in separate
    # collections, not just behind a payload filter. (pgvector has one table
    # and filters by org_id: see pgvector_store.search.)
    return f"org_{org_id}"


def _create(name: str, dim: int) -> None:
    get_client().create_collection(
        collection_name=name,
        vectors_config=VectorParams(size=dim, distance=Distance.COSINE),
    )


class EmbeddingDimensionMismatch(RuntimeError):
    """The org's vectors were built at a different embedding size than the
    one configured now.

    This used to be "fixed" automatically by deleting and recreating the
    collection, and that ran on every search, so one changed EMBEDDING_DIM
    plus one anonymous chat request silently wiped an org's whole vector index
    (M-02 / P0-2). Deleting data is now never a side effect of reading or
    writing it: the mismatch is reported loudly, and rebuilding is an explicit
    operator action (`tools/ingest.py --recreate-collection`).
    """

    def __init__(self, org_id: int, existing_dim: int, configured_dim: int):
        self.org_id = org_id
        self.existing_dim = existing_dim
        self.configured_dim = configured_dim
        where = (f"Table {pgvector_store.TABLE!r} for org {org_id}" if _pg()
                 else f"Qdrant collection {collection_name(org_id)!r}")
        super().__init__(
            f"{where} stores {existing_dim}-d vectors but "
            f"the configured embedding produces {configured_dim}-d vectors. Nothing was deleted. "
            f"Either restore EMBEDDING_DIM={existing_dim}, or rebuild deliberately with "
            f"`python tools/ingest.py --recreate-collection --org-id {org_id} --yes`, then re-index."
        )


# Collections already confirmed to exist with the configured dimension. A
# collection's vector size cannot change in place, so once it is verified the
# check never needs repeating in this process. This takes two Qdrant round
# trips (exists + get_collection) off every search. The cache is cleared by
# the only two functions that can change the answer: delete and recreate.
_verified: set[str] = set()


def _refuse_other_dimension(org_id: int, name: str, existing_dim: int, dim: int) -> None:
    if existing_dim != dim:
        logger.error(
            "embedding dimension mismatch; refusing to touch the collection",
            extra={"event": {
                "event": "vector_dim_mismatch", "org_id": org_id, "collection": name,
                "existing_dim": existing_dim, "configured_dim": dim,
            }},
        )
        raise EmbeddingDimensionMismatch(org_id, existing_dim, dim)


def _verify_dimension(org_id: int, name: str, dim: int) -> None:
    existing_dim = get_client().get_collection(name).config.params.vectors.size
    _refuse_other_dimension(org_id, name, existing_dim, dim)
    _verified.add(name)


def _pg_has_vectors(org_id: int, db: Session | None = None) -> bool:
    """True if the org has vectors. Raises if they are another size. Not
    cached: unlike a collection, a table can be refilled at another size."""
    existing = pgvector_store.dimension(org_id, db=db)
    if existing is None:
        return False
    _refuse_other_dimension(org_id, pgvector_store.TABLE, existing, get_embedding_provider().dimension)
    return True


def ensure_collection(org_id: int) -> None:
    """Write path: create the org's collection if it is missing.

    If it exists with a different vector size, raise EmbeddingDimensionMismatch.
    Never delete. Qdrant would reject the upsert anyway, so raising here
    just turns a cryptic 400 into an actionable message.
    """
    if _pg():
        pgvector_store.ensure_schema()
        _pg_has_vectors(org_id)
        return
    name = collection_name(org_id)
    if name in _verified:
        return
    dim = get_embedding_provider().dimension

    if not get_client().collection_exists(name):
        _create(name, dim)
        _verified.add(name)
        return
    _verify_dimension(org_id, name, dim)


def collection_ready_for_search(org_id: int, db: Session | None = None) -> bool:
    """Read path: True if the org has a searchable collection, False if it has
    none yet (the org never uploaded, so the search is legitimately empty).

    Unlike ensure_collection this never creates anything. A read should not
    write, and an anonymous caller should not be able to create collections
    for every org slug it can name. A dimension mismatch raises, because
    returning [] would make every question look unanswerable, which is exactly
    the silent failure this replaced.
    """
    if _pg():
        return _pg_has_vectors(org_id, db=db)
    name = collection_name(org_id)
    if name in _verified:
        return True
    if not get_client().collection_exists(name):
        return False
    _verify_dimension(org_id, name, get_embedding_provider().dimension)
    return True


def recreate_collection(org_id: int) -> int:
    """DESTRUCTIVE, and deliberately the only path that can drop an org's
    vectors because of a dimension change. Called only from the operator CLI
    behind an explicit --yes. Returns how many points were dropped, so the
    operator sees what the rebuild cost."""
    name = collection_name(org_id)
    dropped = 0
    if _pg():
        pgvector_store.ensure_schema()
        dropped = pgvector_store.delete_org(org_id)
        dim = get_embedding_provider().dimension
    else:
        client = get_client()
        if client.collection_exists(name):
            dropped = client.count(collection_name=name, exact=True).count
            client.delete_collection(name)
        _verified.discard(name)
        dim = get_embedding_provider().dimension
        _create(name, dim)
        _verified.add(name)
    logger.warning(
        "collection recreated by operator",
        extra={"event": {
            "event": "vector_collection_recreated", "org_id": org_id,
            "collection": name, "dropped_points": dropped, "dim": dim,
        }},
    )
    return dropped


def delete_collection(org_id: int) -> None:
    if _pg():
        pgvector_store.delete_org(org_id)
        return
    name = collection_name(org_id)
    _verified.discard(name)
    client = get_client()
    if client.collection_exists(name):
        client.delete_collection(name)


def upsert(org_id: int, points: list[dict]) -> None:
    """points: [{"chunk_id": int, "vector": list[float], "payload": dict}, ...].
    The chunk id is the point id, so re-processing a document updates existing
    points rather than duplicating them."""
    ensure_collection(org_id)
    if _pg():
        # The payload is not stored: search reads it from `chunks`.
        pgvector_store.upsert(org_id, points, get_embedding_provider().dimension)
        return
    get_client().upsert(
        collection_name=collection_name(org_id),
        points=[PointStruct(id=p["chunk_id"], vector=p["vector"], payload=p["payload"]) for p in points],
    )


def delete_points(org_id: int, point_ids: list[int]) -> None:
    """Drop specific vectors by id (= chunk id).

    Deliberately by id rather than by a payload filter on document_id: Qdrant
    rejects filtering on a payload key that has no index
    ("Index required but not found for \"document_id\"") -- self-hosted is
    lenient about this, Qdrant Cloud is not. Deleting by id needs no index, and
    the caller always has the chunk rows in hand anyway.
    """
    if not point_ids:
        return
    if _pg():
        pgvector_store.delete(org_id, point_ids)
        return
    name = collection_name(org_id)
    client = get_client()
    if not client.collection_exists(name):
        return
    for i in range(0, len(point_ids), _DELETE_BATCH):
        client.delete(
            collection_name=name,
            points_selector=PointIdsList(points=point_ids[i : i + _DELETE_BATCH]),
        )


def search(org_id: int, vector: list[float], limit: int, db: Session | None = None) -> list[dict]:
    """The nearest vectors of this org: score (cosine similarity), chunk_id,
    document_id, page_number, text. Call collection_ready_for_search first."""
    if _pg():
        return pgvector_store.search(org_id, vector, limit, db=db)
    hits = get_client().search(
        collection_name=collection_name(org_id),
        query_vector=vector,
        limit=limit,
        with_payload=True,
    )
    return [
        {
            "score": hit.score,
            "chunk_id": hit.payload["chunk_id"],
            "document_id": hit.payload["document_id"],
            "page_number": hit.payload["page_number"],
            "text": hit.payload["text"],
        }
        for hit in hits
    ]


def point_ids(org_id: int) -> set[int]:
    """Ids of every stored vector of this org (reconciliation)."""
    if _pg():
        return pgvector_store.ids(org_id)
    name = collection_name(org_id)
    client = get_client()
    if not client.collection_exists(name):
        return set()
    found: set[int] = set()
    offset = None
    while True:
        points, offset = client.scroll(name, limit=_SCROLL_BATCH, offset=offset,
                                       with_payload=False, with_vectors=False)
        found.update(int(p.id) for p in points)
        if offset is None:
            return found


def describe(org_id: int) -> tuple[int | None, int]:
    """(stored vector size, or None if there is nothing yet; vector count)."""
    if _pg():
        return pgvector_store.dimension(org_id), len(pgvector_store.ids(org_id))
    name = collection_name(org_id)
    client = get_client()
    if not client.collection_exists(name):
        return None, 0
    return (client.get_collection(name).config.params.vectors.size,
            client.count(collection_name=name, exact=True).count)


def ping() -> None:
    """Raise unless the vector store is usable (readiness check)."""
    if _pg():
        pgvector_store.ping()
    else:
        get_client().get_collections()
