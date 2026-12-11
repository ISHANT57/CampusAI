"""Persistence for runs and their traces.

Every step is committed BEFORE the next one begins. That is not caution about
crashes so much as a design property: the trace is the working memory the next
prompt is built from, the debugger view, and the eval dataset. If it only
existed in process memory, a crash would lose the run's entire history and
there would be nothing to resume from, inspect, or measure.

tenant_id is applied here, in one place, rather than at each call site. It is
always 1 today. The point is that when multi-tenancy arrives, this file and
resolve_tenant() change and no query does — the mistake Project 1 made by
putting its equivalent constant at the endpoint instead.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.redaction import redact
from app.models.run import Run, RunStatus
from app.models.step import Step

#: Sentinel for "this caller is trusted and wants every run".
#:
#: Ownership is a REQUIRED argument, not an optional filter. An endpoint that
#: forgets to scope its query leaks every user's goals and answers — which
#: already happened once, on the run read endpoints, and was caught only by a
#: security review. Making the parameter required turns that mistake into a
#: TypeError at import rather than a disclosure in production.
#:
#: Bypassing it is possible but must be typed out, so it shows up in a diff:
#:     RunRepository(db, identity=UNSCOPED)   # CLI, background executor
UNSCOPED = object()


class RunRepository:
    def __init__(self, db: Session, *, identity, tenant_id: int | None = None):
        """`identity` scopes every read to one browser's runs.

        Pass the identity key for anything reachable over HTTP. Pass UNSCOPED
        only for callers that are trusted by construction — the CLI (a local
        operator) and the background executor (already resolved the run it
        owns).
        """
        self.db = db
        self.identity = None if identity is UNSCOPED else identity
        self.tenant_id = tenant_id if tenant_id is not None else get_settings().default_tenant_id

    def _scope(self, stmt):
        """The single control point. Every read goes through it.

        Same pattern as Project 1's OrgScopedRepository: filtering in one place
        makes cross-caller leakage structurally impossible, rather than
        something each future query has to remember.
        """
        stmt = stmt.where(Run.tenant_id == self.tenant_id)
        if self.identity is not None:
            stmt = stmt.where(Run.identity == self.identity)
        return stmt

    # -- runs ---------------------------------------------------------------

    def create(
        self,
        goal: str,
        session_id: str | None = None,
        *,
        mode: str | None = None,
        provider_name: str | None = None,
        model: str | None = None,
        identity: str | None = None,
        client_ip_hash: str | None = None,
        idempotency_key: str | None = None,
    ) -> Run:
        # Recording which provider and model served the run makes a trace
        # self-explanatory. Token counts and latency are otherwise
        # inexplicable — a 6-second step means something different on
        # gpt-oss-20b than on flash-lite.
        run = Run(
            tenant_id=self.tenant_id,
            goal=goal,
            session_id=session_id,
            status=RunStatus.CREATED.value,
            mode=mode,
            provider_name=provider_name,
            model=model,
            identity=identity,
            client_ip_hash=client_ip_hash,
            idempotency_key=idempotency_key,
        )
        self.db.add(run)
        self.db.commit()
        self.db.refresh(run)
        return run

    def by_idempotency_key(self, identity: str, key: str) -> Run | None:
        """The run this caller created with this Idempotency-Key (M-35)."""
        return self.db.scalar(select(Run).where(
            Run.tenant_id == self.tenant_id, Run.identity == identity, Run.idempotency_key == key))

    def session_turns(self, run: Run, *, limit: int) -> list[Run]:
        """The completed runs before `run` in its session, oldest first, the
        newest `limit` of them (M-29). Same tenant AND same caller only: a
        session id is chosen by the client, so without the identity filter a
        guessed id would put someone else's questions in this run's prompt.
        A run with no identity (a test, the CLI) gets no history."""
        if not run.session_id or not run.identity or limit <= 0:
            return []
        stmt = (select(Run)
                .where(Run.tenant_id == run.tenant_id, Run.identity == run.identity,
                       Run.session_id == run.session_id, Run.id < run.id,
                       Run.status == RunStatus.COMPLETED.value, Run.final_answer.is_not(None))
                .order_by(Run.id.desc()).limit(limit))
        return list(reversed(self.db.scalars(stmt).all()))

    def set_prompt_version(self, run: Run, version: str) -> None:
        run.prompt_version = version
        self.db.commit()

    def get(self, run_id: int) -> Run | None:
        """Returns None for another caller's run, so a missing run and an
        unauthorised one are indistinguishable to the caller — which is what
        stops id enumeration."""
        return self.db.scalar(self._scope(select(Run).where(Run.id == run_id)))

    def start(self, run: Run) -> bool:
        """Mark the run running, unless it has already ended or is paused.

        Conditional (M-23), like finish(): a cancel that lands between the
        claim and this write must stand. The plain assignment this replaces
        was safe only because the ORM skips writing an unchanged column, and a
        run paused for approval must never be flipped to running from here.
        Returns whether the run was started; either way `run` is reloaded."""
        now = datetime.now(UTC)
        self.db.flush()
        result = self.db.execute(
            update(Run)
            .where(Run.id == run.id,
                   Run.status.in_([RunStatus.CREATED.value, RunStatus.PLANNING.value, RunStatus.RUNNING.value]))
            .values(
                status=RunStatus.RUNNING.value,
                # Kept on a resumed run (M-18): elapsed time is the run's, not
                # the latest attempt's.
                started_at=func.coalesce(Run.started_at, now),
                heartbeat_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        self.db.commit()
        self.db.refresh(run)
        return result.rowcount == 1

    def pause_for_approval(self, run: Run) -> bool:
        """running -> awaiting_approval (M-23). False if the run was ended
        meanwhile (cancelled), in which case it stays ended."""
        self.db.flush()
        result = self.db.execute(
            update(Run)
            .where(Run.id == run.id, Run.status == RunStatus.RUNNING.value)
            .values(status=RunStatus.AWAITING_APPROVAL.value, lease_owner=None,
                    heartbeat_at=datetime.now(UTC))
            .execution_options(synchronize_session=False)
        )
        self.db.commit()
        self.db.refresh(run)
        return result.rowcount == 1

    def pending_approval(self, run_id: int) -> Step | None:
        """The tool_call step a paused run is waiting on: marked pending, with
        no decision and no result after it. None if there is none."""
        pending: Step | None = None
        for step in self.steps(run_id):
            if step.kind == "tool_call":
                pending = step if (step.output or {}).get("approval") == "pending" else None
            elif step.kind in ("approval", "observation"):
                pending = None
        return pending

    def heartbeat(self, run: Run) -> None:
        run.heartbeat_at = datetime.now(UTC)
        self.db.commit()

    def finish(
        self,
        run: Run,
        status: RunStatus,
        answer: str | None = None,
        error: str | None = None,
        cost_usd: Decimal | None = None,
    ) -> bool:
        """Move the run to a terminal status, unless it is already in one.

        Returns True if this call ended the run, False if something else got
        there first. Then nothing is written, and `run` is reloaded so the
        caller sees the status that won.

        WHY A CONDITIONAL UPDATE (M-19): two writers can end the same run at the
        same moment. The cancel endpoint, and the loop finishing its last step.
        Each read the run as "running" a moment ago. With a plain assignment
        the later commit wins, so a run the user cancelled could still show up
        as completed (audit §4.15). `UPDATE ... WHERE status NOT IN (terminal)`
        is checked again by Postgres after any competing commit, so exactly
        one of the two writers ends the run.
        """
        # Pending changes on `run` (step counters, tokens) go first, so the
        # reload below cannot throw them away.
        self.db.flush()
        terminal = [s.value for s in RunStatus.terminal()]
        result = self.db.execute(
            update(Run)
            .where(Run.id == run.id, Run.status.not_in(terminal))
            .values(
                status=status.value,
                # NULL when the model's price is unknown (M-17): 0 would claim "free".
                cost_usd=cost_usd,
                # The final answer is model-generated and the error often
                # carries provider context — both can quote a credential.
                final_answer=redact(answer) if answer else None,
                error=redact(error) if error else None,
                finished_at=datetime.now(UTC),
            )
            .execution_options(synchronize_session=False)
        )
        self.db.commit()
        self.db.refresh(run)
        return result.rowcount == 1

    def record_partial(self, run: Run, answer: str | None, cost_usd: Decimal | None) -> None:
        """Attach what the agent had to a run that was already ended for it,
        such as a cancel that arrived while the last step was in flight.

        Neither the status nor the error changes: the user's cancel stands.
        Only fields that are still empty are filled, so this cannot overwrite
        what the first writer recorded.
        """
        values: dict = {}
        if answer and not run.final_answer:
            values["final_answer"] = redact(answer)
        if cost_usd is not None and run.cost_usd is None:
            values["cost_usd"] = cost_usd
        if not values:
            return
        self.db.execute(
            update(Run).where(Run.id == run.id).values(**values)
            .execution_options(synchronize_session=False)
        )
        self.db.commit()
        self.db.refresh(run)

    def recent(self, limit: int = 20, offset: int = 0) -> list[Run]:
        return list(
            self.db.scalars(
                self._scope(select(Run)).order_by(Run.id.desc()).offset(offset).limit(limit)
            )
        )

    def count(self) -> int:
        return self.db.scalar(self._scope(select(func.count(Run.id)))) or 0

    # -- steps --------------------------------------------------------------

    def add_step(
        self,
        run: Run,
        kind: str,
        *,
        tool_name: str | None = None,
        input: dict | None = None,
        output: dict | None = None,
        error: str | None = None,
        model: str | None = None,
        prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
        latency_ms: int | None = None,
    ) -> Step:
        """Append one step and commit.

        `idx` comes from the run's own counter rather than a COUNT(*) query:
        the (run_id, idx) unique constraint then turns a double-write into a
        database error instead of a duplicated line in the trace.
        """
        # Redaction happens HERE, at the single write point, not at display.
        # The display path is not the one that gets exported, dumped, or
        # shipped to a log aggregator — redacting at render time leaves the
        # secret sitting in Postgres, which is where a leak comes from.
        step = Step(
            run_id=run.id,
            tenant_id=self.tenant_id,
            idx=run.step_count,
            kind=kind,
            tool_name=tool_name,
            input=redact(input),
            output=redact(output),
            error=redact(error) if error else None,
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency_ms=latency_ms,
        )
        self.db.add(step)

        run.step_count += 1
        if prompt_tokens:
            run.prompt_tokens += prompt_tokens
        if completion_tokens:
            run.completion_tokens += completion_tokens
        run.heartbeat_at = datetime.now(UTC)

        self.db.commit()
        return step

    def steps(self, run_id: int) -> list[Step]:
        return list(
            self.db.scalars(
                select(Step)
                .where(Step.run_id == run_id, Step.tenant_id == self.tenant_id)
                .order_by(Step.idx)
            )
        )
