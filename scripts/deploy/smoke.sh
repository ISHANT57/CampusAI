#!/bin/sh
# Post-deploy smoke test for the campusai-* stack. Read-only except for one
# anonymous identity mint; it starts no runs and spends no LLM quota.
#
#   BRAIN=https://campusai-brain-api.onrender.com \
#   AGENT=https://campusai-agent-api.onrender.com \
#   AGENT_WEB=https://campusai-agent.vercel.app \
#   sh scripts/deploy/smoke.sh
#
# Free Render services sleep; the first request can take ~50 s, hence the
# long timeout. Exit code is the number of failed checks.
set -u
: "${BRAIN:?set BRAIN}" "${AGENT:?set AGENT}"
fails=0

check() {  # check <name> <expected-status> <url> [curl args...]
  name=$1; want=$2; url=$3; shift 3
  got=$(curl -s -o /tmp/smoke_body -w '%{http_code}' --max-time 90 "$@" "$url")
  if [ "$got" = "$want" ]; then echo "ok    $name ($got)"
  else echo "FAIL  $name: expected $want, got $got"; head -c 300 /tmp/smoke_body; echo; fails=$((fails+1)); fi
}

echo "== CampusBrain $BRAIN"
check "brain liveness"            200 "$BRAIN/health"
check "brain readiness (db+qdrant)" 200 "$BRAIN/health/ready"
check "brain storage"             200 "$BRAIN/health/storage"
check "search needs a credential" 401 "$BRAIN/api/v1/search" -X POST -H 'Content-Type: application/json' -d '{"query":"fees"}'
check "upload needs Content-Length" 411 "$BRAIN/api/v1/documents" -X POST -H 'Transfer-Encoding: chunked' -d ''

echo "== CampusAgent $AGENT"
check "agent liveness"            200 "$AGENT/health"
check "agent deps (db)"           200 "$AGENT/health/deps"
check "identity mint"             200 "$AGENT/api/v1/identity"
check "unknown run is 404"        404 "$AGENT/api/v1/runs/999999999"
check "providers catalogue"       200 "$AGENT/api/v1/providers"

if [ -n "${AGENT_WEB:-}" ]; then
  echo "== CORS from $AGENT_WEB"
  allow=$(curl -s -D - -o /dev/null --max-time 90 -H "Origin: $AGENT_WEB" "$AGENT/api/v1/identity" \
          | tr -d '\r' | awk -F': ' 'tolower($1)=="access-control-allow-origin"{print $2}')
  if [ "$allow" = "$AGENT_WEB" ]; then echo "ok    agent CORS allows the frontend"
  else echo "FAIL  agent CORS: allow-origin is '${allow:-none}', expected $AGENT_WEB"; fails=$((fails+1)); fi
fi

echo "== $fails failed"
exit "$fails"
