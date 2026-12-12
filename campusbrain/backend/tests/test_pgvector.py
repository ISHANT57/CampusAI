"""VECTOR_BACKEND=pgvector: the rules that Qdrant gets from its design (a
collection per org, a fixed vector size) and the table has to get from code.

Integration tier: a real Postgres with the pgvector extension."""

import os
import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.database import SessionLocal
from app.infrastructure import pgvector_store, vector_store
from app.infrastructure.vector_store import EmbeddingDimensionMismatch
from app.main import app
from app.models.chunk import Chunk
from app.models.document import Document, DocumentStatus
from app.models.organization import Organization
from app.services import vector_backfill
from tests.vector_backends import HAS_PGVECTOR


def test_ci_really_runs_these():
    """A skip is easy to miss: CI sets REQUIRE_PGVECTOR so it cannot."""
    if os.getenv("REQUIRE_PGVECTOR"):
        assert HAS_PGVECTOR


needs_pgvector = pytest.mark.skipif(not HAS_PGVECTOR, reason="needs Postgres with pgvector")


class Embedder:
    dimension = 4

    def __init__(self):
        self.calls: list[str] = []

    def embed(self, text):
        self.calls.append(text)
        return [1.0, 0.0, 0.0, float(len(text))]


@pytest.fixture
def embedder(monkeypatch):
    monkeypatch.setattr(settings, "vector_backend", "pgvector")
    fake = Embedder()
    monkeypatch.setattr(vector_store, "get_embedding_provider", lambda: fake)
    monkeypatch.setattr(vector_backfill, "get_embedding_provider", lambda: fake)
    return fake


@pytest.fixture
def make_org(embedder):
    made = []

    def build(texts=("alpha", "beta")):
        db = SessionLocal()
        org = Organization(name="PG U", slug=f"pg-{uuid.uuid4().hex[:8]}")
        db.add(org)
        db.flush()
        doc = Document(org_id=org.id, filename="d.txt", mime_type="text/plain", size_bytes=1,
                       status=DocumentStatus.PROCESSED, storage_key=f"{org.id}/d.txt")
        db.add(doc)
        db.flush()
        chunks = [Chunk(document_id=doc.id, org_id=org.id, page_number=1, chunk_index=i, text=t)
                  for i, t in enumerate(texts)]
        db.add_all(chunks)
        db.commit()
        out = SimpleNamespace(id=org.id, doc_id=doc.id, chunk_ids=[c.id for c in chunks])
        db.close()
        made.append(out.id)
        return out

    yield build
    db = SessionLocal()
    for org_id in made:
        vector_store.delete_collection(org_id)
        for model in (Chunk, Document):
            db.query(model).filter(model.org_id == org_id).delete()
        db.query(Organization).filter(Organization.id == org_id).delete()
    db.commit()
    db.close()


def _point(chunk_id, vector):
    return {"chunk_id": chunk_id, "vector": vector, "payload": {}}


@needs_pgvector
def test_search_ranks_by_cosine_and_reads_the_chunk_row(make_org):
    org = make_org(("near", "far"))
    near, far = org.chunk_ids
    vector_store.upsert(org.id, [_point(far, [0.0, 1.0, 0.0, 0.0]), _point(near, [1.0, 0.0, 0.0, 0.0])])

    assert vector_store.collection_ready_for_search(org.id)
    hits = vector_store.search(org.id, [1.0, 0.0, 0.0, 0.0], 5)
    assert [h["chunk_id"] for h in hits] == [near, far]
    assert hits[0]["score"] == pytest.approx(1.0) and hits[1]["score"] == pytest.approx(0.0)
    assert hits[0]["text"] == "near" and hits[0]["document_id"] == org.doc_id and hits[0]["page_number"] == 1


@needs_pgvector
def test_one_org_never_sees_another_orgs_chunks(make_org):
    a, b = make_org(), make_org()
    vector_store.upsert(a.id, [_point(c, [1.0, 0.0, 0.0, 0.0]) for c in a.chunk_ids])
    vector_store.upsert(b.id, [_point(b.chunk_ids[0], [1.0, 0.0, 0.0, 0.0])])
    assert {h["chunk_id"] for h in vector_store.search(b.id, [1.0, 0.0, 0.0, 0.0], 10)} == {b.chunk_ids[0]}

    # Even a row that claims org B but points at org A's chunk matches nothing.
    pgvector_store.upsert(b.id, [_point(a.chunk_ids[0], [1.0, 0.0, 0.0, 0.0])], 4)
    assert a.chunk_ids[0] not in {h["chunk_id"] for h in vector_store.search(b.id, [1.0, 0.0, 0.0, 0.0], 10)}


