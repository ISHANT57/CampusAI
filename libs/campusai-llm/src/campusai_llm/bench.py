"""Inference benchmarks for any provider the library can build (M-32).

    python -m campusai_llm.bench --provider ollama --model qwen2.5:3b \\
        --allow-loopback --concurrency 1,2,4 --requests 8 --out bench.json

Measures, per concurrency level (that many requests in flight at once):

    ttft_ms         time to first token: request sent -> first text chunk
    latency_ms      request sent -> last chunk
    decode_tok_s    one request's generation speed after its first token:
                    (completion tokens - 1) / (latency - ttft)
    throughput_tok_s  all completion tokens / wall time of the level: what
                    the server delivers in total under that load
    errors          requests that failed (each is reported, not retried)

and once, a tool-calling check: does the model answer a prompt that needs a
tool with a correct tool call? (catalogue.json's `supports_tools` is a claim;
M0/E2 found models that accept `tools` and ignore them.)

Token counts come from the server's usage report. A server that sends none
is measured with the library's estimate instead, and the report says
`"tokens": "estimated"`.

Every number is from this machine at this moment: the report records the
hardware it could detect, and nothing here is comparable across machines
without that line.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import statistics
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from campusai_llm.base import Message, ToolSpec
from campusai_llm.context import estimate_tokens

PROMPTS = [
    "In two sentences, explain what a hostel curfew is for.",
    "List three things a first-year student should do in their first week.",
    "Explain the difference between a scholarship and a fee waiver in one short paragraph.",
    "Write four bullet points on how to prepare for an end-semester exam.",
]

CALCULATOR = ToolSpec(
    name="calculator",
    description="Evaluate an arithmetic expression and return the number.",
    parameters={"type": "object", "properties": {"expression": {"type": "string"}},
                "required": ["expression"]},
)


@dataclass
class Sample:
    ok: bool
    ttft_ms: float | None = None
    latency_ms: float | None = None
    completion_tokens: int = 0
    estimated: bool = False
    error: str | None = None

    @property
    def decode_tok_s(self) -> float | None:
        if not self.ok or self.ttft_ms is None or self.latency_ms is None or self.completion_tokens < 2:
            return None
        seconds = (self.latency_ms - self.ttft_ms) / 1000
        return (self.completion_tokens - 1) / seconds if seconds > 0 else None


def one_request(provider, prompt: str) -> Sample:
    t0 = time.perf_counter()
    first = None
    text, usage = [], None
    try:
        for chunk in provider.stream([Message(role="user", content=prompt)], temperature=0.0):
            if chunk.text:
                if first is None:
                    first = time.perf_counter()
                text.append(chunk.text)
            if chunk.usage is not None:
                usage = chunk.usage
    except Exception as e:  # noqa: BLE001 - every failure is a data point
        return Sample(ok=False, error=f"{type(e).__name__}: {e}"[:300])
    end = time.perf_counter()
    tokens = usage.completion_tokens if usage and usage.completion_tokens else 0
    estimated = tokens == 0
    if estimated:
        tokens = estimate_tokens("".join(text))
    return Sample(ok=True, ttft_ms=(first - t0) * 1000 if first else None, latency_ms=(end - t0) * 1000,
                  completion_tokens=tokens, estimated=estimated)


def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(round(q * (len(ordered) - 1))))], 1)


def run_level(provider, concurrency: int, requests: int) -> dict:
    prompts = [PROMPTS[i % len(PROMPTS)] for i in range(requests)]
    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        samples = list(pool.map(lambda p: one_request(provider, p), prompts))
    wall = time.perf_counter() - t0
    ok = [s for s in samples if s.ok]
    ttft = [s.ttft_ms for s in ok if s.ttft_ms is not None]
    lat = [s.latency_ms for s in ok if s.latency_ms is not None]
    decode = [d for s in ok if (d := s.decode_tok_s) is not None]
    tokens = sum(s.completion_tokens for s in ok)
    return {
        "concurrency": concurrency, "requests": requests, "ok": len(ok), "errors": len(samples) - len(ok),
        "error_samples": sorted({s.error for s in samples if s.error})[:3],
        "ttft_ms_p50": _pct(ttft, 0.5), "ttft_ms_p95": _pct(ttft, 0.95),
        "latency_ms_p50": _pct(lat, 0.5), "latency_ms_p95": _pct(lat, 0.95),
        "decode_tok_s_mean": round(statistics.mean(decode), 2) if decode else None,
        "throughput_tok_s": round(tokens / wall, 2) if wall > 0 else None,
        "completion_tokens": tokens, "wall_s": round(wall, 2),
        "tokens": "estimated" if any(s.estimated for s in ok) else "reported",
    }


def tool_check(provider, attempts: int = 3) -> dict:
    """The share of attempts where the model calls `calculator` with an
    expression, for a prompt that cannot be answered well without it."""
    prompt = [Message(role="system", content="Use the calculator tool for any arithmetic."),
              Message(role="user", content="What is 4817 multiplied by 293? Use the tool.")]
    good, errors = 0, []
    for _ in range(attempts):
        try:
            c = provider.complete(prompt, tools=[CALCULATOR], temperature=0.0)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{type(e).__name__}: {e}"[:200])
            continue
        call = c.tool_calls[0] if c.tool_calls else None
        if call and call.name == "calculator" and str(call.arguments.get("expression", "")).strip():
            good += 1
    return {"attempts": attempts, "correct_tool_calls": good, "errors": errors[:2]}


def hardware() -> dict:
    info: dict[str, object] = {"platform": platform.platform(), "machine": platform.machine(),
            "processor": platform.processor() or None, "logical_cpus": os.cpu_count(), "python": platform.python_version()}
    try:
        if sys.platform.startswith("linux"):
            with open("/proc/meminfo", encoding="utf-8") as f:
                kb = int(next(line for line in f if line.startswith("MemTotal")).split()[1])
            info["ram_gb"] = round(kb / 1024 / 1024, 1)
        elif sys.platform == "win32":
            import ctypes

            class MemoryStatus(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

            status = MemoryStatus()
            status.dwLength = ctypes.sizeof(MemoryStatus)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))  # type: ignore[attr-defined]
            info["ram_gb"] = round(status.ullTotalPhys / 1024**3, 1)
    except Exception:  # noqa: BLE001 - best effort; absent is honest
        pass
    return info


def benchmark(provider, *, concurrency: list[int], requests: int, warmup: int = 1,
              check_tools: bool = True, note: str = "") -> dict:
    for _ in range(warmup):          # load the model into memory: not part of any number
        one_request(provider, PROMPTS[0])
    return {
        "provider": getattr(provider, "name", "?"), "model": getattr(provider, "model", "?"),
        "measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "hardware": hardware(), "note": note,
        "levels": [run_level(provider, c, max(requests, c)) for c in concurrency],
        "tool_calling": tool_check(provider) if check_tools else None,
    }


def main(argv: list[str] | None = None, *, build: Callable | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--provider", required=True, help="catalogue name, e.g. ollama")
    ap.add_argument("--model")
    ap.add_argument("--base-url")
    ap.add_argument("--api-key", default=os.environ.get("BENCH_API_KEY", ""))
    ap.add_argument("--allow-loopback", action="store_true", help="a model server on this machine")
    ap.add_argument("--allow-private", action="store_true", help="a model server on this private network")
    ap.add_argument("--concurrency", default="1,2,4")
    ap.add_argument("--requests", type=int, default=8, help="requests per level (at least the concurrency)")
    ap.add_argument("--max-tokens", type=int, default=128)
    ap.add_argument("--timeout", type=float, default=300.0)
    ap.add_argument("--no-tools", action="store_true")
    ap.add_argument("--note", default="", help="what the hardware detection cannot see, e.g. the GPU")
    ap.add_argument("--out")
    args = ap.parse_args(argv)

    if build is None:
        from campusai_llm.catalogue import build_provider

        build = build_provider
    provider = build(args.provider, api_key=args.api_key, model=args.model, base_url=args.base_url,
                     timeout=args.timeout, max_output_tokens=args.max_tokens,
                     allow_loopback=args.allow_loopback, allow_private=args.allow_private)
    if not hasattr(provider, "stream"):
        print(f"{args.provider} cannot stream; time to first token needs streaming.", file=sys.stderr)
        return 2
    report = benchmark(provider, concurrency=[int(c) for c in args.concurrency.split(",") if c],
                       requests=args.requests, check_tools=not args.no_tools, note=args.note)
    text = json.dumps(report, indent=1)
    print(text)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
