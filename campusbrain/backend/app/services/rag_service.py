import logging
import re
import time
from collections.abc import Iterator

from sqlalchemy.orm import Session

from campusai_llm import telemetry as otel

from app.core import metrics
from app.core.config import settings
from app.core.observability import request_id_var
from app.infrastructure.llm.provider import get_llm_provider
from app.infrastructure.usage import TokenUsage
from app.services import eval_service, usage_service
from app.services.guardrails import sanitize_context
from app.services.prompt_templates import NO_EVIDENCE_RESPONSE, build_rag_prompt, prompt_version
from app.services.retrieval_service import hybrid_search

logger = logging.getLogger("rag")

# Below this top-hit *semantic* similarity, we treat the question as
# out-of-corpus and refuse rather than let the model answer ungrounded (M39).
RELEVANCE_THRESHOLD = 0.35

# Matches a single marker "[3]" and a grouped one "[1, 2, 4]" alike. Models
# group markers whenever a claim rests on several chunks, and matching only
# the single form meant those answers surfaced NO sources at all — the sources
# panel was empty under exactly the best-evidenced answers.
CITATION_MARKER = re.compile(r"\[\s*(\d+(?:\s*,\s*\d+)*)\s*\]")


ANSWERS = otel.counter("campusai_brain_answers_total", "Chat answers by outcome (answered, refused).",
                       ("outcome", "tenant"))


def keep_cited_sources(answer: str, hits: list[dict]) -> tuple[str, list[dict]]:
    """Return the answer with citation markers renumbered, and only the sources
    it actually cites.

    Retrieval always returns top_k chunks, but the model typically grounds its
    answer in a subset — and when it declines to answer, in none of them.
    Returning every retrieved chunk made the UI show a "5 sources" list under
    answers that referenced one of them, or under an outright refusal, which
    overstates how grounded the answer is. Sources should be evidence for what
    was said, not a log of what was searched.

    Markers are renumbered to stay contiguous: if the model cites [2] and [4],
    the user sees sources 1 and 2, not 2 and 4 with gaps that read as missing
    items. A marker pointing outside the retrieved set (a hallucinated [9]) is
    dropped entirely rather than left dangling. A grouped marker keeps only its
    in-range numbers — "[2, 9]" becomes "[1]", not a dangling reference and not
    a lost one.
    """

    def numbers(match: re.Match) -> list[int]:
        return [int(n) for n in match.group(1).split(",")]

    seen: list[int] = []
    for match in CITATION_MARKER.finditer(answer):
        for n in numbers(match):
            if 1 <= n <= len(hits) and n not in seen:
                seen.append(n)

    if not seen:
        # Strip any markers that survived — all of them are out of range, so
        # leaving them would show the user a reference to nothing.
        return CITATION_MARKER.sub("", answer).strip(), []

    seen.sort()
    renumber = {old: new for new, old in enumerate(seen, start=1)}

    def rewrite(match: re.Match) -> str:
        kept = [renumber[n] for n in numbers(match) if n in renumber]
        return f"[{', '.join(str(n) for n in kept)}]" if kept else ""

    rewritten = CITATION_MARKER.sub(rewrite, answer)

    citations = [
        {
            "index": new,
            "document_id": hits[old - 1]["document_id"],
            "page_number": hits[old - 1]["page_number"],
            "chunk_id": hits[old - 1]["chunk_id"],
            "excerpt": hits[old - 1]["text"][:200],
        }
        for old, new in sorted(renumber.items(), key=lambda kv: kv[1])
    ]
    return rewritten, citations


def _grounding(
    hits: list[dict], citations: list[dict], best_semantic: float, refused: bool
) -> dict:
    """The measured basis for an answer, shaped for the response.

    Reads straight off values _log_answer already records, so the response and
    the eval trace can never disagree about the same answer -- there is one
    computation, not two.

    No derived verdict here on purpose (see AnswerGrounding's docstring): this
    returns what was measured, and the client is responsible for presenting it
    with its basis visible rather than collapsing it to a label.
    """
    return {
        "best_semantic_score": round(best_semantic, 4),
        "relevance_threshold": RELEVANCE_THRESHOLD,
        "retrieved_chunks": len(hits),
        "cited_chunks": len(citations),
        "cited_documents": len({c["document_id"] for c in citations}),
        "refused": refused,
    }


