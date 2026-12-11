"""Stub the OCR/extraction stack so API tests can run without it.

`app.api.v1.documents` imports the document-processing chain, which reaches
PaddleOCR -> cv2 -> paddlepaddle plus `unstructured` and PyMuPDF. That is
roughly a gigabyte of vision and ML dependencies, and none of it is touched by
the routing, auth, or serialization these tests exercise.

Installing it to test an auth dependency is the wrong trade. Stubbing the leaf
imports keeps the suite installable and fast, and it is honest about scope:
anything that actually calls extraction is covered by the container build, not
here.

Stubs are registered BEFORE any app import — conftest.py is imported first by
pytest, which is exactly why this lives here rather than in a fixture.
"""

import sys
import types


def _stub(name: str, **attrs) -> None:
    """Register a fake module, but never shadow a real installation."""
    if name in sys.modules:
        return
    try:
        __import__(name)
        return  # genuinely installed; leave it alone
    except ImportError:
        pass

    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    sys.modules[name] = module


class _Unavailable:
    """Any attribute access returns another _Unavailable; calling raises.

    A silent no-op would let a test appear to exercise extraction while
    exercising nothing. Raising means "this path is not covered here", loudly.
    """

    def __init__(self, *_args, **_kwargs):
        pass

    def __getattr__(self, _name):
        return _Unavailable()

    def __call__(self, *_args, **_kwargs):
        raise RuntimeError(
            "The extraction stack is stubbed in tests. Anything reaching real "
            "OCR or partitioning must be covered by an integration run, not here."
        )


_stub("cv2", imread=_Unavailable(), cvtColor=_Unavailable())
_stub("numpy", array=_Unavailable(), ndarray=_Unavailable)
_stub("fitz", open=_Unavailable(), Document=_Unavailable)
_stub("paddleocr", PaddleOCR=_Unavailable)

_stub("unstructured")
_stub("unstructured.partition")
_stub("unstructured.partition.auto", partition=_Unavailable())


# --- Rate-limit isolation (M-07) ---------------------------------------------
# slowapi keeps in-memory counters in one module-level Limiter shared by every
# test. /auth/login allows 5/minute per IP, and every TestClient request comes
# from the same "testclient" address -- so the sixth login anywhere in the run
# got 429 and an unrelated test failed depending on execution order. Each test
# starts with empty counters; tests that exercise a limit still hit it within
# their own body.
import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_rate_limits():
    from app.core.rate_limit import limiter

    limiter.reset()
    yield
    limiter.reset()


# --- Throwaway tenants (M-24, M-25) -----------------------------------------
# Three orgs with random slugs: two public (a, b) and one private (p), each
# with an admin; org a also has a student. One processed document with one
# chunk in each of a and b. Everything is deleted afterwards. Needs a real,
# migrated Postgres (DATABASE_URL).
import uuid  # noqa: E402
from types import SimpleNamespace  # noqa: E402


@pytest.fixture
def tenants():
    """Three throwaway orgs: two public (a, b), one private (p), each with an
    admin and org a with a student; one document in each of a and b."""
    from sqlalchemy import text

    from app.core.database import SessionLocal
    from app.core.security import create_access_token, hash_password
    from app.models.chunk import Chunk
    from app.models.document import Document, DocumentStatus
    from app.models.organization import Organization
    from app.models.user import User, UserRole

    db = SessionLocal()
    tag = uuid.uuid4().hex[:8]
    orgs = {
        "a": Organization(name="A", slug=f"a-{tag}", chat_visibility="public"),
        "b": Organization(name="B", slug=f"b-{tag}", chat_visibility="public"),
        "p": Organization(name="P", slug=f"p-{tag}", chat_visibility="authenticated"),
    }
    db.add_all(orgs.values())
    db.flush()
    tokens, docs = {}, {}
    for name, org in orgs.items():
        admin = User(org_id=org.id, email=f"admin-{org.slug}@example.test",
                     hashed_password=hash_password("x" * 12), role=UserRole.ADMIN)
        db.add(admin)
        db.flush()
        tokens[name] = create_access_token(user_id=admin.id, org_id=org.id, role=admin.role.value)
        if name in ("a", "b"):
            doc = Document(org_id=org.id, filename=f"{name}-{tag}.txt", mime_type="text/plain", size_bytes=1,
                           status=DocumentStatus.PROCESSED, storage_key=f"{org.id}/{uuid.uuid4()}.txt")
            db.add(doc)
            db.flush()
            db.add(Chunk(document_id=doc.id, org_id=org.id, page_number=1, chunk_index=0,
                         text=f"Hostel curfew policy for {name} zebracode{tag}."))
            docs[name] = doc.id
    student = User(org_id=orgs["a"].id, email=f"student-{tag}@example.test",
                   hashed_password=hash_password("x" * 12), role=UserRole.STUDENT)
    db.add(student)
    db.flush()
    tokens["student"] = create_access_token(user_id=student.id, org_id=orgs["a"].id, role=student.role.value)
    db.commit()
    ids = {k: o.id for k, o in orgs.items()}
    ctx = SimpleNamespace(ids=ids, tokens=tokens, docs=docs, tag=tag)
    try:
        yield ctx
    finally:
        params = {"ids": list(ids.values())}
        for table in ("audit_logs", "service_keys", "chunks", "documents", "users"):
            db.execute(text(f"DELETE FROM {table} WHERE org_id = ANY(:ids)"), params)
        db.execute(text("DELETE FROM organizations WHERE id = ANY(:ids)"), params)
        db.commit()
        db.close()
