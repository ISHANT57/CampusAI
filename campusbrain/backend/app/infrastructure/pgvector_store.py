"""Vectors in the application's own Postgres (pgvector), selected with
VECTOR_BACKEND=pgvector. For deployments without a Qdrant: one service fewer
to run, pay for, or lose to a free tier's inactivity policy. Storage only:
the rules (when a dimension mismatch raises) live in vector_store.

Same contract as the Qdrant store: the point id is the chunk id, and vectors
are written on their own connection, not inside the ingestion transaction
(search and reconciliation already treat Postgres `chunks` as the truth).

Search is exact, with no ANN index: each query is compared with all of one
org's vectors. That is full recall and quick for thousands of chunks; a corpus
of hundreds of thousands would want an HNSW index, which needs a fixed
dimension.

The table is created on first write, not by a migration: the extension does
not exist on a plain postgres image (the compose stack), and leaving the
Alembic history alone keeps a rollback to older code possible.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.database import engine

TABLE = "chunk_vectors"

# Set once the table has been seen; it is never dropped by the application.
_table_seen = False


@contextmanager
def _conn(db: Session | None) -> Iterator[Any]:
    """The caller's session when there is one (a request already holds a
    connection; taking a second would halve the pool), else a short one."""
    if db is not None:
        yield db
    else:
        with engine.begin() as conn:
            yield conn


def _literal(vector: list[float]) -> str:
    return "[" + ",".join(repr(float(x)) for x in vector) + "]"


def has_table(db: Session | None = None) -> bool:
    global _table_seen
    if not _table_seen:
        with _conn(db) as c:
            _table_seen = bool(c.execute(text(f"SELECT to_regclass('{TABLE}') IS NOT NULL")).scalar())
    return _table_seen


def ensure_schema() -> None:
    global _table_seen
    if has_table():
        return
    with engine.begin() as c:
        # Two writers creating it at once would collide on the catalog.
        c.execute(text(f"SELECT pg_advisory_xact_lock(hashtext('{TABLE}'))"))
        c.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        c.execute(text(
            f"CREATE TABLE IF NOT EXISTS {TABLE} ("
            " chunk_id integer PRIMARY KEY,"
            " org_id integer NOT NULL,"
            " embedding vector NOT NULL)"))
        c.execute(text(f"CREATE INDEX IF NOT EXISTS ix_{TABLE}_org_id ON {TABLE} (org_id)"))
    _table_seen = True


def dimension(org_id: int, db: Session | None = None) -> int | None:
    """Size of the org's stored vectors, or None if it has none."""
    if not has_table(db):
        return None
    with _conn(db) as c:
        return c.execute(text(f"SELECT vector_dims(embedding) FROM {TABLE} WHERE org_id = :o LIMIT 1"),
                         {"o": org_id}).scalar()


def upsert(org_id: int, points: list[dict], dim: int) -> None:
    if not points:
        return
    for p in points:
        if len(p["vector"]) != dim:
            raise ValueError(f"vector for chunk {p['chunk_id']} has {len(p['vector'])} values, expected {dim}")
    with engine.begin() as c:
        c.execute(
            text(f"INSERT INTO {TABLE} (chunk_id, org_id, embedding) VALUES (:id, :o, CAST(:v AS vector)) "
                 "ON CONFLICT (chunk_id) DO UPDATE SET org_id = EXCLUDED.org_id, embedding = EXCLUDED.embedding"),
            [{"id": p["chunk_id"], "o": org_id, "v": _literal(p["vector"])} for p in points],
        )


def delete(org_id: int, point_ids: list[int]) -> None:
    if not point_ids or not has_table():
        return
    with engine.begin() as c:
        c.execute(text(f"DELETE FROM {TABLE} WHERE org_id = :o AND chunk_id = ANY(:ids)"),
                  {"o": org_id, "ids": list(point_ids)})


def search(org_id: int, vector: list[float], limit: int, db: Session | None = None) -> list[dict]:
    """Nearest chunks by cosine similarity, this org's only. Both sides of the
    join are filtered by org: the filter is the tenant boundary here (Qdrant
    has a collection per org). Vectors whose chunk row is gone never match."""
    if not has_table(db):
        return []
    with _conn(db) as c:
        rows = c.execute(
            text(f"SELECT v.chunk_id, c.document_id, c.page_number, c.text,"
                 " 1 - (v.embedding <=> CAST(:q AS vector)) AS score"
                 f" FROM {TABLE} v JOIN chunks c ON c.id = v.chunk_id AND c.org_id = v.org_id"
                 " WHERE v.org_id = :o"
                 " ORDER BY v.embedding <=> CAST(:q AS vector), v.chunk_id LIMIT :n"),
            {"o": org_id, "q": _literal(vector), "n": limit},
        ).mappings().all()
    return [{"score": float(r["score"]), "chunk_id": r["chunk_id"], "document_id": r["document_id"],
             "page_number": r["page_number"], "text": r["text"]} for r in rows]


def ids(org_id: int) -> set[int]:
    if not has_table():
        return set()
    with engine.begin() as c:
        return {r[0] for r in c.execute(text(f"SELECT chunk_id FROM {TABLE} WHERE org_id = :o"), {"o": org_id})}


def delete_org(org_id: int) -> int:
    """Drop every vector of one org. Returns how many."""
    if not has_table():
        return 0
    with engine.begin() as c:
        return c.execute(text(f"DELETE FROM {TABLE} WHERE org_id = :o"), {"o": org_id}).rowcount


def ping() -> None:
    """Raise unless this database can hold vectors."""
    with engine.connect() as c:
        if c.execute(text("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")).scalar() is None:
            raise RuntimeError("the pgvector extension is not available in this database")
