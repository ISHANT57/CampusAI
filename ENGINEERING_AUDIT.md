# CampusAI — Engineering Audit (Phase 0)

**Date:** 2026-12-08
**Audited commits:** CampusBrain `5a2f5d7` · CampusAgent `25e1386`
**Method:** Two separate code-reading passes, one per repository. The full reports are in [audit/campusbrain-detailed.md](audit/campusbrain-detailed.md) and [audit/campusagent-detailed.md](audit/campusagent-detailed.md). After those passes I did two more things:

1. I ran each repository's CI pipeline locally (Python 3.12, Postgres 16). For CampusBrain I also ran the full suite, including the tests that CI skips, against a real Qdrant and an S3 mock.
2. I re-read the source myself for every P0 and for selected P1 items before listing them here.

The **Verified** column below says which kind of evidence supports each finding:

- **RUN**: reproduced by running code or tests
- **READ**: confirmed by me reading the cited code
- **AUDIT**: reported by the audit pass with a file:line citation, but not yet re-checked by me. Treat it as a strong hypothesis.

README and roadmap claims were never taken as evidence.

---

## 1. Reproducible baselines (measured, 2026-12-08)

Commands: [scripts/](scripts/). Raw logs: [baselines/](baselines/).

| Check | CampusAgent | CampusBrain |
|---|---|---|
| Lint (ruff) | ✅ clean | ✅ clean |
| Type check (mypy) | ✅ clean (48 files) | ➖ not configured |
| Migrations from empty DB | ✅ 2 revisions | ✅ 17 revisions, single head |
| Tests (CI tier) | ✅ **337 passed** in 9.6 s | ✅ **87 passed** (15 of 23 files) |
| Tests (full suite, real PG + Qdrant + S3 mock) | same as above | ❌ **139 passed, 11 failed, 3 skipped** |
| pip-audit | starlette 0.38.6: 7 advisories (fix needs FastAPI upgrade) | Pillow 10.4.0 (14), unstructured (3), paddlepaddle (2), langchain-text-splitters (2), pytest 8.3.3 (1) |

**Why the 11 CampusBrain failures happen (RUN):**

- **10 failures** come from `/auth/login` returning `429 Rate limit exceeded: 5 per 1 minute`. The slowapi limiter is in-memory and shared by every test in the process, so test files that log in many times run out of the login budget. This is a test-isolation bug, not a product bug, but it means the RBAC, upload-validation and download tests have **never been passing as a suite**.
- **1 failure**: `test_cross_tenant_document_access_is_impossible` inserts `Document(org_id=999)` and hits a `ForeignKeyViolation`, because org 999 does not exist. As a result the **cross-tenant isolation test proves nothing today**.
- When `test_security.py` runs alone, all 11 tests pass. When `test_integration_api.py` runs alone, 4 fail: 3 hit the same 429 and 1 hits the FK error.

**Frontend:** not yet run locally (Node 24 is available; CI uses Node 20). This is scheduled as part of M-00b.

---

## 2. Capability matrix

Classification key: **IV** = implemented and verified by a meaningful test · **IT** = implemented but not tested enough · **PI** = partially implemented · **M** = missing · **BR** = broken or risky · **UN** = unnecessary at the current scale.

### CampusBrain (knowledge and retrieval service)

| Capability | Class | Evidence |
|---|---|---|
| Per-org Qdrant collections and org-scoped SQL | IT | `vector_store.py:19-23`, `repositories/base.py:19-24`; the cross-tenant test is broken (see §1) |
| Durable ingestion queue (`SKIP LOCKED`, backoff with jitter, 5 attempts, stale-job reaper) | IT | `ingestion_queue.py:42-132`; claim and reap are tested only outside CI |
| Idempotent re-index (upsert, then prune) | IV, with a gap | `document_processing_service.py:60-126`; there is no test for a failure *after* the upsert (orphan vectors) |
| Content-hash dedup | PI | only `tools/ingest.py` sets `content_hash`; the API upload path does not |
| Batched embeddings | M | one HTTP call per chunk, no `taskType` (`document_processing_service.py:82-96`) |
| OCR | PI | PaddleOCR at 72 dpi; the image branch cannot be reached through the upload policy |
| Table extraction | M | PDF goes through `get_text()` only |
| Document delete / re-index API | M | only the CLI `--forget`, which fails on FKs with no cascade |
| Document versioning | M | — |
| Dense / sparse / hybrid with RRF (k=60) | IT | `retrieval_service.py:39-209`; **fusion has no tests** |
| Cross-encoder rerank (Jina, fail-open) | IV | `test_reranker.py`, which CI does not run |
| BM25 | M | Postgres `ts_rank` plus a doc-frequency filter; this is not BM25 |
| MMR, metadata filters, query rewriting, decomposition, parent-child | M | — |
| Citation renumbering and range validation | IV | `test_rag_citations.py` (11 cases) |
| No-evidence refusal (threshold 0.35) | IV | `test_rag_streaming.py` |
| SSE streaming | IV | `test_rag_streaming.py`, `test_chat_stream_sse.py`; a mid-stream exception emits no `error` event |
| Prompt-injection defence | PI | a 5-regex blocklist (`guardrails.py`) with no structural fencing |
| Token usage tracking | IV / PI | pricing table is empty, so cost is always $0 |
| Evaluation dataset or harness | **M** | no golden questions exist; only label-free trace stats |
| Observability | PI | JSON logs and request id are present; metrics are in-memory and global across tenants; no tracing |

