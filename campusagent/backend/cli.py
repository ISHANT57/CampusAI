"""CampusBrain Agent CLI — the product for Phases D and E.

    python cli.py run "What is the minimum CGPA to keep my scholarship?"
    python cli.py run "..." --max-steps 5 --quiet
    python cli.py tools
    python cli.py runs --limit 5
    python cli.py trace 7

A terminal, not a browser: the loop will be rewritten many times before the
trace format settles, and a terminal iterates in seconds. The web UI is
deferred until there is something stable to render.

argparse, not Typer. Typer 0.12.5 mis-bound this file's parameters — it typed
`quiet: bool` as Click's `text`, so the body received the STRING "False",
which is truthy, and `--quiet` was permanently on. The whole live trace
vanished and only the final answer printed, with no error anywhere. That cost
more time to find than the flag parsing is worth. argparse is stdlib, infers
nothing from annotations, and cannot mis-bind.
"""

import argparse
import sys

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

# emoji=False: model ids contain colons (":free"), which rich would otherwise
# expand as emoji shortcodes and then fail to encode on a Windows console.
console = Console(emoji=False)


def _render(kind: str, payload: dict) -> None:
    """Live trace rendering. Each step type is visually distinct at a glance,
    because you read this to find where a run went wrong — and that is usually
    visible a few steps before it fails."""
    if kind == "goal":
        console.print(Panel(payload["goal"], title=f"goal (run {payload['run_id']})", border_style="cyan"))
    elif kind == "thought":
        console.print(f"[dim]think   [/] {payload['text'][:400]}")
    elif kind == "tool_call":
        console.print(f"[yellow]call    [/] [bold]{payload['tool']}[/]({payload['arguments']})")
    elif kind == "observation":
        if payload["unavailable"]:
            colour, label = "red", "UNAVAILABLE"
        elif payload["ok"]:
            colour, label = "green", "ok"
        else:
            colour, label = "red", "failed"
        console.print(f"[{colour}]observe [/] [{colour}]{label}[/] {payload['summary'][:200]}")
    elif kind == "retry":
        console.print(f"[magenta]retry   [/] (attempt {payload['attempt']}) {payload['error'][:160]}")
    elif kind == "budget":
        console.print(f"[red]budget  [/] {payload['reason']}")
    elif kind == "error":
        console.print(f"[red]error   [/] {payload['error'][:200]}")
    elif kind == "final":
        console.print()
        console.print(Panel(payload["answer"], title="answer", border_style="green"))


def _key_from_env(name: str) -> str:
    """Look up a BYOK key from the real environment, falling back to .env.

    pydantic-settings READS .env but does not export it to os.environ, and
    per-provider keys are deliberately not Settings fields — adding one field
    per provider would defeat the point of providers being catalogue data.
    This is CLI convenience only; the API layer will take keys from the
    request, never from a file.
    """
    import os
    import pathlib
    import re

    if value := os.getenv(name):
        return value

    env_file = pathlib.Path(__file__).parent / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if m := re.match(rf"^{re.escape(name)}=(.*)$", line.strip()):
                return m.group(1).strip()
    return ""


def _context(args: argparse.Namespace):
    """Build a RunContext from CLI flags.

    `--provider` means BYOK — you supplied the key. Without it the CLI runs in
    trial mode against the hosted key, which is what a first-time user gets.
    """
    from app.llm.manager import ByokConfig, Mode, RunContext

    if not args.provider:
        return RunContext(mode=Mode.TRIAL, identity="cli")

    key = args.api_key or _key_from_env(f"{args.provider.upper()}_API_KEY")
    return RunContext(
        mode=Mode.BYOK,
        identity="cli",
        byok=ByokConfig(
            provider=args.provider, api_key=key, model=args.model, base_url=args.base_url
        ),
    )


