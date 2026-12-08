"""M-09 / P1-3: Postgres is the source of truth for what search may return,
and drift between Postgres and Qdrant is found and repaired.

Integration tier: real Postgres and real Qdrant. Only the query embedding is
stubbed (a fixed vector, so no Gemini call)."""

import os
import uuid
from types import SimpleNamespace

import pytest

from app.core.database import SessionLocal
from app.infrastructure import vector_store
from app.models.chunk import Chunk
from app.models.document import Document, DocumentStatus
from app.models.organization import Organization
from app.services import retrieval_service
from app.services.vector_reconciliation import delete_orphan_vectors, find_drift

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("QDRANT_HOST") and not os.getenv("QDRANT_URL"),
                       reason="needs a real Qdrant (set QDRANT_HOST or QDRANT_URL)"),
]

DIM = 4
VEC = [0.5, 0.5, 0.5, 0.5]


@pytest.fixture
def world(monkeypatch):
    """A throwaway org with two real chunks, their vectors, and one ORPHAN
    vector (a point whose chunk row does not exist) carrying stale text."""
    monkeypatch.setattr(vector_store, "get_embedding_provider", lambda: SimpleNamespace(dimension=DIM))
    monkeypatch.setattr(retrieval_service, "_embed_query", lambda q: VEC)

    db = SessionLocal()
    org = Organization(name="Drift U", slug=f"drift-{uuid.uuid4().hex[:8]}")
    db.add(org)
    db.flush()
    doc = Document(org_id=org.id, filename="d.txt", mime_type="text/plain", size_bytes=1,
                   status=DocumentStatus.PROCESSED, storage_key=f"{org.id}/d.txt")
    db.add(doc)
    db.flush()
    chunks = [Chunk(document_id=doc.id, org_id=org.id, page_number=1, chunk_index=i,
                    text=f"live text {i}") for i in range(2)]
    db.add_all(chunks)
    db.commit()
    org_id, doc_id, chunk_ids = org.id, doc.id, [c.id for c in chunks]

    from qdrant_client.models import PointStruct

    vector_store._verified.discard(vector_store.collection_name(org_id))
    vector_store.ensure_collection(org_id)
    orphan_id = max(chunk_ids) + 100_000
    points = [PointStruct(id=cid, vector=VEC, payload={
                  "chunk_id": cid, "document_id": doc_id, "page_number": 1,
                  "text": "STALE PAYLOAD TEXT"}) for cid in chunk_ids]
    points.append(PointStruct(id=orphan_id, vector=VEC, payload={
        "chunk_id": orphan_id, "document_id": doc_id, "page_number": 1,
        "text": "text of a deleted chunk"}))
    vector_store.get_client().upsert(vector_store.collection_name(org_id), points=points, wait=True)

    yield SimpleNamespace(db=db, org_id=org_id, doc_id=doc_id, chunk_ids=chunk_ids, orphan_id=orphan_id)

    name = vector_store.collection_name(org_id)
    if vector_store.get_client().collection_exists(name):
        vector_store.get_client().delete_collection(name)
    vector_store._verified.discard(name)
    db.rollback()
    db.query(Chunk).filter(Chunk.org_id == org_id).delete()
    db.query(Document).filter(Document.org_id == org_id).delete()
    db.query(Organization).filter(Organization.id == org_id).delete()
    db.commit()
    db.close()


def test_search_never_returns_an_orphan_vector(world):
    hits = retrieval_service.semantic_search(world.org_id, "q", top_k=5, db=world.db)
    assert sorted(h["chunk_id"] for h in hits) == sorted(world.chunk_ids)


def test_search_serves_postgres_text_not_the_payload(world):
    hits = retrieval_service.semantic_search(world.org_id, "q", top_k=5, db=world.db)
    assert {h["text"] for h in hits} == {"live text 0", "live text 1"}


def test_without_db_the_raw_index_is_visible(world):
    """What callers got before M-09 -- kept only to show the difference."""
    hits = retrieval_service.semantic_search(world.org_id, "q", top_k=5)
    assert world.orphan_id in {h["chunk_id"] for h in hits}


def test_drift_is_reported_and_orphans_repaired(world):
    # A chunk whose vector is missing too.
    lonely = Chunk(document_id=world.doc_id, org_id=world.org_id, page_number=2,
                   chunk_index=0, text="never embedded")
    world.db.add(lonely)
    world.db.commit()

    report = find_drift(world.db, world.org_id)
    assert report.orphan_vector_ids == [world.orphan_id]
    assert report.missing_vector_chunk_ids == [lonely.id]
    assert report.documents_to_reindex == [world.doc_id]
    assert not report.consistent

    assert delete_orphan_vectors(report) == 1
    after = find_drift(world.db, world.org_id)
    assert after.orphan_vector_ids == []
    assert after.vector_count == len(world.chunk_ids)        # live vectors untouched
    assert after.missing_vector_chunk_ids == [lonely.id]     # reported, not "fixed" by deleting


def test_an_org_with_no_chunks_and_no_collection_is_consistent():
    db = SessionLocal()
    report = find_drift(db, 987_654_321)
    db.close()
    assert report.vector_count == 0 and report.consistent
