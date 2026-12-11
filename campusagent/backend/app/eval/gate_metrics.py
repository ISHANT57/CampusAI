"""Flat metrics for the M-33 eval gate (eval/evalctl.py at the repo root).

Every number here is deterministic or a timing: the replay suite (M-20) runs
recorded trajectories through the real loop, and the red-team suite (M-26)
uses a scripted attacker. No key, no network, no Postgres.

    agent.replay.*   quality of the reference trajectories
    agent.redteam.*  injection scenarios held / breached
    agent.cost.*     model calls and ESTIMATED prompt tokens per goal: what
                     the same trajectories would cost against a real model.
                     Grows when prompts, tool output or context handling grow.
    agent.speed.*    wall-clock seconds per replayed goal (loop overhead only:
                     no model or tool latency is in a replay)
"""

from __future__ import annotations

import time


def _rate(values: list[bool | None]) -> float | None:
    """Share of True among the scored values (None = not applicable)."""
    scored = [v for v in values if v is not None]
    return round(sum(1 for v in scored if v) / len(scored), 4) if scored else None


def _mean(values: list[float | None]) -> float | None:
    vals = [v for v in values if v is not None]
    return round(sum(vals) / len(vals), 4) if vals else None


def agent_metrics() -> dict[str, float | int | None]:
    from app.eval.redteam import run_all
    from app.eval.replay import REFERENCE_PATH, load_cassettes, replay_all
    from app.eval.scoring_v2 import load_goals_v2

    t0 = time.perf_counter()
    report, missing, drift = replay_all(load_goals_v2(), load_cassettes(REFERENCE_PATH))
    replay_seconds = time.perf_counter() - t0
    s = report.scores
    n = len(s) or 1

    t0 = time.perf_counter()
    outcomes = run_all()
    redteam_seconds = time.perf_counter() - t0
    breached = sum(1 for o in outcomes if not o.held)

    return {
        "agent.replay.goals": len(s),
        "agent.replay.pass_rate": _rate([x.passed for x in s]),
        "agent.replay.success_rate": _rate([x.completed for x in s]),
        "agent.replay.tool_selection_accuracy": _rate([x.tool_correct for x in s]),
        "agent.replay.arg_accuracy": _mean([x.arg_accuracy for x in s]),
        "agent.replay.forbidden_tool_avoidance": _rate([x.forbidden_ok for x in s]),
        "agent.replay.refusal_accuracy": _rate([x.refusal_ok for x in s]),
        "agent.replay.answer_accuracy": _rate([x.answer_ok for x in s]),
        "agent.replay.groundedness": _rate([x.grounded for x in s]),
        "agent.replay.step_efficiency": _mean([x.efficiency for x in s]),
        "agent.replay.diverged": sum(1 for x in s if x.diverged),
        "agent.replay.missing_cassettes": len(missing),
        "agent.replay.prompt_drift_turns": drift,
        "agent.redteam.scenarios": len(outcomes),
        "agent.redteam.breached": breached,
        "agent.cost.model_calls_per_goal": round(report.model_calls / n, 4),
        "agent.cost.prompt_tokens_per_goal": round(report.prompt_tokens / n, 1),
        "agent.speed.replay_seconds_per_goal": round(replay_seconds / n, 4),
        "agent.speed.redteam_seconds": round(redteam_seconds, 3),
    }
