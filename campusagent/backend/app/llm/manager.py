"""Provider Manager — decides which LLM serves a run.

THE ONLY MODULE THAT TOUCHES HOSTED KEYS. That is not a convention, it is the
security boundary: rule 2 of PROVIDER_ARCHITECTURE.md says a BYOK failure must
never fall back to a hosted key, and a single gated code path is what makes
that auditable rather than hoped for.

Everything above this file — loop.py, selector.py, every tool — receives an
LLMProvider and cannot tell whose key paid for it. Same discipline as
knowledge.py being the only file that knows Project 1 exists.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from campusai_llm import catalogue as _lib
from campusai_llm.base import LLMProvider
from campusai_llm.cost import CostMeter
from campusai_llm.resilience import BreakerRegistry, ResilientProvider, RetryPolicy, breaker_key

from app.core.budget import Price, RunBudget
from app.core.config import get_settings

# Process-wide (M-27): one circuit per provider, model and credential, and the
# running totals of every model call this process made.
BREAKERS = BreakerRegistry()
METER = CostMeter()


class Mode(str, Enum):
    TRIAL = "trial"      # our key, strict limits, onboarding only
    BYOK = "byok"        # their key, their limits


class NoProviderAvailable(_lib.ProviderConfigError):
    """Typed so the UI can render the right screen. `reason` distinguishes
    'you are out of trial runs' (a conversion moment) from 'your key is
    invalid' (a fix-it moment) — two very different messages."""


@dataclass(frozen=True)
class ByokConfig:
    """A user's own provider. Never persisted to runs/steps/logs."""

    provider: str
    api_key: str = ""
    model: str | None = None
    base_url: str | None = None       # custom endpoints and Ollama only


@dataclass(frozen=True)
class RunContext:
    """Who is asking, and with what.

    `identity` is the signed browser token's hash, used for trial quota. It is
    deliberately not a user id: trial mode requires no signup.
    """

    mode: Mode = Mode.TRIAL
    identity: str | None = None
    byok: ByokConfig | None = None


@dataclass
class ResolvedProvider:
    provider: LLMProvider
    mode: Mode
    budget: RunBudget
    label: str                        # "Gemini · flash-lite" — UI and trace
    provider_name: str
    model: str
    # None = every registered tool. A trial run gets only TRIAL_TOOLS (M-03):
    # the hosted key pays for the run, so the hosted deployment decides which
    # paid or risky tools (web_search spends Tavily quota; web_read fetches
    # arbitrary URLs) an anonymous visitor may drive.
    allowed_tools: tuple[str, ...] | None = None


# --- catalogue (campusai_llm.catalogue; errors re-typed for the UI) ----------

def catalogue() -> dict:
    return _lib.catalogue()


def provider_entry(name: str) -> dict:
    try:
        return _lib.provider_entry(name)
    except _lib.ProviderConfigError as e:
        raise NoProviderAvailable(str(e), reason=e.reason) from e


def supports_tools(provider: str, model: str) -> bool | None:
    provider_entry(provider)
    return _lib.supports_tools(provider, model)


def price_for(provider: str, model: str) -> Price | None:
    """The model's price from catalogue.json, or None (unknown, never free)."""
    return _lib.price_for(provider, model)


# --- construction -----------------------------------------------------------

def build_provider(
    name: str,
    *,
    api_key: str = "",
    model: str | None = None,
    base_url: str | None = None,
    hosted: bool = False,
) -> LLMProvider:
    """The bare adapter for a catalogue entry, with this deployment's
    timeouts and loopback policy. No retries: the connection test uses this
    directly so a person sees the provider's real answer at once.

    `hosted` (M-32): the operator's own model configuration, never a user's.
    Only then may HOSTED_ALLOW_PRIVATE open the private network (a local
    model server as a compose service)."""
    settings = get_settings()
    private = hosted and settings.hosted_allow_private
    try:
        return _lib.build_provider(
            name, api_key=api_key, model=model, base_url=base_url or None,
            timeout=settings.llm_timeout, max_output_tokens=settings.llm_max_output_tokens,
            allow_loopback=settings.byok_allow_loopback or private, allow_private=private,
        )
    except _lib.ProviderConfigError as e:
        raise NoProviderAvailable(str(e), reason=e.reason) from e


def _breaker_for(name: str, model: str, *, api_key: str, base_url: str | None):
    settings = get_settings()
    BREAKERS.configure(settings.llm_breaker_failures, settings.llm_breaker_reset_seconds)
    return BREAKERS.get(breaker_key(name, model, base_url=base_url or "", api_key=api_key))


def resilient(provider: LLMProvider, name: str, model: str, *, api_key: str,
              base_url: str | None = None, price: Price | None = None) -> ResilientProvider:
    """What a run actually calls (M-27): retries transient errors with
    backoff, refuses fast while the provider's circuit is open, and meters
    usage. Circuits are per credential, so one person's broken key never
    blocks anyone else."""
    settings = get_settings()
    return ResilientProvider(
        provider,
        retry=RetryPolicy(max_attempts=settings.llm_retry_attempts,
                          max_delay=settings.llm_retry_max_delay_seconds),
        breaker=_breaker_for(name, model, api_key=api_key, base_url=base_url),
        meter=METER, price=price,
    )


