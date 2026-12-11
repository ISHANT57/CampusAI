"""CampusBrain as an MCP server (M-25): read-only tools and resources.

Transport: MCP Streamable HTTP at ``POST /mcp``, one JSON-RPC message per
request, answered with ``application/json``. Stateless: no session id, no
server-initiated stream (``GET /mcp`` is 405), which the spec allows and
which suits a single free-tier instance that restarts.

Protocol: the initialize-handshake era (2025-03-26, 2025-06-18,
2025-11-25). ``server/discover`` (the 2026-07-28 stateless era) is answered
with method-not-found, which current SDK clients treat as "use the
handshake" (checked against the official Python SDK 2.3.0).

Why hand-written rather than the official SDK: the SDK needs Starlette 1.x,
and this service pins FastAPI 0.115 (Starlette < 0.39). The protocol subset
a read-only server needs is small; interoperability is tested against the
real SDK client instead (scripts/mcp_sdk_check.py).

Auth: a per-organization service key (M-24) in ``X-API-Key``. Tools are
listed and callable only with the scope they need, every call is audited
with the key id, and the M-06 rule holds: a key reads only a public org.
"""

from __future__ import annotations

import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
from typing import Any, Callable

# pyrefly: ignore [missing-import]
from fastapi import APIRouter, Depends, Header, HTTPException, Request
# pyrefly: ignore [missing-import]
from fastapi.responses import JSONResponse, Response
# pyrefly: ignore [missing-import]
from pydantic import BaseModel, Field, ValidationError
# pyrefly: ignore [missing-import]
from sqlalchemy import text
# pyrefly: ignore [missing-import]
from sqlalchemy.orm import Session

from app.core import service_keys
from app.core.config import settings
from app.core.database import SessionLocal, get_db
from app.core.dependencies import SearchPrincipal, _org_key_principal
from app.core.rate_limit import limiter
from app.models.document import DocumentStatus
from app.services import audit_service, knowledge_read

logger = logging.getLogger(__name__)

router = APIRouter(tags=["mcp"])

SUPPORTED_VERSIONS = ("2025-03-26", "2025-06-18", "2025-11-25")
LATEST_VERSION = SUPPORTED_VERSIONS[-1]
SERVER_INFO = {"name": "campusbrain", "title": "CampusBrain knowledge base", "version": "1.0.0"}
INSTRUCTIONS = (
    "Read-only access to one organization's documents. Use `search` to find passages, "
    "`list_documents` to see what exists, and `read_document` (or the "
    "campusbrain://documents/{id} resource) for a document's full text. Cite the "
    "document and page of anything you use."
)
RESOURCE_PREFIX = "campusbrain://documents/"
RESOURCE_PAGE = 50

# JSON-RPC error codes.
PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = (
    -32700, -32600, -32601, -32602, -32603,
)
RESOURCE_NOT_FOUND = -32002

# Tool calls run here so a slow call can be abandoned at the deadline. Each
# call opens its own session: a Session must not cross threads.
_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="mcp-tool")


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


# --- tools ---------------------------------------------------------------------


class SearchArgs(BaseModel):
    query: str = Field(min_length=1, max_length=2000, description="What to look for.")
    top_k: int = Field(default=5, ge=1, le=20, description="How many passages to return.")
    mode: str = Field(default="hybrid", pattern="^(semantic|keyword|hybrid)$",
                      description="hybrid (default), semantic or keyword.")


class ListArgs(BaseModel):
    status: str = Field(default="processed", pattern="^(processed|pending|processing|failed)$",
                        description="processed (searchable, default), pending, processing or failed.")
    limit: int = Field(default=50, ge=1, le=200)
    offset: int = Field(default=0, ge=0)


class ReadArgs(BaseModel):
    document_id: int = Field(ge=1)
    page_from: int | None = Field(default=None, ge=1)
    page_to: int | None = Field(default=None, ge=1)


def _run_search(db: Session, org_id: int, a: SearchArgs) -> dict:
    hits = knowledge_read.search(db, org_id, a.query, a.top_k, a.mode)
    return {"hits": [
        {"document_id": h["document_id"], "page_number": h["page_number"], "chunk_id": h["chunk_id"],
         "score": float(h["score"]), "text": h["text"]}
        for h in hits
    ]}


def _run_list(db: Session, org_id: int, a: ListArgs) -> dict:
    docs, total = knowledge_read.list_documents(db, org_id, status=DocumentStatus(a.status),
                                                limit=a.limit, offset=a.offset)
    return {"total": total, "documents": [
        {"document_id": d.id, "filename": d.filename, "status": d.status.value, "page_count": d.page_count,
         "uri": f"{RESOURCE_PREFIX}{d.id}"}
        for d in docs
    ]}


