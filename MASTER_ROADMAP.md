# CampusAI — Master Roadmap

CampusAI is two services, each with its own repository, its own git history and its own deployment:

```
                 ┌────────────────────────────── CampusAI ───────────────────────────────┐
  Browser ──────▶│  CampusAgent  (orchestration + unified UI)                             │
                 │   ReAct runtime · tools · provider layer · runs/steps · SSE           │
                 │        │  X-API-Key (today: one global key → one org)                  │
                 │        ▼                                                               │
                 │  CampusBrain  (knowledge + retrieval service)                          │
                 │   ingestion queue · hybrid search + RRF + rerank · cited answers       │
                 │   Postgres (Neon) · Qdrant · S3 (Supabase) · Gemini · Jina             │
                 └────────────────────────────────────────────────────────────────────────┘
  CampusAI/ (this repo): cross-service audit, roadmap, tracker, eval datasets, learning docs.
```

The ordering follows the priority list in the brief. Every milestone stays small and reviewable, and each one gets its own branch per repo, named `campusai/<id>-<slug>`. A milestone counts as done only when its tests pass and the evidence is written down in [IMPLEMENTATION_TRACKER.md](IMPLEMENTATION_TRACKER.md).

## Stage 0: Audit and baselines ✅
- **M-00a**: Engineering audit and reproducible CI-equivalent baselines (done 2026-12-08).
- **M-00b**: Frontend baselines for both repos (lint, unit, build, e2e).

## Stage 1: Critical security and correctness (P0)
| ID | Repo | Milestone |
|---|---|---|
| M-01 | Agent | Calculator: bound the result magnitude, not only the literal exponent (P0-1) |
| M-02 | Brain | `ensure_collection` must never delete on a dimension mismatch. Fail loudly instead and offer an explicit migration path (P0-2) |
| M-03 | Agent | Enforce the hosted-trial quota (per identity, per IP, global daily; trial tool set; trial token cap) (P0-3) |
| M-04 | Agent | Rate-limit key: verify header, token and cookie identity; rate-limit `/identity` minting; correct client IP behind the proxy (P0-4) |
| M-05 | Agent | SSRF: pin the validated IP for the connection, for both `web_read` and the custom provider `base_url` (P0-5, P1-9) |
| M-06 | Brain | Per-org chat visibility (needs owner decision, see audit §4) (P0-6) |

## Stage 2: CampusBrain reliability and evaluation
| ID | Milestone |
|---|---|
| M-07 | Make the full test suite pass in isolation (limiter reset fixture, real second org for the cross-tenant test). Add the integration tier to CI with Qdrant and S3 service containers (P1-1) |
| M-08 | `audit-logs` nullable `user_id` (P1-2). Bounds on `/search` and on chat history folding (P1-12) |
| M-09 | Postgres↔Qdrant consistency: filter semantic hits against live chunk rows, and add a reconciliation job (P1-3) |
| M-10 | Document lifecycle API: delete (FK cascade, then vectors, then blob, in a safe order), re-index, retry a failed job (P1-4) |
| M-11 | Streaming upload size cap (P1-5). Docker image hardening (P1-14). JWT hardening and a PyJWT migration (P1-13) |
| M-12 | **Evaluation dataset v1**: ≥100 curated questions (dev/held-out split) over the committed `resources/` corpus, covering factual, multi-doc, counting, ambiguous, unanswerable, adversarial and cross-tenant cases |
| M-13 | Offline retrieval harness: P@K, R@K, MRR, nDCG over the dataset. Baseline for dense, sparse and hybrid, then hybrid+rerank |
| M-14 | Retrieval experiments, one change at a time, kept only when they beat the baseline: embed `taskType`, batched embeddings, real BM25, MMR, query rewriting, parent-child chunks |
| M-15 | Generation evaluation: faithfulness, citation correctness and refusal accuracy (RAGAS plus deterministic metrics). Prompt versioning. Structural fencing of retrieved context |