### CampusAgent (agent orchestration service)

| Capability | Class | Evidence |
|---|---|---|
| ReAct loop with step and wall-clock budget | IV | `agent/loop.py`, `core/budget.py`, `test_agent_loop.py` |
| Structured tool calling and pydantic validation, plus a repair turn | IV | `tools/executor.py:56-62`, `selector.py:79-140` |
| Provider adapters (Gemini, Anthropic, OpenAI-compatible ×7) with error taxonomy | IV | `llm/*.py`, 75+ tests |
| Run ownership (IDOR fix) | IV | `run_repository.py:41-63`, `test_runs_api.py` |
| Resumable SSE (Last-Event-ID, keepalive) | IV | `runs.py:367-486` |
| Secret redaction on write | IV | `test_production_controls.py` |
| Token / cost / per-tool budgets | **M** (README claims them) | `max_tokens_per_run`, `max_calls_per_tool` are never read |
| Hosted-trial quota | **M** (README claims it) | `runs.py:183` calls `resolve(context)` with no `quota_check` (READ) |
| Durable execution / checkpoint / resume | M | runs live in FastAPI `BackgroundTasks` in the same process |
| Reaper | PI / BR | runs only at startup; misses runs killed by a deploy |
| Planning, reflection, parallel tools, memory, compaction, HITL | M | schema placeholders only |
| Provider retry, fallback, circuit breaker | M | `tenacity` is pinned but never imported |
| Agent eval | PI | 12 golden goals; live-only runner; no committed results |
| LangGraph comparison | M | — |
| Observability | PI | structlog is configured but run, tool and provider lifecycle are not logged |

### Cross-service (CampusAI)

| Capability | Class | Evidence |
|---|---|---|
| CampusAgent → CampusBrain contract (search/list/read, `X-API-Key`) | IV | `knowledge.py`, `test_knowledge.py` (15) |
| Tenant propagation from agent to KB | M | a single global service key mapped to one org (`SERVICE_API_KEY_ORG_ID`) |
| Shared LLM gateway | M | the two services have independent provider code |
| MCP | M | — |
| Unified evaluation / tracing | M | — |

---

## 3. Prioritized issues

### P0: security, correctness, data loss

| ID | Repo | Issue | Failure scenario | Verified |
|---|---|---|---|---|
| **P0-1** | Agent | **Calculator CPU/memory DoS.** `_validate` checks only that the *immediate* right operand of `**` is a literal ≤ 100 (`calculator.py:118-122`). | Nested powers multiply the exponents: `((9**99)**99)**99` is accepted and evaluates 9^970299. One more level is 9^(99⁴) ≈ 9×10⁷ digits. Big-int math holds the GIL, so the 5 s tool timeout cannot pre-empt it, and the single uvicorn process freezes or OOMs. Results above 4300 digits also raise `ValueError` during serialisation, which crashes the run. | READ |
| **P0-2** | Brain | **An embedding-config change silently deletes an org's vectors.** `ensure_collection` deletes and recreates the collection when the dimension differs (`vector_store.py:53-56`), and it runs on **every** `semantic_search`, including anonymous chat. | An operator changes `EMBEDDING_DIM` (or mistypes it). The next anonymous chat request wipes that org's vectors. Every later question is refused, and nothing logs the deletion. | READ |
| **P0-3** | Agent | **The hosted-trial quota is not enforced.** `resolve(context)` is called without `quota_check` (`runs.py:183`), and no quota implementation exists. | If `HOSTED_API_KEY` is set, any anonymous `POST /api/v1/runs` without BYOK spends the hosted key without limit. | READ |
| **P0-4** | Agent | **The rate limit can be bypassed.** The key reads only the cookie (`rate_limit.py:38-42`), and `GET /identity` mints tokens without any limit. | A script can mint a new identity per request, which gives it unlimited run creation. Combined with P0-3 that drains cost, and combined with P1-6 it exhausts resources. Header-based frontend users all fall back to the IP key, so a whole campus NAT shares one bucket. | READ |
| **P0-5** | Agent | **DNS-rebinding SSRF in `web_read`.** `_check_host` validates the result of `getaddrinfo`, then httpx resolves the hostname again when it connects (`web_read.py:57-79,165-176`). | A rebinding domain returns a public IP to the check and `169.254.169.254` or an RFC1918 address to the connect. The response body (≤ 8k chars) comes back to the attacker through the run trace. | READ (the TOCTOU pattern is confirmed; real impact depends on the network) |
| **P0-6** | Brain | **There is no way to make a tenant's corpus private.** `/chat/{org_slug}` is anonymous by design (`chat.py:32-47`). The slugs can be enumerated, and the answers include excerpts and filenames. | One admin uploads a confidential file, and anyone on the internet can now query it. **This is a product decision, not just a bug.** See §4. | READ |

