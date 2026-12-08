"""M-10 / P1-4: delete and re-index documents through the API, safely.

Integration tier: real Postgres, Qdrant and S3 (moto). A throwaway org with
its own admin owns everything created here."""

import os
import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from qdrant_client.models import PointStruct

from app.core.database import SessionLocal
from app.core.security import hash_password
from app.infrastructure import storage, vector_store
from app.main import app
from app.models.audit_log import AuditLog
from app.models.chunk import Chunk
from app.models.document import Document, DocumentStatus
from app.models.ingestion_job import IngestionJob, IngestionJobStatus
from app.models.organization import Organization
from app.models.usage_log import UsageLog
from app.models.user import User, UserRole
from app.services import document_lifecycle

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("QDRANT_HOST") and not os.getenv("QDRANT_URL"),
                       reason="needs real Qdrant and object storage"),
]

client = TestClient(app)
VEC = [0.5, 0.5, 0.5, 0.5]


def _login(org_id: int, role: UserRole) -> str:
    email = f"{role.value}-{uuid.uuid4().hex[:8]}@example.edu"
    db = SessionLocal()
    db.add(User(org_id=org_id, email=email, hashed_password=hash_password("pass1234"), role=role))
    db.commit()
    db.close()
    r = client.post("/api/v1/auth/login", json={"org_id": org_id, "email": email, "password": "pass1234"})
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


@pytest.fixture
def org(monkeypatch):
    monkeypatch.setattr(vector_store, "get_embedding_provider", lambda: SimpleNamespace(dimension=4))
    db = SessionLocal()
    o = Organization(name="Lifecycle U", slug=f"life-{uuid.uuid4().hex[:8]}")
    db.add(o)
    db.commit()
    org_id = o.id
    db.close()
    vector_store._verified.discard(vector_store.collection_name(org_id))
    yield SimpleNamespace(id=org_id, token=_login(org_id, UserRole.ADMIN))

    db = SessionLocal()
    name = vector_store.collection_name(org_id)
    if vector_store.get_client().collection_exists(name):
        vector_store.get_client().delete_collection(name)
    vector_store._verified.discard(name)
    for model in (IngestionJob, UsageLog, Chunk, AuditLog):
        db.query(model).filter(model.org_id == org_id).delete(synchronize_session=False)
    db.query(Document).filter(Document.org_id == org_id).delete(synchronize_session=False)
    db.query(User).filter(User.org_id == org_id).delete(synchronize_session=False)
    db.query(Organization).filter(Organization.id == org_id).delete(synchronize_session=False)
    db.commit()
    db.close()


def _document(org_id: int, *, status=DocumentStatus.PROCESSED, with_file=True,
              job_status=IngestionJobStatus.COMPLETED) -> SimpleNamespace:
    """A fully indexed document: file, chunks, vectors, a job, a usage row."""
    db = SessionLocal()
    key = f"{org_id}/{uuid.uuid4()}.txt"
    if with_file:
        storage.put_object(key, b"hello", content_type="text/plain")
    doc = Document(org_id=org_id, filename="handbook.txt", mime_type="text/plain", size_bytes=5,
                   status=status, storage_key=key)
    db.add(doc)
    db.flush()
    chunks = [Chunk(document_id=doc.id, org_id=org_id, page_number=1, chunk_index=i, text=f"t{i}")
              for i in range(3)]
    db.add_all(chunks)
    db.add(IngestionJob(org_id=org_id, document_id=doc.id, status=job_status))
    db.add(UsageLog(org_id=org_id, document_id=doc.id, operation="ingestion.embed", model="m",
                    prompt_tokens=1, completion_tokens=0, total_tokens=1))
    db.commit()
    ids = [c.id for c in chunks]
    vector_store.ensure_collection(org_id)
    vector_store.get_client().upsert(vector_store.collection_name(org_id), wait=True, points=[
        PointStruct(id=i, vector=VEC, payload={"chunk_id": i}) for i in ids])
    out = SimpleNamespace(id=doc.id, key=key, chunk_ids=ids)
    db.close()
    return out


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _vectors(org_id: int) -> int:
    return vector_store.get_client().count(vector_store.collection_name(org_id), exact=True).count


# --- delete -------------------------------------------------------------------------

