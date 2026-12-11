"""One eval command for the platform, and the CI regression gate (M-33).

    python eval/evalctl.py run [--suite agent|brain|all]       measure, then check
    python eval/evalctl.py check [--suite ...]                 check saved metrics only
    python eval/evalctl.py baseline --suite agent              accept the current metrics

`run` asks each service for its metrics as one flat JSON object
(campusagent: `cli.py eval-metrics`; campusbrain: `scripts/eval_metrics.py`),
saves them under eval/out/, and compares them with eval/baselines/<suite>.json
using the rules in eval/gates.json. Any rule broken: exit 1.

Each suite runs in its own service's folder with the current Python, so that
interpreter needs that service's dependencies (CI runs each suite in its own
job). Standard library only: this file must run before anything is installed.

Rules (gates.json), one per metric:
  {"metric": m, "kind": k, "better": "higher"}   fail if current < baseline - tolerance
  {"metric": m, "kind": k, "better": "lower"}    fail if current > baseline * (1 + ratio) + slack
  {"metric": m, "kind": k, "max": n}             fail if current > n, whatever the baseline
  {"metric": m, "kind": k, "min": n}             fail if current < n
  "tolerance" (absolute), "ratio" and "slack" default to 0. A metric the
  run did not produce fails unless the rule says "optional": true.

A metric better than its baseline passes and is listed as an improvement:
accept it with `baseline` (and commit the file) so it becomes the new floor.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
GATES = HERE / "gates.json"
BASELINES = HERE / "baselines"
OUT = HERE / "out"

SUITES = {
    "agent": {"cwd": ROOT / "campusagent" / "backend", "cmd": ["cli.py", "eval-metrics"]},
    "brain": {"cwd": ROOT / "campusbrain" / "backend", "cmd": ["scripts/eval_metrics.py"]},
}


@dataclass
class Verdict:
    metric: str
    kind: str
    status: str          # "pass", "fail", "improved", "skipped"
    current: object
    baseline: object
    why: str = ""


def measure(suite: str) -> dict:
    spec = SUITES[suite]
    proc = subprocess.run([sys.executable, *spec["cmd"]], cwd=spec["cwd"], capture_output=True, text=True,
                          check=False)
    if proc.returncode != 0:
        raise SystemExit(f"{suite}: metrics command failed ({proc.returncode})\n{proc.stderr[-3000:]}")
    out = proc.stdout
    try:
        return json.loads(out[out.index("{"): out.rindex("}") + 1])
    except ValueError as e:
        raise SystemExit(f"{suite}: no JSON object in the metrics output\n{out[-2000:]}") from e


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def judge(rule: dict, current: dict, baseline: dict) -> Verdict:
    m, kind = rule["metric"], rule.get("kind", "quality")
    cur, base = current.get(m), baseline.get(m)
    if cur is None:
        if rule.get("optional"):
            return Verdict(m, kind, "skipped", None, base, "not produced by this run")
        return Verdict(m, kind, "fail", None, base, "missing from this run")
    c = _num(cur)
    if c is None:
        return Verdict(m, kind, "fail", cur, base, "not a number")
    if "max" in rule and c > rule["max"]:
        return Verdict(m, kind, "fail", cur, base, f"above the limit {rule['max']}")
    if "min" in rule and c < rule["min"]:
        return Verdict(m, kind, "fail", cur, base, f"below the limit {rule['min']}")
    better = rule.get("better")
    if better is None:
        return Verdict(m, kind, "pass", cur, base)
    b = _num(base)
    if b is None:
        return Verdict(m, kind, "fail", cur, base, "no baseline: run `evalctl.py baseline`")
    if better == "higher":
        floor = b - rule.get("tolerance", 0.0)
        if c < floor:
            return Verdict(m, kind, "fail", cur, base, f"dropped below {floor:g}")
        return Verdict(m, kind, "improved" if c > b else "pass", cur, base)
    ceiling = b * (1 + rule.get("ratio", 0.0)) + rule.get("slack", 0.0) + rule.get("tolerance", 0.0)
    if c > ceiling:
        return Verdict(m, kind, "fail", cur, base, f"rose above {ceiling:g}")
    return Verdict(m, kind, "improved" if c < b else "pass", cur, base)


def rules_for(suite: str) -> list[dict]:
    rules = json.loads(GATES.read_text(encoding="utf-8"))["rules"]
    return [r for r in rules if r["metric"].startswith(suite + ".")]


def check(suite: str, current: dict) -> list[Verdict]:
    path = BASELINES / f"{suite}.json"
    baseline = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    return [judge(r, current, baseline) for r in rules_for(suite)]


def render(suite: str, verdicts: list[Verdict]) -> str:
    icon = {"pass": "ok", "improved": "better", "fail": "FAIL", "skipped": "skipped"}
    lines = [f"### eval gate: {suite}", "", "| result | kind | metric | current | baseline | note |",
             "|---|---|---|---|---|---|"]
    for v in sorted(verdicts, key=lambda v: (v.status != "fail", v.kind, v.metric)):
        lines.append(f"| {icon[v.status]} | {v.kind} | `{v.metric}` | {v.current} | {v.baseline} | {v.why} |")
    failed = sum(v.status == "fail" for v in verdicts)
    improved = sum(v.status == "improved" for v in verdicts)
    lines += ["", f"{len(verdicts)} rules, {failed} failed, {improved} improved."]
    return "\n".join(lines) + "\n"


def _suites(arg: str) -> list[str]:
    return list(SUITES) if arg == "all" else [arg]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    for name in ("run", "check", "baseline"):
        p = sub.add_parser(name)
        p.add_argument("--suite", choices=[*SUITES, "all"], default="all")
        p.add_argument("--metrics", type=Path, default=OUT, help="where metrics are saved (default eval/out)")
    args = ap.parse_args(argv)

    failed = 0
    for suite in _suites(args.suite):
        saved = args.metrics / f"{suite}.json"
        if args.command == "run":
            current = measure(suite)
            saved.parent.mkdir(parents=True, exist_ok=True)
            saved.write_text(json.dumps(current, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        else:
            if not saved.exists():
                print(f"{suite}: no saved metrics at {saved}; run `evalctl.py run` first", file=sys.stderr)
                return 2
            current = json.loads(saved.read_text(encoding="utf-8"))

        if args.command == "baseline":
            BASELINES.mkdir(parents=True, exist_ok=True)
            (BASELINES / f"{suite}.json").write_text(json.dumps(current, indent=1, sort_keys=True) + "\n",
                                                    encoding="utf-8")
            print(f"{suite}: baseline updated from {saved}")
            continue

        verdicts = check(suite, current)
        report = render(suite, verdicts)
        print(report)
        if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(summary, "a", encoding="utf-8") as f:
                f.write(report + "\n")
        failed += sum(v.status == "fail" for v in verdicts)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
