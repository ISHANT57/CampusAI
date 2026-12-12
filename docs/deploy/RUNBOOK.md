# Deploying the campusai-* stack

This guide sets up a new, separate deployment of CampusAI on the same free providers the current apps use. It is for whoever holds the provider accounts. Every step that needs a credential, a dashboard or a payment decision is done by that person; nothing here runs against production on its own.

The current live services stay up and unchanged the whole time. They are the old `CampusAgent` and `CampusBrain` repos on Render, Vercel, Neon, Qdrant Cloud and Supabase. The new stack only reads from them, once, to copy the data.

| Piece | Old (stays live) | New |
|---|---|---|
| Brain API | existing Render service | `campusai-brain-api` (Render, Docker, free) |
| Agent API | existing Render service | `campusai-agent-api` (Render, Docker, free) |
| Brain web | existing Vercel project | `campusai-brain` (Vercel, root `campusbrain/frontend`) |
| Agent web | existing Vercel project | `campusai-agent` (Vercel, root `campusagent/frontend`) |
| Brain DB | Neon | new Neon project `campusai-brain` |
| Agent DB | Neon | new Neon project or database `campusai-agent` |
| Vectors | Qdrant Cloud | new free Qdrant Cloud cluster |
| Files | Supabase Storage | new Supabase project, bucket `documents` |

Render services are defined in [`render.yaml`](../../render.yaml). Everything below is in the order it has to happen.

---

## 0. Before you start

- [ ] Merge the PRs that fix the P0 security bugs into `main`. The plan says to deploy only after those fixes, and they are all on `main` now.
- [ ] CI is green on `main`. Both services deploy with `autoDeployTrigger: checksPass`.
- [ ] Decide which org the agent will search (`SERVICE_API_KEY_ORG_ID`, usually 1). That org's `chat_visibility` must be `public`, or the agent's searches get 403 (M-06). Check it after the database copy in step 2:
  ```bash
  python campusbrain/backend/scripts/set_chat_visibility.py   # no arguments: lists every org
  ```
- [ ] Have `pg_dump`/`pg_restore` 16 installed, plus Python 3.12 with `qdrant-client` and `boto3`.

## 1. Create the new data services (dashboards, no cost on free tiers)

1. **Neon**: create two databases, one for Brain and one for Agent. They can be two projects, or two databases in one project. Copy both connection strings.
   - Brain uses the `postgresql+psycopg2://` scheme.
   - Agent uses `postgresql+psycopg://`. Agent's config rejects a psycopg2 URL on purpose.
2. **Qdrant Cloud**: create a free cluster. Copy its URL and API key.
3. **Supabase**: create a project and a private bucket named `documents`. Under Storage → S3 connection, create access keys and copy the endpoint, region and keys.

## 2. Copy the data (one time, read-only on the old stack)

Copy everything from the same moment: Qdrant payloads point at Postgres chunk ids. Do it at a quiet time and don't upload documents to the old stack while it runs.

**Postgres, Brain** (organizations, users, documents, chunks, audit, usage):
```bash
pg_dump --format=custom --no-owner --no-acl "$OLD_BRAIN_DB" -f brain.dump
pg_restore --no-owner --no-acl --dbname "$NEW_BRAIN_DB" brain.dump
```
**Postgres, Agent** (runs and steps history, optional; a fresh database also works):
```bash
pg_dump --format=custom --no-owner --no-acl "$OLD_AGENT_DB" -f agent.dump
pg_restore --no-owner --no-acl --dbname "$NEW_AGENT_DB" agent.dump
```
Use the URLs without the `+psycopg2`/`+psycopg` part for `pg_dump`. The apps run `alembic upgrade head` when they start, which brings the copied schemas up to the new migrations (M-03, M-06, M-17). Every new migration only adds things.

