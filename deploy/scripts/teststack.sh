#!/usr/bin/env bash
# A throwaway, seeded, keyless stack for the M-34 telemetry check, the M-35
# failure experiments and the M-36 load tests. Project `campusai-test`, its
# own volumes and ports; never touches a real stack.
#
#   bash deploy/scripts/teststack.sh up [--observability]
#   bash deploy/scripts/teststack.sh down
#
# `up` builds the images, seeds CampusBrain with campusbrain/resources (an
# organisation, its documents, a service key) and starts the agent with that
# key and the scripted model (deploy/compose.test.yaml). Ports:
#   Brain 18100, agent 18101, mock model 18434 (fault controls),
#   with --observability: Jaeger 16686, Prometheus 9090, Grafana 3000.
#
# Other scripts source it for `tdc` (docker compose on this stack) and the
# URLs:  source deploy/scripts/teststack.sh env
set -euo pipefail
export MSYS_NO_PATHCONV=1

cd "$(dirname "${BASH_SOURCE[0]}")/../.."
TEST_DIR=deploy/backups/test
ENV_FILE=$TEST_DIR/.env.test
BRAIN_URL=http://localhost:18100
AGENT_URL=http://localhost:18101
MOCK_URL=http://localhost:18434

tdc() {
  local profiles=()
  if [ -f "$ENV_FILE" ] && grep -q '^OBSERVABILITY=1' "$ENV_FILE"; then profiles=(--profile observability); fi
  docker compose -f deploy/compose.yaml -f deploy/compose.test.yaml --env-file "$ENV_FILE" "${profiles[@]}" "$@"
}

wait_http() {
  for _ in $(seq 1 90); do
    if curl -fsS "$1" >/dev/null 2>&1; then return 0; fi
    sleep 2
  done
  echo "timed out waiting for $1" >&2
  tdc ps -a >&2 || true
  tdc logs --no-color --tail 30 brain agent >&2 || true
  return 1
}

rand() { head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n'; }

up() {
  mkdir -p "$TEST_DIR"
  local obs=0
  [ "${1:-}" = "--observability" ] && obs=1
  cat > "$ENV_FILE" <<ENV
COMPOSE_PROJECT_NAME=campusai-test
POSTGRES_PASSWORD=$(rand)
S3_SECRET_KEY=$(rand)
BRAIN_JWT_SECRET=$(rand)$(rand)
AGENT_APP_SECRET=$(rand)$(rand)
BRAIN_PORT=18100
AGENT_PORT=18101
BACKUP_DIR=./backups/test
OBSERVABILITY=$obs
# The web UIs, on their own ports, built to call this stack's APIs.
AGENT_UI_PORT=18080
BRAIN_UI_PORT=18081
AGENT_PUBLIC_URL=http://localhost:18101
BRAIN_PUBLIC_URL=http://localhost:18100
AGENT_CORS_ORIGINS=http://localhost:18080
BRAIN_CORS_ORIGINS=http://localhost:18081,http://localhost:18080
ENV
  if [ "$obs" = 1 ]; then echo "OTEL_EXPORTER_OTLP_ENDPOINT=http://jaeger:4318" >> "$ENV_FILE"; fi

  tdc --profile ops build brain agent ops
  tdc up -d postgres qdrant objectstore
  tdc --profile ops run --rm -T ops bucket
  tdc up -d brain
  wait_http "$BRAIN_URL/health"
  tdc cp campusbrain/resources brain:/tmp/resources
  local out key
  out=$(tdc exec -T brain python - < deploy/ops/seed_brain.py)
  echo "$out" | grep -v SERVICE_KEY
  key=$(echo "$out" | sed -n 's/^SERVICE_KEY=//p')
  echo "KNOWLEDGE_BASE_API_KEY=$key" >> "$ENV_FILE"
  tdc up -d
  wait_http "$AGENT_URL/health"
  echo "test stack up: Brain $BRAIN_URL, agent $AGENT_URL, mock model $MOCK_URL"
  echo "web: agent UI http://localhost:18080 (landing page; the app is /app), Brain UI http://localhost:18081"
  if [ "$obs" = 1 ]; then
    echo "Jaeger http://localhost:16686, Prometheus http://localhost:9090, Grafana http://localhost:3000"
  fi
}

down() {
  if [ -f "$ENV_FILE" ]; then
    tdc --profile ops --profile observability down -v --remove-orphans
    rm -f "$ENV_FILE"
  fi
}

case "${1:-}" in
  up) shift; up "$@" ;;
  down) down ;;
  env) ;;   # sourced: tdc, wait_http and the URLs only
  *) echo "usage: $0 up [--observability] | down" >&2; exit 2 ;;
esac
