"""P1-17: the streaming chat must not use a DB session after it was closed.

FastAPI 0.115 runs a `yield` dependency's teardown (get_db's db.close())
BEFORE a StreamingResponse body is iterated. _stream_events used that
request-scoped session for retrieval and citation hydration, so every
streamed answer ran its queries on a session that had already been closed:
SQLAlchemy silently checks out a fresh connection for it, which nothing
closes until garbage collection.

Integration tier: real Postgres (the pool is what is being checked).
"""

import gc
import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.api.v1 import chat as chat_module
from app.core import database
from app.main import app

pytestmark = pytest.mark.skipif(
    "postgresql" not in os.getenv("DATABASE_URL", ""), reason="needs real Postgres"
)


@pytest.fixture
def instrumented(monkeypatch):
    events: list[str] = []
    request_sessions: list = []
    real_get_db = database.get_db

    def tracking_get_db():
        gen = real_get_db()
        db = next(gen)
        request_sessions.append(db)
        try:
            yield db
        finally:
            events.append("request_session_closed")
            gen.close()

    def fake_stream_answer(db, org_id, question, top_k=5, history=None):
        reused_closed = any(db is s for s in request_sessions) and "request_session_closed" in events
        events.append("stream_query_on_closed_request_session" if reused_closed else "stream_query_ok")
        db.execute(text("SELECT 1")).scalar()
        yield {"type": "delta", "text": "hi"}
        yield {"type": "done", "answer": "hi", "citations": [], "grounding": None}

    app.dependency_overrides[database.get_db] = tracking_get_db
    monkeypatch.setattr(chat_module, "stream_answer", fake_stream_answer)
    monkeypatch.setattr(chat_module, "_chat_org_id", lambda db, slug, creds: 1)
    yield events
    app.dependency_overrides.pop(database.get_db, None)


def _stream():
    # Not `with TestClient(...)`: that runs the app lifespan (ingestion
    # worker), which this test has no business starting.
    with TestClient(app).stream("POST", "/api/v1/chat/stream", json={"question": "hello"}) as r:
        assert r.status_code == 200
        body = "".join(r.iter_text())
    assert '"type": "done"' in body


def test_stream_does_not_query_through_the_closed_request_session(instrumented):
    _stream()
    assert "stream_query_on_closed_request_session" not in instrumented, instrumented
    assert "stream_query_ok" in instrumented


def test_stream_returns_its_connection_to_the_pool(instrumented):
    gc.collect()
    before = database.engine.pool.checkedout()
    for _ in range(3):
        _stream()
    # No gc.collect() here on purpose: a connection that only comes back when
    # the garbage collector happens to run is the leak being tested.
    assert database.engine.pool.checkedout() == before


def test_engine_checks_connections_before_use():
    """Neon (serverless Postgres) drops idle connections when its compute
    suspends; without pre-ping the first query after that fails."""
    assert database.engine.pool._pre_ping is True
