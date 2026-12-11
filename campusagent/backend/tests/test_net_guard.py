"""M-05 / P0-5, P1-9: DNS rebinding cannot get a request into the network.

These go through the REAL connect path (httpx -> httpcore -> socket), with only
DNS faked. A local HTTP server on 127.0.0.1 plays the internal service holding
secrets; a rebinding resolver answers the first lookup of a hostname with a
public address and every later lookup with 127.0.0.1.

On the old code (check with getaddrinfo, then let httpx resolve again) both the
web_read and provider tests reach the server and read the secret.
"""

import ipaddress
import socket
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from campusai_llm.net_guard import NonPublicAddress, is_non_public, pinned_client, resolve_public

REAL_GETADDRINFO = socket.getaddrinfo
SECRET = "INTERNAL-SECRET-169"


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - http.server API
        self._reply()

    def do_POST(self):  # noqa: N802
        self._reply()

    def _reply(self):
        body = (
            '{"choices":[{"message":{"content":"' + SECRET + '"},"finish_reason":"stop"}],'
            '"host":"' + str(self.headers.get("Host")) + '"}'
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def internal_server() -> Iterator[int]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1]
    server.shutdown()


@pytest.fixture
def rebinding_dns(monkeypatch):
    """The first `state["public_answers"]` lookups of rebind.example -> a
    public address; every later one -> 127.0.0.1. The attacker's DNS server
    picks the count, so a test sets it to however many checks the code under
    test makes before it connects. IP literals resolve normally (the pinned
    connect dials one)."""
    calls: list[str] = []
    state = {"public_answers": 1, "calls": calls}

    def fake(host, port, *args, **kwargs):
        try:
            ipaddress.ip_address(host)
            return REAL_GETADDRINFO(host, port, *args, **kwargs)
        except ValueError:
            pass
        if host != "rebind.example":
            raise socket.gaierror("unknown host")
        calls.append(host)
        ip = "93.184.216.34" if len(calls) <= state["public_answers"] else "127.0.0.1"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    return state


# --- resolve_public ----------------------------------------------------------

@pytest.mark.parametrize("ip", [
    "127.0.0.1", "10.0.0.5", "169.254.169.254", "192.168.1.1", "0.0.0.0",
    "::1", "fe80::1", "fc00::1", "::ffff:10.0.0.1", "::ffff:169.254.169.254",
])
def test_non_public_literals_are_refused(ip):
    with pytest.raises(NonPublicAddress):
        resolve_public(ip)


def test_one_private_record_poisons_the_name(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda h, p, *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 0)),
    ])
    with pytest.raises(NonPublicAddress, match="10.0.0.5"):
        resolve_public("mixed.example")


def test_loopback_only_when_allowed():
    assert resolve_public("127.0.0.1", allow_loopback=True) == ["127.0.0.1"]
    with pytest.raises(NonPublicAddress):
        resolve_public("10.0.0.1", allow_loopback=True)


def test_is_non_public_follows_the_cause_chain():
    try:
        try:
            raise NonPublicAddress("x")
        except NonPublicAddress as inner:
            raise httpx.ConnectError("wrapped") from inner
    except httpx.ConnectError as outer:
        assert is_non_public(outer)
    assert not is_non_public(httpx.ConnectError("plain"))


# --- the connect path ---------------------------------------------------------

def test_pinned_client_refuses_at_connect_time(rebinding_dns, internal_server):
    # The first lookup (the "check") is spent here, as the old code would.
    assert resolve_public("rebind.example") == ["93.184.216.34"]
    with pinned_client(timeout=5) as client, pytest.raises(httpx.ConnectError) as info:
        client.get(f"http://rebind.example:{internal_server}/")
    assert is_non_public(info.value)


def test_pinned_client_still_connects_and_keeps_the_host_header(internal_server):
    with pinned_client(timeout=5, allow_loopback=True) as client:
        r = client.get(f"http://localhost:{internal_server}/")
    assert r.status_code == 200
    assert f'"host":"localhost:{internal_server}"' in r.text


def test_pinned_client_ignores_proxy_environment(monkeypatch, internal_server):
    monkeypatch.setenv("HTTP_PROXY", "http://10.9.9.9:3128")
    with pinned_client(timeout=5, allow_loopback=True) as client:
        r = client.get(f"http://localhost:{internal_server}/")
    assert r.status_code == 200


def test_web_read_rebinding_does_not_reach_the_internal_service(
    rebinding_dns, internal_server, monkeypatch
):
    from app.core.config import get_settings
    from app.tools.web_read import WebReadArgs, web_read

    monkeypatch.setattr(get_settings(), "firecrawl_api_key", "")
    # web_read checks the entry URL twice (fetch and _fetch_builtin) before it
    # connects; the attacker answers "public" to both.
    rebinding_dns["public_answers"] = 2
    result = web_read(WebReadArgs(url=f"http://rebind.example:{internal_server}/"))
    assert SECRET not in str(result.data)
    assert result.ok is False
    assert "non-public" in (result.error or "")


def test_custom_provider_rebinding_does_not_reach_the_internal_service(
    rebinding_dns, internal_server
):
    from campusai_llm.base import LLMPermanentError, Message

    from app.llm.manager import build_provider

    # build_provider validates the base URL: the first (public) answer.
    provider = build_provider(
        "custom", api_key="k", model="m",
        base_url=f"http://rebind.example:{internal_server}/v1",
    )
    with pytest.raises(LLMPermanentError, match="non-public"):
        provider.complete([Message(role="user", content="hi")])