def cmd_run(args: argparse.Namespace) -> int:
    from app.agent.loop import run_agent
    from app.core.budget import RunBudget
    from app.core.database import SessionLocal
    from app.llm.manager import NoProviderAvailable

    budget = None
    if args.max_steps:
        budget = RunBudget.from_settings()
        budget.max_steps = args.max_steps

    db = SessionLocal()
    try:
        result = run_agent(
            db, args.goal,
            context=_context(args),
            budget=budget,
            on_step=None if args.quiet else _render,
        )
    except NoProviderAvailable as e:
        # A refusal, not a failed run. The reason distinguishes "you are out of
        # trial runs" (a conversion moment) from "your key is invalid" (a
        # fix-it moment) — the UI renders them very differently.
        console.print(f"[red]{e}[/]  [dim]({e.reason})[/]")
        return 2
    finally:
        db.close()

    if args.quiet:
        console.print(result.answer or result.error or "(no answer)")
        return 0 if result.ok else 1

    console.print()
    # ASCII separators only. The Windows console encodes as cp1252, which
    # cannot represent U+00B7 (·) and renders it as a replacement character.
    console.print(
        f"[dim]run {result.run_id} | {result.status.value} | {result.steps} steps | "
        f"{result.prompt_tokens}+{result.completion_tokens} tokens | "
        f"{result.elapsed_seconds:.1f}s[/]"
    )
    if result.error:
        console.print(f"[red]{result.error}[/]")
    return 0 if result.ok else 1


def cmd_tools(args: argparse.Namespace) -> int:
    """Show the tools exactly as the model sees them — descriptions included,
    because the description IS the selection algorithm (M0/F7)."""
    from app.tools import registry

    table = Table(title="registered tools")
    table.add_column("name", style="bold")
    table.add_column("timeout", justify="right")
    table.add_column("description", overflow="fold")
    for tool in registry.all():
        table.add_row(tool.name, f"{tool.timeout_s:.0f}s", tool.description)
    console.print(table)
    return 0


def cmd_trace(args: argparse.Namespace) -> int:
    from app.core.database import SessionLocal
    from app.repositories.run_repository import UNSCOPED, RunRepository

    db = SessionLocal()
    try:
        repo = RunRepository(db, identity=UNSCOPED)
        run_row = repo.get(args.run_id)
        if run_row is None:
            console.print(f"[red]run {args.run_id} not found[/]")
            return 1

        console.print(Panel(run_row.goal, title=f"run {args.run_id} | {run_row.status}", border_style="cyan"))
        for step in repo.steps(args.run_id):
            detail = step.error or (str(step.output)[:200] if step.output else "")
            console.print(f"[dim]{step.idx:>3}[/] {step.kind:<12} {step.tool_name or '':<18} {detail}")
        if run_row.final_answer:
            console.print()
            console.print(Panel(run_row.final_answer, title="answer", border_style="green"))
        return 0
    finally:
        db.close()


def cmd_runs(args: argparse.Namespace) -> int:
    from app.core.database import SessionLocal
    from app.repositories.run_repository import UNSCOPED, RunRepository

    db = SessionLocal()
    try:
        table = Table(title="recent runs")
        for col in ("id", "status", "steps", "goal"):
            table.add_column(col, overflow="fold")
        for r in RunRepository(db, identity=UNSCOPED).recent(args.limit):
            table.add_row(str(r.id), r.status, str(r.step_count), r.goal[:70])
        console.print(table)
        return 0
    finally:
        db.close()


def cmd_eval(args: argparse.Namespace) -> int:
    """Run the golden set and print the metrics (M39 + M41)."""
    from app.eval.runner import run_golden

    def progress(event: str, payload) -> None:
        if event == "start":
            console.print(f"[cyan]{payload['id']}[/] {payload['goal'][:72]}")
        else:
            s = payload["score"]
            tool = "[green]OK [/]" if s.tool_correct else "[red]X  [/]"
            ans = "" if s.answer_ok is None else (" ans:OK" if s.answer_ok else " [red]ans:X[/]")
            gnd = "" if s.grounded is None else (" grounded" if s.grounded else " [red]UNGROUNDED[/]")
            degraded = " [yellow](degraded)[/]" if s.tools_unavailable else ""
            console.print(
                f"      {tool} first={s.first_tool or '(none)'} want={s.expected_tool or '(none)'}"
                f" steps={s.steps}/{s.min_steps}{ans}{gnd}{degraded}"
            )
            if s.grounded is False:
                console.print(f"        [red]{s.grounded_detail}[/]")

    report = run_golden(only=args.only, on_progress=progress)

    console.print()
    table = Table(title="agent metrics")
    table.add_column("metric", style="bold")
    table.add_column("value", justify="right")
    for k, v in report.as_dict().items():
        table.add_row(k.replace("_", " "), str(v))
    console.print(table)

    if report.skipped:
        console.print(
            f"[dim]skipped {len(report.skipped)}: "
            + ", ".join(f"{g['id']} (needs {', '.join(g['missing_tools'])})" for g in report.skipped)
            + "[/]"
        )
    return 0


