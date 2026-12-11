"""Retry, circuit breaker and fallback around any LLMProvider.

Each is a wrapper with the LLMProvider shape, so a caller composes what it
needs and the code above still sees one provider:

    ResilientProvider(adapter, retry=RetryPolicy(), breaker=breakers.get(key), meter=meter)
    FallbackProvider([primary, secondary])

What is retried is decided by the error CLASS the adapter raised, never by a
status code (base.py explains why two 429s can need opposite handling):

    LLMTransientError  retry with backoff, honouring the provider's
                       Retry-After up to a cap; counts against the breaker
    LLMPermanentError  never retried here; a fallback may try another model
    LLMParseError      never retried here; the fix is a repair prompt, which
                       is the caller's job

The breaker is per process. Key it by credential as well as model, so one
person's failing key cannot open the circuit for everyone else.
"""

from __future__ import annotations

import hashlib
import random
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from enum import Enum

from campusai_llm import telemetry
from campusai_llm.base import (
    Completion,
    LLMError,
    LLMParseError,
    LLMPermanentError,
    LLMProvider,
    LLMTransientError,
    Message,
    StreamChunk,
    ToolSpec,
)
from campusai_llm.cost import CostMeter, Price

# --- classification ----------------------------------------------------------


class Action(str, Enum):
    RETRY = "retry"        # the same request may succeed shortly
    FAILOVER = "failover"  # this model will not serve it; another might
    REPAIR = "repair"      # the model answered badly; re-prompt, do not resend


def classify(error: BaseException) -> Action:
    if isinstance(error, CircuitOpen):
        return Action.FAILOVER       # waiting is the breaker's job, not the caller's
    if isinstance(error, LLMTransientError):
        return Action.RETRY
    if isinstance(error, LLMParseError):
        return Action.REPAIR
    return Action.FAILOVER


@dataclass
class RetryPolicy:
    """At most `max_attempts` tries of one request. Exponential backoff with
    jitter, or the provider's own Retry-After when it gave one. A wait longer
    than `max_delay` is not taken: the request fails now, so a caller with a
    budget is not silently stalled."""

    max_attempts: int = 2
    base_delay: float = 0.5
    max_delay: float = 8.0
    jitter: float = 0.25
    sleep: Callable[[float], None] = time.sleep
    rng: random.Random = field(default_factory=random.Random)

    def delay(self, attempt: int, error: LLMError) -> float | None:
        """Seconds to wait before attempt `attempt + 1`, or None to stop."""
        if attempt >= self.max_attempts or classify(error) is not Action.RETRY:
            return None
        if error.retry_after is not None:
            return error.retry_after if error.retry_after <= self.max_delay else None
        wait = min(self.max_delay, self.base_delay * 2 ** (attempt - 1))
        return wait * (1 + self.jitter * self.rng.random())


# --- circuit breaker ---------------------------------------------------------


class CircuitOpen(LLMTransientError):
    """Refused without a request: this provider failed repeatedly just now."""


