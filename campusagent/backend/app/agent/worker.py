"""Executing claimed runs, and the dispatcher that claims queued ones (M-18).

Two ways a run reaches execute_claimed():

  1. Fast path. POST /runs admitted it with a free slot; the request's
     background task claims exactly that run and executes it. Same latency
     as before the queue existed.
  2. The dispatcher. A thread in every API process that claims the oldest
     queued run whenever a slot is free: runs that arrived while every slot
     was busy, runs put back on the queue by a deploy or a crash, and runs
     whose fast-path task never started (client disconnected before the
     response was sent).

In-process because Render's free tier has no worker dyno. Correct with more
than one process anyway: claiming is SKIP LOCKED (core/run_queue.py).
"""

from __future__ import annotations

import logging
import threading
import time

from campusai_llm import telemetry as otel

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.core.run_queue import BYOK_INTERRUPTED, TRIAL, claim, local_keys, release_for_resume, release_runs
from app.core.run_slots import run_slots
from app.core.telemetry import run_finished
from app.llm.manager import Mode, NoProviderAvailable, RunContext, resolve
from app.models.run import RunStatus
from app.repositories.run_repository import UNSCOPED, RunRepository

logger = logging.getLogger(__name__)


def resolution_for(run):
    """The provider for a claimed run, or None if it cannot be served here.

    BYOK: only from LocalKeys (the key is never stored). Trial: re-resolved
    from the hosted configuration, WITHOUT a quota check -- the quota was
    charged when the run was admitted, and resuming it is not a new run.
    """
    held = local_keys.pop(run.id)
    if held is not None:
        return held
    if run.mode != TRIAL:
        return None
    try:
        return resolve(RunContext(mode=Mode.TRIAL, identity=run.identity))
    except NoProviderAvailable as e:
        logger.error("cannot resume run %s: %s", run.id, e)
        return None


def execute_claimed(run_id: int, resolved) -> None:
    """Run a claimed run to completion (or to the next interruption). Owns a
    fresh session; never raises. Does not release the admission slot: the
    caller that reserved it does."""
    from app.agent.loop import execute_run
    from app.tools import registry

    db = SessionLocal()
    started = time.perf_counter()
    span_cm = otel.span("agent.run", {"campusai.run.id": run_id})
    span = span_cm.__enter__()
    run = None
    try:
        repo = RunRepository(db, identity=UNSCOPED)
        run = repo.get(run_id)
        if run is None:
            return
        otel.set_tenant(run.tenant_id)
        otel.set_attributes(span, {"campusai.run.mode": run.mode, "campusai.tenant": str(run.tenant_id),
                                   "campusai.run.resumed": run.attempts > 1 if run.attempts else None})
        if resolved is None:
            repo.finish(run, RunStatus.FAILED, error=(
                BYOK_INTERRUPTED if run.mode != TRIAL
                else "The hosted model is not available right now, so this run could not continue."
            ))
            return
        tools = registry if resolved.allowed_tools is None else registry.subset(resolved.allowed_tools)
        result = execute_run(db, run, resolved.provider, tools, resolved.budget, label=resolved.label)
        if result.status is RunStatus.AWAITING_APPROVAL and run.mode != TRIAL:
            # Paused for approval (M-23). A BYOK run's key exists only in this
            # process; keep it so the run can continue once it is approved.
            # It is dropped on cancel, on expiry, or when the process exits.
            local_keys.put(run_id, resolved)
    except Exception as e:  # noqa: BLE001
        # execute_run does not raise for agent-level problems, so reaching here
        # means something structural. The run must not be left `running`
        # forever -- a status nobody can distinguish from "still thinking".
        otel.mark_error(span, e)
        db.rollback()
        run = RunRepository(db, identity=UNSCOPED).get(run_id)
        if run and run.status not in {s.value for s in RunStatus.terminal()}:
            if _database_unavailable(e):
                # No connection in time, or the database went away (M-36): the
                # run did nothing wrong. Back on the queue to resume from its
                # trace, bounded by run_max_attempts like any interruption.
                release_for_resume(run)
                db.commit()
                logger.warning("run %s interrupted by the database (%s): %s", run_id, type(e).__name__,
                               "requeued" if run.status == RunStatus.CREATED.value else "failed")
            else:
                RunRepository(db, identity=UNSCOPED).finish(
                    run, RunStatus.FAILED, error=f"Run crashed: {type(e).__name__}: {e}"
                )
    finally:
        if run is not None:
            try:
                db.refresh(run)
                otel.set_attributes(span, {"campusai.run.status": run.status})
                run_finished(run.mode or "unknown", run.status, run.tenant_id, time.perf_counter() - started)
            except Exception:  # noqa: BLE001 - telemetry never breaks a run
                pass
        span_cm.__exit__(None, None, None)
        otel.tenant_var.set(None)
        db.close()