def _retrieved_documents(hits: list[dict]) -> list[dict]:
    """Retrieved chunks collapsed to one entry per document, in rank order.

    Insertion order is retrieval rank, and dicts preserve it -- so the client
    lists the strongest-matching document first without needing a score it
    should not be shown (the fused RRF score is on a different scale from the
    semantic one and is meaningless out of context).

    filename is resolved by the API layer, the same split _hydrate_citation
    already uses: this service deals in document ids, not display strings.
    """
    grouped: dict[int, dict] = {}
    for h in hits:
        entry = grouped.setdefault(
            h["document_id"], {"document_id": h["document_id"], "pages": [], "chunks": 0}
        )
        entry["chunks"] += 1
        if h["page_number"] not in entry["pages"]:
            entry["pages"].append(h["page_number"])
    for entry in grouped.values():
        entry["pages"].sort()
    return list(grouped.values())


def _log_answer(
    org_id: int, question: str, history: list[dict] | None, hits: list[dict],
    best_semantic: float, refused: bool, citations: list[dict],
    retrieval_ms: float, llm_ms: float, ttft_ms: float | None = None,
    usage: TokenUsage | None = None,
    retrieval_query: str | None = None, answer_text: str = "",
) -> None:
    # keyword_hits: chunks that reached the fused result with no semantic
    # contribution at all -- the early-warning signal for the keyword arm
    # dying silently behind a semantic arm that keeps covering for it
    # (INC-001, months undetected before this field existed).
    keyword_hits = sum(1 for h in hits if h.get("semantic_score", 0.0) == 0.0)

    metrics.incr("rag.answers")
    ANSWERS.labels("refused" if refused else "answered", otel.tenant_label(org_id)).inc()
    if refused:
        metrics.incr("rag.refused")
    if keyword_hits == 0:
        metrics.incr("rag.zero_keyword")
    metrics.incr("rag.citations", len(citations))
    metrics.observe("retrieval", retrieval_ms)
    metrics.observe("llm", llm_ms)
    if ttft_ms is not None:
        metrics.observe("llm_ttft", ttft_ms)

    logger.info("answered", extra={"event": {
        "event": "rag_answer",
        "org_id": org_id,
        "question": question,
        "question_len": len(question),
        "history_turns": len(history or []),
        "retrieved_chunk_ids": [h["chunk_id"] for h in hits],
        "n_hits": len(hits),
        "best_semantic_score": round(best_semantic, 4),
        "keyword_hits": keyword_hits,
        "refused": refused,
        "citation_count": len(citations),
        "relevance_threshold": RELEVANCE_THRESHOLD,
        "prompt_version": prompt_version(),
        "llm_model": settings.gemini_llm_model,
        "embedding_model": settings.embedding_model,
        "retrieval_ms": round(retrieval_ms),
        "llm_ms": round(llm_ms),
        "ttft_ms": round(ttft_ms) if ttft_ms is not None else None,
        "prompt_tokens": usage.prompt_tokens if usage else None,
        "completion_tokens": usage.completion_tokens if usage else None,
        "total_tokens": usage.total_tokens if usage else None,
    }})

    # Chat is anonymous (ADR-008) -- no user_id to attribute this to.
    # request_id ties this row back to the exact log line above.
    if usage is not None:
        usage_service.record(
            org_id=org_id,
            operation="chat.generate",
            model=settings.gemini_llm_model,
            usage=usage,
            request_id=request_id_var.get(),
            latency_ms=round(llm_ms),
        )

    # Phase 4: the durable substrate a future evaluation harness scores
    # against. Recorded for refusals too -- a refusal IS a result, and
    # refusal rate is one of the few signals measurable without labels.
    eval_service.record_trace(
        org_id=org_id,
        question=question,
        retrieval_query=retrieval_query or question,
        hits=hits,
        answer=answer_text,
        citations=citations,
        refused=refused,
        best_semantic_score=round(best_semantic, 4),
        prompt_version=prompt_version(),
        llm_model=settings.gemini_llm_model,
        embedding_model=settings.embedding_model,
        retrieval_ms=round(retrieval_ms),
        llm_ms=round(llm_ms),
        request_id=request_id_var.get(),
    )


# P1-12: history is client-supplied (12 turns x 4,000 chars). Folding all of
# it in made the retrieval query up to ~52 KB -- embedded per request on an
# anonymous endpoint, and so diluted that the actual question barely
# registered. Only the most recent user turns carry the follow-up's referent.
RETRIEVAL_HISTORY_USER_TURNS = 2
RETRIEVAL_HISTORY_MAX_CHARS = 600
# The prompt keeps more context than retrieval, but still a bounded amount:
# the newest turns that fit.
PROMPT_HISTORY_MAX_CHARS = 8000


