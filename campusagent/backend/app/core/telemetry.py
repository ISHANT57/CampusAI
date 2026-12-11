"""The agent's traces and metrics (M-34), on campusai_llm.telemetry.

TRACE SHAPE. One trace per run attempt:

    POST /api/v1/runs                (server span, FastAPI instrumentation)
      agent.run                      run id, mode, tenant, outcome
        llm.complete                 each model call (library)
        agent.tool knowledge_search  each tool call
          POST /api/v1/search        CampusBrain's server span (traceparent)
            brain.retrieve ...       Brain's own spans and SQL

A run picked up by the dispatcher (queued, or resumed after a restart) has
no request around it, so its agent.run is the root of its own trace.

METRICS (Prometheus, on METRICS_PORT): HTTP (library), model calls
(library), and the run-level ones below. `tenant` is the run's tenant id,
bounded by TenantLabels.
"""

from __future__ import annotations

import logging
import time

from campusai_llm import telemetry
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from app.core.config import get_settings

logger = logging.getLogger(__name__)

RUNS_FINISHED = telemetry.counter(
    "campusai_agent_runs_total", "Run attempts by how they ended.", ("mode", "status", "tenant"))
RUN_DURATION = telemetry.histogram(
    "campusai_agent_run_duration_seconds", "One run attempt, claim to end.", ("mode", "status"))
TOOL_CALLS = telemetry.counter(
    "campusai_agent_tool_calls_total", "Tool calls by outcome (ok, failed, unavailable).", ("tool", "outcome"))
TOOL_LATENCY = telemetry.histogram(
    "campusai_agent_tool_duration_seconds", "Tool call duration.", ("tool",))
SLOTS_IN_USE = telemetry.gauge("campusai_agent_run_slots_in_use", "Admission slots reserved in this process.")
SLOTS_CAPACITY = telemetry.gauge("campusai_agent_run_slots_capacity", "Admission slots in this process.")
QUEUED = telemetry.gauge("campusai_agent_runs_queued", "Runs waiting in the durable queue (all processes).")
STREAMS_OPEN = telemetry.gauge("campusai_agent_streams_open", "Open run event streams (SSE) in this process.")


def _queued() -> float:
    from app.core.database import SessionLocal
    from app.core.run_queue import queued_count

    try:
        with SessionLocal() as db:
            return float(queued_count(db))
    except Exception:  # noqa: BLE001 - a scrape must never fail on the DB
        return float("nan")


def setup(app) -> dict:
    """Exporters, instrumentation and gauges. Called once from main."""
    from app.core.database import engine
    from app.core.run_slots import run_slots, stream_slots

    settings = get_settings()
    status = telemetry.setup("campusagent", metrics_port=settings.metrics_port)
    status["fastapi"] = telemetry.instrument_fastapi(app)
    status["sqlalchemy"] = telemetry.instrument_sqlalchemy(engine)
    SLOTS_IN_USE.set_function(lambda: run_slots.in_use)
    SLOTS_CAPACITY.set_function(lambda: run_slots.capacity)
    QUEUED.set_function(_queued)
    STREAMS_OPEN.set_function(lambda: stream_slots.open_count)
    if status["tracing"] or status["metrics_port"]:
        logger.info("telemetry: %s", status)
    return status


class HTTPMetricsMiddleware(BaseHTTPMiddleware):
    """Request count and latency by route TEMPLATE. For the SSE stream the
    duration ends when the response starts, not when the stream closes."""

    async def dispatch(self, request: Request, call_next) -> Response:
        started = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            route = request.scope.get("route")
            template = getattr(route, "path", None) or "unmatched"
            telemetry.observe_http(request.method, template, status, time.perf_counter() - started,
                                   get_settings().default_tenant_id)


def run_finished(mode: str, status: str, tenant: int | None, seconds: float) -> None:
    RUNS_FINISHED.labels(mode, status, telemetry.tenant_label(tenant)).inc()
    RUN_DURATION.labels(mode, status).observe(seconds)


def tool_finished(tool: str, ok: bool, unavailable: bool, seconds: float) -> None:
    outcome = "ok" if ok else "unavailable" if unavailable else "failed"
    TOOL_CALLS.labels(tool, outcome).inc()
    TOOL_LATENCY.labels(tool).observe(seconds)
