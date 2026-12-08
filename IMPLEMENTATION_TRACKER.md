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
| M-00b | — | both | ⏳ next-up candidate | — | — | frontend baselines |
| M-03 | P0 | Agent | ✅ done · PR CampusAgent#19 (awaiting merge) | `campusai/m03-trial-quota` | migration up/down/up ✅ · ruff ✅ · mypy ✅ · pytest **371 passed** (+11) · red phase: 4 tests failed on the old code | see M-03 notes |
| M-04 | P0 | Agent | ⏳ | — | — | rate-limit key |
| M-05 | P0 | Agent | ⏳ | — | — | SSRF IP pinning |
| M-06 | P0 | Brain | ✅ merged (CampusBrain#12) | `campusai/m06-chat-visibility` | migration up/down/up ✅ · ruff ✅ · CI-sim 97 passed · new tests 12/12 on real PG · full suite 155 passed / 8 failed (a subset of the baseline 11) | see M-06 notes below |
| M-07 | P1 | Brain | ⏳ | — | — | fix test isolation, so that the baseline's 11 failures go to 0 |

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

None open. Decisions 1–3 were answered on 2026-12-08 (see the M-06 notes).

**Before merging #12 to production:** confirm that the org mapped by `SERVICE_API_KEY_ORG_ID` on Render is one of the backfilled `public` orgs. If it is not, the agent's knowledge tools will get 403.

## Next task

**M-03 (CampusAgent):** wire a real `quota_check` into `POST /runs` for trial mode. This means a `hosted_usage` table (or counting `runs` rows per identity and IP per day), enforcing `trial_tools`, and the trial token cap. Test it at the HTTP layer **without** monkeypatching `resolve`.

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
