"""M-32: an operator-run local model server (Ollama) as the hosted model or
its fallback, and the private-network allowance that stays operator-only."""

from __future__ import annotations

import pytest
from campusai_llm.openai_compatible import OpenAICompatibleProvider
from campusai_llm.resilience import breaker_key

from app.core.config import get_settings
from app.llm import manager
from app.llm.manager import ByokConfig, Mode, NoProviderAvailable, RunContext, breaker_report, resolve

COMPOSE_OLLAMA = "http://10.89.0.7:11434/v1"      # a compose service: private, not loopback


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    s = get_settings()
    for k, v in {"hosted_provider": "gemini", "hosted_model": "gemini-3.1-flash-lite",
                 "hosted_api_key": "hosted-primary", "hosted_base_url": "",
                 "hosted_fallback_provider": "", "hosted_fallback_model": "",
                 "hosted_fallback_api_key": "", "hosted_fallback_base_url": "",
                 "hosted_allow_private": False, "byok_allow_loopback": False,
                 "llm_breaker_failures": 2}.items():
        monkeypatch.setattr(s, k, v)
    manager.BREAKERS.clear()
    yield
    manager.BREAKERS.clear()


def test_ollama_needs_no_key_as_the_hosted_model(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "hosted_provider", "ollama")
    monkeypatch.setattr(s, "hosted_model", "qwen2.5:3b")
    monkeypatch.setattr(s, "hosted_api_key", "")
    monkeypatch.setattr(s, "hosted_base_url", COMPOSE_OLLAMA)
    monkeypatch.setattr(s, "hosted_allow_private", True)
    r = resolve(RunContext(mode=Mode.TRIAL, identity="a"))
    assert r.provider_name == "ollama" and r.model == "qwen2.5:3b"
    inner = r.provider.inner
    assert isinstance(inner, OpenAICompatibleProvider) and inner.base_url == COMPOSE_OLLAMA
    assert r.budget.price is None                   # unknown, never "free"


def test_a_private_url_is_refused_unless_the_operator_allows_it(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "hosted_provider", "ollama")
    monkeypatch.setattr(s, "hosted_api_key", "")
    monkeypatch.setattr(s, "hosted_base_url", COMPOSE_OLLAMA)
    with pytest.raises(NoProviderAvailable) as e:
        resolve(RunContext(mode=Mode.TRIAL, identity="a"))
    assert e.value.reason == "unsafe_base_url"


def test_metadata_address_stays_refused_even_when_allowed(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "hosted_provider", "ollama")
    monkeypatch.setattr(s, "hosted_api_key", "")
    monkeypatch.setattr(s, "hosted_base_url", "http://169.254.169.254/v1")
    monkeypatch.setattr(s, "hosted_allow_private", True)
    with pytest.raises(NoProviderAvailable) as e:
        resolve(RunContext(mode=Mode.TRIAL, identity="a"))
    assert e.value.reason == "unsafe_base_url"


def test_byok_never_gets_the_private_network(monkeypatch):
    monkeypatch.setattr(get_settings(), "hosted_allow_private", True)
    with pytest.raises(NoProviderAvailable) as e:
        resolve(RunContext(mode=Mode.BYOK, byok=ByokConfig(provider="ollama", base_url=COMPOSE_OLLAMA)))
    assert e.value.reason == "unsafe_base_url"


def test_local_fallback_takes_new_runs_while_the_primary_circuit_is_open(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "hosted_fallback_provider", "ollama")
    monkeypatch.setattr(s, "hosted_fallback_model", "qwen2.5:3b")
    monkeypatch.setattr(s, "hosted_fallback_base_url", COMPOSE_OLLAMA)
    monkeypatch.setattr(s, "hosted_allow_private", True)
    assert resolve(RunContext(mode=Mode.TRIAL)).provider_name == "gemini"
    breaker = manager.BREAKERS.get(breaker_key("gemini", "gemini-3.1-flash-lite", api_key="hosted-primary"))
    for _ in range(2):
        breaker.record_failure()
    r = resolve(RunContext(mode=Mode.TRIAL))
    assert r.provider_name == "ollama" and r.label.endswith("(fallback)")
    assert [c["provider"] for c in breaker_report()] == ["gemini", "ollama"]
