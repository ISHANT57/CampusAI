"""Runs API — start an agent run, watch it think.

Endpoints:

    POST /runs                 accept a goal, return 202 + run_id immediately
    GET  /runs/{id}            status and full trace
    GET  /runs/{id}/events     Server-Sent Events, resumable
    POST /runs/{id}/cancel     stop it at the next step
    POST /runs/{id}/approve    let a paused tool call run (M-23)
    POST /runs/{id}/reject     refuse it; the agent continues without it

WHY 202 AND NOT A SYNCHRONOUS RESPONSE:
a run takes 5-60 seconds and makes several provider calls. Holding an HTTP
request open for that exceeds proxy and browser tolerances, gives the client
nothing to show meanwhile, and makes a dropped connection lose the work.

WHY SSE AND NOT WEBSOCKET:
the client only listens. SSE is unidirectional, works over plain HTTP, and
reconnects automatically with a Last-Event-ID header. A WebSocket would add a
second protocol for a channel that never needs to carry anything upstream.

WHY RECONNECTION IS TRIVIAL HERE:
the trace is already durable — the loop commits every step before taking the
next one, because the prompt is rebuilt from it. So resuming a dropped stream
is `WHERE idx > n`, not a replay buffer.
"""

# NOTE: no `from __future__ import annotations` here, deliberately.
# FastAPI resolves endpoint parameter types at runtime, and slowapi's
# @limiter.limit wraps the handler — so under postponed evaluation the
# annotations are strings that FastAPI tries to resolve against slowapi's
# module namespace, where CreateRunRequest does not exist. Same failure class
# as the Typer flag-binding bug in cli.py: a framework that introspects
# annotations breaks when they are lazy.

import asyncio
import json
import time
from datetime import UTC, datetime

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request, Response, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.v1.identity_dep import current_identity, header_identity
from app.core.client_ip import client_ip
from app.core.config import get_settings
from app.core.database import SessionLocal, get_db
from app.core.identity import Identity, hash_ip
from app.core.quota import make_quota_check, trial_creation_lock
from app.core.rate_limit import RUN_CREATE_IP_LIMIT, RUN_CREATE_LIMIT, RUN_READ_LIMIT, ip_key, limiter
from app.core.run_queue import local_keys, queued_count
from app.core.run_slots import run_slots, stream_slots
from app.llm.manager import ByokConfig, Mode, NoProviderAvailable, RunContext, resolve
from app.models.run import RunStatus
from app.repositories.run_repository import UNSCOPED, RunRepository

router = APIRouter(prefix="/runs", tags=["runs"])

# How often the SSE generator looks for new steps. The loop writes on its own
# schedule, so this is a poll against the database rather than a subscription.
# 400ms is below the threshold where a trace stops feeling live, and cheap:
# the query is an indexed `WHERE run_id = ? AND idx > ?`.
#
# ponytail: polling. LISTEN/NOTIFY or an in-process queue when a second
# instance exists — at which point the SSE stream must also find the run.
POLL_SECONDS = 0.5
# How often, during a stretch with no new steps, to send an SSE comment line so
# the connection is not dropped as idle. Well under the ~30-60s idle timeout of
# a typical edge proxy — Render included — and a slow provider call routinely
# produces no steps for 10-15s, which is when the drop happened.
KEEPALIVE_SECONDS = 12.0
# Stop streaming a run that has produced nothing for this long. The reaper
# (deferred) is the real fix; this stops one abandoned browser tab from
# holding a connection open forever.
STREAM_IDLE_TIMEOUT = 180.0


# --- request / response shapes ---------------------------------------------

class ProviderConfig(BaseModel):
    """BYOK, supplied per request.

    The key is used for this run and not persisted — it is never written to
    `runs`, `steps`, or logs. A session store belongs with the UI work; until
    then a client sends it each time, which is honest about where it lives.
    """

    provider: str
    api_key: str = ""
    model: str | None = None
    base_url: str | None = None


