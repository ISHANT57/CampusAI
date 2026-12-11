"""One adapter, six providers.

OpenRouter, Groq, GitHub Models, OpenAI, Ollama and any custom endpoint all
speak the OpenAI Chat Completions format. They differ only in base URL, auth
header, and model id — which is why those live in catalogue.json and this file
is written once.

The one thing this format gets WRONG compared to Gemini: tool arguments arrive
as a JSON **string** that must be parsed. That makes a whole failure class
(malformed JSON) possible here which is structurally impossible on Gemini's
path, where `args` is already an object. M0 measured this; it is the single
biggest reliability difference between the two shapes.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from typing import Any

import httpx

from campusai_llm.base import (
    Completion,
    LLMParseError,
    LLMPermanentError,
    LLMTransientError,
    Message,
    StreamChunk,
    ToolCall,
    ToolSpec,
    Usage,
    iter_sse_data,
    parse_json_response,
    retry_after_seconds,
)
from campusai_llm.net_guard import is_non_public, pinned_client

# Classification is by machine-readable `code` FIRST, prose only as a fallback.
#
# Why: a live Groq run failed because its 429 message ends with an upsell —
# "Upgrade to Dev Tier today at https://console.groq.com/settings/billing" —
# and a prose marker of "billing" matched it. A transient per-minute rate limit
# was classified permanent, and the run died instead of backing off.
#
# Substring matching on vendor prose is fragile in both directions: it misses
# rewording, and it matches incidental words in URLs and upsells. Codes are
# stable; prose is marketing.
_TRANSIENT_CODES = frozenset({
    "rate_limit_exceeded", "server_error", "service_unavailable",
    "overloaded_error", "engine_overloaded",
})
_PERMANENT_CODES = frozenset({
    "invalid_api_key", "authentication_error", "permission_error",
    "model_not_found", "insufficient_quota", "invalid_request_error",
})
# Prose fallback, only for providers that send no code. Kept narrow and
# specific — no bare words that could appear in a support URL.
# "free-models-per-day" is OpenRouter's daily cap: retrying before midnight UTC
# cannot succeed, so despite being a 429 it is permanent (M0/F5).
_PERMANENT_PHRASES = (
    "free-models-per-day",
    "invalid api key",
    "incorrect api key",
    "no such model",
    "insufficient_quota",
)


class OpenAICompatibleProvider:
    """Conforms to LLMProvider structurally. Inherits from nothing — Protocol
    conformance needs no base class."""

    def __init__(
        self,
        *,
        name: str,
        base_url: str,
        model: str,
        api_key: str = "",
        auth: str = "bearer",
        timeout: float = 90.0,
        max_output_tokens: int = 1024,
        extra_headers: dict[str, str] | None = None,
        allow_loopback: bool = False,
        allow_private: bool = False,
    ):
        self.name = name
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.auth = auth
        self.timeout = timeout
        self.max_output_tokens = max_output_tokens
        self.extra_headers = extra_headers or {}
        # One client per provider instance, reused across the ~3 calls of a run.
        # Pinned (core/net_guard.py): base_url can be user-supplied, and the
        # SSRF check in url_guard is only true if the connection dials the
        # address that was checked -- not a second, rebound DNS answer.
        self._client = pinned_client(timeout=timeout, allow_loopback=allow_loopback, allow_private=allow_private)

    # -- request ------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", **self.extra_headers}
        if self.auth == "bearer" and self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        elif self.auth.startswith("header:") and self.api_key:
            headers[self.auth.split(":", 1)[1]] = self.api_key
        # auth == "none" (Ollama) sends nothing.
        return headers

    def _build_body(
        self, messages: list[Message], tools: list[ToolSpec] | None, temperature: float
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model,
            # This format takes the system prompt as a normal message, unlike
            # Gemini's separate systemInstruction field.
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "temperature": temperature,
            "max_tokens": self.max_output_tokens,
        }
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        # No dialect translation: this format takes JSON Schema
                        # as-is. Gemini is the one that needs conversion.
                        "parameters": t.parameters,
                    },
                }
                for t in tools
            ]
        return body

    # -- errors -------------------------------------------------------------

    def _raise_for_error(self, response: httpx.Response) -> None:
        code = ""
        try:
            payload = response.json()
            error = payload.get("error") or {}
            detail = str(error.get("message") or payload.get("detail") or response.text[:300])
            # Machine-readable and stable, unlike the message text.
            code = str(error.get("code") or error.get("type") or "").lower()
            # OpenRouter nests the upstream provider's real message here, and
            # it is where the daily-cap wording actually appears.
            metadata = error.get("metadata") or {}
            if metadata.get("raw"):
                detail = f"{detail} | {metadata['raw']}"
            if code:
                detail = f"{code}: {detail}"
        except Exception:
            detail = response.text[:300]

        kwargs = {"provider": self.name, "model": self.model, "status": response.status_code,
                  "retry_after": retry_after_seconds(response)}
        lowered = detail.lower()

        # Groq validates tool arguments SERVER-SIDE and rejects bad ones with
        # HTTP 400 `tool_use_failed`:
        #
        #   "/top_k: expected integer, but got string"
        #   "Failed to parse tool call arguments as JSON"
        #
        # Measured in P0. This is a FORMAT failure wearing a transport error's
        # clothes. Falling through to the 4xx branch below would classify it
        # permanent and abandon a run that one repair prompt would fix — the
        # M0/F2 lesson in a new disguise.
        #
        # Groq also returns `failed_generation`, which is exactly the text a
        # repair prompt needs, so it is carried on the exception.
        if code == "tool_use_failed" or any(
            m in lowered for m in ("tool call validation failed", "failed to parse tool call")
        ):
            # Groq returns what the model ACTUALLY generated. That is the most
            # useful thing in the whole response: a repair prompt can quote it
            # back so the model sees its own mistake instead of guessing.
            # Discarding it was why retrying never worked — the same prompt
            # produced the same malformed call.
            failed = ""
            try:
                failed = str((response.json().get("error") or {}).get("failed_generation") or "")
            except Exception:
                pass
            message = f"{self.name} rejected the model's tool call: {detail[:220]}"
            if failed:
                message += f" | it generated: {failed[:400]}"
            raise LLMParseError(message, **kwargs)

        # Code first — it is stable. Prose is a fallback for providers that
        # send none, and the phrases are narrow enough not to match a URL.
        if code in _TRANSIENT_CODES:
            raise LLMTransientError(f"{self.name} {response.status_code}: {detail[:220]}", **kwargs)
        if code in _PERMANENT_CODES:
            raise LLMPermanentError(f"{self.name} {response.status_code}: {detail[:220]}", **kwargs)

        if any(phrase in lowered for phrase in _PERMANENT_PHRASES):
            raise LLMPermanentError(f"{self.name} {response.status_code}: {detail[:220]}", **kwargs)
        if response.status_code == 429 or response.status_code >= 500:
            raise LLMTransientError(f"{self.name} {response.status_code}: {detail[:220]}", **kwargs)
        raise LLMPermanentError(f"{self.name} {response.status_code}: {detail[:220]}", **kwargs)

    # -- response -----------------------------------------------------------

    def _parse(self, raw: dict[str, Any]) -> tuple[str | None, list[ToolCall], str | None]:
        choice = (raw.get("choices") or [{}])[0]
        message = choice.get("message") or {}

        calls: list[ToolCall] = []
        for call in message.get("tool_calls") or []:
            fn = call.get("function") or {}
            args_raw = fn.get("arguments")

            if isinstance(args_raw, dict):
                # Off-spec but common. Accept it rather than fail — some
                # OpenAI-compatible servers return an object.
                arguments = args_raw
            elif isinstance(args_raw, str):
                try:
                    arguments = json.loads(args_raw) if args_raw.strip() else {}
                except json.JSONDecodeError as e:
                    # The failure class that cannot occur on Gemini. Raised as
                    # a distinct type because the fix is a repair prompt, not
                    # a retry — the provider is fine, the output was not.
                    raise LLMParseError(
                        f"{self.name} returned unparseable tool arguments: {e}",
                        provider=self.name, model=self.model,
                    ) from e
            else:
                arguments = {}

            calls.append(ToolCall(name=fn.get("name", ""), arguments=arguments, id=call.get("id")))

        return message.get("content"), calls, choice.get("finish_reason")

    # -- contract -----------------------------------------------------------

    def complete(
        self,
        messages: list[Message],
        tools: list[ToolSpec] | None = None,
        temperature: float = 0.0,
    ) -> Completion:
        body = self._build_body(messages, tools, temperature)
        started = time.perf_counter()

        try:
            response = self._client.post(
                f"{self.base_url}/chat/completions", headers=self._headers(), json=body
            )
        except httpx.TimeoutException as e:
            raise LLMTransientError(
                f"{self.name} timed out after {self.timeout}s", provider=self.name, model=self.model
            ) from e
        except httpx.HTTPError as e:
            if is_non_public(e):
                # Permanent: retrying a URL that resolves inside the network
                # must not be attempted again.
                raise LLMPermanentError(
                    f"{self.name}: the base URL now resolves to a non-public address; "
                    "the request was not sent.",
                    provider=self.name, model=self.model,
                ) from e
            raise LLMTransientError(
                f"{self.name} network error: {type(e).__name__}",
                provider=self.name, model=self.model,
            ) from e

        latency_ms = int((time.perf_counter() - started) * 1000)
        if response.status_code != 200:
            self._raise_for_error(response)

        raw = parse_json_response(response, provider=self.name, model=self.model)
        text, calls, finish = self._parse(raw)
        usage = raw.get("usage") or {}

        return Completion(
            text=text,
            tool_calls=calls,
            usage=Usage(
                prompt_tokens=usage.get("prompt_tokens") or 0,
                completion_tokens=usage.get("completion_tokens") or 0,
            ),
            model=raw.get("model") or self.model,
            finish_reason=finish,
            latency_ms=latency_ms,
            raw=raw,
        )

    def stream(self, messages: list[Message], temperature: float = 0.0) -> Iterator[StreamChunk]:
        """The answer as it is generated (`stream: true`). Usage is asked for
        with `stream_options.include_usage` and arrives on the last event."""
        body = {**self._build_body(messages, None, temperature), "stream": True,
                "stream_options": {"include_usage": True}}
        usage: Usage | None = None
        got_text = False
        try:
            with self._client.stream("POST", f"{self.base_url}/chat/completions",
                                     headers=self._headers(), json=body) as response:
                if response.status_code != 200:
                    response.read()
                    self._raise_for_error(response)
                for payload in iter_sse_data(response.iter_lines(), provider=self.name, model=self.model):
                    if payload.get("error"):
                        # OpenRouter reports a mid-stream failure as an event.
                        raise LLMTransientError(f"{self.name}: {payload['error']}", provider=self.name,
                                                model=self.model)
                    for choice in payload.get("choices") or []:
                        text = (choice.get("delta") or {}).get("content")
                        if text:
                            got_text = True
                            yield StreamChunk(text=text)
                    if payload.get("usage"):
                        u = payload["usage"]
                        usage = Usage(prompt_tokens=u.get("prompt_tokens") or 0,
                                      completion_tokens=u.get("completion_tokens") or 0)
        except httpx.TimeoutException as e:
            raise LLMTransientError(f"{self.name} timed out after {self.timeout}s", provider=self.name,
                                    model=self.model) from e
        except httpx.HTTPError as e:
            if is_non_public(e):
                raise LLMPermanentError(f"{self.name}: the base URL now resolves to a non-public address; "
                                        "the request was not sent.", provider=self.name, model=self.model) from e
            raise LLMTransientError(f"{self.name} network error: {type(e).__name__}", provider=self.name,
                                    model=self.model) from e
        if not got_text:
            raise LLMPermanentError(f"{self.name} streamed no text", provider=self.name, model=self.model)
        if usage is not None:
            yield StreamChunk(usage=usage)

