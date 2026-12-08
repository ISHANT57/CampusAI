"""Reject an oversized upload BEFORE its body is read (P1-5).

The upload handler used to `await file.read()` the whole file and only then
compare it with MAX_UPLOAD_SIZE_BYTES -- so a 2 GB upload was parsed, spooled
and pulled into memory on a 512 MiB instance before being refused.

This is a pure ASGI middleware, outermost, so it runs before Starlette parses
the multipart body:

  - no Content-Length  -> 411. Browsers always send one for a FormData upload;
    requiring it is what makes the check complete, because uvicorn (h11) will
    not deliver more body bytes than Content-Length declares.
  - Content-Length > limit -> 413, without reading a byte of the body.

The handler still reads the file in chunks with the same cap, as defence in
depth.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

from app.core.upload_policy import MAX_UPLOAD_SIZE_BYTES

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

# Multipart framing (boundaries, part headers, the collection_id field) on top
# of the file itself.
MULTIPART_OVERHEAD_BYTES = 1024 * 1024
MAX_UPLOAD_BODY_BYTES = MAX_UPLOAD_SIZE_BYTES + MULTIPART_OVERHEAD_BYTES

UPLOAD_PATH = "/api/v1/documents"


async def _reply(send: Send, status: int, detail: str) -> None:
    body = json.dumps({"detail": detail}).encode()
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [(b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"connection", b"close")],
    })
    await send({"type": "http.response.body", "body": body})


class UploadSizeLimitMiddleware:
    def __init__(self, app: ASGIApp, *, max_body_bytes: int = MAX_UPLOAD_BODY_BYTES,
                 path: str = UPLOAD_PATH) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes
        self.path = path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope["method"] != "POST"
            or scope["path"].rstrip("/") != self.path
        ):
            await self.app(scope, receive, send)
            return

        raw = dict(scope["headers"]).get(b"content-length")
        if raw is None:
            await _reply(send, 411, "Content-Length is required for uploads.")
            return
        try:
            length = int(raw)
        except ValueError:
            await _reply(send, 400, "Invalid Content-Length.")
            return
        if length > self.max_body_bytes:
            await _reply(
                send, 413,
                f"File exceeds max size of {MAX_UPLOAD_SIZE_BYTES // (1024 * 1024)} MB.",
            )
            return
        await self.app(scope, receive, send)
