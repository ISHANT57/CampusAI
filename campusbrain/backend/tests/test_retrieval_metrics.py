"""M-13: the metric maths, checked against hand-computed values."""

import json
import math

import pytest

from app.evaluation import dataset as ds
from app.evaluation.retrieval_metrics import aggregate, normalise, score_question, span_in_chunk

KS = (1, 3, 5)


def test_normalise_matches_markdown_source_to_extracted_text():
    source = "- **Founded** by Dr. Amit Singhal in  2022, see [site](https://x.y)"
    extracted = "Founded by Dr. Amit Singhal in 2022, see site"
    assert normalise(source) == normalise(extracted)


def test_a_span_split_by_a_chunk_boundary_still_counts():
    span = normalise("a" * 50 + "b" * 50)
    assert span_in_chunk(span, "x" + "a" * 50 + "b" * 20)          # 70% of the span
    assert not span_in_chunk(span, "a" * 50)                       # only 50%
    assert not span_in_chunk("", "anything")


def test_perfect_ranking():
    s = score_question("q", "factual", ["alpha"], ["alpha here", "noise", "noise"], 1, KS)
    assert s.mrr == 1.0 and s.first_relevant_rank == 1
    assert s.hit == {1: 1.0, 3: 1.0, 5: 1.0}
    assert s.recall == {1: 1.0, 3: 1.0, 5: 1.0}
    assert s.precision[1] == 1.0 and s.precision[3] == pytest.approx(1 / 3)
    assert s.ndcg == {1: 1.0, 3: 1.0, 5: 1.0}


def test_relevant_at_rank_three():
    s = score_question("q", "factual", ["alpha"], ["x", "y", "alpha", "z"], 1, KS)
    assert s.mrr == pytest.approx(1 / 3)
    assert s.hit == {1: 0.0, 3: 1.0, 5: 1.0}
    assert s.ndcg[3] == pytest.approx((1 / math.log2(4)) / 1.0)     # 0.5


def test_multi_document_recall_needs_every_span():
    spans = ["alpha", "beta"]
    s = score_question("q", "multi_doc", spans, ["alpha", "x", "beta"], 2, KS)
    assert s.recall == {1: 0.5, 3: 1.0, 5: 1.0}
    # ideal: two relevant chunks at ranks 1, 2
    ideal = 1 + 1 / math.log2(3)
    assert s.ndcg[3] == pytest.approx((1 + 1 / math.log2(4)) / ideal)


def test_nothing_retrieved_scores_zero():
    s = score_question("q", "factual", ["alpha"], [], 1, KS)
    assert s.mrr == 0.0 and s.first_relevant_rank is None
    assert all(v == 0.0 for v in (*s.hit.values(), *s.recall.values(), *s.ndcg.values()))


def test_aggregate_is_a_macro_mean():
    a = score_question("a", "factual", ["alpha"], ["alpha"], 1, KS)
    b = score_question("b", "factual", ["alpha"], ["x", "alpha"], 1, KS)
    agg = aggregate([a, b], KS)
    assert agg["n"] == 2
    assert agg["mrr"] == 0.75
    assert agg["hit@1"] == 0.5 and agg["hit@3"] == 1.0
    assert aggregate([], KS) == {"n": 0}


def test_validate_catches_a_span_that_is_not_in_the_corpus(tmp_path):
    (tmp_path / "c.md").write_text("Founded in 2022.", encoding="utf-8")
    good = {"id": "q1", "split": "dev", "category": "factual", "question": "When?",
            "answerable": True, "evidence": [{"file": "c.md", "span": "Founded in 2022"}], "answer": "2022"}
    bad = {**good, "id": "q2", "evidence": [{"file": "c.md", "span": "Founded in 2021"}]}
    path = tmp_path / "d.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in (good, bad)), encoding="utf-8")
    problems = ds.validate(ds.load(path), tmp_path)
    assert len(problems) == 1 and problems[0].startswith("q2: span not found")


def test_the_committed_dataset_is_valid():
    """Every label in the shipped dataset points at text that exists."""
    root = ds.Path(__file__).resolve().parents[2]
    path = root / "eval" / "dataset_v1.jsonl"
    if not path.exists():
        pytest.skip("dataset not present in this checkout")
    questions = ds.load(path)
    assert ds.validate(questions, root / "resources") == []
    assert len(questions) >= 100
    assert {q.split for q in questions} == {"dev", "heldout"}
    assert {q.category for q in questions} == ds.CATEGORIES
