import re

from sqlalchemy import text as sql_text
from sqlalchemy.orm import Session

from campusai_llm import telemetry as otel

from app.core.config import settings
from app.infrastructure import cache, vector_store
from app.infrastructure.embeddings.provider import get_embedding_provider
from app.infrastructure.reranker import rerank

# Reciprocal Rank Fusion constant. 60 is the value from the original RRF paper
# and the de-facto default; it damps the influence of any single ranking.
RRF_K = 60

# How many fused candidates get reranked. Matches what the two arms already
# over-fetch, so this costs an API call rather than extra retrieval. Raising it
# widens the net the cross-encoder can rescue a buried chunk from, at a linear
# cost in rerank tokens — 20 chunks is roughly 5k tokens per question.
RERANK_CANDIDATES = 20


@otel.traced("brain.embed_query")
def _embed_query(query: str) -> list[float]:
    """Embed a query, through the cache when one is configured.

    Keyed on (model, dim) + query text: if the embedding model or the
    Matryoshka truncation (ADR-009) ever changes, old cached vectors are
    simply never looked up again rather than being served at the wrong
    dimension.
    """
    namespace = f"{settings.embedding_model}:{settings.embedding_dim}"
    cached = cache.get_embedding(namespace, query)
    if cached is not None:
        return cached
    vector = get_embedding_provider().embed(query)
    cache.set_embedding(namespace, query, vector)
    return vector


@otel.traced("brain.retrieve.semantic")
def semantic_search(org_id: int, query: str, top_k: int = 5, db: Session | None = None) -> list[dict]:
    """Embed the query and return the top-k nearest chunks from this org's
    collection only. Cross-org isolation is structural: we only ever query
    org_{org_id}'s collection, never another's.

    With `db` (every app caller passes it), hits are checked against the live
    `chunks` table and served with Postgres's text -- see _only_live_chunks.
    """
    # Read path: never creates or deletes a collection (M-02). An org that has
    # never uploaded has nothing to search; a dimension mismatch raises.
    if not vector_store.collection_ready_for_search(org_id):
        return []
    query_vector = _embed_query(query)

    # Over-fetch when filtering, so dropping orphans still leaves top_k.
    limit = top_k * 2 if db is not None else top_k
    hits = vector_store.get_client().search(
        collection_name=vector_store.collection_name(org_id),
        query_vector=query_vector,
        limit=limit,
        with_payload=True,
    )
    results = [
        {
            "score": hit.score,
            "chunk_id": hit.payload["chunk_id"],
            "document_id": hit.payload["document_id"],
            "page_number": hit.payload["page_number"],
            "text": hit.payload["text"],
        }
        for hit in hits
    ]
    if db is not None:
        results = _only_live_chunks(db, org_id, results)
    return results[:top_k]


def _only_live_chunks(db: Session, org_id: int, hits: list[dict]) -> list[dict]:
    """Drop vectors whose chunk row no longer exists, and serve Postgres's text.

    P1-3: Qdrant and Postgres are written separately with no shared
    transaction. A vector upserted before a Postgres failure, or left behind by
    a half-finished delete, used to be returned with whatever text its payload
    carried -- an answer citing a chunk that does not exist, or a document an
    admin had removed. Postgres is the source of truth: a hit counts only if
    its chunk row exists in this org, and its text is read from that row.
    """
    if not hits:
        return hits
    ids = [int(h["chunk_id"]) for h in hits]
    rows = db.execute(
        sql_text(
            "SELECT id, document_id, page_number, text FROM chunks "
            "WHERE org_id = :org_id AND id = ANY(:ids)"
        ),
        {"org_id": org_id, "ids": ids},
    ).mappings().all()
    live = {r["id"]: r for r in rows}
    out = []
    for hit in hits:
        row = live.get(int(hit["chunk_id"]))
        if row is None:
            continue
        out.append({**hit, "document_id": row["document_id"],
                    "page_number": row["page_number"], "text": row["text"]})
    return out


# A term in more than this share of the corpus is treated as noise and left
# out of the tsquery. Postgres's english dictionary already drops true
# stopwords ("how", "or", "at"), but not the words that are merely ubiquitous
# in *this* corpus — "student" is in 66% of chunks of a college prospectus.
#
# Calibrated, not guessed, and worth re-measuring against a different corpus:
# the thing this has to separate is a company name from the boilerplate around
# it. Measured on the current 273 chunks — "klearnow" 5%, "job" 10%, "ai" 15%,
# "currently" 23%, "internship" 27%, "students" 66%. 0.10 sits above every
# proper noun and below every filler word, and moved the two chunks that
# actually answer "how many students at klearnow" from unranked to 1st and
# 7th. Too low is the dangerous direction: at 0.02 the company name itself
# gets dropped and the arm returns nothing useful.
COMMON_TERM_RATIO = 0.10


def _to_or_tsquery(query: str) -> str:
    """Build an OR tsquery from free text.

    plainto_tsquery ANDs every term, so a natural-language question
    ("what programming languages are taught in year 1?") matches nothing
    unless a chunk contains all of those words. OR-ing the terms and letting
    ts_rank order the results is what actually gives BM25-like behaviour.
    """
    terms = [t for t in re.split(r"\W+", query) if t]
    return " | ".join(terms)


