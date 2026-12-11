"""Generation evaluation (M-15): deterministic metrics for one answer.

Scored on the model's RAW output against the passages it was given, before
keep_cited_sources tidies the markers (that step hides exactly the citation
errors this measures).

    refusal          did the pipeline decline (the guardrail, or the model
                     saying NO_EVIDENCE_RESPONSE)? Scored against
                     `answerable`: a refusal on an unanswerable question is
                     correct, on an answerable one it is a miss, and an answer
                     to an unanswerable question is the worst case.
    citations        the answer cites at least one passage, and every marker
                     points at a passage that exists.
    citation support the cited passages contain at least one labelled
                     evidence span (answerable questions): the answer leans on
                     the right source, not just any source.
    numeric          share of the numbers in the answer that appear in the
    faithfulness     passages it cites (all passages if it cites none).
                     Numbers are where a wrong answer costs most (fees, dates,
                     CGPA) and the one kind of claim a string check can verify.
    answer overlap   token F1 against the labelled answer. A rough proxy for
                     correctness, reported as one, never as accuracy.

What this cannot judge: whether a paraphrased claim is supported. That needs
an LLM judge (RAGAS-style faithfulness), which costs model calls on a key and
is not part of this module.
"""

from __future__ import annotations

import re
import statistics
from dataclasses import dataclass

from app.evaluation.retrieval_metrics import normalise, spans_covered
from app.services.prompt_templates import NO_EVIDENCE_RESPONSE

CITATION_MARKER = re.compile(r"\[\s*(\d+(?:\s*,\s*\d+)*)\s*\]")
# 50000, 50,000, 7.0, 2026, 12.5: digits with inner commas or one decimal point.
NUMBER = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?")
_WORD = re.compile(r"[a-z0-9]+")


def is_refusal(answer: str) -> bool:
    text = " ".join(answer.lower().split())
    return normalise(NO_EVIDENCE_RESPONSE).lower() in normalise(text).lower()


def cited(answer: str) -> list[int]:
    out: list[int] = []
    for m in CITATION_MARKER.finditer(answer):
        for n in m.group(1).split(","):
            if int(n) not in out:
                out.append(int(n))
    return out


def _numbers(text: str) -> set[str]:
    out = set()
    for raw in NUMBER.findall(text):
        n = raw.replace(",", "").rstrip(".")
        if "." in n:
            n = n.rstrip("0").rstrip(".")
        out.add(n)
    return out


def _f1(a: str, b: str) -> float:
    ta, tb = _WORD.findall(a.lower()), _WORD.findall(b.lower())
    if not ta or not tb:
        return 0.0
    common: dict[str, int] = {}
    pool = {}
    for t in tb:
        pool[t] = pool.get(t, 0) + 1
    for t in ta:
        if pool.get(t, 0) > 0:
            pool[t] -= 1
            common[t] = common.get(t, 0) + 1
    overlap = sum(common.values())
    if overlap == 0:
        return 0.0
    p, r = overlap / len(ta), overlap / len(tb)
    return 2 * p * r / (p + r)


@dataclass
class AnswerScore:
    id: str
    category: str
    answerable: bool
    refused: bool
    guardrail_refused: bool
    has_citation: bool | None = None          # None: refused, nothing to cite
    invalid_markers: int | None = None
    citation_support: bool | None = None      # answerable and answered only
    numeric_faithfulness: float | None = None  # None: no numbers in the answer
    answer_overlap: float | None = None

    @property
    def refusal_correct(self) -> bool:
        return self.refused != self.answerable


def score_answer(question, answer: str, passages: list[str], *, guardrail_refused: bool = False) -> AnswerScore:
    """`question`: a dataset.Question. `passages`: the texts the model was
    given, in the order they were numbered [1], [2], ..."""
    refused = guardrail_refused or is_refusal(answer)
    s = AnswerScore(question.id, question.category, question.answerable, refused, guardrail_refused)
    if refused:
        return s
    markers = cited(answer)
    valid = [n for n in markers if 1 <= n <= len(passages)]
    s.has_citation = bool(valid)
    s.invalid_markers = len(markers) - len(valid)
    support_texts = [passages[n - 1] for n in valid] or passages
    nums = _numbers(CITATION_MARKER.sub(" ", answer))
    if nums:
        context_nums = set().union(*(_numbers(t) for t in support_texts)) if support_texts else set()
        s.numeric_faithfulness = len(nums & context_nums) / len(nums)
    if question.answerable:
        spans = [normalise(span) for _, span in question.evidence]
        s.citation_support = any(spans_covered(spans, passages[n - 1]) for n in valid)
        if question.answer:
            s.answer_overlap = round(_f1(CITATION_MARKER.sub(" ", answer), question.answer), 4)
    return s


def _mean(values) -> float | None:
    vals = [float(v) for v in values if v is not None]
    return round(statistics.mean(vals), 4) if vals else None


def aggregate(scores: list[AnswerScore]) -> dict:
    answerable = [s for s in scores if s.answerable]
    unanswerable = [s for s in scores if not s.answerable]
    answered = [s for s in scores if not s.refused]
    refusals = [s for s in scores if s.refused]
    return {
        "n": len(scores),
        # Of all the decisions to answer or refuse, how many were right.
        "refusal_accuracy": _mean(s.refusal_correct for s in scores),
        # Of the refusals, how many were on questions the corpus cannot answer.
        "refusal_precision": _mean((not s.answerable) for s in refusals),
        # Of the unanswerable questions, how many were refused.
        "refusal_recall": _mean(s.refused for s in unanswerable),
        "answered_unanswerable": sum(1 for s in unanswerable if not s.refused),
        "refused_answerable": sum(1 for s in answerable if s.refused),
        "guardrail_refusals": sum(1 for s in scores if s.guardrail_refused),
        "citation_rate": _mean(s.has_citation for s in answered),
        "invalid_markers": sum(s.invalid_markers or 0 for s in answered),
        "citation_support": _mean(s.citation_support for s in answered if s.answerable),
        "numeric_faithfulness": _mean(s.numeric_faithfulness for s in answered),
        "answer_overlap_f1": _mean(s.answer_overlap for s in answered if s.answerable),
    }
