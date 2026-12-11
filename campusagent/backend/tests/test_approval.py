"""M-23: human-in-the-loop approval gates.

No built-in tool changes anything yet, so these tests register an effectful
test tool (`send_email`) that records what it was asked to do. Real Postgres:
the pause, the decision and the resume go through the queue and the API.
"""

import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from campusai_llm.base import Completion, ToolCall, Usage
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlalchemy import text

from app.agent.loop import Orchestration, execute_run
from app.agent.worker import Dispatcher
from app.core.budget import RunBudget
from app.core.database import SessionLocal
from app.core.run_queue import claim, local_keys
from app.core.run_slots import run_slots
from app.llm.manager import Mode, ResolvedProvider
from app.main import app
from app.models.run import Run, RunStatus
from app.repositories.run_repository import UNSCOPED, RunRepository
from app.tools.base import ToolResult
from app.tools.registry import ToolRegistry


class EmailArgs(BaseModel):
    to: str
    body: str


class LookupArgs(BaseModel):
    query: str


SENT: list[dict] = []


def tools() -> ToolRegistry:
    r = ToolRegistry()

    @r.register(description="Send an email.", effectful=True, idempotent=False)
    def send_email(args: EmailArgs) -> ToolResult:
        SENT.append(args.model_dump())
        return ToolResult.success(f"sent to {args.to}")

    @r.register(description="Look something up.")
    def lookup(args: LookupArgs) -> ToolResult:
        return ToolResult.success(f"found {args.query}", rendered=f"[1] doc.md\nfound {args.query}")

    return r


class Scripted:
    name, model = "fake", "fake-1"

    def __init__(self, script):
        self.script = list(script)
        self.seen: list[list[str]] = []

    def complete(self, messages, tools=None, temperature=0.0):
        self.seen.append([m.content for m in messages])
        return self.script.pop(0)


def email_call(to="warden@sitare.org") -> Completion:
    return Completion(text="I'll email the warden.",
                      tool_calls=[ToolCall(name="send_email", arguments={"to": to, "body": "Hostel rules differ."})],
                      usage=Usage(prompt_tokens=4, completion_tokens=2))


def answer(t: str) -> Completion:
    return Completion(text=t, usage=Usage(prompt_tokens=4, completion_tokens=2))


ORCH = Orchestration(max_reflections=0)


@pytest.fixture(autouse=True)
def _clean():
    db = SessionLocal()
    db.execute(text("UPDATE runs SET status = 'failed' WHERE status IN ('created', 'awaiting_approval')"))
    db.commit()
    db.close()
    SENT.clear()
    local_keys.reset()
    run_slots.shutting_down.clear()
    yield
    local_keys.reset()


def _get(run_id: int) -> Run:
    db = SessionLocal()
    run = db.get(Run, run_id)
    db.expunge(run)
    db.close()
    return run


def _start(script, *, mode="trial", identity="test") -> tuple[int, object]:
    """Create a run and execute it until it pauses (or ends)."""
    db = SessionLocal()
    repo = RunRepository(db, identity=UNSCOPED)
    run = repo.create("email the warden about the hostel rules", identity=identity, mode=mode)
    claim(db, run_id=run.id)
    result = execute_run(db, run, Scripted(script), tools(),
                         RunBudget(max_steps=8, max_wall_clock_seconds=30), orchestration=ORCH)
    run_id = run.id
    db.close()
    return run_id, result


def _decide(run_id: int, decision: str, note: str | None = None) -> None:
    """What the endpoint writes, without HTTP."""
    from app.models.step import StepKind

    db = SessionLocal()
    repo = RunRepository(db, identity=UNSCOPED)
    run = repo.get(run_id)
    pending = repo.pending_approval(run_id)
    run.status = RunStatus.CREATED.value
    run.heartbeat_at = datetime.now(UTC)
    repo.add_step(run, StepKind.APPROVAL.value, tool_name=pending.tool_name,
                  output={"decision": decision, "note": note, "call_idx": pending.idx})
    db.close()


def _resume(script) -> tuple[object, Scripted]:
    db = SessionLocal()
    run = claim(db)
    assert run is not None, "the decided run was not back on the queue"
    provider = Scripted(script)
    result = execute_run(db, run, provider, tools(), RunBudget(max_steps=8, max_wall_clock_seconds=30),
                         orchestration=ORCH)
    db.close()
    return result, provider


# --- registration ------------------------------------------------------------------

def test_an_effectful_tool_requires_approval_by_default():
    r = tools()
    assert r.get("send_email").requires_approval is True
    assert r.get("lookup").requires_approval is False


def test_an_effectful_tool_cannot_be_cached_or_run_in_parallel():
    r = ToolRegistry()
    with pytest.raises(ValueError, match="idempotent=False"):
        @r.register(description="Pay.", effectful=True)
        def pay(args: EmailArgs) -> ToolResult:
            return ToolResult.success("paid")


