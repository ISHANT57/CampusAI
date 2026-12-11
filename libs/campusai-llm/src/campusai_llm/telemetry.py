"""Traces and metrics shared by both services (M-34).

THE LIBRARY RULE: this module needs only `opentelemetry-api` and
`prometheus_client`, and works without either. Without the API package every
span is a no-op; without prometheus_client every metric is. Which exporter
runs, if any, is the application's decision (`setup()`), made once at
start-up from the standard OTEL_* environment variables.

TENANT LABELS. Prometheus stores one series per label combination, so a label
fed from user-controlled or unbounded values is a memory leak with extra
steps. `tenant` is an organisation id, bounded by construction: the first
`TENANT_LABEL_LIMIT` distinct ids keep their own series, every later one is
"other", and "none" means no tenant (anonymous, health checks). A campus
deployment has a handful of organisations, so in practice every tenant is
visible.

HTTP ROUTES are the route TEMPLATE (/api/v1/runs/{run_id}), never the raw
path, for the same reason.

PRIVACY. Spans carry ids, sizes, durations, outcomes and model names. Never
prompt text, answers, document content or keys: traces leave the process.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import logging
import os
import threading
import time
from collections.abc import Callable, Iterator, Mapping, MutableMapping
from typing import Any, TypeVar

F = TypeVar("F", bound=Callable[..., Any])

logger = logging.getLogger(__name__)

try:  # the API alone: no SDK, no exporter, no network
    from opentelemetry import propagate as _propagate
    from opentelemetry import trace as _trace
    from opentelemetry.trace import Status, StatusCode
except ImportError:  # pragma: no cover - exercised only without the package
    _trace = None  # type: ignore[assignment]
    _propagate = None  # type: ignore[assignment]

try:
    import prometheus_client as _prom
except ImportError:  # pragma: no cover
    _prom = None  # type: ignore[assignment]


# --- tenant -------------------------------------------------------------------

class TenantScope:
    """A per-request holder for the tenant, shared by every context COPY.

    FastAPI runs sync dependencies and sync endpoints in a thread pool, each
    on a copy of the request's context: a ContextVar SET in an auth
    dependency is invisible to the endpoint and to the middleware. A holder
    put in the context by the middleware is the same object in every copy,
    so setting its attribute is seen everywhere. (CampusBrain's request log
    recorded tenant_id null for every authenticated request until M-34.)
    """

    __slots__ = ("tenant",)

    def __init__(self, tenant: str | int | None = None) -> None:
        self.tenant = tenant


tenant_var: contextvars.ContextVar[TenantScope | str | int | None] = contextvars.ContextVar(
    "campusai_tenant", default=None)


def open_tenant_scope() -> contextvars.Token:
    """Start a request: a fresh holder. Reset with tenant_var.reset(token)."""
    return tenant_var.set(TenantScope())


def set_tenant(tenant: str | int | None) -> None:
    """Record the caller's tenant: in the request's holder when there is one
    (visible to every copy of the context), else in this context."""
    current = tenant_var.get()
    if isinstance(current, TenantScope):
        current.tenant = tenant
    else:
        tenant_var.set(tenant)


def get_tenant() -> str | int | None:
    current = tenant_var.get()
    return current.tenant if isinstance(current, TenantScope) else current


class TenantLabels:
    """Maps tenant ids to a bounded set of label values."""

    def __init__(self, limit: int = 50) -> None:
        self.limit = limit
        self._seen: set[str] = set()
        self._lock = threading.Lock()

    def __call__(self, tenant: str | int | None) -> str:
        if tenant is None or tenant == "":
            return "none"
        value = str(tenant)
        with self._lock:
            if value in self._seen:
                return value
            if len(self._seen) < self.limit:
                self._seen.add(value)
                return value
        return "other"

    def reset(self, limit: int | None = None) -> None:
        with self._lock:
            self._seen.clear()
            if limit is not None:
                self.limit = limit


tenant_label = TenantLabels(int(os.environ.get("TENANT_LABEL_LIMIT", "50")))


def current_tenant() -> str:
    return tenant_label(get_tenant())


# --- metrics ------------------------------------------------------------------

# Buckets in seconds: requests from ~5 ms, model calls up to two minutes.
LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120)


class _Noop:
    def labels(self, *_a: Any, **_k: Any) -> _Noop:
        return self

    def inc(self, *_a: Any, **_k: Any) -> None: ...
    def dec(self, *_a: Any, **_k: Any) -> None: ...
    def set(self, *_a: Any, **_k: Any) -> None: ...
    def observe(self, *_a: Any, **_k: Any) -> None: ...

    def set_function(self, *_a: Any, **_k: Any) -> None: ...


_registered: dict[str, Any] = {}
_reg_lock = threading.Lock()


def _metric(kind: str, name: str, doc: str, labels: tuple[str, ...], **kw: Any) -> Any:
    """Create a metric once per process (module reloads in tests would
    otherwise raise 'Duplicated timeseries')."""
    if _prom is None:
        return _Noop()
    with _reg_lock:
        if name not in _registered:
            cls = {"counter": _prom.Counter, "histogram": _prom.Histogram, "gauge": _prom.Gauge}[kind]
            _registered[name] = cls(name, doc, labels, **kw)
        return _registered[name]


def counter(name: str, doc: str, labels: tuple[str, ...]) -> Any:
    return _metric("counter", name, doc, labels)


def histogram(name: str, doc: str, labels: tuple[str, ...], buckets: tuple[float, ...] = LATENCY_BUCKETS) -> Any:
    return _metric("histogram", name, doc, labels, buckets=buckets)


def gauge(name: str, doc: str, labels: tuple[str, ...] = ()) -> Any:
    return _metric("gauge", name, doc, labels)


HTTP_REQUESTS = counter("campusai_http_requests_total", "HTTP requests handled.",
                        ("method", "route", "status", "tenant"))
HTTP_LATENCY = histogram("campusai_http_request_duration_seconds", "HTTP request duration.",
                         ("method", "route", "tenant"))
LLM_CALLS = counter("campusai_llm_calls_total",
                    "Model requests by outcome (ok, transient, permanent, circuit_open).",
                    ("provider", "model", "outcome", "tenant"))
LLM_LATENCY = histogram("campusai_llm_call_duration_seconds", "One logical model call, retries included.",
                        ("provider", "model", "operation"))
LLM_TTFT = histogram("campusai_llm_time_to_first_token_seconds", "Streaming: request sent to first text.",
                     ("provider", "model"))
LLM_TOKENS = counter("campusai_llm_tokens_total", "Tokens reported by the provider.",
                     ("provider", "model", "kind", "tenant"))


def observe_http(method: str, route: str, status: int, seconds: float, tenant: str | int | None) -> None:
    t = tenant_label(tenant)
    HTTP_REQUESTS.labels(method, route, str(status), t).inc()
    HTTP_LATENCY.labels(method, route, t).observe(seconds)


# --- traces -------------------------------------------------------------------

def tracer(name: str = "campusai") -> Any:
    if _trace is None:
        return None
    return _trace.get_tracer(name)


@contextlib.contextmanager
def span(name: str, attributes: Mapping[str, Any] | None = None, *, tracer_name: str = "campusai") -> Iterator[Any]:
    """A span when tracing is configured, otherwise nothing. Exceptions are
    recorded on the span and re-raised."""
    t = tracer(tracer_name)
    if t is None:
        yield None
        return
    attrs = {k: v for k, v in (attributes or {}).items() if v is not None}
    with t.start_as_current_span(name, attributes=attrs) as s:
        yield s


def traced(name: str) -> Callable[[F], F]:
    """Decorator: the function's call is one span (no arguments recorded)."""
    def deco(fn: F) -> F:
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            with span(name):
                return fn(*args, **kwargs)
        return wrapper  # type: ignore[return-value]
    return deco


