"""Mark abandoned runs as failed.

Runs execute in-process via BackgroundTasks — Render's free tier has no worker
dyno. That is fine for the work, but it means a restart or crash leaves the run
row in `running` forever, and `running` is indistinguishable from "still
thinking". A user watching the trace waits for a step that will never arrive.

The loop writes `heartbeat_at` on every step, so a run whose heartbeat has gone
stale is dead by definition: the process that owned it is gone.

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

# Generous: longer than the slowest legitimate step. Project 1 cold-starts on
# Render free and can take ~50s to answer, and a run may sit in one tool call
# that long. Reaping a live run is worse than reaping a dead one late.
STALE_AFTER_SECONDS = 15 * 60


def reap_stale_runs(
    db: Session, stale_after: int = STALE_AFTER_SECONDS, exclude: set[int] | None = None,
) -> int:
    """Finish any run whose heartbeat has gone stale. Returns how many."""
    cutoff = datetime.now(UTC) - timedelta(seconds=stale_after)
    active = {RunStatus.CREATED.value, RunStatus.PLANNING.value, RunStatus.RUNNING.value}

    stale = db.scalars(
        select(Run).where(
            Run.status.in_(active),
            # A run created but never started has no heartbeat. It is still
            # abandoned — created_at serves as the clock.
            ((Run.heartbeat_at.is_(None)) & (Run.created_at < cutoff))
            | (Run.heartbeat_at < cutoff),
            Run.id.not_in(exclude or set()),
        )
    ).all()

    for run in stale:
        run.status = RunStatus.FAILED.value
        run.finished_at = datetime.now(UTC)
        run.error = (
            "This run was abandoned — the process running it stopped, most likely "
            "a restart or a deploy. Its trace up to that point is preserved."
        )
        logger.warning("reaped abandoned run %s (last heartbeat %s)", run.id, run.heartbeat_at)

    if stale:
        db.commit()
    return len(stale)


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
    runs = db.scalars(select(Run).where(Run.id.in_(run_ids), Run.status.in_(active))).all()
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
