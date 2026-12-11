"""The same agent, built with LangGraph (M-22).

VISION.md: "Phase 1 builds the loop in plain Python so the mechanics are
understood. LangGraph is introduced later as a comparison, not a foundation."
This is that comparison.

What is held identical, so that only the orchestration differs:

  - the provider interface (app/llm/base.py), so both make the same model calls
  - the prompts (app/agent/prompts.py): system prompt, action and observation
    rendering, untrusted-data fencing
  - the tools and the executor (app/tools): same schemas, same validation,
    same timeouts, same parallel batches for read-only tools
  - the step ceiling: LangGraph's recursion_limit is set so the graph may make
    as many model calls as the loop's max_steps allows

What is deliberately NOT ported: the hand-written loop's selector rules
(retry on a transient error, repair turn on a bad call, empty-reply and
too-short-answer checks), its budgets other than steps, reflection,
compaction, cancellation, the durable trace, and resume. This is the graph a
team would write first: the standard ReAct shape, `agent -> tools -> agent`
until the model stops calling tools. The comparison (compare.py) measures what
that gives you and what it does not, rather than re-implementing the loop
node by node and calling it LangGraph.
"""

from __future__ import annotations

import operator
import time
from dataclasses import dataclass, field
from typing import Annotated, Any, TypedDict

from campusai_llm.base import LLMProvider, Message, ToolCall
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.errors import GraphRecursionError
from langgraph.graph import END, START, StateGraph

from app.agent import prompts
from app.agent.loop import _render_result
from app.tools.executor import ToolExecutor
from app.tools.registry import ToolRegistry


class AgentState(TypedDict):
    messages: Annotated[list[Message], operator.add]
    trace: Annotated[list[dict], operator.add]
    pending: list[ToolCall]
    answer: str | None
    prompt_tokens: Annotated[int, operator.add]
    completion_tokens: Annotated[int, operator.add]


@dataclass
class GraphRunResult:
    """Shaped like loop.RunResult, so the eval scorer reads both the same way."""

    status: str
    answer: str | None = None
    error: str | None = None
    steps: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    elapsed_seconds: float = 0.0
    trace: list[dict] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status == "completed"


def build_graph(provider: LLMProvider, registry: ToolRegistry, *, max_parallel: int = 4):
    executor = ToolExecutor(registry)

    def agent(state: AgentState) -> dict[str, Any]:
        completion = provider.complete(state["messages"], tools=registry.specs())
        usage = {"prompt_tokens": completion.usage.prompt_tokens,
                 "completion_tokens": completion.usage.completion_tokens}
        if completion.tool_calls:
            return {"pending": list(completion.tool_calls), **usage}
        text = (completion.text or "").strip()
        return {"pending": [], "answer": text,
                "trace": [{"kind": "final", "tool": None, "input": None,
                           "output": {"answer": text}, "error": None}], **usage}

    def tools(state: AgentState) -> dict[str, Any]:
        calls = state["pending"]
        if not executor.can_run_in_parallel([c.name for c in calls]):
            calls = calls[:1]
        calls = calls[:max_parallel]
        results = executor.execute_many([(c.name, c.arguments) for c in calls])
        messages: list[Message] = []
        trace: list[dict] = []
        for call, result in zip(calls, results, strict=True):
            trace.append({"kind": "tool_call", "tool": call.name, "input": call.arguments,
                          "output": None, "error": None})
            trace.append({"kind": "observation", "tool": call.name, "input": None,
                          "output": {"ok": result.ok, "unavailable": result.unavailable,
                                     "data": result.data, "meta": result.meta},
                          "error": result.error})
            messages.append(Message(role="assistant",
                                    content=prompts.render_action(None, call.name, call.arguments)))
            messages.append(Message(role="user", content=prompts.render_observation(
                call.name, _render_result(result), ok=result.ok, unavailable=result.unavailable)))
        return {"messages": messages, "trace": trace, "pending": []}

    def route(state: AgentState) -> str:
        return "tools" if state["pending"] else END

    graph = StateGraph(AgentState)
    graph.add_node("agent", agent)
    graph.add_node("tools", tools)
    graph.add_edge(START, "agent")
    graph.add_conditional_edges("agent", route, ["tools", END])
    graph.add_edge("tools", "agent")
    # An in-memory checkpointer: state is saved after every node, which is
    # what makes interrupt/resume possible in LangGraph. Durable across a
    # restart only with a database checkpointer (langgraph-checkpoint-postgres,
    # not installed here). Our own state types must be registered with its
    # serializer: LangGraph 1.3 warns about unregistered types and says it
    # will refuse them in a future version.
    serde = JsonPlusSerializer(allowed_msgpack_modules=[
        ("campusai_llm.base", "Message"), ("campusai_llm.base", "ToolCall"),
    ])
    return graph.compile(checkpointer=InMemorySaver(serde=serde))


def run_langgraph(
    goal: str,
    provider: LLMProvider,
    registry: ToolRegistry,
    *,
    max_steps: int = 15,
    max_parallel: int = 4,
    thread_id: str = "run",
) -> GraphRunResult:
    """Run one goal. Never raises: a framework exception becomes a failed
    result, so the comparison can count it instead of crashing."""
    app = build_graph(provider, registry, max_parallel=max_parallel)
    started = time.perf_counter()
    initial: AgentState = {"messages": prompts.initial_messages(goal), "trace": [], "pending": [],
                           "answer": None, "prompt_tokens": 0, "completion_tokens": 0}
    # Each model call is one `agent` super-step and each tool round one
    # `tools` super-step: max_steps model calls need 2*max_steps - 1.
    config = {"recursion_limit": 2 * max_steps - 1, "configurable": {"thread_id": thread_id}}
    error: str | None = None
    try:
        final = app.invoke(initial, config=config)
    except GraphRecursionError:
        error = f"GraphRecursionError: no answer within {max_steps} model calls"
        final = app.get_state(config).values  # what the checkpointer kept
    except Exception as e:  # noqa: BLE001 - counted, not hidden
        error = f"{type(e).__name__}: {e}"
        final = app.get_state(config).values
    elapsed = time.perf_counter() - started

    trace = list(final.get("trace") or [])
    answer = final.get("answer")
    status = "completed" if error is None and answer else "failed"
    if error is None and not answer:
        error = "the model returned an empty answer"
    return GraphRunResult(
        status=status, answer=answer or None, error=error,
        steps=len(trace), prompt_tokens=final.get("prompt_tokens", 0),
        completion_tokens=final.get("completion_tokens", 0),
        elapsed_seconds=elapsed, trace=trace,
    )
