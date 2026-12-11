"""Retry classification, retry policy, circuit breaker, fallback, metering."""

from __future__ import annotations

import random
from decimal import Decimal

import httpx
import pytest

from campusai_llm.base import (
    Completion,
    LLMParseError,
    LLMPermanentError,
    LLMTransientError,
    Message,
    Usage,
    retry_after_seconds,
)
from campusai_llm.cost import CostMeter, Price
from campusai_llm.resilience import (
    Action,
    BreakerRegistry,
    BreakerState,
    CircuitBreaker,
    CircuitOpen,
    FallbackProvider,
    ResilientProvider,
    RetryPolicy,
    breaker_key,
    classify,
)

MSGS = [Message(role="user", content="hi")]


class Scripted:
    """A provider that raises or answers from a script, one entry per call."""

    def __init__(self, *script, name="fake", model="m1"):
        self.script, self.name, self.model, self.calls = list(script), name, model, 0

    def complete(self, messages, tools=None, temperature=0.0):
        self.calls += 1
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(item, Exception):
            raise item
        return Completion(text=item, usage=Usage(prompt_tokens=1000, completion_tokens=500), model=self.model)


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def _policy(**kw):
    slept = []
    return RetryPolicy(sleep=slept.append, rng=random.Random(0), **kw), slept


# --- classification and the retry policy --------------------------------------

def test_classify_by_error_class():
    assert classify(LLMTransientError("x")) is Action.RETRY
    assert classify(CircuitOpen("x")) is Action.FAILOVER
    assert classify(LLMPermanentError("x")) is Action.FAILOVER
    assert classify(LLMParseError("x")) is Action.REPAIR


def test_backoff_grows_with_jitter_and_stops_at_max_attempts():
    policy, _ = _policy(max_attempts=3, base_delay=1.0, jitter=0.25)
    first, second = policy.delay(1, LLMTransientError("x")), policy.delay(2, LLMTransientError("x"))
    assert 1.0 <= first <= 1.25 and 2.0 <= second <= 2.5
    assert policy.delay(3, LLMTransientError("x")) is None
    assert policy.delay(1, LLMPermanentError("x")) is None


def test_retry_after_is_honoured_up_to_the_cap():
    policy, _ = _policy(max_attempts=3, max_delay=8.0)
    assert policy.delay(1, LLMTransientError("x", retry_after=3.0)) == 3.0
    assert policy.delay(1, LLMTransientError("x", retry_after=60.0)) is None   # fail now, do not stall


