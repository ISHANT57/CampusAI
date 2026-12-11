"""M-19: cancellation that cannot be undone by the run's own last step.

Real Postgres throughout: the bug is two transactions racing on one row, and
only a real database decides that race.

The race (audit §4.15): cancel is checked at the top of each loop iteration.
If the user cancels while that iteration's model call is in flight and the
model then answers, the loop used to write COMPLETED over CANCELLED.
"""

import threading

import pytest
from campusai_llm.base import Completion, ToolCall, Usage
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlalchemy import text

from app.agent.loop import execute_run
from app.core.budget import RunBudget
from app.core.database import SessionLocal
from app.core.run_queue import claim, local_keys
from app.core.run_slots import run_slots
from app.main import app
from app.models.run import Run, RunStatus
from app.repositories.run_repository import UNSCOPED, RunRepository
from app.tools.base import ToolResult
from app.tools.registry import ToolRegistry

CANCELLED_BY_USER = "Cancelled by the user."


@pytest.fixture(autouse=True)
def _clean_state():
    db = SessionLocal()
    db.execute(text("UPDATE runs SET status = 'failed' WHERE status = 'created'"))
    db.commit()
    db.close()
    local_keys.reset()
    run_slots.shutting_down.clear()
    yield
    run_slots.shutting_down.clear()
    local_keys.reset()


def _new_run(goal: str = "cancel test", mode: str = "trial") -> int:
    db = SessionLocal()
    run = RunRepository(db, identity=UNSCOPED).create(goal, identity="test", mode=mode)
    run_id = run.id
    db.close()
    return run_id


def _get(run_id: int) -> Run:
    db = SessionLocal()
    run = db.get(Run, run_id)
    db.expunge(run)
    db.close()
    return run


def _cancel_from_another_session(run_id: int) -> bool:
    """What POST /runs/{id}/cancel does, in its own transaction."""
    db = SessionLocal()
    try:
        repo = RunRepository(db, identity=UNSCOPED)
        return repo.finish(repo.get(run_id), RunStatus.CANCELLED, error=CANCELLED_BY_USER)
    finally:
        db.close()


class Scripted:
    """A provider that can run a side effect (the user cancelling) while a
    call is "in flight", before it returns."""

    name, model = "fake", "fake-1"

    def __init__(self, script, during=None):
        self.script = list(script)
        self.during = during or {}
        self.calls = 0

    def complete(self, messages, tools=None, temperature=0.0):
        self.calls += 1
        if self.calls in self.during:
            self.during[self.calls]()
        return self.script.pop(0)


def _answer(t: str) -> Completion:
    return Completion(text=t, usage=Usage(prompt_tokens=3, completion_tokens=2))


def _echo_call(text_: str = "hi") -> Completion:
    return Completion(tool_calls=[ToolCall(name="echo", arguments={"text": text_})],
                      usage=Usage(prompt_tokens=1, completion_tokens=1))


class EchoArgs(BaseModel):
    text: str


def _budget() -> RunBudget:
    return RunBudget(max_steps=6, max_wall_clock_seconds=30)


# --- the race itself --------------------------------------------------------

def test_a_cancel_during_the_final_model_call_is_not_overwritten_by_completed():
    run_id = _new_run()
    provider = Scripted(
        [_answer("Here is the full answer the model produced anyway.")],
        during={1: lambda: _cancel_from_another_session(run_id)},
    )
    db = SessionLocal()
    run = RunRepository(db, identity=UNSCOPED).get(run_id)
    result = execute_run(db, run, provider, ToolRegistry(), _budget(), label="fake")
    db.close()

    stored = _get(run_id)
    assert stored.status == RunStatus.CANCELLED.value          # was COMPLETED before M-19
    assert stored.error == CANCELLED_BY_USER
    assert result.status is RunStatus.CANCELLED
    # The work is not thrown away: the answer is kept next to the cancel.
    assert stored.final_answer == "Here is the full answer the model produced anyway."
    assert stored.finished_at is not None


def test_a_cancel_during_a_tool_call_stops_the_run_at_the_next_step():
    run_id = _new_run()
    registry = ToolRegistry()

    @registry.register(description="Echo.")
    def echo(args: EchoArgs) -> ToolResult:
        _cancel_from_another_session(run_id)                   # user clicks Stop mid-tool
        return ToolResult.success(args.text)

    provider = Scripted([_echo_call(), _answer("should never be asked for")])
    db = SessionLocal()
    run = RunRepository(db, identity=UNSCOPED).get(run_id)
    result = execute_run(db, run, provider, registry, _budget(), label="fake")
    db.close()

    assert result.status is RunStatus.CANCELLED
    assert provider.calls == 1                                 # no model call after the cancel
    assert _get(run_id).status == RunStatus.CANCELLED.value


def test_a_run_cancelled_before_it_starts_makes_no_model_call():
    run_id = _new_run()
    db = SessionLocal()
    repo = RunRepository(db, identity=UNSCOPED)
    run = repo.get(run_id)
    repo.start(run)
    _cancel_from_another_session(run_id)
    provider = Scripted([])
    result = execute_run(db, run, provider, ToolRegistry(), _budget(), label="fake")
    db.close()
    assert result.status is RunStatus.CANCELLED
    assert provider.calls == 0


# --- finish() is first-writer-wins --------------------------------------------

def test_finish_only_ends_a_run_once():
    run_id = _new_run()
    assert _cancel_from_another_session(run_id) is True
    db = SessionLocal()
    repo = RunRepository(db, identity=UNSCOPED)
    run = repo.get(run_id)
    assert repo.finish(run, RunStatus.COMPLETED, answer="late") is False
    # The losing call reloads the run, so the caller sees what actually won.
    assert run.status == RunStatus.CANCELLED.value
    db.close()
    assert _get(run_id).final_answer is None


