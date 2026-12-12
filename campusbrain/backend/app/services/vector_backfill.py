"""Embed chunks that have no vector, from the text in Postgres.

Used when the vector store is switched or emptied: the chunks are all there,
so nothing has to be re-read from file storage or uploaded again. It only adds
what is missing, so it is safe to run repeatedly.
"""

from __future__ import annotations

import logging

from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.infrastructure import vector_store
from app.infrastructure.embeddings.provider import get_embedding_provider
from app.models.chunk import Chunk
from app.models.organization import Organization
from app.services.vector_reconciliation import find_drift

logger = logging.getLogger("vector_backfill")

# Stored as they are embedded, so a failure part-way keeps what was done.
_BATCH = 20


def embed_missing(db: Session, org_id: int) -> int:
    """Returns how many vectors were added for this org."""
    missing = find_drift(db, org_id).missing_vector_chunk_ids
    if not missing:
        return 0
    provider = get_embedding_provider()
    done = 0
    for start in range(0, len(missing), _BATCH):
        chunks = db.query(Chunk).filter(Chunk.org_id == org_id,
                                        Chunk.id.in_(missing[start:start + _BATCH])).all()
        points = [{"chunk_id": c.id, "vector": provider.embed(c.text),
                   "payload": {"org_id": org_id, "document_id": c.document_id, "chunk_id": c.id,
                               "page_number": c.page_number, "text": c.text}}
                  for c in chunks]
        if points:
            vector_store.upsert(org_id, points)
            done += len(points)
        db.rollback()  # end the read transaction before the next slow batch
    return done


def backfill_all() -> int:
    """Every org. Never raises: one org's failure is logged and the rest run."""
    total = 0
    db = None
    try:
        db = SessionLocal()
        org_ids = [o.id for o in db.query(Organization).order_by(Organization.id)]
        for org_id in org_ids:
            try:
                added = embed_missing(db, org_id)
                total += added
                if added:
                    logger.warning("vector backfill: embedded %s chunk(s) for org %s", added, org_id)
            except Exception as e:  # noqa: BLE001
                db.rollback()
                logger.error("vector backfill stopped for org %s: %s (it resumes at the next start)",
                             org_id, type(e).__name__)
    except Exception as e:  # noqa: BLE001
        logger.error("vector backfill failed: %s", type(e).__name__)
    finally:
        if db is not None:
            db.close()
    return total
