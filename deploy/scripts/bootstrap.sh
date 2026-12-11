#!/usr/bin/env sh
# First start of a stack (M-37), from the repository root, after `up -d`:
#   sh deploy/scripts/bootstrap.sh [deploy/.env]
# 1. creates the documents bucket
# 2. creates CampusBrain's admin if ADMIN_EMAIL / ADMIN_PASSWORD are set (the
#    brain container already does this on every start; nothing to do here)
# 3. creates the agent's read-only service key for the default org and tells
#    you where to put it
set -eu
ENV_FILE=${1:-deploy/.env}
dc() { docker compose -f deploy/compose.yaml --env-file "$ENV_FILE" "$@"; }
dc --profile ops run --rm -T ops bucket
echo "Creating the agent's service key (shown once):"
dc exec -T brain python scripts/create_service_key.py create --org default --name campusagent \
    --scopes search,documents:read
echo "Put that key in $ENV_FILE as KNOWLEDGE_BASE_API_KEY, then: docker compose -f deploy/compose.yaml --env-file $ENV_FILE up -d agent"
echo "If the default org's chat is private, the key gets 403 until you open it:"
echo "  docker compose -f deploy/compose.yaml --env-file $ENV_FILE exec brain python scripts/set_chat_visibility.py default public --yes"
