"""M-16 / P1-6, P1-7: admission control for runs and streams, a periodic
reaper that never touches live runs, and graceful shutdown.

Uses the real database (runs table) and the real HTTP stack; only provider
resolution and, where stated, background execution are stubbed.
"""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.core.database import SessionLocal
from app.core.run_slots import RunSlots, StreamSlots, run_slots, stream_slots
from app.main import app
from app.models.run import RunStatus
from app.repositories.run_repository import UNSCOPED, RunRepository


@pytest.fixture(autouse=True)
def _reset_limiter():
    from app.core.rate_limit import limiter
    limiter.reset()
    yield
    limiter.reset()


@pytest.fixture
def fake_resolution(monkeypatch):
    from app.core.budget import RunBudget
    from app.llm.manager import Mode, ResolvedProvider

    class FakeProvider:
        name, model = "fake", "fake-1"

    resolved = ResolvedProvider(
        provider=FakeProvider(), mode=Mode.BYOK,
        budget=RunBudget(max_steps=4, max_wall_clock_seconds=10),
        label="Fake", provider_name="fake", model="fake-1",
    )
    monkeypatch.setattr("app.api.v1.runs.resolve", lambda ctx, **kw: resolved)
    return resolved


def _post(c: TestClient):
    return c.post("/api/v1/runs", json={"goal": "x"})


# --- run admission -------------------------------------------------------------

def test_runs_beyond_capacity_and_queue_get_503_with_retry_after(fake_resolution, monkeypatch):
    # Background execution never happens, so admitted runs keep their slots,
    # exactly like runs that are still executing. With no room in the queue
    # either (M-18), the next run is refused.
    from app.core.config import get_settings

    monkeypatch.setattr("app.api.v1.runs._execute_in_background", lambda *a, **k: None)
    monkeypatch.setattr(get_settings(), "max_queued_runs", 0)
    run_slots.reset(capacity=2)
    c = TestClient(app)
    assert [_post(c).status_code for _ in range(2)] == [202, 202]
    r = _post(c)
    assert r.status_code == 503
    assert r.json()["detail"]["reason"] == "busy"
    assert r.headers["Retry-After"] == "15"


def test_a_refused_run_gives_its_slot_back(monkeypatch):
    """Every path that does not start a run must release the slot, or each
    refusal would permanently shrink capacity."""
    from app.llm.manager import NoProviderAvailable

    def refuse(ctx, **kw):
        raise NoProviderAvailable("bad key", reason="missing_key")

    monkeypatch.setattr("app.api.v1.runs.resolve", refuse)
    run_slots.reset(capacity=1)
    c = TestClient(app)
    for _ in range(3):
        assert _post(c).status_code == 400
    assert run_slots.in_use == 0


def test_a_finished_run_gives_its_slot_back(fake_resolution, monkeypatch):
    """The REAL background wrapper releases the slot when the run ends."""
    monkeypatch.setattr("app.agent.loop.execute_run", lambda *a, **k: None)
    run_slots.reset(capacity=1)
    c = TestClient(app)
    # TestClient runs background tasks before returning, so each run has
    # finished by the time the next request is made.
    assert [_post(c).status_code for _ in range(3)] == [202, 202, 202]
    assert run_slots.in_use == 0
    assert run_slots.active_ids() == set()


def test_no_new_runs_once_shutdown_has_begun(fake_resolution):
    run_slots.shutting_down.set()
    r = _post(TestClient(app))
    assert r.status_code == 503
    assert r.json()["detail"]["reason"] == "shutting_down"


def test_run_slots_unit():
    s = RunSlots(capacity=1)
    assert s.try_reserve()
    assert not s.try_reserve()
    s.attach(7)
    assert s.active_ids() == {7}
    s.release(7)
    assert s.active_ids() == set() and s.in_use == 0
    s.release(7)  # a double release never goes negative
    assert s.in_use == 0


# --- streams -------------------------------------------------------------------

def test_stream_slots_unit():
    s = StreamSlots(per_identity=2, total=3)
    assert s.try_open("a") and s.try_open("a")
    assert not s.try_open("a")          # per identity
    assert s.try_open("b")
    assert not s.try_open("c")          # total
    with s.held("a"):
        pass                            # held() releases on exit
    assert s.try_open("c")


def test_too_many_open_streams_is_429(fake_resolution, monkeypatch):
    monkeypatch.setattr("app.api.v1.runs._execute_in_background", lambda *a, **k: None)
    c = TestClient(app)
    run_id = _post(c).json()["run_id"]
    monkeypatch.setattr(stream_slots, "per_identity", 0)
    r = c.get(f"/api/v1/runs/{run_id}/events")
    assert r.status_code == 429


