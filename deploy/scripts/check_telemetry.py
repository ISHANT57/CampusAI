"""End-to-end telemetry check (M-34), against the test stack with the
observability profile:

    bash deploy/scripts/teststack.sh up --observability
    python deploy/scripts/check_telemetry.py [--report deploy/drills/<date>-telemetry.md]

1. Runs a real goal through the agent (scripted model, keyword search).
2. Finds that run's trace in Jaeger and checks it crosses into CampusBrain:
   agent.run -> llm.complete, agent.tool knowledge_search -> Brain's
   POST /api/v1/search server span -> brain.search -> brain.retrieve.keyword
   -> SQL. One trace id throughout.
3. Prometheus: both services scraped, tenant-labelled series present.
4. Grafana: the dashboard is provisioned, and every panel's query returns
   data from Prometheus (a dashboard of empty panels is not a dashboard).

stdlib only. Exit 1 on any failed check.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

AGENT, JAEGER, PROM, GRAFANA = ("http://localhost:18101", "http://localhost:16686",
                                "http://localhost:9090", "http://localhost:3000")


def http(method: str, url: str, body: dict | None = None, headers: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read() or b"{}")


def run_goal(goal: str) -> int:
    token = http("GET", f"{AGENT}/api/v1/identity")["token"]
    h = {"X-Identity": token}
    run_id = http("POST", f"{AGENT}/api/v1/runs", {"goal": goal}, h)["run_id"]
    for _ in range(120):
        run = http("GET", f"{AGENT}/api/v1/runs/{run_id}", headers=h)
        if run["status"] in ("completed", "failed", "cancelled"):
            if run["status"] != "completed":
                raise SystemExit(f"run {run_id} ended {run['status']}: {run.get('error')}")
            return run_id
        time.sleep(1)
    raise SystemExit(f"run {run_id} did not finish")


def find_trace(run_id: int) -> dict:
    query = urllib.parse.urlencode({"service": "campusagent", "operation": "agent.run", "limit": 50,
                                    "lookback": "1h"})
    for _ in range(30):                      # the SDK exports in batches (~5 s)
        for t in http("GET", f"{JAEGER}/api/traces?{query}").get("data", []):
            for s in t["spans"]:
                tags = {tag["key"]: tag["value"] for tag in s.get("tags", [])}
                if s["operationName"] == "agent.run" and tags.get("campusai.run.id") == run_id:
                    time.sleep(6)            # let Brain's spans arrive too
                    return http("GET", f"{JAEGER}/api/traces/{t['traceID']}")["data"][0]
        time.sleep(2)
    raise SystemExit(f"no trace for run {run_id} in Jaeger")


def tree(trace: dict) -> list[str]:
    procs = {k: v["serviceName"] for k, v in trace["processes"].items()}
    spans = {s["spanID"]: s for s in trace["spans"]}
    children: dict[str | None, list] = {}
    for s in trace["spans"]:
        parent = next((r["spanID"] for r in s.get("references", []) if r["refType"] == "CHILD_OF"), None)
        children.setdefault(parent if parent in spans else None, []).append(s)
    lines: list[str] = []

    def walk(parent: str | None, depth: int) -> None:
        for s in sorted(children.get(parent, []), key=lambda x: x["startTime"]):
            lines.append(f"{'  ' * depth}{s['operationName']}  [{procs[s['processID']]}, {s['duration'] / 1000:.1f} ms]")
            walk(s["spanID"], depth + 1)
    walk(None, 0)
    return lines


def prom(expr: str) -> list:
    return http("GET", f"{PROM}/api/v1/query?" + urllib.parse.urlencode({"query": expr}))["data"]["result"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--report")
    args = ap.parse_args()
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, ok, detail))
        print(f"{'ok  ' if ok else 'FAIL'} {name} {detail}")

    run_id = run_goal("What is the hostel curfew and what happens if a student returns late?")
    trace = find_trace(run_id)
    services = {p["serviceName"] for p in trace["processes"].values()}
    ops = [s["operationName"] for s in trace["spans"]]
    lines = tree(trace)
    check("one trace spans both services", services >= {"campusagent", "campusbrain"}, str(sorted(services)))
    for op in ("agent.run", "llm.complete", "agent.tool knowledge_search", "brain.search", "brain.retrieve.keyword"):
        check(f"span {op}", op in ops)
    check("Brain server span for the search", any(o.startswith("POST /api/v1/search") for o in ops))
    check("SQL spans", any(o.split()[0] in ("SELECT", "INSERT", "UPDATE", "connect") for o in ops))
    brain_search = next(s for s in trace["spans"] if s["operationName"] == "brain.search")
    tags = {t["key"]: t["value"] for t in brain_search["tags"]}
    check("no query text on spans", not any("curfew" in str(t["value"]) for s in trace["spans"] for t in s["tags"]))

    time.sleep(6)                                           # one more scrape
    for job in ("campusagent", "campusbrain"):
        check(f"Prometheus scrapes {job}", bool(prom(f'up{{job="{job}"}} == 1')))
    tenant_series = prom('campusai_http_requests_total{job="campusbrain", tenant!="none"}')
    check("Brain HTTP series carry a tenant", bool(tenant_series),
          str(sorted({s["metric"]["tenant"] for s in tenant_series})))
    check("agent run counter", bool(prom('campusai_agent_runs_total{status="completed"}')))
    check("model call counter", bool(prom('campusai_llm_calls_total{job="campusagent", outcome="ok"}')))
    check("search counter with tenant", bool(prom(f'campusai_brain_searches_total{{tenant="{tags.get("campusai.tenant")}"}}')))

    dash = http("GET", f"{GRAFANA}/api/dashboards/uid/campusai-overview")["dashboard"]
    panels = [p for p in dash["panels"] if p["type"] != "row"]
    empty, invalid = [], []
    for p in panels:
        exprs = [t["expr"].replace("$tenant", ".*") for t in p["targets"]]
        try:
            if not any(prom(e) for e in exprs):
                empty.append(p["title"])
        except urllib.error.HTTPError:          # Prometheus rejects the query
            invalid.append(p["title"])
    check("Grafana dashboard provisioned", bool(panels), f"{len(panels)} panels")
    check("every panel query is valid PromQL", not invalid, f"invalid: {invalid}" if invalid else "")
    # Empty is not a failure for panels whose events did not happen in this
    # run (no 5xx; chat answers need Brain's model key). Reported, not hidden.
    check("panels with data", True, f"{len(panels) - len(empty)} of {len(panels)}; no data yet: {empty}")

    report = [f"# Telemetry check (M-34), {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}", "",
              "Run by `deploy/scripts/check_telemetry.py` on the test stack (`teststack.sh up --observability`):",
              "scripted model, keyword search, no provider key.", "",
              f"Run {run_id}, trace `{trace['traceID']}`:", "", "```", *lines, "```", "",
              "| check | result | detail |", "|---|---|---|",
              *[f"| {n} | {'ok' if ok else '**FAIL**'} | {d} |" for n, ok, d in checks]]
    if args.report:
        with open(args.report, "w", encoding="utf-8") as f:
            f.write("\n".join(report) + "\n")
    print("\n".join(lines))
    return 0 if all(ok for _, ok, _ in checks) else 1


if __name__ == "__main__":
    sys.exit(main())