def test_delete_removes_everything_and_keeps_usage_history(org):
    doc = _document(org.id)
    r = client.delete(f"/api/v1/documents/{doc.id}", headers=_auth(org.token))
    assert r.status_code == 200, r.text
    assert r.json() == {"deleted": True, "document_id": doc.id, "chunks_deleted": 3,
                        "vectors_deleted": True, "file_deleted": True}

    db = SessionLocal()
    assert db.get(Document, doc.id) is None
    assert db.query(Chunk).filter(Chunk.document_id == doc.id).count() == 0
    assert db.query(IngestionJob).filter(IngestionJob.document_id == doc.id).count() == 0
    usage = db.query(UsageLog).filter(UsageLog.org_id == org.id).all()
    assert len(usage) == 1 and usage[0].document_id is None       # history kept, link dropped
    assert db.query(AuditLog).filter(AuditLog.org_id == org.id,
                                     AuditLog.action == "document.delete").count() == 1
    db.close()
    assert _vectors(org.id) == 0
    assert not storage.object_exists(doc.key)


def test_failed_vector_cleanup_still_removes_the_document_from_search(org, monkeypatch):
    """The commit is first, so a Qdrant outage leaves orphans -- which search
    ignores (M-09) and the reconcile script removes -- never a half-deleted
    document."""
    from app.services.retrieval_service import _only_live_chunks
    from app.services.vector_reconciliation import find_drift

    doc = _document(org.id)

    def boom(*a, **k):
        raise ConnectionError("qdrant down")

    monkeypatch.setattr(document_lifecycle, "delete_points", boom)
    r = client.delete(f"/api/v1/documents/{doc.id}", headers=_auth(org.token))
    assert r.status_code == 200
    assert r.json()["vectors_deleted"] is False

    db = SessionLocal()
    assert db.get(Document, doc.id) is None
    hits = [{"chunk_id": i, "document_id": doc.id, "page_number": 1, "text": "x", "score": 1.0}
            for i in doc.chunk_ids]
    assert _only_live_chunks(db, org.id, hits) == []
    assert find_drift(db, org.id).orphan_vector_ids == sorted(doc.chunk_ids)
    db.close()


def test_a_document_being_processed_is_not_deleted(org):
    doc = _document(org.id, job_status=IngestionJobStatus.PROCESSING)
    r = client.delete(f"/api/v1/documents/{doc.id}", headers=_auth(org.token))
    assert r.status_code == 409
    db = SessionLocal()
    assert db.get(Document, doc.id) is not None
    db.close()
    assert _vectors(org.id) == 3


def test_another_orgs_admin_gets_404_and_nothing_changes(org):
    doc = _document(org.id)
    other_admin = _login(1, UserRole.ADMIN)
    assert client.delete(f"/api/v1/documents/{doc.id}", headers=_auth(other_admin)).status_code == 404
    assert client.post(f"/api/v1/documents/{doc.id}/reindex", headers=_auth(other_admin)).status_code == 404
    assert _vectors(org.id) == 3


def test_non_admins_cannot_delete_or_reindex(org):
    doc = _document(org.id)
    student = _login(org.id, UserRole.STUDENT)
    assert client.delete(f"/api/v1/documents/{doc.id}", headers=_auth(student)).status_code == 403
    assert client.post(f"/api/v1/documents/{doc.id}/reindex", headers=_auth(student)).status_code == 403


# --- re-index / retry ------------------------------------------------------------------

def test_a_failed_document_can_be_retried(org):
    doc = _document(org.id, status=DocumentStatus.FAILED, job_status=IngestionJobStatus.FAILED)
    r = client.post(f"/api/v1/documents/{doc.id}/reindex", headers=_auth(org.token))
    assert r.status_code == 202, r.text
    assert r.json()["status"] == "pending"
    db = SessionLocal()
    pending = db.query(IngestionJob).filter(IngestionJob.document_id == doc.id,
                                            IngestionJob.status == IngestionJobStatus.PENDING).count()
    db.close()
    assert pending == 1
    # Old chunks keep serving until the new ones exist.
    assert _vectors(org.id) == 3

    again = client.post(f"/api/v1/documents/{doc.id}/reindex", headers=_auth(org.token))
    assert again.status_code == 409   # already queued: no duplicate job


def test_reindex_without_the_original_file_is_refused(org):
    doc = _document(org.id, with_file=False)
    r = client.post(f"/api/v1/documents/{doc.id}/reindex", headers=_auth(org.token))
    assert r.status_code == 409
    assert "upload it again" in r.json()["detail"]
