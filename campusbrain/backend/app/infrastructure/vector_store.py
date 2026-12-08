import logging

# pyrefly: ignore [missing-import]
from qdrant_client import QdrantClient
# pyrefly: ignore [missing-import]
from qdrant_client.models import Distance, VectorParams

from app.core.config import settings
from app.infrastructure.embeddings.provider import get_embedding_provider

# qdrant_url set (Qdrant Cloud) takes priority over host/port (self-hosted,
# dev or the VPS path) — verified against qdrant-client's own docs: Cloud
# connections are `QdrantClient(url=..., api_key=...)`, not host/port, and
# Cloud rejects requests with no api_key.
if settings.qdrant_url:
    _client = QdrantClient(url=settings.qdrant_url, api_key=settings.qdrant_api_key or None)
else:
    _client = QdrantClient(host=settings.qdrant_host, port=settings.qdrant_internal_port)


logger = logging.getLogger("vector_store")


def collection_name(org_id: int) -> str:
    # Per-organization collection = vector-level tenant isolation. One org's
    # search can never reach another's vectors because they live in separate
    # collections, not just behind a payload filter.
    return f"org_{org_id}"


def _create(name: str, dim: int) -> None:
    _client.create_collection(
        collection_name=name,
        vectors_config=VectorParams(size=dim, distance=Distance.COSINE),
    )


class EmbeddingDimensionMismatch(RuntimeError):
    """The org's collection was built for a different embedding size than the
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
        super().__init__(
            f"Qdrant collection {collection_name(org_id)!r} stores {existing_dim}-d vectors but "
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


def _verify_dimension(org_id: int, name: str, dim: int) -> None:
    existing_dim = _client.get_collection(name).config.params.vectors.size
    if existing_dim != dim:
        logger.error(
            "embedding dimension mismatch; refusing to touch the collection",
            extra={"event": {
                "event": "vector_dim_mismatch", "org_id": org_id, "collection": name,
                "existing_dim": existing_dim, "configured_dim": dim,
            }},
        )
        raise EmbeddingDimensionMismatch(org_id, existing_dim, dim)
    _verified.add(name)


def ensure_collection(org_id: int) -> None:
    """Write path: create the org's collection if it is missing.

    If it exists with a different vector size, raise EmbeddingDimensionMismatch.
    Never delete. Qdrant would reject the upsert anyway, so raising here
    just turns a cryptic 400 into an actionable message.
    """
    name = collection_name(org_id)
    if name in _verified:
        return
    dim = get_embedding_provider().dimension

    if not _client.collection_exists(name):
        _create(name, dim)
        _verified.add(name)
        return
    _verify_dimension(org_id, name, dim)


def collection_ready_for_search(org_id: int) -> bool:
    """Read path: True if the org has a searchable collection, False if it has
    none yet (the org never uploaded, so the search is legitimately empty).

    Unlike ensure_collection this never creates anything. A read should not
    write, and an anonymous caller should not be able to create collections
    for every org slug it can name. A dimension mismatch raises, because
    returning [] would make every question look unanswerable, which is exactly
    the silent failure this replaced.
    """
    name = collection_name(org_id)
    if name in _verified:
        return True
    if not _client.collection_exists(name):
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
    if _client.collection_exists(name):
        dropped = _client.count(collection_name=name, exact=True).count
        _client.delete_collection(name)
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
    name = collection_name(org_id)
    _verified.discard(name)
    if _client.collection_exists(name):
        _client.delete_collection(name)


def get_client() -> QdrantClient:
    return _client
