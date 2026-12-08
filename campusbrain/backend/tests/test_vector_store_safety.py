"""M-02 / P0-2: reading or writing vectors must never delete them.

Before M-02, `ensure_collection` deleted and recreated an org's collection
whenever its vector size differed from the configured EMBEDDING_DIM, and it
ran on every `semantic_search`. So one config change, followed by one
anonymous chat request, silently wiped the org's whole index, and every later
question was refused.

The fast tests use an in-memory fake of the four Qdrant client calls
vector_store makes. The integration test at the bottom runs the same scenario
against a real Qdrant.
"""

import os
from types import SimpleNamespace

import pytest

from app.infrastructure import vector_store
from app.infrastructure.vector_store import EmbeddingDimensionMismatch


class FakeQdrant:
    """Just enough of QdrantClient for vector_store, recording every call."""

    def __init__(self, collections: dict[str, int] | None = None, points: int = 0):
        self.collections = dict(collections or {})  # name -> vector size
        self.points = points
        self.calls: list[tuple] = []

    def collection_exists(self, name):
        self.calls.append(("exists", name))
        return name in self.collections

    def get_collection(self, name):
        self.calls.append(("get", name))
        size = self.collections[name]
        return SimpleNamespace(config=SimpleNamespace(params=SimpleNamespace(
            vectors=SimpleNamespace(size=size))))

    def create_collection(self, collection_name, vectors_config):
        self.calls.append(("create", collection_name, vectors_config.size))
        self.collections[collection_name] = vectors_config.size

    def delete_collection(self, name):
        self.calls.append(("delete", name))
        self.collections.pop(name, None)

    def count(self, collection_name, exact):
        return SimpleNamespace(count=self.points)

    def deletes(self):
        return [c for c in self.calls if c[0] == "delete"]


@pytest.fixture
def qdrant(monkeypatch):
    def install(collections=None, configured_dim=768, points=0):
        fake = FakeQdrant(collections, points)
        monkeypatch.setattr(vector_store, "_client", fake)
        monkeypatch.setattr(
            vector_store, "get_embedding_provider",
            lambda: SimpleNamespace(dimension=configured_dim),
        )
        vector_store._verified.clear()
        return fake

    yield install
    vector_store._verified.clear()


# --- the regression itself --------------------------------------------------

def test_dimension_mismatch_on_write_raises_and_deletes_nothing(qdrant):
    fake = qdrant({"org_1": 768}, configured_dim=3072)
    with pytest.raises(EmbeddingDimensionMismatch) as e:
        vector_store.ensure_collection(1)
    assert fake.deletes() == []
    assert fake.collections == {"org_1": 768}
    # The message has to tell an operator both ways out.
    assert "EMBEDDING_DIM=768" in str(e.value)
    assert "--recreate-collection" in str(e.value)


def test_dimension_mismatch_on_search_raises_and_deletes_nothing(qdrant):
    """The exact P0 path: an anonymous chat calls semantic_search."""
    fake = qdrant({"org_1": 768}, configured_dim=3072)
    with pytest.raises(EmbeddingDimensionMismatch):
        vector_store.collection_ready_for_search(1)
    assert fake.deletes() == []
    assert fake.collections == {"org_1": 768}


def test_semantic_search_does_not_delete_on_mismatch(qdrant, monkeypatch):
    from app.services import retrieval_service

    fake = qdrant({"org_1": 768}, configured_dim=3072)
    monkeypatch.setattr(retrieval_service, "_embed_query", lambda q: pytest.fail("must not embed"))
    with pytest.raises(EmbeddingDimensionMismatch):
        retrieval_service.semantic_search(1, "what is the fee?")
    assert fake.deletes() == []


def test_mismatch_is_logged_as_an_error(qdrant, caplog):
    qdrant({"org_7": 768}, configured_dim=1536)
    with caplog.at_level("ERROR", logger="vector_store"):
        with pytest.raises(EmbeddingDimensionMismatch):
            vector_store.ensure_collection(7)
    record = next(r for r in caplog.records if r.name == "vector_store")
    assert record.event["event"] == "vector_dim_mismatch"
    assert record.event["existing_dim"] == 768 and record.event["configured_dim"] == 1536


# --- the read path never writes ---------------------------------------------

def test_search_on_an_org_with_no_collection_creates_nothing(qdrant):
    """An anonymous caller must not be able to create a collection for every
    org slug it can name, and a read should not write at all."""
    fake = qdrant({}, configured_dim=768)
    assert vector_store.collection_ready_for_search(42) is False
    assert not any(c[0] == "create" for c in fake.calls)


