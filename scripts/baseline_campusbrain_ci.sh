#!/bin/sh
# CI-equivalent baseline for CampusBrain backend (mirrors .github/workflows/ci.yml)
set -u
cp -r /src/backend /work && cd /work
export PYTHONDONTWRITEBYTECODE=1
pip install -q ruff==0.14.5 fastapi==0.115.0 uvicorn==0.30.6 sqlalchemy==2.0.35 alembic==1.13.3 \
  psycopg2-binary==2.9.9 pydantic-settings==2.5.2 bcrypt==4.2.0 \
  "python-jose[cryptography]==3.3.0" email-validator==2.2.0 boto3==1.43.53 \
  python-multipart==0.0.12 langchain-text-splitters==0.3.0 \
  qdrant-client==1.11.3 slowapi==0.1.9 pytest==8.3.3 httpx==0.28.1 pip-audit 2>&1 | tail -3
export DATABASE_URL=postgresql+psycopg2://campusbrain:campusbrain_ci@cab-pg:5432/campusbrain
export JWT_SECRET_KEY=ci-only-not-a-real-secret
export STORAGE_ENDPOINT=http://localhost:9000 STORAGE_REGION=us-east-1 STORAGE_ACCESS_KEY=ci STORAGE_SECRET_KEY=ci
echo "### RUFF"; ruff check . 2>&1 | tail -5
echo "### ALEMBIC"; alembic upgrade head 2>&1 | tail -3
echo "### PYTEST-CI-TIER"
pytest -q -p no:cacheprovider tests/test_cache.py tests/test_retry.py tests/test_gemini_provider.py \
  tests/test_gemini_streaming.py tests/test_rag_citations.py tests/test_rag_streaming.py \
  tests/test_chat_org_routing.py tests/test_chat_stream_sse.py tests/test_audit_service.py \
  tests/test_ingestion_queue.py tests/test_document_processing_idempotency.py tests/test_usage_service.py \
  tests/test_service_api_key.py tests/test_redis_usage_boundary.py tests/test_eval_service.py 2>&1 | tail -15
echo "### PYTEST-FULL (incl. tests CI skips; Qdrant/storage absent)"
pytest -q -p no:cacheprovider tests 2>&1 | tail -30
echo "### PIP-AUDIT"; pip-audit -r requirements.txt --no-deps --disable-pip 2>&1 | tail -25
