"""M-28: answer generation through campusai_llm.

No network: the Gemini and OpenRouter adapters get an httpx MockTransport.
Replaces test_gemini_provider.py and test_gemini_streaming.py; the SSE
parsing itself is tested in libs/campusai-llm/tests/test_streaming.py.
"""

import json

import httpx
import pytest
from campusai_llm.base import LLMPermanentError
from campusai_llm.resilience import CircuitOpen, FallbackProvider, ResilientProvider

from app.core.config import settings
from app.infrastructure.llm import provider as llm
from app.infrastructure.usage import TokenUsage


@pytest.fixture(autouse=True)
def _config(monkeypatch):
    monkeypatch.setattr(settings, "gemini_api_key", "test-gemini")
    monkeypatch.setattr(settings, "gemini_llm_model", "gemini-test")
    monkeypatch.setattr(settings, "llm_fallback_provider", "")
    monkeypatch.setattr(settings, "llm_retry_attempts", 2)
    monkeypatch.setattr(settings, "llm_breaker_failures", 2)
    llm._build.cache_clear()
    llm.BREAKERS.clear()
    llm.METER.reset()
    yield
    llm._build.cache_clear()
    llm.BREAKERS.clear()
    llm.METER.reset()


def _route(chain, handler):
    """Send every adapter in the chain to `handler`, and make retries instant."""
    resilient = chain.providers if isinstance(chain, FallbackProvider) else [chain]
    for r in resilient:
        r.inner._client = httpx.Client(transport=httpx.MockTransport(handler))
        r.retry.sleep = lambda s: None
    return chain


def _sse(*payloads) -> bytes:
    return "".join(f"data: {json.dumps(p)}\n\n" for p in payloads).encode()


def _gemini_answer(*parts, usage=True):
    body = {"candidates": [{"content": {"parts": list(parts)}, "finishReason": "STOP"}]}
    if usage:
        body["usageMetadata"] = {"promptTokenCount": 10, "candidatesTokenCount": 4, "totalTokenCount": 14}
    return body


def test_generate_keeps_the_old_request_and_answer_shape():
    seen = {}

    def handler(request):
        seen["url"], seen["body"] = str(request.url), json.loads(request.content)
        seen["key"] = request.headers["x-goog-api-key"]
        return httpx.Response(200, json=_gemini_answer({"text": "Fees are "}, {"text": "50000 [1]."},
                                                       {"functionCall": {"name": "x"}}))

    provider = llm.get_llm_provider()
    _route(provider.llm, handler)
    result = provider.generate("What are the fees?")
    assert result.text == "Fees are 50000 [1]."              # parts joined with nothing between
    assert result.usage == TokenUsage(prompt_tokens=10, completion_tokens=4, total_tokens=14)
    assert "models/gemini-test:generateContent" in seen["url"] and seen["key"] == "test-gemini"
    # Same as the old client: Gemini's default temperature, no output cap.
    assert seen["body"]["generationConfig"] == {"temperature": 1.0}
    assert seen["body"]["contents"] == [{"role": "user", "parts": [{"text": "What are the fees?"}]}]


def test_usage_is_none_not_zero_when_absent():
    provider = llm.get_llm_provider()
    _route(provider.llm, lambda r: httpx.Response(200, json=_gemini_answer({"text": "ok"}, usage=False)))
    assert provider.generate("q").usage is None


def test_empty_candidate_names_the_finish_reason():
    provider = llm.get_llm_provider()
    _route(provider.llm, lambda r: httpx.Response(200, json={"candidates": [{"finishReason": "SAFETY"}]}))
    with pytest.raises(RuntimeError, match="finishReason=SAFETY"):
        provider.generate("q")


def test_transient_errors_are_retried_and_metered():
    replies = [httpx.Response(503, json={"error": {"message": "overloaded"}}),
               httpx.Response(200, json=_gemini_answer({"text": "ok"}))]
    provider = llm.get_llm_provider()
    _route(provider.llm, lambda r: replies.pop(0))
    assert provider.generate("q").text == "ok"
    [line] = llm.METER.snapshot()
    assert (line["provider"], line["calls"], line["failures"]) == ("gemini", 2, 1)


def test_bad_key_is_not_retried():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(400, json={"error": {"message": "API key not valid. Please pass a valid API key."}})

    provider = llm.get_llm_provider()
    _route(provider.llm, handler)
    with pytest.raises(LLMPermanentError):
        provider.generate("q")
    assert len(calls) == 1


def test_stream_yields_text_then_a_usage_sentinel():
    provider = llm.get_llm_provider()
    _route(provider.llm, lambda r: httpx.Response(200, content=_sse(
        {"candidates": [{"content": {"parts": [{"text": "Fees "}]}}]},
        {"candidates": [{"content": {"parts": [{"text": "are 50000."}]}, "finishReason": "STOP"}],
         "usageMetadata": {"promptTokenCount": 8, "candidatesTokenCount": 3}},
    )))
    chunks = list(provider.generate_stream("q"))
    assert [c.text for c in chunks] == ["Fees ", "are 50000.", ""]
    assert chunks[-1].usage == TokenUsage(prompt_tokens=8, completion_tokens=3, total_tokens=11)


def test_open_circuit_fails_fast():
    provider = llm.get_llm_provider()
    _route(provider.llm, lambda r: httpx.Response(503, json={"error": {"message": "down"}}))
    with pytest.raises(Exception):
        provider.generate("q")                              # 2 tries, both 503: circuit opens
    with pytest.raises(CircuitOpen):
        provider.generate("q")
    report = llm.llm_report()
    assert report["circuits"] == [{"provider": "gemini", "model": "gemini-test", "circuit": "open"}]


def test_openrouter_fallback_uses_the_existing_settings(monkeypatch):
    monkeypatch.setattr(settings, "llm_fallback_provider", "openrouter")
    monkeypatch.setattr(settings, "openrouter_api_key", "test-openrouter")
    monkeypatch.setattr(settings, "llm_model", "openai/gpt-oss-20b:free")
    provider = llm.get_llm_provider()
    assert isinstance(provider.llm, FallbackProvider)
    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        if request.url.host == "generativelanguage.googleapis.com":
            return httpx.Response(503, json={"error": {"message": "down"}})
        assert request.headers["authorization"] == "Bearer test-openrouter"
        body = json.loads(request.content)
        assert body["model"] == "openai/gpt-oss-20b:free"
        return httpx.Response(200, json={"choices": [{"message": {"content": "from openrouter"}}],
                                         "usage": {"prompt_tokens": 5, "completion_tokens": 2}})

    _route(provider.llm, handler)
    assert provider.generate("q").text == "from openrouter"
    assert hosts.count("generativelanguage.googleapis.com") == 2 and hosts[-1] == "openrouter.ai"


def test_settings_changes_rebuild_the_chain(monkeypatch):
    first = llm.get_llm_provider().llm
    assert llm.get_llm_provider().llm is first                # reused: keeps its connection pool
    monkeypatch.setattr(settings, "gemini_llm_model", "gemini-other")
    second = llm.get_llm_provider().llm
    assert second is not first and isinstance(second, ResilientProvider) and second.model == "gemini-other"


def test_metrics_include_llm_usage_for_an_admin_key(monkeypatch):
    from app.main import metrics_endpoint

    llm.METER.record("gemini", "gemini-test", ok=True)
    body = metrics_endpoint(None)
    assert body["llm"]["usage"][0]["provider"] == "gemini"
    assert "test-gemini" not in json.dumps(body)