class CreateRunRequest(BaseModel):
    goal: str = Field(min_length=1, max_length=2000)
    session_id: str | None = None
    # Absent = trial mode on the hosted key.
    byok: ProviderConfig | None = None


class CreateRunResponse(BaseModel):
    run_id: int
    status: str
    mode: str
    provider: str
    model: str


# Idempotency-Key (M-35): any printable ASCII, as the IETF draft allows; a
# UUID in practice. Longer keys are refused rather than truncated, since two
# keys that differ only past the cut would otherwise collide.
_IDEMPOTENCY_KEY_MAX = 128


class _Replayed(Exception):
    """This request repeats one that already created a run."""

    def __init__(self, run) -> None:
        self.run = run


def _idempotency_key(value: str | None) -> str | None:
    if value is None:
        return None
    if not (0 < len(value) <= _IDEMPOTENCY_KEY_MAX) or not value.isascii() or not value.isprintable():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail={
            "message": f"Idempotency-Key must be 1-{_IDEMPOTENCY_KEY_MAX} printable ASCII characters.",
            "reason": "bad_idempotency_key"})
    return value


def _replay(run, goal: str, response: Response) -> CreateRunResponse:
    """The first request's run, for a repeat of it. The same key with a
    different goal is a client bug, not a retry: refused, not merged."""
    if run.goal != goal:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={
            "message": "This Idempotency-Key was already used for a different goal.",
            "reason": "idempotency_key_reused"})
    response.headers["Idempotent-Replayed"] = "true"
    return CreateRunResponse(run_id=run.id, status=run.status, mode=run.mode or "",
                             provider=run.provider_name or "", model=run.model or "")


class StepView(BaseModel):
    idx: int
    kind: str
    tool_name: str | None = None
    # A tool call's arguments. Previously not returned, so the frontend's
    # polling fallback had no arguments to show (M-23 needed them).
    input: dict | None = None
    output: dict | None = None
    error: str | None = None


class RunSummary(BaseModel):
    """One row in run history. No steps — a list of 20 runs with full traces
    would be megabytes, and the list view shows none of it."""

    run_id: int
    status: str
    goal: str
    mode: str | None = None
    provider: str | None = None
    model: str | None = None
    step_count: int = 0
    total_tokens: int = 0
    elapsed_seconds: float | None = None
    created_at: str | None = None


class RunListResponse(BaseModel):
    runs: list[RunSummary]
    total: int


class PendingApproval(BaseModel):
    """The exact call a paused run is waiting on. What the person approves
    is this tool with these arguments, nothing else."""

    step_idx: int
    tool: str | None = None
    arguments: dict | None = None


class ApprovalDecision(BaseModel):
    # Which call is being decided. Approving a stale screen must not approve
    # a different call that replaced it.
    step_idx: int
    note: str | None = Field(default=None, max_length=500)


class RunView(BaseModel):
    run_id: int
    status: str
    goal: str
    mode: str | None = None
    provider: str | None = None
    model: str | None = None
    answer: str | None = None
    error: str | None = None
    # F2: shown in the run header. Already recorded on `runs`; previously just
    # not returned.
    step_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    elapsed_seconds: float | None = None
    created_at: str | None = None
    # M-29: which prompt template the run was given.
    prompt_version: str | None = None
    pending_approval: PendingApproval | None = None
    steps: list[StepView]




# --- endpoints --------------------------------------------------------------

