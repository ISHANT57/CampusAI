#!/bin/sh
# Full CampusBrain backend suite against real Postgres + Qdrant + MinIO (S3-compatible).
set -u
apt-get update -qq >/dev/null 2>&1 && apt-get install -y -qq libmagic1 >/dev/null 2>&1
cp -r /src/backend /work && cd /work
export PYTHONDONTWRITEBYTECODE=1
pip install -q fastapi==0.115.0 uvicorn==0.30.6 sqlalchemy==2.0.35 alembic==1.13.3 \
  psycopg2-binary==2.9.9 pydantic-settings==2.5.2 bcrypt==4.2.0 \
  "python-jose[cryptography]==3.3.0" email-validator==2.2.0 boto3==1.43.53 python-magic==0.4.27 \
  python-multipart==0.0.12 langchain-text-splitters==0.3.0 \
  qdrant-client==1.11.3 slowapi==0.1.9 pytest==8.3.3 httpx==0.28.1 2>&1 | grep -v notice | tail -3
export DATABASE_URL=postgresql+psycopg2://campusbrain:campusbrain_ci@cab-pg:5432/campusbrain
export JWT_SECRET_KEY=ci-only-not-a-real-secret
export STORAGE_ENDPOINT=http://cab-minio:5000 STORAGE_REGION=us-east-1 STORAGE_ACCESS_KEY=minioci STORAGE_SECRET_KEY=minioci-secret
export QDRANT_HOST=cab-qdrant
python -c "import boto3;boto3.client('s3',endpoint_url='http://cab-minio:5000',aws_access_key_id='minioci',aws_secret_access_key='minioci-secret',region_name='us-east-1').create_bucket(Bucket='documents')"
echo "### PYTEST-FULL"
pytest -q -p no:cacheprovider -rfE tests > /tmp/o.txt 2>&1
tail -15 /tmp/o.txt
echo "429 count:"; grep -c "assert 429 == 200" /tmp/o.txt
grep -E "^E +(AssertionError|assert)" /tmp/o.txt | sort | uniq -c
echo "### ISOLATED"
for f in tests/test_integration_api.py tests/test_security.py; do pytest -q -p no:cacheprovider $f 2>&1 | tail -2; done