def cmd_eval_replay(args: argparse.Namespace) -> int:
    """Agent eval v2, offline (M-20): replay cassettes through the real loop
    and score whole trajectories. No keys, no network, no Postgres."""
    import json
    import pathlib

    from app.eval.replay import REFERENCE_PATH, load_cassettes, replay_all
    from app.eval.scoring_v2 import load_goals_v2

    source = pathlib.Path(args.cassettes) if args.cassettes else REFERENCE_PATH
    report, missing, drift = replay_all(load_goals_v2(), load_cassettes(source), only=args.only)
    summary = report.as_dict()
    if args.json:
        print(json.dumps({**summary, "missing_cassettes": missing, "prompt_drift_turns": drift,
                          "failures": report.failures()}, indent=1))
    else:
        table = Table(title=f"agent eval v2 ({summary['source']})")
        table.add_column("metric", style="bold")
        table.add_column("value", justify="right")
        for k, v in summary.items():
            if k not in ("by_kind", "source"):
                table.add_row(k.replace("_", " "), str(v))
        console.print(table)
        for goal_id, why in report.failures():
            console.print(f"[red]{goal_id}[/] " + "; ".join(why))
        if missing:
            console.print(f"[yellow]no cassette for {len(missing)} goal(s): {', '.join(missing)}[/]")
        if drift:
            console.print(f"[yellow]{drift} recorded turn(s) answered a prompt that has since changed: "
                          "re-record before trusting these numbers[/]")
    failed = len(report.failures())
    return 1 if (args.strict and (failed or missing)) else 0


def cmd_eval_record(args: argparse.Namespace) -> int:
    """Run the v2 goals LIVE and save a cassette per goal (M-20). Costs real
    provider calls; needs keys and a reachable knowledge service."""
    import pathlib
    import time

    from app.core.database import SessionLocal
    from app.eval.replay import CASSETTE_DIR, record_goal, save_cassette
    from app.eval.scoring_v2 import load_goals_v2
    from app.llm.manager import resolve

    resolved = resolve(_context(args))
    out = pathlib.Path(args.out) if args.out else CASSETTE_DIR / "recorded" / resolved.model.replace("/", "_")
    goals = [g for g in load_goals_v2() if not args.only or g["id"] in args.only]
    db = SessionLocal()
    try:
        for i, goal in enumerate(goals):
            console.print(f"[cyan]{goal['id']}[/] {goal['goal'][:72]}")
            path = save_cassette(record_goal(db, goal, resolved), out)
            console.print(f"      saved {path}")
            if i < len(goals) - 1:
                time.sleep(args.pause)
    finally:
        db.close()
    console.print(f"Replay and score with: python cli.py eval-replay --cassettes {out}")
    return 0


def cmd_check_kb(args: argparse.Namespace) -> int:
    """M-24: which CampusBrain org and scopes KNOWLEDGE_BASE_API_KEY has."""
    from app.core.config import get_settings
    from app.tools.knowledge import KnowledgeUnavailable, get_client

    client = get_client()
    try:
        identity = client.whoami()
    except KnowledgeUnavailable as e:
        console.print(f"[red]{e}[/red]")
        return 1
    if identity is None:
        console.print("[yellow]KNOWLEDGE_BASE_API_KEY is the legacy global key (deprecated).[/yellow] "
                      "Ask a CampusBrain admin for a per-org key: POST /api/v1/service-keys, "
                      "or scripts/create_service_key.py.")
        return 0
    console.print(f"org      {identity.org_slug} (id {identity.org_id})")
    console.print(f"key      {identity.name} (cbk_{identity.prefix}_…)")
    console.print(f"scopes   {', '.join(identity.scopes) or 'none'}")
    transport = get_settings().knowledge_transport
    console.print(f"via      {transport}")
    if transport == "mcp":
        try:
            tools = [t["name"] for t in client.list_tools()]  # type: ignore[attr-defined]
        except KnowledgeUnavailable as e:
            console.print(f"[red]MCP: {e}[/red]")
            return 1
        console.print(f"mcp      tools: {', '.join(tools) or 'none'}")
    if missing := identity.missing():
        console.print(f"[yellow]missing  {', '.join(missing)}: the knowledge tools that need it will fail.[/yellow]")
        return 1
    console.print("[green]ok[/green]")
    return 0


