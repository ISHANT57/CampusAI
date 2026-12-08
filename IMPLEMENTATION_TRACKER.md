# CampusAI — Implementation Tracker

**Resume here after a context reset.** Read this file, then [ENGINEERING_AUDIT.md](ENGINEERING_AUDIT.md) and [MASTER_ROADMAP.md](MASTER_ROADMAP.md).

## Workspace

- Location: `c:\Users\ishan\Downloads\DL-end sem\ai\`
- Repositories:
  - `CampusAgent/` (origin `ISHANT57/CampusAgent`)
  - `CampusBrain/` (origin `ISHANT57/CampusBrain`)
  - `CampusAI/` (local only: platform docs)
- Branches: one per milestone, `campusai/<id>-<slug>`. **Nothing has been pushed.** Pushing needs owner approval.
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
| M-01 | P0 | Agent | ✅ done (not pushed) | `campusai/m01-calculator-dos` @ `be21938` | ruff ✅ · mypy ✅ · pytest **360 passed** (was 337; +23) | see M-01 notes below |
| M-02 | P0 | Brain | ✅ done (not pushed) | `campusai/m02-no-silent-vector-deletion` @ `e02d8d8` | ruff ✅ · new tests 13/13 (incl. real Qdrant) · full suite 151 passed / 11 failed, the same 11 as the baseline | see M-02 notes below |
| M-00b | — | both | ⏳ next-up candidate | — | — | frontend baselines |
| M-03 | P0 | Agent | ⏳ **next** | — | — | trial quota |
| M-04 | P0 | Agent | ⏳ | — | — | rate-limit key |
| M-05 | P0 | Agent | ⏳ | — | — | SSRF IP pinning |
| M-06 | P0 | Brain | 🚫 **blocked: owner decision** | — | — | chat visibility model (audit §4) |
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

## Open blockers and decisions for the owner

1. **M-06:** should a per-org `chat_visibility` setting be added (existing orgs stay `public`, new orgs default to `authenticated`)? See audit §4.1.
2. Is it intended that anonymous agent users can read every knowledge-base document of the service-key org? See audit §4.2.
3. Approval to push the `campusai/*` branches and open PRs.

## Next task

**M-03 (CampusAgent):** wire a real `quota_check` into `POST /runs` for trial mode. This means a `hosted_usage` table (or counting `runs` rows per identity and IP per day), enforcing `trial_tools`, and the trial token cap. Test it at the HTTP layer **without** monkeypatching `resolve`.
