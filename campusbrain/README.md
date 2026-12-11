# CampusBrain

A multi-tenant RAG (retrieval-augmented generation) platform. Institutions upload their documents, and visitors ask questions in plain language and get answers that cite the exact document and page they came from.

**Live:** [campus-brain-inky.vercel.app](https://campus-brain-inky.vercel.app) (the "Ask Sitare" chatbot for Sitare University)

![CI](https://github.com/ISHANT57/CampusBrain/actions/workflows/ci.yml/badge.svg)
![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![React](https://img.shields.io/badge/React-18-61DAFB?logo=react&logoColor=black)
![TypeScript](https://img.shields.io/badge/TypeScript-3178C6?logo=typescript&logoColor=white)

## Overview

College information lives in scattered PDFs, slide decks and spreadsheets, and students end up hunting through them for one answer. CampusBrain ingests those files (with OCR for scanned pages), indexes them per organization, and answers questions using hybrid retrieval (vector + keyword search) and a Gemini model. Every answer cites its sources, and if nothing relevant is retrieved the system refuses instead of guessing. Each organization's documents live in their own vector collection, so tenants never see each other's content.

## Features

- **Cited answers.** Responses carry numbered citations (document, page, excerpt). Only sources the answer actually cites are returned, and markers are renumbered to stay contiguous.
- **No-evidence refusal.** If the best semantic match falls below a relevance threshold, the model is not asked to answer.
- **Grounding data per answer.** Each response includes the measured basis: best similarity score, chunks retrieved vs. cited, and whether it refused.
- **Hybrid retrieval.** Qdrant vector search and Postgres full-text search fused with Reciprocal Rank Fusion, with optional cross-encoder reranking (Jina).
- **Multi-format ingestion.** PDF, DOCX/DOC, PPTX/PPT, XLSX/XLS, CSV, Markdown, TXT, JSON, HTML and XML. PDF pages with no usable text layer (scans) go through PaddleOCR. Uploads are validated by sniffed MIME type, not just extension.
- **Durable background ingestion.** A Postgres-backed job queue with retries, backoff and recovery of stale jobs, run by an in-process worker.
- **Streaming chat.** Answers stream over Server-Sent Events. The public chat needs no account. Conversation history is kept in the browser.
- **Multi-tenant.** Each organization gets its own chat URL (`/sitare`, `/goqii`) and its own Qdrant collection.
- **Admin side.** JWT login with admin / super-admin roles and a document upload page, plus admin-only API endpoints for the audit log, token usage with estimated cost per organization, and answer-quality trace stats.
- **Service API key.** A read-only `X-API-Key` credential for machine clients, accepted only on `POST /api/v1/search`.
- **Operational basics.** Per-route rate limits, a basic prompt-injection filter on retrieved text, structured JSON logs with request IDs, liveness/readiness probes, a `/metrics` endpoint, and an optional Redis cache for query embeddings.
- **Frontend.** Command palette, keyboard shortcuts, light/dark theme, installable as a PWA.

## Tech stack

- **Backend:** Python 3.12, FastAPI, SQLAlchemy, Alembic, Pydantic Settings, SlowAPI
- **Retrieval and AI:** Gemini (embeddings and answer generation), Qdrant, Postgres full-text search, Jina reranker (optional), LangChain text splitters
- **Document processing:** PyMuPDF, unstructured, PaddleOCR, python-magic
- **Data and storage:** PostgreSQL (Neon in production), Qdrant (Qdrant Cloud in production), Supabase Storage (S3 API via boto3), Upstash Redis (optional)
- **Frontend:** React 18, TypeScript, Vite, Tailwind CSS, Radix UI, react-markdown
- **Infra:** Docker Compose for local dev, Render (backend) + Vercel (frontend), GitHub Actions CI

## How it works

```mermaid
flowchart LR
    subgraph Ingestion
        U[Admin upload or tools/ingest.py] --> S[(Supabase Storage)]
        U --> Q[Postgres job queue]
        Q --> X[Extract + OCR] --> C[Chunk] --> E[Gemini embeddings]
        E --> V[(Qdrant, one collection per org)]
        C --> P[(Postgres chunks + full-text index)]
    end
    subgraph Query
        A[Question] --> H[Hybrid search: vector + keyword, RRF]
        V --> H
        P --> H
        H --> R[Optional rerank] --> G{Relevant enough?}
        G -- no --> N[Refuse]
        G -- yes --> L[Gemini answer with citations] --> O[SSE stream to the browser]
    end
```

The public chat endpoints (`/api/v1/chat/...`) resolve the organization from the URL slug and need no login. Uploads, document access and `/search` take the organization from a verified admin JWT (or the service API key), never from the URL.

### Related project

[CampusAgent](https://github.com/ISHANT57/CampusAgent) ([live](https://campus-agent-six.vercel.app)) is an agent built on top of CampusBrain. Its `knowledge_search` tool calls CampusBrain's `POST /api/v1/search` with the read-only service API key.

## Getting started

### Prerequisites

- Docker with Docker Compose
- A [Gemini API key](https://aistudio.google.com/apikey) (embeddings and answers)
- A Supabase project with a private Storage bucket named `documents` and an S3 access key. There is no local object-storage container; dev uses Supabase too.

### 1. Configure

```bash
cp .env.example .env
```

Then fill in at least `GEMINI_API_KEY` and the `STORAGE_*` values. The other values in `.env.example` have working dev defaults.

### 2. Start the stack

```bash
docker compose -f docker/docker-compose.yml --env-file .env up -d --build
```

| Service | URL |
| --- | --- |
| Frontend | http://localhost:5173 |
| Backend API | http://localhost:8000 (Swagger UI at `/docs`) |
| Qdrant | http://localhost:6333/dashboard |
| Postgres | localhost:5432 |

### 3. Migrate, set up the organization, create an admin

```bash
# Apply database migrations (the dev container does not run them on start)
docker compose -f docker/docker-compose.yml --env-file .env exec backend alembic upgrade head

# The migrations seed organization 1 with slug "default", but the frontend and
# the un-suffixed /chat route use the slug "sitare" (see frontend/src/orgs.ts).
# Point organization 1 at that slug:
docker compose -f docker/docker-compose.yml --env-file .env exec postgres \
  psql -U campusbrain -d campusbrain -c "UPDATE organizations SET slug='sitare' WHERE id=1;"

# Create an admin account (password must be at least 12 characters; you will be prompted)
docker compose -f docker/docker-compose.yml --env-file .env exec backend \
  python scripts/create_admin.py --email you@example.edu
```

There is no public sign-up. Students use the chat without an account, and admin accounts are created only with `scripts/create_admin.py`.

### 4. Add documents

Either log in at http://localhost:5173/admin/login and upload files, or bulk-load the sample corpus in `resources/`:

```bash
docker compose -f docker/docker-compose.yml --env-file .env exec backend python /tools/ingest.py /resources
```

Then open http://localhost:5173 and ask a question.

### Environment variables

| Variable | Required | Purpose |
| --- | --- | --- |
| `JWT_SECRET_KEY` | yes | Signs admin session tokens |
| `STORAGE_ENDPOINT`, `STORAGE_REGION`, `STORAGE_ACCESS_KEY`, `STORAGE_SECRET_KEY` | yes | Supabase Storage S3 credentials |
| `STORAGE_BUCKET_NAME` | no | Bucket name (default `documents`) |
| `GEMINI_API_KEY` | yes, in practice | Embeddings and answer generation |
| `GEMINI_LLM_MODEL` | no | Override the default Gemini answer model |
| `EMBEDDING_MODEL`, `EMBEDDING_DIM` | no | Embedding model and vector size (changing the size recreates collections) |
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, `POSTGRES_PORT` | dev | Local Postgres |
| `DATABASE_URL` | prod | Full Postgres URL (e.g. Neon); takes priority over `POSTGRES_*` |
| `QDRANT_PORT` | dev | Host port for local Qdrant |
| `QDRANT_URL`, `QDRANT_API_KEY` | prod | Qdrant Cloud; take priority over `QDRANT_HOST` / `QDRANT_INTERNAL_PORT` |
| `CORS_ALLOWED_ORIGINS` | prod | Comma-separated allowed origins (`*` is for dev only) |
| `JWT_ALGORITHM`, `JWT_EXPIRE_MINUTES` | no | Token settings (defaults `HS256`, `60`) |
| `SERVICE_API_KEY`, `SERVICE_API_KEY_ORG_ID` | no | Read-only machine credential for `POST /api/v1/search` |
| `JINA_API_KEY`, `RERANK_MODEL` | no | Enables reranking; without it, fused RRF order is used |
| `UPSTASH_REDIS_REST_URL`, `UPSTASH_REDIS_REST_TOKEN` | no | Query-embedding cache; disabled when unset |
| `LLM_FALLBACK_PROVIDER`, `LLM_FALLBACK_MODEL`, `LLM_FALLBACK_API_KEY` | no | Second answer model, any name in `libs/campusai-llm` `catalogue.json`. Tried when Gemini fails; for a streamed answer only before the first token (M-28) |
| `OPENROUTER_API_KEY`, `LLM_MODEL` | no | Key and model for `LLM_FALLBACK_PROVIDER=openrouter` when the `LLM_FALLBACK_*` ones are blank |
| `RAG_PROMPT_VERSION` | no | `v2` (default) or `v3`, which fences each retrieved passage as a `<source>` element (M-15; see `eval/README.md`) |
| `LLM_TEMPERATURE`, `LLM_MAX_OUTPUT_TOKENS`, `LLM_TIMEOUT_SECONDS` | no | Defaults `1.0`, none (the model's limit), `120` |
| `LLM_RETRY_ATTEMPTS`, `LLM_RETRY_MAX_DELAY_SECONDS`, `LLM_BREAKER_FAILURES`, `LLM_BREAKER_RESET_SECONDS` | no | Retries on 429/5xx/timeouts (default 3, waits up to 8 s) and the circuit breaker (opens after 5 failures in a row, probes after 30 s). Usage, cost and circuit state are on `/metrics` |

Answer generation runs on the shared provider library [`libs/campusai-llm`](../libs/campusai-llm/README.md) (M-28), the same one CampusAgent uses. The image is built from the repo root: `docker build -f campusbrain/backend/Dockerfile .` (the compose files do this). For local development without Docker, install it first: `pip install -e ../../libs/campusai-llm` from `backend/`.
| `ADMIN_EMAIL`, `ADMIN_PASSWORD` | no | Read by `backend/scripts/render-start.sh` to bootstrap an admin on boot |
| `VITE_API_BASE_URL` | prod (frontend) | Backend URL for the deployed frontend; in dev, Vite proxies `/api` |

See `.env.example` and `.env.production.example` for the full annotated lists.

### Tests

```bash
docker compose -f docker/docker-compose.yml --env-file .env exec backend python -m pytest tests/ -v
```

CI (`.github/workflows/ci.yml`) runs `ruff`, migrations against a fresh Postgres, the subset of tests that need no Qdrant or object storage, and the frontend type check and build (`npm run build`).

### Deployment

Production runs the backend on Render (`sh scripts/render-start.sh`, which runs migrations and starts uvicorn) and the frontend on Vercel. See [DEPLOYMENT.md](DEPLOYMENT.md). `docker/docker-compose.prod.yml` is a documented self-hosted alternative; see [docker/README.md](docker/README.md).

## Project structure

```
backend/
  app/
    api/v1/          FastAPI routers: auth, chat, documents, search, audit, usage, evaluation
    core/            config, database, auth/security, rate limiting, observability, metrics
    infrastructure/  Gemini/OpenRouter providers, Qdrant, storage, reranker, cache
    services/        RAG, retrieval, extraction, chunking, ingestion queue, guardrails
    models/ schemas/ repositories/
  alembic/           database migrations
  scripts/           create_admin.py, render-start.sh
  tests/
frontend/src/        React app: public chat (/:orgSlug) and admin (/admin)
docker/              Compose files (dev + self-hosted prod) and nginx config
tools/               ingest.py (bulk-load a folder of documents)
resources/           sample corpus used for testing retrieval
```

Design and planning docs are in the repo root: [PRD](prd.md), [Architecture](Articheture.md), [Documentation](DOCUMENTATION.md), [Diagrams](DIAGRAMS.md), [Roadmap](Roadmap.md), [Engineering roadmap](ENGINEERING_ROADMAP.md), [Development strategy](DEVELOPMENT_STRATEGY.md), [Operations runbook](OPERATIONS_RUNBOOK.md).
