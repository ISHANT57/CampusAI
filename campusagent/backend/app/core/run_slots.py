"""In-process admission control for runs and SSE streams (M-16, P1-6).

Runs execute in this process: each holds a background thread from Starlette's
threadpool (40) and a database connection from the pool (5 + 15 overflow)
for its whole life, up to the 300 s wall clock. Nothing capped how many could
start, so a burst of run creations -- even well inside the per-IP rate limit
across many IPs -- exhausted the pool and the threadpool, and EVERY request,
health checks and reads included, then queued behind them.

SSE streams have the same shape on a smaller scale: each open stream polls the
database every second for up to minutes.

Counting in memory is correct here because the service runs exactly ONE
process (Dockerfile: --workers 1; the in-memory rate limiter already depends
on that). A second instance would need the count in Postgres or Redis instead,
the same point at which the rate limiter needs a shared store.

Also the shutdown signal: once shutdown begins, new runs are refused and the
agent loop stops at its next step (it checks `shutting_down`), so a deploy does
not leave runs that look alive until the reaper's 15-minute threshold.
"""

from __future__ import annotations

import threading
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager


class RunSlots:
    def __init__(self, capacity: int) -> None:
        self.capacity = capacity
        self._lock = threading.Lock()
        self._reserved = 0
        self._active: set[int] = set()
        self.shutting_down = threading.Event()

    def try_reserve(self) -> bool:
        """Claim a slot before the run row exists. False when full or stopping."""
        with self._lock:
            if self.shutting_down.is_set() or self._reserved >= self.capacity:
                return False
            self._reserved += 1
            return True

    def attach(self, run_id: int) -> None:
        with self._lock:
            self._active.add(run_id)

    def release(self, run_id: int | None = None) -> None:
        with self._lock:
            if run_id is not None:
                self._active.discard(run_id)
            self._reserved = max(0, self._reserved - 1)

    def active_ids(self) -> set[int]:
        with self._lock:
            return set(self._active)

    def reset(self, capacity: int | None = None) -> None:
        """Tests only: empty the slots, clear shutdown, optionally resize."""
        with self._lock:
            self._reserved = 0
            self._active.clear()
            if capacity is not None:
                self.capacity = capacity
        self.shutting_down.clear()

    @property
    def in_use(self) -> int:
        with self._lock:
            return self._reserved


class StreamSlots:
    """Concurrent SSE streams, per identity and in total."""

    def __init__(self, per_identity: int, total: int) -> None:
        self.per_identity = per_identity
        self.total = total
        self._lock = threading.Lock()
        self._by_identity: Counter[str] = Counter()

    def try_open(self, identity: str) -> bool:
        with self._lock:
            if (self._by_identity[identity] >= self.per_identity
                    or sum(self._by_identity.values()) >= self.total):
                return False
            self._by_identity[identity] += 1
            return True

    def reset(self) -> None:
        """Tests only."""
        with self._lock:
            self._by_identity.clear()

    @property
    def open_count(self) -> int:
        with self._lock:
            return sum(self._by_identity.values())

    def close(self, identity: str) -> None:
        with self._lock:
            self._by_identity[identity] -= 1
            if self._by_identity[identity] <= 0:
                del self._by_identity[identity]

    @contextmanager
    def held(self, identity: str) -> Iterator[None]:
        try:
            yield
        finally:
            self.close(identity)


def _build() -> tuple[RunSlots, StreamSlots]:
    from app.core.config import get_settings

    s = get_settings()
    return (RunSlots(s.max_concurrent_runs),
            StreamSlots(s.max_streams_per_identity, s.max_streams_total))


run_slots, stream_slots = _build()
