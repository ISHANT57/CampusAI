#!/usr/bin/env bash
# Backup and restore drill (M-37), on a THROWAWAY stack (project
# campusai-drill, its own volumes and ports). Never touches a real stack.
#
#   bash deploy/scripts/drill.sh            # from the repository root
#
#  1. start the platform, seed data through the apps' own code (no key)
#  2. fingerprint every store, then back up
#  3. disaster: `down -v` deletes every volume
#  4. fresh stores, restore, then start the apps (migrations find head)
#  5. fingerprint again: must be identical; read the data back through the API
#  6. write deploy/drills/<date>.md, tear the stack down
set -euo pipefail
export MSYS_NO_PATHCONV=1

cd "$(dirname "$0")/../.."
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
# Inside the repo (git-ignored): a /tmp path from Git Bash names a different
# place to the Windows docker CLI.
mkdir -p deploy/backups/drill
ENV_FILE=deploy/backups/drill/.env.drill
rand() { head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n'; }
cat > "$ENV_FILE" <<ENV
COMPOSE_PROJECT_NAME=campusai-drill
POSTGRES_PASSWORD=$(rand)
S3_SECRET_KEY=$(rand)
BRAIN_JWT_SECRET=$(rand)$(rand)
AGENT_APP_SECRET=$(rand)$(rand)
BRAIN_PORT=18000
AGENT_PORT=18001
BACKUP_DIR=./backups/drill
ENV
dc() { docker compose -f deploy/compose.yaml --env-file "$ENV_FILE" "$@"; }
ops() { dc --profile ops run --rm -T ops "$@"; }
wait_http() {
  for _ in $(seq 1 90); do
    if curl -fsS "$1" >/dev/null 2>&1; then return 0; fi
    sleep 2
  done
  echo "timed out waiting for $1" >&2; return 1
}
cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then
    echo "== drill FAILED (exit $status): last app logs" >&2
    dc ps -a >&2 || true
    dc logs --no-color --tail 40 brain agent >&2 || true
  fi
  dc --profile ops down -v --remove-orphans >/dev/null 2>&1 || true
  rm -f "$ENV_FILE"
}
trap cleanup EXIT

echo "== 1. start and seed"
dc --profile ops build brain agent ops
dc up -d postgres qdrant objectstore
ops bucket
dc up -d brain agent
wait_http http://localhost:18000/health
wait_http http://localhost:18001/health
dc cp campusbrain/resources brain:/tmp/resources
SEED_OUT=$(dc exec -T brain python - < deploy/ops/seed_brain.py)
echo "$SEED_OUT" | grep -v SERVICE_KEY
KEY=$(echo "$SEED_OUT" | sed -n 's/^SERVICE_KEY=//p')
dc exec -T agent python - < deploy/ops/seed_agent.py
DOCS_BEFORE=$(curl -fsS -H "X-API-Key: $KEY" http://localhost:18000/api/v1/documents | python -c "import json,sys; print(json.load(sys.stdin)['total'])")

echo "== 2. fingerprint and back up"
dc stop brain agent          # quiesce writers: a consistent copy of every store
ops fingerprint "/backups/$STAMP-before.json"
ops backup "/backups/$STAMP"

echo "== 3. disaster: delete every volume"
dc down -v

echo "== 4. restore into fresh stores, then start the apps"
dc up -d postgres qdrant objectstore
ops restore "/backups/$STAMP"
ops fingerprint "/backups/$STAMP-after.json"
dc up -d brain agent
wait_http http://localhost:18000/health
wait_http http://localhost:18001/health

echo "== 5. verify"
ops compare "/backups/$STAMP-before.json" "/backups/$STAMP-after.json" | tee "deploy/backups/drill/$STAMP-compare.txt"
DOCS_AFTER=$(curl -fsS -H "X-API-Key: $KEY" http://localhost:18000/api/v1/documents | python -c "import json,sys; print(json.load(sys.stdin)['total'])")
RUNS_AFTER=$(dc exec -T postgres psql -U campusai -d campusagent -At -c "SELECT count(*) FROM runs WHERE status = 'completed'")
[ "$DOCS_BEFORE" = "$DOCS_AFTER" ] || { echo "documents via API: $DOCS_BEFORE before, $DOCS_AFTER after" >&2; exit 1; }

echo "== 6. report"
python - "$STAMP" "$DOCS_AFTER" "$RUNS_AFTER" <<'PY'
import json, sys, pathlib
stamp, docs, runs = sys.argv[1], sys.argv[2], sys.argv[3]
root = pathlib.Path("deploy/backups/drill")
manifest = json.loads((root / stamp / "manifest.json").read_text())
restore_s = (root / stamp / "restore-seconds.txt").read_text().strip()
size = sum(p.stat().st_size for p in (root / stamp).rglob("*") if p.is_file())
fp = manifest["fingerprint"]
tables = {db: sum(t["rows"] for t in v.values()) for db, v in fp["postgres"].items()}
out = pathlib.Path("deploy/drills") / f"{stamp[:8]}-backup-restore.md"
out.write_text(f"""# Backup and restore drill, {manifest['created_at']}

Run by `deploy/scripts/drill.sh` on a throwaway stack (project `campusai-drill`).

| | |
|---|---|
| Postgres | {', '.join(f'{db}: {n} rows in {len(fp['postgres'][db])} tables' for db, n in tables.items())} |
| Qdrant | {', '.join(f"{c}: {v['points']} points" for c, v in fp['qdrant'].items())} |
| Object storage | {fp['objects'].get('objects')} objects, {fp['objects'].get('bytes')} bytes |
| Backup size | {size} bytes |
| Backup time | {manifest['seconds']} s |
| Restore time (stores empty → data back) | {restore_s} s |
| Fingerprint before vs after | **identical** (every table's md5, every point's vector and payload, every object's sha256) |
| Read back through the API | {docs} documents via `GET /api/v1/documents` with the drill's service key; {runs} completed agent runs |

The disaster step was `docker compose down -v`: every volume deleted. Restore went into empty stores before the
apps started, so their start-up migrations found the schema already at head.
""", encoding="utf-8")
print(out)
PY
echo "drill passed"
