# campusai-llm

CampusAI's provider layer, shared by CampusAgent (since M-27) and CampusBrain
(M-28). Plain `httpx` against each vendor's documented API; no vendor SDKs.

| Module | What it does |
|---|---|
| `base` | `LLMProvider` protocol, `Message`, `ToolSpec`, `Completion`, `Usage`, and the error classes every adapter raises: `LLMTransientError` (retry), `LLMPermanentError` (fail over or stop), `LLMParseError` (re-prompt). Errors carry `retry_after` when the provider sent one |
| `gemini`, `openai_compatible`, `anthropic` | Adapters. Three wire formats cover every provider in the catalogue. Gemini and OpenAI-style also `stream()` a plain answer (`StreamChunk`s, usage on the last one; M-28) |
| `catalogue` | `catalogue.json` (providers as data), `provider_entry`, `supports_tools`, `price_for`, `build_provider` |
| `url_guard`, `net_guard` | SSRF: string checks for user-chosen base URLs, and connections pinned to the address that was checked (no DNS rebinding) |
| `resilience` | `classify`, `RetryPolicy` (backoff with jitter, honours Retry-After up to a cap), `CircuitBreaker` + `BreakerRegistry` (keyed by credential fingerprint), `ResilientProvider`, `FallbackProvider`. Both wrappers stream too, and retry or fail over only before the first chunk |
| `context` | Context engineering (M-29), no model calls: `estimate_tokens` (errs high, more for non-ASCII), `dedup_passages` (5-word shingle containment, best-ranked copy kept), `compress_text` (head and tail with a note), `fit_history` (newest turns whole, older folded into a summary; a model summariser is opt-in), `compose` (sections within a token budget; list items dropped from the end, optional sections next; version = name/n+fingerprint of the fixed wording) |
| `bench` | Inference benchmark (M-32) for any streaming provider: time to first token, latency p50/p95, decode tokens/s, throughput at each concurrency level, errors, and a tool-calling check, with the hardware it detected. `python -m campusai_llm.bench --help` |
| `telemetry` | Traces and metrics (M-34), needing only `opentelemetry-api` and `prometheus_client` and working without either. Every `ResilientProvider` call is one `llm.complete`/`llm.stream` span (gen_ai attributes, attempts, tokens; never prompt text) plus Prometheus calls, latency, time to first token and tokens. `tenant_var` and a bounded `TenantLabels` (first 50 ids, then `other`). `setup()` turns on OTLP export from the standard `OTEL_*` variables and a metrics port; `inject_headers()` propagates W3C trace context to our own services only |
| `cost` | `Price` (USD per million tokens; unknown is `None`, never zero), `CostMeter` (totals per provider and model, thread-safe) |

```python
from campusai_llm.catalogue import build_provider, price_for
from campusai_llm.cost import CostMeter
from campusai_llm.resilience import BreakerRegistry, FallbackProvider, ResilientProvider, RetryPolicy, breaker_key

meter, breakers = CostMeter(), BreakerRegistry()

def resilient(name, key, model):
    return ResilientProvider(
        build_provider(name, api_key=key, model=model),
        retry=RetryPolicy(max_attempts=2), meter=meter, price=price_for(name, model),
        breaker=breakers.get(breaker_key(name, model, api_key=key)),
    )

llm = FallbackProvider([resilient("gemini", g_key, "gemini-2.5-flash"),
                        resilient("openrouter", o_key, "openai/gpt-oss-20b:free")])
```

Application policy (whose key pays, trial limits, which tools a run may use)
stays in the service.

## Install and test

The services install it from this folder (`pip install ./libs/campusai-llm`
from the repo root); it is not published.

```
pip install -e "libs/campusai-llm[dev]"
cd libs/campusai-llm && ruff check . && mypy && pytest
```