class BreakerState(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreaker:
    """Opens after `failure_threshold` consecutive transient failures. After
    `reset_after` seconds one probe request is let through (half-open): a
    success closes the circuit, a failure opens it for another period.

    Only transient failures count. A permanent error (bad key, bad request)
    or a malformed answer means the provider responded, so it counts as a
    success here."""

    def __init__(self, failure_threshold: int = 5, reset_after: float = 30.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.failure_threshold = failure_threshold
        self.reset_after = reset_after
        self._clock = clock
        self._lock = threading.Lock()
        self._failures = 0
        self._opened_at: float | None = None
        self._probing = False

    @property
    def state(self) -> BreakerState:
        with self._lock:
            return self._state()

    def _state(self) -> BreakerState:
        if self._opened_at is None:
            return BreakerState.CLOSED
        if self._clock() - self._opened_at >= self.reset_after:
            return BreakerState.HALF_OPEN
        return BreakerState.OPEN

    def is_open(self) -> bool:
        """True while requests would be refused. Does not use up the probe."""
        with self._lock:
            state = self._state()
            return state is BreakerState.OPEN or (state is BreakerState.HALF_OPEN and self._probing)

    def allow(self) -> bool:
        with self._lock:
            state = self._state()
            if state is BreakerState.CLOSED:
                return True
            if state is BreakerState.HALF_OPEN and not self._probing:
                self._probing = True
                return True
            return False

    def record_success(self) -> None:
        with self._lock:
            self._failures, self._opened_at, self._probing = 0, None, False

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._probing or self._failures >= self.failure_threshold:
                self._opened_at, self._probing = self._clock(), False


def breaker_key(provider: str, model: str, *, base_url: str = "", api_key: str = "") -> str:
    """Identifies a breaker without holding the key itself."""
    fingerprint = hashlib.sha256(api_key.encode()).hexdigest()[:12] if api_key else "-"
    return f"{provider}|{model}|{base_url}|{fingerprint}"


class BreakerRegistry:
    """Breakers by key, least recently used first out past `max_entries`
    (one per BYOK credential would otherwise grow without bound). An evicted
    breaker starts closed if its key comes back, which is the safe side."""

    def __init__(self, failure_threshold: int = 5, reset_after: float = 30.0, max_entries: int = 1024) -> None:
        self.failure_threshold, self.reset_after, self.max_entries = failure_threshold, reset_after, max_entries
        self._breakers: OrderedDict[str, CircuitBreaker] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> CircuitBreaker:
        with self._lock:
            breaker = self._breakers.get(key)
            if breaker is None:
                breaker = self._breakers[key] = CircuitBreaker(self.failure_threshold, self.reset_after)
                while len(self._breakers) > self.max_entries:
                    self._breakers.popitem(last=False)
            else:
                self._breakers.move_to_end(key)
            return breaker

    def peek(self, key: str) -> CircuitBreaker | None:
        with self._lock:
            return self._breakers.get(key)

    def configure(self, failure_threshold: int, reset_after: float) -> None:
        """Applies to breakers created from now on."""
        self.failure_threshold, self.reset_after = failure_threshold, reset_after

    def clear(self) -> None:
        with self._lock:
            self._breakers.clear()


# --- wrappers ----------------------------------------------------------------


class ResilientProvider:
    """Retry and circuit breaking around one provider, with usage metered."""

    def __init__(self, inner: LLMProvider, *, retry: RetryPolicy | None = None,
                 breaker: CircuitBreaker | None = None, meter: CostMeter | None = None,
                 price: Price | None = None) -> None:
        self.inner = inner
        self.retry = retry or RetryPolicy(max_attempts=1)
        self.breaker = breaker
        self.meter = meter
        self.price = price
        self.attempts = 0            # requests sent by the last complete() call

    @property
    def name(self) -> str:
        return self.inner.name

    @property
    def model(self) -> str:
        return self.inner.model

    def complete(self, messages: list[Message], tools: list[ToolSpec] | None = None,
                 temperature: float = 0.0) -> Completion:
        call = telemetry.LLMCall(self.name, self.model, "complete")
        error: BaseException | None = None
        try:
            attempt = 0
            while True:
                if self.breaker is not None and not self.breaker.allow():
                    call.attempt("circuit_open")
                    raise CircuitOpen(f"{self.name} is failing repeatedly; not calling it for a short while",
                                      provider=self.name, model=self.model)
                attempt += 1
                self.attempts = attempt
                try:
                    completion = self.inner.complete(messages, tools=tools, temperature=temperature)
                except LLMTransientError as e:
                    call.attempt("transient", e)
                    self._settle(ok=False, transient=True)
                    wait = self.retry.delay(attempt, e)
                    if wait is None:
                        raise
                    self.retry.sleep(wait)
                    continue
                except (LLMPermanentError, LLMParseError) as e:
                    call.attempt("permanent", e)
                    self._settle(ok=False, transient=False)
                    raise
                call.attempt("ok")
                call.usage(completion.usage.prompt_tokens, completion.usage.completion_tokens)
                self._settle(ok=True, transient=False, completion=completion)
                return completion
        except BaseException as e:
            error = e
            raise
        finally:
            call.end(error)

    def stream(self, messages: list[Message], temperature: float = 0.0) -> Iterator[StreamChunk]:
        """Streaming, with the same breaker and meter. Retried only before the
        first chunk: once text has reached the caller, restarting would send
        the answer twice, so a failure after that is raised as it is."""
        stream_fn = getattr(self.inner, "stream", None)
        if stream_fn is None:
            raise TypeError(f"{self.name} cannot stream")
        call = telemetry.LLMCall(self.name, self.model, "stream")
        error: BaseException | None = None
        try:
            attempt = 0
            while True:
                if self.breaker is not None and not self.breaker.allow():
                    call.attempt("circuit_open")
                    raise CircuitOpen(f"{self.name} is failing repeatedly; not calling it for a short while",
                                      provider=self.name, model=self.model)
                attempt += 1
                self.attempts = attempt
                started = False
                usage = None
                try:
                    for chunk in stream_fn(messages, temperature=temperature):
                        if chunk.usage is not None:
                            usage = chunk.usage
                        if chunk.text:
                            call.first_token()
                        started = started or bool(chunk.text)
                        yield chunk
                except LLMTransientError as e:
                    call.attempt("transient", e)
                    self._settle(ok=False, transient=True)
                    wait = None if started else self.retry.delay(attempt, e)
                    if wait is None:
                        raise
                    self.retry.sleep(wait)
                    continue
                except (LLMPermanentError, LLMParseError) as e:
                    call.attempt("permanent", e)
                    self._settle(ok=False, transient=False)
                    raise
                call.attempt("ok")
                if usage is not None:
                    call.usage(usage.prompt_tokens, usage.completion_tokens)
                self._settle(ok=True, transient=False, completion=Completion(usage=usage) if usage else None)
                return
        except GeneratorExit:
            # The caller stopped reading (client disconnected): not an error.
            raise
        except BaseException as e:
            error = e
            raise
        finally:
            call.end(error)

    def _settle(self, *, ok: bool, transient: bool, completion: Completion | None = None) -> None:
        if self.breaker is not None:
            if transient:
                self.breaker.record_failure()
            else:
                self.breaker.record_success()
        if self.meter is not None:
            self.meter.record(self.name, self.model, ok=ok, price=self.price,
                              usage=completion.usage if completion else None)


class FallbackProvider:
    """Tries each provider in order until one answers.

    Fails over on transient errors that survived the inner provider's own
    retries (and an open circuit) and on permanent ones; never on a parse
    error, which another model would not fix for this prompt.

    `sticky` (default): once it has failed over, later calls start at the
    provider that last answered, so one conversation does not alternate
    between models call by call.
    """

    def __init__(self, providers: Sequence[LLMProvider], *, sticky: bool = True) -> None:
        if not providers:
            raise ValueError("FallbackProvider needs at least one provider")
        self.providers = list(providers)
        self.sticky = sticky
        self.active = 0
        self.failovers: list[str] = []     # "gemini/x -> openrouter/y: reason"

    @property
    def name(self) -> str:
        return self.providers[self.active].name

    @property
    def model(self) -> str:
        return self.providers[self.active].model

    def complete(self, messages: list[Message], tools: list[ToolSpec] | None = None,
                 temperature: float = 0.0) -> Completion:
        start = self.active if self.sticky else 0
        n = len(self.providers)
        # Starting at the active provider, then the rest in order, wrapping
        # round: a primary that recovered is tried again once the
        # secondary fails.
        order = [(start + k) % n for k in range(n)]
        last: LLMError | None = None
        for pos, i in enumerate(order):
            provider = self.providers[i]
            try:
                completion = provider.complete(messages, tools=tools, temperature=temperature)
            except LLMParseError:
                raise
            except LLMError as e:
                last = e
                if pos + 1 < n:
                    nxt = self.providers[order[pos + 1]]
                    self.failovers.append(f"{provider.name}/{provider.model} -> {nxt.name}/{nxt.model}: {e}")
                continue
            if self.sticky:
                self.active = i
            return completion
        assert last is not None
        raise last

    def stream(self, messages: list[Message], temperature: float = 0.0) -> Iterator[StreamChunk]:
        """Streaming fallback: fails over only before the first text chunk,
        for the same reason ResilientProvider.stream retries only then."""
        start = self.active if self.sticky else 0
        n = len(self.providers)
        order = [(start + k) % n for k in range(n)]
        last: LLMError | None = None
        for pos, i in enumerate(order):
            provider = self.providers[i]
            started = False
            try:
                for chunk in getattr(provider, "stream")(messages, temperature=temperature):  # noqa: B009
                    if chunk.text and not started:
                        started = True
                        if self.sticky:
                            self.active = i
                    yield chunk
            except LLMParseError:
                raise
            except LLMError as e:
                if started:
                    raise
                last = e
                if pos + 1 < n:
                    nxt = self.providers[order[pos + 1]]
                    self.failovers.append(f"{provider.name}/{provider.model} -> {nxt.name}/{nxt.model}: {e}")
                continue
            return
        assert last is not None
        raise last

