"""M-14: the key-free retrieval experiments (BM25, parent-child)."""

from app.evaluation.experiments import BM25Index, Doc, ParentChildIndex, child_windows, tokenize

DOCS = [
    Doc(1, 10, 1, "Tuition fees are 50000 rupees per semester for the BTech programme."),
    Doc(2, 10, 1, "The hostel has a curfew. The hostel mess serves three meals a day in the hostel."),
    Doc(3, 11, 2, "Placements: KlearNow hired six students. Beans.ai hired three students."),
]


def test_tokenize_drops_stopwords_and_meets_plural_forms():
    assert tokenize("What are the fees for placements?") == ["fee", "placement"]
    assert tokenize("2026 B.Tech") == ["2026", "b", "tech"]


def test_bm25_ranks_the_chunk_that_answers_first():
    index = BM25Index(DOCS)
    assert [h["chunk_id"] for h in index.search("how much is the tuition fee", 3)] == [1]
    assert index.search("which company hired students", 3)[0]["chunk_id"] == 3
    assert index.search("unrelated words entirely", 3) == []


def test_bm25_saturates_term_frequency_and_normalises_length():
    long_doc = Doc(4, 12, 1, "hostel " * 40 + "filler " * 200)
    index = BM25Index([*DOCS, long_doc])
    scores = index.scores("hostel")
    assert scores[1] > 0 and scores[3] > 0
    assert scores[3] < scores[1] * 3            # 40 mentions is not 13x three mentions


def test_child_windows_cover_the_text_with_overlap():
    text = " ".join(f"w{i:03d}" for i in range(200))
    windows = child_windows(text, size=100, overlap=30)
    assert windows[0].startswith("w000") and windows[-1].endswith("w199")
    assert all(len(w) <= 100 for w in windows)
    assert set(windows[0].split()) & set(windows[1].split())     # they overlap


def test_parent_child_returns_the_whole_parent_once():
    parent = Doc(7, 20, 1, "Intro text about the campus. " * 20 + "The scholarship requires a CGPA of 7.0. "
                 + "More unrelated text about clubs. " * 20)
    index = ParentChildIndex([parent, *DOCS], child_size=120, child_overlap=40)
    hits = index.search("scholarship CGPA", 5)
    assert hits[0]["chunk_id"] == 7 and hits[0]["text"] == parent.text
    assert [h["chunk_id"] for h in hits].count(7) == 1