def _run_read(db: Session, org_id: int, a: ReadArgs) -> dict:
    doc = knowledge_read.document_text(db, org_id, a.document_id, a.page_from, a.page_to)
    return doc.model_dump()


@dataclass(frozen=True)
class Tool:
    name: str
    title: str
    description: str
    scope: str
    args: type[BaseModel]
    run: Callable[[Session, int, Any], dict]
    output_schema: dict

    def descriptor(self) -> dict:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": self.args.model_json_schema(),
            "outputSchema": self.output_schema,
            "annotations": {"readOnlyHint": True, "destructiveHint": False,
                            "idempotentHint": True, "openWorldHint": False},
        }


_HIT = {"type": "object", "properties": {
    "document_id": {"type": "integer"}, "page_number": {"type": "integer"},
    "chunk_id": {"type": "integer"}, "score": {"type": "number"}, "text": {"type": "string"}},
    "required": ["document_id", "page_number", "text"]}

TOOLS: dict[str, Tool] = {t.name: t for t in (
    Tool("search", "Search the knowledge base",
         "Find the passages most relevant to a query in this organization's documents. "
         "Returns passages with their document id and page number.",
         service_keys.SEARCH, SearchArgs, _run_search,
         {"type": "object", "properties": {"hits": {"type": "array", "items": _HIT}}, "required": ["hits"]}),
    Tool("list_documents", "List documents",
         "List the documents in this organization's knowledge base (processed ones by default), "
         "with page counts.",
         service_keys.DOCUMENTS_READ, ListArgs, _run_list,
         {"type": "object", "properties": {"total": {"type": "integer"}, "documents": {"type": "array", "items": {
             "type": "object", "properties": {"document_id": {"type": "integer"}, "filename": {"type": "string"},
                                              "status": {"type": "string"},
                                              "page_count": {"type": ["integer", "null"]}, "uri": {"type": "string"}}}}},
          "required": ["total", "documents"]}),
    Tool("read_document", "Read a document",
         "Return a document's full text page by page. For a long document, request a page range.",
         service_keys.DOCUMENTS_READ, ReadArgs, _run_read,
         {"type": "object", "properties": {
             "document_id": {"type": "integer"}, "filename": {"type": "string"},
             "page_count": {"type": ["integer", "null"]},
             "pages": {"type": "array", "items": {"type": "object", "properties": {
                 "page_number": {"type": "integer"}, "text": {"type": "string"}}}}},
          "required": ["document_id", "filename", "pages"]}),
)}


def _call_with_deadline(fn: Callable[[Session], dict]) -> dict:
    """Run `fn` on its own session, abandoning it at the deadline.

    The abandoned thread is not killed (Python cannot), so the session also
    gets a statement timeout: a runaway query is cancelled by Postgres at
    about the same moment the caller is answered."""
    timeout = settings.mcp_tool_timeout_seconds

    def job() -> dict:
        db = SessionLocal()
        try:
            if db.bind is not None and db.bind.dialect.name == "postgresql":
                db.execute(text(f"SET statement_timeout = {int(timeout * 1000)}"))
            return fn(db)
        finally:
            db.close()

    future = _pool.submit(job)
    try:
        return future.result(timeout=timeout)
    except FutureTimeout:
        future.cancel()
        raise TimeoutError(f"timed out after {timeout:g}s") from None


def _tool_result(payload: dict) -> dict:
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
            "structuredContent": payload, "isError": False}


def _tool_error(message: str) -> dict:
    return {"content": [{"type": "text", "text": message}], "isError": True}


# --- methods -------------------------------------------------------------------


def _initialize(params: dict, _p: SearchPrincipal, _db: Session) -> dict:
    asked = params.get("protocolVersion")
    version = asked if asked in SUPPORTED_VERSIONS else LATEST_VERSION
    return {
        "protocolVersion": version,
        "capabilities": {"tools": {"listChanged": False},
                         "resources": {"subscribe": False, "listChanged": False}},
        "serverInfo": SERVER_INFO,
        "instructions": INSTRUCTIONS,
    }


def _tools_list(_params: dict, p: SearchPrincipal, _db: Session) -> dict:
    return {"tools": [t.descriptor() for t in TOOLS.values() if t.scope in p.scopes]}


