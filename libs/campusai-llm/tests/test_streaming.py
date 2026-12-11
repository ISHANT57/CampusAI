"""Streaming (M-28): the adapters' SSE parsing and the wrappers' rules."""

from __future__ import annotations

import json
import random

import httpx
import pytest

from campusai_llm.base import LLMPermanentError, LLMTransientError, Message, StreamChunk, Usage, iter_sse_data
from campusai_llm.cost import CostMeter
from campusai_llm.gemini import GeminiProvider
from campusai_llm.openai_compatible import OpenAICompatibleProvider
from campusai_llm.resilience import CircuitBreaker, CircuitOpen, FallbackProvider, ResilientProvider, RetryPolicy

MSGS = [Message(role="user", content="hi")]


def _sse(*payloads) -> bytes:
    return "".join(f"data: {p if isinstance(p, str) else json.dumps(p)}\n\n" for p in payloads).encode()


def _gemini(handler) -> GeminiProvider:
    p = GeminiProvider(api_key="k", model="gemini-x", max_output_tokens=None)
    p._client = httpx.Client(transport=httpx.MockTransport(handler))
    return p


def _openai(handler) -> OpenAICompatibleProvider:
    p = OpenAICompatibleProvider(name="openrouter", base_url="https://openrouter.ai/api/v1", model="m", api_key="k")
    p._client = httpx.Client(transport=httpx.MockTransport(handler))
    return p


# --- SSE parsing ------------------------------------------------------------------

def test_iter_sse_data_skips_noise_and_done():
    lines = ["", ": keep-alive", 'data: {"a": 1}', "event: x", "data: [DONE]", 'data:{"b":2}']
    assert list(iter_sse_data(lines, provider="p", model="m")) == [{"a": 1}, {"b": 2}]
    with pytest.raises(LLMTransientError):
        list(iter_sse_data(["data: {not json"], provider="p", model="m"))


# --- Gemini -------------------------------------------------------------------------

def test_gemini_stream_yields_text_then_usage_and_sends_the_right_request():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"], seen["body"] = str(request.url), json.loads(request.content)
        return httpx.Response(200, content=_sse(
            {"candidates": [{"content": {"parts": [{"text": "Hel"}]}}]},
            {"candidates": [{"content": {"parts": [{"text": "thinking", "thought": True}, {"text": "lo"}]}}]},
            {"candidates": [{"finishReason": "STOP"}],
             "usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 2}},
        ))

    chunks = list(_gemini(handler).stream(MSGS, temperature=1.0))
    assert [c.text for c in chunks] == ["Hel", "lo", ""]
    assert chunks[-1].usage == Usage(prompt_tokens=7, completion_tokens=2)
    assert ":streamGenerateContent" in seen["url"] and "alt=sse" in seen["url"]
    assert seen["body"]["generationConfig"] == {"temperature": 1.0}      # no output cap when None


def test_gemini_stream_errors_are_classified():
    assert_raises = [(429, LLMTransientError), (503, LLMTransientError), (400, LLMPermanentError)]
    for status, err in assert_raises:
        p = _gemini(lambda r, s=status: httpx.Response(s, json={"error": {"message": "x"}}))
        with pytest.raises(err):
            list(p.stream(MSGS))
    empty = _gemini(lambda r: httpx.Response(200, content=_sse({"candidates": [{"finishReason": "SAFETY"}]})))
    with pytest.raises(LLMPermanentError, match="no text"):
        list(empty.stream(MSGS))


# --- OpenAI-compatible --------------------------------------------------------------

def test_openai_stream_reads_deltas_and_final_usage():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, content=_sse(
            {"choices": [{"delta": {"role": "assistant"}}]},
            {"choices": [{"delta": {"content": "Hi"}}]},
            {"choices": [{"delta": {"content": " there"}}]},
            {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 2}},
            "[DONE]",
        ))

    chunks = list(_openai(handler).stream(MSGS))
    assert "".join(c.text for c in chunks) == "Hi there"
    assert chunks[-1].usage == Usage(prompt_tokens=5, completion_tokens=2)
    assert seen["body"]["stream"] is True and seen["body"]["stream_options"] == {"include_usage": True}


def test_openai_mid_stream_error_event_is_raised():
    p = _openai(lambda r: httpx.Response(200, content=_sse({"choices": [{"delta": {"content": "a"}}]},
                                                           {"error": {"message": "upstream died"}})))
    with pytest.raises(LLMTransientError, match="upstream died"):
        list(p.stream(MSGS))


# --- wrappers -----------------------------------------------------------------------

class Streamer:
    """Each call plays the next script: a list of chunks and/or one exception."""

    def __init__(self, *scripts, name="s", model="m"):
        self.scripts, self.name, self.model, self.calls = list(scripts), name, model, 0

    def complete(self, *a, **k):  # pragma: no cover - not used
        raise NotImplementedError

    def stream(self, messages, temperature=0.0):
        self.calls += 1
        script = self.scripts.pop(0) if len(self.scripts) > 1 else self.scripts[0]
        for item in script:
            if isinstance(item, Exception):
                raise item
            yield item


def _policy():
    return RetryPolicy(max_attempts=3, sleep=lambda s: None, rng=random.Random(0))


def test_stream_retries_only_before_the_first_chunk():
    inner = Streamer([LLMTransientError("503")], [StreamChunk(text="ok"), StreamChunk(usage=Usage(prompt_tokens=3))])
    meter = CostMeter()
    p = ResilientProvider(inner, retry=_policy(), meter=meter)
    assert "".join(c.text for c in p.stream(MSGS)) == "ok"
    assert inner.calls == 2
    [line] = meter.snapshot()
    assert line["calls"] == 2 and line["failures"] == 1 and line["prompt_tokens"] == 3

    broken_midway = Streamer([StreamChunk(text="half"), LLMTransientError("dropped")])
    got = []
    with pytest.raises(LLMTransientError, match="dropped"):
        for c in ResilientProvider(broken_midway, retry=_policy()).stream(MSGS):
            got.append(c.text)
    assert got == ["half"] and broken_midway.calls == 1       # never resent


def test_stream_respects_the_breaker():
    b = CircuitBreaker(failure_threshold=1)
    p = ResilientProvider(Streamer([LLMTransientError("503")]), breaker=b)
    with pytest.raises(LLMTransientError):
        list(p.stream(MSGS))
    with pytest.raises(CircuitOpen):
        list(p.stream(MSGS))


def test_stream_fallback_before_first_chunk_only():
    a = Streamer([LLMTransientError("down")], name="a")
    b = Streamer([StreamChunk(text="from b")], name="b")
    fb = FallbackProvider([a, b])
    assert [c.text for c in fb.stream(MSGS)] == ["from b"]
    assert fb.name == "b" and len(fb.failovers) == 1

    a2 = Streamer([StreamChunk(text="partial"), LLMTransientError("died")], name="a")
    b2 = Streamer([StreamChunk(text="never")], name="b")
    with pytest.raises(LLMTransientError):
        list(FallbackProvider([a2, b2]).stream(MSGS))
    assert b2.calls == 0


def test_wrapping_a_provider_that_cannot_stream_is_a_type_error():
    class NoStream:
        name, model = "x", "y"

    with pytest.raises(TypeError):
        list(ResilientProvider(NoStream()).stream(MSGS))      # type: ignore[arg-type]
