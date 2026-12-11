"""M-34: the agent's trace shape and metrics.

One in-memory span exporter for the module (a process can set the global
tracer provider once). Runs execute for real against the test database with
a scripted model, so the spans are the ones production emits.
"""

from __future__ import annotations

import httpx
import pytest

otel_sdk = pytest.importorskip("opentelemetry.sdk.trace")
prom = pytest.importorskip("prometheus_client")

from campusai_llm.base import Completion, ToolCall, Usage  # noqa: E402
from campusai_llm.resilience import ResilientProvider  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from opentelemetry import trace  # noqa: E402
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: E402

from app.agent.worker import claim_and_execute  # noqa: E402
from app.core.budget import RunBudget  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.core.database import SessionLocal  # noqa: E402
from app.core.run_slots import run_slots  # noqa: E402
from app.llm.manager import Mode, ResolvedProvider  # noqa: E402
from app.main import app  # noqa: E402
from app.repositories.run_repository import UNSCOPED, RunRepository  # noqa: E402
from app.tools.knowledge import KnowledgeClient  # noqa: E402

EXPORTER = InMemorySpanExporter()
_provider = otel_sdk.TracerProvider()
_provider.add_span_processor(SimpleSpanProcessor(EXPORTER))
trace.set_tracer_provider(_provider)


@pytest.fixture(autouse=True)
def _clean():
    EXPORTER.clear()
    yield


def sample(name: str, **labels) -> float:
    return prom.REGISTRY.get_sample_value(name, labels) or 0.0


class Scripted:
    name, model = "fake", "fake-1"

    def __init__(self, script):
        self.script = list(script)

    def complete(self, messages, tools=None, temperature=0.0):
        return self.script.pop(0)


def _run(goal: str) -> int:
    db = SessionLocal()
    run = RunRepository(db, identity=UNSCOPED).create(goal, identity="telemetry-test", mode="trial")
    run_id = run.id
    db.close()
    return run_id


def test_a_run_is_one_trace_run_then_model_and_tool_spans():
    model = ResilientProvider(Scripted([
        Completion(tool_calls=[ToolCall(name="calculator", arguments={"expression": "6*7"})],
                   usage=Usage(prompt_tokens=50, completion_tokens=10)),
        Completion(text="The answer to six times seven is 42, computed with the calculator.",
                   usage=Usage(prompt_tokens=80, completion_tokens=20)),
    ]))
    resolved = ResolvedProvider(provider=model, mode=Mode.TRIAL, budget=RunBudget(max_steps=4),
                                label="test", provider_name="fake", model="fake-1",
                                allowed_tools=("calculator",))
    before = sample("campusai_agent_runs_total", mode="trial", status="completed", tenant="1")
    before_tool = sample("campusai_agent_tool_calls_total", tool="calculator", outcome="ok")

    run_id = _run("What is 6*7?")
    assert run_slots.try_reserve()
    run_slots.attach(run_id)
    claim_and_execute(run_id, resolved)

    spans = {s.name: s for s in EXPORTER.get_finished_spans()}
    run_span = spans["agent.run"]
    assert run_span.attributes["campusai.run.id"] == run_id
    assert run_span.attributes["campusai.run.status"] == "completed"
    assert run_span.attributes["campusai.tenant"] == "1"
    llm = [s for s in EXPORTER.get_finished_spans() if s.name == "llm.complete"]
    assert len(llm) == 2 and all(s.parent.span_id == run_span.context.span_id for s in llm)
    tool = spans["agent.tool calculator"]
    assert tool.parent.span_id == run_span.context.span_id        # context crossed into the pool thread
    assert tool.attributes["campusai.tool.ok"] is True
    assert {s.context.trace_id for s in EXPORTER.get_finished_spans()} == {run_span.context.trace_id}
    assert "6*7" not in str(dict(tool.attributes))                # arguments are not recorded

    assert sample("campusai_agent_runs_total", mode="trial", status="completed", tenant="1") == before + 1
    assert sample("campusai_agent_tool_calls_total", tool="calculator", outcome="ok") == before_tool + 1
    assert sample("campusai_llm_tokens_total", provider="fake", model="fake-1", kind="input", tenant="1") >= 130


def test_brain_requests_carry_the_current_trace():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(request.headers)
        return httpx.Response(200, json={"results": []})

    client = KnowledgeClient(base_url="https://brain.example", api_key="k")
    client._client = httpx.Client(transport=httpx.MockTransport(handler))
    with trace.get_tracer("test").start_as_current_span("agent.tool knowledge_search") as s:
        client.search("hostel curfew")
    assert seen["traceparent"].split("-")[1] == format(s.get_span_context().trace_id, "032x")
    assert seen["x-api-key"] == "k"


def test_http_metrics_are_labelled_by_route_template():
    before = sample("campusai_http_requests_total", method="GET", route="/api/v1/runs/{run_id}",
                    status="404", tenant=str(get_settings().default_tenant_id))
    with TestClient(app) as c:
        c.get("/api/v1/runs/987654321")
    after = sample("campusai_http_requests_total", method="GET", route="/api/v1/runs/{run_id}",
                   status="404", tenant=str(get_settings().default_tenant_id))
    assert after == before + 1
    assert sample("campusai_http_requests_total", method="GET", route="/api/v1/runs/987654321",
                  status="404", tenant="1") == 0


def test_gauges_read_live_state():
    assert prom.REGISTRY.get_sample_value("campusai_agent_run_slots_capacity") == run_slots.capacity
    assert prom.REGISTRY.get_sample_value("campusai_agent_runs_queued") is not None
