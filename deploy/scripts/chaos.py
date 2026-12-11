"""Failure-injection experiments (M-35) against the test stack.

    bash deploy/scripts/teststack.sh up --observability
    python deploy/scripts/chaos.py [--only db,qdrant,...] [--report deploy/drills/<date>-failure-experiments.md]

Each experiment states its hypothesis BEFORE injecting the fault, records
what was observed, and gives a verdict: `held` (the system behaved as the
hypothesis says), or `finding` (it did not; the report says how). Faults
are real: containers are stopped and SIGKILLed, the model server hangs or
errors (deploy/mockllm fault controls), clients drop connections.

stdlib only. Containers are the test stack's (project campusai-test).
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import http.client
import json
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

AGENT, BRAIN, MOCK, PROM = ("http://localhost:18101", "http://localhost:18100",
                            "http://localhost:18434", "http://localhost:9090")
PROJECT = "campusai-test"
TERMINAL = {"completed", "failed", "cancelled"}


# --- plumbing -------------------------------------------------------------------

def call(method: str, url: str, body: dict | None = None, headers: dict | None = None,
         timeout: float = 30) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}
    except (urllib.error.URLError, ConnectionError, TimeoutError, http.client.HTTPException) as e:
        return 0, {"error": f"{type(e).__name__}: {e}"}


def docker(*args: str) -> None:
    subprocess.run(["docker", *args], check=True, capture_output=True)


def container(service: str) -> str:
    return f"{PROJECT}-{service}-1"


def faults(**kw) -> None:
    status, _ = call("POST", f"{MOCK}/_faults", {"latency_ms": 400, "jitter_ms": 100, "error_rate": 0.0,
                                                  "error_status": 503, "hang_s": 0, "drop_stream_after": 0, **kw})
    assert status == 200, "mock model fault controls unreachable"


def prom_value(expr: str) -> float:
    _, body = call("GET", f"{PROM}/api/v1/query?" + urllib.parse.urlencode({"query": expr}))
    result = body.get("data", {}).get("result", [])
    return sum(float(r["value"][1]) for r in result)


def wait_until(pred, timeout: float, every: float = 1.0) -> float | None:
    """Seconds until pred() is true, or None on timeout."""
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        try:
            if pred():
                return round(time.monotonic() - start, 1)
        except Exception:  # noqa: BLE001 - a probe may fail while things are down
            pass
        time.sleep(every)
    return None


class Client:
    def __init__(self) -> None:
        status, body = call("GET", f"{AGENT}/api/v1/identity")
        assert status == 200, body
        self.h = {"X-Identity": body["token"]}

    def create(self, goal: str = "What is the hostel curfew?", headers: dict | None = None) -> tuple[int, dict]:
        return call("POST", f"{AGENT}/api/v1/runs", {"goal": goal}, {**self.h, **(headers or {})})

    def get(self, run_id: int) -> dict:
        return call("GET", f"{AGENT}/api/v1/runs/{run_id}", headers=self.h)[1]

    def wait(self, run_id: int, timeout: float = 120) -> dict:
        end = time.monotonic() + timeout
        run: dict = {}
        while time.monotonic() < end:
            run = self.get(run_id)
            if run.get("status") in TERMINAL:
                return run
            time.sleep(1)
        return run


def healthy_stack() -> None:
    faults()
    for name in ("postgres", "qdrant", "agent", "brain", "mockllm"):
        subprocess.run(["docker", "start", container(name)], capture_output=True)
    assert wait_until(lambda: call("GET", f"{AGENT}/health")[0] == 200
                      and call("GET", f"{BRAIN}/health/ready")[0] == 200, 120) is not None, "stack not healthy"
    c = Client()
    status, body = c.create("Warm-up: what is the hostel curfew?")
    assert status == 202, body
    assert c.wait(body["run_id"])["status"] == "completed", "warm-up run did not complete"


# --- experiments --------------------------------------------------------------------

def exp_db() -> dict:
    hypothesis = ("Postgres stopped for 20 s while runs are in flight: the APIs answer quickly with an error "
                  "(no hang), liveness stays up, readiness reports the database; after it returns, new runs "
                  "work without restarting anything, and the in-flight runs end (completed, or failed with a "
                  "message) rather than staying `running`.")
    faults(latency_ms=1500, jitter_ms=0)
    c = Client()
    ids = [c.create()[1]["run_id"] for _ in range(3)]
    time.sleep(2)
    docker("stop", "-t", "5", container("postgres"))
    t0 = time.monotonic()
    during = {
        "POST /runs": c.create()[0],
        "agent /health": call("GET", f"{AGENT}/health")[0],
        "agent /health/deps (HTTP, body status)": (lambda r: [r[0], r[1].get("status")])(call("GET", f"{AGENT}/health/deps")),
        "brain /ready": call("GET", f"{BRAIN}/health/ready")[0],
    }
    t_post = time.monotonic()
    call("POST", f"{AGENT}/api/v1/runs", {"goal": "x"}, c.h, timeout=30)
    slowest_error_s = round(time.monotonic() - t_post, 2)
    time.sleep(max(0, 20 - (time.monotonic() - t0)))
    docker("start", container("postgres"))
    recovered_s = wait_until(lambda: c.create()[0] == 202, 90)
    faults()
    finals = {i: c.wait(i, timeout=240) for i in ids}   # stale after 120 s, reaper every 30 s
    stuck = [i for i, r in finals.items() if r.get("status") not in TERMINAL]
    status, body = c.create("After the outage: what is the hostel curfew?")
    after = c.wait(body["run_id"])["status"] if status == 202 else f"HTTP {status}"
    observed = {"during outage (HTTP status)": during, "error response time (s)": slowest_error_s,
                "seconds from restart to runs accepted": recovered_s,
                "in-flight runs": {i: (r.get("status"), (r.get("error") or "")[:90]) for i, r in finals.items()},
                "new run after recovery": after}
    held = (during["agent /health"] == 200 and during["POST /runs"] >= 500 and during["brain /ready"] == 503
            and slowest_error_s < 10 and recovered_s is not None and not stuck and after == "completed")
    return {"name": "Database outage", "hypothesis": hypothesis, "observed": observed,
            "verdict": "held" if held else "finding", "stuck": stuck}


def exp_qdrant() -> dict:
    hypothesis = ("Qdrant stopped: Brain's readiness reports it, liveness stays up, and agent runs still "
                  "complete because keyword search does not touch Qdrant (graceful degradation). Readiness "
                  "recovers when it returns.")
    c = Client()
    docker("stop", "-t", "5", container("qdrant"))
    ready = call("GET", f"{BRAIN}/health/ready")
    status, body = c.create("During the Qdrant outage: what is the hostel curfew?")
    run = c.wait(body["run_id"]) if status == 202 else {"status": f"HTTP {status}"}
    docker("start", container("qdrant"))
    back_s = wait_until(lambda: call("GET", f"{BRAIN}/health/ready")[0] == 200, 60)
    observed = {"brain /ready": [ready[0], ready[1].get("checks")], "brain /health": call("GET", f"{BRAIN}/health")[0],
                "agent run during outage": run.get("status"), "seconds until ready again": back_s}
    held = ready[0] == 503 and run.get("status") == "completed" and back_s is not None
    return {"name": "Vector store outage", "hypothesis": hypothesis, "observed": observed,
            "verdict": "held" if held else "finding"}


def exp_provider_errors() -> dict:
    hypothesis = ("The model returns 503 on 30% of requests: transient errors are retried, most runs "
                  "complete, and any that fail end with a clear provider error, never a hang.")
    retries_before = prom_value('sum(campusai_llm_calls_total{job="campusagent",outcome="transient"})')
    faults(error_rate=0.3)
    c = Client()
    ids = [c.create()[1]["run_id"] for _ in range(10)]
    finals = [c.wait(i, timeout=90) for i in ids]
    faults()
    time.sleep(6)
    retried = prom_value('sum(campusai_llm_calls_total{job="campusagent",outcome="transient"})') - retries_before
    by_status: dict[str, int] = {}
    for r in finals:
        by_status[r.get("status", "?")] = by_status.get(r.get("status", "?"), 0) + 1
    errors = sorted({(r.get("error") or "")[:100] for r in finals if r.get("status") == "failed"})
    observed = {"runs": by_status, "transient model errors seen (Prometheus)": int(retried),
                "failure messages": errors}
    held = sum(by_status.get(s, 0) for s in TERMINAL) == 10 and by_status.get("completed", 0) >= 6
    return {"name": "Model errors (30% 503)", "hypothesis": hypothesis, "observed": observed,
            "verdict": "held" if held else "finding"}


def exp_provider_hang() -> dict:
    hypothesis = ("The model hangs past the 15 s timeout: each call gives up at the timeout and is retried "
                  "once, the run fails with a timeout message in about two timeouts, the circuit opens after "
                  "5 consecutive failures so later runs fail fast instead of waiting, and once the model is "
                  "back (and the 30 s reset passes) runs complete again.")
    faults(hang_s=25)
    c = Client()
    t0 = time.monotonic()
    first = [c.create()[1]["run_id"] for _ in range(3)]
    finals = [c.wait(i, timeout=120) for i in first]
    hung_s = round(time.monotonic() - t0, 1)
    t1 = time.monotonic()
    status, body = c.create()
    fast = c.wait(body["run_id"], timeout=60) if status == 202 else {"status": f"HTTP {status}"}
    fast_s = round(time.monotonic() - t1, 1)
    faults()
    time.sleep(32)
    status, body = c.create("After the model recovered: what is the hostel curfew?")
    after = c.wait(body["run_id"]).get("status") if status == 202 else f"HTTP {status}"
    observed = {"3 concurrent runs against a hung model": [(r.get("status"), (r.get("error") or "")[:80]) for r in finals],
                "seconds until all 3 ended": hung_s,
                "next run (circuit open?)": (fast.get("status"), (fast.get("error") or "")[:100]),
                "seconds for that run to end": fast_s, "run after recovery": after}
    held = (all(r.get("status") == "failed" for r in finals) and hung_s < 75 and fast.get("status") == "failed"
            and fast_s < 10 and after == "completed")
    return {"name": "Model hang (timeout)", "hypothesis": hypothesis, "observed": observed,
            "verdict": "held" if held else "finding"}


def exp_worker_crash() -> dict:
    hypothesis = ("The agent process is SIGKILLed mid-run (no graceful shutdown): after it restarts, the "
                  "interrupted trial runs are resumed from their trace and complete within the lease expiry (120 s) plus a "
                  "reaper interval (30 s in the test stack); none stays `running`.")
    faults(latency_ms=3000, jitter_ms=0)
    c = Client()
    ids = [c.create()[1]["run_id"] for _ in range(3)]
    time.sleep(4)
    before = {i: c.get(i).get("status") for i in ids}
    docker("kill", "-s", "KILL", container("agent"))
    docker("start", container("agent"))
    wait_until(lambda: call("GET", f"{AGENT}/health")[0] == 200, 90)
    faults()
    t0 = time.monotonic()
    done_s = wait_until(lambda: all(c.get(i).get("status") in TERMINAL for i in ids), 300, every=3)
    finals = {i: c.get(i) for i in ids}
    observed = {"status when killed": before,
                "after restart": {i: (r.get("status"), (r.get("error") or "")[:80]) for i, r in finals.items()},
                "seconds from restart until all ended": done_s if done_s is not None else "> 300 (still running)",
                "elapsed": round(time.monotonic() - t0, 1)}
    held = done_s is not None and all(r.get("status") == "completed" for r in finals.values())
    return {"name": "Worker crash (SIGKILL)", "hypothesis": hypothesis, "observed": observed,
            "verdict": "held" if held else "finding", "ids": ids}


def _sse(path: str, headers: dict, *, read_events: int | None, drop_before_reading: bool = False) -> list[dict]:
    """Read up to `read_events` SSE events (None = to the end), then drop the
    connection without a goodbye."""
    conn = http.client.HTTPConnection("localhost", 18101, timeout=60)
    conn.request("GET", path, headers={**headers, "Accept": "text/event-stream"})
    resp = conn.getresponse()
    if resp.status != 200:
        conn.close()
        return [{"http": resp.status}]
    events: list[dict] = []
    if drop_before_reading:
        conn.sock.close()
        return events
    current: dict = {}
    while read_events is None or len(events) < read_events:
        line = resp.fp.readline().decode()
        if not line:
            break
        line = line.rstrip("\n")
        if not line:
            if current:
                events.append(current)
                if current.get("event") == "done":
                    break
            current = {}
        elif line.startswith(("event:", "id:", "data:")):
            key, _, value = line.partition(":")
            current[key] = value.strip()
    conn.sock.close()                          # abrupt: no reading to the end
    return events


def exp_sse() -> dict:
    hypothesis = ("A client watching a run drops its connection (twice mid-stream, and once before reading "
                  "anything), then reconnects with Last-Event-ID: it gets every step exactly once and the final "
                  "result, and no stream slot is left held.")
    faults(latency_ms=1200, jitter_ms=0)
    c = Client()
    run_id = c.create()[1]["run_id"]
    path = f"/api/v1/runs/{run_id}/events"
    first = _sse(path, c.h, read_events=2)
    last = max((int(e["id"]) for e in first if "id" in e), default=-1)
    _sse(path, {**c.h, "Last-Event-ID": str(last)}, read_events=None, drop_before_reading=True)
    second = _sse(path, {**c.h, "Last-Event-ID": str(last)}, read_events=2)
    last2 = max([last] + [int(e["id"]) for e in second if "id" in e])
    rest = _sse(path, {**c.h, "Last-Event-ID": str(last2)}, read_events=None)
    faults()
    ids = [int(e["id"]) for e in first + second + rest if "id" in e]
    run = c.wait(run_id)
    steps = len(run.get("steps", []))
    time.sleep(7)                               # a scrape after the streams closed
    open_streams = prom_value("campusai_agent_streams_open")
    observed = {"step ids received across 3 connections": ids, "steps in the run": steps,
                "duplicates": len(ids) - len(set(ids)), "got the final event": any(e.get("event") == "done" for e in rest),
                "open streams afterwards (gauge)": open_streams}
    held = (len(ids) == len(set(ids)) and sorted(ids) == list(range(len(ids))) and len(ids) == steps
            and observed["got the final event"] and open_streams == 0)
    return {"name": "Stream drop and resume (SSE)", "hypothesis": hypothesis, "observed": observed,
            "verdict": "held" if held else "finding"}


def exp_duplicates() -> dict:
    hypothesis = ("Duplicate requests: a double-submitted goal (same identity, same body, 20 ms apart, as from "
                  "a double click or a client retry) starts ONE run when the client sends the same "
                  "Idempotency-Key; five concurrent cancels of one run all succeed and the run is cancelled once.")
    faults(latency_ms=1500, jitter_ms=0)
    c = Client()
    key = f"chaos-{time.time_ns()}"
    with cf.ThreadPoolExecutor(2) as pool:
        futs = [pool.submit(c.create, "Double submit: what is the hostel curfew?", {"Idempotency-Key": key})
                for _ in range(2)]
        time.sleep(0.02)
        results = [f.result() for f in futs]
    run_ids = sorted({b.get("run_id") for _, b in results})
    with cf.ThreadPoolExecutor(2) as pool:                         # no key: today's browser behaviour
        plain = [f.result() for f in [pool.submit(c.create, "No key: what is the hostel curfew?") for _ in range(2)]]
    status, body = c.create("Cancel me: what is the hostel curfew?")
    rid = body["run_id"]
    with cf.ThreadPoolExecutor(5) as pool:
        cancels = list(pool.map(lambda _: call("POST", f"{AGENT}/api/v1/runs/{rid}/cancel", {}, c.h)[0], range(5)))
    run = c.wait(rid, 30)
    faults()
    for i in run_ids + [b.get("run_id") for _, b in plain]:
        if i:
            c.wait(i, 60)
    cancelled_steps = sum(1 for s in run.get("steps", []) if s.get("kind") == "cancelled")
    observed = {"with the same Idempotency-Key": {"HTTP": [s for s, _ in results], "runs created": run_ids},
                "without a key": {"HTTP": [s for s, _ in plain], "runs created": len({b.get('run_id') for _, b in plain})},
                "5 concurrent cancels (HTTP)": cancels, "final status": run.get("status"),
                "cancel steps recorded": cancelled_steps}
    held = len(run_ids) == 1 and all(s == 200 for s in cancels) and run.get("status") == "cancelled"
    return {"name": "Duplicate requests", "hypothesis": hypothesis, "observed": observed,
            "verdict": "held" if held else "finding"}


EXPERIMENTS = {"db": exp_db, "qdrant": exp_qdrant, "errors": exp_provider_errors, "hang": exp_provider_hang,
               "crash": exp_worker_crash, "sse": exp_sse, "duplicates": exp_duplicates}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default=",".join(EXPERIMENTS))
    ap.add_argument("--report")
    args = ap.parse_args()
    results = []
    for key in args.only.split(","):
        healthy_stack()
        print(f"== {key}", flush=True)
        started = time.monotonic()
        try:
            r = EXPERIMENTS[key]()
        except Exception as e:  # noqa: BLE001 - an experiment that breaks is itself a result
            r = {"name": key, "hypothesis": "", "observed": {"harness error": f"{type(e).__name__}: {e}"},
                 "verdict": "error"}
        r["seconds"] = round(time.monotonic() - started)
        print(json.dumps(r, indent=1, default=str), flush=True)
        results.append(r)
    healthy_stack()

    if args.report:
        out = [f"# Failure-injection experiments (M-35), {time.strftime('%Y-%m-%d', time.gmtime())}", "",
               "Run by `deploy/scripts/chaos.py` on the test stack (`teststack.sh up --observability`): "
               "scripted model (400 ms per call unless an experiment changes it), keyword search, one agent "
               "process with 8 run slots, model timeout 15 s, 2 attempts per call, circuit opens after 5 "
               "consecutive failures for 30 s.", "",
               "| experiment | verdict | time |", "|---|---|---|",
               *[f"| {r['name']} | {r['verdict']} | {r['seconds']} s |" for r in results], ""]
        for r in results:
            out += [f"## {r['name']}: {r['verdict']}", "", f"**Hypothesis.** {r['hypothesis']}", "",
                    "**Observed.**", "", "```json", json.dumps(r["observed"], indent=1, default=str), "```", ""]
        with open(args.report, "w", encoding="utf-8") as f:
            f.write("\n".join(out))
    return 0 if all(r["verdict"] == "held" for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
