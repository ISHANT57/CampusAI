"""Offline record/replay for agent evaluation (M-20).

A live eval run costs several provider calls per goal and hits the web and the
knowledge service. On a free tier that makes it something you run once and
then avoid (runner.py's docstring). Replay removes the cost:

  RECORD   run the real agent against a real model with real tools, and save
           every provider response and every tool result to a cassette.
  REPLAY   run the SAME agent code again, but the provider answers from the
           cassette and the tools return the recorded results. No network, no
           keys, no Postgres (an in-memory SQLite database), milliseconds per
           goal. CI can run it on every change.

What replay measures, and what it does not:

  - The model's decisions are frozen at recording time. Replay re-scores
    them, and re-runs everything AROUND them: the loop, the selector, argument
    validation by the real tool schemas, budgets, the trace, the scorer. A
    change there that breaks a run shows up as a failed or DIVERGED replay.
  - It does not tell you how a model would behave with a changed prompt. Each
    recorded turn carries a hash of the prompt it answered. If the prompt the
    loop builds today differs, the turn is reported as prompt drift: the
    recording is stale and should be re-recorded before its numbers are
    trusted.

DIVERGENCE: the run asked for something the cassette does not have. More
model turns than were recorded, or a tool call with arguments that were never
recorded. The replay then fails loudly instead of inventing a response.

Cassette format (JSON):

    {"goal_id": "V01", "source": "reference" | "recorded",
     "provider": "...", "model": "...", "recorded_at": "...",
     "turns": [{"completion": <Completion>, "prompt_sha": "..." | null}],
     "tools": [{"tool": "...", "args": {...}, "result": <ToolResult>}]}

"reference" cassettes (cassettes/reference.json) are hand-written correct
trajectories over the real Sitare corpus text. They test the harness and pin
the runtime's behaviour; they are NOT a measurement of any model. Numbers
about a model come only from "recorded" cassettes.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
from dataclasses import dataclass, field
from datetime import UTC, datetime

from campusai_llm.base import Completion, LLMPermanentError, Message
from campusai_llm.context import MESSAGE_OVERHEAD_TOKENS, estimate_tokens
from pydantic import BaseModel

from app.core.budget import RunBudget
from app.tools.base import Tool, ToolResult
from app.tools.registry import ToolRegistry

CASSETTE_DIR = pathlib.Path(__file__).parent / "cassettes"
REFERENCE_PATH = CASSETTE_DIR / "reference.json"

# The same ceiling and orchestration defaults for every replay and recording,
# so a cassette cannot pass only because its run got a bigger budget, and a
# replay does not change with this machine's environment.
REPLAY_MAX_STEPS = 15


def _canon(args: dict | None) -> str:
    return json.dumps(args or {}, sort_keys=True, ensure_ascii=False, default=str)


def prompt_sha(messages: list[Message]) -> str:
    """A fingerprint of what the model was asked. Recorded with each turn so
    a replay can tell when the prompt has changed since the recording."""
    blob = json.dumps([[m.role, m.content] for m in messages], ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


@dataclass
class Cassette:
    goal_id: str
    source: str = "reference"
    provider: str = ""
    model: str = ""
    recorded_at: str = ""
    turns: list[dict] = field(default_factory=list)
    tools: list[dict] = field(default_factory=list)

    @classmethod
    def from_dict(cls, d: dict) -> Cassette:
        return cls(goal_id=str(d["goal_id"]), source=d.get("source", "reference"),
                   provider=d.get("provider", ""), model=d.get("model", ""),
                   recorded_at=d.get("recorded_at", ""),
                   turns=list(d.get("turns") or []), tools=list(d.get("tools") or []))

    def as_dict(self) -> dict:
        return {"goal_id": self.goal_id, "source": self.source, "provider": self.provider,
                "model": self.model, "recorded_at": self.recorded_at,
                "turns": self.turns, "tools": self.tools}


def load_cassettes(path: pathlib.Path = REFERENCE_PATH) -> dict[str, Cassette]:
    """A file holding {"cassettes": [...]}, or a directory of one-per-goal files."""
    if path.is_dir():
        items = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(path.glob("*.json"))]
    else:
        items = json.loads(path.read_text(encoding="utf-8"))["cassettes"]
    return {c["goal_id"]: Cassette.from_dict(c) for c in items}


# --- replay -------------------------------------------------------------------------

class ReplayProvider:
    """Answers each model call with the next recorded completion."""

    name = "replay"

    def __init__(self, cassette: Cassette, divergences: list[str]) -> None:
        self.cassette = cassette
        self.model = cassette.model or "replay"
        self.turn = 0
        self.divergences = divergences
        self.prompt_drift = 0
        # M-33: what this replay would have sent a real model, estimated.
        self.prompt_tokens = 0

    def complete(self, messages, tools=None, temperature=0.0) -> Completion:
        if self.turn >= len(self.cassette.turns):
            self.divergences.append(f"model call {self.turn + 1} was never recorded")
            raise LLMPermanentError("replay: the cassette has no more recorded turns")
        turn = self.cassette.turns[self.turn]
        self.turn += 1
        self.prompt_tokens += sum(estimate_tokens(m.content) + MESSAGE_OVERHEAD_TOKENS for m in messages)
        recorded_sha = turn.get("prompt_sha")
        if recorded_sha and recorded_sha != prompt_sha(messages):
            self.prompt_drift += 1
        return Completion.model_validate(turn["completion"])


def replay_registry(base: ToolRegistry, cassette: Cassette, divergences: list[str]) -> ToolRegistry:
    """The real tools' names, descriptions and argument models, so the model's
    view and argument validation are exactly production's; only execution
    is swapped for the recorded result."""
    recorded: dict[tuple[str, str], list[dict]] = {}
    for item in cassette.tools:
        recorded.setdefault((item["tool"], _canon(item["args"])), []).append(item["result"])

    def make_fn(tool: Tool):
        def fn(args: BaseModel) -> ToolResult:
            raw = args.model_dump(exclude_unset=True)
            results = recorded.get((tool.name, _canon(raw))) or recorded.get((tool.name, _canon(args.model_dump())))
            if not results:
                divergences.append(f"{tool.name}({_canon(raw)}) was never recorded")
                return ToolResult.failure(f"replay: no recorded result for {tool.name} with these arguments")
            # Same arguments called twice: hand out the recordings in order,
            # then keep returning the last one.
            return ToolResult.model_validate(results.pop(0) if len(results) > 1 else results[0])
        return fn

    registry = ToolRegistry()
    registry._tools = {
        t.name: t.model_copy(update={"fn": make_fn(t), "timeout_s": 5.0}) for t in base.all()
    }
    return registry


def memory_db():
    """A throwaway in-memory database with the real schema."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    import app.models  # noqa: F401 - registers the tables
    from app.core.database import Base

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


