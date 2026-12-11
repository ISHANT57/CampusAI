"""M-25: CampusBrain's MCP server (POST /mcp).

Against a real Postgres, through the real endpoint, with per-org keys from
M-24. Interoperability with the official MCP SDK client is checked
separately (scripts/mcp_sdk_check.py), because that SDK cannot be installed
next to this service's pinned FastAPI.
"""

import json
import os
import time

import pytest

needs_db = pytest.mark.skipif(
    not os.getenv("DATABASE_URL"), reason="needs a real, migrated Postgres (DATABASE_URL)"
)
pytestmark = [pytest.mark.integration, needs_db]

VERSION = "2025-11-25"


@pytest.fixture
def client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.v1.service_keys import router as keys
    from app.core.rate_limit import limiter
    from app.mcp.server import router as mcp

    app = FastAPI()
    app.state.limiter = limiter
    app.include_router(keys, prefix="/api/v1")
    app.include_router(mcp)
    limiter.reset()
    return TestClient(app)


def _key(client, tenants, org="a", scopes=("search", "documents:read")) -> str:
    r = client.post("/api/v1/service-keys", json={"name": "mcp", "scopes": list(scopes)},
                    headers={"Authorization": f"Bearer {tenants.tokens[org]}"})
    assert r.status_code == 201, r.text
    return r.json()["key"]


