"""M-34: model-call spans and metrics, tenant labels, trace propagation.

An in-memory span exporter is installed once for this module (the global
tracer provider can be set only once per process).
"""

from __future__ import annotations

import random

import pytest

otel_sdk = pytest.importorskip("opentelemetry.sdk.trace")
prom = pytest.importorskip("prometheus_client")

from opentelemetry import trace  # noqa: E402
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: E402
from opentelemetry.trace import StatusCode  # noqa: E402

from campusai_llm import telemetry  # noqa: E402
from campusai_llm.base import (  # noqa: E402
    Completion,
    LLMPermanentError,
    LLMTransientError,
    Message,
    StreamChunk,
    Usage,
)
from campusai_llm.resilience import CircuitBreaker, CircuitOpen, ResilientProvider, RetryPolicy  # noqa: E402

EXPORTER = InMemorySpanExporter()
_provider = otel_sdk.TracerProvider()
_provider.add_span_processor(SimpleSpanProcessor(EXPORTER))
trace.set_tracer_provider(_provider)

MSGS = [Message(role="user", content="hi")]


@pytest.fixture(autouse=True)
def _clean():
    EXPORTER.clear()
    telemetry.tenant_label.reset(50)
    yield


def sample(name: str, **labels) -> float:
    return prom.REGISTRY.get_sample_value(name, labels) or 0.0


class Scripted:
    def __init__(self, *script, name="fake", model="m1"):
        self.script, self.name, self.model = list(script), name, model

    def complete(self, messages, tools=None, temperature=0.0):
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(item, Exception):
            raise item
        return Completion(text=item, usage=Usage(prompt_tokens=120, completion_tokens=30), model=self.model)

    def stream(self, messages, temperature=0.0):
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(item, Exception):
            raise item
        for word in item.split():
            yield StreamChunk(text=word + " ")
        yield StreamChunk(usage=Usage(prompt_tokens=10, completion_tokens=len(item.split())))


def retry(n=3):
    return RetryPolicy(max_attempts=n, sleep=lambda _s: None, rng=random.Random(0))


def test_tenant_labels_are_bounded():
    labels = telemetry.TenantLabels(limit=2)
    assert [labels(1), labels(2), labels(3), labels(1), labels(None), labels("")] == ["1", "2", "other", "1", "none", "none"]


def test_complete_is_one_span_with_attempts_usage_and_metrics():
    p = ResilientProvider(Scripted(LLMTransientError("busy"), "answer", name="prov-a", model="m-a"), retry=retry())
    telemetry.tenant_var.set(7)
    before_ok = sample("campusai_llm_calls_total", provider="prov-a", model="m-a", outcome="ok", tenant="7")
    before_tr = sample("campusai_llm_calls_total", provider="prov-a", model="m-a", outcome="transient", tenant="7")
    before_in = sample("campusai_llm_tokens_total", provider="prov-a", model="m-a", kind="input", tenant="7")

    assert p.complete(MSGS).text == "answer"

    (s,) = EXPORTER.get_finished_spans()
    assert s.name == "llm.complete"
    assert s.attributes["gen_ai.system"] == "prov-a" and s.attributes["gen_ai.request.model"] == "m-a"
    assert s.attributes["campusai.llm.attempts"] == 2
    assert s.attributes["gen_ai.usage.input_tokens"] == 120
    assert [e.name for e in s.events] == ["llm.attempt_failed"]
    assert s.status.status_code != StatusCode.ERROR
    assert sample("campusai_llm_calls_total", provider="prov-a", model="m-a", outcome="ok", tenant="7") == before_ok + 1
    assert sample("campusai_llm_calls_total", provider="prov-a", model="m-a", outcome="transient",
                  tenant="7") == before_tr + 1
    assert sample("campusai_llm_tokens_total", provider="prov-a", model="m-a", kind="input",
                  tenant="7") == before_in + 120
    telemetry.tenant_var.set(None)