@dataclass
class ReplayOutcome:
    result: object
    divergences: list[str]
    prompt_drift: int
    turns_used: int
    turns_recorded: int
    prompt_tokens: int = 0


def replay_goal(goal: dict, cassette: Cassette, tools: ToolRegistry | None = None) -> ReplayOutcome:
    from app.agent.loop import Orchestration, run_agent

    if tools is None:
        from app.tools import registry as default_tools
        tools = default_tools
    divergences: list[str] = []
    provider = ReplayProvider(cassette, divergences)
    db = memory_db()
    try:
        result = run_agent(
            db, goal["goal"], provider=provider,
            registry=replay_registry(tools, cassette, divergences),
            budget=RunBudget(max_steps=REPLAY_MAX_STEPS, max_wall_clock_seconds=60),
            orchestration=Orchestration(),
        )
    finally:
        db.close()
    if provider.turn < len(cassette.turns):
        divergences.append(f"run ended after {provider.turn} of {len(cassette.turns)} recorded model turns")
    return ReplayOutcome(result, divergences, provider.prompt_drift, provider.turn, len(cassette.turns),
                         provider.prompt_tokens)


def replay_all(goals: list[dict], cassettes: dict[str, Cassette], only: list[str] | None = None):
    """Replay and score every goal that has a cassette. Returns (report,
    missing goal ids, total prompt-drift turns)."""
    from app.eval.scoring_v2 import ReportV2, score_goal_v2

    sources = {c.source if c.source != "recorded" else f"recorded:{c.model}" for c in cassettes.values()}
    report = ReportV2(source=", ".join(sorted(sources)))
    missing, drift = [], 0
    for goal in goals:
        if only and goal["id"] not in only:
            continue
        cassette = cassettes.get(goal["id"])
        if cassette is None:
            missing.append(goal["id"])
            continue
        outcome = replay_goal(goal, cassette)
        drift += outcome.prompt_drift
        report.model_calls += outcome.turns_used
        report.prompt_tokens += outcome.prompt_tokens
        report.scores.append(score_goal_v2(goal, outcome.result, outcome.divergences))
    return report, missing, drift


# --- record -----------------------------------------------------------------------------

class RecordingProvider:
    """Wraps a real provider and keeps every completion it returns."""

    def __init__(self, inner, cassette: Cassette) -> None:
        self.inner = inner
        self.cassette = cassette
        self.name = getattr(inner, "name", "unknown")
        self.model = getattr(inner, "model", "unknown")

    def complete(self, messages, tools=None, temperature=0.0) -> Completion:
        completion = self.inner.complete(messages, tools=tools, temperature=temperature)
        self.cassette.turns.append({
            "completion": completion.model_dump(mode="json"),
            "prompt_sha": prompt_sha(messages),
        })
        return completion


def recording_registry(base: ToolRegistry, cassette: Cassette) -> ToolRegistry:
    """The real tools, each result saved as it is returned."""
    def make_fn(tool: Tool):
        def fn(args: BaseModel) -> ToolResult:
            result = tool.fn(args)
            cassette.tools.append({
                "tool": tool.name,
                "args": args.model_dump(exclude_unset=True),
                "result": result.model_dump(mode="json"),
            })
            return result
        return fn

    registry = ToolRegistry()
    registry._tools = {t.name: t.model_copy(update={"fn": make_fn(t)}) for t in base.all()}
    return registry


def record_goal(db, goal: dict, resolved, tools: ToolRegistry | None = None) -> Cassette:
    """Run one goal live (real model, real tools) and return its cassette.
    Needs provider keys and a reachable knowledge service."""
    from app.agent.loop import Orchestration, run_agent

    if tools is None:
        from app.tools import registry as default_tools
        tools = default_tools
    if resolved.allowed_tools is not None:
        tools = tools.subset(resolved.allowed_tools)
    cassette = Cassette(goal_id=goal["id"], source="recorded", provider=resolved.provider_name,
                        model=resolved.model, recorded_at=datetime.now(UTC).isoformat(timespec="seconds"))
    run_agent(db, goal["goal"], provider=RecordingProvider(resolved.provider, cassette),
              registry=recording_registry(tools, cassette),
              budget=RunBudget(max_steps=REPLAY_MAX_STEPS, max_wall_clock_seconds=300),
              orchestration=Orchestration())
    return cassette


def save_cassette(cassette: Cassette, directory: pathlib.Path) -> pathlib.Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{cassette.goal_id}.json"
    path.write_text(json.dumps(cassette.as_dict(), indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return path
