"""The durable run queue (M-18): Postgres rows, claimed with SKIP LOCKED.

A run whose status is `created` IS a queue entry; there is no second table to
keep in step with `runs`. A worker claims the oldest one with

    SELECT ... FROM runs WHERE status = 'created' ...
    ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED

and, in the same transaction, marks it `running` with itself as lease owner.
SKIP LOCKED is what makes this safe with more than one worker or instance:
a row another transaction is claiming is skipped, not waited on and not
claimed twice.

WHICH RUNS CAN RESUME
A trial run is served by the hosted key from the environment, so any process
can re-resolve its provider and carry on. A BYOK run is served by the user's
own key, which is deliberately never stored (api/v1/runs.py), so only the
process that received the key can run it. Those keys live in LocalKeys, in
memory; a BYOK run interrupted by a restart cannot continue and is failed
with a message saying why.
"""

from __future__ import annotations

import os
import secrets
import socket
import threading
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.run import Run, RunStatus

# Identifies this process in runs.lease_owner. Host and pid for a human
# reading the table; the random part because pids repeat across restarts.
WORKER_ID = f"{socket.gethostname()[:30]}:{os.getpid()}:{secrets.token_hex(3)}"

TRIAL = "trial"

BYOK_INTERRUPTED = (
    "This run was interrupted because the service restarted (usually a deploy). "
    "It used your own API key, which is never stored, so it cannot continue "
    "automatically. Its trace up to that point is preserved; start it again to continue."
)
QUEUE_EXPIRED = (
    "This run waited in the queue too long and was not started. Start it again if you still need it."
)
TOO_MANY_ATTEMPTS = (
    "This run was interrupted {n} times (restarts or crashes) and was stopped "
    "rather than retried again. Its trace up to that point is preserved."
)


class LocalKeys:
    """BYOK provider resolutions held in memory for runs this process admitted
    but has not finished. Never persisted: this is the only place a user's
    key exists between admission and execution."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._resolved: dict[int, object] = {}

    def put(self, run_id: int, resolved) -> None:
        with self._lock:
            self._resolved[run_id] = resolved

    def get(self, run_id: int):
        with self._lock:
            return self._resolved.get(run_id)

    def pop(self, run_id: int):
        with self._lock:
            return self._resolved.pop(run_id, None)

    def ids(self) -> set[int]:
        with self._lock:
            return set(self._resolved)

    def reset(self) -> None:
        with self._lock:
            self._resolved.clear()


local_keys = LocalKeys()


def queued_since():
    """When a queued run joined the queue: its last activity (a requeue, an
    approval) or, for a run that never started, its creation."""
    return func.coalesce(Run.heartbeat_at, Run.created_at)


def queued_count(db: Session) -> int:
    return db.scalar(select(func.count(Run.id)).where(Run.status == RunStatus.CREATED.value)) or 0


def claim(
    db: Session,
    *,
    run_id: int | None = None,
    exclude: set[int] | None = None,
    owner: str = WORKER_ID,
) -> Run | None:
    """Claim one queued run for this process, or None.

    With `run_id`, claim exactly that run (the request's fast path). Without
    it, the oldest claimable run: a trial run, or a BYOK run whose key this
    process holds. `exclude` keeps out runs this process already owns.
    """
    stmt = select(Run).where(Run.status == RunStatus.CREATED.value)
    if run_id is not None:
        stmt = stmt.where(Run.id == run_id)
    else:
        stmt = stmt.where(or_(Run.mode == TRIAL, Run.id.in_(local_keys.ids() or {-1})))
        # Too old to be worth starting: the reaper fails these (QUEUE_EXPIRED).
        # Age counts from the last activity, not creation: a run approved
        # after a day's pause (M-23) was queued just now.
        max_age = timedelta(seconds=get_settings().queue_max_age_seconds)
        stmt = stmt.where(queued_since() > datetime.now(UTC) - max_age)
        if exclude:
            stmt = stmt.where(Run.id.not_in(exclude))
    stmt = stmt.order_by(Run.created_at, Run.id).limit(1).with_for_update(skip_locked=True)

    run = db.scalar(stmt)
    if run is None:
        db.rollback()  # end the (empty) locking transaction
        return None
    run.status = RunStatus.RUNNING.value
    run.lease_owner = owner
    run.attempts = (run.attempts or 0) + 1
    run.heartbeat_at = datetime.now(UTC)
    db.commit()
    return run


def _fail(run: Run, message: str) -> None:
    run.status = RunStatus.FAILED.value
    run.finished_at = datetime.now(UTC)
    run.error = message
    run.lease_owner = None


def release_for_resume(run: Run, *, byok_message: str = BYOK_INTERRUPTED) -> bool:
    """An interrupted run goes back on the queue, or fails if it cannot or
    should not continue. Mutates `run`; the caller commits. True if requeued.

    - BYOK: the key is gone with this process, so it fails.
    - Interrupted run_max_attempts times already: fails, so a run that crashes
      the worker every time cannot loop forever.
    - Otherwise: status back to `created`; the next claim resumes it from its
      stored steps (agent/loop.py).
    """
    if run.mode != TRIAL:
        _fail(run, byok_message)
        return False
    if (run.attempts or 0) >= get_settings().run_max_attempts:
        _fail(run, TOO_MANY_ATTEMPTS.format(n=run.attempts))
        return False
    run.status = RunStatus.CREATED.value
    run.lease_owner = None
    return True


def release_runs(db: Session, run_ids: set[int], *, byok_message: str = BYOK_INTERRUPTED) -> tuple[int, int]:
    """release_for_resume for every still-active run in `run_ids`.
    Returns (requeued, failed)."""
    if not run_ids:
        return 0, 0
    active = {RunStatus.CREATED.value, RunStatus.PLANNING.value, RunStatus.RUNNING.value}
    # Locked (M-19): a cancel committing between this read and the write
    # below would otherwise be turned back into a queued run.
    runs = db.scalars(
        select(Run).where(Run.id.in_(run_ids), Run.status.in_(active)).with_for_update()
    ).all()
    requeued = sum(release_for_resume(r, byok_message=byok_message) for r in runs)
    if runs:
        db.commit()
    return requeued, len(runs) - requeued
