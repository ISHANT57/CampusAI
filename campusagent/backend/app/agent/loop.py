"""The agent loop.

    goal -> think -> call a tool -> observe -> think -> ... -> answer

Synchronous and single-process on purpose. `run_agent(goal)` is a function
call you can read top to bottom and step through in a debugger. Async
execution, SSE, resumption and approval gates are all deferred with explicit
triggers — none of them teaches anything about how an agent reasons, and each
one hides the control flow behind machinery.

The one non-obvious property: the loop never raises. A provider outage, a
broken tool, a hallucinated tool name, an exhausted budget — every one of them
resolves to a RunResult with whatever the agent managed to establish. An agent
that dies with a stack trace has thrown away the work it already did.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field

from campusai_llm.base import LLMProvider, Message
from sqlalchemy.orm import Session

from app.agent import prompts
from app.agent.citations import SourceBook
from app.agent.context import ObservationDedup, PriorTurn, compact, session_context, tool_output
from app.agent.egress import UrlProvenance
from app.agent.reflection import FAILURE_STREAK, FAILURES, UNCITED, failure_note, is_uncited, uncited_note
from app.agent.selector import Outcome, next_action
from app.core.budget import BudgetState, RunBudget
from app.core.run_queue import release_for_resume
from app.core.run_slots import run_slots
from app.llm.manager import Mode, ResolvedProvider, RunContext, resolve
from app.models.run import Run, RunStatus
from app.models.step import Step, StepKind
from app.repositories.run_repository import UNSCOPED, RunRepository
from app.tools.base import ToolResult
from app.tools.executor import ToolExecutor
from app.tools.registry import ToolRegistry

# Warn the model once, this many steps from the end, so it can summarise what
# it has instead of being cut off mid-investigation.
WARN_AT_STEPS_REMAINING = 2

# Consecutive RETRY decisions tolerated before giving up. Small on purpose:
# each retry is a full LLM call, and a model that has failed to act three times
# running is not about to recover on the fourth.
MAX_CONSECUTIVE_RETRIES = 3


@dataclass
class RunResult:
    run_id: int
    status: RunStatus
    answer: str | None = None
    error: str | None = None
    steps: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    elapsed_seconds: float = 0.0
    trace: list[dict] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status is RunStatus.COMPLETED


@dataclass(frozen=True)
class Orchestration:
    """How a run is orchestrated (M-21): parallel tool calls, reflection,
    context compaction. Defaults match the settings' defaults; replays and
    tests pass one explicitly so they do not depend on the environment."""

    max_parallel_tool_calls: int = 4
    max_reflections: int = 1
    context_max_chars: int = 24_000
    context_keep_recent: int = 2
    # M-29: cut one tool result above this many tokens (0 = never), and how
    # much of the session's earlier goals and answers a run sees (0 = none).
    tool_output_max_tokens: int = 1_500
    session_history_max_tokens: int = 1_200
    session_history_runs: int = 10
    # M-26: "provenance" lets web_read fetch only URLs from the goal or a
    # web_search result; "open" turns the check off (egress.py).
    egress_policy: str = "provenance"

    @classmethod
    def from_settings(cls) -> Orchestration:
        from app.core.config import get_settings

        s = get_settings()
        return cls(
            max_parallel_tool_calls=s.max_parallel_tool_calls,
            max_reflections=s.max_reflections,
            context_max_chars=s.context_max_chars,
            context_keep_recent=s.context_keep_recent,
            tool_output_max_tokens=s.tool_output_max_tokens,
            session_history_max_tokens=s.session_history_max_tokens,
            session_history_runs=s.session_history_runs,
            egress_policy=s.web_egress_policy,
        )


INTERRUPTED_MESSAGE = (
    "This run was interrupted because the service restarted (usually a deploy). "
    "Its trace up to that point is preserved; start it again to continue."
)

def run_agent(
    db: Session,
    goal: str,
    *,
    context: RunContext | None = None,
    provider: LLMProvider | None = None,
    registry: ToolRegistry | None = None,
    budget: RunBudget | None = None,
    session_id: str | None = None,
    quota_check=None,
    on_step=None,
    orchestration: Orchestration | None = None,
) -> RunResult:
    """Execute one goal to completion.

    Provider selection is delegated to the Provider Manager. This function
    receives an LLMProvider and a budget and cannot tell whether a hosted trial
    key or the user's own key paid for the run — which is the whole point of
    llm/manager.py being the single gated path to hosted credentials.

    `provider` is still accepted so tests can inject a scripted fake without
    going through resolution. When it is passed, `context` is ignored.

    `on_step(kind, payload)` lets a caller render the trace live. Not an event
    system — one function, called synchronously, which is all live rendering
    needs.
    """
    if registry is None:
        from app.tools import registry as default_registry

        registry = default_registry

    resolved: ResolvedProvider | None = None
    if provider is None:
        # May raise NoProviderAvailable — deliberately BEFORE the run row is
        # created. A refusal ("you are out of trial runs", "your key is
        # invalid") is not a failed run; recording it as one would corrupt the
        # success-rate metric with things the agent never attempted.
        resolved = resolve(context or RunContext(mode=Mode.TRIAL), quota_check=quota_check)
        provider = resolved.provider
        budget = budget or resolved.budget

    budget = budget or RunBudget.from_settings()

    run = RunRepository(db, identity=UNSCOPED).create(
        goal,
        session_id=session_id,
        mode=resolved.mode.value if resolved else None,
        provider_name=resolved.provider_name if resolved else getattr(provider, "name", None),
        model=resolved.model if resolved else getattr(provider, "model", None),
        identity=(context.identity if context else None),
    )
    return execute_run(
        db, run, provider, registry, budget,
        label=resolved.label if resolved else getattr(provider, "model", "injected"),
        on_step=on_step,
        orchestration=orchestration,
    )


def execute_run(
    db: Session,
    run: Run,
    provider: LLMProvider,
    registry: ToolRegistry,
    budget: RunBudget,
    *,
    label: str = "",
    on_step=None,
    orchestration: Orchestration | None = None,
) -> RunResult:
    """Run the loop against an ALREADY-CREATED run row.

    Split from run_agent so the API can create the run, return 202 with its id,
    and execute afterwards — a caller cannot be handed an id that does not
    exist yet, and the client can start streaming the trace immediately.
    """
    repo = RunRepository(db, identity=UNSCOPED)
    orchestration = orchestration or Orchestration.from_settings()
    executor = ToolExecutor(registry)
    # Per-run cache. Results are only valid within one run: the corpus or the
    # web may have changed since the last one.
    executor.reset()
    repo.start(run)

    goal = run.goal
    label = label or run.model or "unknown"

    # M-29: a follow-up goal in a session sees the session's earlier goals
    # and answers (the same caller's only), newest whole, older folded.
    session = None
    if run.session_id and orchestration.session_history_max_tokens > 0 and orchestration.session_history_runs > 0:
        prior_runs = repo.session_turns(run, limit=orchestration.session_history_runs)
        session = session_context([PriorTurn(r.goal, r.final_answer or "") for r in prior_runs],
                                  orchestration.session_history_max_tokens)
    messages: list[Message] = prompts.initial_messages(goal, session=session)
    # Which prompt template this run was given, recorded once (the first
    # attempt's version stands on a resume).
    if run.prompt_version is None:
        repo.set_prompt_version(run, prompts.PROMPT_VERSION)
    dedup = ObservationDedup()
    sources = SourceBook()  # one number per passage or page, for the whole run

    def observe(name: str, result: ToolResult) -> Message:
        """A tool result as the transcript carries it (M-29): cut to the
        per-result token limit, and a pointer instead of a repeat."""
        body = tool_output(_render_result(result), orchestration.tool_output_max_tokens)
        body = dedup.body(name, body, result.ok, messages, at=len(messages))
        return Message(role="user", content=prompts.render_observation(
            name, body, ok=result.ok, unavailable=result.unavailable))
    consecutive_retries = 0
    warned = False
    # How many tool observations this run has gathered. Used only to decide
    # whether a text-only reply counts as a finished answer (selector.py).
    observations = 0
    # Reflection (M-21): how many "look again" turns were used, the tools
    # that returned something, and the current run of failed tool calls.
    reflections = 0
    tools_used: set[str] = set()
    failure_streak: list[tuple[str, str]] = []
    # Which URLs this run may fetch (M-26): the goal's, then search results'.
    provenance = UrlProvenance.for_goal(goal, enabled=orchestration.egress_policy != "open")

    # Resuming (M-18): a run that was interrupted (deploy, crash) and claimed
    # again already has a trace. Rebuild the transcript and the budget from it
    # and carry on, rather than starting the goal over.
    prior = repo.steps(run.id)
    if prior:
        restored = _restore(prior, messages, budget, run, provenance, observe=observe, sources=sources)
        observations, reflections, tools_used = (
            restored.observations, restored.reflections, restored.tools_used,
        )
        # A run that paused for approval (M-23) and has a decision now: carry
        # out exactly the approved call, or tell the model it was rejected.
        if restored.awaiting is not None:
            call_step, verdict, thought = restored.awaiting
            if verdict is None:
                # Back on the queue with no decision (should not happen: only
                # approve/reject requeue a paused run). Pause again.
                repo.pause_for_approval(run)
                return _result(repo, run, budget, RunStatus(run.status), None, None)
            result = sources.number(call_step.tool_name or "", _settle(call_step, verdict, executor, budget))
            repo.add_step(
                run, StepKind.OBSERVATION.value, tool_name=call_step.tool_name,
                output={"ok": result.ok, "unavailable": result.unavailable,
                        "data": result.data, "meta": result.meta},
                error=result.error, latency_ms=result.meta.get("latency_ms"),
            )
            observations += 1
            if result.ok:
                tools_used.add(call_step.tool_name or "")
            name = call_step.tool_name or "unknown"
            messages.append(Message(role="assistant",
                                    content=prompts.render_action(thought, name, call_step.input or {})))
            messages.append(observe(name, result))

    def emit(kind: str, payload: dict) -> None:
        if on_step:
            on_step(kind, payload)

    emit("goal", {
        "goal": goal,
        "run_id": run.id,
        # Surfaced so a trace is self-explanatory: token counts and latency are
        # inexplicable without knowing which model produced them.
        "provider": label,
    })

    while True:
        # Cooperative cancellation. Checked at the top of each iteration rather
        # than enforced from outside: an in-flight provider call cannot be
        # killed (Python cannot kill a thread), and tearing one down mid-flight
        # would leave the trace inconsistent with what was actually spent.
        # So cancelling takes effect within one step, not instantly.
        db.refresh(run)
        if run_slots.shutting_down.is_set() and run.status != RunStatus.CANCELLED.value:
            # A deploy or restart is stopping this process (M-16). Stop at a
            # step boundary. Since M-18 the run goes back on the queue and the
            # next process resumes it from this exact point; only a run that
            # cannot continue (BYOK: its key is not stored) is failed.
            #
            # The row is locked and read again first (M-19): a cancel that
            # commits between the read above and this write must not be turned
            # back into a queued run that another process then starts.
            db.refresh(run, with_for_update=True)
            if run.status in {s.value for s in RunStatus.terminal()}:
                db.commit()
                emit("cancelled", {"run_id": run.id})
                return _ended_elsewhere(repo, run, budget, _best_effort(messages))
            emit("interrupted", {"run_id": run.id})
            requeued = release_for_resume(run)
            if not requeued:
                run.final_answer = _best_effort(messages)
            db.commit()
            return RunResult(
                run_id=run.id,
                status=RunStatus.CREATED if requeued else RunStatus.FAILED,
                error=None if requeued else run.error,
                steps=run.step_count,
            )
        if run.status in {s.value for s in RunStatus.terminal()}:
            # Ended from outside: the user cancelled it (or, rarely, a reaper
            # gave up on it). Keep that status and attach what the agent had.
            emit("cancelled", {"run_id": run.id})
            return _ended_elsewhere(repo, run, budget, _best_effort(messages))

        state = budget.check()
        if state is not BudgetState.OK:
            reason = budget.describe(state)
            repo.add_step(run, StepKind.ERROR.value, error=reason)
            emit("budget", {"reason": reason})
            # A partial answer, not silence. The agent may have established
            # most of what was asked before running out.
            return _finish(
                repo, run, budget, RunStatus.FAILED,
                error=reason,
                answer=_best_effort(messages),
            )

        # One warning near the end so the model can wrap up deliberately.
        if not warned and budget.steps_remaining <= WARN_AT_STEPS_REMAINING:
            messages.append(Message(role="user", content=prompts.budget_warning(budget.steps_remaining)))
            warned = True

        # Older tool results are shortened once the transcript is over its
        # size budget (M-21). The stored trace keeps them whole.
        compaction = compact(messages, max_chars=orchestration.context_max_chars,
                             keep_recent=orchestration.context_keep_recent)
        if compaction.compacted:
            emit("compacted", {"observations": compaction.compacted,
                               "chars_before": compaction.chars_before,
                               "chars_after": compaction.chars_after,
                               "tokens_after": compaction.tokens_after})

        budget.consume()
        # has_evidence changes how a text-only reply is read: once a tool has
        # produced an observation, any non-empty answer is legitimate however
        # short. See selector.py's no-tool-call branch.
        decision = next_action(provider, registry, messages, has_evidence=observations > 0)
        budget.add_tokens(decision.prompt_tokens, decision.completion_tokens)

        # --- the model answered -------------------------------------------
        if decision.outcome is Outcome.DONE:
            # One chance to fix an answer that drew on sources but cites none
            # (M-21), if the budget can pay for the revision.
            if (reflections < orchestration.max_reflections and budget.steps_remaining >= 1
                    and is_uncited(decision.answer or "", tools_used)):
                note = uncited_note()
                repo.add_step(
                    run, StepKind.REFLECTION.value,
                    output={"text": note, "trigger": UNCITED, "draft": decision.answer},
                    model=decision.model, prompt_tokens=decision.prompt_tokens,
                    completion_tokens=decision.completion_tokens, latency_ms=decision.latency_ms,
                )
                emit("reflection", {"trigger": UNCITED, "text": note})
                messages.append(Message(role="assistant", content=decision.answer or ""))
                messages.append(Message(role="user", content=note))
                reflections += 1
                continue
            repo.add_step(
                run, StepKind.FINAL.value, output={"answer": decision.answer},
                model=decision.model, prompt_tokens=decision.prompt_tokens,
                completion_tokens=decision.completion_tokens, latency_ms=decision.latency_ms,
            )
            emit("final", {"answer": decision.answer})
            return _finish(repo, run, budget, RunStatus.COMPLETED, answer=decision.answer)

        # --- unrecoverable ------------------------------------------------
        if decision.outcome is Outcome.FAILED:
            repo.add_step(run, StepKind.ERROR.value, error=decision.error)
            emit("error", {"error": decision.error})
            return _finish(
                repo, run, budget, RunStatus.FAILED,
                error=decision.error, answer=_best_effort(messages),
            )

        # --- recoverable: feed the problem back and try again --------------
        if decision.outcome is Outcome.RETRY:
            consecutive_retries += 1
            repo.add_step(run, StepKind.ERROR.value, error=decision.error)
            emit("retry", {"error": decision.error, "attempt": consecutive_retries})

            if consecutive_retries >= MAX_CONSECUTIVE_RETRIES:
                return _finish(
                    repo, run, budget, RunStatus.FAILED,
                    error=f"Gave up after {consecutive_retries} consecutive failures: {decision.error}",
                    answer=_best_effort(messages),
                )
            # The error text IS the repair instruction — it tells the model
            # exactly what was wrong with its last turn.
            messages.append(Message(role="user", content=decision.error or "Try again."))
            continue

        consecutive_retries = 0

        # --- act ------------------------------------------------------------
        # One call, or several independent ones at once (M-21). Several only
        # when every tool involved is read-only, and never more than
        # max_parallel_tool_calls; the model is told about any it asked for
        # that did not run.
        assert decision.tool_call is not None  # Outcome.ACT guarantees this
        asked = decision.tool_calls or [decision.tool_call]
        limit = orchestration.max_parallel_tool_calls
        if not executor.can_run_in_parallel([c.name for c in asked]):
            limit = 1
        calls = asked[:limit]

        if decision.thought:
            repo.add_step(run, StepKind.THOUGHT.value, output={"text": decision.thought})
            emit("thought", {"text": decision.thought})

        # Approval gate (M-23). A tool that needs a person's approval is never
        # in a batch (it is not read-only, so limit is 1 above). The run stops
        # here and gives its execution slot back; approve or reject puts it on
        # the queue, and the resume above runs exactly this call, or does not.
        gated = registry.get(calls[0].name)
        if gated is not None and gated.requires_approval:
            repo.add_step(
                run, StepKind.TOOL_CALL.value, tool_name=calls[0].name, input=calls[0].arguments,
                output={"approval": "pending"},
                model=decision.model, prompt_tokens=decision.prompt_tokens,
                completion_tokens=decision.completion_tokens, latency_ms=decision.latency_ms,
            )
            emit("tool_call", {"tool": calls[0].name, "arguments": calls[0].arguments})
            if not repo.pause_for_approval(run):
                return _ended_elsewhere(repo, run, budget, _best_effort(messages))
            emit("awaiting_approval", {"tool": calls[0].name, "arguments": calls[0].arguments})
            return _result(repo, run, budget, RunStatus.AWAITING_APPROVAL, None, None)

        # Egress (M-26), then per-tool ceilings (M-17), call by call, inside a
        # batch too. A refused call is not run and does not use the ceiling.
        refusals: list[str | None] = []
        for call in calls:
            refusal = provenance.refusal(call.name, call.arguments)
            if refusal is None and budget.tool_call_allowed(call.name):
                budget.record_tool_call(call.name)
            elif refusal is None:
                # Refused, not crashed: the model reads this as an observation
                # and can answer from what it has or use another tool (M-17).
                refusal = (f"{call.name} has already been called {budget.max_calls_per_tool} times in "
                           "this run, which is its limit. Answer from what you have, or use a different tool.")
            refusals.append(refusal)
        permitted = [r is None for r in refusals]

        # The first call is recorded before anything runs, so a live trace
        # shows it in flight. The rest are written next to their results, so
        # every observation directly follows its own call.
        _record_call(repo, run, decision, calls, 0, emit)
        ran = iter(executor.execute_many(
            [(c.name, c.arguments) for c, ok in zip(calls, permitted, strict=True) if ok]
        ))
        results = [
            next(ran) if refusal is None else ToolResult.failure(refusal, refused=True)
            for refusal in refusals
        ]

        for i, (call, result) in enumerate(zip(calls, results, strict=True)):
            # In call order, so the numbers do not depend on which finished first.
            result = sources.number(call.name, result)
            if i > 0:
                _record_call(repo, run, decision, calls, i, emit)
            repo.add_step(
                run, StepKind.OBSERVATION.value, tool_name=call.name,
                output={"ok": result.ok, "unavailable": result.unavailable,
                        "data": result.data, "meta": result.meta},
                error=result.error,
                latency_ms=result.meta.get("latency_ms"),
            )
            emit("observation", {
                "tool": call.name, "ok": result.ok, "unavailable": result.unavailable,
                "summary": _summarise(result),
            })
            observations += 1
            provenance.learn(call.name, result.ok, result.data)
            if result.ok:
                tools_used.add(call.name)
                failure_streak.clear()
            elif result.unavailable:
                failure_streak.clear()  # a dependency outage is not the agent's mistake
            else:
                failure_streak.append((call.name, result.error or "failed"))

            # Both sides of the exchange go back into the transcript: what the
            # agent decided, and what came back — fenced as untrusted data.
            messages.append(Message(
                role="assistant",
                content=prompts.render_action(decision.thought if i == 0 else None,
                                              call.name, call.arguments),
            ))
            messages.append(observe(call.name, result))

        if len(asked) > len(calls):
            messages.append(Message(role="user", content=prompts.batch_truncated(len(calls), len(asked))))

        # Repeated failures: stop and reconsider (M-21). A note in the
        # transcript, not an extra model call.
        if len(failure_streak) >= FAILURE_STREAK and reflections < orchestration.max_reflections:
            note = failure_note(failure_streak[-FAILURE_STREAK:])
            repo.add_step(run, StepKind.REFLECTION.value, output={"text": note, "trigger": FAILURES})
            emit("reflection", {"trigger": FAILURES, "text": note})
            messages.append(Message(role="user", content=note))
            reflections += 1
            failure_streak.clear()


# --- helpers ---------------------------------------------------------------

@dataclass
class _Restored:
    observations: int = 0
    reflections: int = 0
    tools_used: set[str] = field(default_factory=set)
    # (tool_call step, approval step or None, thought) for a call that paused
    # the run for approval and has not run yet (M-23).
    awaiting: tuple[Step, Step | None, str | None] | None = None


def _restore(steps: list[Step], messages: list[Message], budget: RunBudget, run: Run,
             provenance: UrlProvenance | None = None, *,
             observe: Callable[[str, ToolResult], Message] | None = None,
             sources: SourceBook | None = None) -> _Restored:
    """Rebuild a resumed run's transcript and budget from its stored steps.
    Mutates `messages` and `budget`.

    The transcript is the same one the loop builds as it goes: each completed
    tool call becomes the assistant's action plus the user-side observation.
    A tool call with no observation (the process died during it) is dropped
    from the transcript, so the model decides again; every tool is read-only,
    so repeating one has no side effect.

    Budget: steps, tokens and per-tool calls carry over, so an interrupted run
    cannot spend more in total than an uninterrupted one. The wall clock
    restarts with the attempt: the time spent while the service was down was
    not the run's doing.

    M-21: the extra calls of a parallel batch are not extra decisions, and
    reflections are put back in the transcript (and count against the
    per-run limit) exactly where they happened.
    """
    state = _Restored()
    thought: str | None = None
    call: Step | None = None
    decisions = 0
    for step in steps:
        output = step.output or {}
        if step.kind == StepKind.THOUGHT.value:
            thought = output.get("text")
        elif step.kind == StepKind.TOOL_CALL.value:
            if not output.get("batch"):
                decisions += 1
            call = step
            if output.get("approval") == "pending":
                state.awaiting = (step, None, thought)
                thought = None
        elif step.kind == StepKind.APPROVAL.value:
            if state.awaiting is not None and output.get("call_idx") == state.awaiting[0].idx:
                state.awaiting = (state.awaiting[0], step, state.awaiting[2])
        elif step.kind == StepKind.ERROR.value:
            # In a run that is still active, an error step is a retried turn
            # (budget and fatal errors end the run).
            decisions += 1
        elif step.kind == StepKind.REFLECTION.value:
            state.reflections += 1
            if output.get("trigger") == UNCITED:
                decisions += 1          # the answer that was sent back was a model call
                messages.append(Message(role="assistant", content=output.get("draft") or ""))
            messages.append(Message(role="user", content=output.get("text") or ""))
        elif step.kind == StepKind.OBSERVATION.value and call is not None:
            result = ToolResult(
                ok=bool(output.get("ok")), data=output.get("data"), error=step.error,
                unavailable=bool(output.get("unavailable")), meta=output.get("meta") or {},
            )
            name = call.tool_name or step.tool_name or "unknown"
            if sources is not None:
                sources.restore(name, result.data, result.meta)
            messages.append(Message(
                role="assistant", content=prompts.render_action(thought, name, call.input or {}),
            ))
            messages.append(observe(name, result) if observe is not None else Message(
                role="user",
                content=prompts.render_observation(
                    name, _render_result(result), ok=result.ok, unavailable=result.unavailable
                ),
            ))
            if not (result.meta or {}).get("refused"):
                budget.record_tool_call(name)
            state.observations += 1
            if provenance is not None:
                provenance.learn(name, result.ok, result.data)
            if result.ok:
                state.tools_used.add(name)
            if state.awaiting is not None and state.awaiting[0] is call:
                state.awaiting = None           # the approved call already ran
            thought, call = None, None

    budget.steps_used = decisions
    budget.add_tokens(run.prompt_tokens, run.completion_tokens)
    return state


REJECTED_BY_USER = (
    "The user rejected this action{note}. It was not carried out. Do not try it again: "
    "continue without it, or explain in your answer what you could not do."
)


def _settle(call_step: Step, verdict: Step, executor: ToolExecutor, budget: RunBudget) -> ToolResult:
    """Carry out a person's decision on a paused call (M-23). Approved: run
    exactly the stored call, the one that was shown for approval. Rejected:
    a failed result the model reads like any other."""
    name = call_step.tool_name or "unknown"
    decision = (verdict.output or {}).get("decision")
    if decision != "approved":
        note = (verdict.output or {}).get("note")
        return ToolResult.failure(REJECTED_BY_USER.format(note=f" ({note})" if note else ""),
                                  rejected=True)
    if not budget.tool_call_allowed(name):
        return ToolResult.failure(f"{name} has reached its limit of calls in this run.")
    budget.record_tool_call(name)
    return executor.execute(name, call_step.input or {})


def _record_call(repo: RunRepository, run: Run, decision, calls: list, i: int, emit) -> None:
    """Write the tool_call step for calls[i] of one decision (M-21)."""
    call = calls[i]
    first = i == 0
    repo.add_step(
        run, StepKind.TOOL_CALL.value, tool_name=call.name, input=call.arguments,
        # Marks the extra calls of a batch, so a resumed run counts the batch
        # as ONE decision against the step budget.
        output={"batch": i, "of": len(calls)} if len(calls) > 1 else None,
        # The decision's tokens are charged once, to its first call.
        model=decision.model,
        prompt_tokens=decision.prompt_tokens if first else None,
        completion_tokens=decision.completion_tokens if first else None,
        latency_ms=decision.latency_ms if first else None,
    )
    emit("tool_call", {"tool": call.name, "arguments": call.arguments})


def _render_result(result: ToolResult) -> str:
    """What the model sees. Prefers the tool's own `rendered` block, which
    carries attribution (document, page, url) alongside the text so the answer
    can cite it."""
    if not result.ok:
        return result.error or "The tool reported a failure with no detail."
    rendered = result.meta.get("rendered")
    if rendered:
        return rendered
    if result.data is None:
        return "(no data)"
    if isinstance(result.data, (str, int, float, bool)):
        return str(result.data)
    return json.dumps(result.data, ensure_ascii=False, default=str)[:4000]


def _summarise(result: ToolResult) -> str:
    if result.unavailable:
        return f"unavailable: {result.error}"
    if not result.ok:
        return f"failed: {result.error}"
    count = result.meta.get("count")
    if count is not None:
        return f"{count} result(s)"
    return str(result.data)[:120]


def _best_effort(messages: list[Message]) -> str | None:
    """When a run stops early, return the last thing the agent actually said.

    Not a fresh LLM call: the run stopped because it ran out of budget or the
    provider died, and both make another call the wrong move. This is honest
    salvage, not a summary.
    """
    for message in reversed(messages):
        if message.role == "assistant" and message.content.strip():
            return message.content.strip()
    return None


def _finish(
    repo: RunRepository,
    run: Run,
    budget: RunBudget,
    status: RunStatus,
    answer: str | None = None,
    error: str | None = None,
) -> RunResult:
    if not repo.finish(run, status, answer=answer, error=error, cost_usd=budget.cost_usd):
        # Lost the race (M-19): the run was cancelled while this last step was
        # in flight. The cancel stands; the answer is kept alongside it.
        return _ended_elsewhere(repo, run, budget, answer)
    return _result(repo, run, budget, status, answer, error)


def _ended_elsewhere(repo: RunRepository, run: Run, budget: RunBudget, answer: str | None) -> RunResult:
    """The run was already ended by someone else (normally the user's cancel).
    Report the status that won, and keep the agent's answer if it had one."""
    repo.record_partial(run, answer, budget.cost_usd)
    return _result(repo, run, budget, RunStatus(run.status), run.final_answer, run.error)


def _result(
    repo: RunRepository,
    run: Run,
    budget: RunBudget,
    status: RunStatus,
    answer: str | None,
    error: str | None,
) -> RunResult:
    return RunResult(
        run_id=run.id,
        status=status,
        answer=answer,
        error=error,
        steps=run.step_count,
        prompt_tokens=run.prompt_tokens,
        completion_tokens=run.completion_tokens,
        elapsed_seconds=budget.elapsed,
        trace=[
            {
                "idx": s.idx, "kind": s.kind, "tool": s.tool_name,
                "input": s.input, "output": s.output, "error": s.error,
            }
            for s in repo.steps(run.id)
        ],
    )
