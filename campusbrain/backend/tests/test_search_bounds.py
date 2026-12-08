"""M-08 / P1-12: /search inputs are bounded, and client-supplied chat history
cannot inflate the retrieval query or the prompt without limit."""

import pytest
from pydantic import ValidationError

from app.schemas.chat import MAX_HISTORY_TURNS, ChatRequest
from app.schemas.search import MAX_SEARCH_QUERY_CHARS, MAX_SEARCH_TOP_K, SearchRequest
from app.services import rag_service
from app.services.rag_service import (
    PROMPT_HISTORY_MAX_CHARS,
    RETRIEVAL_HISTORY_MAX_CHARS,
    bound_history,
    fold_history_into_query,
)


@pytest.mark.parametrize("body", [
    {"query": ""},
    {"query": "x" * (MAX_SEARCH_QUERY_CHARS + 1)},
    {"query": "fees", "top_k": 0},
    {"query": "fees", "top_k": MAX_SEARCH_TOP_K + 1},
    {"query": "fees", "top_k": 100000},
])
def test_search_request_rejects_unbounded_input(body):
    with pytest.raises(ValidationError):
        SearchRequest(**body)


def test_search_request_accepts_what_the_agent_sends():
    # CampusAgent's knowledge_search: query <= 500 chars, top_k <= 20.
    r = SearchRequest(query="q" * 500, top_k=20, mode="hybrid")
    assert r.top_k == 20


def _max_history() -> list[dict]:
    """The largest history ChatRequest accepts: every turn at its size cap."""
    turns = [{"role": "user" if i % 2 == 0 else "assistant", "content": (f"{i}-" + "a" * 4000)[:4000]}
             for i in range(MAX_HISTORY_TURNS)]
    req = ChatRequest(question="what about semester 5?", history=turns)
    return [t.model_dump() for t in req.history]


def test_retrieval_query_is_bounded_whatever_the_history():
    history = _max_history()
    question = "what about semester 5?"
    query = fold_history_into_query(question, history)
    assert query.endswith(question)
    assert len(query) <= RETRIEVAL_HISTORY_MAX_CHARS + 1 + len(question)
    # Before M-08 this was every user turn concatenated: ~24 KB here.
    naive = " ".join(m["content"] for m in history if m["role"] == "user") + " " + question
    assert len(naive) > 20_000


def test_retrieval_query_uses_the_most_recent_user_turns():
    history = [
        {"role": "user", "content": "old topic hostel"},
        {"role": "assistant", "content": "..."},
        {"role": "user", "content": "scholarship criteria"},
        {"role": "assistant", "content": "..."},
        {"role": "user", "content": "for CSE"},
    ]
    query = fold_history_into_query("and semester 5?", history)
    assert "hostel" not in query
    assert query == "scholarship criteria for CSE and semester 5?"


def test_no_history_leaves_the_question_alone():
    assert fold_history_into_query("fees?", None) == "fees?"
    assert fold_history_into_query("fees?", []) == "fees?"


def test_prompt_history_keeps_the_newest_turns_within_budget():
    history = _max_history()
    kept = bound_history(history)
    assert sum(len(t["content"]) for t in kept) <= PROMPT_HISTORY_MAX_CHARS
    assert kept == history[-len(kept):]  # a suffix, in order
    assert kept  # a recent turn always survives when it fits


def test_retrieve_embeds_the_bounded_query(monkeypatch):
    seen: list[str] = []

    def fake_hybrid(db, org_id, query, top_k):
        seen.append(query)
        return []

    monkeypatch.setattr(rag_service, "hybrid_search", fake_hybrid)
    rag_service._retrieve(None, 1, "what about semester 5?", 5, _max_history())
    assert len(seen[0]) <= RETRIEVAL_HISTORY_MAX_CHARS + 1 + len("what about semester 5?")
