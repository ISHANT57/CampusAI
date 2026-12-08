"""Run budget — the cheapest bug prevention in the project.

An agent without a step limit loops forever. Not hypothetically: the most
common pathology is calling the same tool with the same arguments repeatedly,
each call burning quota and wall-clock until something external kills it.

Ceilings:

  max_steps           the loop stops thinking
  wall clock          the loop stops waiting
  max_tokens          the loop stops spending
  max_cost_usd        the loop stops spending, in money -- only when the model's
                      price is KNOWN (see `price`); an unknown price is never
                      treated as free
  max_calls_per_tool  one tool cannot eat the whole run (or a whole third-party
                      quota, e.g. Tavily's 1,000/month) -- refused calls come
                      back to the model as a failed observation, not a crash

M-17 (P1-15): max_calls_per_tool and cost were configured or stored but never
enforced or computed, while the README advertised them.

The token ceiling was configured (MAX_TOKENS_PER_RUN, TRIAL_MAX_TOKENS) but
never enforced until M-03, while the README advertised it. Tokens are counted
from the provider's own usage report after every model call, including calls
that end in a RETRY: a failed call still costs money. The check runs before
the next call, so a run can overshoot by at most one call's worth of tokens.
"""

from __future__ import annotations

import time
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum


class BudgetState(str, Enum):
    OK = "ok"
    STEPS_EXHAUSTED = "steps_exhausted"
    TIME_EXHAUSTED = "time_exhausted"
    TOKENS_EXHAUSTED = "tokens_exhausted"
    COST_EXHAUSTED = "cost_exhausted"


@dataclass(frozen=True)
class Price:
    """USD per million tokens, from the vendor's price list (catalogue.json
    `pricing`, or the HOSTED_PRICE_* settings for the trial)."""

    input_per_mtok: Decimal
    output_per_mtok: Decimal

    def cost(self, prompt_tokens: int, completion_tokens: int) -> Decimal:
        return (Decimal(prompt_tokens) * self.input_per_mtok
                + Decimal(completion_tokens) * self.output_per_mtok) / Decimal(1_000_000)


@dataclass
class RunBudget:
    max_steps: int = 15
    max_wall_clock_seconds: float = 300.0
    max_tokens: int | None = None  # None = no token ceiling
    max_calls_per_tool: int | None = None  # None = no per-tool ceiling
    max_cost_usd: Decimal | None = None    # enforced only when price is known
    price: Price | None = None             # None = unknown, cost not computed

    steps_used: int = 0
    tokens_used: int = 0
    prompt_tokens_used: int = 0
    completion_tokens_used: int = 0
    tool_calls: Counter[str] = field(default_factory=Counter)
    # Not Field(default_factory=time.monotonic) on the class: the clock must
    # start when the RUN starts, not when the module is imported.
    started_at: float = field(default_factory=time.monotonic)

    @classmethod
    def from_settings(cls) -> RunBudget:
        from app.core.config import get_settings

        s = get_settings()
        return cls(
            max_steps=s.max_steps,
            max_wall_clock_seconds=float(s.max_wall_clock_seconds),
            max_tokens=s.max_tokens_per_run,
            max_calls_per_tool=s.max_calls_per_tool,
            max_cost_usd=s.max_cost_usd_per_run,
        )

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.started_at

    @property
    def steps_remaining(self) -> int:
        return max(0, self.max_steps - self.steps_used)

    def check(self) -> BudgetState:
        """Called before each iteration. Never raises — the loop needs to
        finish gracefully with a partial answer, not blow up."""
        if self.steps_used >= self.max_steps:
            return BudgetState.STEPS_EXHAUSTED
        if self.elapsed >= self.max_wall_clock_seconds:
            return BudgetState.TIME_EXHAUSTED
        if self.max_tokens is not None and self.tokens_used >= self.max_tokens:
            return BudgetState.TOKENS_EXHAUSTED
        cost = self.cost_usd
        if self.max_cost_usd is not None and cost is not None and cost >= self.max_cost_usd:
            return BudgetState.COST_EXHAUSTED
        return BudgetState.OK

    @property
    def cost_usd(self) -> Decimal | None:
        """Spend so far, or None when the price is unknown. None, not 0: a
        model with no price on record is not evidence of a free model."""
        if self.price is None:
            return None
        return self.price.cost(self.prompt_tokens_used, self.completion_tokens_used)

    def tool_call_allowed(self, name: str) -> bool:
        return self.max_calls_per_tool is None or self.tool_calls[name] < self.max_calls_per_tool

    def record_tool_call(self, name: str) -> None:
        self.tool_calls[name] += 1

    def consume(self) -> None:
        self.steps_used += 1

    def add_tokens(self, prompt_tokens: int | None, completion_tokens: int | None) -> None:
        """Record one model call's usage. None (a provider that reported no
        usage) counts as 0: an unknown is not evidence of zero spend, but the
        step ceiling still bounds such a run."""
        self.prompt_tokens_used += prompt_tokens or 0
        self.completion_tokens_used += completion_tokens or 0
        self.tokens_used += (prompt_tokens or 0) + (completion_tokens or 0)

    def describe(self, state: BudgetState) -> str:
        """Human-readable reason, used both in the trace and in the partial
        answer shown to the user. A run that stops must always say why."""
        if state is BudgetState.STEPS_EXHAUSTED:
            return f"Reached the step limit ({self.max_steps} steps)."
        if state is BudgetState.TIME_EXHAUSTED:
            return f"Reached the time limit ({self.max_wall_clock_seconds:.0f}s, used {self.elapsed:.0f}s)."
        if state is BudgetState.TOKENS_EXHAUSTED:
            return f"Reached the token limit ({self.max_tokens} tokens, used {self.tokens_used})."
        if state is BudgetState.COST_EXHAUSTED:
            return f"Reached the cost limit (${self.max_cost_usd}, used ${self.cost_usd:.4f})."
        return "Budget OK."