def test_a_finished_stream_gives_its_slot_back(fake_resolution, monkeypatch):
    monkeypatch.setattr("app.api.v1.runs._execute_in_background", lambda *a, **k: None)
    c = TestClient(app)
    run_id = _post(c).json()["run_id"]
    db = SessionLocal()
    run = RunRepository(db, identity=UNSCOPED).get(run_id)
    RunRepository(db, identity=UNSCOPED).finish(run, RunStatus.COMPLETED, answer="done")
    db.close()

    monkeypatch.setattr(stream_slots, "per_identity", 1)
    for _ in range(3):  # sequential streams on one identity all succeed
        with c.stream("GET", f"/api/v1/runs/{run_id}/events") as r:
            assert r.status_code == 200
            assert "event: done" in "".join(r.iter_text())


# --- reaper and shutdown ---------------------------------------------------------

def _stale_run(goal: str) -> int:
    db = SessionLocal()
    repo = RunRepository(db, identity=UNSCOPED)
    run = repo.create(goal, identity="test")
    repo.start(run)
    run.heartbeat_at = datetime.now(UTC) - timedelta(hours=2)
    db.commit()
    run_id = run.id
    db.close()
    return run_id


def _status(run_id: int) -> tuple[str, str | None]:
    db = SessionLocal()
    run = RunRepository(db, identity=UNSCOPED).get(run_id)
    out = (run.status, run.error)
    db.close()
    return out


def test_periodic_reaper_never_reaps_a_run_this_process_is_executing():
    from app.core.reaper import reap_stale_runs

    live, dead = _stale_run("live"), _stale_run("dead")
    db = SessionLocal()
    reap_stale_runs(db, exclude={live})
    db.close()
    assert _status(live)[0] == RunStatus.RUNNING.value
    assert _status(dead)[0] == RunStatus.FAILED.value


def test_unstarted_runs_are_detected_so_their_slots_can_be_freed():
    from app.core.reaper import unstarted_run_ids

    db = SessionLocal()
    repo = RunRepository(db, identity=UNSCOPED)
    old = repo.create("never started", identity="test")
    old.created_at = datetime.now(UTC) - timedelta(minutes=10)
    fresh = repo.create("just admitted", identity="test")
    db.commit()
    found = unstarted_run_ids(db, {old.id, fresh.id})
    db.close()
    assert found == {old.id}


def _in_flight(goal: str, mode: str) -> int:
    db = SessionLocal()
    repo = RunRepository(db, identity=UNSCOPED)
    run = repo.create(goal, identity="test", mode=mode)
    repo.start(run)
    run.attempts = 1
    db.commit()
    run_id = run.id
    db.close()
    return run_id


def test_shutdown_requeues_trial_runs_fails_byok_and_stops_admission():
    """M-18: a deploy no longer kills in-flight runs. A trial run goes back on
    the queue for the next process to resume; a BYOK run cannot (its key is
    not stored) and is failed with a message saying so."""
    from app.core.run_queue import BYOK_INTERRUPTED
    from app.main import _interrupt_active_runs

    trial, byok = _in_flight("in flight", "trial"), _in_flight("in flight", "byok")
    for run_id in (trial, byok):
        run_slots.try_reserve()
        run_slots.attach(run_id)
    asyncio.run(_interrupt_active_runs())

    assert _status(trial) == (RunStatus.CREATED.value, None)
    assert _status(byok) == (RunStatus.FAILED.value, BYOK_INTERRUPTED)
    assert run_slots.shutting_down.is_set()
    assert not run_slots.try_reserve()


@pytest.mark.parametrize("mode,expected", [("trial", RunStatus.CREATED), ("byok", RunStatus.FAILED)])
def test_the_loop_stops_at_a_step_boundary_when_shutting_down(mode, expected):
    from app.agent.loop import execute_run
    from app.core.budget import RunBudget
    from app.tools.registry import ToolRegistry

    class NeverAsked:
        name, model = "fake", "fake-1"

        def complete(self, *a, **k):  # pragma: no cover - must not be reached
            raise AssertionError("the loop called the provider after shutdown began")

    db = SessionLocal()
    run = RunRepository(db, identity=UNSCOPED).create("stop me", identity="test", mode=mode)
    db.commit()
    run_slots.shutting_down.set()
    result = execute_run(db, run, NeverAsked(), ToolRegistry(),
                         RunBudget(max_steps=4, max_wall_clock_seconds=10), label="Fake")
    db.close()
    assert result.status == expected
    assert _status(run.id)[0] == expected.value
