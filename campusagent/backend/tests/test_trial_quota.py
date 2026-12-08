"""M-03 / P0-3: the hosted-trial quota is actually enforced.

Unlike test_runs_api's trial test, which monkeypatches `resolve` and so only
proves the 429 mapping, these tests go through the REAL resolve() with a real
quota_check against a real Postgres. Only the provider HTTP call and the
background execution are stubbed.
"""

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.api.v1.runs import _execute_in_background as REAL_EXECUTE_IN_BACKGROUND
from app.core.budget import BudgetState, RunBudget
from app.core.config import get_settings
from app.core.database import SessionLocal
from app.core.identity import COOKIE_NAME, issue
from app.main import app
from app.models.run import Run


@pytest.fixture
def trial(monkeypatch):
    """A deployment with the hosted trial switched on and tiny limits, and a
    clean slate of trial runs before and after."""
    from app.core.rate_limit import limiter

    s = get_settings()
    monkeypatch.setattr(s, "hosted_api_key", "hosted-test-key")
    monkeypatch.setattr(s, "hosted_provider", "gemini")
    monkeypatch.setattr(s, "trial_runs_per_identity", 2)
    monkeypatch.setattr(s, "trial_runs_per_ip", 5)
    monkeypatch.setattr(s, "trial_global_daily_runs", 100)
    monkeypatch.setattr("app.api.v1.runs._execute_in_background", lambda *a, **k: None)

    def wipe():
        db = SessionLocal()
        db.execute(delete(Run).where(Run.mode == "trial"))
        db.commit()
        db.close()

    wipe()
    limiter.reset()
    yield s
    limiter.reset()
    wipe()


def _client_for(identity_token: str | None = None) -> TestClient:
    c = TestClient(app)
    if identity_token:
        c.cookies.set(COOKIE_NAME, identity_token)
    return c


def _post(c: TestClient):
    return c.post("/api/v1/runs", json={"goal": "What is 2 plus 2?"})


# --- the three ceilings ------------------------------------------------------

def test_per_identity_limit_is_enforced(trial):
    c = _client_for(issue().token)
    assert _post(c).status_code == 202
    assert _post(c).status_code == 202
    r = _post(c)
    assert r.status_code == 429
    assert r.json()["detail"]["reason"] == "trial_exhausted"


def test_minting_new_identities_is_stopped_by_the_per_ip_limit(trial):
    """Identities are free to mint, so the per-identity limit alone stops
    nobody. Every TestClient request comes from the same host, i.e. one IP."""
    statuses = []
    for _ in range(8):
        c = _client_for(issue().token)  # a fresh identity every time
        statuses.append(_post(c).status_code)
    assert statuses.count(202) == trial.trial_runs_per_ip
    assert statuses[trial.trial_runs_per_ip:] == [429] * (8 - trial.trial_runs_per_ip)


def test_global_daily_limit_caps_the_bill(trial, monkeypatch):
    monkeypatch.setattr(trial, "trial_runs_per_ip", 1000)
    monkeypatch.setattr(trial, "trial_global_daily_runs", 3)
    statuses = [_post(_client_for(issue().token)).status_code for _ in range(5)]
    assert statuses == [202, 202, 202, 429, 429]


def test_a_refusal_does_not_consume_quota(trial):
    c = _client_for(issue().token)
    for _ in range(2):
        _post(c)
    for _ in range(3):
        assert _post(c).status_code == 429
    db = SessionLocal()
    try:
        assert db.query(Run).filter(Run.mode == "trial").count() == 2
    finally:
        db.close()


def test_byok_runs_are_not_counted_against_the_trial(trial, monkeypatch):
    from app.llm.manager import Mode, ResolvedProvider

    real_resolve = __import__("app.llm.manager", fromlist=["resolve"]).resolve

    def resolve(ctx, quota_check=None):
        if ctx.byok is not None:  # don't call a real BYOK provider
            return ResolvedProvider(provider=object(), mode=Mode.BYOK, budget=RunBudget(),
                                    label="byok", provider_name="groq", model="m")
        return real_resolve(ctx, quota_check=quota_check)

    monkeypatch.setattr("app.api.v1.runs.resolve", resolve)
    c = _client_for(issue().token)
    for _ in range(3):
        r = c.post("/api/v1/runs", json={"goal": "x", "byok": {"provider": "groq", "api_key": "k"}})
        assert r.status_code == 202
    assert _post(c).status_code == 202  # trial allowance untouched by BYOK runs


def test_the_client_ip_is_stored_hashed_never_raw(trial):
    r = _post(_client_for(issue().token))
    db = SessionLocal()
    try:
        run = db.get(Run, r.json()["run_id"])
        assert run.client_ip_hash and len(run.client_ip_hash) == 32
        assert "testclient" not in run.client_ip_hash
    finally:
        db.close()


def test_concurrent_requests_cannot_overshoot_the_limit(trial, monkeypatch):
    """Count-then-insert is a race: without the advisory lock, N parallel
    requests can all count below the limit and all insert."""
    monkeypatch.setattr(trial, "trial_runs_per_ip", 1000)
    monkeypatch.setattr(trial, "trial_global_daily_runs", 4)
    start = threading.Barrier(10)

    def fire(_):
        c = _client_for(issue().token)
        start.wait()
        return _post(c).status_code

    with ThreadPoolExecutor(max_workers=10) as pool:
        statuses = list(pool.map(fire, range(10)))
    assert statuses.count(202) == 4, statuses
    assert statuses.count(429) == 6, statuses


# --- trial tool set and token ceiling ---------------------------------------

def test_trial_runs_get_only_the_trial_tools(trial, monkeypatch):
    from app.llm.manager import RunContext, resolve

    monkeypatch.setattr(trial, "trial_tools", "knowledge_search,calculator")
    resolved = resolve(RunContext(identity=str(uuid.uuid4())))
    assert resolved.allowed_tools == ("knowledge_search", "calculator")
    assert resolved.budget.max_tokens == trial.trial_max_tokens


def test_background_execution_receives_the_restricted_registry(trial, monkeypatch):
    """The allow-list only matters if the executing loop actually gets the
    reduced registry. Calls the REAL background function (captured at import,
    before the fixture neutralised it) with execute_run stubbed."""
    from app.llm.manager import RunContext, resolve

    seen = {}
    monkeypatch.setattr(
        "app.agent.loop.execute_run",
        lambda db, run, provider, tools, budget, **kw: seen.setdefault("names", tools.names()),
    )
    resolved = resolve(RunContext(identity="someone"))
    run_id = _post(_client_for(issue().token)).json()["run_id"]
    REAL_EXECUTE_IN_BACKGROUND(run_id, resolved)
    assert sorted(seen["names"]) == ["calculator", "knowledge_search"]


def test_registry_subset_never_widens():
    from app.tools import registry

    sub = registry.subset(("calculator", "no_such_tool"))
    assert sub.names() == ["calculator"]
    assert sub.get("web_read") is None


def test_token_ceiling_stops_the_budget():
    b = RunBudget(max_steps=10, max_wall_clock_seconds=60, max_tokens=1000)
    assert b.check() is BudgetState.OK
    b.add_tokens(600, 300)
    assert b.check() is BudgetState.OK
    b.add_tokens(100, None)  # a provider that reports no completion count
    assert b.check() is BudgetState.TOKENS_EXHAUSTED
    assert "token limit" in b.describe(BudgetState.TOKENS_EXHAUSTED)
