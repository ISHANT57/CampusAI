"""Read-only access to an organization's knowledge base.

Shared by the REST endpoints (/search, /documents) and the MCP server
(M-25), so both surfaces return the same data under the same limits.
Every function takes the org id from the caller's credential, never from
user input.
"""

import time

from campusai_llm import telemetry as otel
# pyrefly: ignore [missing-import]
from sqlalchemy.orm import Session

from app.models.chunk import Chunk
from app.models.document import Document, DocumentStatus
from app.repositories.document_repository import DocumentRepository
from app.schemas.document import DocumentPage, DocumentText
from app.services.retrieval_service import hybrid_search, keyword_search, semantic_search

# Ceiling on one document-text response. Roughly 250k characters is ~60k
# tokens: already more than most consumers can use in one prompt, and enough
# to hurt a 512Mi instance if several land at once.
MAX_DOCUMENT_TEXT_CHARS = 250_000


class DocumentNotFound(Exception):
    pass


class DocumentTooLarge(Exception):
    """The message names the fix (a page range)."""


SEARCHES = otel.counter("campusai_brain_searches_total", "Searches through the API and MCP.", ("mode", "tenant"))
SEARCH_LATENCY = otel.histogram("campusai_brain_search_duration_seconds", "Search duration.", ("mode",))


def search(db: Session, org_id: int, query: str, top_k: int, mode: str) -> list[dict]:
    started = time.perf_counter()
    with otel.span("brain.search", {"campusai.search.mode": mode, "campusai.search.top_k": top_k,
                                    "campusai.tenant": str(org_id)}) as s:
        if mode == "semantic":
            hits = semantic_search(org_id, query, top_k, db=db)
        elif mode == "keyword":
            hits = keyword_search(db, org_id, query, top_k)
        else:
            hits = hybrid_search(db, org_id, query, top_k)
        otel.set_attributes(s, {"campusai.search.hits": len(hits)})
    SEARCHES.labels(mode, otel.tenant_label(org_id)).inc()
    SEARCH_LATENCY.labels(mode).observe(time.perf_counter() - started)
    return hits


def list_documents(
    db: Session,
    org_id: int,
    *,
    status: DocumentStatus | None = None,
    collection_id: int | None = None,
    limit: int = 100,
    offset: int = 0,
) -> tuple[list[Document], int]:
    query = db.query(Document).filter(Document.org_id == org_id)
    if status is not None:
        query = query.filter(Document.status == status)
    if collection_id is not None:
        query = query.filter(Document.collection_id == collection_id)
    total = query.count()
    return query.order_by(Document.id).offset(offset).limit(limit).all(), total


def document_text(
    db: Session, org_id: int, document_id: int, page_from: int | None = None, page_to: int | None = None
) -> DocumentText:
    """A document's full text, page by page, from its stored chunks.

    No re-extraction and no object-storage read: one ordered query plus a
    group-by. Raises DocumentNotFound or DocumentTooLarge."""
    document = DocumentRepository(db, org_id).get(document_id)
    if document is None:
        raise DocumentNotFound(document_id)

    query = db.query(Chunk).filter(Chunk.document_id == document_id, Chunk.org_id == org_id)
    if page_from is not None:
        query = query.filter(Chunk.page_number >= page_from)
    if page_to is not None:
        query = query.filter(Chunk.page_number <= page_to)
    chunks = query.order_by(Chunk.page_number, Chunk.chunk_index).all()

    # Bounded: an unbounded full-text response on a 512Mi instance is an OOM
    # waiting to happen (see DEPLOYMENT_JOURNAL.md).
    total_chars = sum(len(c.text) for c in chunks)
    if total_chars > MAX_DOCUMENT_TEXT_CHARS:
        raise DocumentTooLarge(
            f"Document text is {total_chars} characters, above the "
            f"{MAX_DOCUMENT_TEXT_CHARS} limit. Request a page range with "
            f"page_from/page_to (document has {document.page_count or '?'} pages)."
        )

    pages: dict[int, list[str]] = {}
    for chunk in chunks:
        pages.setdefault(chunk.page_number, []).append(chunk.text)
    return DocumentText(
        document_id=document.id,
        filename=document.filename,
        page_count=document.page_count,
        pages=[DocumentPage(page_number=n, text="\n".join(t)) for n, t in sorted(pages.items())],
    )
