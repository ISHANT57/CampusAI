"""The LLM provider contract.

Every type here traces to a difference MEASURED in M0, not one anticipated.
See spike/PROVIDER_EVALUATION.md. The differences that forced this design:

  |                | OpenRouter                  | Gemini                      |
  |----------------|-----------------------------|-----------------------------|
  | tool call args | JSON **string** (parse it)  | real JSON **object**        |
  | response path  | choices[0].message          | candidates[0].content       |
  | content        | .content, a string          | .parts[], text+calls mixed  |
  | usage          | usage.prompt_tokens         | usageMetadata.promptTokenCount |
  | finish reason  | "stop"                      | "STOP"                      |
  | system prompt  | a message with role=system  | separate systemInstruction  |
  | assistant role | "assistant"                 | "model"                     |
  | schema dialect | JSON Schema                 | OpenAPI 3.0 subset          |

The abstraction's job is to make all of that invisible above this module.

Why an abstraction for one provider at all: M0 proved free-tier quota
exhaustion is routine — both vendors hit it during the spike. When it blocks
development, adding a second provider behind this Protocol is ~40 lines.
Without it, it is a refactor of the agent loop.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, Field

Role = Literal["system", "user", "assistant"]


class Message(BaseModel):
    """One conversation turn.

    Only three roles. There is deliberately no `tool` role: M0/E5 proved a
    multi-turn tool exchange works when the result is fed back as a plain
    user turn, and every provider accepts these three. A native tool-result
    role would be provider-specific — the exact thing this module removes.
    """

    role: Role
    content: str


class ToolSpec(BaseModel):
    """A tool as the MODEL sees it. Produced by the registry at M12.

    `description` is not documentation — it is the selection algorithm. M0
    traced all 15 wrong tool choices to a single word in one description.
    """

    name: str
    description: str
    parameters: dict[str, Any]  # JSON Schema; providers translate as needed


class ToolCall(BaseModel):
    """A parsed, validated tool invocation.

    `arguments` is ALWAYS a dict by the time it reaches here. OpenRouter hands
    back a JSON string and Gemini hands back an object; normalising that is the
    provider's job, so nothing above this line ever calls json.loads.
    """

    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    id: str | None = None


class Usage(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0

    @property
    def total(self) -> int:
        return self.prompt_tokens + self.completion_tokens


class Completion(BaseModel):
    """One model response, provider-agnostic."""

    text: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)
    model: str = ""
    finish_reason: str | None = None
    latency_ms: int = 0

    # Escape hatch. Persisted on the step so a confusing run can be diagnosed
    # against what the provider ACTUALLY returned rather than our reading of
    # it. M0 was only solvable because raw bodies were kept: the decisive
    # finding (OpenRouter proxying Google) lived in an error body, not a
    # status code.
    raw: dict[str, Any] | None = None

    @property
    def tool_call(self) -> ToolCall | None:
        """The first call, or None. M0 observed zero multi-call responses in
        180 samples; since M-21 the loop also runs the rest of
        `tool_calls` when they can safely run together."""
        return self.tool_calls[0] if self.tool_calls else None


class StreamChunk(BaseModel):
    """One piece of a streamed answer. Text chunks carry no usage; the last
    chunk has empty text and the request's usage, when the provider sent it
    (both Gemini and OpenAI-style APIs report usage once, at the end)."""

    text: str = ""
    usage: Usage | None = None


# --- Errors ---------------------------------------------------------------
#
# The transient/permanent split is not tidiness. M0/F2 found two 429s that
# demand OPPOSITE responses:
#
#   "temporarily rate-limited upstream"     -> back off and retry
#   "limit: 0, free_tier_requests"          -> this model will NEVER work on
#                                              this key; retrying wastes the
#                                              run's whole budget
#
# Same status code. Deciding from the status alone is guaranteed to be wrong
# half the time, so providers must parse the body and raise the right class.


class LLMError(Exception):
    """Base. Carries the provider and model so logs identify the culprit."""

    def __init__(self, message: str, *, provider: str = "", model: str = "", status: int | None = None,
                 retry_after: float | None = None):
        super().__init__(message)
        self.provider = provider
        self.model = model
        self.status = status
        # Seconds the provider asked us to wait (Retry-After, or Gemini's
        # RetryInfo), when it said. The retry policy honours it, up to a cap.
        self.retry_after = retry_after


class LLMTransientError(LLMError):
    """Worth retrying: ordinary rate limits, 5xx, timeouts, network blips."""


class LLMPermanentError(LLMError):
    """Not worth retrying with this model: bad key, model retired, quota
    structurally zero, malformed request. Retrying burns budget for nothing;
    the correct response is to fail over or stop."""


class LLMParseError(LLMError):
    """The model answered, but the answer could not be turned into a call.
    Distinct from the above because the fix is a repair prompt, not a retry."""


def retry_after_seconds(response: Any) -> float | None:
    """How long the provider asked us to wait, or None if it did not say.

    Reads the standard `Retry-After` header (seconds; an HTTP date is
    ignored, it is rare on APIs and clock skew makes it unreliable) and
    Gemini's `error.details[].retryDelay` ("13s", "0.5s").
    """
    header = None
    try:
        header = response.headers.get("retry-after")
    except Exception:
        header = None
    if header:
        try:
            return max(0.0, float(header))
        except ValueError:
            pass
    try:
        details = (response.json().get("error") or {}).get("details") or []
    except Exception:
        return None
    for d in details:
        delay = d.get("retryDelay") if isinstance(d, dict) else None
        if isinstance(delay, str) and delay.endswith("s"):
            try:
                return max(0.0, float(delay[:-1]))
            except ValueError:
                continue
    return None


def iter_sse_data(lines: Iterable[str], *, provider: str, model: str) -> Iterator[dict[str, Any]]:
    """The JSON payloads of a Server-Sent Events stream: each `data: ...`
    line, skipping blank separators, comments and OpenAI's `data: [DONE]`."""
    for line in lines:
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            payload = json.loads(data)
        except json.JSONDecodeError as e:
            raise LLMTransientError(f"{provider} sent a malformed stream event", provider=provider,
                                    model=model) from e
        if isinstance(payload, dict):
            yield payload