## Stage 3: CampusAgent durability and orchestration
| ID | Milestone |
|---|---|
| M-16 | Global concurrent-run cap and SSE limits (P1-6). Periodic reaper, heartbeat-based (P1-7). Graceful shutdown |
| M-17 | Token, cost and per-tool budgets actually enforced (P1-15). Cost table |
| M-18 | Durable execution: a Postgres-backed run queue with `SKIP LOCKED` and checkpoint/resume rebuilt from `steps` |
| M-19 | Identity refresh flow (P1-8). Cancel race fix and tests |
| M-20 | Agent eval v2: ≥30 goals plus an offline replay harness (recorded provider responses), tool-selection and argument accuracy |
| M-21 | Parallel independent tool calls. Bounded reflection. Context compaction |
| M-22 | LangGraph implementation of one representative workflow. Head-to-head comparison on identical tools and tasks |
| M-23 | Human-in-the-loop approval gates (needed before any side-effecting tool exists) |

**Status (2026-12-11):** M-16 to M-18 merged; M-19 to M-23 implemented and tested on branches `campusai/m19-…` to `campusai/m23-…`, not yet pushed. See [IMPLEMENTATION_TRACKER.md](IMPLEMENTATION_TRACKER.md).

## Stage 4: Secure integration and MCP
| ID | Milestone |
|---|---|
| M-24 | Tenant propagation Agent→Brain: scoped service credentials (per-key org mapping and scopes, no single global key) |
| M-25 | CampusBrain MCP server (read-only tools search/list/read, resources, timeouts, audit) and an MCP client in CampusAgent |
| M-26 | Prompt-injection red-team suite (indirect injection through docs and web, exfiltration through tools and images). CSP on both frontends (P1-10) |

## Stage 5: Shared provider layer and context engineering
| ID | Milestone |
|---|---|
| M-27 | Extract CampusAgent's provider package (base, adapters, url_guard, catalogue) into a shared library. Add retry classification, fallback, circuit breaker, cost tracking |
| M-28 | Adopt the shared library in CampusBrain (replace `GeminiProvider` plus the dead OpenRouter code) |
| M-29 | Context layer: token budgeting, history summarisation, tool-output compression, dedup, versioned prompt composition |

## Stage 6: Fine-tuning and local inference (experimental module)
| ID | Milestone |
|---|---|
| M-30 | Tool-calling SFT dataset built from agent traces plus synthetic data, with leakage-safe splits |
| M-31 | LoRA/QLoRA training code, configs and CPU smoke tests. GPU runs only with authorisation on free Colab/Kaggle |
| M-32 | Local serving (Ollama / llama.cpp) behind the provider interface. Benchmarks for TTFT, tokens/s and concurrency on the actual hardware |

## Stage 7: Unified evaluation, observability, performance, deployment
| ID | Milestone |
|---|---|
| M-33 | Unified eval CLI and CI quality, latency and cost regression gates |
| M-34 | OpenTelemetry traces across Agent→Brain→LLM, Prometheus metrics with tenant labels, a dashboard |
| M-35 | Failure-injection experiments (DB, Qdrant, provider timeout, worker crash, SSE drop, duplicate requests) |
| M-36 | Load tests with k6/Locust at 10/25/50/100 VUs locally, with the hardware reported |
| M-37 | Docker Compose for the whole platform, staging configuration, backup/restore drill, rollback runbook |

## Stage 8: Product and mastery
| ID | Milestone |
|---|---|
| M-38 | Unified UI in CampusAgent's frontend: knowledge bases, uploads, citations, history, usage and cost, evaluation results |
| M-39 | `docs/learning/` chapters for every shipped milestone (15-point template). Interview handbook. Evidence-backed resume bullets |

## Explicitly not planned until measured need
Kubernetes, Kafka, a separately deployed gateway service, Redis as a broker (Postgres covers queues at this scale), multi-region. The scaling write-up (M-37) will say what would trigger each of these.
