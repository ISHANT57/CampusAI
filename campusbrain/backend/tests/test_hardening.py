"""M-11: upload size refused before the body is read (P1-5), JWT hardening and
the PyJWT migration (P1-13), and an unspoofable client IP behind the proxy
(P1-16)."""

import time

import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.requests import Request

from app.core.client_ip import client_ip
from app.core.config import Settings, settings
from app.core.security import InvalidTokenError, create_access_token, decode_access_token
from app.core.upload_limit import MAX_UPLOAD_BODY_BYTES, UploadSizeLimitMiddleware

# --- upload size (P1-5) --------------------------------------------------------


def _upload_app() -> tuple[FastAPI, list[int]]:
    """A stand-in app behind the middleware that records whether the route
    ever ran, i.e. whether the body would have been parsed."""
    app = FastAPI()
    reached: list[int] = []

    @app.post("/api/v1/documents")
    async def upload(request: Request):
        reached.append(len(await request.body()))
        return {"ok": True}

    @app.post("/api/v1/other")
    async def other():
        return {"ok": True}

    app.add_middleware(UploadSizeLimitMiddleware)
    return app, reached


def test_oversized_upload_is_refused_before_the_route_runs():
    app, reached = _upload_app()
    r = TestClient(app).post(
        "/api/v1/documents", content=b"x",
        headers={"Content-Length": str(MAX_UPLOAD_BODY_BYTES + 1)},
    )
    assert r.status_code == 413
    assert reached == []


def test_upload_without_content_length_is_refused():
    app, reached = _upload_app()

    def chunks():
        yield b"a" * 10
        yield b"b" * 10

    r = TestClient(app).post("/api/v1/documents", content=chunks())  # chunked
    assert r.status_code == 411
    assert reached == []


def test_normal_upload_and_other_routes_pass_through():
    app, reached = _upload_app()
    c = TestClient(app)
    assert c.post("/api/v1/documents", content=b"hello").status_code == 200
    assert reached == [5]
    assert c.post("/api/v1/other").status_code == 200


@pytest.mark.integration
def test_the_real_app_returns_413_with_cors_headers():
    """Registered inside CORS, so the browser can read the 413 instead of
    reporting "Failed to fetch"."""
    from app.main import app

    r = TestClient(app).post(
        "/api/v1/documents", content=b"x",
        headers={"Content-Length": str(MAX_UPLOAD_BODY_BYTES + 1),
                 "Origin": "https://example.vercel.app"},
    )
    assert r.status_code == 413
    assert "access-control-allow-origin" in r.headers


# --- JWT (P1-13) -----------------------------------------------------------------

STRONG = "k" * 48


@pytest.mark.parametrize("secret", [
    "dev_only_insecure_secret_change_me",   # the .env.example value
    "secret",
    "short-but-not-a-placeholder",
    "please_change_me_" + "x" * 40,
])
def test_weak_or_placeholder_jwt_secrets_refuse_to_boot(secret):
    with pytest.raises(ValidationError):
        Settings(jwt_secret_key=secret)


def test_a_strong_jwt_secret_is_accepted():
    assert Settings(jwt_secret_key=STRONG).jwt_secret_key == STRONG


def test_round_trip():
    token = create_access_token(user_id=7, org_id=1, role="admin")
    assert decode_access_token(token)["sub"] == "7"


def test_alg_none_is_rejected():
    token = jwt.encode({"sub": "1", "org_id": 1, "role": "admin", "exp": int(time.time()) + 60},
                       key=None, algorithm="none")
    with pytest.raises(InvalidTokenError):
        decode_access_token(token)


def test_a_token_signed_with_another_key_is_rejected():
    token = jwt.encode({"sub": "1", "exp": int(time.time()) + 60}, "x" * 48, algorithm="HS256")
    with pytest.raises(InvalidTokenError):
        decode_access_token(token)


def test_expired_and_claimless_tokens_are_rejected():
    key = settings.jwt_secret_key
    expired = jwt.encode({"sub": "1", "exp": int(time.time()) - 5}, key, algorithm="HS256")
    no_exp = jwt.encode({"sub": "1"}, key, algorithm="HS256")
    no_sub = jwt.encode({"exp": int(time.time()) + 60}, key, algorithm="HS256")
    for token in (expired, no_exp, no_sub):
        with pytest.raises(InvalidTokenError):
            decode_access_token(token)


# --- client IP (P1-16) -----------------------------------------------------------

def _req(xff: str | None, peer: str = "10.0.0.1") -> Request:
    headers = [(b"x-forwarded-for", xff.encode())] if xff is not None else []
    return Request({"type": "http", "headers": headers, "client": (peer, 1), "query_string": b""})


@pytest.mark.parametrize(("hops", "xff", "expected"), [
    (1, "1.2.3.4", "1.2.3.4"),
    (1, "6.6.6.6, 1.2.3.4", "1.2.3.4"),        # client-forged entry ignored
    (2, "6.6.6.6, 1.2.3.4, 172.64.0.9", "1.2.3.4"),
    (1, None, "10.0.0.1"),
    (0, "6.6.6.6", "10.0.0.1"),
])
def test_client_ip_uses_only_proxy_appended_entries(monkeypatch, hops, xff, expected):
    monkeypatch.setattr(settings, "trusted_proxy_hops", hops)
    assert client_ip(_req(xff)) == expected


def test_anonymous_callers_behind_the_proxy_get_separate_buckets(monkeypatch):
    """Before: every anonymous caller was keyed on Render's proxy address, so
    one client's 5 bad logins locked /auth/login for everyone."""
    from app.core.rate_limit import rate_limit_key

    monkeypatch.setattr(settings, "trusted_proxy_hops", 1)
    a = rate_limit_key(_req("1.1.1.1", peer="10.0.0.1"))
    b = rate_limit_key(_req("2.2.2.2", peer="10.0.0.1"))
    assert a != b
    assert rate_limit_key(_req("9.9.9.9, 1.1.1.1", peer="10.0.0.1")) == a  # spoof ignored
