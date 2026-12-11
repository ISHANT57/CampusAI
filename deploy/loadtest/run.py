"""Load tests at 10/25/50/100 VUs (M-36), with the hardware reported.

    bash deploy/scripts/teststack.sh up --observability
    python deploy/loadtest/run.py [--levels 10,25,50,100] [--duration 60s] [--workloads agent,brain]
                                  [--report deploy/loadtest/results/<date>.md]

k6 (grafana/k6:0.53.0) runs inside the test stack's network against the
services directly. For every level it also samples `docker stats` (CPU and
memory per container) and Prometheus (run slots, queue depth), and waits for
the agent's queue to drain before the next level, so levels do not overlap.

The model is the scripted one (deploy/mockllm, ~400 ms per call): these
numbers measure CampusAI itself, its database, queue and HTTP paths, not a
provider. stdlib only.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import threading
import time
import urllib.parse
import urllib.request

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
LOADTEST = os.path.join(ROOT, "deploy", "loadtest")
OUT = os.path.join(LOADTEST, "out")
ENV_FILE = os.path.join(ROOT, "deploy", "backups", "test", ".env.test")
PROJECT, NETWORK = "campusai-test", "campusai-test_default"
PROM, MOCK = "http://localhost:9090", "http://localhost:18434"
CONTAINERS = ["agent", "brain", "postgres", "mockllm", "qdrant"]


def sh(*args: str) -> str:
    return subprocess.run(args, check=True, capture_output=True, text=True).stdout


def prom(expr: str) -> float | None:
    try:
        with urllib.request.urlopen(f"{PROM}/api/v1/query?" + urllib.parse.urlencode({"query": expr}), timeout=10) as r:
            result = json.load(r)["data"]["result"]
        return float(result[0]["value"][1]) if result else None
    except Exception:  # noqa: BLE001
        return None


def hardware() -> dict:
    info: dict = {"host_os": platform.platform()}
    if os.name == "nt":
        ps = ("$c=Get-CimInstance Win32_Processor; $m=Get-CimInstance Win32_ComputerSystem; "
              "\"$($c[0].Name.Trim())|$(($c|Measure-Object NumberOfCores -Sum).Sum)|"
              "$(($c|Measure-Object NumberOfLogicalProcessors -Sum).Sum)|$([math]::Round($m.TotalPhysicalMemory/1GB,1))\"")
        cpu, cores, threads, ram = sh("powershell", "-NoProfile", "-Command", ps).strip().split("|")
        info.update(host_cpu=cpu, host_cores=int(cores), host_threads=int(threads), host_ram_gb=float(ram))
    d = json.loads(sh("docker", "info", "--format", "{{json .}}"))
    info.update(docker_vm_cpus=d.get("NCPU"), docker_vm_ram_gb=round(d.get("MemTotal", 0) / 1024**3, 1),
                docker_os=d.get("OperatingSystem"), docker_kernel=d.get("KernelVersion"),
                docker_version=d.get("ServerVersion"))
    return info


class StatsSampler(threading.Thread):
    """`docker stats` every few seconds: peak CPU% and memory per container."""

    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.stop = threading.Event()
        self.peak: dict[str, dict] = {}

    def run(self) -> None:
        names = [f"{PROJECT}-{c}-1" for c in CONTAINERS]
        while not self.stop.is_set():
            try:
                for line in sh("docker", "stats", "--no-stream", "--format", "{{json .}}", *names).splitlines():
                    s = json.loads(line)
                    name = s["Name"].removeprefix(f"{PROJECT}-").removesuffix("-1")
                    cpu = float(s["CPUPerc"].rstrip("%"))
                    mem = s["MemUsage"].split("/")[0].strip()
                    p = self.peak.setdefault(name, {"cpu_pct": 0.0, "mem": mem})
                    if cpu > p["cpu_pct"]:
                        p["cpu_pct"] = cpu
                    p["mem"] = mem
            except Exception:  # noqa: BLE001
                pass
            self.stop.wait(3)


def drain(timeout: float = 300) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if (prom("campusai_agent_runs_queued") or 0) == 0 and (prom("campusai_agent_run_slots_in_use") or 0) == 0:
            time.sleep(5)
            return
        time.sleep(3)


def service_key() -> str:
    with open(ENV_FILE, encoding="utf-8") as f:
        for line in f:
            if line.startswith("KNOWLEDGE_BASE_API_KEY="):
                return line.split("=", 1)[1].strip()
    raise SystemExit("no service key in the test stack's env file: run teststack.sh up first")


def run_level(workload: str, vus: int, duration: str, key: str) -> dict:
    os.makedirs(OUT, exist_ok=True)
    summary = f"/scripts/out/{workload}-{vus}.json"
    urllib.request.urlopen(urllib.request.Request(f"{MOCK}/_stats/reset", data=b"{}", method="POST"), timeout=5)
    sampler = StatsSampler()
    sampler.start()
    t0 = time.time()
    proc = subprocess.run(
        ["docker", "run", "--rm", "--network", NETWORK, "-v", f"{LOADTEST}:/scripts",
         "-e", f"WORKLOAD={workload}", "-e", f"VUS={vus}", "-e", f"DURATION={duration}",
         "-e", f"SERVICE_KEY={key}", "grafana/k6:0.53.0", "run", "--quiet", "--no-color",
         "--summary-export", summary, "/scripts/load.js"],
        capture_output=True, text=True)
    elapsed = time.time() - t0
    window = f"{int(elapsed) + 5}s"
    sampler.stop.set()
    sampler.join()
    with open(os.path.join(OUT, f"{workload}-{vus}.json"), encoding="utf-8") as f:
        metrics = json.load(f)["metrics"]
    return {"workload": workload, "vus": vus, "seconds": round(elapsed, 1), "k6_exit": proc.returncode,
            "metrics": metrics, "containers": sampler.peak,
            "max_slots_in_use": prom(f"max_over_time(campusai_agent_run_slots_in_use[{window}])"),
            "max_queued": prom(f"max_over_time(campusai_agent_runs_queued[{window}])"),
            "stderr_tail": proc.stderr[-400:] if proc.returncode else ""}


def _m(metrics: dict, name: str, stat: str) -> float | None:
    m = metrics.get(name)
    if not m:
        return None
    return m.get(stat)


def fmt(v: float | None, unit: str = "", digits: int = 0) -> str:
    return "–" if v is None else f"{v:.{digits}f}{unit}"


def report(levels: list[dict], hw: dict, duration: str) -> str:
    lines = [f"# Load test (M-36), {time.strftime('%Y-%m-%d', time.gmtime())}", "",
             "Run by `deploy/loadtest/run.py`: k6 inside the test stack's network (`teststack.sh up "
             f"--observability`), {duration} of constant VUs per level, levels run one after another with the "
             "agent's queue drained in between.", "",
             "## Hardware", "",
             "| | |", "|---|---|",
             *[f"| {k} | {v} |" for k, v in hw.items()], "",
             "All services share the Docker VM above; k6 runs in it too. One agent process (one uvicorn worker, "
             "8 run slots, queue up to 200), one Brain process, Postgres 16, no resource limits. The model is "
             "the scripted server at ~400 ms per call (3 calls per run), so a run's floor is about 1.5 s plus "
             "polling: these figures measure CampusAI, not a provider.", ""]
    agent = [lv for lv in levels if lv["workload"] == "agent"]
    if agent:
        lines += ["## Agent: start a goal and follow it to the end", "",
                  "| VUs | runs done | runs/min | run p50 | run p95 | failed | rejected | unfinished | POST /runs p95 | "
                  "GET /runs/{id} p95 | HTTP errors | max slots | max queue | agent CPU peak | Postgres CPU peak |",
                  "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for lv in agent:
            m = lv["metrics"]
            done = (_m(m, "runs_completed", "count") or 0)
            lines.append("| " + " | ".join([
                str(lv["vus"]), fmt(done), fmt(done / lv["seconds"] * 60, "", 1),
                fmt(_m(m, "run_seconds", "med") and _m(m, "run_seconds", "med") / 1000, " s", 1),
                fmt(_m(m, "run_seconds", "p(95)") and _m(m, "run_seconds", "p(95)") / 1000, " s", 1),
                fmt(_m(m, "runs_failed", "count") or 0), fmt(_m(m, "runs_rejected", "count") or 0),
                fmt(_m(m, "runs_not_finished", "count") or 0),
                fmt(_m(m, "http_req_duration{name:POST /runs}", "p(95)"), " ms"),
                fmt(_m(m, "http_req_duration{name:GET /runs/{id}}", "p(95)"), " ms"),
                fmt((_m(m, "http_req_failed", "value") or 0) * 100, "%", 2),
                fmt(lv["max_slots_in_use"]), fmt(lv["max_queued"]),
                fmt(lv["containers"].get("agent", {}).get("cpu_pct"), "%"),
                fmt(lv["containers"].get("postgres", {}).get("cpu_pct"), "%"),
            ]) + " |")
        lines.append("")
    brain = [lv for lv in levels if lv["workload"] == "brain"]
    if brain:
        lines += ["## CampusBrain: keyword search with a service key", "",
                  "| VUs | requests/s | p50 | p95 | p99 | max | errors | Brain CPU peak | Postgres CPU peak |",
                  "|---|---|---|---|---|---|---|---|---|"]
        for lv in brain:
            m = lv["metrics"]
            key = "http_req_duration{name:POST /search}"
            lines.append("| " + " | ".join([
                str(lv["vus"]), fmt(_m(m, "http_reqs", "rate"), "", 1),
                fmt(_m(m, key, "med"), " ms", 1), fmt(_m(m, key, "p(95)"), " ms", 1),
                fmt(_m(m, key, "p(99)"), " ms", 1), fmt(_m(m, key, "max"), " ms"),
                fmt((_m(m, "http_req_failed{name:POST /search}", "value") or 0) * 100, "%", 2),
                fmt(lv["containers"].get("brain", {}).get("cpu_pct"), "%"),
                fmt(lv["containers"].get("postgres", {}).get("cpu_pct"), "%"),
            ]) + " |")
        lines.append("")
    lines += ["Peak memory per container at the end of each level, and the raw k6 summaries, are in "
              "`deploy/loadtest/out/` (not committed).", ""]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--levels", default="10,25,50,100")
    ap.add_argument("--workloads", default="agent,brain")
    ap.add_argument("--duration", default="60s")
    ap.add_argument("--report")
    args = ap.parse_args()
    key = service_key()
    hw = hardware()
    print(json.dumps(hw, indent=1), flush=True)
    levels = []
    for workload in args.workloads.split(","):
        for vus in [int(v) for v in args.levels.split(",")]:
            drain()
            print(f"== {workload} {vus} VUs", flush=True)
            lv = run_level(workload, vus, args.duration, key)
            print(json.dumps({k: v for k, v in lv.items() if k != "metrics"}, default=str), flush=True)
            levels.append(lv)
    with open(os.path.join(OUT, "levels.json"), "w", encoding="utf-8") as f:
        json.dump({"hardware": hw, "levels": levels}, f, indent=1, default=str)
    text = report(levels, hw, args.duration)
    print(text)
    if args.report:
        os.makedirs(os.path.dirname(args.report), exist_ok=True)
        with open(args.report, "w", encoding="utf-8") as f:
            f.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