def hosted_circuit_open(name: str, model: str, api_key: str, base_url: str = "") -> bool:
    breaker = BREAKERS.peek(breaker_key(name, model, base_url=base_url, api_key=api_key))
    return breaker is not None and breaker.is_open()


def breaker_report() -> list[dict]:
    """Circuit state of the hosted models only, for /health/deps. BYOK
    circuits are never listed: they belong to individual users."""
    settings = get_settings()
    report = []
    for name, model, key, base_url in _hosted_models(settings):
        breaker = BREAKERS.peek(breaker_key(name, model, base_url=base_url, api_key=key))
        report.append({"provider": name, "model": model,
                       "circuit": breaker.state.value if breaker else "closed"})
    return report


def _hosted_models(settings) -> list[tuple[str, str, str, str]]:
    """(provider, model, key, base_url) of the configured hosted models,
    primary first. A model whose catalogue entry needs a key and has none is
    left out; a local server (Ollama, M-32) needs none."""
    models = []
    for name, model, key, base_url in (
            (settings.hosted_provider, settings.hosted_model, settings.hosted_api_key, settings.hosted_base_url),
            (settings.hosted_fallback_provider, settings.hosted_fallback_model,
             settings.hosted_fallback_api_key, settings.hosted_fallback_base_url)):
        if not name:
            continue
        try:
            entry = _lib.provider_entry(name)
        except _lib.ProviderConfigError:
            continue
        if entry.get("requires_key") and not key:
            continue
        models.append((name, model or entry["default_model"], key, base_url))
    return models


# --- resolution -------------------------------------------------------------

def resolve(context: RunContext, quota_check=None) -> ResolvedProvider:
    """Decide which provider serves this run. Called ONCE per run.

    Not once per call: a run that switches provider mid-way produces a trace
    where half the steps came from a different model, which is unreadable when
    debugging and makes token accounting meaningless.

    `quota_check` is injected (returns None if allowed, or a reason string) so
    this module stays free of quota storage concerns and stays unit-testable
    without a database.
    """
    settings = get_settings()

    # --- 1. BYOK ------------------------------------------------------------
    if context.byok is not None:
        cfg = context.byok
        provider = build_provider(
            cfg.provider, api_key=cfg.api_key, model=cfg.model, base_url=cfg.base_url
        )
        entry = provider_entry(cfg.provider)
        model = cfg.model or entry["default_model"]
        budget = RunBudget.from_settings()
        budget.price = price_for(cfg.provider, model)
        return ResolvedProvider(
            provider=resilient(provider, cfg.provider, model, api_key=cfg.api_key,
                               base_url=cfg.base_url, price=budget.price),
            mode=Mode.BYOK,
            budget=budget,
            label=f"{entry['label']} · {model}",
            provider_name=cfg.provider,
            model=model,
        )
        # NOTE: there is deliberately no `except` here that falls through to
        # the hosted branch. If their key is broken the caller sees the real
        # error. Silently spending our quota on their misconfiguration is how
        # a free trial becomes a bill — and it is rule 2.

    # --- 2. Trial (hosted) --------------------------------------------------
    if context.mode is Mode.TRIAL:
        if quota_check is not None:
            denial = quota_check(context.identity)
            if denial:
                raise NoProviderAvailable(denial, reason="trial_exhausted")

        hosted = _hosted_models(settings)
        if not hosted:
            raise NoProviderAvailable(
                "The hosted trial is not configured on this deployment. "
                "Connect your own provider to continue.",
                reason="hosted_unconfigured",
            )

        # Primary, or the fallback when the primary's circuit is open (M-27).
        # Chosen once, here: the whole run uses the model it started on.
        name, model, key, base_url = hosted[0]
        fallback = ""
        if len(hosted) > 1 and hosted_circuit_open(name, model, key, base_url):
            name, model, key, base_url = hosted[1]
            fallback = " (fallback)"
        provider = build_provider(name, api_key=key, model=model or None, base_url=base_url, hosted=True)
        entry = provider_entry(name)
        model = model or entry["default_model"]
        price = _hosted_price(settings, model) if not fallback else price_for(name, model)
        return ResolvedProvider(
            provider=resilient(provider, name, model, api_key=key, base_url=base_url, price=price),
            mode=Mode.TRIAL,
            # The reduced budget is attached HERE, not chosen by the loop.
            # The loop must not know it is running a trial.
            budget=RunBudget(
                max_steps=settings.trial_max_steps,
                max_wall_clock_seconds=float(settings.max_wall_clock_seconds),
                max_tokens=settings.trial_max_tokens,
                max_calls_per_tool=settings.max_calls_per_tool,
                max_cost_usd=settings.trial_max_cost_usd,
                price=price,
            ),
            allowed_tools=tuple(settings.trial_tool_names),
            label=f"Trial · {entry['label']} · {model}{fallback}",
            provider_name=name,
            model=model,
        )

    raise NoProviderAvailable(
        "No provider configured. Connect your own API key to continue.",
        reason="no_provider",
    )


def _hosted_price(settings, model: str) -> Price | None:
    """The trial model's price: HOSTED_PRICE_* when the operator set both
    (the plan actually in use), else the catalogue's, else unknown."""
    if (settings.hosted_price_input_per_mtok is not None
            and settings.hosted_price_output_per_mtok is not None):
        return Price(settings.hosted_price_input_per_mtok, settings.hosted_price_output_per_mtok)
    return price_for(settings.hosted_provider, model)
