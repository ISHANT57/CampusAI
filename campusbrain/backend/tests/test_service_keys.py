"""M-24: per-organization, scoped service keys.

Before M-24 one global SERVICE_API_KEY gave every machine caller every read
right on one org. These tests pin what replaces it: a key belongs to one org,
carries scopes, can be revoked, is stored only as a hash, and still obeys the
M-06 rule that a service key reads only public orgs.

Fast tier: key format and scope handling. Integration tier: real Postgres,
real endpoints, throwaway orgs with random slugs.
"""

import os
import uuid
from types import SimpleNamespace

import pytest

from app.core import service_keys
from app.core.dependencies import require_access

# --- fast tier ---------------------------------------------------------------


def test_a_generated_key_has_the_documented_format_and_only_its_hash_is_kept():
    raw, prefix, key_hash = service_keys.generate()
    assert raw.startswith(f"cbk_{prefix}_")
    assert service_keys._FORMAT.match(raw)
    assert key_hash == service_keys.hash_key(raw) and raw not in key_hash
    assert service_keys.generate()[0] != raw


def test_scopes_are_validated_and_normalised():
    assert service_keys.normalise_scopes(["documents:read", "search"]) == "search,documents:read"
    with pytest.raises(ValueError, match="unknown scope"):
        service_keys.normalise_scopes(["search", "documents:write"])
    with pytest.raises(ValueError, match="at least one"):
        service_keys.normalise_scopes([])


def test_a_route_cannot_ask_for_an_unknown_scope():
    with pytest.raises(ValueError):
        require_access("admin")


def test_malformed_keys_never_reach_the_database():
    class NoDB:
        def __getattr__(self, name):
            raise AssertionError("must not query")

    for raw in ("", None, "cbk_", "cbk_zzzzzzzz_" + "a" * 43, "cbk_1234abcd_short", "legacy-key"):
        assert service_keys.verify(NoDB(), raw) is None


# --- integration tier -------------------------------------------------------

needs_db = pytest.mark.skipif(
    not os.getenv("DATABASE_URL"), reason="needs a real, migrated Postgres (DATABASE_URL)"
)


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


@pytest.fixture
def client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.v1.documents import router as documents
    from app.api.v1.search import router as search
    from app.api.v1.service_keys import router as keys
    from app.core.rate_limit import limiter

    app = FastAPI()
    app.state.limiter = limiter
    for r in (keys, documents, search):
        app.include_router(r, prefix="/api/v1")
    limiter.reset()
    return TestClient(app)


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _create(client, tenants, org="a", scopes=("search", "documents:read")) -> dict:
    r = client.post("/api/v1/service-keys", json={"name": "campusagent", "scopes": list(scopes)},
                    headers=_bearer(tenants.tokens[org]))
    assert r.status_code == 201, r.text
    return r.json()


@pytest.mark.integration
@needs_db
def test_an_admin_creates_a_key_that_is_shown_once_and_stored_hashed(client, tenants):
    from app.core.database import SessionLocal
    from app.models.service_key import ServiceKey

    created = _create(client, tenants)
    assert created["key"].startswith("cbk_") and created["usable"] is True
    listed = client.get("/api/v1/service-keys", headers=_bearer(tenants.tokens["a"])).json()["keys"]
    assert [k["prefix"] for k in listed] == [created["prefix"]]
    assert "key" not in listed[0] and "key_hash" not in listed[0]
    db = SessionLocal()
    row = db.get(ServiceKey, created["id"])
    db.close()
    assert row.org_id == tenants.ids["a"] and created["key"] not in row.key_hash


@pytest.mark.integration
@needs_db
def test_only_admins_create_keys(client, tenants):
    r = client.post("/api/v1/service-keys", json={"name": "x", "scopes": ["search"]},
                    headers=_bearer(tenants.tokens["student"]))
    assert r.status_code == 403
    r = client.post("/api/v1/service-keys", json={"name": "x", "scopes": ["search", "upload"]},
                    headers=_bearer(tenants.tokens["a"]))
    assert r.status_code == 422


@pytest.mark.integration
@needs_db
def test_a_key_reads_only_its_own_org(client, tenants):
    key = {"X-API-Key": _create(client, tenants, "a")["key"]}
    listed = client.get("/api/v1/documents", headers=key).json()
    assert [d["id"] for d in listed["documents"]] == [tenants.docs["a"]]
    assert client.get(f"/api/v1/documents/{tenants.docs['b']}", headers=key).status_code == 404
    hits = client.post("/api/v1/search", headers=key,
                       json={"query": f"zebracode{tenants.tag}", "mode": "keyword", "top_k": 10}).json()
    assert {h["document_id"] for h in hits["hits"]} == {tenants.docs["a"]}


@pytest.mark.integration
@needs_db
def test_scopes_are_enforced(client, tenants):
    key = {"X-API-Key": _create(client, tenants, "a", scopes=["search"])["key"]}
    r = client.get("/api/v1/documents", headers=key)
    assert r.status_code == 403 and "documents:read" in r.json()["detail"]
    assert client.get(f"/api/v1/documents/{tenants.docs['a']}/text", headers=key).status_code == 403
    r = client.post("/api/v1/search", headers=key, json={"query": "curfew", "mode": "keyword"})
    assert r.status_code == 200


