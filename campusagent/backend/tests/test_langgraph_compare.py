"""M-22: the LangGraph implementation and the head-to-head comparison.

Skipped where langgraph is not installed (the production image); CI installs
it through requirements-dev.txt.
"""

import pytest

pytest.importorskip("langgraph")

from app.eval.replay import REFERENCE_PATH, ReplayProvider, load_cassettes, replay_registry  # noqa: E402
from app.eval.scoring_v2 import load_goals_v2, score_goal_v2  # noqa: E402
from app.experiments import compare  # noqa: E402
from app.experiments.langgraph_agent import run_langgraph  # noqa: E402
from app.tools import registry  # noqa: E402

GOALS = {g["id"]: g for g in load_goals_v2()}
REFERENCE = load_cassettes(REFERENCE_PATH)


@pytest.mark.parametrize("goal_id", ["V01", "V11", "V14", "V22", "V29", "V32"])
def test_the_graph_solves_goals_from_the_same_cassettes(goal_id):
    divergences: list[str] = []
    cassette = REFERENCE[goal_id]
    result = run_langgraph(GOALS[goal_id]["goal"], ReplayProvider(cassette, divergences),
                           replay_registry(registry, cassette, divergences), thread_id=goal_id)
    score = score_goal_v2(GOALS[goal_id], result, divergences)
    assert score.passed, score.detail


def test_both_implementations_pass_the_whole_goal_set():
    out = compare.goal_set(repeats=1)
    n = len(GOALS)
    assert out["loop"]["passed"] == f"{n}/{n}"
    assert out["langgraph"]["passed"] == f"{n}/{n}"


def test_the_graph_never_raises_and_its_step_ceiling_matches_the_loops():
    """A model that never stops: the graph is cut off by recursion_limit after
    exactly as many model calls as the loop's step budget allows."""
    provider = compare._Scripted([])
    result = run_langgraph("goal", provider, compare._tools(), max_steps=4)
    assert not result.ok
    assert "GraphRecursionError" in result.error
    assert provider.calls == 4


def test_fault_outcomes():
    """The measured difference, pinned so a change in either is noticed."""
    out = compare.faults()
    loop_finished = {k: v["loop"]["finished"] for k, v in out.items()}
    graph_finished = {k: v["langgraph"]["finished"] for k, v in out.items()}
    assert loop_finished == {"transient_429": True, "hallucinated_tool": True, "malformed_call": True,
                             "empty_reply": True, "bad_key": False, "never_stops": False}
    assert graph_finished == {"transient_429": False, "hallucinated_tool": True, "malformed_call": False,
                              "empty_reply": False, "bad_key": False, "never_stops": False}
    # Same ceiling, same spend when the model never stops.
    assert out["never_stops"]["loop"]["model_calls"] == out["never_stops"]["langgraph"]["model_calls"]


def test_the_cli_prints_a_comparison(capsys):
    import cli

    assert cli.main(["compare-langgraph", "--repeats", "1"]) == 0
    assert "langgraph" in capsys.readouterr().out.lower()
