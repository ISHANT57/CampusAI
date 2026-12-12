"""The two vector stores, for tests that must hold on both."""

import os

import pytest

from app.infrastructure import pgvector_store


def _pgvector_available() -> bool:
    try:
        pgvector_store.ping()
        return True
    except Exception:  # noqa: BLE001 - no database or no extension: skip
        return False


HAS_QDRANT = bool(os.getenv("QDRANT_HOST") or os.getenv("QDRANT_URL"))
HAS_PGVECTOR = _pgvector_available()

BACKENDS = [
    pytest.param("qdrant", marks=pytest.mark.skipif(not HAS_QDRANT, reason="needs a real Qdrant")),
    pytest.param("pgvector", marks=pytest.mark.skipif(not HAS_PGVECTOR, reason="needs Postgres with pgvector")),
]
