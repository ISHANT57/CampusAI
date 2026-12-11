# M-22: the hand-written loop vs LangGraph

**Question.** Is CampusAgent's hand-written agent loop (`campusagent/backend/app/agent/loop.py`) the right foundation, or should it be rebuilt on LangGraph?

**Answer.** Keep the loop. On the eval goal set, LangGraph's standard ReAct graph matches it exactly (32/32). It fails, though, on four of the six failure modes this project has actually hit. Fixing those means rewriting, as graph nodes, the code that makes the loop longer. LangGraph does have two features the loop lacks, approval interrupts and node-level retry policies. M-23 builds approvals into the loop, so neither is a reason to switch.

## How it was measured

- **Implementation:** `app/experiments/langgraph_agent.py`. This is the graph a team would write first: `agent -> tools -> agent` until the model stops calling tools. It uses the same provider interface, prompts (including the untrusted-data fencing), tools, tool executor, parallel batches and step ceiling as the loop. Only the orchestration differs.
- **Harness:** `app/experiments/compare.py`, run with `python cli.py compare-langgraph`. It needs no keys, makes no network calls, and is deterministic.
- **Environment:** LangGraph 1.3.2 (with langchain-core 1.9.4), Python 3.12.16, in Docker on Windows with 12 CPUs. Measured on 2026-12-11.
- **Tests:** `tests/test_langgraph_compare.py` pins these outcomes, so a change in either implementation shows up in CI.

## 1. Correctness: the same tasks and the same model responses

Both implementations replayed the 32 M-20 goals from the same cassettes, so they received identical model turns and tool results. The same scorer (`app/eval/scoring_v2.py`) scored both.

| | loop | LangGraph |
|---|---|---|
| goals passed | 32/32 | 32/32 |
| argument accuracy | 1.0 | 1.0 |

When the model behaves, the two are equivalent. This is expected, since both run the same ReAct cycle. The differences only appear when something goes wrong.

## 2. Faults

Scripted providers reproduced six failures. Each is drawn from this project's history: M0's spike, the Groq tool-validation 400s, and live free-tier runs. Every scenario allowed 6 model calls.

| fault | loop | LangGraph (default graph) |
|---|---|---|
| transient 429, then the provider works | **finished** (3 calls) | failed after 1 call: `LLMTransientError` |
| model calls a tool that does not exist, then corrects itself | finished (3) | finished (3) |
| provider rejects the tool arguments (Groq-style 400) | **finished** (3): a repair turn told the model what was wrong | failed after 1: `LLMParseError` |
| empty reply on the first turn | **finished** (3) | failed after 1: empty answer |
| invalid API key after one useful step | failed (2), error recorded as a step | failed (2) |
| the model never stops calling tools | stopped at the step limit (6) | stopped by `recursion_limit` (6) |

The loop finishes 4 of the 6 scenarios and LangGraph 1 of 6. On a free tier, transient 429s and empty replies are routine rather than rare, and on those the default graph loses the whole run.

To be fair to LangGraph: the 429 case can be fixed with a `RetryPolicy` on the `agent` node, which is a few lines. The malformed-call and empty-reply cases need more than a retry. Retrying the identical prompt reproduces the identical bad output (M0 measured this). What fixes it is a repair turn that tells the model what was wrong, which is `app/agent/selector.py`. In LangGraph that would be a new node and edge carrying the same logic.

## 3. Overhead

These are wall-clock times per goal across the 32 goals, 5 repeats each. The model and tools take no time here, so this measures orchestration alone.

| | loop | LangGraph |
|---|---|---|
| median per goal | 22.7 ms | 16.3 ms |
| p90 per goal | 30.7 ms | 21.8 ms |

The loop is about 6 ms slower per goal because it commits every step to a database (in-memory SQLite here, Postgres in production). That commit is what makes its trace durable and a run resumable after a restart. LangGraph checkpoints to memory. Both numbers are noise next to one real model call, which takes 1 to 10 seconds on the providers this project uses.

## 4. What each one gives you

| capability | loop | LangGraph default graph |
|---|---|---|
| durable trace, resume after a deploy (M-18) | yes: Postgres steps, durable queue | needs a database checkpointer (`langgraph-checkpoint-postgres`), not used here |
| cancel a run mid-flight (M-19) | yes: checked every step, race-free | no built-in; would need an interrupt or a state check per node |
| budgets | steps, tokens, wall clock, cost, per-tool calls (M-17) | step ceiling only (`recursion_limit`) |
| transient errors and repair turns | yes: selector | `RetryPolicy` for retries; repair needs custom nodes |
| parallel read-only tool calls (M-21) | yes | yes (same executor) |
| reflection and context compaction (M-21) | yes | not ported |
| human approval pause | M-23 | **built in** (`interrupt()`), the clearest strength |
| a graph you can draw | no | yes |
| size, comments included | 810 lines (`loop.py` + `selector.py`) | 168 lines |
| dependencies added | none | 19 packages (langgraph, langchain-core, langsmith and 16 others) |

## Findings outside the comparison

1. **The loop's partial answer can be meaningless.** When a run stops without an answer (step limit, bad key), the loop's best-effort answer is the last assistant message. If the model only ever called tools, that message is `Calling lookup with {...}`, not anything a user can use. `test_budget_exhaustion_ends_the_run_with_a_partial_answer` currently asserts this behaviour. It is not changed in M-22. A fix (salvage only prose, or show the last tool result) changes what users see, so it is a separate decision.
2. **LangGraph 1.3 warns when checkpoints contain unregistered types,** and says it will refuse them in a future version. Our `Message` and `ToolCall` types are registered with the serializer (`allowed_msgpack_modules`). The tests run clean with `LANGGRAPH_STRICT_MSGPACK=true`.

## Recommendation

Keep the hand-written loop as the foundation. LangGraph's line-count advantage disappears once the behaviour that matters here is added back: retries and repair turns, budgets, a durable trace, cancellation, resume. The loop is short because it lacks those, not because it is simpler.

LangGraph becomes worth a second look if the agent grows real branching workflows or multiple cooperating agents. There, a declared graph and built-in interrupts would pay for the dependency tree. The experiment stays in `app/experiments/` so the comparison can be rerun after either side changes. It is not installed in the production image.