def test_two_writers_racing_to_end_a_run_produce_exactly_one_winner():
    """Both read the run as running, then both try to end it at the same time.
    Repeated, because a race that passes once proves little."""
    for _ in range(10):
        run_id = _new_run()
        barrier = threading.Barrier(2)
        won: dict[str, bool] = {}

        def end(as_status: RunStatus, key: str, run_id=run_id, barrier=barrier, won=won) -> None:
            db = SessionLocal()
            try:
                repo = RunRepository(db, identity=UNSCOPED)
                run = repo.get(run_id)          # both see `created`
                barrier.wait()
                won[key] = repo.finish(run, as_status, answer=key)
            finally:
                db.close()

        threads = [threading.Thread(target=end, args=(RunStatus.CANCELLED, "cancel")),
                   threading.Thread(target=end, args=(RunStatus.COMPLETED, "complete"))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        assert sorted(won.values()) == [False, True]
        winner = "cancel" if won["cancel"] else "complete"
        stored = _get(run_id)
        expected = RunStatus.CANCELLED if winner == "cancel" else RunStatus.COMPLETED
        assert stored.status == expected.value
        assert stored.final_answer == winner


# --- cancel vs the queue and shutdown --------------------------------------------

def test_a_cancelled_queued_run_is_never_claimed():
    run_id = _new_run()
    _cancel_from_another_session(run_id)
    db = SessionLocal()
    assert claim(db, run_id=run_id) is None
    assert claim(db) is None
    db.close()


def test_a_run_cancelled_during_a_deploy_is_not_put_back_on_the_queue():
    """A deploy and a cancel arrive in the same step: the cancel wins, or the
    next process would claim the run and start it again."""
    run_id = _new_run()
    registry = ToolRegistry()

    @registry.register(description="Echo.")
    def echo(args: EchoArgs) -> ToolResult:
        run_slots.shutting_down.set()
        _cancel_from_another_session(run_id)
        return ToolResult.success(args.text)

    db = SessionLocal()
    run = claim(db, run_id=run_id)
    result = execute_run(db, run, Scripted([_echo_call()]), registry, _budget(), label="fake")
    db.close()

    assert result.status is RunStatus.CANCELLED
    assert _get(run_id).status == RunStatus.CANCELLED.value
    db = SessionLocal()
    assert claim(db) is None
    db.close()


# --- the endpoint -------------------------------------------------------------------

@pytest.fixture
def client(monkeypatch):
    from app.core.rate_limit import limiter
    from app.llm.manager import Mode, ResolvedProvider

    class FakeProvider:
        name, model = "fake", "fake-1"

    resolved = ResolvedProvider(
        provider=FakeProvider(), mode=Mode.BYOK, budget=_budget(),
        label="Fake", provider_name="fake", model="fake-1",
    )
    monkeypatch.setattr("app.api.v1.runs.resolve", lambda ctx, **kw: resolved)
    monkeypatch.setattr("app.api.v1.runs._execute_in_background", lambda *a, **k: None)
    limiter.reset()
    yield TestClient(app)
    limiter.reset()


def _start(client: TestClient) -> tuple[int, dict]:
    token = client.get("/api/v1/identity").json()["token"]
    headers = {"X-Identity": token}
    run_id = client.post("/api/v1/runs", json={"goal": "stop me"}, headers=headers).json()["run_id"]
    db = SessionLocal()
    repo = RunRepository(db, identity=UNSCOPED)
    repo.start(repo.get(run_id))
    db.close()
    return run_id, headers


def test_cancel_with_only_the_cookie_is_refused(client):
    """Cross-site request forgery: another site's form POST carries the
    SameSite=None cookie but cannot set a header (audit §2.5)."""
    run_id, _ = _start(client)
    r = client.post(f"/api/v1/runs/{run_id}/cancel")       # cookie only
    assert r.status_code == 403
    assert r.json()["detail"]["reason"] == "identity_header_required"
    assert _get(run_id).status == RunStatus.RUNNING.value


def test_cancel_with_the_header_stops_the_run(client):
    run_id, headers = _start(client)
    r = client.post(f"/api/v1/runs/{run_id}/cancel", headers=headers)
    assert r.status_code == 200
    assert r.json()["status"] == RunStatus.CANCELLED.value


def test_cancelling_twice_keeps_the_first_cancel(client):
    run_id, headers = _start(client)
    client.post(f"/api/v1/runs/{run_id}/cancel", headers=headers)
    first = _get(run_id).finished_at
    again = client.post(f"/api/v1/runs/{run_id}/cancel", headers=headers)
    assert again.status_code == 200
    assert _get(run_id).finished_at == first


def test_a_cancel_between_the_claim_and_the_start_is_not_overwritten():
    """A cancel that lands between claim() and start() must stand.

    The old start() assigned `running` unconditionally and survived this only
    because SQLAlchemy skips writing a column set to the value it already
    holds in memory (claim() had loaded `running`). Since M-23 start() is a
    conditional UPDATE, so the guarantee no longer rests on that detail. This
    test passes on both versions; it guards the behaviour, not a past bug."""
    run_id = _new_run()
    db = SessionLocal()
    run = claim(db, run_id=run_id)
    _cancel_from_another_session(run_id)
    provider = Scripted([])
    result = execute_run(db, run, provider, ToolRegistry(), _budget(), label="fake")
    db.close()
    assert result.status is RunStatus.CANCELLED
    assert provider.calls == 0
    assert _get(run_id).status == RunStatus.CANCELLED.value
