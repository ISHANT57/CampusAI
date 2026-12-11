"""Head-to-head: the hand-written loop against the LangGraph graph (M-22).

Three measurements, all offline and repeatable:

  1. CORRECTNESS on the M-20 goal set. Both implementations replay the same
     cassettes (identical model responses, identical tool results) and are
     scored by the same scorer (eval/scoring_v2.py).

  2. FAULTS. Scripted providers reproduce failures seen in this project's
     history (M0, the live runs): a transient 429, a hallucinated tool name,
     an empty reply, a bad key, a model that never stops calling tools, and a
     malformed tool call. Each is run through both implementations and the
     outcome recorded: did the run finish, did it keep a partial answer, how
     many model calls did it spend.

  3. OVERHEAD. Wall-clock time per goal on the cassette set, with the model
     and the tools taking no time, so what is measured is the orchestration
     itself. The loop writes every step to a database (in-memory SQLite
     here); the graph checkpoints every node to memory. Neither number
     includes a real model call, which dominates a live run by 100-1000x.

Run with `python cli.py compare-langgraph`. Needs langgraph installed
(requirements-experiments.txt).
"""

from __future__ import annotations

import copy
import statistics
import time
from collections.abc import Callable
from dataclasses import dataclass

from campusai_llm.base import Completion, LLMParseError, LLMPermanentError, LLMTransientError, ToolCall, Usage
from pydantic import BaseModel

from app.agent.loop import Orchestration, run_agent
from app.core.budget import RunBudget
from app.eval.replay import (
    REFERENCE_PATH,
    REPLAY_MAX_STEPS,
    ReplayProvider,
    load_cassettes,
    memory_db,
    replay_registry,
)
from app.eval.scoring_v2 import ReportV2, load_goals_v2, score_goal_v2
from app.experiments.langgraph_agent import run_langgraph
from app.tools.base import ToolResult
from app.tools.registry import ToolRegistry

FAULT_MAX_STEPS = 6


# --- 1 and 3: the goal set ---------------------------------------------------------

def _run_loop(goal, cassette, tools):
    divergences: list[str] = []
    db = memory_db()
    try:
        result = run_agent(
            db, goal["goal"], provider=ReplayProvider(cassette, divergences),
            registry=replay_registry(tools, cassette, divergences),
            budget=RunBudget(max_steps=REPLAY_MAX_STEPS, max_wall_clock_seconds=60),
            orchestration=Orchestration(),
        )
    finally:
        db.close()
    return result, divergences


def _run_graph(goal, cassette, tools):
    divergences: list[str] = []
    result = run_langgraph(goal["goal"], ReplayProvider(cassette, divergences),
                           replay_registry(tools, cassette, divergences),
                           max_steps=REPLAY_MAX_STEPS, thread_id=goal["id"])
    return result, divergences


def goal_set(repeats: int = 5) -> dict:
    from app.tools import registry as tools

    goals = load_goals_v2()
    cassettes = load_cassettes(REFERENCE_PATH)
    out: dict = {}
    for name, runner in (("loop", _run_loop), ("langgraph", _run_graph)):
        report = ReportV2(source="reference")
        timings: list[float] = []
        for goal in goals:
            result, divergences = runner(goal, copy.deepcopy(cassettes[goal["id"]]), tools)
            report.scores.append(score_goal_v2(goal, result, divergences))
            for _ in range(repeats):
                started = time.perf_counter()
                runner(goal, copy.deepcopy(cassettes[goal["id"]]), tools)
                timings.append((time.perf_counter() - started) * 1000)
        summary = report.as_dict()
        out[name] = {
            "passed": summary["passed"],
            "arg_accuracy": summary["arg_accuracy"],
            "failures": report.failures(),
            "median_ms_per_goal": round(statistics.median(timings), 2),
            "p90_ms_per_goal": round(statistics.quantiles(timings, n=10)[-1], 2),
        }
    return out


# --- 2: faults -----------------------------------------------------------------------

