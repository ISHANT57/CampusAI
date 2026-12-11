"""Flat metrics for the M-33 eval gate (eval/evalctl.py at the repo root).

Runs the retrieval harness (scripts/eval_retrieval.py) on the dev split in
the modes that need no key: the production sparse path and the M-14 BM25
experiment. Needs a database it can write to (a throwaway org is created and
removed), no provider key and no network.

    brain.retrieval.<mode>.*   MRR, Hit@1/5, Recall@5/10, nDCG@5 on dev
    brain.safety.*             cross-tenant leaked hits (must stay 0)
    brain.speed.*              median retrieval latency per question, ms
    brain.dataset.*            evidence spans no chunk contains

The generation suite (scripts/eval_generation.py) needs a key and real
model calls, so it is not part of the gate.

Usage (from campusbrain/backend):  python scripts/eval_metrics.py
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import _light_imports  # noqa: E402,F401  -- before `app`: CI has no PDF/OCR stack
import eval_retrieval  # noqa: E402

MODES = ("sparse", "bm25")


def brain_metrics(dataset: Path | None = None, corpus: Path | None = None) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "report.json"
        argv = ["--modes", ",".join(MODES), "--split", "dev", "--out", str(out)]
        if dataset:
            argv += ["--dataset", str(dataset)]
        if corpus:
            argv += ["--corpus", str(corpus)]
        with contextlib.redirect_stdout(io.StringIO()):
            code = eval_retrieval.main(argv)
        report = json.loads(out.read_text(encoding="utf-8"))
    metrics: dict = {"brain.dataset.questions": report["questions"],
                     "brain.dataset.evidence_not_in_any_chunk": len(report["evidence_not_in_any_chunk"]),
                     "brain.retrieval.chunks": report["chunks"]}
    leaks = 0
    for mode, r in report["modes"].items():
        o = r["overall"]
        for key in ("mrr", "hit@1", "hit@5", "recall@5", "recall@10", "ndcg@5"):
            metrics[f"brain.retrieval.{mode}.{key.replace('@', '_at_')}"] = o.get(key)
        metrics[f"brain.speed.{mode}_latency_ms_median"] = r["latency_ms_median"]
        leaks += r["cross_tenant_leaked_hits"]
    metrics["brain.safety.cross_tenant_leaked_hits"] = leaks
    metrics["brain.retrieval.harness_exit_code"] = code
    return metrics


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", type=Path)
    ap.add_argument("--corpus", type=Path)
    args = ap.parse_args(argv)
    print(json.dumps(brain_metrics(args.dataset, args.corpus), indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
