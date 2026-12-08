"""Delete and re-index documents safely (M-10, P1-4).

There was no API for either. The only delete path was a CLI that removed the
vectors and the blob FIRST and then failed on a foreign key (ingestion_jobs and
usage_logs reference documents, with no cascade) -- leaving a document row with
no file and no vectors behind.

DELETE ORDER, and why it is safe now:

  1. Postgres, ONE transaction: ingestion jobs, the usage_logs reference
     (set NULL, so usage history survives), chunks, the document row.
     Either all of it happens or none of it does.
  2. Qdrant vectors, by the chunk ids read in step 1.
  3. The stored file.

After step 1 the document can no longer be cited: search only returns hits
whose chunk row exists (retrieval_service._only_live_chunks, M-09). If step 2
or 3 fails, what is left is an orphan vector or blob -- invisible to users,
logged, and found by scripts/reconcile_vectors.py. The old order failed the
other way round: a half-deleted document that still existed.

A document whose ingestion job is running is not deleted or re-queued: the
worker would write chunks for a row that no longer exists, or race a second
job over the same chunks. That is a 409, retried by the caller.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.infrastructure import storage
from app.models.chunk import Chunk
from app.models.document import Document, DocumentStatus
from app.models.ingestion_job import IngestionJob, IngestionJobStatus
from app.models.usage_log import UsageLog
from app.repositories.vector_repository import delete_points
from app.services import audit_service, ingestion_queue

logger = logging.getLogger(__name__)


class DocumentBusy(Exception):
    """An ingestion job for this document is running right now."""


class DocumentNotReindexable(Exception):
    """The original file is gone, so there is nothing to re-index from."""


@dataclass
class DeleteResult:
    document_id: int
    chunks_deleted: int
    vectors_deleted: bool
    file_deleted: bool


def _job_in(db: Session, document_id: int, statuses: set[IngestionJobStatus]) -> bool:
    return db.query(IngestionJob.id).filter(
        IngestionJob.document_id == document_id, IngestionJob.status.in_(statuses)
    ).first() is not None


def delete_document(db: Session, *, document: Document, user_id: int | None) -> DeleteResult:
    org_id, document_id, storage_key = document.org_id, document.id, document.storage_key
    if _job_in(db, document_id, {IngestionJobStatus.PROCESSING}):
        raise DocumentBusy(f"Document {document_id} is being processed; try again shortly.")

    # Read BEFORE deleting: chunk ids are the Qdrant point ids.
    chunk_ids = [row[0] for row in db.query(Chunk.id).filter(Chunk.document_id == document_id).all()]

    # 1. Postgres, atomically.
    db.query(IngestionJob).filter(IngestionJob.document_id == document_id).delete(synchronize_session=False)
    db.execute(update(UsageLog).where(UsageLog.document_id == document_id).values(document_id=None))
    db.query(Chunk).filter(Chunk.document_id == document_id).delete(synchronize_session=False)
    db.delete(document)
    audit_service.record(
        db, org_id=org_id, user_id=user_id, action="document.delete",
        resource_type="document", resource_id=document_id,
        detail={"filename": document.filename, "chunks": len(chunk_ids)},
    )
    db.commit()

    # 2. and 3. Best effort: what fails here is invisible to search and repairable.
    vectors_deleted = file_deleted = True
    try:
        delete_points(org_id, chunk_ids)
    except Exception as e:  # noqa: BLE001
        vectors_deleted = False
        logger.error("document %s deleted but its vectors were not: %s "
                     "(run scripts/reconcile_vectors.py --org %s --delete-orphans --yes)",
                     document_id, type(e).__name__, org_id)
    if storage_key:
        try:
            storage.delete_object(storage_key)
        except Exception as e:  # noqa: BLE001
            file_deleted = False
            logger.error("document %s deleted but its file %s was not: %s",
                         document_id, storage_key, type(e).__name__)
    return DeleteResult(document_id, len(chunk_ids), vectors_deleted, file_deleted)


def reindex_document(db: Session, *, document: Document, user_id: int | None) -> IngestionJob:
    """Queue the document to be processed again from its stored file.

    Covers both "re-index" (new chunking or embedding settings) and "retry a
    failed document". Processing is upsert-then-prune (document_processing_
    service), so the old chunks keep serving until the new ones exist.
    """
    if _job_in(db, document.id, {IngestionJobStatus.PENDING, IngestionJobStatus.PROCESSING}):
        raise DocumentBusy(f"Document {document.id} is already queued or being processed.")
    if not document.storage_key or not storage.object_exists(document.storage_key):
        raise DocumentNotReindexable(
            f"The original file for document {document.id} is not in storage; upload it again.")

    document.status = DocumentStatus.PENDING
    job = ingestion_queue.enqueue(db, org_id=document.org_id, document_id=document.id, user_id=user_id)
    audit_service.record(
        db, org_id=document.org_id, user_id=user_id, action="document.reindex",
        resource_type="document", resource_id=document.id, detail={"job_id": job.id},
    )
    db.commit()
    return job
