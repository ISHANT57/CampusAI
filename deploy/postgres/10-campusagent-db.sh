#!/bin/sh
# First start only (an empty data volume): the image creates POSTGRES_DB
# (campusbrain); this adds the agent's database next to it.
set -e
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres -c "CREATE DATABASE campusagent"
