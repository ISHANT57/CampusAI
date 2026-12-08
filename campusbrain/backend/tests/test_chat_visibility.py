"""M-06 / P0-6: per-organization chat visibility.

Before M-06 every org's corpus could be answered by any anonymous caller who
could name its slug, and there was no way to make a knowledge base private.

Fast tier: the authorization decision (_chat_org_id) against stubs.
Integration tier: the real endpoints, migration defaults and the service key,
against a real Postgres. The integration tests create their OWN orgs and users
with random slugs and delete them afterwards, so they never touch org 1.
"""

import os
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.v1 import chat as chat_module
from app.api.v1.chat import _chat_org_id
from app.core import dependencies


class StubQuery:
    def __init__(self, org):
        self.org = org

    def filter(self, *_):
        return self

    def first(self):
        return self.org


class StubDB:
    def __init__(self, org):
        self.org = org

    def query(self, *_):
        return StubQuery(self.org)


def _org(org_id=5, visibility="public"):
    return SimpleNamespace(id=org_id, slug="acme", chat_visibility=visibility)


@pytest.fixture
def signed_in_as(monkeypatch):
    """Make get_current_user return a user of the given org (or raise 401)."""

    def install(org_id: int | None):
        def fake_get_current_user(credentials, db):
            if org_id is None:
                raise HTTPException(status_code=401, detail="Invalid or expired token")
            return SimpleNamespace(id=1, org_id=org_id)

        monkeypatch.setattr(dependencies, "get_current_user", fake_get_current_user)

    return install


TOKEN = SimpleNamespace(credentials="tok")


# --- fast tier: the decision ------------------------------------------------

def test_public_org_is_open_to_anonymous_callers():
    assert _chat_org_id(StubDB(_org(visibility="public")), "acme", None) == 5


def test_private_org_is_404_for_anonymous_callers():
    with pytest.raises(HTTPException) as e:
        _chat_org_id(StubDB(_org(visibility="authenticated")), "acme", None)
    assert e.value.status_code == 404


def test_private_org_and_unknown_org_are_indistinguishable():
    """A 401/403 for private orgs would confirm the org exists, which turns
    the endpoint into a tenant-enumeration oracle."""
    with pytest.raises(HTTPException) as private:
        _chat_org_id(StubDB(_org(visibility="authenticated")), "acme", None)
    with pytest.raises(HTTPException) as unknown:
        _chat_org_id(StubDB(None), "acme", None)
    assert (private.value.status_code, private.value.detail) == (
        unknown.value.status_code, unknown.value.detail
    )


def test_private_org_is_404_for_a_user_of_another_org(signed_in_as):
    signed_in_as(99)
    with pytest.raises(HTTPException) as e:
        _chat_org_id(StubDB(_org(org_id=5, visibility="authenticated")), "acme", TOKEN)
    assert e.value.status_code == 404


def test_private_org_is_open_to_its_own_users(signed_in_as):
    signed_in_as(5)
    assert _chat_org_id(StubDB(_org(org_id=5, visibility="authenticated")), "acme", TOKEN) == 5


def test_an_invalid_token_is_401_not_silently_anonymous(signed_in_as):
    signed_in_as(None)
    with pytest.raises(HTTPException) as e:
        _chat_org_id(StubDB(_org(visibility="authenticated")), "acme", TOKEN)
    assert e.value.status_code == 401


def test_every_chat_route_goes_through_the_authorization_check():
    """Architectural guard: no chat endpoint may resolve an org with the
    authorization-free _org_id. That is how a new route would reopen P0-6."""
    import inspect

    for name in ("chat", "chat_stream", "chat_stream_for_org", "chat_for_org"):
        src = inspect.getsource(getattr(chat_module, name))
        assert "_chat_org_id(" in src, name
        assert "_org_id(db" not in src.replace("_chat_org_id(db", ""), name


# --- integration tier: real Postgres, real endpoints ------------------------

needs_db = pytest.mark.skipif(
    not os.getenv("DATABASE_URL"), reason="needs a real, migrated Postgres (DATABASE_URL)"
)


