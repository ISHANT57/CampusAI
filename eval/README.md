# Platform eval gate (M-33)

One command measures both services and fails when quality, safety, cost or speed gets worse than the committed baseline.

```sh
python eval/evalctl.py run --suite agent     # from the repo root, with CampusAgent's dependencies
python eval/evalctl.py run --suite brain     # with CampusBrain's dependencies and a writable DATABASE_URL
python eval/evalctl.py run                   # both, if one interpreter has both sets of dependencies
python eval/evalctl.py baseline --suite agent   # accept the last run's numbers as the new floor
```

`run` saves the metrics to `eval/out/<suite>.json` (git-ignored), compares them with `eval/baselines/<suite>.json` using the rules in `gates.json`, and exits 1 on any failure. In CI the result table also goes to the job summary.

## What is measured

Nothing here needs a provider key, the network, or money. That is the point: it runs on every push.

| suite | source | metrics |
|---|---|---|
| agent | `cli.py eval-metrics`: the M-20 replay of 32 recorded trajectories through the real loop, and the M-26 red-team (scripted attacker) | pass rate, tool selection, argument accuracy, answer accuracy, groundedness, refusal, forbidden-tool avoidance, step efficiency, divergences, prompt drift, breaches; **cost**: model calls and estimated prompt tokens per goal; **speed**: seconds per replayed goal |
| brain | `scripts/eval_metrics.py`: the M-13 retrieval harness on the dev split, in the production sparse mode and the M-14 BM25 experiment | MRR, Hit@1/5, Recall@5/10, nDCG@5, cross-tenant leaks, evidence spans no chunk contains; **speed**: median retrieval latency |

## The rules

- **Quality and safety: no tolerance.** Every number is deterministic: recorded replays, a scripted attacker, and a fixed corpus whose keyword ranking now breaks ties on chunk id. Before M-33 that ranking was not repeatable; the same corpus gave dev MRR 0.464 one run and 0.469 the next. A drop of any size is a real change.
- **Safety limits are absolute** (0 breaches, 0 leaks), whatever the baseline says.
- **Cost: 10% headroom.** The estimated prompt tokens per goal grows when the system prompt, tool output or context handling grows. A change that needs more must re-baseline on purpose, in the same commit, where a reviewer sees it.
- **Speed: gross regressions only** (more than 4× the baseline plus slack). Wall-clock time on a shared CI runner is noisy, and a replay contains no model or tool latency. This gate catches an accidental O(n²), not a 10% slowdown. Real latency is M-36's job.

## Not in the gate (yet)

- **Live model quality.** That covers dense and hybrid retrieval, the generation eval (`campusbrain/backend/scripts/eval_generation.py`) and live agent runs. They need a key and cost money per run. Run them by hand, commit the report, and compare.
- **Re-recording cassettes.** When a prompt change makes `prompt_drift_turns` non-zero, the replays no longer reflect what a real model would see. Re-record them (`cli.py eval-record`, which needs a key) and re-baseline.

## Changing a baseline

A run that is better than the baseline passes and lists the improvement. To lock it in, or to accept an intended cost increase:

```sh
python eval/evalctl.py run --suite agent && python eval/evalctl.py baseline --suite agent
git add eval/baselines/agent.json
```

The baselines in this folder were recorded in the project's Docker test containers (Python 3.12, Postgres 16) on 2026-12-11.
