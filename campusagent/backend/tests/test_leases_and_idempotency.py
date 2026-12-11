"""M-35 fixes, each from a failure-injection experiment (deploy/scripts/chaos.py):

- Leases. A SIGKILLed agent left its runs `running` for 15 minutes: the
  heartbeat moved only when a step finished, so staleness had to outlast the
  slowest step. Now each process renews the leases of the runs it executes
  (renew_leases), and a run is stale after run_stale_after_seconds.
- Idempotency-Key on POST /runs. A double-sent request started two runs.
"""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.core.database import SessionLocal
from app.core.run_slots import run_slots
from app.main import app
from app.models.run import Run, RunStatus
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
    # Admitted runs never execute: each keeps its slot, as a live run would.
    monkeypatch.setattr("app.api.v1.runs._execute_in_background", lambda *a, **k: None)
    return resolved


def _running(goal: str, *, owner: str, heartbeat_age: timedelta, mode: str = "trial") -> int:
    db = SessionLocal()
    run = RunRepository(db, identity=UNSCOPED).create(goal, identity="test", mode=mode)
    run.status = RunStatus.RUNNING.value
    run.lease_owner = owner
    run.attempts = 1
    run.heartbeat_at = datetime.now(UTC) - heartbeat_age
    db.commit()
    run_id = run.id
    db.close()
    return run_id


def _row(run_id: int) -> Run:
    db = SessionLocal()
    run = db.get(Run, run_id)
    db.expunge(run)
    db.close()
    return run


# --- leases -----------------------------------------------------------------------

def test_renewal_refreshes_only_this_process_s_running_runs():
    from app.core.reaper import renew_leases
    from app.core.run_queue import WORKER_ID

    old = timedelta(minutes=10)
    mine = _running("mine", owner=WORKER_ID, heartbeat_age=old)
    other = _running("another process's", owner="elsewhere:1:abc", heartbeat_age=old)
    finished = _running("finished", owner=WORKER_ID, heartbeat_age=old)
    db = SessionLocal()
    db.get(Run, finished).status = RunStatus.COMPLETED.value
    db.commit()

    assert renew_leases(db, {mine, other, finished}) == 1
    db.close()
    fresh = datetime.now(UTC) - timedelta(seconds=5)
    assert _row(mine).heartbeat_at.replace(tzinfo=UTC) > fresh
    assert _row(other).heartbeat_at.replace(tzinfo=UTC) < fresh
    assert _row(finished).heartbeat_at.replace(tzinfo=UTC) < fresh


def test_a_crashed_process_s_run_is_resumed_after_minutes_not_a_quarter_hour(monkeypatch):
    """The experiment's case: the process holding the run is gone, so nothing
    renews it. Past run_stale_after_seconds it goes back on the queue."""
    from app.core.config import get_settings
    from app.core.reaper import reap_stale_runs

    monkeypatch.setattr(get_settings(), "run_stale_after_seconds", 120)
    dead = _running("process was killed", owner="dead:8:aaa", heartbeat_age=timedelta(minutes=3))
    alive = _running("long model call, lease renewed", owner="live:9:bbb", heartbeat_age=timedelta(seconds=20))

    db = SessionLocal()
    reap_stale_runs(db)
    db.close()
    assert _row(dead).status == RunStatus.CREATED.value       # requeued, resumes from its trace
    assert _row(dead).lease_owner is None
    assert _row(alive).status == RunStatus.RUNNING.value


def test_staleness_is_configurable_and_defaults_to_two_minutes():
    from app.core.config import Settings

    assert Settings.model_fields["run_stale_after_seconds"].default == 120
    assert Settings.model_fields["lease_renew_seconds"].default == 15


# --- Idempotency-Key ----------------------------------------------------------------

def _goal(text: str) -> str:
    """The test database outlives a session: every goal is unique to this run."""
    return f"idem: {text} {uuid.uuid4().hex[:8]}"


def _count(goal: str) -> int:
    db = SessionLocal()
    n = db.scalar(select(func.count()).select_from(Run).where(Run.goal == goal))
    db.close()
    return n


def test_a_repeated_request_returns_the_first_run(fake_resolution):
    c = TestClient(app)
    goal = _goal("repeated request")
    first = c.post("/api/v1/runs", json={"goal": goal}, headers={"Idempotency-Key": "k-repeat"})
    second = c.post("/api/v1/runs", json={"goal": goal}, headers={"Idempotency-Key": "k-repeat"})
    assert first.status_code == second.status_code == 202
    assert second.json()["run_id"] == first.json()["run_id"]
    assert second.headers["Idempotent-Replayed"] == "true"
    assert "Idempotent-Replayed" not in first.headers
    assert _count(goal) == 1
    assert run_slots.in_use == 1          # the replay gave its slot back