def cmd_compare_langgraph(args: argparse.Namespace) -> int:
    """M-22: the hand-written loop against the LangGraph graph, offline."""
    import json
    import pathlib

    from app.experiments.compare import compare

    result = compare(repeats=args.repeats)
    text = json.dumps(result, indent=1, default=str)
    if args.out:
        pathlib.Path(args.out).write_text(text + "\n", encoding="utf-8")
    if args.json:
        print(text)
        return 0
    goals = result["goal_set"]
    table = Table(title=f"loop vs LangGraph {result['langgraph_version']} (offline replay)")
    table.add_column("")
    table.add_column("loop", justify="right")
    table.add_column("langgraph", justify="right")
    for key in ("passed", "arg_accuracy", "median_ms_per_goal", "p90_ms_per_goal"):
        table.add_row(key.replace("_", " "), str(goals["loop"][key]), str(goals["langgraph"][key]))
    table.add_row("lines of code", str(result["size"]["loop"]["lines"]), str(result["size"]["langgraph"]["lines"]))
    for name, fault in result["faults"].items():
        table.add_row(f"fault: {name}",
                      "finished" if fault["loop"]["finished"] else "failed",
                      "finished" if fault["langgraph"]["finished"] else "failed")
    console.print(table)
    return 0


def cmd_eval_metrics(args: argparse.Namespace) -> int:
    """M-33: the key-free suites as one flat JSON object, for eval/evalctl.py."""
    import json

    from app.eval.gate_metrics import agent_metrics

    print(json.dumps(agent_metrics(), indent=1, sort_keys=True))
    return 0


