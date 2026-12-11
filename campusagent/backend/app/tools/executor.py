"""Tool executor — the layer that guarantees no tool can break a run.

Everything a tool can do wrong is converted into a ToolResult here:

  unknown tool        -> failure, listing what IS available
  invalid arguments   -> failure, quoting the validation error so the model
                         can correct itself next turn
  timeout             -> unavailable (the tool may be fine, it was just slow)
  any exception       -> failure, with the exception type

The agent above this line never sees an exception, so a run only ends when the
budget says so or a terminal tool is called.
"""

from __future__ import annotations

import contextvars
import time
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout

from campusai_llm import telemetry as otel
from pydantic import BaseModel, ValidationError

from app.core.telemetry import tool_finished
from app.tools.base import Tool, ToolResult
from app.tools.registry import ToolRegistry


def _traced(tool: Tool, args: BaseModel) -> object:
    """Run one tool call inside an `agent.tool` span, with its metrics.
    Arguments are not recorded: a search query can carry personal data."""
    started = time.perf_counter()
    with otel.span(f"agent.tool {tool.name}", {"campusai.tool.name": tool.name}) as s:
        result = tool.fn(args)
        if isinstance(result, ToolResult):
            otel.set_attributes(s, {"campusai.tool.ok": result.ok, "campusai.tool.unavailable": result.unavailable})
            tool_finished(tool.name, result.ok, result.unavailable, time.perf_counter() - started)
        return result


class ToolExecutor:
    def __init__(self, registry: ToolRegistry) -> None:
        self.registry = registry
        # Per-run cache, keyed by (tool, args). Guards the most common loop
        # pathology — the agent calling the same tool with the same arguments
        # repeatedly — and saves free-tier quota, which M0 proved is the
        # binding constraint on this project.
        self._cache: dict[tuple[str, str], ToolResult] = {}
        # One pool, reused. Threads are how a hanging tool is bounded: Python
        # cannot kill a thread, so on timeout the worker is abandoned and its
        # result discarded.
        # ponytail: abandoned threads leak until they finish. Acceptable at
        # 15 steps/run and read-only tools; revisit if a tool can block forever.
        # Sized above the largest parallel batch (max_parallel_tool_calls),
        # so a call in a batch never waits for a worker while its timeout runs.
        self._pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="tool")

    def reset(self) -> None:
        """Clear the cache between runs. Results are only valid within one run
        — the corpus or the web may have changed since the last one."""
        self._cache.clear()

    def execute(self, name: str, arguments: dict) -> ToolResult:
        return self.execute_many([(name, arguments)])[0]

    def can_run_in_parallel(self, names: list[str]) -> bool:
        """Only read-only (idempotent) tools run side by side. Two effectful
        calls in one turn would run in an order nobody chose."""
        tools = [self.registry.get(n) for n in names]
        return all(t is None or t.idempotent for t in tools)

    def execute_many(self, calls: list[tuple[str, dict]]) -> list[ToolResult]:
        """Run several calls at once (M-21) and return their results in order.

        Each call is checked first (unknown tool, invalid arguments, cache) on
        this thread; only the ones that need real work go to the pool, so the
        whole batch takes as long as its slowest call, not the sum of them.
        Identical calls in one batch run once. The caller decides whether the
        calls may run together (can_run_in_parallel).
        """
        results: list[ToolResult | None] = [None] * len(calls)
        pending: dict[tuple[str, str], tuple[Tool, object, float, Future, list[int]]] = {}

        for i, (name, arguments) in enumerate(calls):
            tool = self.registry.get(name)
            if tool is None:
                # A recoverable observation, not an error. The model can read
                # the available names and pick again on the next turn.
                results[i] = ToolResult.failure(
                    f"Unknown tool {name!r}. Available tools: {', '.join(self.registry.names())}."
                )
                continue
            try:
                args = tool.args_model.model_validate(arguments or {})
            except ValidationError as e:
                # The validation detail is deliberately included: it is the
                # repair instruction. "field required: query" tells the model
                # exactly what to fix, where "invalid arguments" tells it nothing.
                results[i] = ToolResult.failure(f"Invalid arguments for {name}: {_brief(e)}")
                continue

            cache_key = (name, args.model_dump_json())
            if tool.idempotent and cache_key in self._cache:
                cached = self._cache[cache_key]
                results[i] = cached.model_copy(update={"meta": {**cached.meta, "cached": True}})
                continue
            if tool.idempotent and cache_key in pending:
                pending[cache_key][4].append(i)       # same call twice in one batch
                continue
            key = cache_key if tool.idempotent else (name, f"{cache_key[1]}#{i}")
            # The caller's context goes with the call (M-34): the run's span
            # (so a Brain request nests under it) and its tenant label.
            # Threads in a pool do not inherit contextvars on their own.
            submitted = self._pool.submit(contextvars.copy_context().run, _traced, tool, args)
            pending[key] = (tool, args, time.perf_counter(), submitted, [i])

        for key, (tool, _args, started, future, indexes) in pending.items():
            result = self._collect(tool, future, started)
            if tool.idempotent and result.ok:
                self._cache[key] = result
            for i in indexes:
                results[i] = result
        return [r for r in results if r is not None]

    def _collect(self, tool: Tool, future: Future, started: float) -> ToolResult:
        """Wait for one submitted call within the tool's own timeout, counted
        from when it was submitted."""
        remaining = max(0.0, tool.timeout_s - (time.perf_counter() - started))
        try:
            result = future.result(timeout=remaining)
        except FuturesTimeout:
            future.cancel()
            return ToolResult.down(
                f"{tool.name} timed out after {tool.timeout_s}s",
                latency_ms=int(tool.timeout_s * 1000),
            )
        except Exception as e:
            # The catch-all that makes the no-tool-may-raise guarantee true
            # even for a tool that forgot to handle something.
            return ToolResult.failure(
                f"{tool.name} raised {type(e).__name__}: {e}",
                latency_ms=int((time.perf_counter() - started) * 1000),
            )

        if not isinstance(result, ToolResult):
            return ToolResult.failure(
                f"{tool.name} returned {type(result).__name__}, expected ToolResult"
            )

        result.meta.setdefault("latency_ms", int((time.perf_counter() - started) * 1000))
        return result


def _brief(e: ValidationError) -> str:
    """Pydantic's full error dump is verbose and would bloat every prompt.
    One short line per problem is what the model needs to correct itself."""
    return "; ".join(
        f"{'.'.join(str(p) for p in err['loc']) or 'args'}: {err['msg']}" for err in e.errors()[:4]
    )