**Vectors** with [`scripts/deploy/copy_qdrant.py`](../../scripts/deploy/copy_qdrant.py). It previews first, refuses to write into a collection that already has points, and checks the counts afterwards:
```bash
python scripts/deploy/copy_qdrant.py --src-url "$OLD_QDRANT_URL" --src-key "$OLD_QDRANT_KEY" \
                                     --dst-url "$NEW_QDRANT_URL" --dst-key "$NEW_QDRANT_KEY"
python scripts/deploy/copy_qdrant.py ... --yes
```
The preview prints each collection's vector size. `EMBEDDING_DIM` in `render.yaml` (768) must match it. If they differ, Brain refuses searches against that collection (M-02) instead of silently deleting it.

**Files** (the original uploads, needed for re-index and download). Both sides speak S3:
```bash
aws s3 sync s3://documents ./documents-backup --endpoint-url "$OLD_STORAGE_ENDPOINT" --profile old
aws s3 sync ./documents-backup s3://documents --endpoint-url "$NEW_STORAGE_ENDPOINT" --profile new
```
Storage keys are relative (`<org_id>/<uuid>.<ext>`), so they stay valid as they are.

Check: the `documents` and `chunks` row counts in the new Brain database match the old ones, and `copy_qdrant.py` printed `OK` for every collection.

## 3. Create the Render services from the Blueprint

1. Render dashboard → New → Blueprint → choose the `ISHANT57/CampusAI` repo. Render reads `render.yaml`.
2. Fill in every `sync: false` value from step 1. Render asks for them **only at this first creation**; secrets added later go into each service's Environment tab by hand.
   - `KNOWLEDGE_BASE_URL` = the Brain service URL Render shows (expected `https://campusai-brain-api.onrender.com`).
   - Leave the CORS values as placeholders for now if the Vercel URLs don't exist yet, and fill them in at step 5.
   - `HOSTED_API_KEY`: leave it empty for BYOK-only. If you set it, it enables the free trial, which spends from that key within the M-03 quotas. Use a separate key from the one you develop with.
3. Generated values: `JWT_SECRET_KEY`, `SERVICE_API_KEY` and `APP_SECRET` are generated by Render. `KNOWLEDGE_BASE_API_KEY` is wired to Brain's `SERVICE_API_KEY` automatically. That global key is deprecated (M-24); step 5.6 replaces it with a per-org key.
4. Wait for both services to report Live. The first build of the Brain image is large (about 3.5 GB with OCR) and slow.

## 4. Vercel frontends

For each frontend, create a project: New Project → import `ISHANT57/CampusAI`, then set:

| Project | Root Directory | Env var |
|---|---|---|
| `campusai-brain` | `campusbrain/frontend` | `VITE_API_BASE_URL=https://campusai-brain-api.onrender.com` |
| `campusai-agent` | `campusagent/frontend` | `VITE_API_BASE_URL=https://campusai-agent-api.onrender.com` |

`VITE_*` values are baked in at build time, so change them by redeploying. Each frontend already has a `vercel.json` with the SPA rewrite and the security headers.

**Content-Security-Policy (P1-10).** Both `vercel.json` files send a CSP that allows:
- **Scripts:** from the site itself only.
- **Images:** from the site itself, plus `data:` and `blob:`. This is what stops a prompt-injected answer from leaking data through an image URL.
- **Fonts:** from Google Fonts.
- **API calls:** to `https://*.onrender.com`.

If an API moves to a custom domain, add that origin to `connect-src` in both files, or the browser will block every API call. After deploying, open the site, open the devtools console, and confirm there are no "Content Security Policy" errors.

## 5. Connect CORS, then verify

1. On Render, set:
   - `campusai-brain-api` → `CORS_ALLOWED_ORIGINS=https://campusai-brain.vercel.app`
   - `campusai-agent-api` → `CORS_ALLOWED_ORIGINS=https://campusai-agent.vercel.app`
   - `campusai-agent-api` → `CORS_ALLOWED_ORIGIN_REGEX=^https://campusai-agent-[a-z0-9-]+\.vercel\.app$`

   Then redeploy both.
