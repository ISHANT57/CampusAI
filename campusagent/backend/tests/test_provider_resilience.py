"""M-27: how the agent uses campusai_llm's retry, circuit breaker and fallback."""

from __future__ import annotations

import pytest
from campusai_llm.base import Completion, LLMPermanentError, LLMTransientError, Message, Usage
from campusai_llm.gemini import GeminiProvider
from campusai_llm.resilience import CircuitOpen, ResilientProvider

from app.core.config import get_settings
from app.llm import manager
from app.llm.manager import ByokConfig, Mode, RunContext, breaker_report, resolve


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "hosted_provider", "gemini")
    monkeypatch.setattr(s, "hosted_model", "gemini-3.1-flash-lite")
    monkeypatch.setattr(s, "hosted_api_key", "hosted-primary")
    monkeypatch.setattr(s, "hosted_fallback_provider", "")
    monkeypatch.setattr(s, "hosted_fallback_model", "")
    monkeypatch.setattr(s, "hosted_fallback_api_key", "")
    monkeypatch.setattr(s, "llm_breaker_failures", 2)
    monkeypatch.setattr(s, "llm_retry_attempts", 2)
    manager.BREAKERS.clear()
    manager.METER.reset()
    yield
    manager.BREAKERS.clear()
    manager.METER.reset()


def _trip(name: str, model: str, key: str) -> None:
    from campusai_llm.resilience import breaker_key

    breaker = manager.BREAKERS.get(breaker_key(name, model, api_key=key))
    for _ in range(get_settings().llm_breaker_failures):
        breaker.record_failure()


def _with_fallback(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "hosted_fallback_provider", "openrouter")
    monkeypatch.setattr(s, "hosted_fallback_model", "openai/gpt-oss-20b:free")
    monkeypatch.setattr(s, "hosted_fallback_api_key", "hosted-fallback")


def test_runs_get_a_resilient_provider_with_the_settings():
    r = resolve(RunContext(mode=Mode.TRIAL, identity="a"))
    assert isinstance(r.provider, ResilientProvider)
    assert isinstance(r.provider.inner, GeminiProvider)
    assert r.provider.retry.max_attempts == 2
    assert r.provider.price == r.budget.price
    assert r.provider.name == "gemini" and r.provider.model == "gemini-3.1-flash-lite"


def test_trial_starts_on_the_fallback_while_the_primary_circuit_is_open(monkeypatch):
    _with_fallback(monkeypatch)
    assert resolve(RunContext(mode=Mode.TRIAL)).provider_name == "gemini"

    _trip("gemini", "gemini-3.1-flash-lite", "hosted-primary")
    r = resolve(RunContext(mode=Mode.TRIAL))
    assert r.provider_name == "openrouter" and r.model == "openai/gpt-oss-20b:free"
    assert r.label.endswith("(fallback)")
    assert breaker_report()[0]["circuit"] == "open"


def test_no_fallback_configured_means_the_primary_even_when_open():
    _trip("gemini", "gemini-3.1-flash-lite", "hosted-primary")
    r = resolve(RunContext(mode=Mode.TRIAL))
    assert r.provider_name == "gemini"
    with pytest.raises(CircuitOpen):
        r.provider.complete([Message(role="user", content="hi")])


def test_byok_never_falls_back_and_has_its_own_circuit(monkeypatch):
    """Rule 2 still holds, and an open hosted circuit does not touch BYOK."""
    _with_fallback(monkeypatch)
    _trip("gemini", "gemini-3.1-flash-lite", "hosted-primary")
    r = resolve(RunContext(mode=Mode.BYOK, byok=ByokConfig(provider="gemini", api_key="their-key",
                                                           model="gemini-3.1-flash-lite")))
    assert r.mode is Mode.BYOK and r.provider_name == "gemini"
    assert r.provider.breaker is not None and not r.provider.breaker.is_open()


def test_one_users_failing_key_does_not_open_another_users_circuit():
    def byok(key):
        return resolve(RunContext(mode=Mode.BYOK, byok=ByokConfig(provider="groq", api_key=key)))

    alice, bob = byok("alice"), byok("bob")
    for _ in range(get_settings().llm_breaker_failures):
        alice.provider.breaker.record_failure()
    assert alice.provider.breaker.is_open()
    assert not bob.provider.breaker.is_open()


def test_retry_then_meter(monkeypatch):
    """A 503 then an answer: one call to the loop, two requests, metered."""
    r = resolve(RunContext(mode=Mode.TRIAL))
    script = [LLMTransientError("503", provider="gemini"),
              Completion(text="ok", usage=Usage(prompt_tokens=10, completion_tokens=5))]

    def complete(messages, tools=None, temperature=0.0):
        item = script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(r.provider.inner, "complete", complete)
    monkeypatch.setattr(r.provider.retry, "sleep", lambda s: None)
    assert r.provider.complete([Message(role="user", content="hi")]).text == "ok"
    assert r.provider.attempts == 2
    [line] = manager.METER.snapshot()
    assert line["calls"] == 2 and line["failures"] == 1 and line["prompt_tokens"] == 10


def test_connection_test_gets_the_bare_adapter():
    """The provider test endpoint must show the real error at once."""
    assert isinstance(manager.build_provider("gemini", api_key="k"), GeminiProvider)


def test_bad_key_is_not_retried(monkeypatch):
    r = resolve(RunContext(mode=Mode.TRIAL))
    calls = []

    def complete(messages, tools=None, temperature=0.0):
        calls.append(1)
        raise LLMPermanentError("API key not valid", provider="gemini")

    monkeypatch.setattr(r.provider.inner, "complete", complete)
    with pytest.raises(LLMPermanentError):
        r.provider.complete([Message(role="user", content="hi")])
    assert len(calls) == 1


def test_health_deps_reports_hosted_circuits_only(monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    resolve(RunContext(mode=Mode.BYOK, byok=ByokConfig(provider="groq", api_key="secret-user-key")))
    _trip("gemini", "gemini-3.1-flash-lite", "hosted-primary")
    body = TestClient(app).get("/health/deps").json()
    assert body["checks"]["llm"] == {
        "status": "degraded",
        "models": [{"provider": "gemini", "model": "gemini-3.1-flash-lite", "circuit": "open"}],
    }
    assert "groq" not in str(body) and "secret" not in str(body)
