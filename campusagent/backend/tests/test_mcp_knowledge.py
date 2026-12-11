"""M-25: the knowledge tools over MCP.

A fake MCP server on httpx.MockTransport stands in for CampusBrain. The real
server is exercised live (see the M-25 notes in IMPLEMENTATION_TRACKER.md).
"""

import json

import httpx
import pytest

from app.tools.knowledge import KnowledgeUnavailable
from app.tools.mcp_knowledge import McpError, McpKnowledgeClient

KEY = "cbk_1a2b3c4d_" + "s" * 43

HITS = {"hits": [{"document_id": 3, "page_number": 2, "chunk_id": 9, "score": 0.8,
                  "text": "75% attendance is required."}]}


class FakeServer:
    def __init__(self, tools=None, version="2025-11-25", sse=False, session=None):
        self.tools = tools or {}
        self.version, self.sse, self.session = version, sse, session
        self.seen: list[tuple[str, dict, dict]] = []
        self.forget_session = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.seen.append((body.get("method"), dict(request.headers), body))
        if "id" not in body:
            return httpx.Response(202)
        if self.forget_session and request.headers.get("mcp-session-id") and body["method"] != "initialize":
            self.forget_session = False
            return httpx.Response(404)
        method = body["method"]
        headers = {}
        if method == "initialize":
            result = {"protocolVersion": self.version, "capabilities": {"tools": {}},
                      "serverInfo": {"name": "fake", "version": "0"}}
            if self.session:
                headers["Mcp-Session-Id"] = self.session
        elif method == "tools/list":
            result = {"tools": [{"name": n, "inputSchema": {"type": "object"}} for n in self.tools]}
        elif method == "tools/call":
            handler = self.tools.get(body["params"]["name"])
            if handler is None:
                return self._reply(body["id"], error={"code": -32602, "message": "Unknown tool"})
            result = handler(body["params"]["arguments"])
        else:
            return self._reply(body["id"], error={"code": -32601, "message": "Method not found"})
        return self._reply(body["id"], result=result, headers=headers)

    def _reply(self, msg_id, result=None, error=None, headers=None):
        message = {"jsonrpc": "2.0", "id": msg_id}
        message.update({"error": error} if error else {"result": result})
        if self.sse:
            text = f"event: message\ndata: {json.dumps(message)}\n\n"
            return httpx.Response(200, text=text, headers={"content-type": "text/event-stream", **(headers or {})})
        return httpx.Response(200, json=message, headers=headers or {})


def ok(payload):
    return {"content": [{"type": "text", "text": json.dumps(payload)}], "structuredContent": payload,
            "isError": False}


def _client(server) -> McpKnowledgeClient:
    c = McpKnowledgeClient(base_url="https://brain.test", api_key=KEY, timeout=5, path="/mcp")
    c._client = httpx.Client(transport=httpx.MockTransport(server))
    return c


def test_handshake_then_tool_call_with_the_negotiated_version_and_key():
    server = FakeServer(tools={"search": lambda a: ok(HITS)})
    passages = _client(server).search("attendance", top_k=50)
    assert [m for m, _, _ in server.seen] == ["initialize", "notifications/initialized", "tools/call"]
    _, headers, body = server.seen[-1]
    assert headers["x-api-key"] == KEY and headers["mcp-protocol-version"] == "2025-11-25"
    assert body["params"] == {"name": "search", "arguments": {"query": "attendance", "top_k": 20, "mode": "hybrid"}}
    assert passages[0].document_id == 3 and passages[0].page_number == 2


def test_the_handshake_happens_once():
    server = FakeServer(tools={"search": lambda a: ok(HITS)})
    c = _client(server)
    c.search("a")
    c.search("b")
    assert [m for m, _, _ in server.seen].count("initialize") == 1


def test_a_tool_error_reaches_the_model_with_the_servers_words():
    server = FakeServer(tools={"read_document": lambda a: {
        "content": [{"type": "text", "text": "Document text is 900000 characters. Request a page range."}],
        "isError": True}})
    with pytest.raises(KnowledgeUnavailable, match="Request a page range"):
        _client(server).read_document(5)


def test_list_and_read_map_to_the_agents_own_types():
    docs = {"total": 1, "documents": [{"document_id": 4, "filename": "rules.pdf", "status": "processed",
                                       "page_count": 3, "uri": "campusbrain://documents/4"}]}
    text = {"document_id": 4, "filename": "rules.pdf", "page_count": 3,
            "pages": [{"page_number": 1, "text": "Curfew is 10pm."}]}
    server = FakeServer(tools={"list_documents": lambda a: ok(docs), "read_document": lambda a: ok(text)})
    c = _client(server)
    assert [(d.document_id, d.status) for d in c.list_documents()] == [(4, "processed")]
    doc = c.read_document(4, page_from=1, page_to=1)
    assert "[page 1]" in doc.render() and server.seen[-1][2]["params"]["arguments"] == {
        "document_id": 4, "page_from": 1, "page_to": 1}


def test_an_sse_response_is_read_too():
    server = FakeServer(tools={"search": lambda a: ok(HITS)}, sse=True)
    assert len(_client(server).search("x")) == 1


def test_a_text_only_result_is_parsed_when_there_is_no_structured_content():
    server = FakeServer(tools={"search": lambda a: {"content": [{"type": "text", "text": json.dumps(HITS)}]}})
    assert len(_client(server).search("x")) == 1


def test_protocol_errors_and_unknown_tools():
    server = FakeServer(tools={})
    with pytest.raises(McpError, match="Unknown tool"):
        _client(server).search("x")


def test_an_unsupported_protocol_version_is_refused():
    with pytest.raises(KnowledgeUnavailable, match="2099-01-01"):
        _client(FakeServer(version="2099-01-01")).search("x")


def test_a_rejected_key_says_what_to_check():
    with pytest.raises(KnowledgeUnavailable, match="unknown or revoked"):
        _client(lambda r: httpx.Response(401, json={"detail": "Invalid API key"})).search("x")


def test_a_session_id_is_echoed_and_a_lost_session_is_renewed_once():
    server = FakeServer(tools={"search": lambda a: ok(HITS)}, session="s-1")
    c = _client(server)
    c.search("a")
    assert server.seen[-1][1]["mcp-session-id"] == "s-1"
    server.forget_session = True
    assert len(c.search("b")) == 1
    assert [m for m, _, _ in server.seen].count("initialize") == 2


def test_the_transport_setting_picks_the_client(monkeypatch):
    from app.core.config import get_settings
    from app.tools import knowledge

    monkeypatch.setattr(knowledge, "_client", None)
    monkeypatch.setattr(get_settings(), "knowledge_transport", "mcp")
    try:
        assert isinstance(knowledge.get_client(), McpKnowledgeClient)
    finally:
        knowledge._client = None


def test_the_knowledge_search_tool_works_over_mcp(monkeypatch):
    from app.tools import knowledge

    server = FakeServer(tools={"search": lambda a: ok(HITS)})
    monkeypatch.setattr(knowledge, "_client", _client(server))
    result = knowledge.knowledge_search(knowledge.KnowledgeSearchArgs(query="attendance"))
    assert result.ok and "75% attendance" in str(result.data)
