# Deployment

**Mode: BYOK-only.** Users bring their own AI provider. Hosted Trial Mode is
deferred and **disabled by default** — leave `HOSTED_API_KEY` unset and
`resolve()` refuses trial mode cleanly with `reason="hosted_unconfigured"`,
which a client renders as "connect a provider". There is a test for it.

## What this project actually needs

| Service | Needed | Note |
|---|---|---|
| **Render** | ✅ | the backend |
| **Neon Postgres** | ✅ | runs + steps. **A different database from Project 1's.** |
| Project 1 on Render | ✅ | reached over HTTPS with `X-API-Key` |
| Tavily | optional | only for `web_search` |
| **Vercel** | ✅ | the frontend, `frontend/` |
| **Supabase Storage** | ❌ never | this project stores no blobs |
| **Qdrant** | ❌ never | Project 1 owns the vectors; P2 reaches it over HTTP only |

Adding Supabase or Qdrant here would break the service boundary the whole
two-repo design exists to maintain.

---

## Deploy order — and the trap in it

The frontend needs the backend URL; the backend needs the frontend origin for
CORS. That looks circular, and the obvious workaround makes it worse.

**Do NOT deploy with `CORS_ALLOWED_ORIGINS=*` intending to fix it later.**
A wildcard disables credentials, so no identity cookie is sent, so every
request gets a *fresh* identity — `POST /runs` succeeds and the follow-up
`GET /runs/{id}` returns **404**, because the run belongs to an identity that
no longer exists. The frontend is broken, not merely insecure, and the symptom
points nowhere near CORS.

**The cycle breaks because Vercel URLs are predictable.** Choose the project
name first and the production origin is knowable before it exists:

| Step | Action |
|---|---|
| 1 | Decide the Vercel project name, e.g. `campusagent` → `https://campusagent.vercel.app` |
| 2 | Deploy the backend to Render with **both** origins already set (localhost for dev, the Vercel URL for prod) |
| 3 | Build the frontend against the live Render URL, locally — `localhost:5173` is already allow-listed |
| 4 | Deploy the frontend to Vercel with `VITE_API_BASE_URL=<render url>` |

No second CORS redeploy, and no window where the app is subtly broken.

## 1. Render

**New → Web Service → connect `ISHANT57/CampusAgent`.**

| Setting | Value |
|---|---|
| Root Directory | `backend` |
| Runtime | Docker |
| Instance Type | Free |
| Health Check Path | `/health` |

`/health` is deliberately dependency-free — it must not check Postgres, or a
30-second Neon blip would make Render kill and restart a healthy process,
turning a wobble into a cold start on top of it. Use `/health/deps` to check
dependencies by hand.

## 2. Environment variables

```bash
# --- Required ---------------------------------------------------------------
DATABASE_URL=postgresql+psycopg://...   # scheme is +psycopg, NOT +psycopg2
APP_SECRET=                             # secrets.token_urlsafe(32)
KNOWLEDGE_BASE_URL=https://campusbrain.onrender.com
KNOWLEDGE_BASE_API_KEY=                 # per-org CampusBrain key (cbk_...), see M-24; legacy: P1's SERVICE_API_KEY

# --- CORS ---------------------------------------------------------------------
# Set these BEFORE the frontend exists. Vercel URLs are derived from the
# project name, so the production origin is knowable in advance — which is what
# breaks the chicken-and-egg (see "Deploy order" below).
#
# "*" and credentialed CORS are mutually exclusive: browsers reject the pairing,
# the identity cookie is never sent, and every request looks like a brand-new
# visitor. app/main.py detects "*" and disables credentials rather than shipping
# a combination that cannot work.
CORS_ALLOWED_ORIGINS=http://localhost:5173,https://campusagent.vercel.app

# Vercel gives every PREVIEW deployment a unique host. Without this, previews
# break — and they break as a 404 on the run, not a CORS error, because the
# cookie is simply never sent. Anchored: an unanchored pattern would match
# evil-campusagent.vercel.app.attacker.com
CORS_ALLOWED_ORIGIN_REGEX=^https://campusagent-[a-z0-9-]+\.vercel\.app$

# --- Optional ---------------------------------------------------------------
TAVILY_API_KEY=
LOG_LEVEL=INFO

# --- Hosted trial: optional --------------------------------------------------
# Setting this enables trial mode. Since M-03 the quota IS enforced, counted
# from the runs table under an advisory lock (app/core/quota.py):
#   TRIAL_RUNS_PER_IDENTITY (24 h), TRIAL_RUNS_PER_IP (24 h),
#   TRIAL_GLOBAL_DAILY_RUNS (UTC day) -- the global one bounds the daily bill
#   whatever else happens; TRIAL_TOOLS and TRIAL_MAX_TOKENS bound each run.
# Size TRIAL_GLOBAL_DAILY_RUNS to what you can afford.
# HOSTED_API_KEY=

# --- Client IP behind the proxy (M-04) --------------------------------------
# How many proxies APPEND to X-Forwarded-For in front of the app. Per-IP rate
# limits and the trial per-IP quota use the entry this many places from the
# right; everything to its left is client-written and ignored. Default 1.
# Too small is safe (users behind the proxy share one bucket); too large lets
# clients spoof their IP. Verify after deploy (section 3).
# TRUSTED_PROXY_HOPS=1
```

