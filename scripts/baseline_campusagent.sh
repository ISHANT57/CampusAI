#!/bin/sh
# CI-equivalent baseline for CampusAgent backend (mirrors .github/workflows/ci.yml)
set -u
cp -r /src/backend /work && cd /work
export PYTHONDONTWRITEBYTECODE=1
pip install -q -r requirements-dev.txt 2>&1 | tail -3
cat > .env <<'EOF'
DATABASE_URL=postgresql+psycopg://postgres:postgres@cab-pg:5432/campusagent_test
APP_SECRET=ci-test-secret-not-for-production
KNOWLEDGE_BASE_URL=http://localhost:9
KNOWLEDGE_BASE_API_KEY=ci-test-key
GEMINI_API_KEY=ci-test-key
OPENROUTER_API_KEY=ci-test-key
LOG_LEVEL=WARNING
EOF
echo "### RUFF"; ruff check . 2>&1 | tail -5
echo "### MYPY"; mypy 2>&1 | tail -5
echo "### ALEMBIC"; alembic upgrade head 2>&1 | tail -3
echo "### PYTEST"; pytest -q -p no:cacheprovider 2>&1 | tail -25
echo "### PIP-AUDIT"; pip-audit -r requirements.txt 2>&1 | tail -15
