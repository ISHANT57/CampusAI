# CampusAI operations runbook (M-37)

How to run the whole platform on one machine, stage a release, back it up, restore it and roll it back. Everything here was exercised by `deploy/scripts/drill.sh`; the latest results are in `deploy/drills/`.

The hosted deployment (Render and Vercel, `render.yaml`) is covered under **Rollback on Render**. Everything else applies to the compose stack.

## 1. The stack

```sh
cp deploy/.env.example deploy/.env                 # fill in the four secrets (and keys, if you have them)
docker compose -f deploy/compose.yaml --env-file deploy/.env up -d --build
sh deploy/scripts/bootstrap.sh                     # bucket + the agent's service key (printed once)
# put the key in deploy/.env as KNOWLEDGE_BASE_API_KEY, then:
docker compose -f deploy/compose.yaml --env-file deploy/.env up -d agent
```

| service | what | host port |
|---|---|---|
| `postgres` | Postgres 16: databases `campusbrain` and `campusagent` | none |
| `qdrant` | Qdrant 1.11.3 (the version CampusBrain's CI tests against) | none |
| `objectstore` | SeaweedFS 3.80, S3 API, data on a volume | none |
| `brain` | CampusBrain API; migrates on start | 8000 |
| `agent` | CampusAgent API; migrates on start | 8001 |
| `web` | both frontends (nginx) | 8080 agent UI, 8081 Brain UI |
| `ops` | backup, restore, fingerprint (`--profile ops`) | none |

Data stores are never published to the host. Health: `curl localhost:8000/health`, `curl localhost:8001/health`; dependency health: `/health/deps` on each.

**No provider key?** The stack still runs. Uploads cannot be embedded, so documents stay unprocessed, and trial runs are refused with a clear reason. Everything in this runbook works without a key.

## 2. Staging

```sh
cp deploy/staging.env.example deploy/staging.env
# build and tag the release once, on any machine:
CAMPUSAI_VERSION=2026.12.11-1 docker compose -f deploy/compose.yaml --env-file deploy/staging.env build
docker compose -f deploy/compose.yaml -f deploy/compose.staging.yaml --env-file deploy/staging.env up -d
```

`compose.staging.yaml` runs **tagged images only** (it refuses to start without `CAMPUSAI_VERSION` and never builds). It applies Render-sized memory limits (512 MB per app), binds the APIs to 127.0.0.1 for a TLS proxy in front, and bounds the logs. Staging gets its own `staging.env`, its own volumes (`COMPOSE_PROJECT_NAME`), and its own keys, never production's.

Promote a release by running the same tag through staging, then setting it in production.

## 3. Backups

```sh
docker compose -f deploy/compose.yaml --env-file deploy/.env stop brain agent      # quiesce writers
docker compose -f deploy/compose.yaml --env-file deploy/.env --profile ops run --rm ops backup /backups/$(date -u +%Y%m%dT%H%M%SZ)
docker compose -f deploy/compose.yaml --env-file deploy/.env start brain agent
```

A backup holds:
- `pg_dump -Fc` of both databases;
- a snapshot of every Qdrant collection;
- every object in the bucket;
- `manifest.json` with a fingerprint of all three: per-table md5, per-collection point hash and per-object sha256.

It lands in `deploy/backups/` (`BACKUP_DIR`), which is git-ignored. Copy it off the machine: a backup on the same disk as the data is not a backup.

The writers are stopped so the three stores agree with each other. Without that, a document uploaded between the Postgres dump and the Qdrant snapshot would have rows but no vectors. The pause lasts as long as the backup; see the drill report for the time.

Vectors can also be rebuilt from Postgres by re-embedding (`scripts/reconcile_vectors.py`). That needs the embedding key and costs a call per chunk, so the snapshot is the cheaper restore.

## 4. Restore

Only into **empty** stores. `opsctl restore` refuses otherwise, so a restore can never silently merge into live data.

```sh
docker compose -f deploy/compose.yaml --env-file deploy/.env down -v       # DESTROYS the current data
docker compose -f deploy/compose.yaml --env-file deploy/.env up -d postgres qdrant objectstore
docker compose -f deploy/compose.yaml --env-file deploy/.env --profile ops run --rm ops restore /backups/<stamp>
docker compose -f deploy/compose.yaml --env-file deploy/.env --profile ops run --rm ops fingerprint /backups/<stamp>-after.json
docker compose -f deploy/compose.yaml --env-file deploy/.env up -d
```

Check: `opsctl compare` of the manifest's fingerprint against the new one must print `identical`.

The apps start **after** the restore. Their start-up migration then finds the schema already at head instead of creating an empty schema the dump would collide with. If the backup is older than the code, the migration upgrades it, which is exactly the path a deploy takes.

**Drill:** `bash deploy/scripts/drill.sh` does all of this on a throwaway stack, with a real `down -v` in the middle, and writes a dated report to `deploy/drills/`. Run it after any change to a store, the schema or this runbook.

## 5. Rollback

### Compose stack

Application images are tagged (`CAMPUSAI_VERSION`); data volumes are not touched by a rollback.

1. Set `CAMPUSAI_VERSION` back to the last good tag in the env file.
2. **If the bad release added a migration**, downgrade the schema first, with the NEW image (only it knows how to undo its own migration):
   ```sh
   docker compose ... run --rm brain alembic downgrade <previous revision>      # or agent
   ```
   Every migration in this repo is additive (new tables, new nullable columns) and has a downgrade. The old code ignores a column it does not know, so step 2 is usually optional. It is required only if the old code breaks on the new schema.
3. `docker compose ... up -d brain agent web`: the old images start, their migrations find head (or the downgraded revision) and do nothing.
4. Check `/health` and `/health/deps`, then `python eval/evalctl.py run` against the stack's code if in doubt.

If the release corrupted data, rollback is not enough: restore the last backup taken before it (section 4). That is why a backup is taken before every release that adds a migration.

### Rollback on Render (hosted)

- **Code:** in the service's Events tab, choose the last good deploy and "Rollback". Or revert the commit on `main`; with auto-deploy on, the revert ships.
- **Migrations** run at start (`render-start.sh` and the agent's CMD). A rollback to code before a migration leaves the newer, additive schema in place, which the old code tolerates. To undo a migration, run `alembic downgrade` from a shell with the production `DATABASE_URL` before rolling back, using the newer checkout.
- **Frontends** (Vercel): "Promote to Production" on the previous deployment.

## 6. Local models (M-32)

Ollama runs as an optional service (profile `local-llm`), reachable only inside the compose network:

```sh
docker compose -f deploy/compose.yaml --env-file deploy/.env --profile local-llm up -d ollama
docker compose -f deploy/compose.yaml --env-file deploy/.env exec ollama ollama pull qwen2.5:3b   # ~1.9 GB, once
```

Then, in `deploy/.env`, either make it the trial model:

```
HOSTED_PROVIDER=ollama
HOSTED_MODEL=qwen2.5:3b
HOSTED_API_KEY=
HOSTED_BASE_URL=http://ollama:11434/v1
HOSTED_ALLOW_PRIVATE=true
```

or keep Gemini first and set the `HOSTED_FALLBACK_*` versions. A new run then starts on the local model while Gemini's circuit is open. `up -d agent` applies either.

`HOSTED_ALLOW_PRIVATE` lets only these operator-set URLs reach the private network. Link-local addresses (the cloud metadata endpoint) stay refused, and a user's own provider URL (BYOK) is never affected.

Measure it on the machine that will serve it:

```sh
python -m campusai_llm.bench --provider ollama --model qwen2.5:3b --base-url http://localhost:11434/v1     --allow-loopback --concurrency 1,2,4 --requests 8 --note "<GPU or 'CPU only'>" --out bench.json
```

(From the host, publish the port first, or run it inside the agent container with `--allow-private --base-url http://ollama:11434/v1`.) `OLLAMA_NUM_PARALLEL` caps how many requests the server decodes at once. Above it, requests queue, which the concurrency levels show as rising time to first token.

## 7. Ports and secrets checklist

- [ ] `deploy/.env` and `deploy/staging.env` are git-ignored and readable only by the operator.
- [ ] `POSTGRES_PASSWORD`, `S3_SECRET_KEY`, `BRAIN_JWT_SECRET` and `AGENT_APP_SECRET` are unique per environment (`python -c "import secrets; print(secrets.token_urlsafe(32))"`).
- [ ] `ADMIN_PASSWORD` is removed from the env file after the first login: while set, every restart resets the admin's password to it.
- [ ] Only 8000, 8001, 8080 and 8081 are published, and on staging only to 127.0.0.1.
- [ ] Backups are copied off the machine.
- [ ] The metrics port (9464) is not published. Jaeger, Prometheus and Grafana (`observability` profile) bind to 127.0.0.1 only, and Grafana is anonymous read-only: do not expose it.

## 8. Observability (M-34)

Every request is traced across services, and both apps export Prometheus metrics labelled by tenant.

```sh
# in deploy/.env:  OTEL_EXPORTER_OTLP_ENDPOINT=http://jaeger:4318
docker compose -f deploy/compose.yaml --profile observability up -d
```

- **Traces:** Jaeger at http://localhost:16686. One agent run is one trace:
  - `agent.run`
    - `llm.complete` (one per model call; attributes: provider, model, outcome, tokens, time to first token)
    - `agent.tool <name>`
      - Brain's `POST /api/v1/search` server span
        - `brain.search`
          - `brain.retrieve.<mode>`
            - SQL
  - Context crosses services as W3C `traceparent`. That header goes only to our own services (Brain REST and MCP), never to model vendors.
  - Spans carry ids, counts and timings, never goal, query or answer text.
  - Without `OTEL_EXPORTER_OTLP_ENDPOINT`, tracing is off and costs nothing.
- **Metrics:** each app serves `/metrics` on `METRICS_PORT` (9464), a separate port that is not published. Prometheus (http://localhost:9090) scrapes both apps every 5 s.
  - Main series:
    - `campusai_http_requests_total` and `campusai_http_request_seconds` (route template, not raw path)
    - `campusai_llm_calls_total`, `campusai_llm_seconds`, `campusai_llm_ttft_seconds`, `campusai_llm_tokens_total`
    - `campusai_agent_runs_total`, `campusai_agent_run_seconds`, `campusai_agent_tool_calls_total`
    - `campusai_agent_run_slots_in_use` / `_capacity`, `campusai_agent_runs_queued`, `campusai_agent_streams_open`
    - `campusai_brain_searches_total`, `campusai_brain_answers_total`
  - Tenant labels are bounded: the first 50 tenant ids seen, then `other`.
- **Dashboard:** Grafana at http://localhost:3000 opens on "CampusAI overview".
  - Panels: traffic, errors, latency, runs and queue, model calls and tokens, knowledge searches.
  - Every panel can be filtered by tenant.
- **Check it end to end:** `python deploy/scripts/check_telemetry.py --report deploy/drills/<date>-telemetry.md`, against the test stack below. It runs a goal, finds its trace in Jaeger and checks that the trace crosses into Brain. It also checks the tenant-labelled series in Prometheus, and that every dashboard query is valid PromQL.
- **Keyless limitation:** Brain's own embedding and chat spans appear only when Brain has a model key. The keyless test stack searches in keyword mode.

## 9. Test stack, failure experiments and load tests (M-35, M-36)

A disposable, seeded copy of the platform (project `campusai-test`, ports 18100/18101):
- The model is the scripted server `deploy/mockllm`, so no key is needed and the model's latency and faults are under your control.
- Rate limits are off and trial quotas are raised. These settings are for testing only.

```sh
bash deploy/scripts/teststack.sh up --observability   # build, seed, start (adds Jaeger/Prometheus/Grafana)
bash deploy/scripts/teststack.sh down                 # remove it, volumes included
curl -X POST localhost:18434/_faults -d '{"latency_ms":2000,"error_rate":0.2}'   # change the model's behaviour
```

- **Failure experiments:** `python deploy/scripts/chaos.py --report deploy/drills/<date>-failure-experiments.md`.
  - Seven experiments: database outage, Qdrant outage, 30% model errors, model hang past the timeout, SIGKILL of the agent mid-run, SSE drops with resume, and duplicate requests.
  - Each states its hypothesis, injects a real fault, records what happened, and gives a verdict.
  - The first run found three problems, all fixed:
    - Runs were stuck `running` for 15 minutes after a crash or a database outage. Each process now renews its runs' leases every `LEASE_RENEW_SECONDS` (15), and a run is resumed elsewhere after `RUN_STALE_AFTER_SECONDS` (120) without renewal.
    - A double-sent POST /runs started two runs. `Idempotency-Key` is now honoured, and the web app sends one per submission.
- **Load tests:** `python deploy/loadtest/run.py --report deploy/loadtest/results/<date>.md`.
  - k6 runs inside the stack's network at 10/25/50/100 VUs.
  - Agent journeys start a goal and follow it to the end. Brain journeys run keyword searches.
  - Each level records latency, errors and throughput, peak container CPU and memory, run slots and queue depth, plus the host's hardware.
  - The scripted model makes these figures a measure of CampusAI itself, not of a provider.