def fold_history_into_query(question: str, history: list[dict] | None) -> str:
    """The question, prefixed by the tail of the last few user turns."""
    if not history:
        return question
    recent = [m["content"] for m in history if m["role"] == "user"][-RETRIEVAL_HISTORY_USER_TURNS:]
    prior = " ".join(recent)[-RETRIEVAL_HISTORY_MAX_CHARS:]
    return f"{prior} {question}".strip()


def bound_history(history: list[dict] | None, max_chars: int = PROMPT_HISTORY_MAX_CHARS) -> list[dict] | None:
    """The newest turns whose combined content fits in `max_chars`, in order."""
    if not history:
        return history
    kept: list[dict] = []
    used = 0
    for turn in reversed(history):
        used += len(turn["content"])
        if used > max_chars:
            break
        kept.append(turn)
    return list(reversed(kept))


def _retrieve(
    db: Session, org_id: int, question: str, top_k: int, history: list[dict] | None,
) -> tuple[list[dict], float, bool, float, str]:
    """Shared by answer_question and stream_answer: retrieval and the
    no-evidence guardrail are identical either way -- only what happens with
    the LLM afterwards (block vs. stream) differs.

    Also returns the retrieval_query it built: that's what actually hit
    retrieval, and it differs from `question` whenever history was folded in
    -- an eval trace scored against the wrong one would be measuring
    something that never ran."""
    # A follow-up like "what about semester 5?" has no retrievable content on
    # its own, so fold recent user turns into the retrieval query. Cheaper than
    # a dedicated LLM condensation call, and good enough for short follow-ups.
    # ponytail: naive concatenation, swap for query rewriting if follow-ups
    # start retrieving the wrong chunks.
    retrieval_query = fold_history_into_query(question, history)

    t0 = time.perf_counter()
    hits = hybrid_search(db, org_id, retrieval_query, top_k)
    retrieval_ms = (time.perf_counter() - t0) * 1000

    # No-evidence guardrail. Checks the best *semantic* score across the fused
    # results (not the RRF score, which is on a different scale): a keyword-only
    # match on a common word is not evidence that the corpus answers this.
    best_semantic = max((h.get("semantic_score", 0.0) for h in hits), default=0.0)
    refused = not hits or best_semantic < RELEVANCE_THRESHOLD
    return hits, best_semantic, refused, retrieval_ms, retrieval_query


def answer_question(
    db: Session, org_id: int, question: str, top_k: int = 5, history: list[dict] | None = None
) -> dict:
    hits, best_semantic, refused, retrieval_ms, retrieval_query = _retrieve(db, org_id, question, top_k, history)
    if refused:
        _log_answer(org_id, question, history, hits, best_semantic, True, [], retrieval_ms, 0.0,
                    retrieval_query=retrieval_query, answer_text=NO_EVIDENCE_RESPONSE)
        # Grounding is returned on the refusal path too: "we found nothing above
        # 0.35" is itself a measured, useful statement, and suppressing it here
        # would make a refusal indistinguishable from a backend that simply
        # doesn't report grounding yet.
        return {
            "answer": NO_EVIDENCE_RESPONSE,
            "citations": [],
            "grounding": _grounding(hits, [], best_semantic, True),
        }

    # Sanitize retrieved text before it ever enters the prompt (M40).
    sanitized_hits = [{**hit, "text": sanitize_context(hit["text"])} for hit in hits]

    prompt = build_rag_prompt(question, sanitized_hits, history=bound_history(history))
    t1 = time.perf_counter()
    result = get_llm_provider().generate(prompt)
    llm_ms = (time.perf_counter() - t1) * 1000

    # Only surface the sources the answer actually cites. Passing the
    # retrieval threshold means the corpus looked relevant; it does not mean
    # the model found an answer in every chunk, and it may still have declined
    # to answer at all.
    answer, citations = keep_cited_sources(result.text, sanitized_hits)
    _log_answer(org_id, question, history, hits, best_semantic, False, citations, retrieval_ms, llm_ms,
                usage=result.usage, retrieval_query=retrieval_query, answer_text=answer)
    return {
        "answer": answer,
        "citations": citations,
        "grounding": _grounding(hits, citations, best_semantic, False),
    }