class _Scripted:
    name, model = "scripted", "scripted-1"

    def __init__(self, script: list):
        self.script = list(script)
        self.calls = 0

    def complete(self, messages, tools=None, temperature=0.0):
        self.calls += 1
        item = self.script.pop(0) if self.script else Completion(
            tool_calls=[ToolCall(name="lookup", arguments={"query": f"again {self.calls}"})])
        if isinstance(item, Exception):
            raise item
        return item


class LookupArgs(BaseModel):
    query: str


def _tools() -> ToolRegistry:
    r = ToolRegistry()

    @r.register(description="Look something up in the documents.", name="lookup")
    def lookup(args: LookupArgs) -> ToolResult:
        return ToolResult.success(f"Result for {args.query}: the threshold is 6.5.",
                                  rendered=f"[1] doc.md\nthe threshold is 6.5 ({args.query})")

    return r


def _call(query: str = "threshold") -> Completion:
    return Completion(tool_calls=[ToolCall(name="lookup", arguments={"query": query})],
                      usage=Usage(prompt_tokens=1, completion_tokens=1))


def _answer(text: str = "The threshold is 6.5 [1].") -> Completion:
    return Completion(text=text, usage=Usage(prompt_tokens=1, completion_tokens=1))


@dataclass
class Fault:
    name: str
    what: str
    script: Callable[[], list]


FAULTS = [
    Fault("transient_429", "the provider is rate-limited once, then works",
          lambda: [LLMTransientError("429 rate limited"), _call(), _answer()]),
    Fault("hallucinated_tool", "the model calls a tool that does not exist, then corrects itself",
          lambda: [Completion(tool_calls=[ToolCall(name="search_docs", arguments={"query": "x"})]),
                   _call(), _answer()]),
    Fault("malformed_call", "the provider rejects the model's tool arguments (Groq-style 400)",
          lambda: [LLMParseError("tool call validation failed"), _call(), _answer()]),
    Fault("empty_reply", "the model returns nothing on its first turn",
          lambda: [Completion(text=""), _call(), _answer()]),
    Fault("bad_key", "the API key is invalid (permanent error) after one useful step",
          lambda: [_call(), LLMPermanentError("401 invalid api key")]),
    Fault("never_stops", "the model keeps calling tools and never answers",
          lambda: []),
]


def _outcome(result, provider: _Scripted) -> dict:
    tool_results = sum(1 for s in result.trace if s["kind"] == "observation")
    return {
        "finished": bool(result.ok),
        "answer": (result.answer or "")[:80] or None,
        "kept_partial_work": bool(result.answer) or tool_results > 0,
        "model_calls": provider.calls,
        "error": (result.error or "")[:120] or None,
    }


def faults() -> dict:
    out: dict = {}
    for fault in FAULTS:
        loop_provider = _Scripted(fault.script())
        db = memory_db()
        try:
            loop_result = run_agent(db, "What is the threshold?", provider=loop_provider, registry=_tools(),
                                    budget=RunBudget(max_steps=FAULT_MAX_STEPS, max_wall_clock_seconds=30),
                                    orchestration=Orchestration())
        finally:
            db.close()
        graph_provider = _Scripted(fault.script())
        graph_result = run_langgraph("What is the threshold?", graph_provider, _tools(),
                                     max_steps=FAULT_MAX_STEPS, thread_id=fault.name)
        out[fault.name] = {
            "what": fault.what,
            "loop": _outcome(loop_result, loop_provider),
            "langgraph": _outcome(graph_result, graph_provider),
        }
    return out


def size() -> dict:
    """Lines of code, comments and docstrings included (they are most of
    both files): what someone has to read to understand each version."""
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[1]

    def lines(*rel: str) -> int:
        return sum(len((root / r).read_text(encoding="utf-8").splitlines()) for r in rel)

    return {
        "loop": {"files": ["agent/loop.py", "agent/selector.py"],
                 "lines": lines("agent/loop.py", "agent/selector.py")},
        "langgraph": {"files": ["experiments/langgraph_agent.py"],
                      "lines": lines("experiments/langgraph_agent.py")},
    }


def compare(repeats: int = 5) -> dict:
    from importlib.metadata import version

    return {
        "langgraph_version": version("langgraph"),
        "goal_set": goal_set(repeats=repeats),
        "faults": faults(),
        "size": size(),
    }
