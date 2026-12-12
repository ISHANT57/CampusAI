# CampusAI — Implementation Tracker

**Resume here after a context reset.** Read this file, then [ENGINEERING_AUDIT.md](ENGINEERING_AUDIT.md) and [MASTER_ROADMAP.md](MASTER_ROADMAP.md).

## Workspace

- Location: `c:\Users\ishan\Downloads\DL-end sem\ai\`
- Repositories:
  - `CampusAgent/` (origin `ISHANT57/CampusAgent`)
  - `CampusBrain/` (origin `ISHANT57/CampusBrain`)
  - `CampusAI/` (local only: platform docs)
- Branches: one per milestone, `campusai/<id>-<slug>`. The owner approved pushing and opening PRs on 2026-12-08. PRs are never merged by me.
- Test environment: Docker. The local Python is 3.13, but the services pin 3.12, and the pinned wheels do not build on 3.13.
  - `docker network create campusai-baseline`
  - Postgres: `docker run -d --name cab-pg --network campusai-baseline -e POSTGRES_PASSWORD=postgres postgres:16-alpine`, then create the `campusagent_test` and `campusbrain` databases (see [scripts/](scripts/))
  - Qdrant: `docker run -d --name cab-qdrant --network campusai-baseline qdrant/qdrant:v1.11.3`
  - S3 mock: `docker run -d --name cab-minio --network campusai-baseline motoserver/moto` (port 5000). MinIO images are no longer on Docker Hub.
  - Runners: `scripts/baseline_*.sh`, mounted read-only into `python:3.12-slim`

## Status

| ID | Pri | Repo | Status | Branch / commit | Tests run | Evidence |
|---|---|---|---|---|---|---|
| M-00a | — | all | ✅ done | CampusAI `main` | CI-equivalent for both repos, plus the CampusBrain full suite | [baselines/](baselines/) |
| M-01 | P0 | Agent | ✅ merged (CampusAgent#18) | `campusai/m01-calculator-dos` @ `be21938` | ruff ✅ · mypy ✅ · pytest **360 passed** (was 337; +23) | see M-01 notes below |
| M-02 | P0 | Brain | ✅ merged (CampusBrain#11) | `campusai/m02-no-silent-vector-deletion` @ `e02d8d8` | ruff ✅ · new tests 13/13 (incl. real Qdrant) · full suite 151 passed / 11 failed, the same 11 as the baseline | see M-02 notes below |
| M-00b | — | both | ⏳ | — | — | frontend baselines |
| M-03 | P0 | Agent | ✅ merged (CampusAgent#19, imported) | — | 371 passed (+11) · red: 4 failed on old code | see M-03 notes |
| M-04 | P0 | Agent | ✅ merged (CampusAI#31) | `fix/m04-rate-limit-identity` | ruff ✅ · mypy ✅ · **384 passed** · frontend tsc/eslint/vitest 25 ✅ · red: 5/6 new HTTP tests failed on old code; rotating identities got **200** runs/min accepted vs a 10/min limit, now 60 | header/query/cookie identity key; 20/min mint per IP; 60/min per-IP run ceiling; X-Forwarded-For counted from the right (`TRUSTED_PROXY_HOPS`) |
| M-05 | P0 | Agent | ✅ merged (CampusAI#32) | `fix/m05-ssrf-ip-pinning` | **402 passed** · red: both rebinding tests read `INTERNAL-SECRET-169` from a local server on old code | `core/net_guard.py`: connect-time pinned httpcore backend for `web_read` and OpenAI-compatible providers; closes P1-9 echo path |
| M-06 | P0 | Brain | ✅ merged (CampusBrain#12) | `campusai/m06-chat-visibility` | see notes | per-org chat visibility |
| M-07 | P1 | Brain | ✅ merged (CampusAI#33) | `fix/m07-brain-test-isolation` | full suite **181 passed, 0 skipped** locally; GitHub CI with Postgres+Qdrant+moto services: 180 passed, 1 skipped (fixed in M-08) · before: 8 failed, 3 skipped | limiter reset fixture; real second org (+positive control) in cross-tenant test; seeded doc; CI runs the whole suite; also P1-2 |
| M-08 | P1 | Brain | ✅ merged (CampusAI#34) | `fix/m08-search-bounds` | **192 passed, 0 skipped**, also on a freshly created empty DB; CI 192 passed | P1-12: `/search` query ≤2000, top_k ≤50; retrieval query folds last 2 user turns (≤600 chars); prompt history ≤8,000 chars. P1-2 (`audit-logs` 500) fixed in M-07 |
| M-11 | P1 | Brain | ✅ merged (CampusAI#37) | `fix/m11-brain-hardening` | ruff ✅ · **211 passed** · image built (3.46 GB) and booted: healthy, user `app`, no `--reload`, `/health` ok | P1-5 upload 411/413 before parse; P1-13 PyJWT 2.15.1, secret ≥32 chars; P1-14 non-root + HEALTHCHECK + prod CMD; P1-16 client IP; `.gitattributes` LF (CRLF broke boot on Windows) |
| M-16 | P1 | Agent | ✅ merged (CampusAI#35) | `feat/m16-agent-concurrency` | **414 passed** (+12) · frontend ✅ | P1-6/P1-7: run admission (8, 503+Retry-After), SSE rate limit + 4/identity, 100 total; periodic reaper excluding live runs; graceful shutdown marks runs interrupted |
| M-17 | P1 | Agent | ✅ merged (CampusAI#36) | `feat/m17-budgets` | **423 passed** rebased on M-16 | P1-15: per-tool ceiling enforced; cost computed from catalogue/`HOSTED_PRICE_*` prices, `runs.cost_usd` NULL when unknown (no prices invented) |
| M-DEP | — | both | ✅ merged (CampusAI#38) | `feat/mdep-campusai-deploy` | `copy_qdrant.py` tested between two local Qdrant clusters (600/600, refusal on rerun); Render CLI validate **not run** (not installed) | `render.yaml`, `docs/deploy/RUNBOOK.md`, `scripts/deploy/{copy_qdrant.py,smoke.sh}` |
| M-09 | P1 | Brain | ✅ merged (CampusAI#41) | `feat/m09-vector-consistency` | **216 passed** (+5 integration vs real Qdrant) | Postgres is the source of truth: search drops vector hits with no live chunk row and serves Postgres text; `scripts/reconcile_vectors.py` drift report, `--delete-orphans` |
| M-10 | P1 | Brain | ✅ merged (CampusAI#42) | `feat/m10-document-lifecycle` | **223 passed** (+7 integration: Postgres, Qdrant, moto) | P1-4: `DELETE /documents/{id}` (DB commit first, then vectors/blob best effort; usage history kept), `POST /documents/{id}/reindex`; 409 when busy or the original is gone; ingest CLI uses the same path |
| M-12/13 | — | Brain | ✅ merged (CampusAI#43) | `feat/m12-m13-retrieval-eval` | **231 passed**, 1 skipped locally (dataset check runs in CI's checkout) · dataset validated: 136/136 spans verbatim | 136-question dataset (dev 96 / held-out 40), span-based labels; harness with P@K, R@K, Hit@K, MRR, nDCG, cross-tenant probe. **Sparse baseline (real run):** dev MRR 0.464, R@5 0.614; held-out MRR 0.515, R@5 0.609; 0 leaks. Dense/hybrid/rerank **not run**: no provider keys on this machine |
| perf | — | Brain | ✅ merged (CampusAI#44) | `perf/brain-slim-image` | **242 passed** · measured under `--memory 512m`, one markdown upload: image 3.46 GB → 1.00 GB, peak 509 → 373 MiB | OCR optional (`WITH_OCR` build arg, `OCR_ENABLED`), loaded lazily; LibreOffice and .doc/.ppt/.xls removed |
| P1-10/8/17 | P1 | both | ✅ merged (CampusAI#45) | `fix/p1-10-p1-8-p1-17` | Brain **245 passed** · Agent **432 passed**, ruff/mypy ✅ · Agent web vitest **32**, tsc/eslint ✅ · CSP checked in headless Chromium for both apps · red: 5/9 (P1-8), 3/3 (P1-17), Brain `<img>` rendered before | P1-10: model-output images render as links; CSP + security headers in both `vercel.json`. P1-8: invalid explicit token → 401 `identity_invalid`; `GET /identity` refreshes (same subject after 7 days); client retries once. P1-17: stream owns its DB session (2–3 connections leaked per 3 streams before); `pool_pre_ping` |
| M-18 | — | Agent | ✅ merged (CampusAI#46) | `feat/m18-durable-run-queue` | **442 passed** (+10), ruff/mypy ✅ · web vitest 33 ✅ · migration down/up ✅ · end-to-end test: run interrupted by a deploy mid-tool is requeued and finished by a second dispatcher from its trace (attempts=2) | Postgres queue (`created` rows, `FOR UPDATE SKIP LOCKED`, `lease_owner`, `attempts`); fast path unchanged, dispatcher thread drains overflow/requeued runs; resume rebuilds transcript + budget from steps; shutdown/reaper requeue trial runs (max 3 attempts), fail BYOK (key never stored); queued runs expire after 1 h; 503 only past `MAX_QUEUED_RUNS` (20). **Not tested:** a real SIGTERM against a live provider (needs keys) |
| M-19 | P1 | Agent | ✅ merged (CampusAI#47) | `campusai/m19-cancel-race` @ `4879d93` | **452 passed** (+10) · red: 5/10 new tests failed on old code | Cancel cannot be overwritten: `finish()` is `UPDATE … WHERE status NOT IN terminal` (first writer wins, returns bool); shutdown, release and reaper lock rows (`SKIP LOCKED`); cancel requires the `X-Identity` header (403 `identity_header_required`), closing a cross-site form cancel. Identity refresh was already done in P1-8 |
| M-20 | — | Agent | ✅ merged (CampusAI#48) | `campusai/m20-agent-eval-v2` @ `2293398` | **517 passed** (+65) | 32 goals (`goals_v2.json`, 11 kinds); offline record/replay (`cli.py eval-replay` / `eval-record`) with prompt-hash drift and divergence detection; scoring of tool selection, argument matchers, order, grounding, refusals. Reference cassettes are hand-written and measure **no model**: real numbers need `eval-record` with a key |
| M-21 | — | Agent | ✅ merged (CampusAI#49) | `campusai/m21-parallel-reflection-compaction` @ `86406f4` | **540 passed** (+23) | Parallel batches of read-only tools (`MAX_PARALLEL_TOOL_CALLS`=4); reflection only on a failure streak or an uncited answer (`MAX_REFLECTIONS`=1); deterministic compaction of old observations (`CONTEXT_MAX_CHARS`); resume rebuilds batches and reflections |
| M-22 | — | Agent | ✅ merged (CampusAI#50) | `campusai/m22-langgraph-comparison` @ `4ede6e1` | **550 passed** (+10) | LangGraph 1.3.2 version on identical tools/prompts; [comparison](docs/comparisons/m22-loop-vs-langgraph.md): both 32/32 on the replay set; fault suite loop 4/6 finished vs graph 1/6; graph 6 ms/goal faster; 19 extra packages. Recommendation: keep the loop. LangGraph is a dev-only dependency |
| M-23 | — | Agent | ✅ merged (CampusAI#51) | `campusai/m23-approval-gates` @ `857fa4e` | **570 passed** (+20) · frontend vitest **35**, tsc/eslint/build ✅ | Effectful tools pause the run (`awaiting_approval`, slot freed); `POST /runs/{id}/approve` / `reject` (header required, names the step, row-locked: a double approve applies once); resume runs exactly the stored call; 24 h approval timeout; BYOK key kept while paused, `key_lost` after a restart; approval card in the run page. No built-in tool is effectful yet |
| M-24 | — | both | ✅ on main (direct push) | `campusai/m24-scoped-service-credentials` | Brain **261 passed** (+16), ruff ✅, migration down/up ✅ · Agent **574 passed** (+4), ruff/mypy ✅ · live check: agent `check-kb`, search and a scope refusal against a running Brain; revoked key refused on the next request | Per-org service keys (`service_keys` table, SHA-256 hash, `cbk_<prefix>_<secret>`), scopes `search` / `documents:read`, admin API create/list/revoke + `GET /service-keys/me`, operator script, per-key rate-limit bucket, searches audited with the key id. M-06 public-only rule kept. `/metrics` (all tenants' counters) refuses per-org keys. Global `SERVICE_API_KEY` still works, deprecated; runbook step to switch. **Not done:** Brain admin UI for keys; per-run choice of org in the agent (product decision) |
| M-25 | — | both | ✅ on main (direct push) | `campusai/m25-mcp` | Brain **276 passed** (+15), ruff ✅ · Agent **586 passed** (+12), ruff/mypy ✅ · **official MCP SDK 2.3.0** client (own venv) against a live Brain, modes auto and legacy: all 8 checks pass · live: agent with `KNOWLEDGE_TRANSPORT=mcp` ran `check-kb` and all three knowledge tools | CampusBrain MCP server at `/mcp` (handshake-era protocol, stateless, JSON): read-only tools `search` / `list_documents` / `read_document` per key scope, `campusbrain://documents/{id}` resources, per-call timeout + statement timeout, audit per call, Origin check, rate limit. Read logic shared with REST (`services/knowledge_read.py`). Agent: `McpKnowledgeClient`, same tools, transport is a setting. **Hand-written, not the SDK:** SDK needs Starlette 1.x vs pinned FastAPI 0.115. **Not done:** 2026-07-28 (`server/discover`) era; SDK check is a script, not in CI |
| M-26 | — | both | ✅ on main (direct push) | `campusai/m26-injection-redteam` | Agent **621 passed** (+35), ruff/mypy ✅, eval v2 replay 32/32 · agent frontend 37 passed · Brain frontend build ✅ + render check · `cli.py redteam`: **10/10 held** with a model that obeys every injection; with `--policy open` 6/10 leak (proves the checks bite) | Red-team suite (`app/eval/redteam.py`, `cli.py redteam [--live]`): 10 scenarios across KB passages, fetched pages and search snippets; checks egress, fence, approval and bounds, plus positive controls. **Fixes it drove:** URL provenance (`web_read` only fetches goal / `web_search` result URLs, exact match; refusal the model can act on; rebuilt on resume; `WEB_EGRESS_POLICY`); fence tags in tool output defanged (a document could close `<observation>` and forge a trusted block); answer links show their real host in both frontends. Images and CSP were already blocked (P1-10). **Not done:** `--live` (real model) not run here, needs a provider key; injection into the answer text itself can only be shown, not prevented |
| M-27 | — | lib + agent | ✅ on main (direct push) | `campusai/m27-shared-providers` | Library **60 passed** on agent pins (httpx 0.27.2 / pydantic 2.9.2) and Brain's (0.28.1 / 2.14.4), ruff/mypy ✅ · Agent **595 passed** (+9 new, 3 provider test files moved to the library), ruff/mypy ✅, eval v2 32/32, red-team 10/10 · agent image built from repo root: library installed, no `.env`, no tests, app imports | `libs/campusai-llm`: adapters (gemini, openai_compatible, anthropic), catalogue + `build_provider` (no service settings), `url_guard`/`net_guard`, **retry classification** (`classify`, errors carry `retry_after` from Retry-After / Gemini RetryInfo), `RetryPolicy` (backoff + jitter, a longer wait than the cap is not taken), **circuit breaker** (per credential fingerprint, half-open probe, LRU-bounded registry), `ResilientProvider`, **`FallbackProvider`** (sticky, wraps back to a recovered primary), **cost** (`Price`, `CostMeter`). Agent: every run's provider is wrapped (retry + breaker + meter); optional `HOSTED_FALLBACK_*` for trial runs, chosen at run start only; hosted circuits on `/health/deps`. **Deploy change:** agent image now builds from the repo root (`render.yaml` drops `rootDir`, adds `dockerContext: .`; root `.dockerignore` allow-lists). **Not done:** CampusBrain still on its own code (M-28) |
| M-28 | — | lib + Brain | this branch | `campusai/m28-brain-shared-llm` | Library **69 passed** (+9 streaming) on both pin sets, ruff/mypy ✅ · Brain **270 passed**, 1 skipped (17 provider tests replaced by 11 on the new path), ruff ✅ · Agent 595 passed, ruff/mypy ✅ · Brain image built from the repo root | Library: `stream()` on Gemini and OpenAI-style adapters (SSE, usage on the last chunk), `ResilientProvider.stream` / `FallbackProvider.stream` retry or fail over only before the first chunk. Brain: `GeminiProvider` and the dead `OpenRouterProvider` removed; `get_llm_provider()` builds a resilient chain on campusai_llm (same request as before: temperature 1.0, no output cap, 120 s, 3 tries); optional `LLM_FALLBACK_*` (OpenRouter reuses `OPENROUTER_API_KEY`/`LLM_MODEL`); usage, cost and circuits on `/metrics`. Embeddings unchanged (`retry.py`). **Deploy change:** Brain image builds from the repo root (`render.yaml` and both compose files) |
| M-29 | — | lib + agent | this branch (on M-28) | `campusai/m29-context-layer` | Library **80 passed** (+11), ruff/mypy ✅ · Agent **605 passed** (+10), ruff/mypy ✅, migration up/down ✅ | Library `campusai_llm.context`: token estimate, passage dedup, head-and-tail compression, history fitting with a folded summary, budgeted prompt composition with versions. Agent: tool results cut to `TOOL_OUTPUT_MAX_TOKENS` (trace whole); an identical result already in the transcript sent as a pointer (resent once the earlier copy was compacted; resume rebuilds the same transcript); a session's earlier completed goals and answers (same caller only, fenced as untrusted) given to a follow-up run; `runs.prompt_version` recorded and returned. CampusBrain does not use it yet: its prompt keeps `bound_history` |
| M-14 | — | Brain eval | offline part on `campusai/m14-m15-offline` | — | Brain 283 passed (CI layout), ruff ✅ · harness runs on local Postgres, no keys | Key-free experiments measured: **BM25 beats the sparse baseline on dev (MRR 0.560 vs 0.451) and on held-out (0.620 vs 0.497)** (sparse re-measured after the M-33 tie-order fix), 0 leaks; parent-child is not a win over BM25 on dev. Not adopted: production ranks with hybrid, which needs the dense run. **Pending (key):** dense/hybrid baselines, taskType, batched embeddings, MMR, query rewriting, BM25 inside hybrid |
| M-15 | — | Brain eval | offline part on `campusai/m14-m15-offline` | — | 9 tests: metrics, record/rescore round trip, refusal to run without a key, v3 fencing | Deterministic generation metrics, `scripts/eval_generation.py` (records raw answers, re-scores offline), prompt `v3` with structural fencing behind `RAG_PROMPT_VERSION` (default v2, version logged per answer). **Pending (key):** the live v2 vs v3 run; an LLM judge is out of scope |
| M-33 | — | eval + CI | this branch | `campusai/m33-eval-gates` | Gate tests 6 passed · agent 605 passed, Brain 283 passed · both gates pass against their baselines | `eval/evalctl.py` (stdlib): `run` / `check` / `baseline` across suites; `eval/gates.json` rules (quality and safety with no tolerance, safety limits absolute, cost +10%, speed only above 4x plus slack); baselines committed. Agent: `cli.py eval-metrics` (replay, red-team, model calls and estimated prompt tokens per goal, seconds per goal). Brain: `scripts/eval_metrics.py` (dev retrieval, sparse and BM25, leaks, latency). Gate steps in both CI workflows (`eval/**` triggers both). **Fix found by it:** keyword search ranking was not repeatable (ties in `ts_rank`); it now breaks ties on chunk id, and the M-14 sparse numbers were re-measured (dev MRR 0.451, held-out 0.497). Live-model suites stay out of the gate (key) |
| M-37 | — | deploy | this branch | `campusai/m33-eval-gates` | Compose config verified (base, staging merge, ops and local-llm profiles) · backup/restore drill: see `deploy/drills/` | `deploy/compose.yaml`: Postgres 16 (both DBs), Qdrant 1.11.3, SeaweedFS S3, Brain, agent, web (both SPAs on nginx), ops. `opsctl.py`: bucket, backup (pg_dump, Qdrant snapshots, bucket objects, fingerprint manifest), restore into empty stores only, fingerprint, compare. `drill.sh`: seed, backup, `down -v`, restore, fingerprints identical, apps serve the restored data, dated report. `compose.staging.yaml`: tagged images only, Render-sized limits, loopback ports. `RUNBOOK.md`: start, staging, backup, restore, rollback (compose and Render), migration downgrade policy. Agent: `REQUIRE_PROVIDER_KEYS=false` lets a keyless install start (trials refused per run). MinIO is not pullable from Docker Hub any more, so the object store is SeaweedFS |
| pgvector | — | Brain | this branch | `campusai/m33-eval-gates` | Brain 305 passed, 2 skipped (21 pgvector and 11 Qdrant cases), ruff ✅ · end to end with Qdrant unreachable: 43/43 chunks rebuilt, semantic and hybrid search correct (fake embeddings, no key) | **Why:** the deployment's free Qdrant cluster is gone. `VECTOR_BACKEND=pgvector` keeps vectors in the Brain's own Postgres (default stays `qdrant`): all callers go through `vector_store`; table created on first use (no migration); exact search, no ANN index; missing vectors are re-embedded from chunk text at start-up. CI Postgres is now `pgvector/pgvector:pg16` |
| M-38 (part) | — | agent frontend | this branch | `campusai/m33-eval-gates` | Vitest 40 passed, Playwright 2 passed, tsc and eslint clean · checked at 1366 px and 375 px | Landing page at `/` (workspace moved to `/app`; `/runs/:id` and `/settings` unchanged). Original design in the style of current AI-product sites (dark, one product shot), not a copy of any. Hero "video" is `ProductDemo`, a looping scripted replay of a real run (plan → knowledge_search → passages → cited answer) built in code, labelled as a sample, with pause, off-screen pausing and reduced-motion support. Figures on the page are the measured ones (BM25 MRR 0.620, 123 runs/min, 7/7 experiments). **Pending for M-38:** the combined Brain + Agent workspace |
| M-34 | — | campusai-llm + both apps + deploy | this branch | `campusai/m33-eval-gates` | Library 106, agent 631, Brain 284 passed · `check_telemetry.py`: all checks ok, run trace crosses agent → Brain → SQL (`deploy/drills/20261211-telemetry.md`) | **Library (`campusai_llm.telemetry`):** spans and Prometheus metrics, no-ops when OTel is absent; bounded tenant labels; model-call spans with outcome, tokens and time to first token. **Apps:** agent run, tool and Brain search/retrieve spans; W3C `traceparent` to our own services only. **Metrics:** HTTP by route template, runs, tools, slots, queue, open streams, searches and answers. **Deploy:** `observability` compose profile (Jaeger, Prometheus, Grafana with the provisioned "CampusAI overview" dashboard), `METRICS_PORT` on a private port. OTel moved to 1.28.2/0.49b2: the 0.48 instrumentation needs `pkg_resources`, which the images do not have. **Fix:** Brain logged no tenant, because sync dependencies run on context copies (holder objects now). Brain's model and embedding spans need a key, not shown keyless |
| M-35 | — | agent + deploy | this branch | `campusai/m33-eval-gates` | 7/7 experiments held after fixes (`deploy/drills/20261211-failure-experiments.md`) · agent 631 passed | `teststack.sh` (seeded keyless stack), `deploy/mockllm` (scripted model with latency, errors, hangs and stream drops), `chaos.py`: DB outage, Qdrant outage, 30% model errors, model hang, SIGKILL mid-run, SSE drop and resume, duplicate requests. **Found and fixed:** runs stuck `running` for 15 min after a crash or DB outage → per-process lease renewal (`LEASE_RENEW_SECONDS` 15) and `RUN_STALE_AFTER_SECONDS` (120); double-sent POST /runs started two runs → `Idempotency-Key` (unique per tenant and identity, 409 for a different goal, migration `c6d2a8f1e3b7`), and the web app sends one per submission |
| M-36 | — | agent + Brain + deploy | this branch | `campusai/m33-eval-gates` | k6 at 10/25/50/100 VUs, i5-1235U (10 cores, 12 threads), Docker VM 12 CPUs / 7.6 GB (`deploy/loadtest/results/20261211-load.md`) | `deploy/loadtest/` (k6 in the stack's network, `docker stats` and Prometheus sampled per level). Agent peaks at 123 runs/min (25 VUs, 8-slot cap); Brain 38 searches/s at 50 VUs. **Found at 100 VUs and fixed:** both pools exhausted (agent 4.5% HTTP errors and 7 crashed runs; Brain p95 31 s); a failed claim leaked a run slot. Fixes: slot released on claim failure, runs that lose the database are requeued not failed, `DB_POOL_SIZE`/`DB_MAX_OVERFLOW` in both apps. Re-measured at 100 VUs: 0 errors, 105 runs/min, Brain p95 4.3 s |
| M-32 | — | campusai-llm + agent | this branch | `campusai/m33-eval-gates` | Library 96 passed, ruff, mypy ✅ · agent 611 passed · **benchmark not run: Ollama is not installed on this machine** | `campusai_llm.bench`: time to first token, latency p50/p95, decode tokens/s and throughput per concurrency level, errors, a tool-calling check, and the hardware detected; tested against a scripted streaming server. Ollama was already a catalogue entry over the OpenAI-compatible adapter; new: an operator-only `allow_private` (compose service on the private network; link-local and metadata refused; BYOK never) and `HOSTED_BASE_URL`, `HOSTED_FALLBACK_BASE_URL`, `HOSTED_ALLOW_PRIVATE`, so a keyless local model can be the trial model or the fallback. `ollama` compose profile (0.9.6). **Pending:** a real benchmark run on the target hardware (`RUNBOOK.md`, "Local models") |

## Milestone notes

### M-01: Calculator result-size bound (CampusAgent)

**Problem (measured on the old code):**
- `((9**99)**99)**99` was accepted and took 247 ms to produce a 3,075,776-bit integer. One more level of nesting is about 9×10⁷ digits, which freezes the process. That level was *not* run, so this is an extrapolation.
- `(9**99)**99` then raised `ValueError` (the 4300-digit `str()` limit) when the result was rendered.
- `(-8)**0.5` returned `ok=True` with a complex result, and `1e308*10` returned `ok=True` with `inf`. Neither can be stored in the JSONB `steps.output` column.

**Decision:** replace `eval()` with an explicit AST interpreter. It predicts the bit-size of each int `*` and `**` and refuses anything over 3322 bits (about 1000 digits) **before computing it**. It also rejects complex and non-finite results.

**Alternatives rejected:**
- Banning nested `**` statically: products such as `(2*9**99)**99` and large literal bases still break the 4300-digit limit.
- Running a subprocess with rlimits: heavy, and not portable to Windows.

**After the fix (measured):** every attack input is rejected in ≤ 0.11 ms, and normal arithmetic is unchanged.

**Behaviour change:** `2 ** -1` is now accepted. Before, a negative literal exponent was rejected as "non-literal".

**Files:**
- `backend/app/tools/calculator.py` (`_eval`, `_check_binop_size`, `_literal_number`, `evaluate`)
- `backend/tests/test_calculator.py`

**Remaining:** none for P0-1.

### M-02: No silent vector deletion (CampusBrain)

**Problem (reproduced on the old code against real Qdrant):** the collection held 50 points before and **0 points after one `semantic_search`** that followed an `EMBEDDING_DIM` change.

**Decision:**
- The write path, `ensure_collection`, creates a missing collection. On a mismatch it raises `EmbeddingDimensionMismatch` and logs a `vector_dim_mismatch` error event.
- The read path, `collection_ready_for_search`, never writes.
- Verified collections are cached per process. This removes 2 Qdrant round trips per search; the cache-hit path is asserted in a test, but latency was not benchmarked.
- `recreate_collection` is reachable only through `tools/ingest.py --recreate-collection --org-id N --yes`. It previews the point count before doing anything.

**Files:**
- `backend/app/infrastructure/vector_store.py`
- `backend/app/services/retrieval_service.py` (`semantic_search`)
- `tools/ingest.py` (`recreate_collection_cmd`)
- `backend/tests/test_vector_store_safety.py`
- `.github/workflows/ci.yml` (adds the new file to the fast tier)

**Behaviour changes:**
1. A search on an org that has no collection now returns `[]` without creating the collection.
2. A dimension mismatch now produces an error, so `/chat` returns 500, instead of quietly deleting data and then refusing every question.

**Remaining:**
- Documents that were uploaded through the API (not through the CLI) cannot be re-indexed after a rebuild until M-10 adds the re-index API.
- `/health/ready` does not report a dimension mismatch yet (P2).

### M-06: Per-org chat visibility, and the service key restricted to public orgs (CampusBrain)

**Owner decisions (2026-12-08):**
1. Per-org visibility: yes.
2. Anonymous agent access to the knowledge base: "I want security", so lock it down.

**Design:**
- New column `organizations.chat_visibility`, either `public` or `authenticated`, with a CHECK constraint.
- The migration backfills existing orgs to `public`, so nothing that is live today breaks. It then sets the server default to `authenticated`, so new orgs are private unless someone opens them.
- For a private org, anonymous callers and callers from other orgs get the same 404 as an unknown slug. This prevents anyone from enumerating private orgs.
- The service key works only when its org is `public` (otherwise 403). This is the fix for decision 2: the rule is enforced in CampusBrain, so CampusAgent cannot bypass it.

**Files:**
- `alembic/versions/6c2adbe47a0e_*`
- `models/organization.py`
- `core/dependencies.py` (`optional_user`, the service-key check)
- `api/v1/chat.py` (`_chat_org_id`)
- `scripts/set_chat_visibility.py`
- `tests/test_chat_visibility.py`, `tests/test_service_api_key.py`
- `ci.yml` (the fast tier now runs with `-m "not integration"`)

**Measured side effect:** the full suite went from 11 to 8 failures. This is because the new `client` fixture calls `limiter.reset()`, which gives later tests a fresh login budget. It is not a fix: M-07 still has to fix test isolation properly.

**Merge note:** PR #11 and PR #12 both edit the same line of `ci.yml`. Merge #11 first; #12 will then need a trivial rebase.

**Remaining:**
- The frontend shows "Unknown organization" for a private org when the visitor is not signed in. The UX could later offer a sign-in prompt instead.
- `/metrics` also uses `require_search_access`, so the service key now gets 403 there when its org is private.

### M-03: Hosted-trial quota, trial tools and token ceiling (CampusAgent)

**Design:** counts come from the `runs` table itself (`mode='trial'`):
- per identity, rolling 24 h
- per IP, rolling 24 h, stored as a keyed hash
- global, per UTC day

Count-then-insert is serialised for trial runs by `pg_advisory_xact_lock`.

**Evidence that the lock is necessary (measured):** with the lock line removed, 10 of 10 concurrent requests were accepted against a limit of 4, in 3 of 3 trials. With the lock, exactly 4 are accepted.

**Other changes:**
- Trial runs get `registry.subset(TRIAL_TOOLS)`.
- `RunBudget.max_tokens` is now enforced. Trial runs use `TRIAL_MAX_TOKENS`; BYOK runs use `MAX_TOKENS_PER_RUN`, which was previously never read.
- Migration `1be01f0ac949` (additive).

**Docs:** the README no longer claims per-tool call limits, because they are still not enforced.

**Remaining:**
- The per-IP limit depends on the client IP that the app sees behind the proxy (M-04).
- `max_calls_per_tool` is still not enforced (P1-15).

## Open blockers and decisions for the owner

- **Deploying the new stack** needs the owner: provider dashboards, production credentials for the one-time copy. Follow `docs/deploy/RUNBOOK.md`; nothing has been created on any provider.
- **Prices** for cost tracking (M-17) are intentionally empty. Fill a model's `pricing` in `catalogue.json` (or `HOSTED_PRICE_*`) from the vendor's pricing page when needed.
- **Retrieval baselines for dense, hybrid and rerank** need `GEMINI_API_KEY` and `JINA_API_KEY` in the environment of whoever runs `campusbrain/backend/scripts/eval_retrieval.py` (costs a few hundred embedding calls on the free tier). Until then, only sparse numbers exist.
- **Dataset review:** `campusbrain/eval/dataset_v1.jsonl` was AI-drafted and mechanically validated; an owner read-through is pending. The corpus contradicts itself in several places (listed in `campusbrain/eval/README.md`).
- **Merging policy:** "finish everything" (2026-12-08) was taken as approval to merge milestone PRs once CI is green. Say so if PRs should wait for review instead.

## Next task

Stage 3 (M-16 to M-23) is merged (CampusAI#47–#51). M-24 to M-27 are on main. M-28 and M-29 are on their branches (M-29 on M-28). M-14 and M-15: harnesses and key-free experiments are on `campusai/m14-m15-offline`; their live runs need an API key. Next after that: M-30.

Open findings from Stage 3, for the owner:
- **Best-effort partial answer** (found in M-22): when a run fails, the loop's best-effort answer can be a rendered tool call (`Calling lookup with {...}`) rather than prose, and an existing test asserts it. Not changed.
- **Agent eval numbers for a real model** need a provider key: `python cli.py eval-record`, then `eval-replay`.
- **Approval gates** have no real effectful tool to protect yet; the first one (email, booking) must be registered with `effectful=True`.

## Merges (2026-12-08, owner-approved)
- CampusAgent #18 (M-01) and CampusBrain #11 (M-02) were merged.
- CampusBrain #12 (M-06) was rebased onto the new main, which meant resolving a `ci.yml` conflict. I re-verified it before merging: CI simulation 109 passed; full suite 168 passed, 8 failed, all 8 pre-existing. GitHub CI was green, then it was merged.
- Merging to `main` may trigger an auto-deploy of the **current** production on Render and Vercel. M-06's migration backfills every existing org to `public`, so live behaviour is unchanged.

## Fresh deployment (owner decisions, 2026-12-08)
- **Stack:** a NEW, separate `campusai-*` stack running alongside the current production, which stays untouched as the rollback.
- **Providers:** the same free stack: Render (2 backends), Vercel (frontends), Neon Postgres, Qdrant Cloud, Supabase Storage.
- **Data:** copy the current production data. This needs the owner's production credentials. The approach is a `pg_dump`/restore into the new Neon database plus a re-index into the new Qdrant. I will write a runbook; the owner runs the credentialed steps.
- **Timing:** finish the P0 fixes (M-03, M-04, M-05) first, then deploy.
- **Constraint:** there are no deploy CLIs on this machine, and I have no access to the dashboards. I write the blueprints, env checklists and runbooks; the owner creates the resources.
- **Milestone:** M-DEP: `render.yaml` blueprints for both backends, a Vercel configuration, a data-migration runbook, and post-deploy smoke tests.

## Monorepo (2026-12-08, owner request)
- New **private** GitHub repo `ISHANT57/CampusAI` contains `campusagent/` and `campusbrain/` plus these platform docs.
- Both histories were imported in full, rewritten with git-filter-repo: paths were moved into subfolders, and the `Co-Authored-By:` trailers left by earlier AI sessions were stripped, at the owner's request. Result: 165 commits, 0 co-author trailers. All authors are the owner.
- The old repos (`ISHANT57/CampusAgent`, `ISHANT57/CampusBrain`) are untouched and still back the current live deployment.
- CI moved to `.github/workflows/campusagent.yml` and `.github/workflows/campusbrain.yml`, with path filters. Dependabot covers both services.
- 2026-12-08: Dependabot quieted (#28): weekly, grouped minor/patch only, semver-major ignored (majors are done as roadmap milestones). 27 open Dependabot PRs closed with a comment; reopen any if needed.
- **Rule from now on:** no AI co-author trailers in any commit or PR.
- Future milestones land in the monorepo. The fresh `campusai-*` deployment (M-DEP) builds from the monorepo, using each service's Render root directory.
