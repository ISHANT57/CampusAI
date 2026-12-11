"""M-21: parallel tool calls, bounded reflection, context compaction.

The loop runs on in-memory SQLite with a scripted provider, so every branch
is deterministic. Resume tests use the same database through execute_run.
"""

import threading
import time

import pytest
from campusai_llm.base import Completion, Message, ToolCall, Usage
from pydantic import BaseModel

from app.agent import prompts
from app.agent.context import COMPACTED_MARK, compact, transcript_chars
from app.agent.loop import Orchestration, execute_run, run_agent
from app.agent.reflection import FAILURES, UNCITED
from app.core.budget import RunBudget
from app.eval.replay import memory_db
from app.models.run import RunStatus
from app.models.step import StepKind
from app.repositories.run_repository import UNSCOPED, RunRepository
from app.tools.base import ToolResult
from app.tools.registry import ToolRegistry


class Args(BaseModel):
    text: str


class Scripted:
    name, model = "fake", "fake-1"

    def __init__(self, script):
        self.script = list(script)
        self.seen: list[list[Message]] = []

    def complete(self, messages, tools=None, temperature=0.0):
        self.seen.append(list(messages))
        return self.script.pop(0)


def calls(*pairs) -> Completion:
    return Completion(tool_calls=[ToolCall(name=n, arguments=a) for n, a in pairs],
                      usage=Usage(prompt_tokens=10, completion_tokens=2))


def answer(text: str) -> Completion:
    return Completion(text=text, usage=Usage(prompt_tokens=10, completion_tokens=2))


class Tracker:
    """Counts how many tool calls are running at the same moment."""

    def __init__(self):
        self.lock = threading.Lock()
        self.now = 0
        self.peak = 0
        self.runs: list[str] = []

    def __enter__(self):
        with self.lock:
            self.now += 1
            self.peak = max(self.peak, self.now)

    def __exit__(self, *exc):
        with self.lock:
            self.now -= 1


def registry(tracker: Tracker, delay: float = 0.3, *, idempotent: bool = True) -> ToolRegistry:
    r = ToolRegistry()

    @r.register(description="Look a fact up in the documents.", idempotent=idempotent)
    def lookup(args: Args) -> ToolResult:
        with tracker:
            tracker.runs.append(args.text)
            time.sleep(delay)
        return ToolResult.success(f"FACT-{args.text}", rendered=f"[1] doc.md\nFACT-{args.text}")

    @r.register(description="Always fails.")
    def broken(args: Args) -> ToolResult:
        return ToolResult.failure(f"broken: cannot handle {args.text}")

    @r.register(description="Search the web.", name="web_search")
    def web(args: Args) -> ToolResult:
        return ToolResult.success("page text", rendered="[1] https://example.org\npage text")

    return r


ORCH = Orchestration(max_parallel_tool_calls=4, max_reflections=1, context_max_chars=24_000, context_keep_recent=2)


@pytest.fixture
def db():
    session = memory_db()
    yield session
    session.close()


def run(db, script, reg, *, orchestration=ORCH, budget=None, goal="goal"):
    provider = Scripted(script)
    result = run_agent(db, goal, provider=provider, registry=reg,
                       budget=budget or RunBudget(max_steps=10, max_wall_clock_seconds=30),
                       orchestration=orchestration)
    return result, provider


# --- parallel tool calls ------------------------------------------------------------

def test_independent_calls_in_one_turn_run_at_the_same_time(db):
    t = Tracker()
    started = time.monotonic()
    result, provider = run(db, [calls(("lookup", {"text": "a"}), ("lookup", {"text": "b"}),
                                      ("lookup", {"text": "c"})),
                                answer("A, B and C [1].")], registry(t, delay=0.4))
    elapsed = time.monotonic() - started
    assert result.ok
    assert t.peak == 3                      # all three were in flight together
    assert elapsed < 1.0                    # ~0.4s, not 1.2s
    kinds = [(s["kind"], s["tool"]) for s in result.trace]
    assert kinds == [("tool_call", "lookup"), ("observation", "lookup")] * 3 + [("final", None)]
    # Every observation went back to the model, in order.
    transcript = "\n".join(m.content for m in provider.seen[1])
    assert transcript.index("FACT-a") < transcript.index("FACT-b") < transcript.index("FACT-c")


