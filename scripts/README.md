# Baseline runners

Each script runs inside `python:3.12-slim` on the `campusai-baseline` Docker network. The service repository is mounted read-only at `/src`. To start the required containers, follow the "Workspace" section of `../IMPLEMENTATION_TRACKER.md`.

Example:

    docker run --rm --network campusai-baseline -v "<repo>:/src:ro" -v "<this dir>/baseline_campusagent.sh:/b.sh:ro" python:3.12-slim sh /b.sh