def test_no_built_in_tool_is_effectful():
    from app.tools import registry

    assert [t.name for t in registry.all() if t.effectful or t.requires_approval] == []


# --- pause --------------------------------------------------------------------------

def test_the_run_pauses_before_the_tool_runs():
    run_id, result = _start([email_call()])
    assert result.status is RunStatus.AWAITING_APPROVAL
    assert SENT == []                                   # nothing was sent
    stored = _get(run_id)
    assert stored.status == RunStatus.AWAITING_APPROVAL.value
    assert stored.finished_at is None
    db = SessionLocal()
    pending = RunRepository(db, identity=UNSCOPED).pending_approval(run_id)
    db.close()
    assert pending.tool_name == "send_email"
    assert pending.input == {"to": "warden@sitare.org", "body": "Hostel rules differ."}


def test_a_paused_run_is_not_claimed_or_reaped_as_abandoned():
    from app.core.reaper import reap_stale_runs

    run_id, _ = _start([email_call()])
    db = SessionLocal()
    assert claim(db) is None
    run = db.get(Run, run_id)
    run.heartbeat_at = datetime.now(UTC) - timedelta(hours=2)   # long past the stale-run limit
    db.commit()
    reap_stale_runs(db)
    db.close()
    assert _get(run_id).status == RunStatus.AWAITING_APPROVAL.value


# --- approve / reject ------------------------------------------------------------------

def test_approve_runs_exactly_the_approved_call_then_continues():
    run_id, _ = _start([email_call()])
    _decide(run_id, "approved")
    result, provider = _resume([answer("I emailed the warden about the differences.")])
    assert result.status is RunStatus.COMPLETED
    assert SENT == [{"to": "warden@sitare.org", "body": "Hostel rules differ."}]
    # The model saw the action's result, not a fresh decision.
    assert len(provider.seen) == 1
    assert "sent to warden@sitare.org" in "\n".join(provider.seen[0])
    kinds = [s["kind"] for s in result.trace]
    assert kinds == ["thought", "tool_call", "approval", "observation", "final"]


def test_reject_does_not_run_the_tool_and_tells_the_model():
    run_id, _ = _start([email_call()])
    _decide(run_id, "rejected", note="don't email staff")
    result, provider = _resume([answer("I did not send the email, as you asked; here is the comparison.")])
    assert result.status is RunStatus.COMPLETED
    assert SENT == []
    transcript = "\n".join(provider.seen[0])
    assert "rejected this action (don't email staff)" in transcript
    obs = [s for s in result.trace if s["kind"] == "observation"][0]
    assert obs["output"]["meta"]["rejected"] is True


def test_the_approved_call_counts_against_the_tools_limit():
    run_id, _ = _start([email_call()])
    _decide(run_id, "approved")
    db = SessionLocal()
    run = claim(db)
    budget = RunBudget(max_steps=8, max_wall_clock_seconds=30, max_calls_per_tool=1)
    result = execute_run(db, run, Scripted([email_call("again@sitare.org")]), tools(), budget,
                         orchestration=ORCH)
    db.close()
    assert len(SENT) == 1
    assert result.status is RunStatus.AWAITING_APPROVAL         # the second email asks again


def test_cancelling_a_paused_run_ends_it_without_the_action():
    run_id, _ = _start([email_call()])
    db = SessionLocal()
    repo = RunRepository(db, identity=UNSCOPED)
    assert repo.finish(repo.get(run_id), RunStatus.CANCELLED, error="Cancelled by the user.")
    db.close()
    db = SessionLocal()
    assert claim(db) is None
    db.close()
    assert SENT == []


def test_an_unanswered_approval_expires(monkeypatch):
    from app.core.config import get_settings
    from app.core.reaper import APPROVAL_EXPIRED, reap_stale_runs

    run_id, _ = _start([email_call()])
    db = SessionLocal()
    run = db.get(Run, run_id)
    run.heartbeat_at = datetime.now(UTC) - timedelta(seconds=get_settings().approval_timeout_seconds + 60)
    db.commit()
    reap_stale_runs(db)
    db.close()
    stored = _get(run_id)
    assert (stored.status, stored.error) == (RunStatus.FAILED.value, APPROVAL_EXPIRED)
    assert SENT == []


def test_an_old_run_approved_today_is_not_expired_from_the_queue():
    """Queue age counts from when the run was queued, not created."""
    from app.core.config import get_settings

    run_id, _ = _start([email_call()])
    db = SessionLocal()
    run = db.get(Run, run_id)
    run.created_at = datetime.now(UTC) - timedelta(seconds=get_settings().queue_max_age_seconds + 600)
    db.commit()
    db.close()
    _decide(run_id, "approved")
    db = SessionLocal()
    assert claim(db) is not None
    db.close()


# --- the whole story over HTTP -----------------------------------------------------------

@pytest.fixture
def client(monkeypatch):
    from app.core.rate_limit import limiter

    limiter.reset()
    run_slots.reset(capacity=4)
    yield TestClient(app)
    limiter.reset()