@router.post("", response_model=CreateRunResponse, status_code=status.HTTP_202_ACCEPTED)
@limiter.limit(RUN_CREATE_LIMIT)
@limiter.limit(RUN_CREATE_IP_LIMIT, key_func=ip_key)
def create_run(
    # `request` is required by slowapi's decorator, which reads it positionally
    # — removing it breaks the limiter at import time, not at request time.
    request: Request,
    payload: CreateRunRequest,
    background: BackgroundTasks,
    response: Response,
    identity: Identity = Depends(current_identity),
    db: Session = Depends(get_db),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    """Accept a goal and start working on it.

    Provider resolution happens HERE, synchronously, before 202 is returned.
    A refusal — out of trial runs, invalid key, unsafe base URL — is a 4xx the
    client can act on, not a run that fails silently in the background thirty
    seconds later. It is also not recorded as a failed run, because the agent
    never attempted anything.

    With an Idempotency-Key header (M-35), a repeat of a request that already
    created a run -- a client retry after a lost response, a double click --
    gets that run back (with `Idempotent-Replayed: true`) instead of starting
    a second one and spending a second trial run.
    """
    key = _idempotency_key(idempotency_key)
    if key is not None:
        existing = RunRepository(db, identity=UNSCOPED).by_idempotency_key(identity.key, key)
        if existing is not None:
            return _replay(existing, payload.goal, response)

    context = RunContext(
        mode=Mode.BYOK if payload.byok else Mode.TRIAL,
        identity=identity.key,
        byok=ByokConfig(**payload.byok.model_dump()) if payload.byok else None,
    )

    # client_ip, not request.client.host: the latter is spoofable (core/client_ip.py).
    ip_hash = hash_ip(client_ip(request))

    # Admission (M-16, M-18). Shutting down: refuse, the next process takes
    # over. Otherwise a free execution slot means the run starts at once (the
    # fast path); no free slot means it waits in the durable queue, which the
    # dispatcher drains as slots free up. Only past max_queued_runs waiting is
    # the caller refused with 503 busy.
    if run_slots.shutting_down.is_set():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"message": "The service is restarting. Try again in a minute.",
                    "reason": "shutting_down"},
            headers={"Retry-After": "60"},
        )
    reserved = run_slots.try_reserve()
    try:
        if not reserved and queued_count(db) >= get_settings().max_queued_runs:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"message": "The agent is busy with other runs. Try again shortly.",
                        "reason": "busy"},
                headers={"Retry-After": "15"},
            )
        return _admit_run(request, payload, background, identity, db, context, ip_hash, reserved, key)
    except _Replayed as r:
        # Two copies arrived together and the other one created the run.
        if reserved:
            run_slots.release()
        return _replay(r.run, payload.goal, response)
    except BaseException:
        if reserved:
            run_slots.release()
        raise