def test_retry_after_parsing():
    assert retry_after_seconds(httpx.Response(429, headers={"retry-after": "7"})) == 7.0
    body = {"error": {"details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "13s"}]}}
    assert retry_after_seconds(httpx.Response(429, json=body)) == 13.0
    assert retry_after_seconds(httpx.Response(429, headers={"retry-after": "Wed, 21 Oct 2015 07:28:00 GMT"})) is None
    assert retry_after_seconds(httpx.Response(500, text="oops")) is None


# --- ResilientProvider ---------------------------------------------------------

def test_transient_error_is_retried_then_succeeds():
    policy, slept = _policy(max_attempts=2)
    inner = Scripted(LLMTransientError("503"), "ok")
    p = ResilientProvider(inner, retry=policy)
    assert p.complete(MSGS).text == "ok"
    assert inner.calls == 2 and len(slept) == 1 and p.attempts == 2


def test_permanent_and_parse_errors_are_not_retried():
    for err in (LLMPermanentError("bad key"), LLMParseError("bad json")):
        policy, slept = _policy(max_attempts=3)
        inner = Scripted(err)
        with pytest.raises(type(err)):
            ResilientProvider(inner, retry=policy).complete(MSGS)
        assert inner.calls == 1 and slept == []


def test_gives_up_after_max_attempts_with_the_last_error():
    policy, slept = _policy(max_attempts=2)
    inner = Scripted(LLMTransientError("503"))
    with pytest.raises(LLMTransientError, match="503"):
        ResilientProvider(inner, retry=policy).complete(MSGS)
    assert inner.calls == 2 and len(slept) == 1


def test_no_retry_policy_means_one_attempt():
    inner = Scripted(LLMTransientError("503"))
    with pytest.raises(LLMTransientError):
        ResilientProvider(inner).complete(MSGS)
    assert inner.calls == 1


# --- CircuitBreaker -----------------------------------------------------------

def test_breaker_opens_after_threshold_and_probes_after_reset():
    clock = Clock()
    b = CircuitBreaker(failure_threshold=3, reset_after=30, clock=clock)
    for _ in range(2):
        b.record_failure()
    assert b.state is BreakerState.CLOSED and b.allow()
    b.record_failure()
    assert b.state is BreakerState.OPEN and not b.allow() and b.is_open()

    clock.now = 30
    assert b.state is BreakerState.HALF_OPEN and not b.is_open()
    assert b.allow()              # the one probe
    assert not b.allow()          # nobody else while it is in flight
    assert b.is_open()
    b.record_failure()            # probe failed: open for another period
    assert b.state is BreakerState.OPEN

    clock.now = 60
    assert b.allow()
    b.record_success()
    assert b.state is BreakerState.CLOSED and b.allow()


def test_success_resets_the_failure_count():
    b = CircuitBreaker(failure_threshold=2)
    b.record_failure()
    b.record_success()
    b.record_failure()
    assert b.state is BreakerState.CLOSED


def test_open_circuit_refuses_without_calling_the_provider():
    b = CircuitBreaker(failure_threshold=1)
    inner = Scripted(LLMTransientError("503"))
    p = ResilientProvider(inner, breaker=b)
    with pytest.raises(LLMTransientError):
        p.complete(MSGS)
    with pytest.raises(CircuitOpen):
        p.complete(MSGS)
    assert inner.calls == 1


def test_permanent_errors_do_not_trip_the_breaker():
    b = CircuitBreaker(failure_threshold=1)
    p = ResilientProvider(Scripted(LLMPermanentError("bad request")), breaker=b)
    for _ in range(3):
        with pytest.raises(LLMPermanentError):
            p.complete(MSGS)
    assert b.state is BreakerState.CLOSED


def test_breakers_are_per_credential():
    reg = BreakerRegistry(failure_threshold=1)
    a = reg.get(breaker_key("openrouter", "m", api_key="alice-key"))
    b = reg.get(breaker_key("openrouter", "m", api_key="bob-key"))
    a.record_failure()
    assert a.is_open() and not b.is_open()
    assert "alice-key" not in breaker_key("openrouter", "m", api_key="alice-key")
    assert reg.peek(breaker_key("x", "y")) is None


def test_registry_evicts_least_recently_used():
    reg = BreakerRegistry(max_entries=2)
    a, _ = reg.get("a"), reg.get("b")
    reg.get("a")                       # a is now the most recent
    reg.get("c")
    assert reg.peek("b") is None and reg.peek("a") is a and reg.peek("c") is not None


# --- FallbackProvider ----------------------------------------------------------

def test_fallback_on_transient_and_permanent_not_on_parse():
    for err in (LLMTransientError("503"), LLMPermanentError("quota zero"), CircuitOpen("open")):
        primary, secondary = Scripted(err, name="a"), Scripted("from b", name="b", model="m2")
        fb = FallbackProvider([primary, secondary])
        assert fb.complete(MSGS).text == "from b"
        assert fb.name == "b" and fb.model == "m2" and len(fb.failovers) == 1

    fb = FallbackProvider([Scripted(LLMParseError("bad")), Scripted("never")])
    with pytest.raises(LLMParseError):
        fb.complete(MSGS)


def test_sticky_fallback_stays_then_wraps_back_to_a_recovered_primary():
    primary = Scripted(LLMTransientError("down"), "primary back", name="a")
    secondary = Scripted("b1", LLMTransientError("b down"), name="b")
    fb = FallbackProvider([primary, secondary])
    assert fb.complete(MSGS).text == "b1"
    assert primary.calls == 1
    assert fb.complete(MSGS).text == "primary back"     # b failed, wrapped round to a
    assert fb.name == "a"


def test_non_sticky_always_starts_at_the_primary():
    primary = Scripted(LLMTransientError("down"), "a ok", name="a")
    fb = FallbackProvider([primary, Scripted("b", name="b")], sticky=False)
    assert fb.complete(MSGS).text == "b"
    assert fb.complete(MSGS).text == "a ok"


def test_all_failing_raises_the_last_error():
    fb = FallbackProvider([Scripted(LLMTransientError("a")), Scripted(LLMPermanentError("b"))])
    with pytest.raises(LLMPermanentError, match="b"):
        fb.complete(MSGS)


# --- cost ---------------------------------------------------------------------

def test_meter_totals_priced_and_counts_unpriced_and_failures():
    meter = CostMeter()
    price = Price(Decimal("0.10"), Decimal("0.40"))
    ResilientProvider(Scripted("ok"), meter=meter, price=price).complete(MSGS)
    ResilientProvider(Scripted("ok", name="free"), meter=meter).complete(MSGS)
    with pytest.raises(LLMPermanentError):
        ResilientProvider(Scripted(LLMPermanentError("x")), meter=meter, price=price).complete(MSGS)

    lines = {line["provider"]: line for line in meter.snapshot()}
    assert lines["fake"]["calls"] == 2 and lines["fake"]["failures"] == 1
    assert lines["fake"]["prompt_tokens"] == 1000 and lines["fake"]["completion_tokens"] == 500
    assert Decimal(lines["fake"]["cost_usd"]) == Decimal("0.0003")      # 1000*0.10/1e6 + 500*0.40/1e6
    assert lines["free"]["unpriced_calls"] == 1 and lines["free"]["cost_usd"] == "0"
    assert meter.total_usd() == Decimal("0.0003")
