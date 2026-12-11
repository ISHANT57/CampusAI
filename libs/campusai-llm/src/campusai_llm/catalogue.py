"""Providers as data (catalogue.json) and building an adapter from an entry.

The adapter is chosen by the entry's `adapter` field, not by an if-chain over
vendor names: adding Together or Fireworks is a catalogue edit. A genuinely
different wire protocol still needs a new adapter.

Application policy (whose key pays, trial limits, which tools a run may use)
does NOT live here. That belongs to the service using the library.
"""

from __future__ import annotations

import json
import pathlib
from decimal import Decimal
from functools import lru_cache

from campusai_llm.anthropic import AnthropicProvider
from campusai_llm.base import LLMProvider
from campusai_llm.cost import Price
from campusai_llm.gemini import GeminiProvider
from campusai_llm.openai_compatible import OpenAICompatibleProvider
from campusai_llm.url_guard import UnsafeProviderURL, validate_provider_url

CATALOGUE_PATH = pathlib.Path(__file__).with_name("catalogue.json")


class ProviderConfigError(Exception):
    """A provider cannot be built from this configuration. `reason` is a
    stable code a UI can branch on (unknown_provider, missing_key, ...)."""

    def __init__(self, message: str, *, reason: str):
        super().__init__(message)
        self.reason = reason


@lru_cache
def catalogue() -> dict:
    return json.loads(CATALOGUE_PATH.read_text(encoding="utf-8"))["providers"]


def provider_entry(name: str) -> dict:
    entry = catalogue().get(name)
    if entry is None:
        raise ProviderConfigError(
            f"Unknown provider {name!r}. Known: {', '.join(sorted(catalogue()))}.",
            reason="unknown_provider",
        )
    return entry


def supports_tools(provider: str, model: str) -> bool | None:
    """None means the model is not in the catalogue: a custom id, which must
    be verified by a live connection test rather than assumed (M0/E2: models
    that accept `tools` and silently ignore them)."""
    for entry in provider_entry(provider).get("models", []):
        if entry["id"] == model:
            return bool(entry.get("supports_tools"))
    return None


def price_for(provider: str, model: str) -> Price | None:
    """The model's price from catalogue.json, or None when it has none.

    A model entry may carry
        "pricing": {"input_per_mtok": 0.10, "output_per_mtok": 0.40,
                    "source": "<vendor pricing page>", "checked": "YYYY-MM-DD"}
    copied from the vendor's own pricing page. Entries without it are priced
    as UNKNOWN, never as free.
    """
    try:
        models = provider_entry(provider).get("models", [])
    except ProviderConfigError:
        return None
    for entry in models:
        if entry["id"] == model and entry.get("pricing"):
            p = entry["pricing"]
            return Price(Decimal(str(p["input_per_mtok"])), Decimal(str(p["output_per_mtok"])))
    return None


def build_provider(
    name: str,
    *,
    api_key: str = "",
    model: str | None = None,
    base_url: str | None = None,
    timeout: float = 90.0,
    max_output_tokens: int = 1024,
    allow_loopback: bool = False,
    allow_private: bool = False,
) -> LLMProvider:
    """A working adapter for catalogue entry `name`.

    `allow_loopback` is the caller's policy decision (local Ollama in
    development); `allow_private` (M-32) extends it to the deployment's own
    private network, for an operator-configured model server. Both only take
    effect for entries that declare `requires_loopback` (local servers), and
    a caller must never set either from user input.
    """
    entry = provider_entry(name)

    resolved_model = model or entry.get("default_model")
    if not resolved_model:
        raise ProviderConfigError(f"No model specified for {name}.", reason="no_model")

    resolved_base = base_url or entry.get("base_url")
    if not resolved_base:
        raise ProviderConfigError(f"No base URL for {name}.", reason="no_base_url")

    # SSRF guard. A custom base URL means a server-side request to a URL the
    # user chose: see url_guard for why that is the sharpest risk here.
    local = bool(entry.get("requires_loopback", False))
    loopback = local and allow_loopback
    private = local and allow_private
    if base_url or entry.get("allows_custom_base_url"):
        try:
            validate_provider_url(resolved_base, allow_loopback=loopback, allow_private=private)
        except UnsafeProviderURL as e:
            raise ProviderConfigError(str(e), reason="unsafe_base_url") from e

    if entry.get("requires_key") and not api_key:
        raise ProviderConfigError(f"{entry['label']} requires an API key.", reason="missing_key")

    adapter = entry["adapter"]
    if adapter == "gemini":
        return GeminiProvider(api_key=api_key, model=resolved_model, timeout=timeout,
                              max_output_tokens=max_output_tokens)
    if adapter == "openai_compatible":
        return OpenAICompatibleProvider(
            name=name, base_url=resolved_base, model=resolved_model, api_key=api_key,
            auth=entry.get("auth", "bearer"), timeout=timeout,
            max_output_tokens=max_output_tokens, allow_loopback=loopback, allow_private=private,
        )
    if adapter == "anthropic":
        return AnthropicProvider(api_key=api_key, model=resolved_model, timeout=timeout,
                                 max_output_tokens=max_output_tokens)
    # Failing loudly beats routing a vendor through an incompatible format.
    raise ProviderConfigError(f"Adapter {adapter!r} is not implemented yet.", reason="no_adapter")
