"""The knowledge tools over MCP instead of REST (M-25).

Same interface as KnowledgeClient (search, list_documents, read_document,
whoami), so the agent's three knowledge tools are unchanged and the
transport is a setting: KNOWLEDGE_TRANSPORT=mcp.

A small, synchronous MCP client over httpx rather than the official SDK:
the SDK needs Starlette 1.x and pydantic 2.11+, and this service pins
FastAPI 0.115 and pydantic 2.9. It speaks the initialize-handshake era of
the protocol (2025-03-26 to 2025-11-25) over Streamable HTTP, and reads
either a JSON or an SSE response, so it works with servers other than
CampusBrain's too.
"""

from __future__ import annotations

import itertools
import json
import threading
import time
from typing import Any, Literal

import httpx
from campusai_llm import telemetry as otel

from app.core.config import get_settings
from app.tools.knowledge import (
    DocumentSummary,
    DocumentText,
    KnowledgeClient,
    KnowledgeUnavailable,
    Passage,
    _credential_error,
)

PROTOCOL_VERSION = "2025-11-25"
SUPPORTED_VERSIONS = ("2025-03-26", "2025-06-18", "2025-11-25")
CLIENT_INFO = {"name": "campusagent", "title": "CampusAgent", "version": "1.0.0"}


class McpError(KnowledgeUnavailable):
    """The server answered with a JSON-RPC error."""

    def __init__(self, code: int, message: str):
        super().__init__(f"MCP error {code}: {message}")
        self.code = code