def _discriminating_terms(db: Session, org_id: int, terms: list[str]) -> list[str]:
    """Drop the query terms that are too common in this corpus to rank on.

    ts_rank has no IDF — it scores on how often a lexeme occurs *within* a
    chunk and knows nothing about how many other chunks contain it. So in
    "how many students are pursuing an internship at klearnow", `student`
    (66% of chunks) and `klearnow` (4%) counted the same, and chunks stuffed
    with the boilerplate words outranked the three that actually name the
    company. Catching rare proper nouns is the entire reason this arm exists
    alongside semantic search, so the common words have to go.

    Falls back to every term when they're all common — for a question like
    "what do students study", dropping them all would leave no query at all,
    and the old behaviour is the right answer there.
    """
    rows = db.execute(
        sql_text(
            """
            SELECT t.term,
                   (SELECT count(*) FROM chunks c
                     WHERE c.org_id = :org_id
                       AND c.search_vector @@ plainto_tsquery('english', t.term)) AS ndoc,
                   (SELECT count(*) FROM chunks c WHERE c.org_id = :org_id) AS total
            FROM unnest(CAST(:terms AS text[])) AS t(term)
            """
        ),
        {"terms": terms, "org_id": org_id},
    ).mappings().all()

    # plainto_tsquery stems each term the same way the indexed vector was
    # stemmed, so "pursuing"/"students" are counted as "pursu"/"student"
    # without this needing its own stemmer.
    rare = [r["term"] for r in rows if r["ndoc"] <= r["total"] * COMMON_TERM_RATIO]
    return rare or terms


@otel.traced("brain.retrieve.keyword")
def keyword_search(db: Session, org_id: int, query: str, top_k: int = 5) -> list[dict]:
    """Postgres full-text search. Catches exact terms (course codes, acronyms,
    proper nouns) that embeddings blur together."""
    terms = [t for t in re.split(r"\W+", query) if t]
    if not terms:
        return []
    tsquery = _to_or_tsquery(" ".join(_discriminating_terms(db, org_id, terms)))
    if not tsquery:
        return []

    rows = db.execute(
        sql_text(
            """
            SELECT id, document_id, page_number, text,
                   ts_rank(search_vector, to_tsquery('english', :q)) AS rank
            FROM chunks
            WHERE org_id = :org_id
              AND search_vector @@ to_tsquery('english', :q)
            -- id breaks ties: without it Postgres returns equal ranks in
            -- whatever order the plan produces, and the same query could
            -- rank differently run to run (M-33: the eval gate needs
            -- repeatable numbers).
            ORDER BY rank DESC, id
            LIMIT :top_k
            """
        ),
        {"q": tsquery, "org_id": org_id, "top_k": top_k},
    ).mappings().all()

    return [
        {
            "score": float(r["rank"]),
            "chunk_id": r["id"],
            "document_id": r["document_id"],
            "page_number": r["page_number"],
            "text": r["text"],
        }
        for r in rows
    ]


@otel.traced("brain.retrieve.hybrid")
def hybrid_search(db: Session, org_id: int, query: str, top_k: int = 5) -> list[dict]:
    """Reciprocal Rank Fusion of semantic + keyword results, then a rerank.

    RRF fuses on *rank position*, not raw score — deliberate, because cosine
    similarity (0-1) and ts_rank (unbounded) aren't comparable numbers. Each
    list contributes 1/(K + rank) per chunk, so agreeing on a chunk beats
    ranking it first in only one list.

    Fusion decides which chunks are candidates; the reranker decides which of
    them actually answer the question. Both retrieval arms rank on evidence
    that is individually weak — embedding similarity is nearly flat across
    this corpus, and ts_rank has no IDF — whereas a cross-encoder reads the
    question and the chunk together. When no reranker is configured or the
    call fails, the fused order stands and behaviour is unchanged.
    """
    # Over-fetch from each source so fusion has candidates to work with.
    fetch = max(top_k * 4, 20)
    semantic = semantic_search(org_id, query, fetch, db=db)
    keyword = keyword_search(db, org_id, query, fetch)

    fused: dict[int, dict] = {}
    for source, ranked_list in (("semantic", semantic), ("keyword", keyword)):
        for rank, hit in enumerate(ranked_list, start=1):
            entry = fused.setdefault(hit["chunk_id"], {**hit, "score": 0.0, "semantic_score": 0.0})
            entry["score"] += 1.0 / (RRF_K + rank)
            if source == "semantic":
                # Preserved because the no-evidence guardrail is calibrated on
                # cosine similarity (0-1). RRF scores are ~0.03 and not
                # comparable — thresholding on them would refuse everything.
                entry["semantic_score"] = hit["score"]

    ranked = sorted(fused.values(), key=lambda h: h["score"], reverse=True)

    # Rerank the candidates fusion surfaced, not the whole corpus — a
    # cross-encoder has to read every pair, so its cost is linear in what it's
    # given. RERANK_CANDIDATES is what the two arms already over-fetched.
    candidates = ranked[:RERANK_CANDIDATES]
    scores = rerank(query, [hit["text"] for hit in candidates])
    if scores is None:
        return ranked[:top_k]

    for hit, score in zip(candidates, scores):
        hit["rerank_score"] = score
    candidates.sort(key=lambda h: h["rerank_score"], reverse=True)
    return candidates[:top_k]
