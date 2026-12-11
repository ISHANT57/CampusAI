"""CampusAI's shared provider layer (M-27).

    base           the provider protocol, messages, completions, error classes
    gemini, openai_compatible, anthropic
                   adapters: plain httpx against each documented wire format
    catalogue      providers as data, prices, build_provider()
    url_guard, net_guard
                   SSRF defences for user-chosen URLs, checked at connect time
    resilience     retry classification, RetryPolicy, CircuitBreaker,
                   ResilientProvider, FallbackProvider
    cost           Price and CostMeter

Application policy (whose key pays, trial limits) stays in the service.
"""

__version__ = "0.1.0"