def test_semantic_search_on_empty_org_returns_no_hits(qdrant, monkeypatch):
    from app.services import retrieval_service

    qdrant({}, configured_dim=768)
    monkeypatch.setattr(retrieval_service, "_embed_query", lambda q: pytest.fail("must not embed"))
    assert retrieval_service.semantic_search(42, "anything") == []


# --- normal behaviour is unchanged ------------------------------------------

def test_write_path_creates_a_missing_collection_at_the_configured_dim(qdrant):
    fake = qdrant({}, configured_dim=768)
    vector_store.ensure_collection(3)
    assert fake.collections == {"org_3": 768}


def test_matching_collection_is_verified_once_then_cached(qdrant):
    """Two Qdrant round trips used to be spent on every single search."""
    fake = qdrant({"org_1": 768}, configured_dim=768)
    for _ in range(5):
        assert vector_store.collection_ready_for_search(1) is True
        vector_store.ensure_collection(1)
    assert [c[0] for c in fake.calls] == ["exists", "get"]


def test_mismatch_is_never_cached_as_verified(qdrant):
    qdrant({"org_1": 768}, configured_dim=3072)
    for _ in range(2):
        with pytest.raises(EmbeddingDimensionMismatch):
            vector_store.collection_ready_for_search(1)
    assert "org_1" not in vector_store._verified


# --- the explicit, operator-only rebuild ------------------------------------

def test_recreate_collection_is_the_explicit_rebuild(qdrant):
    fake = qdrant({"org_1": 768}, configured_dim=3072, points=120)
    dropped = vector_store.recreate_collection(1)
    assert dropped == 120
    assert fake.collections == {"org_1": 3072}
    assert len(fake.deletes()) == 1
    # And the rebuilt collection is immediately usable without re-checking.
    assert vector_store.collection_ready_for_search(1) is True


def test_delete_collection_clears_the_verified_cache(qdrant):
    fake = qdrant({"org_1": 768}, configured_dim=768)
    assert vector_store.collection_ready_for_search(1) is True
    vector_store.delete_collection(1)
    assert vector_store.collection_ready_for_search(1) is False
    assert "org_1" not in fake.collections


def test_nothing_outside_vector_store_can_delete_a_collection():
    """Architectural guard: the only modules allowed to call Qdrant's
    delete_collection are vector_store itself (for recreate, delete) and the
    operator CLI. A new call site anywhere else is how P0-2 would come back."""
    from pathlib import Path

    backend = Path(__file__).resolve().parents[1]
    offenders = [
        str(p.relative_to(backend))
        for p in (backend / "app").rglob("*.py")
        if ".delete_collection(" in p.read_text(encoding="utf-8")
        and p.name != "vector_store.py"
        and p.name != "org_service.py"  # calls vector_store.delete_collection on org delete
    ]
    assert offenders == []


# --- the same scenario against real Qdrant ----------------------------------

@pytest.mark.integration
@pytest.mark.skipif(not os.getenv("QDRANT_HOST") and not os.getenv("QDRANT_URL"),
                    reason="needs a real Qdrant (set QDRANT_HOST or QDRANT_URL)")
def test_real_qdrant_keeps_vectors_after_a_dimension_change(monkeypatch):
    from qdrant_client.models import PointStruct

    client = vector_store.get_client()
    org_id = 990_001  # far from any real org
    name = vector_store.collection_name(org_id)
    vector_store._verified.discard(name)
    if client.collection_exists(name):
        client.delete_collection(name)

    try:
        monkeypatch.setattr(vector_store, "get_embedding_provider",
                            lambda: SimpleNamespace(dimension=4))
        vector_store.ensure_collection(org_id)
        client.upsert(name, points=[PointStruct(id=1, vector=[0.1, 0.2, 0.3, 0.4], payload={})])

        # Operator changes EMBEDDING_DIM; next request is a search.
        vector_store._verified.clear()
        monkeypatch.setattr(vector_store, "get_embedding_provider",
                            lambda: SimpleNamespace(dimension=8))
        with pytest.raises(EmbeddingDimensionMismatch):
            vector_store.collection_ready_for_search(org_id)
        with pytest.raises(EmbeddingDimensionMismatch):
            vector_store.ensure_collection(org_id)

        assert client.count(name, exact=True).count == 1
        assert client.get_collection(name).config.params.vectors.size == 4
    finally:
        vector_store._verified.discard(name)
        if client.collection_exists(name):
            client.delete_collection(name)
