"""Retrieval experiments that need no provider key (M-14).

Each is an alternative sparse retriever, scored by scripts/eval_retrieval.py
against the same labels as the production path. Nothing here is used by the
service: an experiment is adopted only after it beats the baseline on dev and
holds on held-out, and adopting one is a separate change.

    BM25Index            Okapi BM25 (k1, b) over the indexed chunks, in memory
    ParentChildIndex     BM25 over small child windows of each chunk; a hit
                         returns the whole parent chunk (match precisely,
                         answer with context)

Postgres full-text (the "sparse" baseline) ranks with ts_rank, which has no
document-length normalisation and no IDF across the corpus: that is the gap
"real BM25" is meant to measure.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

# A short English stop list: the words a question is made of that say nothing
# about which chunk answers it.
STOPWORDS = frozenset("""
a an and are as at be been but by can could did do does for from had has have how i if in into is it
its me my no not of on or our so than that the their them then there these they this to was we were
what when where which who whom why will with would you your about any all also many much more most
""".split())

_TOKEN = re.compile(r"[a-z0-9]+")


def _stem(word: str) -> str:
    """Light suffix stripping, enough that "fees"/"fee" and
    "placements"/"placement" meet. Not Porter: numbers and short words are
    left alone."""
    if word.isdigit() or len(word) <= 3:
        return word
    for suffix in ("ings", "ing", "edly", "ed", "ies", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            stem = word[: -len(suffix)]
            return stem + "y" if suffix == "ies" else stem
    return word


def tokenize(text: str) -> list[str]:
    return [_stem(t) for t in _TOKEN.findall(text.lower()) if t not in STOPWORDS]


@dataclass(frozen=True)
class Doc:
    chunk_id: int
    document_id: int
    page_number: int
    text: str


class BM25Index:
    def __init__(self, docs: Sequence[Doc], *, k1: float = 1.2, b: float = 0.75) -> None:
        self.docs = list(docs)
        self.k1, self.b = k1, b
        self.tf = [Counter(tokenize(d.text)) for d in self.docs]
        self.lengths = [sum(tf.values()) for tf in self.tf]
        self.avg_len = (sum(self.lengths) / len(self.lengths)) if self.lengths else 0.0
        df: Counter[str] = Counter()
        for tf in self.tf:
            df.update(tf.keys())
        n = len(self.docs)
        # The BM25+ style floor (never negative) keeps a term that appears in
        # most chunks from subtracting score.
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}

    def scores(self, query: str) -> list[float]:
        terms = [t for t in dict.fromkeys(tokenize(query)) if t in self.idf]
        out = []
        for tf, length in zip(self.tf, self.lengths):
            s = 0.0
            norm = self.k1 * (1 - self.b + self.b * length / self.avg_len) if self.avg_len else self.k1
            for t in terms:
                f = tf.get(t)
                if f:
                    s += self.idf[t] * f * (self.k1 + 1) / (f + norm)
            out.append(s)
        return out

    def search(self, query: str, k: int) -> list[dict]:
        ranked = sorted(((s, i) for i, s in enumerate(self.scores(query)) if s > 0), key=lambda p: (-p[0], p[1]))
        return [_hit(self.docs[i], s) for s, i in ranked[:k]]


def _hit(doc: Doc, score: float) -> dict:
    return {"score": round(score, 6), "chunk_id": doc.chunk_id, "document_id": doc.document_id,
            "page_number": doc.page_number, "text": doc.text}


def child_windows(text: str, *, size: int = 300, overlap: int = 100) -> list[str]:
    """Windows of about `size` characters, cut at word boundaries, each
    starting `size - overlap` characters after the previous one."""
    words = text.split()
    if not words:
        return []
    out, start = [], 0
    while start < len(words):
        length, end = 0, start
        while end < len(words) and (length == 0 or length + len(words[end]) + 1 <= size):
            length += len(words[end]) + 1
            end += 1
        out.append(" ".join(words[start:end]))
        if end >= len(words):
            break
        # step back so consecutive windows share about `overlap` characters
        back, shared = end, 0
        while back > start + 1 and shared < overlap:
            back -= 1
            shared += len(words[back]) + 1
        start = back
    return out


class ParentChildIndex:
    def __init__(self, docs: Sequence[Doc], *, child_size: int = 300, child_overlap: int = 100) -> None:
        self.parents = list(docs)
        children, self.parent_of = [], []
        for pi, d in enumerate(self.parents):
            for w in child_windows(d.text, size=child_size, overlap=child_overlap):
                children.append(Doc(d.chunk_id, d.document_id, d.page_number, w))
                self.parent_of.append(pi)
        self.children = BM25Index(children)

    def search(self, query: str, k: int) -> list[dict]:
        best: dict[int, float] = {}
        for ci, s in enumerate(self.children.scores(query)):
            if s > 0:
                pi = self.parent_of[ci]
                best[pi] = max(best.get(pi, 0.0), s)
        ranked = sorted(best.items(), key=lambda p: (-p[1], p[0]))[:k]
        return [_hit(self.parents[pi], s) for pi, s in ranked]
