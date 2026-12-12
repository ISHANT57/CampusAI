"""One number per source for a whole run.

The search tools number their own results from 1. The web app numbers sources
across the run, so after a second search the answer's "[1]" and source 1 on
screen could be different passages. The loop renumbers each result here before
the model sees it, and stores the numbers with the step (meta.source_numbers)
so the screen and a resumed run use the same ones.

A passage or page found again keeps its first number.
"""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from app.tools.base import ToolResult
from app.tools.knowledge import Passage
from app.tools.web_search import WebResult

_SOURCES: dict[str, type[Passage] | type[WebResult]] = {
    "knowledge_search": Passage,
    "web_search": WebResult,
}


def _key(tool_name: str, item: dict) -> tuple:
    if tool_name == "web_search":
        return ("web", item.get("url") or f"{item.get('title')}\n{item.get('content')}")
    return ("knowledge", item.get("document_id"), item.get("chunk_id"))


class SourceBook:
    """The numbers given out so far in one run."""

    def __init__(self) -> None:
        self._numbers: dict[tuple, int] = {}
        self._last = 0

    def _assign(self, tool_name: str, items: list[dict]) -> list[int]:
        out = []
        for item in items:
            key = _key(tool_name, item)
            if key not in self._numbers:
                self._last += 1
                self._numbers[key] = self._last
            out.append(self._numbers[key])
        return out

    def number(self, tool_name: str, result: ToolResult) -> ToolResult:
        """`result` with its sources numbered for this run. A copy: the
        executor caches results, and the cached one must not change."""
        model = _SOURCES.get(tool_name)
        if model is None or not result.ok or not isinstance(result.data, list) or not result.data:
            return result
        try:
            found = [model.model_validate(item) for item in result.data]
        except ValidationError:
            return result  # not this tool's shape: never break a run over a number
        numbers = self._assign(tool_name, result.data)
        rendered = "\n\n".join(f.render(n) for f, n in zip(found, numbers, strict=True))
        meta: dict[str, Any] = {**result.meta, "rendered": rendered, "source_numbers": numbers}
        return result.model_copy(update={"meta": meta})

    def restore(self, tool_name: str | None, data: Any, meta: dict) -> None:
        """Take over the numbers a stored observation already carries, when a
        run is rebuilt from its trace. Runs stored before numbering have none
        and keep the text they had."""
        numbers = meta.get("source_numbers")
        if tool_name not in _SOURCES or not numbers or not isinstance(data, list):
            return
        for item, n in zip(data, numbers, strict=False):
            self._numbers[_key(tool_name, item)] = n
            self._last = max(self._last, n)
