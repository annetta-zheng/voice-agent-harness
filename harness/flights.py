"""Reads in flight. Three things in one small place:

    single flight   many identical reads become one request to the system of record
    read cache      a repeat inside the lifetime costs no backend access
    deadline        a caller of `get` waits at most `deadline` seconds; the read keeps running
                    and the next call attaches to it

The cache decides how fast. It never decides who wins: the commit path reads fresh.
In-process on purpose: v0 runs one engine process per tenant. Several processes would each keep
their own, which costs extra reads and no correctness."""

from __future__ import annotations

import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout


class Flights:
    def __init__(self, workers: int = 8):
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="read")
        self._lock = threading.Lock()
        self._flights: dict[str, tuple[Future, float]] = {}       # key -> (future, started)
        self._cache: dict[str, tuple[float, object]] = {}         # key -> (expires, value)
        self.stats = {"started": 0, "joined": 0, "cache_hits": 0}

    def start(self, key: str, fn, ttl: float = 0.0, empty=lambda value: False) -> tuple[Future, str]:
        """Begin the read unless one is cached or already running. Returns (future, how):
        how is 'cache', 'joined' or 'started'."""
        now = time.monotonic()
        with self._lock:
            cached = self._cache.get(key)
            if cached and cached[0] > now:
                self.stats["cache_hits"] += 1
                done: Future = Future()
                done.set_result(cached[1])
                return done, "cache"
            flight = self._flights.get(key)
            if flight:
                self.stats["joined"] += 1
                return flight[0], "joined"
            future = self._pool.submit(fn)
            self._flights[key] = (future, now)
            self.stats["started"] += 1

        def finished(f: Future, key=key):
            with self._lock:
                self._flights.pop(key, None)
                if ttl > 0 and not f.cancelled() and f.exception() is None:
                    value, at = f.result(), time.monotonic()
                    # Nothing else ever removes an entry nobody asks for again, so storing one sweeps the expired.
                    for old in [k for k, (expires, _) in self._cache.items() if expires <= at]:
                        del self._cache[old]
                    # An empty answer is cached for a shorter time: "nothing yet" goes stale fastest.
                    self._cache[key] = (at + (ttl / 3 if empty(value) else ttl), value)
        future.add_done_callback(finished)
        return future, "started"

    def get(self, key: str, fn, ttl: float = 0.0, deadline: float | None = None, empty=lambda value: False):
        """Returns ('ready', value, how) or ('pending', None, how). An error in the read is raised."""
        future, how = self.start(key, fn, ttl, empty)
        try:
            return "ready", future.result(timeout=deadline), how
        except FutureTimeout:
            return "pending", None, how

    def age(self, key: str) -> float | None:
        with self._lock:
            flight = self._flights.get(key)
        return time.monotonic() - flight[1] if flight else None

    def cached(self) -> int:
        with self._lock:
            return len(self._cache)

    def drop(self, key: str) -> None:
        with self._lock:
            self._cache.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()