def parse_json_response(response: Any, *, provider: str, model: str) -> dict[str, Any]:
    """The shared last step of every adapter's success path: a 200 whose body
    is not valid JSON.

    Not wire-format-specific — every adapter hit this the same unguarded way,
    and it is not a hypothetical: a custom/Ollama base URL missing its `/v1`
    suffix routes to a path that 200s with an empty body, and `response.json()`
    then raised a bare `json.JSONDecodeError` that was not an LLMError at all.
    It escaped every adapter's error handling, fell through to the generic
    `except Exception` in the /providers/test endpoint, and reached the user
    as "JSONDecodeError: Expecting value: line 1 column 1 (char 0)" — true, and
    useless to someone who does not know what raised it or why.

    A wrong base URL is not the only way to land here: a proxy in front of the
    real API (a WAF, a bot-detection layer) can also swallow a request behind
    a 200 — found live testing a router service, where the same request some-
    times got a genuine 401 straight from the API and sometimes an empty 200
    from whatever sits in front of it. Both symptoms are worth naming.
    """
    try:
        return response.json()
    except ValueError as e:
        raise LLMPermanentError(
            f"{provider} returned a 200 response that was not valid JSON ({e}). "
            "This usually means the base URL is wrong — check it points at the "
            "API root (often needs a trailing /v1) — or a proxy/gateway in "
            "front of the API is intercepting the request before it arrives.",
            provider=provider, model=model, status=response.status_code,
        ) from e


@runtime_checkable
class LLMProvider(Protocol):
    """What the agent loop depends on. Nothing more.

    A Protocol, not an ABC: providers stay plain classes with no import of
    ours, so structural conformance is checked without inheritance. Adding
    OpenAI or Ollama later means writing a class with this shape — no
    registration, no base class, no changes here.
    """

    # Read-only: a plain class attribute satisfies this, and so does a
    # wrapper's property (resilience.py), which forwards the wrapped one.
    @property
    def name(self) -> str: ...

    @property
    def model(self) -> str: ...

    def complete(
        self,
        messages: list[Message],
        tools: list[ToolSpec] | None = None,
        temperature: float = 0.0,
    ) -> Completion:
        """One turn. Raises LLMTransientError / LLMPermanentError / LLMParseError.

        Note what is NOT here: no streaming, no async, no retries, no
        fallback. Retry and failover are resilience.py's job (M-27),
        and a provider that owned them could not be composed with one that did
        not.
        """
        ...


@runtime_checkable
class StreamingProvider(Protocol):
    """A provider that can also stream a plain text answer (no tools).

    Errors are the same classes as complete(). A wrapper may retry or fail
    over only BEFORE the first chunk: once text has reached the caller, a
    restart would send the answer twice."""

    @property
    def name(self) -> str: ...

    @property
    def model(self) -> str: ...

    def stream(self, messages: list[Message], temperature: float = 0.0) -> Iterator[StreamChunk]: ...
