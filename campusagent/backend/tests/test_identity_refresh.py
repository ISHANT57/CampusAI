"""P1-8: an expired or rotated identity token is refused, not silently replaced,
and GET /identity refreshes a token before it can expire.

Before: a stale X-Identity token minted a NEW identity on every request, and
the new token only went out as a (usually blocked) cookie. The frontend kept
sending the stale one, so a run created in one request was a 404 in the next.
"""

import time

import pytest
from fastapi.testclient import TestClient

from app.core import identity as ident
from app.main import app


@pytest.fixture(autouse=True)
def _reset_limiter():
    from app.core.rate_limit import limiter
    limiter.reset()
    yield
    limiter.reset()


@pytest.fixture
def fake_resolution(monkeypatch):
    from app.core.budget import RunBudget
    from app.llm.manager import Mode, ResolvedProvider

    class FakeProvider:
        name, model = "fake", "fake-1"

    resolved = ResolvedProvider(
        provider=FakeProvider(), mode=Mode.BYOK,
        budget=RunBudget(max_steps=4, max_wall_clock_seconds=10),
        label="Fake", provider_name="fake", model="fake-1",
    )
    monkeypatch.setattr("app.api.v1.runs.resolve", lambda ctx, **kw: resolved)
    monkeypatch.setattr("app.api.v1.runs._execute_in_background", lambda *a, **k: None)
    return resolved


def _token_issued(seconds_ago: int, subject: str = "subject-abc") -> str:
    issued = int(time.time()) - seconds_ago
    payload = f"{subject}.{issued}"
    return f"{payload}.{ident._sign(payload)}"


EXPIRED = ident.MAX_AGE_SECONDS + 60
OLD_BUT_VALID = ident.REFRESH_AFTER_SECONDS + 60


def test_an_expired_header_token_is_refused_not_replaced():
    r = TestClient(app).get("/api/v1/runs", headers={"X-Identity": _token_issued(EXPIRED)})
    assert r.status_code == 401
    assert r.json()["detail"]["reason"] == "identity_invalid"
    assert "cb_identity" not in r.cookies          # nothing minted behind the client's back


def test_a_token_signed_with_a_rotated_secret_is_refused(monkeypatch):
    token = ident.issue().token
    monkeypatch.setattr(ident, "_secret", lambda: b"a-different-app-secret-after-rotation")
    r = TestClient(app).get("/api/v1/runs", headers={"X-Identity": token})
    assert r.status_code == 401


def test_an_expired_query_token_on_the_stream_is_refused():
    r = TestClient(app).get(f"/api/v1/runs/1/events?token={_token_issued(EXPIRED)}")
    assert r.status_code == 401


def test_a_stale_cookie_alone_still_heals_itself():
    c = TestClient(app)
    c.cookies.set("cb_identity", _token_issued(EXPIRED))
    r = c.get("/api/v1/runs")
    assert r.status_code == 200
    assert r.cookies.get("cb_identity")            # replaced


def test_no_token_at_all_still_gets_an_identity():
    assert TestClient(app).get("/api/v1/runs").status_code == 200


def test_identity_endpoint_replaces_an_expired_token():
    stale = _token_issued(EXPIRED)
    fresh = TestClient(app).get("/api/v1/identity", headers={"X-Identity": stale}).json()["token"]
    assert fresh != stale
    assert ident.verify(fresh).subject != "subject-abc"


def test_identity_endpoint_keeps_a_recent_token():
    recent = _token_issued(60)
    got = TestClient(app).get("/api/v1/identity", headers={"X-Identity": recent}).json()["token"]
    assert got == recent


def test_refresh_keeps_the_subject_and_the_runs(fake_resolution):
    old = _token_issued(OLD_BUT_VALID, subject="returning-browser")
    run_id = TestClient(app).post("/api/v1/runs", json={"goal": "kept"},
                                  headers={"X-Identity": old}).json()["run_id"]

    new = TestClient(app).get("/api/v1/identity", headers={"X-Identity": old}).json()["token"]
    assert new != old
    refreshed = ident.verify(new)
    assert refreshed.subject == "returning-browser"
    assert time.time() - refreshed.issued_at < 60
    # The run created under the old token is still this browser's.
    assert TestClient(app).get(f"/api/v1/runs/{run_id}", headers={"X-Identity": new}).status_code == 200


def test_the_full_client_recovery_path(fake_resolution):
    """What the frontend does on a 401: fetch a token, retry, and the run it
    creates stays visible on the next request (the orphaning bug)."""
    stale = _token_issued(EXPIRED)
    c = TestClient(app)
    assert c.post("/api/v1/runs", json={"goal": "x"}, headers={"X-Identity": stale}).status_code == 401
    token = TestClient(app).get("/api/v1/identity", headers={"X-Identity": stale}).json()["token"]
    run_id = TestClient(app).post("/api/v1/runs", json={"goal": "x"},
                                  headers={"X-Identity": token}).json()["run_id"]
    assert TestClient(app).get(f"/api/v1/runs/{run_id}", headers={"X-Identity": token}).status_code == 200