⚠️ `DATABASE_URL` must use `postgresql+psycopg://`. Neon's dashboard copies
plain `postgresql://`, which SQLAlchemy resolves to psycopg2 — not installed
here. `config.py` rejects a psycopg2 URL by name rather than letting it fail
deep inside the dialect loader.

## 3. Verify

```bash
curl https://<app>.onrender.com/health          # {"status":"ok"}
curl https://<app>.onrender.com/health/deps     # database ok

curl -i -X POST https://<app>.onrender.com/api/v1/runs \
  -H "Content-Type: application/json" \
  -d '{"goal":"What is the minimum CGPA for a Sitare scholarship?",
       "byok":{"provider":"gemini","api_key":"YOUR_KEY"}}'
# 202 + run_id, Set-Cookie: cb_identity=...

curl -N -b "cb_identity=<from above>" \
  https://<app>.onrender.com/api/v1/runs/<id>/events
```

**Verify `TRUSTED_PROXY_HOPS`** (once per platform). Set `LOG_LEVEL=DEBUG`
temporarily, then send ONE fake entry:

```bash
curl -s -H "X-Forwarded-For: 203.0.113.9" https://<app>.onrender.com/api/v1/identity >/dev/null
```

Find `client_ip_resolved xff_entries=N` in the logs (only the count is logged,
never addresses). Your fake entry is one of the N; the proxies added the rest,
so set `TRUSTED_PROXY_HOPS=N-1`. Then set `LOG_LEVEL` back to `INFO`.

Without `HOSTED_API_KEY`, omitting `byok` returns **400
`hosted_unconfigured`** — the intended BYOK-only behaviour.

---

## What is protected

| Control | Where |
|---|---|
| Rate limiting | `10/min` create per browser identity (header, query or cookie token), plus `60/min` create per IP; `120/min` read; `20/min` new identities per IP. Client IP is taken from X-Forwarded-For counting `TRUSTED_PROXY_HOPS` entries from the right (see below) |
| Ownership (IDOR) | run reads require the identity that created them; 404 not 403 |
| Credential redaction | on **write**, so keys never reach Postgres |
| SSRF | provider base URLs and `web_read` resolve hosts and reject non-public addresses, and the socket is connected to the checked address (`core/net_guard.py`), so DNS rebinding cannot swap it. Outbound clients ignore `HTTP(S)_PROXY` |
| Code execution | `calculator` is an AST allow-list, not a sandbox |
| Abandoned runs | reaped at startup |

## Known limits

**One worker, deliberately.** Project 1 OOM'd on 512 Mi with four. Rate-limit
counters and background runs are both per-process, so a second worker would
halve the effective limit and split run state.

**Free tier sleeps after ~15 min idle.** The first request cold-starts (~50 s).
`POST /runs` returns 202 before any provider call, so acceptance is fast once
awake.

**In-process execution.** A restart loses running work. The trace survives and
the reaper marks it failed at next startup — nothing is left permanently in
`running`, but the run does not resume.

## Deferred, with the trigger

| Item | Ships when |
|---|---|
| Hosted Trial Mode + quota | after the product is stable — needs global ceiling, per-identity limits, abuse protection, monitoring |
| Identity-scoped repository | the next run-reading endpoint — currently ownership is enforced at the endpoint, not structurally |
| Run resumption | a restart losing work becomes painful |
| Shared rate-limit store | instance #2 |