def _database_unavailable(e: BaseException) -> bool:
    """A pool timeout or a lost connection: the infrastructure failed, not
    the run."""
    from sqlalchemy.exc import DBAPIError, OperationalError
    from sqlalchemy.exc import TimeoutError as PoolTimeout

    return isinstance(e, PoolTimeout | OperationalError) or (
        isinstance(e, DBAPIError) and bool(e.connection_invalidated))


def claim_and_execute(run_id: int, resolved) -> None:
    """The fast path: claim exactly this run, then execute it. The caller has
    reserved and attached a slot for it; it is released here."""
    try:
        db = SessionLocal()
        try:
            claimed = claim(db, run_id=run_id)
        finally:
            db.close()
        if claimed is None:
            return  # already claimed elsewhere (the dispatcher got there first)
        local_keys.pop(run_id)
        execute_claimed(run_id, resolved)
    finally:
        run_slots.release(run_id)


class Dispatcher:
    """Claims queued runs while there are free slots. One per process."""

    def __init__(self) -> None:
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def wake(self) -> None:
        """Something was queued or a slot freed: look now, not at the next poll."""
        self._wake.set()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="run-dispatcher", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _loop(self) -> None:
        interval = get_settings().dispatcher_poll_seconds
        while not self._stop.is_set():
            try:
                self.dispatch_once()
            except Exception as e:  # noqa: BLE001 - the dispatcher must outlive a DB blip
                logger.error("dispatcher: %s", e)
            self._wake.wait(timeout=interval)
            self._wake.clear()

    def dispatch_once(self) -> int:
        """Start as many queued runs as there are free slots. Returns how many."""
        started = 0
        while not self._stop.is_set() and run_slots.try_reserve():
            db = SessionLocal()
            try:
                run = claim(db, exclude=run_slots.active_ids())
                if run is None:
                    run_slots.release()
                    return started
                run_id = run.id
                resolved = resolution_for(run)
                if (run.attempts or 0) > 1:
                    logger.warning("resuming run %s (attempt %s)", run_id, run.attempts)
            except BaseException:
                # Claiming failed (a database timeout under load, M-36): the
                # slot was reserved but no run holds it. Kept, it would shrink
                # capacity for the life of the process. A run claimed before
                # the failure is not executing here, so the reaper resumes it.
                run_slots.release()
                raise
            finally:
                db.close()
            run_slots.attach(run_id)
            threading.Thread(
                target=self._execute, args=(run_id, resolved), name=f"run-{run_id}", daemon=True,
            ).start()
            started += 1
        return started

    def _execute(self, run_id: int, resolved) -> None:
        try:
            execute_claimed(run_id, resolved)
        finally:
            run_slots.release(run_id)
            self.wake()  # a slot is free: the queue may have more


dispatcher = Dispatcher()


def release_this_process_runs() -> tuple[int, int]:
    """At shutdown: put this process's unfinished runs back on the queue
    (trial) or fail them (BYOK). Returns (requeued, failed)."""
    ids = run_slots.active_ids() | local_keys.ids()
    if not ids:
        return 0, 0
    db = SessionLocal()
    try:
        return release_runs(db, ids)
    finally:
        db.close()