2. Run the smoke test (it starts no runs and spends no LLM quota):
   ```bash
   BRAIN=https://campusai-brain-api.onrender.com AGENT=https://campusai-agent-api.onrender.com \
   AGENT_WEB=https://campusai-agent.vercel.app sh scripts/deploy/smoke.sh
   ```
3. **Check `TRUSTED_PROXY_HOPS` on each service** (once). If you skip this, per-IP rate limits and the trial quota may group users together or, if the value is too high, let clients spoof their IP. For each service:
   1. Set `LOG_LEVEL=DEBUG` and redeploy.
   2. Send `curl -H "X-Forwarded-For: 203.0.113.9" <url>`. For Agent use `/api/v1/identity`; for Brain use `POST /api/v1/auth/login` with an empty body.
   3. Find `client_ip_resolved xff_entries=N` in the logs. Only the count is logged.
   4. Set `TRUSTED_PROXY_HOPS=N-1` and `LOG_LEVEL=INFO`, then redeploy.
4. By hand: open both frontends, sign in as the admin on Brain, ask a question you know the corpus answers, and run one agent goal with your own key. Check that the trace shows `knowledge_search` returning passages.
5. Unset `ADMIN_EMAIL` and `ADMIN_PASSWORD` on Brain after the first login.
6. **Move the agent to a per-org key (M-24).** The blueprint boots with the legacy global `SERVICE_API_KEY` so the first deploy works without a chicken-and-egg step. Replace it:
   - Signed in as the org's admin: `POST /api/v1/service-keys` with `{"name": "campusagent", "scopes": ["search", "documents:read"]}`. Or, from a Brain shell: `python scripts/create_service_key.py create --org <slug> --name campusagent`. The key is shown once.
   - Agent → Environment: set `KNOWLEDGE_BASE_API_KEY` to the new `cbk_...` key (replace the value wired from Brain), redeploy, and run `python cli.py check-kb` in an Agent shell: it must print `ok`.
   - Brain → Environment: delete `SERVICE_API_KEY`. The global key stops working; only per-org keys remain.
   - To rotate later: create a second key, switch the agent, then `DELETE /api/v1/service-keys/{id}` (or `create_service_key.py revoke --prefix ...`) for the old one. Revocation takes effect on the next request.

## Without Qdrant: vectors in Neon

Set `VECTOR_BACKEND=pgvector` on the Brain service and redeploy. `QDRANT_URL` and `QDRANT_API_KEY` are then ignored.

- On start-up the Brain embeds every chunk that has no vector, from the text already in Postgres. No upload and no file storage is needed for this. It uses `GEMINI_API_KEY`; if the quota runs out it logs the error and continues at the next start.
- The `vector` extension and the `chunk_vectors` table are created on first use. No Alembic migration is involved, so a rollback needs nothing extra.
- Check: `GET /health/ready` shows `"pgvector": "ok"`.
- Limit: search compares a question with all of one organization's vectors (no index). That suits thousands of chunks, not hundreds of thousands.
- `python scripts/reconcile_vectors.py --embed-missing` does the rebuild by hand.

## Rollback

The old stack was never changed, so rollback means "keep using it". Point users back at the old URLs.

- To roll back a bad deploy of the new stack, use Render → service → Deploys → pick the previous deploy → "Rollback". On Vercel, promote the previous deployment.
- Migrations only add things. If a code rollback lands on an older revision, `alembic downgrade` is available for each new migration, but you should rarely need it: older code ignores the added columns.
- The data copy is repeatable. Drop the new databases and collections and run step 2 again. `copy_qdrant.py` refuses to write over a non-empty collection, so deleting the old copy first has to be a deliberate step.

## Known limits of the free tier

- Render free services sleep after inactivity. The first request after that takes about 50 s, and the smoke test allows 90 s.
- One instance per service. The in-memory rate limits and run admission (M-16) assume this. A second instance needs a shared store first.
- Brain's image is large because of the OCR stack, so builds are slow.