def _admit_run(request, payload, background, identity, db, context, ip_hash, reserved,
               idempotency_key=None) -> CreateRunResponse:
    quota_check = None
    if context.mode is Mode.TRIAL:
        # Held until the commit that inserts the run, so concurrent trial
        # requests cannot all pass the count before any of them inserts.
        trial_creation_lock(db)
        # A concurrent copy of this request may have created the run while
        # this one waited for the lock: return it, not a quota refusal.
        if idempotency_key is not None:
            existing = RunRepository(db, identity=UNSCOPED).by_idempotency_key(identity.key, idempotency_key)
            if existing is not None:
                db.rollback()
                raise _Replayed(existing)
        quota_check = make_quota_check(db, ip_hash)

    try:
        resolved = resolve(context, quota_check=quota_check)
    except NoProviderAvailable as e:
        db.rollback()  # release the trial lock promptly on refusal
        # `reason` lets the UI tell "you are out of trial runs" (a conversion
        # moment) from "your key is invalid" (a fix-it moment). They deserve
        # very different screens.
        code = (
            status.HTTP_429_TOO_MANY_REQUESTS
            if e.reason == "trial_exhausted"
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(status_code=code, detail={"message": str(e), "reason": e.reason}) from e

    repo = RunRepository(db, identity=UNSCOPED)
    try:
        run = repo.create(
            payload.goal,
            session_id=payload.session_id,
            mode=resolved.mode.value,
            provider_name=resolved.provider_name,
            model=resolved.model,
            identity=identity.key,
            client_ip_hash=ip_hash,
            idempotency_key=idempotency_key,
        )
    except IntegrityError:
        # The unique index caught a concurrent copy of this request (M-35):
        # both passed the lookup in create_run before either inserted.
        db.rollback()
        existing = repo.by_idempotency_key(identity.key, idempotency_key) if idempotency_key else None
        if existing is None:
            raise
        raise _Replayed(existing) from None
    run_id = run.id

    # A BYOK key is held in memory only, for this process to run it with
    # (core/run_queue.py). It is never written anywhere.
    if resolved.mode is Mode.BYOK:
        local_keys.put(run_id, resolved)

    if reserved:
        # Fast path: claim and run it after the response is sent.
        run_slots.attach(run_id)
        background.add_task(_execute_in_background, run_id, resolved)
    else:
        # Queued: the dispatcher starts it when a slot frees.
        from app.agent.worker import dispatcher
        dispatcher.wake()

    return CreateRunResponse(
        run_id=run_id,
        status=RunStatus.CREATED.value,
        mode=resolved.mode.value,
        provider=resolved.provider_name,
        model=resolved.model,
    )


def _execute_in_background(run_id: int, resolved) -> None:
    """The fast path (agent/worker.py): claim exactly this run and execute
    it, releasing its slot at the end. A module-level name so tests can stub
    execution out."""
    from app.agent.worker import claim_and_execute

    claim_and_execute(run_id, resolved)


def _owned_or_404(run):
    """Turn "not yours or not there" into 404.

    Ownership itself is enforced by the REPOSITORY: RunRepository(identity=...)
    filters every read, so get() already returns None for another caller's run.
    This is now only a null check.

    That is the point of F0. Previously ownership was a guard the endpoint had
    to remember, and the next endpoint could forget it — which is exactly how
    the original IDOR happened. Now forgetting is a TypeError at import,
    because `identity` is a required argument.

    404, not 403: a 403 confirms the run exists and hands an enumerator a map
    of valid ids.
    """
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found")
    return run


@router.get("/{run_id}", response_model=RunView)
@limiter.limit(RUN_READ_LIMIT)
def get_run(
    request: Request,
    run_id: int,
    identity: Identity = Depends(current_identity),
    db: Session = Depends(get_db),
):
    repo = RunRepository(db, identity=identity.key)
    run = _owned_or_404(repo.get(run_id))

    return RunView(
        run_id=run.id, status=run.status, goal=run.goal, mode=run.mode,
        provider=run.provider_name, model=run.model,
        answer=run.final_answer, error=run.error,
        step_count=run.step_count,
        prompt_tokens=run.prompt_tokens, completion_tokens=run.completion_tokens,
        elapsed_seconds=_elapsed(run),
        created_at=run.created_at.isoformat() if run.created_at else None,
        prompt_version=run.prompt_version,
        pending_approval=_pending_view(repo, run),
        steps=[
            StepView(idx=s.idx, kind=s.kind, tool_name=s.tool_name, input=s.input,
                     output=s.output, error=s.error)
            for s in repo.steps(run_id)
        ],
    )


def _pending_view(repo: RunRepository, run) -> PendingApproval | None:
    if run.status != RunStatus.AWAITING_APPROVAL.value:
        return None
    step = repo.pending_approval(run.id)
    if step is None:
        return None
    return PendingApproval(step_idx=step.idx, tool=step.tool_name, arguments=step.input)


@router.get("", response_model=RunListResponse)
@limiter.limit(RUN_READ_LIMIT)
def list_runs(
    request: Request,
    limit: int = 20,
    offset: int = 0,
    identity: Identity = Depends(current_identity),
    db: Session = Depends(get_db),
):
    """This caller's runs, newest first.

    Scoped by the repository, not by a filter written here — a list endpoint
    that forgets ownership leaks EVERY run, which is a worse version of the
    IDOR already found on the read endpoints. Passing `identity` is required,
    so forgetting is impossible rather than merely unlikely.

    Cookie-keyed: clearing browser data loses this history, and there is no
    account to recover it from. The UI must say so rather than let someone
    discover it.
    """
    limit = max(1, min(limit, 100))
    repo = RunRepository(db, identity=identity.key)
    return RunListResponse(
        runs=[
            RunSummary(
                run_id=r.id, status=r.status, goal=r.goal, mode=r.mode,
                provider=r.provider_name, model=r.model,
                step_count=r.step_count,
                total_tokens=r.prompt_tokens + r.completion_tokens,
                elapsed_seconds=_elapsed(r),
                created_at=r.created_at.isoformat() if r.created_at else None,
            )
            for r in repo.recent(limit=limit, offset=max(0, offset))
        ],
        total=repo.count(),
    )


@router.post("/{run_id}/cancel", response_model=RunView)
@limiter.limit(RUN_READ_LIMIT)
def cancel_run(
    request: Request,
    run_id: int,
    identity: Identity = Depends(header_identity),
    db: Session = Depends(get_db),
):
    """Stop a running agent.

    Cooperative, not forceful: the loop checks the run's status at the top of
    each iteration and stops there. Killing a thread mid-provider-call would
    leave the trace inconsistent with what was actually spent, and Python
    cannot kill a thread anyway.

    So an in-flight tool call still completes — cancellation takes effect
    within one step, not instantly. Without this a run can burn its whole
    budget with no way to stop it.
    """
    repo = RunRepository(db, identity=identity.key)
    run = _owned_or_404(repo.get(run_id))

    if run.status in {s.value for s in RunStatus.terminal()}:
        # Already finished. Not an error — the client may simply have raced the
        # final step.
        return get_run(request=request, run_id=run_id, identity=identity, db=db)

    # Conditional (M-19): if the run finished between the read above and this
    # write, finish() changes nothing and the response shows how it ended.
    if repo.finish(run, RunStatus.CANCELLED, error="Cancelled by the user."):
        local_keys.pop(run_id)  # a queued BYOK run's key is no longer needed
    return get_run(request=request, run_id=run_id, identity=identity, db=db)


@router.post("/{run_id}/approve", response_model=RunView)
@limiter.limit(RUN_READ_LIMIT)
def approve_run(
    request: Request,
    run_id: int,
    payload: ApprovalDecision,
    identity: Identity = Depends(header_identity),
    db: Session = Depends(get_db),
):
    """Let the paused tool call run (M-23). The run goes back on the queue
    and continues from its trace; the approved call is the first thing it
    does. X-Identity header required, as for cancel: a cross-site form must
    not be able to approve an action."""
    return _decide(request, run_id, payload, identity, db, approved=True)


@router.post("/{run_id}/reject", response_model=RunView)
@limiter.limit(RUN_READ_LIMIT)
def reject_run(
    request: Request,
    run_id: int,
    payload: ApprovalDecision,
    identity: Identity = Depends(header_identity),
    db: Session = Depends(get_db),
):
    """Refuse the paused tool call. It is not carried out; the agent is told
    and continues without it. To stop the run instead, cancel it."""
    return _decide(request, run_id, payload, identity, db, approved=False)


def _decide(request, run_id: int, payload: ApprovalDecision, identity: Identity, db: Session, *, approved: bool):
    from sqlalchemy import select

    from app.core.run_queue import BYOK_INTERRUPTED, TRIAL
    from app.models.run import Run
    from app.models.step import StepKind

    repo = RunRepository(db, identity=identity.key)
    _owned_or_404(repo.get(run_id))

    # The row is locked while the decision is checked and written, so two
    # decisions (two tabs, a double click) cannot both be applied.
    run = db.scalar(select(Run).where(Run.id == run_id).with_for_update())
    if run is None or run.status != RunStatus.AWAITING_APPROVAL.value:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={
            "message": "This run is not waiting for an approval.", "reason": "not_awaiting_approval"})
    pending = repo.pending_approval(run_id)
    if pending is None or pending.idx != payload.step_idx:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={
            "message": "That action is no longer the one waiting. Reload the run.", "reason": "stale_approval"})

    if run.mode != TRIAL and local_keys.get(run_id) is None:
        # A BYOK run can only continue in the process that holds its key, and
        # that process has restarted since the run paused.
        db.rollback()
        repo.finish(run, RunStatus.FAILED, error=BYOK_INTERRUPTED)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={
            "message": BYOK_INTERRUPTED, "reason": "key_lost"})

    # Status and the decision step commit together (add_step commits).
    run.status = RunStatus.CREATED.value
    run.heartbeat_at = datetime.now(UTC)      # queued now, for the queue's age limit
    RunRepository(db, identity=UNSCOPED).add_step(
        run, StepKind.APPROVAL.value, tool_name=pending.tool_name,
        output={"decision": "approved" if approved else "rejected",
                "note": payload.note, "call_idx": pending.idx},
    )
    from app.agent.worker import dispatcher
    dispatcher.wake()
    return get_run(request=request, run_id=run_id, identity=identity, db=db)