def test_a_batch_is_one_decision_against_the_step_budget(db):
    t = Tracker()
    result, _ = run(db, [calls(("lookup", {"text": "a"}), ("lookup", {"text": "b"})),
                         answer("Both [1].")], registry(t, delay=0),
                    budget=RunBudget(max_steps=2, max_wall_clock_seconds=30))
    assert result.ok                        # 2 decisions: the batch, then the answer


def test_the_batch_is_capped_and_the_model_is_told(db):
    t = Tracker()
    orch = Orchestration(max_parallel_tool_calls=2)
    result, provider = run(db, [calls(*[("lookup", {"text": x}) for x in "abcde"]), answer("Done [1].")],
                           registry(t, delay=0), orchestration=orch)
    assert sorted(t.runs) == ["a", "b"]
    assert provider.seen[1][-1].content == prompts.batch_truncated(2, 5)


def test_parallel_off_means_one_call_per_turn(db):
    t = Tracker()
    result, _ = run(db, [calls(("lookup", {"text": "a"}), ("lookup", {"text": "b"})), answer("A [1].")],
                    registry(t, delay=0), orchestration=Orchestration(max_parallel_tool_calls=1))
    assert t.runs == ["a"]


def test_tools_that_are_not_read_only_never_run_together(db):
    t = Tracker()
    result, _ = run(db, [calls(("lookup", {"text": "a"}), ("lookup", {"text": "b"})), answer("A [1].")],
                    registry(t, delay=0.1, idempotent=False))
    assert t.peak == 1 and t.runs == ["a"]


def test_the_same_call_twice_in_one_batch_runs_once(db):
    t = Tracker()
    result, _ = run(db, [calls(("lookup", {"text": "a"}), ("lookup", {"text": "a"})), answer("A [1].")],
                    registry(t, delay=0))
    assert t.runs == ["a"]
    assert [s["kind"] for s in result.trace].count("observation") == 2


def test_per_tool_ceilings_still_apply_inside_a_batch(db):
    t = Tracker()
    budget = RunBudget(max_steps=10, max_wall_clock_seconds=30, max_calls_per_tool=2)
    result, _ = run(db, [calls(*[("lookup", {"text": x}) for x in "abc"]), answer("A and B [1].")],
                    registry(t, delay=0), budget=budget)
    assert sorted(t.runs) == ["a", "b"]
    refused = [s for s in result.trace if s["kind"] == "observation" and s["error"]]
    assert len(refused) == 1 and "limit" in refused[0]["error"]


def test_an_unknown_tool_anywhere_in_the_batch_retries_the_whole_turn(db):
    t = Tracker()
    result, _ = run(db, [calls(("lookup", {"text": "a"}), ("nope", {"text": "b"})),
                         calls(("lookup", {"text": "a"})), answer("A [1].")], registry(t, delay=0))
    assert result.ok
    assert t.runs == ["a"]                  # the half-valid batch did not run
    assert any("does not exist" in (s["error"] or "") for s in result.trace)


def test_a_resumed_batch_counts_as_one_decision(db):
    """Interrupted right after a 3-call batch: the resumed run has spent 1
    decision, not 3, and sees all three results."""
    t = Tracker()
    reg = registry(t, delay=0)
    first = Scripted([calls(("lookup", {"text": "a"}), ("lookup", {"text": "b"}), ("lookup", {"text": "c"}))])
    repo = RunRepository(db, identity=UNSCOPED)
    run_row = repo.create("goal", identity="t", mode="trial")

    class Stop(Exception):
        pass

    def stop_after_batch(kind, payload):
        if kind == "observation" and payload["summary"].startswith("FACT-c"):
            raise Stop

    with pytest.raises(Stop):
        execute_run(db, run_row, first, reg, RunBudget(max_steps=2, max_wall_clock_seconds=30),
                    on_step=stop_after_batch, orchestration=ORCH)
    db.rollback()

    second = Scripted([answer("A, B and C [1].")])
    result = execute_run(db, run_row, second, reg, RunBudget(max_steps=2, max_wall_clock_seconds=30),
                         orchestration=ORCH)
    assert result.ok                        # would be out of steps if the batch counted as 3
    transcript = "\n".join(m.content for m in second.seen[0])
    assert all(f"FACT-{x}" in transcript for x in "abc")