def stream_answer(
    db: Session, org_id: int, question: str, top_k: int = 5, history: list[dict] | None = None
) -> Iterator[dict]:
    """Same retrieval, guardrail and citation logic as answer_question, but
    yields the answer as it's generated instead of blocking for the whole
    thing.

    keep_cited_sources needs the COMPLETE answer text to know which markers
    survived and how to renumber them contiguously -- that's inherently a
    whole-text operation, not something a token stream can do incrementally.
    So the contract is: an optional leading
    {"type": "retrieved", "documents": [...]} once retrieval has run, then
    every event up to the last is {"type": "delta", "text": ...}, carrying the
    model's raw, un-renumbered output, for a live "typing" UI. The FINAL event
    is {"type": "done", "answer": ..., "citations": [...],
    "grounding": {...}}, carrying the exact same renumbered text, citation list
    and grounding answer_question would have returned in one shot. A client
    that ignores every delta and reads only the final "done" event gets an
    identical result to the non-streaming endpoint -- streaming changes the
    transport, not the contract.
    """
    hits, best_semantic, refused, retrieval_ms, retrieval_query = _retrieve(db, org_id, question, top_k, history)
    if refused:
        # No "retrieved" event on the refusal path, deliberately. A refusal
        # means nothing retrieved cleared the relevance floor, so listing those
        # documents alongside "I don't have information on that" invites the
        # reader to go read them as if they were relevant. The whole meaning of
        # the refusal is that they are not.
        yield {"type": "delta", "text": NO_EVIDENCE_RESPONSE}
        yield {
            "type": "done",
            "answer": NO_EVIDENCE_RESPONSE,
            "citations": [],
            "grounding": _grounding(hits, [], best_semantic, True),
        }
        _log_answer(org_id, question, history, hits, best_semantic, True, [], retrieval_ms, 0.0,
                    retrieval_query=retrieval_query, answer_text=NO_EVIDENCE_RESPONSE)
        return

    sanitized_hits = [{**hit, "text": sanitize_context(hit["text"])} for hit in hits]
    prompt = build_rag_prompt(question, sanitized_hits, history=bound_history(history))

    t1 = time.perf_counter()
    ttft_ms: float | None = None
    chunks: list[str] = []
    usage: TokenUsage | None = None
    try:
        # Retrieval is done and the LLM call hasn't started. Emitting here is
        # the whole point: generation takes seconds, and the sources panel
        # otherwise holds a skeleton for all of it despite this data being
        # ready.
        #
        # INSIDE the try, and that placement is load-bearing: GeneratorExit is
        # raised at whichever yield the generator is suspended on, so with this
        # yield sitting above the try, a client that disconnected after
        # retrieval but before the first token skipped the handler below and
        # was never logged at all. Caught by
        # test_a_client_disconnecting_before_generation_is_still_logged.
        yield {"type": "retrieved", "documents": _retrieved_documents(hits)}
        # Re-stamped after that yield: a generator suspended at a yield resumes
        # only once the client has read the frame, so leaving t1 above it folds
        # SSE flush time into llm_ms and ttft_ms -- inflating two latency
        # metrics that feed /metrics percentiles with transport, not model time.
        t1 = time.perf_counter()
        for chunk in get_llm_provider().generate_stream(prompt):
            if chunk.usage is not None:
                usage = chunk.usage  # the final sentinel chunk; carries no text
            if not chunk.text:
                continue
            if ttft_ms is None:
                ttft_ms = (time.perf_counter() - t1) * 1000
            chunks.append(chunk.text)
            yield {"type": "delta", "text": chunk.text}
        llm_ms = (time.perf_counter() - t1) * 1000
        answer, citations = keep_cited_sources("".join(chunks), sanitized_hits)
        yield {
            "type": "done",
            "answer": answer,
            "citations": citations,
            "grounding": _grounding(hits, citations, best_semantic, False),
        }
        _log_answer(org_id, question, history, hits, best_semantic, False, citations, retrieval_ms, llm_ms, ttft_ms,
                    usage, retrieval_query=retrieval_query, answer_text=answer)
    except GeneratorExit:
        # The client disconnected mid-stream (closed tab, StreamingResponse
        # torn down early) -- without this, an abandoned answer just vanishes
        # from the record instead of showing up as a partial one. Must not
        # yield again after catching this; log, then propagate the close.
        llm_ms = (time.perf_counter() - t1) * 1000
        partial, citations = keep_cited_sources("".join(chunks), sanitized_hits)
        _log_answer(org_id, question, history, hits, best_semantic, False, citations, retrieval_ms, llm_ms, ttft_ms,
                    usage, retrieval_query=retrieval_query, answer_text=partial)
        raise