@needs_pgvector
def test_a_dimension_change_raises_and_deletes_nothing(make_org, embedder):
    org = make_org()
    vector_store.upsert(org.id, [_point(org.chunk_ids[0], [1.0, 0.0, 0.0, 0.0])])
    embedder.dimension = 8

    with pytest.raises(EmbeddingDimensionMismatch, match="chunk_vectors"):
        vector_store.collection_ready_for_search(org.id)
    with pytest.raises(EmbeddingDimensionMismatch):
        vector_store.ensure_collection(org.id)
    with pytest.raises(EmbeddingDimensionMismatch):
        vector_store.upsert(org.id, [_point(org.chunk_ids[1], [0.0] * 8)])
    assert vector_store.point_ids(org.id) == {org.chunk_ids[0]}

    # Only the explicit operator rebuild drops them.
    assert vector_store.recreate_collection(org.id) == 1
    assert vector_store.collection_ready_for_search(org.id) is False


@needs_pgvector
def test_upsert_replaces_and_a_wrong_length_is_refused(make_org):
    org = make_org()
    chunk = org.chunk_ids[0]
    vector_store.upsert(org.id, [_point(chunk, [1.0, 0.0, 0.0, 0.0])])
    vector_store.upsert(org.id, [_point(chunk, [0.0, 1.0, 0.0, 0.0])])
    assert vector_store.describe(org.id) == (4, 1)
    assert vector_store.search(org.id, [0.0, 1.0, 0.0, 0.0], 1)[0]["score"] == pytest.approx(1.0)
    with pytest.raises(ValueError, match="expected 4"):
        vector_store.upsert(org.id, [_point(org.chunk_ids[1], [1.0, 2.0])])


@needs_pgvector
def test_an_org_with_nothing_stored_is_empty_not_an_error(make_org):
    org = make_org()
    assert vector_store.collection_ready_for_search(org.id) is False
    assert vector_store.search(org.id, [1.0, 0.0, 0.0, 0.0], 5) == []
    vector_store.delete_points(org.id, org.chunk_ids)


@needs_pgvector
def test_backfill_embeds_only_what_is_missing(make_org, embedder):
    org = make_org(("one", "three", "seven"))
    vector_store.upsert(org.id, [_point(org.chunk_ids[0], [1.0, 0.0, 0.0, 0.0])])
    db = SessionLocal()
    try:
        assert vector_backfill.embed_missing(db, org.id) == 2
        assert sorted(embedder.calls) == ["seven", "three"]
        assert vector_store.point_ids(org.id) == set(org.chunk_ids)
        assert vector_backfill.embed_missing(db, org.id) == 0
        assert len(embedder.calls) == 2
    finally:
        db.close()


@needs_pgvector
def test_backfill_survives_an_embedding_failure(make_org, embedder, monkeypatch):
    org = make_org(("boom",))
    real = embedder.embed

    def flaky(text):
        if text == "boom":
            raise RuntimeError("quota")
        return real(text)

    monkeypatch.setattr(embedder, "embed", flaky)
    vector_backfill.backfill_all()  # logs, does not raise
    assert vector_store.point_ids(org.id) == set()


@needs_pgvector
def test_readiness_names_the_store_in_use(embedder):
    body = TestClient(app).get("/health/ready").json()
    assert body["checks"]["pgvector"] == "ok"
    assert "qdrant" not in body["checks"]


def test_readiness_fails_without_the_extension(monkeypatch):
    monkeypatch.setattr(settings, "vector_backend", "pgvector")

    def missing():
        raise RuntimeError("the pgvector extension is not available in this database")

    monkeypatch.setattr(pgvector_store, "ping", missing)
    r = TestClient(app).get("/health/ready")
    assert r.status_code == 503
    assert r.json()["checks"]["pgvector"] == "error: RuntimeError"