# --- reflection -----------------------------------------------------------------------

def test_an_uncited_answer_after_retrieval_is_sent_back_once(db):
    t = Tracker()
    result, provider = run(db, [calls(("web_search", {"text": "a"})),
                                answer("The fact is FACT-a."),
                                answer("The fact is FACT-a [1].")], registry(t, delay=0))
    assert result.ok and result.answer == "The fact is FACT-a [1]."
    reflection = [s for s in result.trace if s["kind"] == StepKind.REFLECTION.value]
    assert len(reflection) == 1
    assert reflection[0]["output"]["trigger"] == UNCITED
    assert reflection[0]["output"]["draft"] == "The fact is FACT-a."
    # The model saw its own draft and the request to cite.
    last = provider.seen[-1]
    assert last[-2].content == "The fact is FACT-a." and "cites none" in last[-1].content


def test_reflection_is_bounded_and_never_blocks_the_answer(db):
    t = Tracker()
    result, provider = run(db, [calls(("web_search", {"text": "a"})),
                                answer("No citation here."),
                                answer("Still no citation.")], registry(t, delay=0))
    assert result.ok and result.answer == "Still no citation."
    assert [s["kind"] for s in result.trace].count("reflection") == 1


def test_no_reflection_when_nothing_was_retrieved(db):
    t = Tracker()
    result, provider = run(db, [answer("I can help with questions about the university's documents.")],
                           registry(t, delay=0))
    assert result.ok and len(provider.seen) == 1


def test_no_reflection_when_the_budget_cannot_pay_for_it(db):
    t = Tracker()
    result, provider = run(db, [calls(("web_search", {"text": "a"})), answer("Uncited.")], registry(t, delay=0),
                           budget=RunBudget(max_steps=2, max_wall_clock_seconds=30))
    assert result.ok and result.answer == "Uncited."


def test_reflection_off(db):
    t = Tracker()
    result, provider = run(db, [calls(("web_search", {"text": "a"})), answer("Uncited.")], registry(t, delay=0),
                           orchestration=Orchestration(max_reflections=0))
    assert result.ok and len(provider.seen) == 2


def test_repeated_failures_trigger_a_note_not_a_model_call(db):
    t = Tracker()
    result, provider = run(db, [calls(("broken", {"text": "x"})), calls(("broken", {"text": "y"})),
                                calls(("lookup", {"text": "a"})), answer("A [1].")], registry(t, delay=0))
    assert result.ok
    assert len(provider.seen) == 4          # no extra call for the reflection itself
    reflection = [s for s in result.trace if s["kind"] == "reflection"]
    assert len(reflection) == 1 and reflection[0]["output"]["trigger"] == FAILURES
    assert "last 2 tool calls failed" in provider.seen[2][-1].content


def test_an_outage_is_not_counted_as_the_agents_failure(db):
    r = ToolRegistry()

    @r.register(description="Down.")
    def down(args: Args) -> ToolResult:
        return ToolResult.down("service unavailable")

    result, _ = run(db, [calls(("down", {"text": "x"})), calls(("down", {"text": "y"})),
                         answer("The service is unavailable right now.")], r)
    assert "reflection" not in [s["kind"] for s in result.trace]


