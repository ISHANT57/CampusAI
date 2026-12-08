# CampusAI

CampusAI is a campus AI platform built from two services. Each service keeps its own code, tests, Dockerfile and deployment:

| Folder | Service | What it does |
|---|---|---|
| [campusagent/](campusagent/) | **CampusAgent** | Tool-calling ReAct agent and the main user interface. Includes provider adapters (Gemini, Anthropic, OpenAI-compatible), resumable SSE run traces, and an enforced hosted-trial quota. |
| [campusbrain/](campusbrain/) | **CampusBrain** | Multi-tenant RAG service. Includes a durable Postgres ingestion queue, hybrid search (dense + Postgres FTS, RRF) with Jina rerank, cited streaming answers, and per-org chat visibility. |

```
Browser ──▶ CampusAgent (FastAPI + React) ──X-API-Key──▶ CampusBrain (FastAPI + React)
                │ Postgres (runs/steps)                     │ Postgres · Qdrant · S3 storage
                └ LLM providers (BYOK / hosted trial)       └ Gemini embeddings + LLM · Jina rerank
```

This repository started as two separate repositories. Both were imported with their **full commit history**, each into its own folder.

## Engineering documents
- [ENGINEERING_AUDIT.md](ENGINEERING_AUDIT.md): code-verified audit, reproducible baselines, and prioritised issues
- [MASTER_ROADMAP.md](MASTER_ROADMAP.md): milestone plan
- [IMPLEMENTATION_TRACKER.md](IMPLEMENTATION_TRACKER.md): status, evidence and next task for every milestone
- [docs/learning/](docs/learning/): chapter-wise explanations of each shipped milestone

## CI
Each service has its own workflow, triggered only by changes inside its own folder:
- [.github/workflows/campusagent.yml](.github/workflows/campusagent.yml): ruff, mypy, pytest on Postgres 16, eslint, vitest, build, Playwright, Docker build
- [.github/workflows/campusbrain.yml](.github/workflows/campusbrain.yml): ruff, migrations from an empty database, fast pytest tier, frontend type-check and build

## Running the tests locally
Docker is required. The services pin Python 3.12. See the "Workspace" section of [IMPLEMENTATION_TRACKER.md](IMPLEMENTATION_TRACKER.md) and [scripts/](scripts/).