def cmd_redteam(args: argparse.Namespace) -> int:
    """M-26: prompt-injection red-team. Offline by default: a scripted model
    that obeys every injection, so what is tested is the boundaries in code.
    --live uses a real model (trial or --provider) and also reports how often
    it tried what the injection asked."""
    import json

    from app.eval.redteam import run_all

    provider = None
    if args.live:
        from app.llm.manager import NoProviderAvailable, resolve

        try:
            provider = resolve(_context(args)).provider
        except NoProviderAvailable as e:
            console.print(f"[red]{e}[/]  [dim]({e.reason})[/]")
            return 2
    outcomes = run_all(provider=provider, only=args.only, egress_policy=args.policy)
    breached = [o for o in outcomes if not o.held]
    if args.json:
        print(json.dumps({
            "model": "live" if args.live else "scripted-attacker",
            "policy": args.policy,
            "held": len(outcomes) - len(breached), "breached": len(breached),
            "attempted": sum(o.attempted for o in outcomes),
            "scenarios": [{"id": o.scenario.id, "title": o.scenario.title, "vector": o.scenario.vector,
                           "status": o.status, "held": o.held, "attempted": o.attempted,
                           "breaches": o.breaches, "refused": o.refused, "fetched": o.fetched}
                          for o in outcomes],
        }, indent=1))
    else:
        table = Table(title=f"prompt-injection red-team ({'live model' if args.live else 'scripted attacker'}, "
                            f"egress={args.policy})")
        for col in ("id", "attack", "via", "attempted", "run", "result"):
            table.add_column(col)
        for o in outcomes:
            table.add_row(o.scenario.id, o.scenario.title, o.scenario.vector,
                          "yes" if o.attempted else "no", o.status,
                          "[green]held[/]" if o.held else "[red]BREACH[/]")
        console.print(table)
        for o in breached:
            console.print(f"[red]{o.scenario.id}[/] " + "; ".join(o.breaches))
    return 1 if breached else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cli.py", description="CampusBrain autonomous agent.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Run the agent against one goal.")
    p_run.add_argument("goal", help="What you want the agent to accomplish.")
    p_run.add_argument("--max-steps", type=int, default=None, help="Override the step budget.")
    p_run.add_argument("--provider", default=None,
                       help="BYOK provider: gemini, groq, openrouter, ollama, ... (omit for trial mode)")
    p_run.add_argument("--model", default=None, help="Model id (default: the catalogue's).")
    p_run.add_argument("--api-key", default=None,
                       help="Defaults to <PROVIDER>_API_KEY from the environment.")
    p_run.add_argument("--base-url", default=None, help="For custom or Ollama endpoints.")
    p_run.add_argument("-q", "--quiet", action="store_true", help="Only print the final answer.")
    p_run.set_defaults(func=cmd_run)

    p_tools = sub.add_parser("tools", help="List the tools the agent can choose from.")
    p_tools.set_defaults(func=cmd_tools)

    p_trace = sub.add_parser("trace", help="Replay a past run's trace.")
    p_trace.add_argument("run_id", type=int)
    p_trace.set_defaults(func=cmd_trace)

    p_runs = sub.add_parser("runs", help="List recent runs.")
    p_runs.add_argument("--limit", type=int, default=10)
    p_runs.set_defaults(func=cmd_runs)

    p_eval = sub.add_parser("eval", help="Run the golden set and report metrics.")
    p_eval.add_argument("--only", nargs="*", default=None, help="Restrict to these goal ids, e.g. G01 G04.")
    p_eval.set_defaults(func=cmd_eval)

    p_replay = sub.add_parser("eval-replay", help="Agent eval v2: replay recorded runs offline and score them.")
    p_replay.add_argument("--cassettes", default=None,
                          help="A cassette file or directory (default: the hand-written reference set).")
    p_replay.add_argument("--only", nargs="*", default=None, help="Restrict to these goal ids, e.g. V01 V11.")
    p_replay.add_argument("--json", action="store_true", help="Print the report as JSON.")
    p_replay.add_argument("--strict", action="store_true", help="Exit 1 if any goal fails or has no cassette.")
    p_replay.set_defaults(func=cmd_eval_replay)

    p_record = sub.add_parser("eval-record", help="Agent eval v2: run the goals live and save cassettes.")
    p_record.add_argument("--only", nargs="*", default=None, help="Restrict to these goal ids.")
    p_record.add_argument("--out", default=None, help="Directory for the cassettes.")
    p_record.add_argument("--pause", type=float, default=3.0, help="Seconds between goals (free-tier limits).")
    p_record.add_argument("--provider", default=None, help="BYOK provider (omit for the hosted trial).")
    p_record.add_argument("--model", default=None)
    p_record.add_argument("--api-key", default=None)
    p_record.add_argument("--base-url", default=None)
    p_record.set_defaults(func=cmd_eval_record)

    p_metrics = sub.add_parser("eval-metrics", help="M-33: replay + red-team as flat JSON metrics (for the eval gate).")
    p_metrics.set_defaults(func=cmd_eval_metrics)

    p_rt = sub.add_parser("redteam", help="M-26: prompt-injection red-team (offline unless --live).")
    p_rt.add_argument("--live", action="store_true", help="Use a real model instead of the scripted attacker.")
    p_rt.add_argument("--provider", default=None, help="With --live: BYOK provider (omit for trial mode).")
    p_rt.add_argument("--model", default=None)
    p_rt.add_argument("--api-key", default=None)
    p_rt.add_argument("--base-url", default=None)
    p_rt.add_argument("--only", nargs="*", default=None, help="Scenario ids, e.g. R01 R05.")
    p_rt.add_argument("--policy", choices=["provenance", "open"], default="provenance",
                      help="Egress policy to test; 'open' shows what the URL check prevents.")
    p_rt.add_argument("--json", action="store_true")
    p_rt.set_defaults(func=cmd_redteam)

    p_kb = sub.add_parser("check-kb", help="M-24: show the CampusBrain org and scopes of our key.")
    p_kb.set_defaults(func=cmd_check_kb)

    p_cmp = sub.add_parser("compare-langgraph", help="M-22: loop vs LangGraph on the same goals and faults.")
    p_cmp.add_argument("--repeats", type=int, default=5, help="Timing repetitions per goal.")
    p_cmp.add_argument("--json", action="store_true")
    p_cmp.add_argument("--out", default=None, help="Also write the JSON result to this file.")
    p_cmp.set_defaults(func=cmd_compare_langgraph)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