class Session:
    """A minimal client: the JSON-RPC calls a real MCP client makes."""

    def __init__(self, client, key, headers=None):
        self.client, self.key, self.n = client, key, 0
        self.headers = {"X-API-Key": key, "Accept": "application/json, text/event-stream",
                        "MCP-Protocol-Version": VERSION, **(headers or {})}

    def post(self, body, headers=None):
        return self.client.post("/mcp", content=json.dumps(body), headers={**self.headers, **(headers or {})})

    def rpc(self, method, params=None):
        self.n += 1
        r = self.post({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["id"] == self.n
        return body

    def result(self, method, params=None):
        body = self.rpc(method, params)
        assert "result" in body, body
        return body["result"]

    def call(self, name, **arguments):
        return self.result("tools/call", {"name": name, "arguments": arguments})


# --- handshake and transport ----------------------------------------------------

def test_initialize_negotiates_the_version_and_advertises_tools_and_resources(client, tenants):
    s = Session(client, _key(client, tenants), headers={"MCP-Protocol-Version": None})
    s.headers.pop("MCP-Protocol-Version")
    r = s.result("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                "clientInfo": {"name": "t", "version": "0"}})
    assert r["protocolVersion"] == "2025-06-18"
    assert set(r["capabilities"]) == {"tools", "resources"} and r["serverInfo"]["name"] == "campusbrain"
    newer = s.result("initialize", {"protocolVersion": "2099-01-01", "capabilities": {},
                                    "clientInfo": {"name": "t", "version": "0"}})
    assert newer["protocolVersion"] == VERSION
    assert s.post({"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202


def test_server_discover_is_method_not_found_so_clients_use_the_handshake(client, tenants):
    s = Session(client, _key(client, tenants))
    assert s.rpc("server/discover")["error"]["code"] == -32601


def test_a_key_is_required_and_the_legacy_global_key_is_not_accepted(client, tenants, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "service_api_key", "legacy-global-key")
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    assert client.post("/mcp", json=body).status_code == 401
    assert client.post("/mcp", json=body, headers={"X-API-Key": "legacy-global-key"}).status_code == 401
    assert client.post("/mcp", json=body, headers={"X-API-Key": "cbk_00000000_" + "x" * 43}).status_code == 401


def test_a_private_orgs_key_is_refused(client, tenants):
    s = Session(client, _key(client, tenants, "p"))
    assert s.post({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code == 403


def test_transport_rejections(client, tenants):
    s = Session(client, _key(client, tenants))
    assert s.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"MCP-Protocol-Version": "1999-01-01"}).status_code == 400
    assert client.post("/mcp", content="{not json", headers=s.headers).status_code == 400
    assert s.post([{"jsonrpc": "2.0", "id": 1, "method": "ping"}]).status_code == 400   # no batches
    assert client.get("/mcp", headers=s.headers).status_code == 405
    assert s.result("ping") == {}


def test_a_browser_origin_not_on_the_allow_list_is_refused(client, tenants, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "cors_allowed_origins", "https://campusbrain.example")
    s = Session(client, _key(client, tenants))
    body = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    assert s.post(body, {"Origin": "https://evil.example"}).status_code == 403
    assert s.post(body, {"Origin": "https://campusbrain.example"}).status_code == 200


# --- tools ------------------------------------------------------------------------------

def test_tools_are_read_only_and_listed_only_with_their_scope(client, tenants):
    full = Session(client, _key(client, tenants)).result("tools/list")["tools"]
    assert [t["name"] for t in full] == ["search", "list_documents", "read_document"]
    assert all(t["annotations"]["readOnlyHint"] and t["inputSchema"]["type"] == "object" for t in full)
    search_only = Session(client, _key(client, tenants, scopes=["search"]))
    assert [t["name"] for t in search_only.result("tools/list")["tools"]] == ["search"]
    assert search_only.rpc("tools/call", {"name": "read_document", "arguments": {"document_id": 1}})["error"]["code"] == -32602


def test_search_returns_only_this_orgs_passages(client, tenants):
    s = Session(client, _key(client, tenants))
    r = s.call("search", query=f"zebracode{tenants.tag}", mode="keyword", top_k=10)
    assert r["isError"] is False
    hits = r["structuredContent"]["hits"]
    assert {h["document_id"] for h in hits} == {tenants.docs["a"]}
    assert json.loads(r["content"][0]["text"]) == r["structuredContent"]


def test_list_and_read_documents(client, tenants):
    s = Session(client, _key(client, tenants))
    listed = s.call("list_documents")["structuredContent"]
    assert [d["document_id"] for d in listed["documents"]] == [tenants.docs["a"]]
    doc = s.call("read_document", document_id=tenants.docs["a"])["structuredContent"]
    assert doc["pages"][0]["page_number"] == 1 and "curfew" in doc["pages"][0]["text"]
    other = s.call("read_document", document_id=tenants.docs["b"])
    assert other["isError"] is True and "not found" in other["content"][0]["text"]


def test_bad_arguments_are_a_tool_error_the_model_can_fix(client, tenants):
    s = Session(client, _key(client, tenants))
    r = s.call("search", query="", top_k=500)
    assert r["isError"] is True
    assert "query" in r["content"][0]["text"] and "top_k" in r["content"][0]["text"]
    assert s.rpc("tools/call", {"name": "drop_tables", "arguments": {}})["error"]["code"] == -32602


def test_a_slow_tool_is_abandoned_at_the_deadline(client, tenants, monkeypatch):
    from app.core.config import settings
    from app.mcp import server

    monkeypatch.setattr(settings, "mcp_tool_timeout_seconds", 0.3)

    def slow(db, org_id, args):
        time.sleep(2)
        return {"hits": []}

    monkeypatch.setitem(server.TOOLS, "search", server.TOOLS["search"].__class__(
        **{**server.TOOLS["search"].__dict__, "run": slow}))
    s = Session(client, _key(client, tenants))
    started = time.perf_counter()
    r = s.call("search", query="anything")
    assert r["isError"] is True and "timed out" in r["content"][0]["text"]
    assert time.perf_counter() - started < 1.5


def test_tool_calls_and_reads_are_audited_with_the_key(client, tenants):
    from app.core.database import SessionLocal
    from app.models.audit_log import AuditLog

    s = Session(client, _key(client, tenants))
    s.call("search", query="curfew", mode="keyword")
    s.call("read_document", document_id=tenants.docs["b"])           # refused: another org
    s.result("resources/read", {"uri": f"campusbrain://documents/{tenants.docs['a']}"})
    db = SessionLocal()
    rows = (db.query(AuditLog).filter(AuditLog.org_id == tenants.ids["a"], AuditLog.resource_type == "mcp")
            .order_by(AuditLog.id).all())
    db.close()
    details = [json.loads(r.detail) for r in rows]
    assert [(r.action, d["name"], d["ok"]) for r, d in zip(rows, details)] == [
        ("mcp.tool_call", "search", True),
        ("mcp.tool_call", "read_document", False),
        ("mcp.resource_read", f"campusbrain://documents/{tenants.docs['a']}", True),
    ]
    assert all(d["service_key_id"] for d in details) and all(r.user_id is None for r in rows)


# --- resources ------------------------------------------------------------------------------

def test_resources_list_template_and_read(client, tenants):
    s = Session(client, _key(client, tenants))
    resources = s.result("resources/list")["resources"]
    assert [r["uri"] for r in resources] == [f"campusbrain://documents/{tenants.docs['a']}"]
    templates = s.result("resources/templates/list")["resourceTemplates"]
    assert templates[0]["uriTemplate"] == "campusbrain://documents/{document_id}"
    contents = s.result("resources/read", {"uri": resources[0]["uri"]})["contents"]
    assert contents[0]["mimeType"] == "text/plain" and contents[0]["text"].startswith("[page 1]")


def test_another_orgs_resource_is_not_found(client, tenants):
    s = Session(client, _key(client, tenants))
    for uri in (f"campusbrain://documents/{tenants.docs['b']}", "campusbrain://documents/abc", "file:///etc/passwd"):
        assert s.rpc("resources/read", {"uri": uri})["error"]["code"] == -32002


def test_without_documents_read_there_are_no_resources(client, tenants):
    s = Session(client, _key(client, tenants, scopes=["search"]))
    assert s.result("resources/list") == {"resources": []}
    assert s.result("resources/templates/list") == {"resourceTemplates": []}
    uri = f"campusbrain://documents/{tenants.docs['a']}"
    assert s.rpc("resources/read", {"uri": uri})["error"]["code"] == -32002