class McpKnowledgeClient(KnowledgeClient):
    """KnowledgeClient whose reads go through CampusBrain's MCP server."""

    def __init__(self, base_url: str | None = None, api_key: str | None = None,
                 timeout: float | None = None, path: str | None = None):
        super().__init__(base_url=base_url, api_key=api_key, timeout=timeout)
        self.endpoint = self.base_url + (path or get_settings().knowledge_mcp_path)
        self._ids = itertools.count(1)
        self._lock = threading.Lock()          # tools run on a thread pool (M-21)
        self._version: str | None = None
        self._session_id: str | None = None

    # --- the KnowledgeClient interface -------------------------------------------

    def search(
        self,
        query: str,
        top_k: int = 5,
        mode: Literal["semantic", "keyword", "hybrid"] = "hybrid",
    ) -> list[Passage]:
        result = self.call_tool("search", {"query": query, "top_k": min(top_k, 20), "mode": mode})
        return self._to_passages(result)

    def list_documents(self, status: str | None = None) -> list[DocumentSummary]:
        args: dict[str, Any] = {"limit": 200}
        if status:
            args["status"] = status
        result = self.call_tool("list_documents", args)
        out = []
        for doc in result.get("documents", []):
            try:
                out.append(DocumentSummary(document_id=doc["document_id"], filename=doc["filename"],
                                           status=doc.get("status", status or "processed"),
                                           page_count=doc.get("page_count")))
            except (KeyError, TypeError, ValueError):
                continue
        return out

    def read_document(self, document_id: int, page_from: int | None = None,
                      page_to: int | None = None) -> DocumentText:
        args: dict[str, Any] = {"document_id": document_id}
        if page_from is not None:
            args["page_from"] = page_from
        if page_to is not None:
            args["page_to"] = page_to
        body = self.call_tool("read_document", args)
        return DocumentText(document_id=body["document_id"], filename=body["filename"],
                            page_count=body.get("page_count"), pages=body.get("pages", []))

    # --- MCP --------------------------------------------------------------------

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """tools/call -> the tool's structured result. A tool error (isError)
        becomes KnowledgeUnavailable carrying the server's own message, which
        is what the model needs to correct itself."""
        result = self._request("tools/call", {"name": name, "arguments": arguments})
        if result.get("isError"):
            raise KnowledgeUnavailable(_text_of(result) or f"{name} failed")
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            return structured
        try:                                    # a server without structured output
            parsed = json.loads(_text_of(result))
        except ValueError:
            raise KnowledgeUnavailable(f"{name} returned no structured result") from None
        if not isinstance(parsed, dict):
            raise KnowledgeUnavailable(f"{name} returned an unexpected result")
        return parsed

    def list_tools(self) -> list[dict[str, Any]]:
        return list(self._request("tools/list", {}).get("tools", []))

    def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._ensure_initialized()
        try:
            return self._post(method, params)
        except _SessionExpired:
            # A stateful server forgot our session (restart): handshake again, once.
            with self._lock:
                self._version, self._session_id = None, None
                self._ensure_initialized()
            return self._post(method, params)

    def _ensure_initialized(self) -> None:
        if self._version is not None:
            return
        result = self._post("initialize", {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                                           "clientInfo": CLIENT_INFO}, handshake=True)
        version = result.get("protocolVersion")
        if version not in SUPPORTED_VERSIONS:
            raise KnowledgeUnavailable(f"MCP server speaks protocol {version!r}; this client supports "
                                       f"{', '.join(SUPPORTED_VERSIONS)}")
        self._version = version
        self._post_notification("notifications/initialized")

    def _headers(self) -> dict[str, str]:
        headers = {"X-API-Key": self.api_key, "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        if self._version:
            headers["MCP-Protocol-Version"] = self._version
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        otel.inject_headers(headers)              # Brain continues the run's trace (M-34)
        return headers

    def _post_notification(self, method: str) -> None:
        try:
            self._client.post(self.endpoint, headers=self._headers(),
                              json={"jsonrpc": "2.0", "method": method})
        except httpx.HTTPError:
            pass                                # a lost notification is harmless here

    def _post(self, method: str, params: dict[str, Any], handshake: bool = False) -> dict[str, Any]:
        """One JSON-RPC request, with one retry for a cold start or 5xx, the
        same policy as the REST client."""
        msg_id = next(self._ids)
        body = {"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params}
        last = ""
        for attempt in range(2):
            try:
                response = self._client.post(self.endpoint, headers=self._headers(), json=body)
            except httpx.HTTPError as e:
                last = f"{type(e).__name__}: {e}"
                if attempt == 0:
                    time.sleep(2)
                    continue
                raise KnowledgeUnavailable(f"Knowledge MCP server unreachable ({last})") from e

            if response.status_code in (401, 403):
                raise KnowledgeUnavailable(_credential_error(response))
            if response.status_code == 404 and self._session_id and not handshake:
                raise _SessionExpired()
            if response.status_code >= 500 or response.status_code == 429:
                last = f"HTTP {response.status_code}"
                if attempt == 0:
                    time.sleep(2)
                    continue
                raise KnowledgeUnavailable(f"Knowledge MCP server failing ({last})")
            if response.status_code != 200:
                raise KnowledgeUnavailable(
                    f"Knowledge MCP server returned {response.status_code}: {response.text[:200]}")

            if handshake and (sid := response.headers.get("Mcp-Session-Id")):
                self._session_id = sid
            message = _read_message(response, msg_id)
            if "error" in message:
                err = message["error"] or {}
                raise McpError(int(err.get("code", -32603)), str(err.get("message", "error")))
            result = message.get("result")
            if not isinstance(result, dict):
                raise KnowledgeUnavailable(f"MCP {method}: response has no result")
            return result
        raise KnowledgeUnavailable(f"Knowledge MCP server failing ({last})")


class _SessionExpired(Exception):
    pass


def _text_of(result: dict[str, Any]) -> str:
    return "\n".join(c.get("text", "") for c in result.get("content", []) if isinstance(c, dict)
                     and c.get("type") == "text")


def _read_message(response: httpx.Response, msg_id: int) -> dict[str, Any]:
    """The JSON-RPC response for `msg_id`, from a JSON body or an SSE stream
    (Streamable HTTP allows the server either)."""
    content_type = response.headers.get("content-type", "")
    if content_type.startswith("text/event-stream"):
        data: list[str] = []
        for line in response.text.splitlines() + [""]:
            if line.startswith("data:"):
                data.append(line[5:].lstrip())
            elif line == "" and data:
                try:
                    message = json.loads("\n".join(data))
                except ValueError:
                    message = None
                data = []
                if isinstance(message, dict) and message.get("id") == msg_id:
                    return message
        raise KnowledgeUnavailable("MCP stream ended without a response")
    try:
        message = response.json()
    except ValueError:
        raise KnowledgeUnavailable("MCP server returned invalid JSON") from None
    if not isinstance(message, dict) or message.get("id") != msg_id:
        raise KnowledgeUnavailable("MCP server returned a mismatched response")
    return message
