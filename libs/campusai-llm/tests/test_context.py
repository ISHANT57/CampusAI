"""M-29: token estimate, dedup, compression, history fitting, composition."""

from __future__ import annotations

from campusai_llm.context import (
    Section,
    compose,
    compress_text,
    dedup_passages,
    estimate_tokens,
    fingerprint,
    fit_history,
)

# --- estimate ---------------------------------------------------------------------

def test_estimate_errs_high_for_non_ascii():
    assert estimate_tokens("") == 0
    assert estimate_tokens("a" * 400) == 100
    assert estimate_tokens("छात्रवृत्ति") > estimate_tokens("scholarship")


# --- dedup -----------------------------------------------------------------------

PASSAGE = "Students must maintain a minimum CGPA of 7.0 to keep the Sitare scholarship every semester."


def test_dedup_drops_repeats_and_keeps_the_better_ranked_copy():
    passages = [
        {"id": 1, "text": PASSAGE},
        {"id": 2, "text": "Hostel curfew is 10 pm on weekdays and 11 pm on weekends for all residents."},
        {"id": 3, "text": "  students MUST maintain a minimum CGPA of 7.0, to keep the Sitare scholarship every semester! "},
        {"id": 4, "text": PASSAGE + " Appeals go to the Dean of Academics within 14 days of results."},
    ]
    kept, dropped = dedup_passages(passages, lambda p: p["text"])
    # 3 is the same text; 4 contains 1 but adds a sentence, so it is NOT a repeat of 1.
    assert [p["id"] for p in kept] == [1, 2, 4] and dropped == [2]


def test_a_short_passage_inside_a_longer_earlier_one_is_a_repeat():
    long_first = [PASSAGE + " Appeals go to the Dean of Academics within 14 days.", PASSAGE]
    kept, dropped = dedup_passages(long_first, str)
    assert dropped == [1]


def test_dedup_threshold_and_empty_text():
    a = "one two three four five six seven eight nine ten"
    b = "one two three four five six seven eight nine eleven"     # 5 of 6 shingles shared
    assert dedup_passages([a, b], str, threshold=0.8)[1] == [1]
    assert dedup_passages([a, b], str, threshold=0.9)[1] == []
    assert dedup_passages(["", ""], str) == (["", ""], [])


# --- compression -----------------------------------------------------------------

def test_compress_keeps_short_text_and_cuts_long_text_with_a_note():
    assert compress_text("short", 100) == "short"
    lines = "\n".join(f"line {i:04d} " + "x" * 60 for i in range(200))
    out = compress_text(lines, 300)
    assert estimate_tokens(out) <= 320
    assert out.startswith("line 0000") and out.rstrip().endswith("x" * 60)
    assert "characters removed to fit the context budget" in out
    assert "line 0199" in out


# --- history ---------------------------------------------------------------------

def _turns(n, size=200):
    out = []
    for i in range(n):
        out.append({"role": "user", "content": f"question {i} " + "q" * size})
        out.append({"role": "assistant", "content": f"answer {i} " + "a" * size})
    return out


def test_history_that_fits_is_kept_whole():
    fit = fit_history(_turns(2), 1000)
    assert len(fit.turns) == 4 and fit.summary is None and fit.folded == 0


def test_older_turns_are_folded_into_a_summary_not_dropped():
    history = _turns(10)
    fit = fit_history(history, 600, summary_tokens=150)
    assert fit.turns == history[-len(fit.turns):]               # newest, verbatim, in order
    assert 0 < len(fit.turns) < len(history)
    assert fit.folded == len(history) - len(fit.turns)
    assert fit.summary.startswith("Earlier in this conversation the user asked: ")
    assert "answer" not in fit.summary                          # only the user's questions
    assert fit.tokens <= 600


def test_custom_summarizer_and_a_single_huge_turn():
    fit = fit_history(_turns(5), 400, summarize=lambda turns: f"{len(turns)} earlier turns")
    assert fit.summary.endswith("earlier turns")
    huge = [{"role": "user", "content": "z" * 10_000}]
    assert fit_history(huge, 100).turns == []                   # never over budget
    assert fit_history(None, 100).turns == []


# --- composition -----------------------------------------------------------------

def _sections(passages):
    return [
        Section("instructions", "Answer from the context.\n\n", static=True),
        Section("history", "Conversation so far:\nuser: hi\n\n", required=False),
        Section("context", items=passages, render=lambda ps: "Context:\n" + "\n\n".join(ps) + "\n\n"),
        Section("question", "Question: fees?\n\nAnswer:"),
    ]


def test_compose_without_budget_is_plain_concatenation():
    c = compose("rag", "v3", _sections(["[1] a", "[2] b"]))
    assert c.text == ("Answer from the context.\n\nConversation so far:\nuser: hi\n\n"
                      "Context:\n[1] a\n\n[2] b\n\nQuestion: fees?\n\nAnswer:")
    assert c.version == f"rag/v3+{fingerprint('Answer from the context.' + chr(10) * 2)}"
    assert not c.over_budget


def test_compose_trims_list_items_from_the_end_then_optional_sections():
    passages = [f"[{i}] " + "p" * 400 for i in range(1, 6)]
    c = compose("rag", "v3", _sections(passages), budget_tokens=260)
    ctx = next(s for s in c.sections if s["name"] == "context")
    assert ctx["items"] == 2 and ctx["dropped"] == 3
    assert "[1] " in c.text and "[2] " in c.text and "[3] " not in c.text
    assert c.tokens <= 260

    tight = compose("rag", "v3", _sections(passages), budget_tokens=80)
    names = {s["name"]: s for s in tight.sections}
    assert names["context"]["items"] == 1                       # never below one item
    assert not names["history"]["included"]                     # optional dropped
    assert names["instructions"]["included"] and names["question"]["included"]
    assert tight.over_budget                                    # reported, not hidden


def test_version_changes_with_static_wording_only():
    base = compose("rag", "v3", _sections(["[1] a"])).version
    other_passages = compose("rag", "v3", _sections(["[1] something else"])).version
    assert base == other_passages
    changed = _sections(["[1] a"])
    changed[0] = Section("instructions", "Answer ONLY from the context.\n\n", static=True)
    assert compose("rag", "v3", changed).version != base
