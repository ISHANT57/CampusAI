"""M-29: the context layer in a run.

Tool-output compression, duplicate observations, session history and the
prompt version, on in-memory SQLite with a scripted provider (as in
test_orchestration.py).
"""

import pytest
from campusai_llm.base import Completion, Message, ToolCall, Usage
from pydantic import BaseModel

from app.agent import prompts
from app.agent.context import ObservationDedup, PriorTurn, session_context, tool_output
from app.agent.loop import Orchestration, execute_run
from app.core.budget import RunBudget
from app.eval.replay import memory_db
from app.models.run import RunStatus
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


def tools() -> ToolRegistry:
    r = ToolRegistry()

    @r.register(description="A long document.")
    def big(args: Args) -> ToolResult:
        body = "\n".join(f"line {i:03d} of {args.text} " + "z" * 50 for i in range(300))
        return ToolResult.success(body, rendered=body)

    @r.register(description="The same passage every time.")
    def same(args: Args) -> ToolResult:
        body = "[1] fees.md\nTuition is 50000 per semester. " + "Details. " * 40
        return ToolResult.success(body, rendered=body)

    return r


ORCH = Orchestration(max_reflections=0, tool_output_max_tokens=400)


@pytest.fixture
def db():
    session = memory_db()
    yield session
    session.close()


def _run(db, script, *, goal="goal", identity="caller-a", session_id=None, orch=ORCH):
    repo = RunRepository(db, identity=UNSCOPED)
    row = repo.create(goal, session_id=session_id, identity=identity, mode="trial")
    provider = Scripted(script)
    result = execute_run(db, row, provider, tools(), RunBudget(max_steps=8, max_wall_clock_seconds=30),
                         orchestration=orch)
    return row, result, provider


def _prompt(provider, n=-1) -> str:
    return "\n".join(m.content for m in provider.seen[n])


# --- compression -----------------------------------------------------------------

def test_a_long_tool_result_reaches_the_model_cut_but_is_stored_whole(db):
    _, result, provider = _run(db, [calls(("big", {"text": "rules"})), answer("done [1]")])
    assert result.ok
    seen = _prompt(provider)
    assert "line 000 of rules" in seen and "line 299 of rules" in seen      # head and tail
    assert "line 150 of rules" not in seen
    assert "characters removed to fit the context budget" in seen
    stored = next(s for s in result.trace if s["kind"] == "observation")
    assert "line 150 of rules" in stored["output"]["data"]


def test_zero_turns_compression_off():
    body = "x" * 100_000
    assert tool_output(body, 0) == body


# --- dedup -----------------------------------------------------------------------

def test_an_identical_result_is_sent_once(db):
    script = [calls(("same", {"text": "a"})), calls(("same", {"text": "b"})), answer("50000 [1]")]
    _, result, provider = _run(db, script)
    seen = _prompt(provider)
    assert seen.count("Tuition is 50000 per semester.") == 1
    assert "Same result as an earlier same call above" in seen
    assert sum(1 for s in result.trace if s["kind"] == "observation") == 2   # both stored


def test_dedup_resends_once_the_earlier_copy_was_compacted():
    dedup = ObservationDedup()
    body = "p" * 500
    messages = [Message(role="user", content="goal")]
    assert dedup.body("t", body, True, messages, at=1) == body
    messages.append(Message(role="user", content="<observation>" + body))
    assert dedup.body("t", body, True, messages, at=2).startswith("(Same result")
    messages[1] = Message(role="user", content="<observation>ppp [compacted: 497 more ...]")
    assert dedup.body("t", body, True, messages, at=3) == body
    assert dedup.body("t", "short", True, messages, at=4) == "short"          # too short to bother


def test_a_resumed_run_rebuilds_the_same_deduplicated_transcript(db):
    repo = RunRepository(db, identity=UNSCOPED)
    row = repo.create("goal", identity="caller-a", mode="trial")

    class Stop(Exception):
        pass

    seen_obs = []

    def stop_after_second(kind, payload):
        if kind == "observation":
            seen_obs.append(payload)
            if len(seen_obs) == 2:
                raise Stop

    first = Scripted([calls(("same", {"text": "a"})), calls(("same", {"text": "b"}))])
    with pytest.raises(Stop):
        execute_run(db, row, first, tools(), RunBudget(max_steps=8, max_wall_clock_seconds=30),
                    on_step=stop_after_second, orchestration=ORCH)
    db.rollback()
    second = Scripted([answer("50000 [1]")])
    result = execute_run(db, row, second, tools(), RunBudget(max_steps=8, max_wall_clock_seconds=30),
                         orchestration=ORCH)
    assert result.ok
    seen = _prompt(second, 0)
    assert seen.count("Tuition is 50000 per semester.") == 1 and "Same result as an earlier" in seen


# --- session history -------------------------------------------------------------

def test_a_follow_up_sees_the_same_callers_earlier_turns_only(db):
    _run(db, [answer("Tuition is 50000 per semester, payable in two parts.")], goal="What is the tuition?", session_id="s1")
    _run(db, [answer("Someone else's answer, long enough to be accepted.")], goal="Other caller's goal",
         identity="caller-b", session_id="s1")
    _run(db, [answer("Unrelated answer, long enough to be accepted.")], goal="Different session goal", session_id="s2")
    _, result, provider = _run(db, [answer("Semester 5 is the same as every other semester.")], goal="And for semester 5?",
                               session_id="s1")
    assert result.ok
    first_prompt = provider.seen[0]
    history = first_prompt[1].content
    assert history.startswith("Context from earlier in this conversation")
    assert 'source="session_history"' in history and 'trusted="false"' in history
    assert "Earlier goal: What is the tuition?" in history and "Tuition is 50000" in history
    assert "Other caller" not in history and "Someone else" not in history    # another caller
    assert "Different session" not in history                                 # another session
    assert first_prompt[-1].content == "Goal: And for semester 5?"


def test_no_session_or_failed_runs_add_nothing(db):
    row, _, _ = _run(db, [answer("first answer, long enough to be accepted.")], goal="q1", session_id="s1")
    row.status = RunStatus.FAILED.value
    db.commit()
    _, _, provider = _run(db, [answer("second answer, long enough to be accepted.")], goal="q2", session_id="s1")
    assert [m.role for m in provider.seen[0]] == ["system", "user"]           # failed run left out
    _, _, provider = _run(db, [answer("third answer, long enough to be accepted.")], goal="q3", session_id="s1", identity=None)
    assert len(provider.seen[0]) == 2                                         # no identity, no history


def test_long_sessions_fold_older_turns():
    turns = [PriorTurn(f"question {i} " + "q" * 300, f"answer {i} " + "a" * 600) for i in range(12)]
    text = session_context(turns, 600)
    assert text.startswith("Earlier in this conversation the user asked: ")
    assert "Earlier answer: answer 11" in text and "Earlier answer: answer 0 " not in text
    assert session_context([], 600) is None and session_context(turns, 0) is None


# --- prompt version --------------------------------------------------------------

def test_the_run_records_its_prompt_version(db):
    row, result, _ = _run(db, [answer("an answer that is long enough to be accepted.")])
    assert result.ok
    db.refresh(row)
    assert row.prompt_version == prompts.PROMPT_VERSION
    assert prompts.PROMPT_VERSION.startswith(f"agent/{prompts.PROMPT_TEMPLATE_VERSION}+")


def test_the_version_follows_the_wording(monkeypatch):
    from campusai_llm.context import fingerprint

    assert fingerprint(prompts.SYSTEM_PROMPT) != fingerprint(prompts.SYSTEM_PROMPT + " ")