def test_permanent_error_marks_the_span_and_is_raised():
    p = ResilientProvider(Scripted(LLMPermanentError("bad key"), name="prov-b"), retry=retry())
    with pytest.raises(LLMPermanentError):
        p.complete(MSGS)
    (s,) = EXPORTER.get_finished_spans()
    assert s.status.status_code == StatusCode.ERROR
    assert s.events[-1].name == "exception"


def test_open_circuit_is_counted_and_marked():
    breaker = CircuitBreaker(failure_threshold=1, reset_after=60)
    breaker.record_failure()
    before = sample("campusai_llm_calls_total", provider="prov-c", model="m1", outcome="circuit_open", tenant="none")
    with pytest.raises(CircuitOpen):
        ResilientProvider(Scripted("x", name="prov-c"), breaker=breaker).complete(MSGS)
    assert sample("campusai_llm_calls_total", provider="prov-c", model="m1", outcome="circuit_open",
                  tenant="none") == before + 1
    assert EXPORTER.get_finished_spans()[0].status.status_code == StatusCode.ERROR


def test_stream_records_time_to_first_token_and_ends_once():
    p = ResilientProvider(Scripted("one two three", name="prov-d"))
    before = sample("campusai_llm_time_to_first_token_seconds_count", provider="prov-d", model="m1")
    text = "".join(c.text for c in p.stream(MSGS))
    assert text.split() == ["one", "two", "three"]
    (s,) = EXPORTER.get_finished_spans()
    assert s.name == "llm.stream" and s.attributes["gen_ai.usage.output_tokens"] == 3
    assert sample("campusai_llm_time_to_first_token_seconds_count", provider="prov-d", model="m1") == before + 1


def test_an_abandoned_stream_ends_its_span_without_an_error():
    gen = ResilientProvider(Scripted("one two three", name="prov-e")).stream(MSGS)
    next(gen)
    gen.close()                                   # the client went away
    (s,) = EXPORTER.get_finished_spans()
    assert s.status.status_code != StatusCode.ERROR


def test_model_calls_nest_under_the_current_span_and_headers_carry_it():
    tracer = trace.get_tracer("test")
    with tracer.start_as_current_span("agent.run") as parent:
        ResilientProvider(Scripted("ok")).complete(MSGS)
        headers = telemetry.inject_headers({})
    llm = next(s for s in EXPORTER.get_finished_spans() if s.name == "llm.complete")
    assert llm.parent.span_id == parent.get_span_context().span_id
    trace_id = format(parent.get_span_context().trace_id, "032x")
    assert headers["traceparent"].split("-")[1] == trace_id


def test_http_metrics_use_the_bounded_tenant_label():
    telemetry.tenant_label.reset(1)
    telemetry.observe_http("GET", "/x/{id}", 200, 0.01, 5)
    telemetry.observe_http("GET", "/x/{id}", 200, 0.01, 6)
    assert sample("campusai_http_requests_total", method="GET", route="/x/{id}", status="200", tenant="5") >= 1
    assert sample("campusai_http_requests_total", method="GET", route="/x/{id}", status="200", tenant="other") >= 1


def test_span_helper_records_and_reraises():
    with pytest.raises(ValueError):
        with telemetry.span("work", {"a": 1, "skipped": None}) as s:
            telemetry.set_attributes(s, {"b": 2})
            raise ValueError("boom")
    (s,) = EXPORTER.get_finished_spans()
    assert dict(s.attributes) == {"a": 1, "b": 2}
    assert s.status.status_code == StatusCode.ERROR


def test_a_tenant_set_in_a_copied_context_reaches_the_request():
    """What FastAPI does with a sync dependency: run it on a COPY of the
    request's context. The holder makes the value visible afterwards."""
    import contextvars

    token = telemetry.open_tenant_scope()
    try:
        contextvars.copy_context().run(telemetry.set_tenant, 42)
        assert telemetry.get_tenant() == 42 and telemetry.current_tenant() == "42"
    finally:
        telemetry.tenant_var.reset(token)
    assert telemetry.get_tenant() is None
    telemetry.set_tenant(5)                 # no request scope: plain value
    assert telemetry.get_tenant() == 5
    telemetry.tenant_var.set(None)
