"""Context compaction (M-21): keep the transcript inside a size budget.

Every tool result goes back into the prompt, and a knowledge or web result can
be several kilobytes. Over a 10-15 step run the transcript grows until it costs
more tokens per call than the answer is worth, or overflows a small model's
context window.

The rule here is deliberately simple and makes NO model call:

  - Never touch the system prompt, the goal, or the agent's own actions.
  - Keep the most recent observations whole: they are what the next decision
    is about.
  - When the transcript is over budget, shorten older observations, oldest
    first, to their opening lines plus a note saying how much was cut, until
    it fits (or nothing older is left to shorten).

Why not summarise with the model: that is another provider call on every long
run, it can drop or distort the exact figure the answer needs, and a summary
is not citable. The opening of a result is where tools put the most relevant
passage (knowledge_search returns them ranked), and the agent can always call
the tool again if it needs the rest; the note tells it so.

Compaction is applied to the in-memory transcript only. The stored trace keeps
every observation in full, so a resumed run rebuilds the full transcript and
compacts it again the same way.
"""

from __future__ import annotations

from dataclasses import dataclass

from campusai_llm.base import Message
from campusai_llm.context import (
    MESSAGE_OVERHEAD_TOKENS,
    compress_text,
    estimate_tokens,
    fingerprint,
    fit_history,
)

OBSERVATION_OPEN = "<observation"
COMPACTED_MARK = "[compacted:"
KEEP_CHARS = 400


@dataclass
class CompactionResult:
    compacted: int = 0          # observations shortened by this call
    chars_before: int = 0
    chars_after: int = 0
    tokens_after: int = 0       # estimated (M-29)


def transcript_chars(messages: list[Message]) -> int:
    return sum(len(m.content) for m in messages)


def _shorten(content: str) -> str:
    """Keep the fence (so the content stays marked as untrusted data), the
    first KEEP_CHARS of the body, and a note about what was removed."""
    head, sep, rest = content.partition("\n")
    body, close, _ = rest.rpartition("</observation>")
    if not sep or not close:
        body, close = rest, ""
    omitted = len(body) - KEEP_CHARS
    if omitted <= 0:
        return content
    return (
        f"{head}\n{body[:KEEP_CHARS].rstrip()}\n"
        f"{COMPACTED_MARK} {omitted} more characters of this result were removed to save space. "
        "Call the tool again if you need them.]\n"
        f"</observation>"
    )


def compact(messages: list[Message], *, max_chars: int, keep_recent: int) -> CompactionResult:
    """Shorten older observations in place until the transcript fits.
    Idempotent: an observation is only ever shortened once."""
    before = transcript_chars(messages)
    result = CompactionResult(chars_before=before, chars_after=before)
    if before <= max_chars:
        result.tokens_after = transcript_tokens(messages)
        return result

    observations = [i for i, m in enumerate(messages)
                    if m.role == "user" and m.content.startswith(OBSERVATION_OPEN)]
    older = observations[:-keep_recent] if keep_recent > 0 else observations

    total = before
    for i in older:
        if total <= max_chars:
            break
        content = messages[i].content
        if COMPACTED_MARK in content:
            continue
        shorter = _shorten(content)
        if shorter != content:
            messages[i] = Message(role=messages[i].role, content=shorter)
            total -= len(content) - len(shorter)
            result.compacted += 1
    result.chars_after = total
    result.tokens_after = transcript_tokens(messages)
    return result


# --- M-29: the shared context layer applied to a run ------------------------------
#
# campusai_llm.context does the work; this is where the agent decides what to
# apply it to. Everything is deterministic, so a resumed run (M-18) rebuilds
# exactly the transcript the first attempt had.

SESSION_SOURCE = "session_history"


def tool_output(body: str, max_tokens: int) -> str:
    """One tool result as the model sees it: whole if it fits in
    `max_tokens`, else its opening and its end with a note of the cut. The
    stored trace always keeps the full result."""
    return compress_text(body, max_tokens) if max_tokens > 0 else body


class ObservationDedup:
    """A tool result identical to one already in the transcript is not sent
    again: the model gets a one-line pointer to the earlier observation
    instead. Only while that earlier one is still whole; once compaction has
    shortened it, the full text goes in again (the pointer would point at a
    stub)."""

    def __init__(self) -> None:
        self._seen: dict[str, int] = {}     # fingerprint -> index in messages
        self.saved_chars = 0

    def body(self, tool: str, body: str, ok: bool, messages: list[Message], *, at: int) -> str:
        """`at`: the index the observation will have in `messages`."""
        if not ok or len(body) < 200:       # short or failed results: not worth a pointer
            return body
        key = fingerprint(tool, body)
        earlier = self._seen.get(key)
        if earlier is not None and earlier < len(messages) and COMPACTED_MARK not in messages[earlier].content:
            self.saved_chars += len(body)
            return (f"(Same result as an earlier {tool} call above: {len(body)} characters, "
                    "unchanged. Use that observation; do not call the tool again for it.)")
        self._seen[key] = at
        return body


@dataclass
class PriorTurn:
    goal: str
    answer: str


def session_context(turns: list[PriorTurn], max_tokens: int) -> str | None:
    """Earlier goals and answers of this session, for a follow-up goal
    ("and for semester 5?"). The newest whole, older ones folded into a line
    listing what was asked. None when there is nothing to add."""
    if not turns or max_tokens <= 0:
        return None
    history: list[dict] = []
    for t in turns:
        history.append({"role": "user", "content": t.goal})
        history.append({"role": "assistant", "content": t.answer})
    fit = fit_history(history, max_tokens, summary_tokens=min(200, max_tokens // 3))
    lines = []
    if fit.summary:
        lines.append(fit.summary)
    for turn in fit.turns:
        who = "Earlier goal" if turn["role"] == "user" else "Earlier answer"
        lines.append(f"{who}: {turn['content']}")
    return "\n\n".join(lines) or None


def transcript_tokens(messages: list[Message]) -> int:
    return sum(estimate_tokens(m.content) + MESSAGE_OVERHEAD_TOKENS for m in messages)
