"""FastAPI application.

Thin by design. The agent is a library (`app.agent.loop`); this exposes it over
HTTP and does nothing else clever.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from app.api.v1.health import router as health_router
from app.api.v1.identity_dep import router as identity_router
from app.api.v1.providers import router as providers_router
from app.api.v1.runs import router as runs_router
from app.core.config import get_settings
from app.core.logging import configure_logging
from app.core.rate_limit import limiter
from app.core.request_id import RequestIDMiddleware
from app.core.security_headers import SecurityHeadersMiddleware
from app.core.telemetry import HTTPMetricsMiddleware
from app.core.telemetry import setup as setup_telemetry

settings = get_settings()
configure_logging(settings.log_level)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Reap on startup: a run left `running` by the process this one is
    # replacing would otherwise stay that way forever, indistinguishable from
    # one still thinking. Startup is exactly when that has just happened.
    from app.core.database import SessionLocal
    from app.core.reaper import reap_stale_runs

    db = SessionLocal()
    try:
        if reaped := reap_stale_runs(db):
            logger.warning("startup: reaped %s abandoned run(s)", reaped)
    except Exception as e:  # noqa: BLE001
        # Never block startup on housekeeping. A database blip at boot must not
        # take the service down — /health is deliberately dependency-free for
        # the same reason.
        logger.error("startup reaper failed: %s", e)
    finally:
        db.close()

    # The durable queue's dispatcher (M-18): runs queued while every slot was
    # busy, and runs a previous process put back on the queue, start here.
    from app.agent.worker import dispatcher
    if settings.run_dispatcher_enabled:
        dispatcher.start()

    reaper = asyncio.create_task(_periodic_reaper())
    renewer = asyncio.create_task(_lease_renewer())
    try:
        yield
    finally:
        reaper.cancel()
        renewer.cancel()
        await _interrupt_active_runs()


async def _periodic_reaper() -> None:
    """Reap on an interval, not only at boot (M-16, P1-7). Never reaps a run
    this process is executing, and frees admission slots of runs whose
    background task never started."""
    from starlette.concurrency import run_in_threadpool

    from app.agent.worker import dispatcher
    from app.core.database import SessionLocal
    from app.core.reaper import reap_stale_runs, unstarted_run_ids
    from app.core.run_queue import local_keys
    from app.core.run_slots import run_slots

    def sweep() -> tuple[int, set[int]]:
        db = SessionLocal()
        try:
            # Runs this process is executing, and BYOK runs it holds a key for.
            live = run_slots.active_ids() | local_keys.ids()
            return reap_stale_runs(db, exclude=live), unstarted_run_ids(db, run_slots.active_ids())
        finally:
            db.close()

    while True:
        await asyncio.sleep(settings.reaper_interval_seconds)
        try:
            reaped, unstarted = await run_in_threadpool(sweep)
            for run_id in unstarted:
                run_slots.release(run_id)
            if reaped or unstarted:
                dispatcher.wake()  # requeued runs and freed slots: dispatch now
            if reaped or unstarted:
                logger.warning("periodic reaper: reaped %s run(s), freed %s unstarted slot(s)",
                               reaped, len(unstarted))
        except Exception as e:  # noqa: BLE001 - housekeeping must not crash the app
            logger.error("periodic reaper failed: %s", e)


async def _lease_renewer() -> None:
    """Keep this process's leases alive (M-35): the heartbeat of every run it
    is executing is renewed on an interval, independent of how long the
    current step takes. A process that dies stops renewing, and its runs are
    reaped run_stale_after_seconds later instead of after the 15 minutes a
    step-only heartbeat needed."""
    from starlette.concurrency import run_in_threadpool

    from app.core.database import SessionLocal
    from app.core.reaper import renew_leases
    from app.core.run_slots import run_slots

    def renew() -> int:
        db = SessionLocal()
        try:
            return renew_leases(db, run_slots.active_ids())
        finally:
            db.close()

    while True:
        await asyncio.sleep(settings.lease_renew_seconds)
        try:
            await run_in_threadpool(renew)
        except Exception as e:  # noqa: BLE001 - a database blip must not end the renewer
            logger.error("lease renewal failed: %s", e)


async def _interrupt_active_runs() -> None:
    """Graceful shutdown (M-16, M-18). uvicorn runs this after its own graceful
    period (--timeout-graceful-shutdown in the Dockerfile). No new runs are
    admitted or claimed; loops still running stop at their next step boundary
    and go back on the queue. Any of this process's runs still active here
    (stuck in a long provider call) are released now: trial runs are requeued
    for the next process to resume, BYOK runs are failed (their key is not
    stored)."""
    from starlette.concurrency import run_in_threadpool

    from app.agent.worker import dispatcher, release_this_process_runs
    from app.core.run_slots import run_slots

    run_slots.shutting_down.set()
    await run_in_threadpool(dispatcher.stop)
    try:
        requeued, failed = await run_in_threadpool(release_this_process_runs)
        if requeued or failed:
            logger.warning("shutdown: requeued %s run(s), failed %s that cannot resume", requeued, failed)
    except Exception as e:  # noqa: BLE001
        logger.error("shutdown: could not release in-flight runs: %s", e)


app = FastAPI(
    title="CampusBrain Agent",
    description=(
        "Autonomous agent runtime. Consumes CampusBrain RAG (Project 1) as an "
        "external service. Bring your own AI provider."
    ),
    version="0.1.0",
    lifespan=lifespan,
)

app.state.limiter = limiter
# slowapi's handler is typed for its own exception, not Starlette's generic
# Exception — a known mismatch between the two libraries' stubs, not a bug here.
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)  # type: ignore[arg-type]

# Health is mounted at the root, NOT under /api/v1: platform probes expect a
# stable, unversioned path. Versioning a liveness check means a future /api/v2
# silently breaks the deploy platform's polling.
app.include_router(health_router)
app.include_router(runs_router, prefix="/api/v1")
app.include_router(identity_router, prefix="/api/v1")
app.include_router(providers_router, prefix="/api/v1")

# CORS. The identity cookie must survive a cross-origin browser client (a
# Vercel frontend calling a Render backend), which requires allow_credentials.
#
# Credentialed CORS and allow_origins=["*"] are mutually exclusive — browsers
# reject the combination outright, and the cookie would silently never be sent,
# making every request look like a brand-new visitor. So a wildcard is treated
# as "no browser credentials", and a real deploy MUST set
# CORS_ALLOWED_ORIGINS to the actual frontend origin.
_wildcard = "*" in settings.cors_origins
if _wildcard and settings.cors_origins != ["*"]:
    logger.warning("CORS_ALLOWED_ORIGINS mixes '*' with explicit origins; '*' wins and cookies are disabled")

# Order matters: Starlette's LAST-added middleware runs OUTERMOST, so CORS
# stays last here to wrap everything below it, including error responses from
# security-headers/request-id and from routes themselves — a response missing
# CORS headers is invisible to the browser regardless of its status code.
app.add_middleware(HTTPMetricsMiddleware)
app.add_middleware(RequestIDMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    # Vercel preview deployments get a unique host each time, so an exact
    # allow-list breaks every preview — and it fails as a 404 on the run
    # rather than a CORS error, because the cookie is simply never sent.
    allow_origin_regex=settings.cors_allowed_origin_regex or None,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Idempotency-Key", "Last-Event-ID", "X-Identity", "X-Request-ID"],
    expose_headers=["Idempotent-Replayed", "X-Request-ID"],
    allow_credentials=not _wildcard,
)


# Traces and metrics (M-34): exporters only when configured, see
# app/core/telemetry.py. After the middleware, so the server span wraps it all.
setup_telemetry(app)