def set_attributes(s: Any, attributes: Mapping[str, Any]) -> None:
    if s is not None:
        s.set_attributes({k: v for k, v in attributes.items() if v is not None})


def mark_error(s: Any, exc: BaseException) -> None:
    if s is not None and _trace is not None:
        s.record_exception(exc)
        s.set_status(Status(StatusCode.ERROR, type(exc).__name__))


def inject_headers(headers: MutableMapping[str, str]) -> MutableMapping[str, str]:
    """Add W3C traceparent (and tracestate) for the CURRENT span, so the next
    service continues this trace. Only for our own services: model vendors
    get no trace headers."""
    if _propagate is not None:
        _propagate.inject(headers)
    return headers


# --- model calls ----------------------------------------------------------------

class LLMCall:
    """One logical model call (all its retries), as a span plus metrics.

    Used by ResilientProvider; `attempt()` records each request's outcome.

    The span is started, never made CURRENT: a streaming call lives across a
    generator's yields, and a context attached in one frame and detached in
    another is an error in OpenTelemetry. Nothing nests under a model call,
    so nothing needs it to be current; its parent is whatever was current
    when the call began (the run or request span).
    """

    def __init__(self, provider: str, model: str, operation: str) -> None:
        self.provider, self.model, self.operation = provider, model, operation
        self.started = time.perf_counter()
        self.tenant = current_tenant()
        t = tracer()
        self.span = None if t is None else t.start_span(f"llm.{operation}", attributes={
            "gen_ai.system": provider, "gen_ai.request.model": model, "gen_ai.operation.name": operation,
        })
        self.ended = False
        self.attempts = 0
        self.first_token_at: float | None = None

    def attempt(self, outcome: str, error: BaseException | None = None) -> None:
        self.attempts += 1 if outcome != "circuit_open" else 0
        LLM_CALLS.labels(self.provider, self.model, outcome, self.tenant).inc()
        if self.span is not None and outcome != "ok":
            self.span.add_event("llm.attempt_failed", {"outcome": outcome,
                                                       "error.type": type(error).__name__ if error else ""})

    def first_token(self) -> None:
        if self.first_token_at is None:
            self.first_token_at = time.perf_counter()
            LLM_TTFT.labels(self.provider, self.model).observe(self.first_token_at - self.started)

    def usage(self, prompt_tokens: int | None, completion_tokens: int | None) -> None:
        if prompt_tokens:
            LLM_TOKENS.labels(self.provider, self.model, "input", self.tenant).inc(prompt_tokens)
        if completion_tokens:
            LLM_TOKENS.labels(self.provider, self.model, "output", self.tenant).inc(completion_tokens)
        set_attributes(self.span, {"gen_ai.usage.input_tokens": prompt_tokens,
                                   "gen_ai.usage.output_tokens": completion_tokens})

    def end(self, error: BaseException | None = None) -> None:
        if self.ended:
            return
        self.ended = True
        LLM_LATENCY.labels(self.provider, self.model, self.operation).observe(time.perf_counter() - self.started)
        set_attributes(self.span, {"campusai.llm.attempts": self.attempts})
        if error is not None:
            mark_error(self.span, error)
        if self.span is not None:
            self.span.end()


