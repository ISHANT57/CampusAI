"""Prices and spend.

A price is USD per million tokens, copied from the vendor's own price list
into catalogue.json (or set by the operator). An unknown price is None,
never zero: a model with no price on record is not evidence of a free model.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from decimal import Decimal

from campusai_llm.base import Usage


@dataclass(frozen=True)
class Price:
    input_per_mtok: Decimal
    output_per_mtok: Decimal

    def cost(self, prompt_tokens: int, completion_tokens: int) -> Decimal:
        return (Decimal(prompt_tokens) * self.input_per_mtok
                + Decimal(completion_tokens) * self.output_per_mtok) / Decimal(1_000_000)


@dataclass
class _Line:
    calls: int = 0
    failures: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: Decimal = Decimal(0)
    unpriced_calls: int = 0      # successful calls whose cost is unknown


class CostMeter:
    """Running totals per (provider, model), across calls and threads.

    `cost_usd` covers priced calls only; `unpriced_calls` says how many are
    missing from it, so a total is never presented as complete when it is not.
    A failed call is counted but costs nothing here: providers do not report
    usage for a request they rejected.
    """

    def __init__(self) -> None:
        self._lines: dict[tuple[str, str], _Line] = {}
        self._lock = threading.Lock()

    def record(self, provider: str, model: str, *, usage: Usage | None = None,
               price: Price | None = None, ok: bool = True) -> None:
        with self._lock:
            line = self._lines.setdefault((provider, model), _Line())
            line.calls += 1
            if not ok:
                line.failures += 1
                return
            if usage is not None:
                line.prompt_tokens += usage.prompt_tokens
                line.completion_tokens += usage.completion_tokens
            if price is None:
                line.unpriced_calls += 1
            elif usage is not None:
                line.cost_usd += price.cost(usage.prompt_tokens, usage.completion_tokens)

    def snapshot(self) -> list[dict]:
        with self._lock:
            return [
                {"provider": p, "model": m, "calls": ln.calls, "failures": ln.failures,
                 "prompt_tokens": ln.prompt_tokens, "completion_tokens": ln.completion_tokens,
                 "cost_usd": str(ln.cost_usd), "unpriced_calls": ln.unpriced_calls}
                for (p, m), ln in sorted(self._lines.items())
            ]

    def total_usd(self) -> Decimal:
        with self._lock:
            return sum((ln.cost_usd for ln in self._lines.values()), Decimal(0))

    def reset(self) -> None:
        with self._lock:
            self._lines.clear()