@pytest.fixture
def real_orgs():
    """Two throwaway orgs (one public, one private), each with a user."""
    from sqlalchemy import text

    from app.core.database import SessionLocal
    from app.core.security import create_access_token, hash_password
    from app.models.organization import Organization
    from app.models.user import User, UserRole

    db = SessionLocal()
    tag = uuid.uuid4().hex[:8]
    public = Organization(name="Public U", slug=f"pub-{tag}", chat_visibility="public")
    private = Organization(name="Private U", slug=f"priv-{tag}", chat_visibility="authenticated")
    db.add_all([public, private])
    db.flush()
    users = {}
    for org in (public, private):
        u = User(org_id=org.id, email=f"{org.slug}@example.test",
                 hashed_password=hash_password("x" * 12), role=UserRole.STUDENT)
        db.add(u)
        db.flush()
        users[org.slug] = create_access_token(user_id=u.id, org_id=org.id, role=u.role.value)
    db.commit()
    ctx = SimpleNamespace(public=public.slug, private=private.slug, tokens=users,
                          public_id=public.id, private_id=private.id)
    try:
        yield ctx
    finally:
        db.execute(text("DELETE FROM users WHERE org_id IN (:a, :b)"),
                   {"a": public.id, "b": private.id})
        db.execute(text("DELETE FROM organizations WHERE id IN (:a, :b)"),
                   {"a": public.id, "b": private.id})
        db.commit()
        db.close()


@pytest.fixture
def client(monkeypatch):
    """TestClient with the LLM path stubbed: these tests are about who may
    ask, not about the answer."""
    from fastapi.testclient import TestClient

    from app.core.rate_limit import limiter
    from app.main import app

    monkeypatch.setattr(chat_module, "answer_question",
                        lambda db, org_id, q, **kw: {"answer": f"org={org_id}", "citations": []})
    limiter.reset()
    return TestClient(app)


@pytest.mark.integration
@needs_db
def test_endpoint_public_org_answers_anonymously(client, real_orgs):
    r = client.post(f"/api/v1/chat/{real_orgs.public}", json={"question": "hi"})
    assert r.status_code == 200, r.text
    assert r.json()["answer"] == f"org={real_orgs.public_id}"


@pytest.mark.integration
@needs_db
def test_endpoint_private_org_hides_from_anonymous_and_other_orgs(client, real_orgs):
    anon = client.post(f"/api/v1/chat/{real_orgs.private}", json={"question": "hi"})
    other = client.post(f"/api/v1/chat/{real_orgs.private}", json={"question": "hi"},
                        headers={"Authorization": f"Bearer {real_orgs.tokens[real_orgs.public]}"})
    stream = client.post(f"/api/v1/chat/stream/{real_orgs.private}", json={"question": "hi"})
    assert anon.status_code == other.status_code == stream.status_code == 404


@pytest.mark.integration
@needs_db
def test_endpoint_private_org_answers_its_own_users(client, real_orgs):
    r = client.post(f"/api/v1/chat/{real_orgs.private}", json={"question": "hi"},
                    headers={"Authorization": f"Bearer {real_orgs.tokens[real_orgs.private]}"})
    assert r.status_code == 200, r.text
    assert r.json()["answer"] == f"org={real_orgs.private_id}"


@pytest.mark.integration
@needs_db
def test_service_key_reads_public_org_but_not_private(client, real_orgs, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "service_api_key", "svc-test-key-" + uuid.uuid4().hex)
    headers = {"X-API-Key": settings.service_api_key}

    monkeypatch.setattr(settings, "service_api_key_org_id", real_orgs.private_id)
    assert client.get("/api/v1/documents", headers=headers).status_code == 403

    monkeypatch.setattr(settings, "service_api_key_org_id", real_orgs.public_id)
    assert client.get("/api/v1/documents", headers=headers).status_code == 200


@needs_db  # Postgres only (no app.main / S3), so it also runs in the CI fast tier
def test_migration_defaults_new_orgs_to_private():
    """Existing orgs were backfilled to 'public'; anything inserted afterwards
    without an explicit choice must be private."""
    from sqlalchemy import text

    from app.core.database import SessionLocal

    db = SessionLocal()
    slug = f"raw-{uuid.uuid4().hex[:8]}"
    try:
        # The seed org (created by an earlier migration) existed before
        # 6c2adbe47a0e, so it was backfilled to public: nothing live broke.
        seeded = db.execute(text("SELECT chat_visibility FROM organizations WHERE id = 1")).scalar()
        if seeded is not None:
            assert seeded == "public"
        db.execute(text("INSERT INTO organizations (name, slug) VALUES ('Raw', :s)"), {"s": slug})
        got = db.execute(text("SELECT chat_visibility FROM organizations WHERE slug = :s"),
                         {"s": slug}).scalar_one()
        assert got == "authenticated"
        with pytest.raises(Exception):
            db.execute(text("UPDATE organizations SET chat_visibility = 'everyone' WHERE slug = :s"),
                       {"s": slug})
        db.rollback()
    finally:
        db.execute(text("DELETE FROM organizations WHERE slug = :s"), {"s": slug})
        db.commit()
        db.close()
