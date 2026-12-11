"""M-34: CampusBrain's caller context, metrics and spans.

Includes the regression test for the caller-context bug M-34 found: an auth
dependency runs on a COPY of the request's context, so the request log line
recorded tenant_id and user_id null for every authenticated request.
"""

import logging

import pytest

otel_sdk = pytest.importorskip("opentelemetry.sdk.trace")
prom = pytest.importorskip("prometheus_client")

from fastapi.testclient import TestClient  # noqa: E402
from opentelemetry import trace  # noqa: E402
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: E402

from app.main import app  # noqa: E402

EXPORTER = InMemorySpanExporter()
_provider = otel_sdk.TracerProvider()
_provider.add_span_processor(SimpleSpanProcessor(EXPORTER))
trace.set_tracer_provider(_provider)

client = TestClient(app)


def sample(name, **labels):
    return prom.REGISTRY.get_sample_value(name, labels) or 0.0


@pytest.fixture
def http_events(monkeypatch):
    events = []
    monkeypatch.setattr(logging.getLogger("http"), "info", lambda _msg, extra=None: events.append(extra["event"]))
    return events


def test_the_request_log_records_the_authenticated_caller(tenants, http_events):
    res = client.get("/api/v1/documents", headers={"Authorization": f"Bearer {tenants.tokens['a']}"})
    assert res.status_code == 200
    (event,) = http_events
    assert event["tenant_id"] == tenants.ids["a"]
    assert event["user_id"] is not None


def test_http_metrics_carry_route_template_and_tenant(tenants):
    tenant = str(tenants.ids["b"])
    labels = {"method": "GET", "route": "/api/v1/documents/{document_id}", "status": "404", "tenant": tenant}
    before = sample("campusai_http_requests_total", **labels)
    res = client.get("/api/v1/documents/987654321", headers={"Authorization": f"Bearer {tenants.tokens['b']}"})
    assert res.status_code == 404
    assert sample("campusai_http_requests_total", **labels) == before + 1


def test_search_is_a_span_with_retrieval_children_and_a_tenant_metric(tenants):
    EXPORTER.clear()
    tenant = str(tenants.ids["a"])
    before = sample("campusai_brain_searches_total", mode="keyword", tenant=tenant)
    res = client.post("/api/v1/search", headers={"Authorization": f"Bearer {tenants.tokens['a']}"},
                      json={"query": f"zebracode{tenants.tag}", "mode": "keyword", "top_k": 3})
    assert res.status_code == 200, res.text
    spans = {s.name: s for s in EXPORTER.get_finished_spans()}
    search, keyword = spans["brain.search"], spans["brain.retrieve.keyword"]
    assert keyword.parent.span_id == search.context.span_id
    assert search.attributes["campusai.search.mode"] == "keyword"
    assert search.attributes["campusai.search.hits"] == len(res.json()["hits"])
    assert "zebracode" not in str(dict(search.attributes))        # the query is not recorded
    assert sample("campusai_brain_searches_total", mode="keyword", tenant=tenant) == before + 1