def _elapsed(run) -> float | None:
    if not run.started_at:
        return None
    end = run.finished_at or datetime.now(UTC)
    return round((end - run.started_at).total_seconds(), 1)


@router.get("/{run_id}/events")
# P1-6: streams had no limit at all. Each one polls the database every second
# for minutes, so they are capped by rate AND by how many are open at once.
@limiter.limit(RUN_READ_LIMIT)
async def stream_run(
    request: Request,
    run_id: int,
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    identity: Identity = Depends(current_identity),
    db: Session = Depends(get_db),
):
    """Stream the trace as it is written.

    `Last-Event-ID` is the browser's automatic reconnect header, and it is
    handled by starting the query above that index. No replay buffer, no
    server-side stream state — the durable trace IS the buffer.
    """
    try:
        after = int(last_event_id) if last_event_id else -1
    except ValueError:
        after = -1

    # Authorise BEFORE the generator, and raise rather than yield: once a
    # StreamingResponse has started, the status code is already sent and a
    # refusal can only be an in-band message with HTTP 200. A denied stream
    # must be a 404 on the wire.
    #
    # The generator opens its own session (the request's is closed by the time
    # it runs), so only the identity KEY is closed over — a string, not a
    # request-scoped object.
    _owned_or_404(RunRepository(db, identity=identity.key).get(run_id))
    owner_key = identity.key
    if not stream_slots.try_open(owner_key):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many open live streams. Close another tab watching a run.",
            headers={"Retry-After": "10"},
        )
    terminal = {s.value for s in RunStatus.terminal()}

    def poll(after_idx: int) -> dict:
        """One poll's database work — deliberately synchronous and run OFF the
        event loop (via run_in_threadpool below).

        Two problems this shape fixes, both of which produced "connection lost"
        across devices on the single free-tier worker:

        1. Doing blocking SQLAlchemy directly in the async generator ran a
           ~100-700ms Neon query on the ONE event loop every poll, for every
           open stream — starving every other connection, including new
           EventSource handshakes.
        2. The old generator held one pooled connection for the stream's whole
           life (up to 3 minutes). A handful of open tabs exhausted the pool.
           A fresh session per poll, closed immediately, holds a connection for
           milliseconds instead.

        Summaries are built here, inside the session, so no attribute is read
        lazily after it closes.
        """
        session = SessionLocal()
        try:
            repo = RunRepository(session, identity=owner_key)
            run = repo.get(run_id)
            if run is None:
                return {"gone": True}
            pending = _pending_view(repo, run)
            return {
                "meta": {"run_id": run.id, "goal": run.goal, "status": run.status,
                         "provider": run.provider_name, "model": run.model},
                "steps": [_summarise_step(s) for s in repo.steps(run_id) if s.idx > after_idx],
                "done": run.status if run.status in terminal else None,
                "awaiting": pending.model_dump() if pending else None,
                "answer": run.final_answer,
                "error": run.error,
            }
        finally:
            session.close()

    async def events():
        # The slot is released however the stream ends: finished, timed out,
        # or the client went away (the generator is closed, running finally).
        with stream_slots.held(owner_key):
            async for chunk in _events():
                yield chunk

    async def _events():
        cursor = after
        sent_run = False
        last_send = time.monotonic()
        idle = 0.0

        while True:
            state = await run_in_threadpool(poll, cursor)
            if state.get("gone"):
                yield _sse("error", {"message": "Run not found"})
                return

            if not sent_run:
                sent_run = True
                yield _sse("run", state["meta"])

            for step in state["steps"]:
                cursor = step["idx"]
                idle = 0.0
                last_send = time.monotonic()
                yield _sse("step", step, event_id=step["idx"])

            if state["done"]:
                yield _sse("done", {"status": state["done"], "answer": state["answer"],
                                    "error": state["error"]})
                return

            if state["awaiting"]:
                # Paused for a person (M-23): nothing will happen until they
                # decide, so the stream ends rather than idling to a timeout.
                # The client opens a new one after approving or rejecting.
                yield _sse("awaiting_approval", state["awaiting"])
                return

            if not state["steps"]:
                idle += POLL_SECONDS
                if idle >= STREAM_IDLE_TIMEOUT:
                    yield _sse("error", {"message": "Stream timed out waiting for progress."})
                    return
                # THE cross-device fix. A slow provider call produces no steps
                # for 10s+ (the screenshot's "thinking… 9.8s"), and Render's
                # edge proxy drops a connection that has sent nothing. An SSE
                # comment line is invisible to the app but keeps the connection
                # demonstrably alive — the standard cure for exactly this.
                if time.monotonic() - last_send >= KEEPALIVE_SECONDS:
                    last_send = time.monotonic()
                    yield ": keepalive\n\n"

            await asyncio.sleep(POLL_SECONDS)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            # Nginx and several proxies buffer responses by default, which
            # would hold every event until the stream closed — the exact
            # opposite of what SSE is for.
            "X-Accel-Buffering": "no",
        },
    )