# --- application set-up ------------------------------------------------------------

_setup_done = False


def setup(service_name: str, *, metrics_port: int = 0, metrics_addr: str = "0.0.0.0") -> dict[str, Any]:
    """Configure exporters for this process. Call once, at start-up.

    Tracing: on when OTEL_EXPORTER_OTLP_ENDPOINT (or ..._TRACES_ENDPOINT) is
    set, sent over OTLP/HTTP in a background batch; needs opentelemetry-sdk
    and opentelemetry-exporter-otlp-proto-http. OTEL_TRACES_SAMPLER and
    OTEL_TRACES_SAMPLER_ARG are honoured by the SDK.

    Metrics: on when metrics_port > 0, served on THAT port, separate from the
    API, so it is reachable inside the deployment's network and never
    published with the API (compose publishes only the API ports; Render
    exposes only $PORT).
    """
    global _setup_done
    status: dict[str, Any] = {"tracing": False, "metrics_port": None}
    if _setup_done:
        return status
    _setup_done = True

    endpoint = os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT") or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
    if endpoint and _trace is not None:
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor

            provider = TracerProvider(resource=Resource.create({
                "service.name": os.environ.get("OTEL_SERVICE_NAME") or service_name,
                "service.version": os.environ.get("CAMPUSAI_VERSION") or "dev",
            }))
            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
            _trace.set_tracer_provider(provider)
            status["tracing"] = True
        except ImportError as e:
            logger.warning("tracing requested but the OpenTelemetry SDK is not installed: %s", e)

    if metrics_port and _prom is not None:
        _prom.start_http_server(metrics_port, addr=metrics_addr)
        status["metrics_port"] = metrics_port
    return status


def instrument_fastapi(app: Any, *, excluded_urls: str = "/health,/health/deps,/health/ready,/health/storage") -> bool:
    """Server spans for every request (W3C context extracted from the
    headers). No-op without the instrumentation package or without tracing."""
    if _trace is None or not (os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
                              or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")):
        return False
    try:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    except ImportError:
        return False
    FastAPIInstrumentor.instrument_app(app, excluded_urls=excluded_urls)
    return True


def instrument_sqlalchemy(engine: Any) -> bool:
    if _trace is None or not (os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
                              or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")):
        return False
    try:
        from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
    except ImportError:
        return False
    SQLAlchemyInstrumentor().instrument(engine=engine)
    return True