def _tools_call(params: dict, p: SearchPrincipal, db: Session) -> dict:
    name = params.get("name")
    tool = TOOLS.get(name) if isinstance(name, str) else None
    if tool is None or tool.scope not in p.scopes:
        # Same answer for "no such tool" and "not yours": the list a key
        # sees is the set of tools that exist for it.
        raise RpcError(INVALID_PARAMS, f"Unknown tool: {name}")
    started = time.perf_counter()
    raw_args = params.get("arguments") or {}
    ok, error = False, None
    try:
        try:
            args = tool.args.model_validate(raw_args)
        except ValidationError as e:
            # A tool-execution error, not a protocol error: the model reading
            # it can correct its arguments (spec 2025-11-25).
            error = "Invalid arguments: " + "; ".join(
                f"{'.'.join(map(str, x['loc'])) or 'arguments'}: {x['msg']}" for x in e.errors())
            return _tool_error(error)
        try:
            payload = _call_with_deadline(lambda s: tool.run(s, p.org_id, args))
        except knowledge_read.DocumentNotFound:
            error = f"Document {raw_args.get('document_id')} not found."
            return _tool_error(error)
        except knowledge_read.DocumentTooLarge as e:
            error = str(e)
            return _tool_error(error)
        except TimeoutError as e:
            error = f"{tool.name} {e}."
            return _tool_error(error)
        except Exception as e:  # never leak a stack trace to the client
            logger.exception("mcp tool %s failed", tool.name)
            error = f"{tool.name} failed ({type(e).__name__})."
            return _tool_error(error)
        ok = True
        return _tool_result(payload)
    finally:
        _audit(db, p, "mcp.tool_call", tool.name, raw_args, ok, error, started)


def _resources_list(params: dict, p: SearchPrincipal, db: Session) -> dict:
    if service_keys.DOCUMENTS_READ not in p.scopes:
        return {"resources": []}
    try:
        offset = int(params.get("cursor") or 0)
    except (TypeError, ValueError):
        raise RpcError(INVALID_PARAMS, "Invalid cursor") from None
    docs, total = knowledge_read.list_documents(db, p.org_id, status=DocumentStatus.PROCESSED,
                                                limit=RESOURCE_PAGE, offset=max(offset, 0))
    result: dict[str, Any] = {"resources": [
        {"uri": f"{RESOURCE_PREFIX}{d.id}", "name": d.filename, "title": d.filename, "mimeType": "text/plain",
         "description": f"{d.page_count or '?'} pages"}
        for d in docs
    ]}
    if offset + len(docs) < total:
        result["nextCursor"] = str(offset + len(docs))
    return result


def _resource_templates(_params: dict, p: SearchPrincipal, _db: Session) -> dict:
    if service_keys.DOCUMENTS_READ not in p.scopes:
        return {"resourceTemplates": []}
    return {"resourceTemplates": [{
        "uriTemplate": RESOURCE_PREFIX + "{document_id}", "name": "document",
        "title": "Document text", "mimeType": "text/plain",
        "description": "The full text of one document, page by page.",
    }]}


def _resources_read(params: dict, p: SearchPrincipal, db: Session) -> dict:
    uri = params.get("uri")
    started = time.perf_counter()
    if (service_keys.DOCUMENTS_READ not in p.scopes or not isinstance(uri, str)
            or not uri.startswith(RESOURCE_PREFIX) or not uri[len(RESOURCE_PREFIX):].isdigit()):
        raise RpcError(RESOURCE_NOT_FOUND, "Resource not found", {"uri": uri})
    document_id = int(uri[len(RESOURCE_PREFIX):])
    ok, error = False, None
    try:
        try:
            doc = _call_with_deadline(lambda s: knowledge_read.document_text(s, p.org_id, document_id).model_dump())
        except knowledge_read.DocumentNotFound:
            error = "not found"
            raise RpcError(RESOURCE_NOT_FOUND, "Resource not found", {"uri": uri}) from None
        except knowledge_read.DocumentTooLarge as e:
            error = str(e)
            raise RpcError(INTERNAL_ERROR, f"{e} Use the read_document tool with a page range.") from None
        except TimeoutError as e:
            error = str(e)
            raise RpcError(INTERNAL_ERROR, f"Reading {uri} {e}.") from None
        ok = True
        body = "\n\n".join(f"[page {pg['page_number']}]\n{pg['text']}" for pg in doc["pages"])
        return {"contents": [{"uri": uri, "mimeType": "text/plain", "text": body}]}
    finally:
        _audit(db, p, "mcp.resource_read", uri, {}, ok, error, started)


def _ping(_params: dict, _p: SearchPrincipal, _db: Session) -> dict:
    return {}


METHODS: dict[str, Callable[[dict, SearchPrincipal, Session], dict]] = {
    "initialize": _initialize,
    "ping": _ping,
    "tools/list": _tools_list,
    "tools/call": _tools_call,
    "resources/list": _resources_list,
    "resources/templates/list": _resource_templates,
    "resources/read": _resources_read,
}