# Cap on the observation text carried in a stream event.
MAX_STREAM_OBSERVATION_CHARS = 600


def _summarise_step(step) -> dict:
    """What the stream carries for one step.

    NOT the raw row. A single knowledge_search observation is several kilobytes
    — every retrieved passage, plus a `rendered` copy of the same text for the
    prompt. Streaming that pushes kilobytes per step to a browser that only
    needs to draw one line, and duplicates what GET /runs/{id} already serves
    in full.

    So the stream is a live SUMMARY and the run endpoint is the record. The
    trace stays complete in the database either way.
    """
    view = {"idx": step.idx, "kind": step.kind, "tool": step.tool_name, "error": step.error}
    output = step.output or {}

    if step.kind == "observation":
        view["ok"] = output.get("ok")
        view["unavailable"] = output.get("unavailable")
        meta = output.get("meta") or {}
        view["count"] = meta.get("count")
        view["latency_ms"] = meta.get("latency_ms")
        preview = meta.get("rendered") or output.get("data")
        if preview is not None:
            text = str(preview)
            view["preview"] = text[:MAX_STREAM_OBSERVATION_CHARS]
            view["truncated"] = len(text) > MAX_STREAM_OBSERVATION_CHARS
    elif step.kind == "tool_call":
        # Arguments are small and are the interesting part of this step.
        view["arguments"] = step.input
    else:
        # thought / final / plan / error — short by nature.
        view["output"] = output

    return view


def _sse(event: str, data: dict, event_id: int | None = None) -> str:
    lines = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    lines.append(f"data: {json.dumps(data, default=str)}")
    return "\n".join(lines) + "\n\n"
