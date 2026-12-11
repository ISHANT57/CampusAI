"""Context engineering (M-29): what goes into a prompt, and how much of it.

Shared by CampusAgent (the run transcript) and CampusBrain (the RAG prompt).
Everything here is deterministic and makes no model call unless the caller
passes one in (`fit_history(summarize=...)`): a summary written by a model
costs a request, can drop the exact figure an answer needs, and is not
citable, so it is opt-in.

    estimate_tokens     a budget estimate, not a tokenizer
    dedup_passages      drop passages that repeat an earlier, better-ranked one
    compress_text       shorten a long tool output, keeping head and tail
    fit_history         newest turns verbatim, older ones folded into a summary
    compose             assemble a prompt from sections within a token budget,
                        with a version and a fingerprint of its fixed text
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TypeVar

T = TypeVar("T")

# --- token estimate ------------------------------------------------------------

# English prose averages about 4 characters per token on the tokenizers these
# providers use; scripts outside ASCII (Devanagari, for Hindi names and
# notices) take far more tokens per character. The estimate errs high on
# purpose: a budget that overshoots wastes a little room, one that
# undershoots overflows a context window.
_ASCII_CHARS_PER_TOKEN = 4.0
_OTHER_CHARS_PER_TOKEN = 1.5
MESSAGE_OVERHEAD_TOKENS = 4      # role markers and separators per message


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    ascii_chars = sum(1 for c in text if ord(c) < 128)
    other = len(text) - ascii_chars
    return math.ceil(ascii_chars / _ASCII_CHARS_PER_TOKEN + other / _OTHER_CHARS_PER_TOKEN)


# --- dedup ---------------------------------------------------------------------

_WORD = re.compile(r"[a-z0-9]+")


def _words(text: str) -> list[str]:
    return _WORD.findall(text.lower())


def _shingles(words: list[str], n: int = 5) -> set[tuple[str, ...]]:
    if len(words) < n:
        return {tuple(words)} if words else set()
    return {tuple(words[i:i + n]) for i in range(len(words) - n + 1)}


def dedup_passages(passages: Sequence[T], text: Callable[[T], str], *,
                   threshold: float = 0.8) -> tuple[list[T], list[int]]:
    """Passages in order, minus any that mostly repeats one kept before it.

    "Mostly repeats": at least `threshold` of its 5-word shingles appear in a
    single earlier kept passage (containment, not Jaccard, so a short passage
    wholly inside a longer one counts as a repeat, but the longer one does
    not count as a repeat of the short one). Case, punctuation and whitespace
    are ignored. Earlier passages win, so pass them best-ranked first.

    Returns (kept, indices of the dropped ones).
    """
    kept: list[T] = []
    kept_shingles: list[set[tuple[str, ...]]] = []
    dropped: list[int] = []
    for i, passage in enumerate(passages):
        sh = _shingles(_words(text(passage)))
        if sh and any(len(sh & other) / len(sh) >= threshold for other in kept_shingles):
            dropped.append(i)
            continue
        kept.append(passage)
        kept_shingles.append(sh)
    return kept, dropped


# --- compression ---------------------------------------------------------------

def compress_text(text: str, max_tokens: int, *, head_share: float = 0.75) -> str:
    """`text` if it fits, else its opening and its end with a note of what
    was removed. Cuts at line breaks where possible. The head gets most of
    the room: tools put the most relevant material first."""
    if estimate_tokens(text) <= max_tokens:
        return text
    budget_chars = max(0, int(max_tokens * _ASCII_CHARS_PER_TOKEN) - 80)
    head_chars = int(budget_chars * head_share)
    tail_chars = budget_chars - head_chars
    head = text[:head_chars]
    if "\n" in head[head_chars // 2:]:
        head = head[:head.rindex("\n")]
    tail = text[len(text) - tail_chars:] if tail_chars > 0 else ""
    if "\n" in tail[:tail_chars // 2]:
        tail = tail[tail.index("\n") + 1:]
    removed = len(text) - len(head) - len(tail)
    return f"{head.rstrip()}\n[... {removed} characters removed to fit the context budget ...]\n{tail.lstrip()}"


# --- history -------------------------------------------------------------------

@dataclass
class HistoryFit:
    turns: list[dict]          # verbatim, oldest first
    summary: str | None        # the older turns, folded; None if nothing was folded
    folded: int                # how many turns the summary stands for
    tokens: int                # estimated tokens of turns + summary


def _extractive_summary(turns: list[dict], max_tokens: int) -> str:
    """The user's earlier questions, newest last, each cut short: what the
    conversation was about, with no claim about what was answered."""
    asked = [" ".join(t["content"].split())[:160] for t in turns if t.get("role") == "user"]
    if not asked:
        return ""
    text = "Earlier in this conversation the user asked: " + "; ".join(asked) + "."
    while asked and estimate_tokens(text) > max_tokens:
        asked.pop(0)
        text = "Earlier in this conversation the user asked: " + "; ".join(asked) + "."
    return text if asked else ""


def fit_history(history: Sequence[dict] | None, max_tokens: int, *, summary_tokens: int = 200,
                summarize: Callable[[list[dict]], str] | None = None) -> HistoryFit:
    """The newest turns that fit in `max_tokens`, verbatim; the rest folded
    into one short summary (at most `summary_tokens`) instead of silently
    dropped. `summarize` replaces the built-in extractive summary, for a
    caller that accepts a model call for it."""
    if not history:
        return HistoryFit([], None, 0, 0)
    room = max(0, max_tokens - summary_tokens)
    kept: list[dict] = []
    used = 0
    for turn in reversed(history):
        cost = estimate_tokens(turn["content"]) + MESSAGE_OVERHEAD_TOKENS
        if used + cost > room and kept:
            break
        if used + cost > max_tokens:
            break
        kept.append(turn)
        used += cost
    kept.reverse()
    older = list(history[:len(history) - len(kept)])
    if not older:
        return HistoryFit(kept, None, 0, used)
    summary = (summarize(older) if summarize else _extractive_summary(older, summary_tokens)) or None
    if summary is not None and estimate_tokens(summary) > summary_tokens:
        summary = compress_text(summary, summary_tokens, head_share=1.0)
    return HistoryFit(kept, summary, len(older), used + estimate_tokens(summary or ""))


# --- composition ---------------------------------------------------------------

@dataclass
class Section:
    """One part of a prompt.

    static     fixed wording (instructions): part of the prompt's fingerprint
    required   always included, even over budget (a prompt without its
               instructions or its question is not a smaller prompt, it is a
               different one)
    items      for a list section (retrieved passages): `render(items)` is
               the text, and items are dropped from the END until it fits
    """

    name: str
    text: str = ""
    static: bool = False
    required: bool = True
    items: list | None = None
    render: Callable[[list], str] | None = None


@dataclass
class Composition:
    text: str
    version: str               # "<name>/<version>+<fingerprint>"
    tokens: int
    sections: list[dict] = field(default_factory=list)   # name, tokens, items kept/dropped
    over_budget: bool = False


def fingerprint(*texts: str) -> str:
    return hashlib.sha256("\x1f".join(texts).encode()).hexdigest()[:10]


def compose(name: str, version: str, sections: list[Section], *, budget_tokens: int | None = None) -> Composition:
    """Concatenate `sections` in order (each carries its own separators).

    Within `budget_tokens`: required sections always; a list section loses
    items from its end until the whole fits (never below one item); an
    optional plain section is left out if it does not fit. The version names
    the template and fingerprints its static text, so two prompts that
    differ only in wording never share a version silently."""
    texts: dict[str, str] = {}
    kept_items: dict[str, int] = {}
    for s in sections:
        if s.items is not None and s.render is not None:
            kept_items[s.name] = len(s.items)
            texts[s.name] = s.render(s.items)
        else:
            texts[s.name] = s.text

    def total() -> int:
        return sum(estimate_tokens(t) for t in texts.values())

    if budget_tokens is not None:
        for s in sections:                      # shrink list sections first
            if s.items is None or s.render is None:
                continue
            while total() > budget_tokens and kept_items[s.name] > 1:
                kept_items[s.name] -= 1
                texts[s.name] = s.render(s.items[:kept_items[s.name]])
        for s in reversed(sections):            # then drop optional sections, last first
            if total() <= budget_tokens:
                break
            if not s.required and s.items is None:
                texts[s.name] = ""

    tokens = total()
    report = []
    for s in sections:
        entry: dict = {"name": s.name, "tokens": estimate_tokens(texts[s.name]), "included": bool(texts[s.name])}
        if s.items is not None:
            entry["items"] = kept_items.get(s.name, 0)
            entry["dropped"] = len(s.items) - kept_items.get(s.name, 0)
        report.append(entry)
    return Composition(
        text="".join(texts[s.name] for s in sections),
        version=f"{name}/{version}+{fingerprint(*(s.text for s in sections if s.static))}",
        tokens=tokens, sections=report,
        over_budget=budget_tokens is not None and tokens > budget_tokens,
    )
