"""Generation evaluation harness (M-15).

For each dataset question: the production retrieval and no-evidence
guardrail (rag_service._retrieve), the RAG prompt at the chosen version, one
call to the configured model, and the deterministic metrics in
app/evaluation/generation_metrics.py, scored on the model's raw output.

It spends real model calls (one per question per prompt version) and indexes
the corpus with the real embedding model, so it needs GEMINI_API_KEY and
refuses to run without it. Nothing is approximated: with no key there is no
report.

Every raw answer is written to --record, so the metrics can be recomputed
later (or after a metric changes) with --answers and no model call.

Usage (from campusbrain/backend, against a database you can write to):
  python scripts/eval_generation.py --split dev --prompt-versions v2,v3 \\
      --record ../eval/results/<date>-generation-dev.answers.jsonl \\
      --out ../eval/results/<date>-generation-dev.json
  python scripts/eval_generation.py --answers ../eval/results/<file>.answers.jsonl
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.evaluation import dataset as ds  # noqa: E402
from app.evaluation.generation_metrics import AnswerScore, aggregate, score_answer  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]          # campusbrain/
DEFAULT_DATASET = ROOT / "eval" / "dataset_v1.jsonl"
DEFAULT_CORPUS = ROOT / "resources"
TOP_K = 5

# (answer text, the passage texts it was given in order, guardrail refused?)
Answer = tuple[str, list[str], bool]


def evaluate(questions, answer_fn: Callable[[object], Answer], *, version: str,
             record: list[dict] | None = None) -> dict:
    scores: list[AnswerScore] = []
    by_cat: dict[str, list[AnswerScore]] = {}
    for q in questions:
        answer, passages, guarded = answer_fn(q)
        s = score_answer(q, answer, passages, guardrail_refused=guarded)
        scores.append(s)
        by_cat.setdefault(q.category, []).append(s)
        if record is not None:
            record.append({"id": q.id, "prompt_version": version, "answer": answer,
                           "passages": passages, "guardrail_refused": guarded})
    return {
        "overall": aggregate(scores),
        "by_category": {c: aggregate(v) for c, v in sorted(by_cat.items())},
        "per_question": [{"id": s.id, "category": s.category, "refused": s.refused,
                          "refusal_correct": s.refusal_correct, "has_citation": s.has_citation,
                          "citation_support": s.citation_support,
                          "numeric_faithfulness": s.numeric_faithfulness} for s in scores],
    }


def rescore(questions, answers_path: Path) -> dict:
    """Recompute the metrics from recorded answers: no model call."""
    by_id = {q.id: q for q in questions}
    rows = [json.loads(line) for line in answers_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    out = {}
    for version in sorted({r["prompt_version"] for r in rows}):
        recorded = {r["id"]: r for r in rows if r["prompt_version"] == version}
        qs = [by_id[i] for i in recorded if i in by_id]
        out[version] = evaluate(qs, lambda q, rec=recorded: (rec[q.id]["answer"], rec[q.id]["passages"],
                                                             rec[q.id]["guardrail_refused"]), version=version)
    return out


def live_answer_fn(db, org_id: int, version: str) -> Callable[[object], Answer]:
    from app.infrastructure.llm.provider import get_llm_provider
    from app.services import rag_service
    from app.services.guardrails import sanitize_context
    from app.services.prompt_templates import NO_EVIDENCE_RESPONSE, build_rag_prompt

    def answer(q) -> Answer:
        hits, _best, refused, _ms, _query = rag_service._retrieve(db, org_id, q.question, TOP_K, None)
        if refused:
            return NO_EVIDENCE_RESPONSE, [], True
        hits = [{**h, "text": sanitize_context(h["text"])} for h in hits]
        prompt = build_rag_prompt(q.question, hits, version=version)
        return get_llm_provider().generate(prompt).text, [h["text"] for h in hits], False

    return answer


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    ap.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS)
    ap.add_argument("--split", choices=("dev", "heldout", "all"), default="dev")
    ap.add_argument("--prompt-versions", default="v2")
    ap.add_argument("--answers", type=Path, help="score these recorded answers instead of calling the model")
    ap.add_argument("--record", type=Path, help="write every raw answer here (JSONL)")
    ap.add_argument("--out", type=Path, help="write the JSON report here")
    args = ap.parse_args(argv)

    questions = ds.load(args.dataset)
    problems = ds.validate(questions, args.corpus)
    if problems:
        print("dataset invalid:\n  " + "\n  ".join(problems), file=sys.stderr)
        return 2
    if args.split != "all":
        questions = [q for q in questions if q.split == args.split]

    report: dict = {"generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "dataset": args.dataset.name, "dataset_sha256": ds.sha256(args.dataset),
                    "split": args.split, "questions": len(questions)}
    if args.answers:
        report["source"] = f"recorded answers: {args.answers.name}"
        report["versions"] = rescore(questions, args.answers)
    else:
        from app.core.config import settings
        from app.services.prompt_templates import PROMPT_VERSIONS

        if not settings.gemini_api_key:
            print("GEMINI_API_KEY not set: this harness needs real embedding and model calls. "
                  "No report written.", file=sys.stderr)
            return 3
        versions = [v.strip() for v in args.prompt_versions.split(",") if v.strip()]
        if bad := set(versions) - set(PROMPT_VERSIONS):
            ap.error(f"unknown prompt versions: {sorted(bad)}")

        from app.core.database import SessionLocal
        from app.services import eval_service, usage_service
        from eval_retrieval import cleanup, index_corpus, make_org

        report["source"] = f"live: {settings.gemini_llm_model}"
        record: list[dict] = []
        db = SessionLocal()
        org_id = make_org(db, "generation")
        try:
            index_corpus(db, org_id, args.corpus, embed=True)
            # Measuring, not serving: keep eval traffic out of the usage and
            # trace tables.
            with mock.patch.object(eval_service, "record_trace", lambda **kw: None), \
                 mock.patch.object(usage_service, "record", lambda **kw: None):
                report["versions"] = {v: evaluate(questions, live_answer_fn(db, org_id, v), version=v, record=record)
                                      for v in versions}
        finally:
            cleanup(db, (org_id,))
            db.close()
        if args.record:
            args.record.parent.mkdir(parents=True, exist_ok=True)
            args.record.write_text("".join(json.dumps(r) + "\n" for r in record), encoding="utf-8")

    print(json.dumps({v: r["overall"] for v, r in report["versions"].items()}, indent=2))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"report written to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
