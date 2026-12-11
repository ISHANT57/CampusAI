"""M-18: durable run queue (Postgres, SKIP LOCKED) and checkpoint/resume.

Real database throughout: SKIP LOCKED semantics are the thing under test.
"""

import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from campusai_llm.base import Completion, ToolCall, Usage
from pydantic import BaseModel
from sqlalchemy import select, text

from app.agent.loop import execute_run
from app.agent.worker import Dispatcher
from app.core.budget import RunBudget
from app.core.config import get_settings
from app.core.database import SessionLocal
from app.core.run_queue import (
    BYOK_INTERRUPTED,
    QUEUE_EXPIRED,
    claim,
    local_keys,
    release_for_resume,
)
from app.core.run_slots import run_slots
from app.llm.manager import Mode, ResolvedProvider
from app.models.run import Run, RunStatus
from app.models.step import StepKind
from app.repositories.run_repository import UNSCOPED, RunRepository
from app.tools.base import ToolResult
from app.tools.registry import ToolRegistry


@pytest.fixture(autouse=True)
def _empty_queue():
    """Other tests leave `created` runs behind in the shared test database;
    the queue under test starts empty."""
    db = SessionLocal()
    db.execute(text("UPDATE runs SET status = 'failed' WHERE status = 'created'"))
    db.commit()
    db.close()
    local_keys.reset()
    yield
    local_keys.reset()


def _queued(mode: str = "trial", *, age: timedelta = timedelta(0), goal: str = "queued goal") -> int:
    db = SessionLocal()
    run = RunRepository(db, identity=UNSCOPED).create(goal, identity="test", mode=mode)
    if age:
        run.created_at = datetime.now(UTC) - age
        db.commit()
    run_id = run.id
    db.close()
    return run_id


def _get(run_id: int) -> Run:
    db = SessionLocal()
    run = db.get(Run, run_id)
    db.expunge(run)
    db.close()
    return run


class ScriptedProvider:
    name, model = "fake", "fake-1"

    def __init__(self, script):
        self.script = list(script)
        self.seen: list[list[str]] = []

    def complete(self, messages, tools=None, temperature=0.0):
        self.seen.append([m.content for m in messages])
        return self.script.pop(0)


def _answer(t: str) -> Completion:
    return Completion(text=t, usage=Usage(prompt_tokens=3, completion_tokens=2))


class EchoArgs(BaseModel):
    text: str


# --- claiming ------------------------------------------------------------------

def test_claim_skips_a_run_another_worker_has_locked():
    first, second = _queued(goal="first"), _queued(goal="second")
    holder = SessionLocal()
    holder.scalar(select(Run).where(Run.id == first).with_for_update())  # another worker mid-claim

    db = SessionLocal()
    started = time.monotonic()
    got = claim(db)
    elapsed = time.monotonic() - started
    db.close()
    holder.rollback()
    holder.close()

    assert got is not None and got.id == second      # skipped, not waited on
    assert elapsed < 2
    assert _get(second).status == RunStatus.RUNNING.value
    assert _get(second).attempts == 1


def test_concurrent_workers_never_claim_the_same_run():
    ids = {_queued(goal=f"run {i}") for i in range(12)}
    claimed: list[int] = []
    lock = threading.Lock()

    def worker():
        db = SessionLocal()
        try:
            while (run := claim(db)) is not None:
                with lock:
                    claimed.append(run.id)
        finally:
            db.close()

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert sorted(claimed) == sorted(ids)            # every run once, none twice


def test_a_byok_run_is_claimed_only_where_its_key_is():
    run_id = _queued("byok")
    db = SessionLocal()
    assert claim(db) is None                          # key not held here
    local_keys.put(run_id, object())
    assert claim(db).id == run_id
    db.close()


def test_a_queued_run_past_its_max_age_is_not_started():
    _queued(age=timedelta(seconds=get_settings().queue_max_age_seconds + 60))
    db = SessionLocal()
    assert claim(db) is None
    db.close()


def test_interrupted_runs_are_retried_a_bounded_number_of_times():
    run = Run(goal="g", mode="trial", status=RunStatus.RUNNING.value,
              attempts=get_settings().run_max_attempts)
    assert release_for_resume(run) is False
    assert run.status == RunStatus.FAILED.value and "interrupted" in run.error
    run = Run(goal="g", mode="trial", status=RunStatus.RUNNING.value, attempts=1)
    assert release_for_resume(run) is True and run.status == RunStatus.CREATED.value
    run = Run(goal="g", mode="byok", status=RunStatus.RUNNING.value, attempts=1)
    assert release_for_resume(run) is False and run.error == BYOK_INTERRUPTED


# --- resume ----------------------------------------------------------------------

def _partial_trace(repo: RunRepository, run: Run) -> None:
    """What an interrupted attempt leaves behind: one completed tool call and
    one that was in flight when the process died."""
    repo.start(run)
    repo.add_step(run, StepKind.THOUGHT.value, output={"text": "look it up"})
    repo.add_step(run, StepKind.TOOL_CALL.value, tool_name="echo", input={"text": "hi"},
                  prompt_tokens=10, completion_tokens=5)
    repo.add_step(run, StepKind.OBSERVATION.value, tool_name="echo",
                  output={"ok": True, "unavailable": False, "data": "hi",
                          "meta": {"rendered": "ECHO-RESULT-hi"}})
    repo.add_step(run, StepKind.TOOL_CALL.value, tool_name="echo", input={"text": "DANGLING"},
                  prompt_tokens=10, completion_tokens=5)


