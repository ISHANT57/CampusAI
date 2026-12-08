"""Hosted-trial quota (M-03 / P0-3).

The trial runs on the deployment's own API key, so every trial run is paid
for by the operator. Before M-03 the limits below existed only as config, the
README said they were enforced, and `resolve()` was called with no
quota_check at all: anyone could spend the hosted key without limit.

Three ceilings, checked in this order (cheapest refusal message first):

  per identity   TRIAL_RUNS_PER_IDENTITY  in the last 24 h   (default 2)
  per IP         TRIAL_RUNS_PER_IP        in the last 24 h   (default 20)
  global         TRIAL_GLOBAL_DAILY_RUNS  since 00:00 UTC    (default 100)

Why all three: identities are free to mint (GET /identity), so the
per-identity limit alone stops nobody determined. The per-IP limit stops one
machine. The global limit is the hard ceiling that bounds the operator's bill
whatever happens: it is the limit that makes a cost P0 into a capped cost.

Counts come from the runs table itself (mode='trial'). There is no separate
counter that could drift from reality, and a refused request creates no row,
so a refusal never uses up quota.

Race: two concurrent requests could both count N-1 and both insert, exceeding
the limit. `trial_creation_lock` takes a transaction-scoped Postgres advisory
lock, so count-then-insert is serialised for trial runs only (BYOK runs never
take it). The lock is released by the commit that inserts the run. Trial
volume is small by design, so serialising it costs nothing measurable.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.run import Run

TRIAL_MODE = "trial"
WINDOW = timedelta(hours=24)
# Arbitrary constant identifying this lock in pg_locks. Any 64-bit int works,
# as long as nothing else in this database uses the same number.
_TRIAL_LOCK_KEY = 0x63616D7075735F71  # "campus_q"


def trial_creation_lock(db: Session) -> None:
    """Serialise trial count-then-insert. No-op on non-Postgres databases
    (the SQLite loop tests never create trial runs through the API)."""
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _TRIAL_LOCK_KEY})


def _count(db: Session, *conditions) -> int:
    return db.execute(
        select(func.count()).select_from(Run).where(Run.mode == TRIAL_MODE, *conditions)
    ).scalar_one()


def make_quota_check(db: Session, ip_hash: str | None, *, now: datetime | None = None):
    """Build the `quota_check(identity) -> reason | None` that resolve() takes."""

    def check(identity: str | None) -> str | None:
        s = get_settings()
        current = now or datetime.now(UTC)
        since = current - WINDOW
        day_start = current.replace(hour=0, minute=0, second=0, microsecond=0)

        if identity is not None and _count(
            db, Run.identity == identity, Run.created_at >= since
        ) >= s.trial_runs_per_identity:
            return (
                f"You have used your {s.trial_runs_per_identity} free trial runs for today. "
                "Connect your own API key to keep going."
            )
        if ip_hash is not None and _count(
            db, Run.client_ip_hash == ip_hash, Run.created_at >= since
        ) >= s.trial_runs_per_ip:
            return (
                "The free trial limit for your network has been reached for today. "
                "Connect your own API key to keep going."
            )
        if _count(db, Run.created_at >= day_start) >= s.trial_global_daily_runs:
            return (
                "Today's free trial capacity is used up. "
                "Connect your own API key, or try again tomorrow."
            )
        return None

    return check