### P1: production-readiness gaps (selected; complete lists are in the detailed reports)

| ID | Repo | Issue | Verified |
|---|---|---|---|
| P1-1 | Brain | The full test suite never passes: the shared login rate limiter breaks it and the cross-tenant test hits an FK error (§1). The isolation guarantee is therefore unproven. | RUN |
| P1-2 | Brain | `GET /audit-logs` returns 500 after any service-key search, because `AuditLogRead.user_id: int` does not match the nullable column (`schemas/audit_log.py:10`). | READ |
| P1-3 | Brain | Orphan or duplicate vectors are served. Qdrant upserts are not rolled back when Postgres fails, and `semantic_search` trusts the Qdrant payload text without checking Postgres. | AUDIT |
| P1-4 | Brain | There is no delete or re-index API. The CLI delete removes vectors and the blob, *then* fails on an FK with no cascade, which leaves a half-deleted document. | AUDIT |
| P1-5 | Brain | The upload handler reads the whole body into memory before checking the 100 MB limit (`documents.py:57`). That is an OOM risk on a 512 MiB instance. | AUDIT |
| P1-6 | Agent | Concurrency exhaustion. Runs execute in-process and each holds a DB connection (pool 20) and a threadpool slot (40). There is no global run cap, and SSE has no rate limit. | AUDIT |
| P1-7 | Agent | The reaper runs only at startup, so runs killed by a deploy stay `running` forever. There is also no graceful shutdown. | AUDIT |
| P1-8 | Agent | A token that expired or was rotated is silently re-minted, so every new run is orphaned. | AUDIT |
| P1-9 | Agent | The custom provider `base_url` has the same rebinding TOCTOU as P0-5, and `POST /providers/test` echoes 220 chars of the response body. | AUDIT |
| P1-10 | Both | Markdown images in model output load automatically and there is no frontend CSP, so prompt injection can exfiltrate data through an image URL. | AUDIT |
| P1-11 | Brain | No evaluation dataset. Retrieval and generation quality have zero regression protection. | READ (no dataset files exist) |
| P1-12 | Brain | `/search` has no bounds on `top_k` or `query` length. Anonymous chat folds up to about 52 KB of history into the retrieval query. | AUDIT |
| P1-13 | Brain | JWT handling: no secret-strength check (the `.env.example` placeholder boots fine), and python-jose 3.3.0 is unmaintained and has CVEs. | AUDIT |
| P1-14 | Brain | Docker image: `CMD … --reload`, runs as root, `.env` is not in `.dockerignore`, no HEALTHCHECK. | AUDIT |
| P1-15 | Agent | Token, cost and per-tool budgets are dead config, but the README advertises them. | READ |
| P1-16 | Brain | Rate limits are probably keyed on the proxy IP on Render, because `--proxy-headers` is not set. | AUDIT (suspected) |
| P1-17 | Brain | A FastAPI 0.115 `StreamingResponse` uses a DB session after its dependency has closed it, and `pool_pre_ping` is not set. | AUDIT (suspected; needs a runtime check) |

P2 and P3 items (performance, maintainability, dead code, documentation drift) are listed in the detailed reports and in [MASTER_ROADMAP.md](MASTER_ROADMAP.md).

---

## 4. Decisions that need the owner

1. **P0-6: chat privacy model.** Recommended: add a per-org `chat_visibility` setting (`public` | `authenticated`). Existing orgs keep `public` so that the live Sitare chatbot is not broken, and new orgs default to `authenticated`. This change alters live product behaviour for new orgs, so it needs owner approval before it ships.
2. **Agent access to the knowledge base.** Anonymous agent users can list and read *every* document that the service key's org can see (`knowledge.py:327-405`). Is that intended for the Sitare public corpus?
3. **Pushing branches.** All work is on local feature branches. Nothing is pushed to GitHub until the owner approves.

---

## 5. What the audit did *not* cover yet

- The frontends were not built or tested locally.
- There was no load or latency measurement. Every latency or cost number in the existing docs is unverified.
- No live LLM, embedding or rerank calls were made, so no answer-quality baseline exists. It cannot exist until an evaluation dataset is built (Phase 1).
- No dynamic SSRF or rebinding test was run against a live network.