@pytest.mark.integration
@needs_db
def test_a_revoked_key_stops_working_at_once(client, tenants):
    created = _create(client, tenants)
    key = {"X-API-Key": created["key"]}
    assert client.get("/api/v1/documents", headers=key).status_code == 200
    r = client.delete(f"/api/v1/service-keys/{created['id']}", headers=_bearer(tenants.tokens["a"]))
    assert r.status_code == 200 and r.json()["revoked_at"]
    assert client.get("/api/v1/documents", headers=key).status_code == 401
    assert client.get("/api/v1/service-keys/me", headers=key).status_code == 401


@pytest.mark.integration
@needs_db
def test_an_admin_cannot_see_or_revoke_another_orgs_key(client, tenants):
    created = _create(client, tenants, "a")
    other = _bearer(tenants.tokens["b"])
    assert client.delete(f"/api/v1/service-keys/{created['id']}", headers=other).status_code == 404
    assert client.get("/api/v1/service-keys", headers=other).json()["keys"] == []
    assert client.get("/api/v1/documents", headers={"X-API-Key": created["key"]}).status_code == 200


@pytest.mark.integration
@needs_db
def test_a_tampered_secret_with_a_real_prefix_is_rejected(client, tenants):
    raw = _create(client, tenants)["key"]
    forged = raw[:-4] + ("AAAA" if not raw.endswith("AAAA") else "BBBB")
    assert client.get("/api/v1/documents", headers={"X-API-Key": forged}).status_code == 401


@pytest.mark.integration
@needs_db
def test_a_private_orgs_key_is_refused_as_before(client, tenants):
    """M-06 still holds: the agent serves anonymous users, so a key reads
    only an org whose chat is public. The admin is told at creation."""
    created = _create(client, tenants, "p")
    assert created["usable"] is False
    r = client.get("/api/v1/documents", headers={"X-API-Key": created["key"]})
    assert r.status_code == 403


@pytest.mark.integration
@needs_db
def test_me_tells_the_holder_which_org_and_scopes(client, tenants):
    created = _create(client, tenants, "a", scopes=["search"])
    me = client.get("/api/v1/service-keys/me", headers={"X-API-Key": created["key"]}).json()
    assert me["org_id"] == tenants.ids["a"] and me["org_slug"].startswith("a-")
    assert me["scopes"] == ["search"]
    assert client.get("/api/v1/service-keys/me", headers={"X-API-Key": "cbk_nope"}).status_code == 401


@pytest.mark.integration
@needs_db
def test_each_key_gets_its_own_rate_limit_bucket_and_a_forged_one_does_not(client, tenants):
    from app.core.rate_limit import rate_limit_key

    one, two = _create(client, tenants)["key"], _create(client, tenants)["key"]

    def bucket(raw):
        return rate_limit_key(SimpleNamespace(headers={"X-API-Key": raw}, client=SimpleNamespace(host="1.2.3.4")))

    assert bucket(one).startswith("service-key:") and bucket(one) != bucket(two)
    assert bucket(one[:-4] + "zzzz").startswith("ip:")


@pytest.mark.integration
@needs_db
def test_a_search_is_audited_with_the_key_that_made_it(client, tenants):
    import json

    from app.core.database import SessionLocal
    from app.models.audit_log import AuditLog

    created = _create(client, tenants)
    client.post("/api/v1/search", headers={"X-API-Key": created["key"]},
                json={"query": "curfew", "mode": "keyword"})
    db = SessionLocal()
    rows = db.query(AuditLog).filter(AuditLog.org_id == tenants.ids["a"],
                                     AuditLog.action == "search.query").all()
    actions = {r.action for r in db.query(AuditLog).filter(AuditLog.org_id == tenants.ids["a"])}
    db.close()
    assert [json.loads(r.detail)["service_key_id"] for r in rows] == [created["id"]]
    assert rows[0].user_id is None
    assert "service_key.create" in actions


@pytest.mark.integration
@needs_db
def test_a_per_org_key_cannot_read_platform_metrics(tenants):
    """/metrics holds every tenant's counters. Before this was written out,
    it took require_search_access directly, which also turned that
    function's `scope` argument into a query parameter the caller set."""
    from fastapi.testclient import TestClient

    from app.core.rate_limit import limiter
    from app.main import app

    limiter.reset()
    client = TestClient(app)
    created = client.post("/api/v1/service-keys", json={"name": "k", "scopes": ["search"]},
                          headers=_bearer(tenants.tokens["a"])).json()
    key = {"X-API-Key": created["key"]}
    assert client.get("/metrics", headers=key).status_code == 403
    assert client.get("/metrics?scope=search", headers=key).status_code == 403
    assert client.get("/metrics", headers=_bearer(tenants.tokens["a"])).status_code == 200
