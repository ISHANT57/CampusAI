"""Bounded reflection (M-21): a second look, only when something specific is off.

"Reflect after every step" doubles the provider calls of every run, and on a
free tier quota is the binding constraint. So reflection here is triggered,
not habitual, and each trigger is a deterministic check on the trace, never
a model's opinion of itself:

  REPEATED FAILURES  the last FAILURE_STREAK tool calls all failed (not
                     "unavailable": a dependency being down is not the agent's
                     mistake). The agent is told to stop and reconsider the
                     tool or its arguments. Costs nothing: it is a note added
                     to the transcript before the next decision.

  UNCITED ANSWER     the agent drew on retrieved sources (documents or the
                     web) but its answer cites none of them. The draft goes
                     back with a request to cite or to say what is unsupported.
                     Costs one more model call.

Both share one per-run limit (max_reflections, default 1), and an uncited
answer is only sent back when the step budget can pay for the revision. Once
the limit is used, the next answer is accepted as it is: reflection must never
be the reason a run fails to finish.
"""

from __future__ import annotations

import re

# The [n] markers the system prompt asks for. Shared with the eval's
# groundedness check (app/eval/metrics.py) so the two cannot disagree.
CITATION_MARKER = re.compile(r"\[\d+(?:\s*,\s*\d+)*\]")

# Tools that return SOURCES. Only an answer built on one of these can
# meaningfully carry a citation; a calculator result has nothing to cite.
RETRIEVAL_TOOLS = frozenset({
    "knowledge_search",
    "knowledge_read_document",
    "knowledge_list_documents",
    "web_search",
    "web_read",
})

FAILURE_STREAK = 2

FAILURES = "failures"
UNCITED = "uncited"


def failure_note(failed: list[tuple[str, str]]) -> str:
    lines = "\n".join(f"- {name}: {error}" for name, error in failed)
    return (
        f"Your last {len(failed)} tool calls failed:\n{lines}\n"
        "Stop and reconsider before acting again. Is this the right tool for the goal? "
        "Are the arguments what the tool expects? Try a different approach, or give the "
        "best answer you can from what you already have and say what you could not find."
    )


def uncited_note() -> str:
    return (
        "Your answer uses information from the tool results above but cites none of them. "
        "Revise it: add the bracketed source number, e.g. [1], after each fact you took from a "
        "result, and say plainly if any part of the answer is not supported by a result."
    )


def is_uncited(answer: str, tools_used: set[str]) -> bool:
    return bool(tools_used & RETRIEVAL_TOOLS) and not CITATION_MARKER.search(answer or "")
