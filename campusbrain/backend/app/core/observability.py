"""Request correlation and structured logging.

The request id lives in a ContextVar rather than being threaded through every
call signature: it is ambient request state that no business function needs
to know about, and passing it explicitly would touch rag_service,
retrieval_service and vector_store to carry a value none of them use.

ContextVar (not threading.local) because FastAPI runs async endpoints on an
event loop and sync ones in a threadpool; ContextVar is correct under both,
and copy_context() means a value set in the middleware is visible inside a
BackgroundTask spawned from the same request.
"""

import contextvars
import json
import logging

from campusai_llm import telemetry

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")

# Same ambient-state argument as request_id: the caller is recorded once, by
# whichever auth dependency resolved it, and read by the http_request log line
# and the metrics (M-34). Threading it through every endpoint signature would
# couple layers to values none of them use.
#
# A HOLDER in the ContextVar, not the ids themselves (M-34 fix). FastAPI runs
# sync dependencies and sync endpoints in a thread pool, each on a COPY of
# the request's context, so a ContextVar set in an auth dependency never
# reached the middleware: the log line said tenant_id null for every
# authenticated request. The middleware opens one holder per request; every
# copy of the context shares that object, so filling it in is seen
# everywhere.
#
# int | None rather than a sentinel: anonymous chat genuinely has no user
# (ADR-008) and a service API key genuinely has no user row, so "absent" is
# a real, meaningful value here -- not a missing one.


class RequestCaller:
    __slots__ = ("tenant_id", "user_id")

    def __init__(self) -> None:
        self.tenant_id: int | None = None
        self.user_id: int | None = None


caller_var: contextvars.ContextVar[RequestCaller | None] = contextvars.ContextVar("caller", default=None)


def open_caller_scope() -> tuple[contextvars.Token, contextvars.Token]:
    """A fresh, empty caller for this request (and the telemetry tenant).
    Close with close_caller_scope(tokens)."""
    return caller_var.set(RequestCaller()), telemetry.open_tenant_scope()


def close_caller_scope(tokens: tuple[contextvars.Token, contextvars.Token]) -> None:
    caller_var.reset(tokens[0])
    telemetry.tenant_var.reset(tokens[1])


def set_caller(*, tenant_id: int | None, user_id: int | None = None) -> None:
    caller = caller_var.get()
    if caller is not None:
        caller.tenant_id, caller.user_id = tenant_id, user_id
    telemetry.set_tenant(tenant_id)


def current_caller() -> tuple[int | None, int | None]:
    caller = caller_var.get()
    return (caller.tenant_id, caller.user_id) if caller is not None else (None, None)


class RequestIdFilter(logging.Filter):
    """Inject the current request id into every record.

    A Filter rather than a custom Logger: this way third-party libraries' log
    records -- and main.py's existing logging.exception on the 500 path --
    pick up the id without any of them knowing it exists.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        return True


class JsonFormatter(logging.Formatter):
    """One JSON object per line, to stdout.

    stdout, never a file: Render's filesystem is ephemeral with no persistent
    disk, so a log file is deleted on every deploy and invisible to the
    platform's log stream.
    """

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "request_id": getattr(record, "request_id", "-"),
            "msg": record.getMessage(),
        }
        # Anything passed as logger.info("...", extra={"event": {...}}) is
        # merged in flat, so queries filter on top-level keys.
        if hasattr(record, "event"):
            payload.update(record.event)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        # json.dumps, not string interpolation: this is what makes a
        # newline inside request_id (client-supplied) land inside a JSON
        # string value instead of splitting the line -- log injection is
        # structurally impossible here, not merely avoided by convention.
        return json.dumps(payload, default=str)


def configure_logging(level: int = logging.INFO) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    handler.addFilter(RequestIdFilter())

    root = logging.getLogger()
    root.handlers.clear()  # uvicorn installs its own; replace it
    root.addHandler(handler)
    root.setLevel(level)
