"""A citation number means one passage for the whole run.

Each search used to number its own results from 1, while the web app numbered
sources across the run. After a second search, "[1]" in the answer and source
1 on screen were different passages.
"""

import re

import pytest
from campusai_llm.base import Completion, ToolCall, Usage
from pydantic import BaseModel

from app.tools.base import ToolResult
from app.tools.knowledge import Passage
from app.tools.registry import ToolRegistry
from app.tools.web_search import WebResult


class Query(BaseModel):
    query: str


def _passage(chunk: int, score: float = 0.5) -> Passage:
    return Passage(text=f"passage {chunk}", document_id=7, page_number=1, score=score, chunk_id=chunk)


# What each query finds. "b" finds one passage that "a" already found.
FOUND = {"a": [_passage(1), _passage(2)], "b": [_passage(3), _passage(1, score=0.9)]}
WEB = [WebResult(title="Fees", url="https://example.org/fees", content="web text")]


def _registry() -> ToolRegistry:
    r = ToolRegistry()

    @r.register(description="Search the documents.")
    def knowledge_search(args: Query) -> ToolResult:
        found = FOUND[args.query]
        return ToolResult.success(
            [p.model_dump() for p in found], count=len(found),
            rendered="\n\n".join(p.render(i) for i, p in enumerate(found, start=1)))

    @r.register(description="Search the web.")
    def web_search(args: Query) -> ToolResult:
        return ToolResult.success(
            [w.model_dump() for w in WEB], count=len(WEB),
            rendered="\n\n".join(w.render(i) for i, w in enumerate(WEB, start=1)))

    return r


class Recorder:
    """Scripted model that keeps what it was sent."""

    name, model = "fake", "fake-1"

    def __init__(self, script):
        self.script = list(script)
        self.seen: list[list[str]] = []

    def complete(self, messages, tools=None, temperature=0.0):
        self.seen.append([m.content for m in messages])
        return self.script.pop(0)


def _search(query: str, tool: str = "knowledge_search") -> Completion:
    return Completion(tool_calls=[ToolCall(name=tool, arguments={"query": query})],
                      usage=Usage(prompt_tokens=1, completion_tokens=1))


ANSWER = Completion(text="The rule is in passage one [1] and passage three [3], which answers it.",
                    usage=Usage(prompt_tokens=1, completion_tokens=1))


@pytest.fixture
def db():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    import app.models  # noqa: F401  registers the tables
    from app.core.database import Base

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def _observations(messages: list[str]) -> list[str]:
    return [m for m in messages if m.startswith("<observation")]


def _numbers(text: str) -> list[tuple[int, str]]:
    """(number, passage or title) for every source block in a prompt."""
    return [(int(n), body) for n, body in re.findall(r"^\[(\d+)\][^\n]*\n(passage \d+|https://\S+)", text, re.M)]


def _run(db, script):
    from app.agent.loop import run_agent

    model = Recorder(script)
    result = run_agent(db, "what is the rule", provider=model, registry=_registry())
    assert result.ok
    return model, result


def _stored(db):
    from sqlalchemy import select

    from app.models.step import Step

    return [s for s in db.scalars(select(Step).order_by(Step.idx)) if s.kind == "observation"]


def test_numbers_continue_across_searches_and_a_repeat_keeps_its_number(db):
    model, _ = _run(db, [_search("a"), _search("b"), _search("q", "web_search"), ANSWER])

    first, second, third = _observations(model.seen[-1])
    assert _numbers(first) == [(1, "passage 1"), (2, "passage 2")]
    assert _numbers(second) == [(3, "passage 3"), (1, "passage 1")]
    assert _numbers(third) == [(4, "https://example.org/fees")]
    assert [s.output["meta"]["source_numbers"] for s in _stored(db)] == [[1, 2], [3, 1], [4]]


def test_a_cached_repeat_reads_the_same_and_adds_no_numbers(db):
    model, _ = _run(db, [_search("a"), _search("a"), ANSWER])

    assert [s.output["meta"]["source_numbers"] for s in _stored(db)] == [[1, 2], [1, 2]]


def test_a_resumed_run_sees_the_numbers_it_saw_before(db):
    """The transcript is rebuilt from stored steps: same numbers, and the next
    new passage follows on rather than starting again."""
    from app.agent.citations import SourceBook

    _run(db, [_search("a"), _search("b"), ANSWER])

    book = SourceBook()
    for step in _stored(db):
        book.restore(step.tool_name, step.output["data"], step.output["meta"])

    again = book.number("knowledge_search", ToolResult.success(
        [p.model_dump() for p in (_passage(3), _passage(9))], rendered="x"))
    assert again.meta["source_numbers"] == [3, 4]


def test_numbering_does_not_change_the_cached_result():
    from app.agent.citations import SourceBook

    result = ToolResult.success([p.model_dump() for p in FOUND["b"]], rendered="untouched")
    book = SourceBook()
    book.number("knowledge_search", result)

    assert result.meta == {"rendered": "untouched"}


@pytest.mark.parametrize("name,result", [
    ("calculator", ToolResult.success("4", rendered="4")),
    ("knowledge_search", ToolResult.failure("boom")),
    ("knowledge_search", ToolResult.success([], count=0)),
    # Another shape (the recorded eval passages): left as it is, not a crash.
    ("knowledge_search", ToolResult.success([{"document": "a.md", "text": "x", "score": 0.8}], rendered="[1] x")),
])
def test_results_without_sources_are_left_alone(name, result):
    from app.agent.citations import SourceBook

    assert SourceBook().number(name, result) is result
