"""Offline retrieval metrics (M-13): pure functions, no I/O.

Relevance is judged by *evidence spans*, not chunk ids. The dataset quotes
the exact source text that answers each question, so the labels survive a
re-chunk, a re-index or a change of chunk size -- which is exactly what the
M-14 experiments change. A chunk is relevant to a question when it contains
one of the question's evidence spans (after the same normalisation on both
sides), or a long enough piece of one when a chunk boundary split the span.

Metrics (binary relevance, per answerable question, then macro-averaged):
  Hit@K        any relevant chunk in the top K
  Recall@K     fraction of the question's evidence spans covered by top K --
               span-level, so a multi-document question needs every source
  Precision@K  relevant chunks in top K / K
  MRR          1 / rank of the first relevant chunk (0 when none in the list)
  nDCG@K       binary gains; the ideal ranking puts every relevant chunk of
               the corpus first (capped at K)
"""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher

# When a chunk boundary cuts a span, either chunk is still evidence if it
# holds this much of the span contiguously. Chunks overlap by 200 chars, so
# a span up to ~200 chars lands whole in at least one chunk anyway; this is
# for the long ones.
PARTIAL_SPAN_FRACTION = 0.6

_LIST_MARKER = re.compile(r"(?m)^\s*(?:[-+]|\d+\.)\s+")
_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_MARKUP = re.compile(r"[*_`#>|]")
_SPACE = re.compile(r"\s+")


def normalise(text: str) -> str:
    """The comparison form: NFKC (as the ingestion cleaner does), markdown
    list markers, links and emphasis dropped (the extractor renders markdown
    to plain text, the dataset quotes the source), whitespace collapsed,
    case folded."""
    text = unicodedata.normalize("NFKC", text)
    text = _LIST_MARKER.sub("", text)
    text = _LINK.sub(r"\1", text)
    text = _MARKUP.sub("", text)
    return _SPACE.sub(" ", text).strip().casefold()


def span_in_chunk(span: str, chunk: str) -> bool:
    """Both arguments already normalised."""
    if not span:
        return False
    if span in chunk:
        return True
    need = math.ceil(len(span) * PARTIAL_SPAN_FRACTION)
    if need > len(chunk):
        return False
    match = SequenceMatcher(None, span, chunk, autojunk=False).find_longest_match(
        0, len(span), 0, len(chunk))
    return match.size >= need


def spans_covered(spans: list[str], chunk_text: str) -> set[int]:
    """Indexes of the (normalised) spans this chunk is evidence for."""
    chunk = normalise(chunk_text)
    return {i for i, span in enumerate(spans) if span_in_chunk(span, chunk)}


@dataclass
class QuestionScore:
    qid: str
    category: str
    hit: dict[int, float] = field(default_factory=dict)
    recall: dict[int, float] = field(default_factory=dict)
    precision: dict[int, float] = field(default_factory=dict)
    ndcg: dict[int, float] = field(default_factory=dict)
    mrr: float = 0.0
    first_relevant_rank: int | None = None


def score_question(qid: str, category: str, spans: list[str], ranked_texts: list[str],
                   corpus_relevant: int, ks: tuple[int, ...]) -> QuestionScore:
    """spans: normalised evidence spans. ranked_texts: retrieved chunk texts,
    best first. corpus_relevant: how many chunks in the whole indexed corpus
    are relevant (the nDCG ideal); at least 1 for an answerable question."""
    covered = [spans_covered(spans, t) for t in ranked_texts]
    relevant = [bool(c) for c in covered]
    s = QuestionScore(qid=qid, category=category)

    for rank, rel in enumerate(relevant, start=1):
        if rel:
            s.first_relevant_rank = rank
            s.mrr = 1.0 / rank
            break

    ideal_hits = max(corpus_relevant, 1)
    for k in ks:
        top = relevant[:k]
        s.hit[k] = 1.0 if any(top) else 0.0
        s.precision[k] = sum(top) / k
        found = set().union(*covered[:k]) if covered[:k] else set()
        s.recall[k] = len(found) / len(spans)
        dcg = sum(1.0 / math.log2(i + 2) for i, rel in enumerate(top) if rel)
        idcg = sum(1.0 / math.log2(i + 2) for i in range(min(k, ideal_hits)))
        s.ndcg[k] = dcg / idcg
    return s


def aggregate(scores: list[QuestionScore], ks: tuple[int, ...]) -> dict:
    """Macro averages over the given questions."""
    n = len(scores)
    if n == 0:
        return {"n": 0}

    def mean(values):
        return round(sum(values) / n, 4)

    out: dict = {"n": n, "mrr": mean(s.mrr for s in scores)}
    for k in ks:
        out[f"hit@{k}"] = mean(s.hit[k] for s in scores)
        out[f"recall@{k}"] = mean(s.recall[k] for s in scores)
        out[f"precision@{k}"] = mean(s.precision[k] for s in scores)
        out[f"ndcg@{k}"] = mean(s.ndcg[k] for s in scores)
    return out