def test_the_same_key_for_a_different_goal_is_refused(fake_resolution):
    c = TestClient(app)
    other = _goal("other goal")
    c.post("/api/v1/runs", json={"goal": _goal("first goal")}, headers={"Idempotency-Key": "k-reuse"})
    r = c.post("/api/v1/runs", json={"goal": other}, headers={"Idempotency-Key": "k-reuse"})
    assert r.status_code == 409
    assert r.json()["detail"]["reason"] == "idempotency_key_reused"
    assert _count(other) == 0


def test_keys_are_per_caller(fake_resolution):
    goal = _goal("two callers, one key")
    a = TestClient(app).post("/api/v1/runs", json={"goal": goal}, headers={"Idempotency-Key": "k-shared"})
    b = TestClient(app).post("/api/v1/runs", json={"goal": goal}, headers={"Idempotency-Key": "k-shared"})
    assert a.json()["run_id"] != b.json()["run_id"]
    assert _count(goal) == 2


def test_without_a_key_nothing_changes(fake_resolution):
    c = TestClient(app)
    goal = _goal("no key")
    ids = {c.post("/api/v1/runs", json={"goal": goal}).json()["run_id"] for _ in range(2)}
    assert len(ids) == 2


# Non-ASCII goes as raw bytes: the HTTP client will not encode a str header.
@pytest.mark.parametrize("key", ["", "x" * 129, "café".encode("latin-1"), "tab\there"])
def test_malformed_keys_are_refused(fake_resolution, key):
    r = TestClient(app).post("/api/v1/runs", json={"goal": "idem: bad key"}, headers={"Idempotency-Key": key})
    assert r.status_code == 400
    assert r.json()["detail"]["reason"] == "bad_idempotency_key"


def test_concurrent_copies_are_settled_by_the_unique_index(fake_resolution, monkeypatch):
    """Both copies pass the lookup before either inserts: the second insert
    hits the unique index and the request is answered with the first run."""
    goal = _goal("concurrent copies")
    c = TestClient(app)
    first = c.post("/api/v1/runs", json={"goal": goal}, headers={"Idempotency-Key": "k-race"}).json()["run_id"]

    real = RunRepository.by_idempotency_key
    calls = {"n": 0}

    def miss_first(self, identity, key):
        calls["n"] += 1
        return None if calls["n"] == 1 else real(self, identity, key)

    monkeypatch.setattr(RunRepository, "by_idempotency_key", miss_first)
    r = c.post("/api/v1/runs", json={"goal": goal}, headers={"Idempotency-Key": "k-race"})
    assert r.status_code == 202
    assert r.json()["run_id"] == first
    assert r.headers["Idempotent-Replayed"] == "true"
    assert _count(goal) == 1
    assert run_slots.in_use == 1


# --- found by the load test (M-36) ----------------------------------------------------

def test_a_failed_claim_gives_its_slot_back(monkeypatch):
    """Under load claim() timed out waiting for a connection, and the slot the
    dispatcher had reserved was never released: capacity shrank for good."""
    from sqlalchemy.exc import TimeoutError as PoolTimeout

    from app.agent.worker import Dispatcher

    def timeout(*a, **k):
        raise PoolTimeout("QueuePool limit reached")

    monkeypatch.setattr("app.agent.worker.claim", timeout)
    run_slots.reset(capacity=2)
    with pytest.raises(PoolTimeout):
        Dispatcher().dispatch_once()
    assert run_slots.in_use == 0


def test_a_run_that_loses_the_database_is_requeued_not_failed(monkeypatch):
    from sqlalchemy.exc import TimeoutError as PoolTimeout

    from app.agent.worker import execute_claimed

    run_id = _running("database blip", owner="me:1:abc", heartbeat_age=timedelta(0))

    def no_connection(*a, **k):
        raise PoolTimeout("QueuePool limit reached")

    monkeypatch.setattr("app.agent.loop.execute_run", no_connection)
    execute_claimed(run_id, SimpleNamespace(allowed_tools=None, provider=None, budget=None, label="t"))
    run = _row(run_id)
    assert run.status == RunStatus.CREATED.value      # resumes from its trace
    assert run.error is None


def test_a_run_that_breaks_for_other_reasons_still_fails_with_a_message(monkeypatch):
    from app.agent.worker import execute_claimed

    run_id = _running("real bug", owner="me:1:abc", heartbeat_age=timedelta(0))

    def bug(*a, **k):
        raise KeyError("oops")

    monkeypatch.setattr("app.agent.loop.execute_run", bug)
    execute_claimed(run_id, SimpleNamespace(allowed_tools=None, provider=None, budget=None, label="t"))
    run = _row(run_id)
    assert run.status == RunStatus.FAILED.value
    assert "Run crashed: KeyError" in run.error