def test_a_resumed_run_continues_from_its_trace():
    db = SessionLocal()
    repo = RunRepository(db, identity=UNSCOPED)
    run = repo.create("resume me", identity="test", mode="trial")
    _partial_trace(repo, run)
    started_at = run.started_at

    provider = ScriptedProvider([_answer("The answer, from what was already found.")])
    result = execute_run(db, run, provider, ToolRegistry(),
                         RunBudget(max_steps=5, max_wall_clock_seconds=30), label="fake")

    assert result.status == RunStatus.COMPLETED
    assert len(provider.seen) == 1                    # one more model call, not a restart
    transcript = "\n".join(provider.seen[0])
    assert "ECHO-RESULT-hi" in transcript             # the earlier observation is back in context
    assert "DANGLING" not in transcript               # the unfinished call is re-decided
    db.refresh(run)
    assert run.started_at == started_at
    assert run.prompt_tokens == 23 and run.completion_tokens == 12   # carried over + new
    kinds = [s.kind for s in repo.steps(run.id)]
    assert kinds == ["thought", "tool_call", "observation", "tool_call", "final"]
    db.close()


def test_a_resumed_run_cannot_exceed_its_total_step_budget():
    db = SessionLocal()
    repo = RunRepository(db, identity=UNSCOPED)
    run = repo.create("resume me", identity="test", mode="trial")
    _partial_trace(repo, run)                         # two decisions already spent
    provider = ScriptedProvider([])
    result = execute_run(db, run, provider, ToolRegistry(),
                         RunBudget(max_steps=2, max_wall_clock_seconds=30), label="fake")
    assert result.status == RunStatus.FAILED
    assert "step limit" in result.error
    assert provider.seen == []
    db.close()


# --- reaper ------------------------------------------------------------------------

def _running(mode: str, *, attempts: int = 1, stale: bool = True) -> int:
    db = SessionLocal()
    repo = RunRepository(db, identity=UNSCOPED)
    run = repo.create("was running", identity="test", mode=mode)
    repo.start(run)
    run.attempts = attempts
    if stale:
        run.heartbeat_at = datetime.now(UTC) - timedelta(hours=2)
    db.commit()
    run_id = run.id
    db.close()
    return run_id


def test_the_reaper_requeues_what_can_resume_and_fails_the_rest():
    from app.core.reaper import reap_stale_runs

    crashed_trial = _running("trial")
    crashed_too_often = _running("trial", attempts=get_settings().run_max_attempts)
    crashed_byok = _running("byok")
    healthy = _running("trial", stale=False)
    waiting = _queued()
    expired = _queued(age=timedelta(seconds=get_settings().queue_max_age_seconds + 60))
    orphan_byok = _queued("byok", age=timedelta(hours=2))

    db = SessionLocal()
    reap_stale_runs(db)
    db.close()

    assert _get(crashed_trial).status == RunStatus.CREATED.value
    assert _get(crashed_too_often).status == RunStatus.FAILED.value
    assert _get(crashed_byok).status == RunStatus.FAILED.value
    assert _get(healthy).status == RunStatus.RUNNING.value
    assert _get(waiting).status == RunStatus.CREATED.value
    assert (_get(expired).status, _get(expired).error) == (RunStatus.FAILED.value, QUEUE_EXPIRED)
    assert _get(orphan_byok).status == RunStatus.FAILED.value


# --- the whole story: a deploy in the middle of a run ---------------------------

def test_a_run_interrupted_by_a_deploy_is_finished_by_the_next_process(monkeypatch):
    """Process A starts a trial run; a deploy begins while its tool runs, so it
    stops at the next step boundary and goes back on the queue. Process B's
    dispatcher claims it and finishes it from the stored trace."""
    run_id = _queued(goal="survive a deploy")

    # --- process A
    registry = ToolRegistry()

    @registry.register(description="Echo.")
    def echo(args: EchoArgs) -> ToolResult:
        run_slots.shutting_down.set()                # SIGTERM arrives mid-tool
        return ToolResult.success(args.text, rendered=f"ECHOED {args.text}")

    db = SessionLocal()
    run = claim(db, run_id=run_id)
    provider_a = ScriptedProvider([Completion(tool_calls=[ToolCall(name="echo", arguments={"text": "hello"})],
                                              usage=Usage(prompt_tokens=1, completion_tokens=1))])
    first = execute_run(db, run, provider_a, registry,
                        RunBudget(max_steps=6, max_wall_clock_seconds=30), label="fake")
    db.close()
    assert first.status == RunStatus.CREATED                    # requeued, not failed
    assert _get(run_id).status == RunStatus.CREATED.value

    # --- process B: fresh slots, its own dispatcher, the hosted key re-resolved
    run_slots.reset(capacity=4)
    provider_b = ScriptedProvider([_answer("Finished after the restart, using the echo result.")])
    monkeypatch.setattr("app.agent.worker.resolve", lambda ctx: ResolvedProvider(
        provider=provider_b, mode=Mode.TRIAL, budget=RunBudget(max_steps=6, max_wall_clock_seconds=30),
        label="fake", provider_name="fake", model="fake-1"))
    assert Dispatcher().dispatch_once() == 1

    deadline = time.monotonic() + 15
    while _get(run_id).status not in {s.value for s in RunStatus.terminal()}:
        assert time.monotonic() < deadline, "resumed run did not finish"
        time.sleep(0.05)

    done = _get(run_id)
    assert done.status == RunStatus.COMPLETED.value
    assert done.attempts == 2
    assert "ECHOED hello" in "\n".join(provider_b.seen[0])      # B saw A's work
    db = SessionLocal()
    kinds = [s.kind for s in RunRepository(db, identity=UNSCOPED).steps(run_id)]
    db.close()
    assert kinds == ["tool_call", "observation", "final"]
    assert run_slots.in_use == 0
