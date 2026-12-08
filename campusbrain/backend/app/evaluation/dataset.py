"""Evaluation dataset loading and validation (M-12).

The dataset is JSON Lines, one question per line:
  id, split (dev|heldout), category, question, answerable,
  evidence [{file, span}], answer, notes

Every evidence span must be a verbatim substring of the named corpus file;
`validate` checks that, so a label can never point at text that is not there.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

CATEGORIES = {"factual", "multi_doc", "counting", "ambiguous", "unanswerable", "adversarial"}
SPLITS = {"dev", "heldout"}


@dataclass(frozen=True)
class Question:
    id: str
    split: str
    category: str
    question: str
    answerable: bool
    evidence: tuple[tuple[str, str], ...]   # (file, span)
    answer: str


def load(path: Path) -> list[Question]:
    out = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        row = json.loads(line)
        out.append(Question(
            id=row["id"], split=row["split"], category=row["category"],
            question=row["question"], answerable=bool(row["answerable"]),
            evidence=tuple((e["file"], e["span"]) for e in row.get("evidence", [])),
            answer=row.get("answer", ""),
        ))
    return out


def validate(questions: list[Question], corpus_dir: Path) -> list[str]:
    """Every problem found, empty when the dataset is sound."""
    problems = []
    cache: dict[str, str | None] = {}
    seen = set()
    for q in questions:
        if q.id in seen:
            problems.append(f"{q.id}: duplicate id")
        seen.add(q.id)
        if q.split not in SPLITS:
            problems.append(f"{q.id}: bad split {q.split!r}")
        if q.category not in CATEGORIES:
            problems.append(f"{q.id}: bad category {q.category!r}")
        if not q.question.strip():
            problems.append(f"{q.id}: empty question")
        if q.answerable and not q.evidence:
            problems.append(f"{q.id}: answerable but no evidence")
        if not q.answerable and q.category == "unanswerable" and q.evidence:
            problems.append(f"{q.id}: unanswerable but has evidence")
        for file, span in q.evidence:
            if file not in cache:
                p = corpus_dir / file
                cache[file] = p.read_text(encoding="utf-8") if p.is_file() else None
            if cache[file] is None:
                problems.append(f"{q.id}: no corpus file {file}")
            elif span not in cache[file]:
                problems.append(f"{q.id}: span not found verbatim in {file}: {span[:60]!r}")
    return problems


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