def test_a_resumed_run_keeps_its_reflection_and_its_limit(db):
    t = Tracker()
    reg = registry(t, delay=0)
    repo = RunRepository(db, identity=UNSCOPED)
    run_row = repo.create("goal", identity="t", mode="trial")

    class Stop(Exception):
        pass

    def stop_on_reflection(kind, payload):
        if kind == "reflection":
            raise Stop

    first = Scripted([calls(("web_search", {"text": "a"})), answer("Uncited draft.")])
    with pytest.raises(Stop):
        execute_run(db, run_row, first, reg, RunBudget(max_steps=10, max_wall_clock_seconds=30),
                    on_step=stop_on_reflection, orchestration=ORCH)
    db.rollback()

    second = Scripted([answer("Still uncited after resume.")])
    result = execute_run(db, run_row, second, reg, RunBudget(max_steps=10, max_wall_clock_seconds=30),
                         orchestration=ORCH)
    assert result.ok and result.answer == "Still uncited after resume."   # limit already used
    seen = second.seen[0]
    assert seen[-2].content == "Uncited draft." and "cites none" in seen[-1].content


# --- context compaction ------------------------------------------------------------------

def _obs(i: int, size: int) -> Message:
    return Message(role="user", content=prompts.render_observation(
        "lookup", f"RESULT-{i} " + "x" * size, ok=True, unavailable=False))


def test_compaction_does_nothing_under_the_limit():
    messages = [Message(role="system", content="sys"), _obs(1, 100)]
    before = [m.content for m in messages]
    assert compact(messages, max_chars=10_000, keep_recent=1).compacted == 0
    assert [m.content for m in messages] == before


def test_compaction_shortens_old_results_first_and_keeps_recent_ones_whole():
    system = Message(role="system", content="SYSTEM")
    goal = Message(role="user", content="Goal: x")
    messages = [system, goal]
    for i in range(5):
        messages.append(Message(role="assistant", content=f"Calling lookup {i}"))
        messages.append(_obs(i, 3000))
    out = compact(messages, max_chars=8000, keep_recent=2)
    assert out.compacted >= 1 and out.chars_after <= out.chars_before
    observations = [m.content for m in messages if m.content.startswith("<observation")]
    assert COMPACTED_MARK in observations[0]
    assert COMPACTED_MARK not in observations[-1] and COMPACTED_MARK not in observations[-2]
    # Still fenced as untrusted data, and still opening with the result's start.
    assert observations[0].startswith('<observation source="lookup"') and observations[0].endswith("</observation>")
    assert "RESULT-0" in observations[0]
    # The system prompt, goal and actions are untouched.
    assert messages[0] is system and messages[1] is goal
    assert all(m.content.startswith("Calling") for m in messages[2::2])


def test_compaction_is_idempotent():
    messages = [_obs(i, 3000) for i in range(4)]
    compact(messages, max_chars=4000, keep_recent=1)
    once = [m.content for m in messages]
    assert compact(messages, max_chars=4000, keep_recent=1).compacted == 0
    assert [m.content for m in messages] == once


def test_the_model_sees_a_compacted_transcript_but_the_trace_keeps_everything(db):
    r = ToolRegistry()

    @r.register(description="Big result.")
    def big(args: Args) -> ToolResult:
        return ToolResult.success(f"BIG-{args.text} " + "y" * 4000)

    orch = Orchestration(context_max_chars=6000, context_keep_recent=1, max_reflections=0)
    script = [calls(("big", {"text": str(i)})) for i in range(3)] + [answer("done")]
    result, provider = run(db, script, r, orchestration=orch)
    assert result.ok
    final_prompt = provider.seen[-1]
    assert transcript_chars(final_prompt) < 3 * 4000
    assert COMPACTED_MARK in "\n".join(m.content for m in final_prompt)
    stored = [s for s in result.trace if s["kind"] == "observation"]
    assert all(len(s["output"]["data"]) > 4000 for s in stored)        # the record is complete


def test_reference_eval_still_passes_with_orchestration_on():
    """M-20's reference trajectories through the M-21 loop."""
    from app.eval.replay import REFERENCE_PATH, load_cassettes, replay_all
    from app.eval.scoring_v2 import load_goals_v2

    report, missing, _ = replay_all(load_goals_v2(), load_cassettes(REFERENCE_PATH))
    assert report.failures() == [] and missing == []


def test_status_enum_untouched():
    assert RunStatus.COMPLETED.value == "completed"
