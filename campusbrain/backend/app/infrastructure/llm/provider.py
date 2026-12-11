"""Answer generation through the shared provider library (M-28).

CampusBrain's own Gemini and OpenRouter clients are gone. Generation now runs
on campusai_llm, the same adapters CampusAgent uses, which adds:

  - retry by error class (429/5xx/timeouts; never a bad key or bad request),
    honouring the provider's Retry-After up to a cap;
  - a circuit breaker per model and key, so a provider that keeps failing is
    refused in milliseconds instead of holding a request for the full timeout;
  - an optional fallback model (LLM_FALLBACK_*), tried only before the first
    token of a streamed answer;
  - usage and cost per model, shown on /metrics.

rag_service still sees the small LLMProvider protocol in base.py
(generate / generate_stream on a prompt string), so nothing above this file
changed. Embeddings are not part of this: they stay in
app/infrastructure/embeddings with app/infrastructure/retry.py.
"""

from __future__ import annotations

from collections.abc import Iterator
from functools import lru_cache
from typing import Any

from campusai_llm.base import Completion, Message, Usage
from campusai_llm.catalogue import build_provider, price_for
from campusai_llm.cost import CostMeter
from campusai_llm.resilience import BreakerRegistry, FallbackProvider, ResilientProvider, RetryPolicy, breaker_key

from app.core.config import settings
from app.infrastructure.llm.base import GenerationResult, LLMProvider, StreamChunk
from app.infrastructure.usage import TokenUsage

# Process-wide: circuits per model and key, and usage per model.
BREAKERS = BreakerRegistry()
METER = CostMeter()


def _usage(usage: Usage | None) -> TokenUsage | None:
    """None, not zeros, when the provider reported nothing: absence means
    "the response didn't say", never "no tokens were spent"."""
    if usage is None or (usage.prompt_tokens == 0 and usage.completion_tokens == 0):
        return None
    return TokenUsage(prompt_tokens=usage.prompt_tokens, completion_tokens=usage.completion_tokens,
                      total_tokens=usage.prompt_tokens + usage.completion_tokens)


def _text(completion: Completion) -> str:
    """The answer text. For Gemini, the text parts joined with nothing in
    between (they are pieces of one answer), skipping thought parts."""
    raw: dict[str, Any] = completion.raw or {}
    candidates = raw.get("candidates")
    if candidates:
        parts = (candidates[0].get("content") or {}).get("parts") or []
        return "".join(p["text"] for p in parts if "text" in p and not p.get("thought"))
    return completion.text or ""


class SharedLLM:
    """CampusBrain's LLMProvider protocol on top of a campusai_llm provider."""

    def __init__(self, llm: ResilientProvider | FallbackProvider) -> None:
        self.llm = llm

    def generate(self, prompt: str) -> GenerationResult:
        completion = self.llm.complete([Message(role="user", content=prompt)],
                                       temperature=settings.llm_temperature)
        text = _text(completion)
        if not text:
            # A safety block or a token-limit stop: name the reason instead of
            # returning an empty answer.
            raise RuntimeError(f"{self.llm.name} returned no text (finishReason={completion.finish_reason})")
        return GenerationResult(text=text, usage=_usage(completion.usage))

    def generate_stream(self, prompt: str) -> Iterator[StreamChunk]:
        for chunk in self.llm.stream([Message(role="user", content=prompt)], temperature=settings.llm_temperature):
            usage = _usage(chunk.usage)
            if chunk.text or usage is not None:
                yield StreamChunk(text=chunk.text, usage=usage)


def _resilient(name: str, api_key: str, model: str) -> ResilientProvider:
    adapter = build_provider(name, api_key=api_key, model=model or None,
                             timeout=settings.llm_timeout_seconds,
                             max_output_tokens=settings.llm_max_output_tokens)
    BREAKERS.configure(settings.llm_breaker_failures, settings.llm_breaker_reset_seconds)
    return ResilientProvider(
        adapter,
        retry=RetryPolicy(max_attempts=settings.llm_retry_attempts, max_delay=settings.llm_retry_max_delay_seconds),
        breaker=BREAKERS.get(breaker_key(name, adapter.model, api_key=api_key)),
        meter=METER, price=price_for(name, adapter.model),
    )


def _fallback_config() -> tuple[str, str, str] | None:
    name = settings.llm_fallback_provider
    if not name:
        return None
    key = settings.llm_fallback_api_key
    model = settings.llm_fallback_model
    # The OpenRouter settings existing deploys already carry.
    if name == "openrouter":
        key = key or settings.openrouter_api_key
        model = model or settings.llm_model
    return name, key, model


@lru_cache(maxsize=4)
def _build(primary: tuple[str, str, str], fallback: tuple[str, str, str] | None,
           tuning: tuple) -> ResilientProvider | FallbackProvider:
    first = _resilient(*primary)
    return first if fallback is None else FallbackProvider([first, _resilient(*fallback)])


def get_llm_provider() -> LLMProvider:
    """The configured generation chain. Built once per configuration (an
    adapter keeps its HTTP connection pool), so a changed setting takes
    effect on the next call."""
    tuning = (settings.llm_temperature, settings.llm_max_output_tokens, settings.llm_timeout_seconds,
              settings.llm_retry_attempts, settings.llm_retry_max_delay_seconds)
    primary = ("gemini", settings.gemini_api_key, settings.gemini_llm_model)
    return SharedLLM(_build(primary, _fallback_config(), tuning))


def llm_report() -> dict:
    """For /metrics (admin only): usage and cost per model, and the state of
    the configured models' circuits. Never keys."""
    models = [("gemini", settings.gemini_api_key, settings.gemini_llm_model)]
    if (fb := _fallback_config()) is not None:
        models.append(fb)
    circuits = []
    for name, key, model in models:
        breaker = BREAKERS.peek(breaker_key(name, model, api_key=key)) if model else None
        circuits.append({"provider": name, "model": model, "circuit": breaker.state.value if breaker else "closed"})
    return {"usage": METER.snapshot(), "circuits": circuits}
