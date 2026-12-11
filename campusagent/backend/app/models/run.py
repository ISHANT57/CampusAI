"""The `runs` table — one row per goal the agent is asked to accomplish.

A run is a durable state machine, not a function call (ARCHITECTURE.md A4).
Three forcing functions, any one sufficient on its own:

  1. Human-in-the-loop. A run must pause for approval, and there is no such
     thing as a paused HTTP request.
  2. Duration. 30s-5min exceeds proxy and browser tolerances.
  3. Crash recovery. Render free tier restarts; a run living only in process
     memory is lost with no record of how far it got.
"""

from __future__ import annotations

import enum
from datetime import datetime
from decimal import Decimal

from sqlalchemy import JSON, BigInteger, DateTime, Index, Integer, Numeric, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

# See app/models/step.py — JSONB on Postgres, JSON elsewhere so tests can run
# against in-memory SQLite.
JSONType = JSON().with_variant(JSONB, "postgresql")

# SQLite auto-increments only INTEGER PRIMARY KEY (it aliases the rowid);
# BIGINT does not get that treatment, so an insert without an explicit id hits
# a NOT NULL violation. Postgres keeps BIGINT, which is what we want for a
# table that accumulates a row per agent step.
PkType = BigInteger().with_variant(Integer, "sqlite")


class RunStatus(str, enum.Enum):
    CREATED = "created"
    PLANNING = "planning"
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    COMPLETED = "completed"
    FAILED = "failed"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"

    @classmethod
    def terminal(cls) -> set[RunStatus]:
        return {cls.COMPLETED, cls.FAILED, cls.REJECTED, cls.CANCELLED, cls.TIMED_OUT}


class Run(Base):
    __tablename__ = "runs"

    id: Mapped[int] = mapped_column(PkType, primary_key=True)

    # Multi-tenancy seam. Nothing reads this yet and DEFAULT_TENANT_ID is
    # always 1 — that is the point. Every table carries it and every repository
    # filters on it from day one, so adding real tenancy later changes
    # resolve_tenant() and nothing else.
    #
    # Project 1 put its equivalent constant at the endpoint instead
    # (api/v1/chat.py: PUBLIC_ORG_ID = 1), which is exactly why it cannot serve
    # a second institution today without touching that endpoint. ~30 lines now
    # versus a migration touching every query later.
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")

    # Groups related runs so the planner can see prior goals (M37). Nullable:
    # a one-off run has no session.
    session_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    goal: Mapped[str] = mapped_column(Text, nullable=False)

    # Which provider served this run. Nullable because runs predating the
    # Provider Manager have none, and because a test may inject a fake.
    mode: Mapped[str | None] = mapped_column(String(16), nullable=True)          # trial | byok
    provider_name: Mapped[str | None] = mapped_column(String(32), nullable=True)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Trial quota is counted against this. Deliberately not a user id — trial
    # mode requires no signup.
    identity: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Keyed hash of the caller's IP (identity.hash_ip), for the per-IP trial
    # quota (M-03). Never the raw address.
    client_ip_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # The client's Idempotency-Key for the request that created the run
    # (M-35). Unique per tenant and identity: a retried or double-sent
    # request gets the run the first one created instead of a second run.
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)

    # Stored as a plain string rather than a Postgres ENUM. Adding a status to
    # a native enum needs ALTER TYPE, which does not run inside a transaction
    # on older Postgres and complicates rollback. A CHECK-free varchar plus the
    # Python enum gives the same safety at the only boundary that matters —
    # application code — with a free migration path.
    status: Mapped[str] = mapped_column(String(32), nullable=False, default=RunStatus.CREATED.value)

    # The current plan. Versioned rather than overwritten so a replan preserves
    # what it replaced — you cannot debug a bad replan without both.
    plan: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    plan_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    final_answer: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Which prompt template the run was given (M-29): agent/<n>+<fingerprint>,
    # see agent/prompts.PROMPT_VERSION. NULL for runs before M-29.
    prompt_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Budget counters (M19). Denormalised onto the run rather than summed from
    # steps on every check: the budget is consulted once per iteration, and an
    # aggregate over a growing table on the hot path is the wrong trade.
    step_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    prompt_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    completion_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    # NULL = price unknown (M-17). Set when the run finishes, from the model's
    # price and the tokens it used; 0 only when the price really is 0.
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(10, 6), nullable=True, default=None)

    # The reaper watches this (M34). A run whose heartbeat has gone stale is
    # dead: the process that owned it is gone. Without this, a crashed run
    # stays `running` forever and nothing can tell it apart from a slow one.
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Durable queue (M-18). A run in status `created` is waiting to be
    # claimed; the claiming process writes its id here, and `attempts` counts
    # claims so a run interrupted again and again is failed after a bound.
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    lease_owner: Mapped[str | None] = mapped_column(String(64), nullable=True)

    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("ix_runs_tenant_status", "tenant_id", "status"),
        Index("ix_runs_tenant_session", "tenant_id", "session_id"),
        # The reaper's query: find running runs with stale heartbeats.
        Index("ix_runs_status_heartbeat", "status", "heartbeat_at"),
        # The queue's claim query (M-18): oldest `created` run first.
        Index("ix_runs_status_created", "status", "created_at"),
        # Trial quota counts (M-03): per identity, per IP, global per day.
        Index("ix_runs_identity_created", "identity", "created_at"),
        Index("ix_runs_ip_created", "client_ip_hash", "created_at"),
        Index("ix_runs_mode_created", "mode", "created_at"),
        # NULLs never collide, so runs created without a key are unaffected.
        Index("uq_runs_idempotency", "tenant_id", "identity", "idempotency_key", unique=True),
    )

    def __repr__(self) -> str:
        return f"<Run {self.id} {self.status} {self.goal[:40]!r}>"