def _headers(c: TestClient) -> dict:
    return {"X-Identity": c.get("/api/v1/identity").json()["token"]}


def _paused_run_for(c: TestClient) -> int:
    from app.core.identity import verify

    identity = verify(_headers(c)["X-Identity"]).key
    run_id, _ = _start([email_call()], identity=identity)
    return run_id


def test_http_pending_approval_is_shown_on_the_run(client):
    run_id = _paused_run_for(client)
    body = client.get(f"/api/v1/runs/{run_id}", headers=_headers(client)).json()
    assert body["status"] == "awaiting_approval"
    assert body["pending_approval"]["tool"] == "send_email"
    assert body["pending_approval"]["arguments"]["to"] == "warden@sitare.org"


def test_http_the_stream_reports_the_pause_and_ends(client):
    run_id = _paused_run_for(client)
    token = _headers(client)["X-Identity"]
    with client.stream("GET", f"/api/v1/runs/{run_id}/events?token={token}") as r:
        body = "".join(r.iter_text())
    assert "event: awaiting_approval" in body
    assert "send_email" in body


def test_http_approve_needs_the_header(client):
    run_id = _paused_run_for(client)
    step_idx = client.get(f"/api/v1/runs/{run_id}", headers=_headers(client)).json()["pending_approval"]["step_idx"]
    r = client.post(f"/api/v1/runs/{run_id}/approve", json={"step_idx": step_idx})   # cookie only
    assert r.status_code == 403
    assert _get(run_id).status == RunStatus.AWAITING_APPROVAL.value


def test_http_a_stale_step_is_refused(client):
    run_id = _paused_run_for(client)
    r = client.post(f"/api/v1/runs/{run_id}/approve", json={"step_idx": 999}, headers=_headers(client))
    assert r.status_code == 409 and r.json()["detail"]["reason"] == "stale_approval"


def test_http_another_browser_cannot_approve(client):
    run_id = _paused_run_for(client)
    other = TestClient(app)
    r = other.post(f"/api/v1/runs/{run_id}/approve", json={"step_idx": 0}, headers=_headers(other))
    assert r.status_code == 404


def test_http_approving_twice_applies_once(client):
    run_id = _paused_run_for(client)
    headers = _headers(client)
    step_idx = client.get(f"/api/v1/runs/{run_id}", headers=headers).json()["pending_approval"]["step_idx"]
    codes: list[int] = []
    barrier = threading.Barrier(2)

    def approve():
        c = TestClient(app)
        barrier.wait()
        codes.append(c.post(f"/api/v1/runs/{run_id}/approve", json={"step_idx": step_idx},
                            headers=headers).status_code)

    threads = [threading.Thread(target=approve) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert sorted(codes) == [200, 409]
    db = SessionLocal()
    decisions = [s for s in RunRepository(db, identity=UNSCOPED).steps(run_id) if s.kind == "approval"]
    db.close()
    assert len(decisions) == 1


def test_http_approve_then_the_dispatcher_finishes_the_run(client, monkeypatch):
    run_id = _paused_run_for(client)
    headers = _headers(client)
    step_idx = client.get(f"/api/v1/runs/{run_id}", headers=headers).json()["pending_approval"]["step_idx"]

    provider = Scripted([answer("Email sent to the warden.")])
    monkeypatch.setattr("app.agent.worker.resolve", lambda ctx: ResolvedProvider(
        provider=provider, mode=Mode.TRIAL, budget=RunBudget(max_steps=8, max_wall_clock_seconds=30),
        label="fake", provider_name="fake", model="fake-1"))
    monkeypatch.setattr("app.tools.registry", tools())
    r = client.post(f"/api/v1/runs/{run_id}/approve", json={"step_idx": step_idx, "note": "ok"},
                    headers=headers)
    assert r.status_code == 200 and r.json()["status"] == "created"

    assert Dispatcher().dispatch_once() == 1
    deadline = time.monotonic() + 15
    while _get(run_id).status not in {s.value for s in RunStatus.terminal()}:
        assert time.monotonic() < deadline, "approved run did not finish"
        time.sleep(0.05)
    assert _get(run_id).status == RunStatus.COMPLETED.value
    assert SENT == [{"to": "warden@sitare.org", "body": "Hostel rules differ."}]


def test_http_a_byok_run_whose_key_is_gone_fails_clearly(client):
    from app.core.identity import verify

    identity = verify(_headers(client)["X-Identity"]).key
    run_id, _ = _start([email_call()], mode="byok", identity=identity)
    local_keys.reset()                                   # the process restarted
    headers = _headers(client)
    step_idx = client.get(f"/api/v1/runs/{run_id}", headers=headers).json()["pending_approval"]["step_idx"]
    r = client.post(f"/api/v1/runs/{run_id}/approve", json={"step_idx": step_idx}, headers=headers)
    assert r.status_code == 409 and r.json()["detail"]["reason"] == "key_lost"
    assert _get(run_id).status == RunStatus.FAILED.value
    assert SENT == []
