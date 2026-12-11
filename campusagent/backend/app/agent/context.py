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

OBSERVATION_OPEN = "<observation"
COMPACTED_MARK = "[compacted:"
KEEP_CHARS = 400


@dataclass
class CompactionResult:
    compacted: int = 0          # observations shortened by this call
    chars_before: int = 0
    chars_after: int = 0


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
    return result
