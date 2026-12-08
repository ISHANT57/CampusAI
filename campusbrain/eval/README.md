# CampusBrain retrieval evaluation (M-12, M-13)

## Dataset: `dataset_v1.jsonl`

136 questions over the committed corpus in `../resources/` (7 markdown files, about 110 KB).

| category | total | dev | held-out |
|---|---|---|---|
| factual | 48 | 34 | 14 |
| multi_doc | 19 | 13 | 6 |
| counting | 16 | 11 | 5 |
| ambiguous | 14 | 10 | 4 |
| unanswerable | 24 | 17 | 7 |
| adversarial | 15 | 11 | 4 |
| **total** | **136** | **96** | **40** |

Each line has these fields: `id`, `split`, `category`, `question`, `answerable`, `evidence` (a list of `{file, span}`), `answer` and `notes`.

- **Labels are evidence spans, not chunk ids.** Every span is a verbatim substring of its source file. A retrieved chunk is relevant when it contains a span. Because of that, the labels survive re-chunking and re-indexing, which are exactly what M-14 changes.
- **Validation is mechanical.** `app/evaluation/dataset.py::validate` checks every span, and `tests/test_retrieval_metrics.py` runs it in CI. The harness refuses to run on an invalid dataset.
- **Provenance.** The questions were drafted by an AI assistant from the corpus and mechanically validated. A human spot check of a sample was done. A full owner review is still pending, and any corrections will ship as `dataset_v2`, not as edits to v1.
- **Split discipline.** Tune on `dev`. Read `heldout` only to confirm a change that already won on dev.
- **Cross-tenant cases** are not rows. The harness asks every question against a second, empty org, and any hit there is a leak that fails the run.

## Harness: `backend/scripts/eval_retrieval.py`

It indexes the corpus into a throwaway org through the production extract, clean and chunk path, then scores each mode:

| mode | what | needs |
|---|---|---|
| `sparse` | Postgres full-text (`keyword_search`) | nothing |
| `dense` | Qdrant with the configured embedding model | `GEMINI_API_KEY` |
| `hybrid` | RRF of the two, reranker off | `GEMINI_API_KEY` |
| `hybrid_rerank` | production path: RRF, then cross-encoder | `GEMINI_API_KEY`, `JINA_API_KEY` |

A mode whose key is missing is reported as `skipped` with the reason; it is never approximated.

Metrics are computed over answerable questions and macro-averaged:
- Hit@K
- Recall@K, which is span-level: a multi-document question needs every source
- Precision@K
- MRR
- nDCG@K

The report also gives:
- the top-score distribution for answerable and unanswerable questions, as input for the no-evidence guardrail threshold
- median latency
- per-question first-relevant rank

```sh
cd campusbrain/backend
python scripts/eval_retrieval.py --split dev --out ../eval/results/<date>-<modes>-dev.json
```

## Results

| run | split | answerable | MRR | Hit@1 | Hit@5 | Recall@5 | nDCG@5 | Recall@10 | leaks |
|---|---|---|---|---|---|---|---|---|---|
| sparse, 2026-12-08 | dev | 78 | 0.464 | 0.321 | 0.692 | 0.614 | 0.435 | 0.712 | 0 |
| sparse, 2026-12-08 | held-out | 32 | 0.515 | 0.406 | 0.656 | 0.609 | 0.470 | 0.719 | 0 |

The full reports are in `results/`. Run conditions: 137 chunks of 1000 characters with 200 overlap; local Postgres 16; no provider keys.

**Not yet measured:** the dense, hybrid and hybrid+rerank baselines. They need the embedding and rerank keys and will be added from a real run. Until then, no claim is made about how they compare to sparse.

## Known contradictions in the corpus

These were found while labelling. The dataset reflects them; for example, the answers say "the sources disagree". Fixing the source documents is a content task for the owner.
- **Placements:** `sitareinfo.md` and `askilainfos.md` give 91.3% with a ₹12 LPA average. `askilainfo.md` gives 95% (22 of 23) with a ₹10.57 L average.
- **Question papers:** 44 in `sitareinfo.md`, 46 in `askilainfos.md`.
- **Application deadline:** 31 July 2026, versus 30 June 2026 in the leaflet text.
- **New campus date:** August 2027, September 2026 or July 2028, depending on the page.
- **Beans.ai:** `internshipinfo.md` calls Beans.ai the most frequent placement company, but its own table shows KlearNow 6 and Beans 3.
- **US-admitted students:** the heading says four, but five are named.
- **Clubs:** `askilainfo.md` says none are listed, while `sitareinfo.md` lists 10.
- **Year-long internship:** placed in year 3 in one list and in year 4 everywhere else.
