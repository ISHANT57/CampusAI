"""A scripted, OpenAI-compatible model server for tests of the whole stack.

NOT A MODEL. It answers in the two shapes the agent needs so a run goes the
full way through the system with no provider key and no cost:

  * tools offered and no tool result yet  -> a tool call: knowledge_search
    with the goal as the query (else the first tool offered)
  * otherwise                             -> a short final answer

Used by the telemetry check (M-34), the failure experiments (M-35) and the
load tests (M-36). The agent reaches it as an operator-configured local model
(HOSTED_PROVIDER=ollama, HOSTED_BASE_URL=http://mockllm:11434/v1,
HOSTED_ALLOW_PRIVATE=true): the same path a real Ollama takes (M-32).

FAULTS, for M-35, set at runtime (process-wide):

    POST /_faults {"latency_ms": 400, "jitter_ms": 100, "error_rate": 0.0,
                   "error_status": 503, "hang_s": 0, "drop_stream_after": 0}
    GET  /_faults        current settings
    GET  /_stats         requests by outcome since start (or the last reset)
    POST /_stats/reset

stdlib only: it runs on python:3.12-alpine with nothing installed.
"""

from __future__ import annotations

import json
import os
import random
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOCK = threading.Lock()
FAULTS = {
    "latency_ms": int(os.environ.get("MOCK_LATENCY_MS", "400")),
    "jitter_ms": int(os.environ.get("MOCK_JITTER_MS", "100")),
    "error_rate": 0.0,
    "error_status": 503,
    "hang_s": 0.0,
    "drop_stream_after": 0,
    "token_delay_ms": int(os.environ.get("MOCK_TOKEN_DELAY_MS", "10")),
}
STATS: dict[str, int] = {}
RNG = random.Random(int(os.environ.get("MOCK_SEED", "7")))

ANSWER = ("Based on the passages retrieved from the knowledge base, here is the answer to your question. "
          "The relevant policy is described in the documents above; the key points are summarised here "
          "with the sources cited so the answer can be checked.")


def _count(outcome: str) -> None:
    with LOCK:
        STATS[outcome] = STATS.get(outcome, 0) + 1


def _first_user(messages: list[dict]) -> str:
    for m in messages:
        if m.get("role") == "user":
            content = m.get("content") or ""
            return content if isinstance(content, str) else json.dumps(content)
    return "question"


def _decide(body: dict) -> dict:
    messages = body.get("messages") or []
    tools = body.get("tools") or []
    # A tool result arrives as a user-role message starting with the fence.
    # The system prompt describes the fence too, so it does not count.
    observed = any(m.get("role") != "system" and "<observation source=" in str(m.get("content") or "")
                   for m in messages)
    if tools and not observed:
        names = [t.get("function", {}).get("name") for t in tools]
        name = "knowledge_search" if "knowledge_search" in names else names[0]
        args = {"query": _first_user(messages)[:200]} if name == "knowledge_search" else {}
        return {"role": "assistant", "content": None, "tool_calls": [{
            "id": f"call_{RNG.randrange(10**9)}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}]}
    return {"role": "assistant", "content": ANSWER}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args) -> None:  # quiet: the stats endpoint is the log
        pass

    def _json(self, status: int, payload: dict) -> None:
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"{}")

    def do_GET(self) -> None:
        if self.path == "/health":
            return self._json(200, {"status": "ok"})
        if self.path == "/_faults":
            with LOCK:
                return self._json(200, dict(FAULTS))
        if self.path == "/_stats":
            with LOCK:
                return self._json(200, dict(STATS))
        if self.path in ("/v1/models", "/api/tags"):
            return self._json(200, {"object": "list", "data": [{"id": "mock", "object": "model"}]})
        self._json(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:
        if self.path == "/_faults":
            update = self._body()
            with LOCK:
                unknown = set(update) - set(FAULTS)
                if unknown:
                    return self._json(400, {"error": f"unknown fault(s): {sorted(unknown)}"})
                FAULTS.update(update)
                return self._json(200, dict(FAULTS))
        if self.path == "/_stats/reset":
            with LOCK:
                STATS.clear()
            return self._json(200, {})
        if self.path.rstrip("/").endswith("/chat/completions"):
            return self._complete(self._body())
        self._json(404, {"error": {"message": "not found"}})

    def _complete(self, body: dict) -> None:
        with LOCK:
            f = dict(FAULTS)
        if f["hang_s"]:
            _count("hang")
            time.sleep(float(f["hang_s"]))
        if f["error_rate"] and RNG.random() < float(f["error_rate"]):
            _count(f"error_{f['error_status']}")
            return self._json(int(f["error_status"]), {"error": {"message": "injected fault", "type": "mock"}})
        delay = max(0, f["latency_ms"] + RNG.randint(-f["jitter_ms"], f["jitter_ms"])) / 1000
        message = _decide(body)
        usage = {"prompt_tokens": sum(len(str(m.get("content") or "")) for m in body.get("messages", [])) // 4,
                 "completion_tokens": 48 if message.get("content") else 12}
        if not body.get("stream"):
            time.sleep(delay)
            _count("tool_call" if message.get("tool_calls") else "answer")
            return self._json(200, {"id": "mock", "object": "chat.completion", "model": body.get("model", "mock"),
                                    "choices": [{"index": 0, "message": message,
                                                 "finish_reason": "tool_calls" if message.get("tool_calls") else "stop"}],
                                    "usage": {**usage, "total_tokens": sum(usage.values())}})
        self._stream(message, usage, delay, f)

    def _stream(self, message: dict, usage: dict, delay: float, f: dict) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        time.sleep(delay)
        words = (message.get("content") or "").split()
        for i, word in enumerate(words):
            if f["drop_stream_after"] and i >= int(f["drop_stream_after"]):
                _count("stream_dropped")
                self.close_connection = True
                return
            chunk = {"choices": [{"index": 0, "delta": {"content": word + " "}}]}
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.flush()
            time.sleep(f["token_delay_ms"] / 1000)
        self.wfile.write(f"data: {json.dumps({'choices': [], 'usage': usage})}\n\ndata: [DONE]\n\n".encode())
        self.wfile.flush()
        _count("stream")
        self.close_connection = True


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "11434"))), Handler)
    server.daemon_threads = True
    print(f"mockllm listening on {server.server_address}", flush=True)
    server.serve_forever()