def _audit(db: Session, p: SearchPrincipal, action: str, name: str, args: dict, ok: bool,
           error: str | None, started: float) -> None:
    detail = {"name": name, "ok": ok, "ms": round((time.perf_counter() - started) * 1000),
              "service_key_id": p.service_key_id}
    if isinstance(args, dict) and args:
        # Arguments are kept short: a query is useful for debugging; a whole
        # document body never belongs in an audit row.
        detail["arguments"] = {k: (v[:200] if isinstance(v, str) else v) for k, v in list(args.items())[:6]}
    if error:
        detail["error"] = error[:300]
    try:
        audit_service.record(db, org_id=p.org_id, user_id=None, action=action,
                             resource_type="mcp", resource_id=name[:100], detail=detail)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("could not audit an MCP call")


# --- transport -----------------------------------------------------------------


def _check_origin(origin: str | None) -> None:
    """The spec requires an Origin check on HTTP servers (DNS rebinding):
    a browser page must not drive this endpoint. Machine clients send no
    Origin and pass."""
    if origin is None:
        return
    allowed = settings.cors_origins
    if "*" in allowed or origin in allowed:
        return
    raise HTTPException(status_code=403, detail="Origin not allowed")


def _principal(db: Session, x_api_key: str | None) -> SearchPrincipal:
    if not service_keys.looks_like_service_key(x_api_key):
        raise HTTPException(status_code=401, detail="A CampusBrain service key (X-API-Key: cbk_...) is required",
                            headers={"WWW-Authenticate": 'ApiKey header="X-API-Key"'})
    # scope=None: each method checks the scope it needs.
    return _org_key_principal(db, x_api_key or "", None)


def _rpc_error(msg_id: Any, code: int, message: str, data: Any = None) -> JSONResponse:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return JSONResponse({"jsonrpc": "2.0", "id": msg_id, "error": error})


@router.post("/mcp")
@limiter.limit("120/minute")
async def mcp_post(
    request: Request,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    origin: str | None = Header(default=None),
    protocol_version: str | None = Header(default=None, alias="MCP-Protocol-Version"),
    db: Session = Depends(get_db),
):
    _check_origin(origin)
    if protocol_version is not None and protocol_version not in SUPPORTED_VERSIONS:
        return JSONResponse(status_code=400, content={"jsonrpc": "2.0", "id": None, "error": {
            "code": INVALID_REQUEST, "message": f"Unsupported MCP-Protocol-Version: {protocol_version}",
            "data": {"supported": list(SUPPORTED_VERSIONS)}}})

    try:
        message = json.loads(await request.body())
    except (ValueError, UnicodeDecodeError):
        return JSONResponse(status_code=400, content={"jsonrpc": "2.0", "id": None,
                                                      "error": {"code": PARSE_ERROR, "message": "Parse error"}})
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        # Includes JSON-RPC batches, which the protocol no longer allows.
        return JSONResponse(status_code=400, content={"jsonrpc": "2.0", "id": None,
                                                      "error": {"code": INVALID_REQUEST, "message": "Invalid Request"}})

    principal = _principal(db, x_api_key)

    if "method" not in message or "id" not in message:
        # A notification (e.g. notifications/initialized) or a response to a
        # server request (this server sends none): accepted, nothing to say.
        return Response(status_code=202)

    msg_id, method = message["id"], message["method"]
    params = message.get("params") or {}
    handler = METHODS.get(method) if isinstance(method, str) else None
    if handler is None:
        return _rpc_error(msg_id, METHOD_NOT_FOUND, f"Method not found: {method}")
    if not isinstance(params, dict):
        return _rpc_error(msg_id, INVALID_PARAMS, "params must be an object")
    try:
        # Sync handlers on a threadpool, as FastAPI runs sync endpoints.
        from starlette.concurrency import run_in_threadpool

        result = await run_in_threadpool(handler, params, principal, db)
    except RpcError as e:
        return _rpc_error(msg_id, e.code, e.message, e.data)
    except Exception:
        logger.exception("mcp method %s failed", method)
        return _rpc_error(msg_id, INTERNAL_ERROR, "Internal error")
    return JSONResponse({"jsonrpc": "2.0", "id": msg_id, "result": result})


@router.get("/mcp")
def mcp_get():
    # No server-initiated stream: this server never sends requests or
    # notifications of its own. 405 is the spec's answer for that.
    return Response(status_code=405, headers={"Allow": "POST"})


@router.delete("/mcp")
def mcp_delete():
    # Stateless: there is no session to terminate.
    return Response(status_code=405, headers={"Allow": "POST"})
