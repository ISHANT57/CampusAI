"""Mark abandoned runs as failed.

Runs execute in-process via BackgroundTasks — Render's free tier has no worker
dyno. That is fine for the work, but it means a restart or crash leaves the run
row in `running` forever, and `running` is indistinguishable from "still
thinking". A user watching the trace waits for a step that will never arrive.

The loop writes `heartbeat_at` on every step, and since M-35 each process also
renews it every LEASE_RENEW_SECONDS for every run it is executing
(renew_leases, from main.py's lifespan), however long the step takes. So a
run whose heartbeat is older than RUN_STALE_AFTER_SECONDS is dead by
definition: the process that owned it is gone.

Reaped on startup, which is exactly when the interesting case has happened —
the process that died is the one being replaced.

Also periodic since M-16 (P1-7): main.py's lifespan runs it every
REAPER_INTERVAL_SECONDS. A process that is killed without a clean shutdown
(OOM, SIGKILL after the grace period) leaves runs behind that only the NEXT
process's startup sweep would see -- and on a free instance that spins down,
the next startup may be hours away. Runs this process is executing right now
are excluded by id, so a periodic sweep can never reap a live run.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.run import Run, RunStatus

logger = logging.getLogger(__name__)

def renew_leases(db: Session, run_ids: set[int], owner: str | None = None) -> int:
    """Refresh the heartbeat of the runs this process is executing (M-35).
    Only rows still running under this process's lease: a run that was
    cancelled, finished, or reaped and claimed elsewhere is not touched.
    Returns how many were renewed."""
    from sqlalchemy import update

    from app.core.run_queue import WORKER_ID

    if not run_ids:
        return 0
    result = db.execute(
        update(Run)
        .where(Run.id.in_(run_ids), Run.status == RunStatus.RUNNING.value,
               Run.lease_owner == (owner or WORKER_ID))
        .values(heartbeat_at=datetime.now(UTC))
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return result.rowcount or 0


def reap_stale_runs(
    db: Session, stale_after: int | None = None, exclude: set[int] | None = None,
) -> int:
    """Deal with runs whose owning process is gone. Returns how many.

    - Running with a stale heartbeat: back on the queue to be resumed from its
      trace, or failed if it cannot continue (M-18, core/run_queue.py).
    - Queued (`created`) trial runs are NOT abandoned: the dispatcher will run
      them -- unless older than queue_max_age_seconds, when they are failed
      as expired. A queued BYOK run that no live process holds the key for
      (old, never started) is failed: nothing can ever run it.
    """
    from app.core.config import get_settings
    from app.core.run_queue import QUEUE_EXPIRED, TRIAL, local_keys, queued_since, release_for_resume

    if stale_after is None:
        stale_after = get_settings().run_stale_after_seconds
    cutoff = datetime.now(UTC) - timedelta(seconds=stale_after)
    running = {RunStatus.PLANNING.value, RunStatus.RUNNING.value}
    excluded = Run.id.not_in(exclude or set())
    # Rows are locked as they are read (M-19), and rows another transaction
    # holds (a cancel, a claim) are skipped: the next sweep sees them settled.

    stale_running = db.scalars(
        select(Run).where(
            Run.status.in_(running),
            ((Run.heartbeat_at.is_(None)) & (Run.created_at < cutoff)) | (Run.heartbeat_at < cutoff),
            excluded,
        ).with_for_update(skip_locked=True)
    ).all()
    orphaned_queued = db.scalars(
        select(Run).where(
            Run.status == RunStatus.CREATED.value,
            (Run.mode != TRIAL) | Run.mode.is_(None),
            queued_since() < cutoff,
            excluded,
        ).with_for_update(skip_locked=True)
    ).all()

    expired_cutoff = datetime.now(UTC) - timedelta(seconds=get_settings().queue_max_age_seconds)
    expired_queued = db.scalars(
        select(Run).where(
            Run.status == RunStatus.CREATED.value,
            Run.mode == TRIAL,
            queued_since() < expired_cutoff,
            excluded,
        ).with_for_update(skip_locked=True)
    ).all()

    # Paused for a person's approval (M-23) and never decided. Not excluded
    # by `exclude`: a paused run is not executing anywhere.
    approval_cutoff = datetime.now(UTC) - timedelta(seconds=get_settings().approval_timeout_seconds)
    unanswered = db.scalars(
        select(Run).where(
            Run.status == RunStatus.AWAITING_APPROVAL.value,
            Run.heartbeat_at < approval_cutoff,
        ).with_for_update(skip_locked=True)
    ).all()

    for run in stale_running:
        requeued = release_for_resume(run, byok_message=ABANDONED_MESSAGE)
        logger.warning("reaped run %s (last heartbeat %s): %s", run.id, run.heartbeat_at,
                       "requeued" if requeued else "failed")
    for run in orphaned_queued:
        run.status = RunStatus.FAILED.value
        run.finished_at = datetime.now(UTC)
        run.error = ABANDONED_MESSAGE
        logger.warning("reaped queued run %s that no process can run", run.id)

    for run in expired_queued:
        run.status = RunStatus.FAILED.value
        run.finished_at = datetime.now(UTC)
        run.error = QUEUE_EXPIRED
        logger.warning("expired queued run %s", run.id)

    for run in unanswered:
        run.status = RunStatus.FAILED.value
        run.finished_at = datetime.now(UTC)
        run.error = APPROVAL_EXPIRED
        local_keys.pop(run.id)
        logger.warning("run %s waited for approval too long", run.id)

    reaped = len(stale_running) + len(orphaned_queued) + len(expired_queued) + len(unanswered)
    if reaped:
        db.commit()
    return reaped


APPROVAL_EXPIRED = (
    "This run was waiting for your approval of an action and got no decision in time, "
    "so it was stopped without carrying the action out. Its trace is preserved."
)

ABANDONED_MESSAGE = (
    "This run was abandoned — the process running it stopped, most likely "
    "a restart or a deploy. Its trace up to that point is preserved."
)


def fail_interrupted_runs(db: Session, run_ids: set[int], message: str) -> int:
    """At shutdown: finish this process's runs that are still active.

    The loop stops itself at its next step once shutting_down is set, but a
    run stuck inside a long provider call will not reach that check before the
    process exits. Marking it here means the user sees "interrupted" now, not
    "running" until a reaper notices.
    """
    if not run_ids:
        return 0
    active = {RunStatus.CREATED.value, RunStatus.PLANNING.value, RunStatus.RUNNING.value}
    runs = db.scalars(
        select(Run).where(Run.id.in_(run_ids), Run.status.in_(active)).with_for_update()
    ).all()
    for run in runs:
        run.status = RunStatus.FAILED.value
        run.finished_at = datetime.now(UTC)
        run.error = message
    if runs:
        db.commit()
    return len(runs)


def unstarted_run_ids(db: Session, run_ids: set[int], older_than_seconds: int = 120) -> set[int]:
    """Runs admitted by this process that never started.

    The background task that executes a run is scheduled on the response. If
    the client disconnects before the response is sent, Starlette never runs
    it, and the run's admission slot would be held forever. A run still
    CREATED with no heartbeat two minutes after admission never started.
    """
    if not run_ids:
        return set()
    cutoff = datetime.now(UTC) - timedelta(seconds=older_than_seconds)
    return set(db.scalars(select(Run.id).where(
        Run.id.in_(run_ids),
        Run.status == RunStatus.CREATED.value,
        Run.heartbeat_at.is_(None),
        Run.created_at < cutoff,
    )).all())
