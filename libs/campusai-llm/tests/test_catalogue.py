"""The catalogue and build_provider, without any service settings."""

from __future__ import annotations

from decimal import Decimal

import pytest

from campusai_llm.anthropic import AnthropicProvider
from campusai_llm.catalogue import (
    ProviderConfigError,
    build_provider,
    catalogue,
    price_for,
    provider_entry,
    supports_tools,
)
from campusai_llm.gemini import GeminiProvider
from campusai_llm.openai_compatible import OpenAICompatibleProvider


def test_every_entry_names_an_adapter_and_tool_support():
    for name, entry in catalogue().items():
        assert entry["adapter"] in ("gemini", "openai_compatible", "anthropic"), name
        for model in entry.get("models", []):
            assert "supports_tools" in model, (name, model["id"])


def test_unknown_provider_has_a_reason():
    with pytest.raises(ProviderConfigError) as e:
        provider_entry("nope")
    assert e.value.reason == "unknown_provider"


def test_build_each_adapter_with_explicit_settings():
    g = build_provider("gemini", api_key="k", timeout=5, max_output_tokens=77)
    assert isinstance(g, GeminiProvider) and g.timeout == 5 and g.max_output_tokens == 77
    assert g.model == provider_entry("gemini")["default_model"]
    assert isinstance(build_provider("openrouter", api_key="k"), OpenAICompatibleProvider)
    assert isinstance(build_provider("anthropic", api_key="k"), AnthropicProvider)


def test_missing_key_and_unsafe_url_are_config_errors():
    with pytest.raises(ProviderConfigError) as e:
        build_provider("gemini")
    assert e.value.reason == "missing_key"
    custom = next(n for n, e in catalogue().items() if e.get("allows_custom_base_url"))
    with pytest.raises(ProviderConfigError) as e:
        build_provider(custom, api_key="k", model="x", base_url="http://169.254.169.254/v1")
    assert e.value.reason == "unsafe_base_url"


def test_prices_are_decimal_or_unknown():
    assert price_for("nope", "x") is None
    assert price_for("gemini", "not-a-model") is None
    for name, entry in catalogue().items():
        for model in entry.get("models", []):
            price = price_for(name, model["id"])
            if model.get("pricing"):
                assert price is not None and isinstance(price.input_per_mtok, Decimal)
            else:
                assert price is None


def test_supports_tools_none_for_custom_models():
    assert supports_tools("gemini", "some-custom-id") is None
