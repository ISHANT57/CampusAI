"""Offline retrieval evaluation harness (M-13).

Indexes the committed corpus (campusbrain/resources) into a throwaway org,
through the same extract -> clean -> chunk path as production, then asks the
dataset's questions in each retrieval mode and scores the ranked chunks
against the labelled evidence spans (app/evaluation/retrieval_metrics.py).

Modes:
  sparse         Postgres full-text (keyword_search) -- needs no API key
  dense          Qdrant + the configured embedding model (GEMINI_API_KEY)
  hybrid         RRF of the two, reranker switched off
  hybrid_rerank  the production path: RRF then the cross-encoder (JINA_API_KEY)

M-14 experiments (app/evaluation/experiments.py), no key needed, not used by
the service:
  bm25               Okapi BM25 over the same chunks, in memory
  bm25_parent_child  BM25 over ~300-character child windows; a hit returns
                     its whole parent chunk

A mode whose key is missing is reported as skipped with the reason. It is
never approximated: a number in a report always came from a real run.

Also runs a cross-tenant probe: every question is asked against a second,
empty org, and any hit there is a leak (the harness exits 1).

Tune on the dev split; read the held-out split only to confirm a change
that already won on dev (M-14).

Usage (from campusbrain/backend, against a database you can write to):
  python scripts/eval_retrieval.py                      # dev split, every available mode
  python scripts/eval_retrieval.py --modes sparse --split heldout
  python scripts/eval_retrieval.py --out ../eval/results/2026-12-08-sparse.json
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import settings  # noqa: E402
from app.core.database import SessionLocal  # noqa: E402
from app.evaluation import dataset as ds  # noqa: E402
from app.evaluation import experiments  # noqa: E402
from app.evaluation.retrieval_metrics import aggregate, normalise, score_question, spans_covered  # noqa: E402
from app.infrastructure import vector_store  # noqa: E402
from app.models.chunk import Chunk  # noqa: E402
from app.models.document import Document, DocumentStatus  # noqa: E402
from app.models.organization import Organization  # noqa: E402
from app.services import retrieval_service  # noqa: E402
from app.services.chunking.recursive_chunker import CHUNK_OVERLAP, CHUNK_SIZE, chunk_pages  # noqa: E402
from app.services.document_processing_service import index_document  # noqa: E402
from app.services.extraction.cleaner import clean_text  # noqa: E402
from app.services.extraction.router import extract  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]          # campusbrain/
DEFAULT_DATASET = ROOT / "eval" / "dataset_v1.jsonl"
DEFAULT_CORPUS = ROOT / "resources"
PRODUCTION_MODES = ("sparse", "dense", "hybrid", "hybrid_rerank")
EXPERIMENT_MODES = ("bm25", "bm25_parent_child")
ALL_MODES = PRODUCTION_MODES + EXPERIMENT_MODES
NO_KEY_MODES = ("sparse",) + EXPERIMENT_MODES
# In-memory experiment indexes, per org: an org with none (the empty org of
# the cross-tenant probe) gets no hits, as the database would give it.
_EXPERIMENT_INDEXES: dict[tuple[str, int], object] = {}
KS = (1, 3, 5, 10)


def unavailable(mode: str) -> str | None:
    if mode not in NO_KEY_MODES and not settings.gemini_api_key:
        return "GEMINI_API_KEY not set (dense retrieval needs the real embedding model)"
    if mode == "hybrid_rerank" and not settings.jina_api_key:
        return "JINA_API_KEY not set (reranker)"
    return None


def make_org(db, label: str) -> int:
    org = Organization(name=f"Eval {label}", slug=f"eval-{label}-{uuid.uuid4().hex[:8]}")
    db.add(org)
    db.commit()
    return org.id


def index_corpus(db, org_id: int, corpus: Path, embed: bool) -> list[Chunk]:
    for path in sorted(corpus.glob("*.md")):
        content = path.read_bytes()
        doc = Document(org_id=org_id, filename=path.name, mime_type="text/markdown",
                       size_bytes=len(content), status=DocumentStatus.PROCESSING,
                       storage_key=f"eval/{path.name}")
        db.add(doc)
        db.flush()
        if embed:
            # The real pipeline, embeddings and Qdrant upsert included.
            index_document(db, doc, content)
        else:
            # Same extract/clean/chunk functions, no embedding call.
            pages = [{"page_number": p["page_number"], "text": clean_text(p["text"])}
                     for p in extract(doc.mime_type, content)]
            db.add_all(Chunk(document_id=doc.id, org_id=org_id, page_number=c["page_number"],
                             chunk_index=c["chunk_index"], text=c["text"])
                       for c in chunk_pages(pages))
        doc.status = DocumentStatus.PROCESSED
        db.commit()
    return db.query(Chunk).filter(Chunk.org_id == org_id).order_by(Chunk.id).all()


def build_experiments(org_id: int, chunks: list[Chunk], modes: list[str]) -> None:
    docs = [experiments.Doc(c.id, c.document_id, c.page_number, c.text) for c in chunks]
    if "bm25" in modes:
        _EXPERIMENT_INDEXES[("bm25", org_id)] = experiments.BM25Index(docs)
    if "bm25_parent_child" in modes:
        _EXPERIMENT_INDEXES[("bm25_parent_child", org_id)] = experiments.ParentChildIndex(docs)


def retrieve(mode: str, db, org_id: int, query: str, k: int) -> list[dict]:
    if mode in EXPERIMENT_MODES:
        index = _EXPERIMENT_INDEXES.get((mode, org_id))
        return index.search(query, k) if index is not None else []  # type: ignore[attr-defined]
    if mode == "sparse":
        return retrieval_service.keyword_search(db, org_id, query, k)
    if mode == "dense":
        return retrieval_service.semantic_search(org_id, query, k, db=db)
    if mode == "hybrid":
        with mock.patch.object(retrieval_service, "rerank", return_value=None):
            return retrieval_service.hybrid_search(db, org_id, query, k)
    return retrieval_service.hybrid_search(db, org_id, query, k)


def top_score(mode: str, hits: list[dict]) -> float | None:
    if not hits:
        return None
    if mode in ("hybrid", "hybrid_rerank"):
        return max(h.get("semantic_score", 0.0) for h in hits)
    return hits[0]["score"]


def run_mode(mode, db, org_id, empty_org_id, questions, chunks) -> dict:
    kmax = max(KS)
    scores, by_cat = [], {}
    answerable_top, unanswerable_top, leaks, latencies = [], [], 0, []
    per_question = []
    for q in questions:
        spans = [normalise(span) for _, span in q.evidence]
        t0 = time.perf_counter()
        hits = retrieve(mode, db, org_id, q.question, kmax)
        latencies.append((time.perf_counter() - t0) * 1000)
        leaks += len(retrieve(mode, db, empty_org_id, q.question, kmax))
        best = top_score(mode, hits)
        if q.answerable:
            corpus_relevant = sum(1 for c in chunks if spans_covered(spans, c.text))
            s = score_question(q.id, q.category, spans, [h["text"] for h in hits], corpus_relevant, KS)
            scores.append(s)
            by_cat.setdefault(q.category, []).append(s)
            if best is not None:
                answerable_top.append(best)
            per_question.append({"id": q.id, "category": q.category,
                                 "first_relevant_rank": s.first_relevant_rank,
                                 "recall@5": round(s.recall[5], 3)})
        elif best is not None:
            unanswerable_top.append(best)

    def dist(values):
        return {"n": len(values), "mean": round(statistics.mean(values), 4),
                "median": round(statistics.median(values), 4)} if values else {"n": 0}

    return {
        "overall": aggregate(scores, KS),
        "by_category": {c: aggregate(v, KS) for c, v in sorted(by_cat.items())},
        "top_score_answerable": dist(answerable_top),
        "top_score_unanswerable": dist(unanswerable_top),
        "cross_tenant_leaked_hits": leaks,
        "latency_ms_median": round(statistics.median(latencies), 1) if latencies else None,
        "per_question": per_question,
    }


def cleanup(db, org_ids):
    for org_id in org_ids:
        db.query(Chunk).filter(Chunk.org_id == org_id).delete(synchronize_session=False)
        db.query(Document).filter(Document.org_id == org_id).delete(synchronize_session=False)
        db.query(Organization).filter(Organization.id == org_id).delete(synchronize_session=False)
        try:
            vector_store.delete_collection(org_id)
        except Exception:  # noqa: BLE001 -- best effort for a throwaway collection
            pass
    db.commit()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    ap.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS)
    ap.add_argument("--modes", default=",".join(ALL_MODES))
    ap.add_argument("--split", choices=("dev", "heldout", "all"), default="dev")
    ap.add_argument("--out", type=Path, help="write the JSON report here")
    ap.add_argument("--keep", action="store_true", help="keep the eval orgs (for debugging)")
    args = ap.parse_args(argv)

    questions = ds.load(args.dataset)
    problems = ds.validate(questions, args.corpus)
    if problems:
        print("dataset invalid:\n  " + "\n  ".join(problems), file=sys.stderr)
        return 2
    if args.split != "all":
        questions = [q for q in questions if q.split == args.split]

    modes = [m.strip() for m in args.modes.split(",") if m.strip()]
    bad = set(modes) - set(ALL_MODES)
    if bad:
        ap.error(f"unknown modes: {sorted(bad)}")
    skipped = {m: r for m in modes if (r := unavailable(m))}
    runnable = [m for m in modes if m not in skipped]
    embed = any(m not in NO_KEY_MODES for m in runnable)

    db = SessionLocal()
    org_id = make_org(db, "corpus")
    empty_org_id = make_org(db, "empty")
    try:
        chunks = index_corpus(db, org_id, args.corpus, embed=embed)
        build_experiments(org_id, chunks, runnable)
        unlabelled = [q.id for q in questions if q.answerable and not any(
            spans_covered([normalise(s) for _, s in q.evidence], c.text) for c in chunks)]
        report = {
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "dataset": args.dataset.name, "dataset_sha256": ds.sha256(args.dataset),
            "split": args.split, "questions": len(questions),
            "answerable": sum(q.answerable for q in questions),
            "corpus_files": len(list(args.corpus.glob("*.md"))), "chunks": len(chunks),
            "chunk_size": CHUNK_SIZE, "chunk_overlap": CHUNK_OVERLAP,
            "embedding_model": settings.embedding_model if embed else None,
            "rerank_model": settings.rerank_model if "hybrid_rerank" in runnable else None,
            "ks": list(KS),
            # Answerable questions whose evidence matched no indexed chunk:
            # an extraction/label problem, scored as misses until fixed.
            "evidence_not_in_any_chunk": unlabelled,
            "skipped": skipped,
            "modes": {m: run_mode(m, db, org_id, empty_org_id, questions, chunks) for m in runnable},
        }
    finally:
        if not args.keep:
            cleanup(db, (org_id, empty_org_id))
        db.close()

    summary = {"modes": {m: {"overall": r["overall"], "cross_tenant_leaked_hits": r["cross_tenant_leaked_hits"]}
                         for m, r in report["modes"].items()},
               "skipped": skipped, "chunks": report["chunks"], "questions": report["questions"],
               "evidence_not_in_any_chunk": report["evidence_not_in_any_chunk"]}
    print(json.dumps(summary, indent=2))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"report written to {args.out}")
    leaked = any(r["cross_tenant_leaked_hits"] for r in report["modes"].values())
    return 1 if leaked else 0


if __name__ == "__main__":
    sys.exit(main())
