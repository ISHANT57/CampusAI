"""M-32: the private-network allowance and the benchmark harness.

The benchmark runs against a scripted OpenAI-compatible server (MockTransport
with a delay before the first chunk), so the arithmetic is checked without a
model.
"""

from __future__ import annotations

import ipaddress
import json
import time

import httpx
import pytest

from campusai_llm import bench
from campusai_llm.catalogue import ProviderConfigError, build_provider
from campusai_llm.net_guard import _allowed
from campusai_llm.openai_compatible import OpenAICompatibleProvider

# --- the private-network allowance ------------------------------------------------


@pytest.mark.parametrize("addr,loopback,private,expected", [
    ("172.18.0.5", False, False, False),     # a compose service: refused by default
    ("172.18.0.5", False, True, True),       # ...allowed for an operator-configured server
    ("10.0.0.7", False, True, True),
    ("127.0.0.1", False, True, True),
    ("169.254.169.254", False, True, False),  # cloud metadata: never, whatever the flag
    ("::ffff:169.254.169.254", False, True, False),
    ("fe80::1", False, True, False),
    ("0.0.0.0", False, True, False),
    ("8.8.8.8", False, False, True),
    ("192.168.1.10", True, False, False),     # loopback-only does not open the LAN
])
def test_allowed_addresses(addr, loopback, private, expected):
    assert _allowed(ipaddress.ip_address(addr), loopback, private) is expected


def test_private_is_only_honoured_for_local_server_entries():
    # Groq is a public API entry: allow_private must not let its URL point inward.
    with pytest.raises(ProviderConfigError) as e:
        build_provider("custom", api_key="k", model="m", base_url="http://10.0.0.7:8000/v1", allow_private=True)
    assert e.value.reason == "unsafe_base_url"
    ollama = build_provider("ollama", model="qwen2.5:3b", base_url="http://127.0.0.1:11434/v1", allow_private=True)
    assert ollama.name == "ollama"


# --- the benchmark ------------------------------------------------------------------

def _sse(*events) -> bytes:
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode() + b"data: [DONE]\n\n"


def scripted_server(first_token_delay: float = 0.05, words: int = 20, usage: bool = True):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body.get("tools"):
            return httpx.Response(200, json={"choices": [{"message": {"tool_calls": [{
                "id": "c1", "type": "function",
                "function": {"name": "calculator", "arguments": json.dumps({"expression": "4817*293"})}}]}}]})
        time.sleep(first_token_delay)
        events = [{"choices": [{"delta": {"content": f"w{i} "}}]} for i in range(words)]
        if usage:
            events.append({"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": words}})
        return httpx.Response(200, content=_sse(*events), headers={"content-type": "text/event-stream"})
    return handler


def provider_for(handler) -> OpenAICompatibleProvider:
    p = OpenAICompatibleProvider(name="ollama", base_url="http://127.0.0.1:11434/v1", model="fake", auth="none",
                                 allow_loopback=True)
    p._client = httpx.Client(transport=httpx.MockTransport(handler))
    return p


def test_one_request_measures_ttft_latency_and_tokens():
    s = bench.one_request(provider_for(scripted_server(first_token_delay=0.05, words=20)), "hi")
    assert s.ok and s.completion_tokens == 20 and not s.estimated
    assert s.ttft_ms >= 50 and s.latency_ms >= s.ttft_ms
    assert s.decode_tok_s is None or s.decode_tok_s > 0


def test_tokens_are_estimated_and_flagged_when_the_server_reports_none():
    s = bench.one_request(provider_for(scripted_server(words=8, usage=False)), "hi")
    assert s.ok and s.estimated and s.completion_tokens > 0


def test_levels_report_percentiles_throughput_and_errors():
    report = bench.benchmark(provider_for(scripted_server(first_token_delay=0.02)), concurrency=[1, 4],
                             requests=4, warmup=0)
    one, four = report["levels"]
    assert (one["concurrency"], one["requests"], one["ok"], one["errors"]) == (1, 4, 4, 0)
    assert one["ttft_ms_p50"] >= 20 and one["ttft_ms_p95"] >= one["ttft_ms_p50"]
    assert one["completion_tokens"] == 80 and one["tokens"] == "reported"
    assert four["wall_s"] < one["wall_s"]          # the fake server is truly concurrent
    assert report["tool_calling"] == {"attempts": 3, "correct_tool_calls": 3, "errors": []}
    assert report["hardware"]["logical_cpus"]


def test_failures_are_counted_not_raised():
    def broken(request):
        return httpx.Response(500, json={"error": {"message": "model not loaded"}})

    level = bench.run_level(provider_for(broken), concurrency=2, requests=2)
    assert level["ok"] == 0 and level["errors"] == 2 and level["error_samples"]
    assert level["ttft_ms_p50"] is None


def test_cli_writes_a_report(tmp_path):
    out = tmp_path / "bench.json"

    def build(name, **kw):
        assert kw["allow_loopback"] and name == "ollama"
        return provider_for(scripted_server(first_token_delay=0.0, words=5))

    assert bench.main(["--provider", "ollama", "--allow-loopback", "--concurrency", "1,2", "--requests", "2",
                       "--out", str(out)], build=build) == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert [lv["concurrency"] for lv in report["levels"]] == [1, 2]
