"""M-04 / P0-4: the rate limit cannot be bypassed by minting identities,
header-token users get their own bucket, and the client IP cannot be spoofed
through X-Forwarded-For.

No network: provider resolution and background execution are stubbed, so these
exercise only the HTTP limits.
"""

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from app.core.client_ip import client_ip
from app.core.config import get_settings
from app.core.identity import COOKIE_NAME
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


def _mint() -> str:
    # A fresh client each time: TestClient keeps cookies, and a client that
    # already holds the identity cookie is a returning visitor, not a mint.
    r = TestClient(app).get("/api/v1/identity")
    assert r.status_code == 200, r.text
    return str(r.json()["token"])


# --- per-identity buckets ---------------------------------------------------

def test_header_token_users_behind_one_ip_get_separate_buckets(fake_resolution):
    """The frontend sends X-Identity, not the cookie. Before M-04 the limiter
    read only the cookie, so every header user fell back to the shared IP key:
    one student exhausting it locked out the whole campus NAT."""
    c = TestClient(app)
    a, b = _mint(), _mint()

    codes_a = [c.post("/api/v1/runs", json={"goal": "x"}, headers={"X-Identity": a}).status_code
               for _ in range(11)]
    assert codes_a[:10] == [202] * 10
    assert codes_a[10] == 429

    r = c.post("/api/v1/runs", json={"goal": "x"}, headers={"X-Identity": b})
    assert r.status_code == 202


# --- minting ----------------------------------------------------------------

def test_minting_identities_is_rate_limited_per_ip():
    codes = [TestClient(app).get("/api/v1/identity").status_code for _ in range(25)]
    assert codes.count(200) == 20
    assert codes[20:] == [429] * 5


def test_a_returning_visitor_is_not_counted_as_a_mint():
    c = TestClient(app)
    token = _mint()
    codes = [c.get("/api/v1/identity", headers={"X-Identity": token}).status_code
             for _ in range(40)]
    assert codes == [200] * 40


def test_any_endpoint_that_would_mint_is_limited(fake_resolution):
    """Identities are minted by every endpoint that resolves one, not only by
    GET /identity, so the mint ceiling has to live there too."""
    for _ in range(20):
        _mint()
    r = TestClient(app).post("/api/v1/runs", json={"goal": "x"})  # no token -> would mint
    assert r.status_code == 429


def test_rotating_identities_cannot_escape_the_ip_ceiling(fake_resolution):
    """The bypass: mint a fresh identity, use its 10/minute, repeat. The mint
    ceiling and the per-IP run ceiling bound it."""
    accepted = 0
    for _ in range(20):
        token = _mint()
        c = TestClient(app, cookies={COOKIE_NAME: token})
        for _ in range(10):
            r = c.post("/api/v1/runs", json={"goal": "x"})
            accepted += r.status_code == 202
    assert accepted == 60


# --- client IP behind the proxy ---------------------------------------------

def _req(xff: str | None, peer: str = "10.0.0.1") -> Request:
    headers = [(b"x-forwarded-for", xff.encode())] if xff is not None else []
    return Request({"type": "http", "headers": headers, "client": (peer, 1234), "query_string": b""})


@pytest.mark.parametrize(("hops", "xff", "expected"), [
    (1, "1.2.3.4", "1.2.3.4"),
    (1, "6.6.6.6, 1.2.3.4", "1.2.3.4"),            # client-forged entry ignored
    (2, "6.6.6.6, 1.2.3.4, 172.64.0.9", "1.2.3.4"),
    (2, "1.2.3.4", "1.2.3.4"),                      # fewer entries than hops
    (1, None, "10.0.0.1"),                          # no header: the peer
    (0, "6.6.6.6", "10.0.0.1"),                     # no proxy: header ignored
    (1, " , ", "10.0.0.1"),                         # empty entries
])
def test_client_ip_trusts_only_proxy_appended_entries(monkeypatch, hops, xff, expected):
    monkeypatch.setattr(get_settings(), "trusted_proxy_hops", hops)
    assert client_ip(_req(xff)) == expected


def test_spoofed_forwarded_for_does_not_change_the_rate_limit_bucket(monkeypatch):
    """With uvicorn's --forwarded-allow-ips='*' the LEFTMOST X-Forwarded-For
    entry becomes request.client.host, and a client writes that entry itself.
    The limiter must not key on it."""
    monkeypatch.setattr(get_settings(), "trusted_proxy_hops", 1)
    codes = [
        TestClient(app).get("/api/v1/identity",
              headers={"X-Forwarded-For": f"9.9.9.{i}, 1.2.3.4"}).status_code
        for i in range(25)
    ]
    assert codes.count(429) == 5
