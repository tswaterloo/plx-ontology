"""How many of a listing's children a capture reads at once, set by the source itself.

A SharePoint walk spends almost all of its time waiting on Graph, one request at a time:
live 2026-12-16 the estate capture used 1% of a core while it read ~4 requests a second
(31,933 requests in a 7,700 s run), about 0.27 s per item permission read and ~1.3 s per
new file (permissions, download, metadata check). Whether Graph allows more at once is
the application's own resource budget, which no constant here can know, so the source
decides (additive increase, multiplicative decrease, the TCP rule):

* the width starts at ``start`` and grows by one after every ``grow_after`` seconds in
  which the transport saw no throttled answer, up to ``most``;
* a throttled answer (HTTP 429 or 503, counted by the guarded transport for every request
  of the process) halves it, at least 1, and restarts the clock; while the shared
  throttle (``graph_throttle``) holds the app nothing is sent anyway.

So where Graph has room the walk reads ``most`` children at once, and where it is at its
limit the walk is back to one at a time, never slower than the sequential walk was by
more than the one burst that drew the throttle. Plumbing only: the width never decides
what is read, only how many reads are in flight. ``ReadWidth.inline()`` reads one at a
time on the caller's thread (no pool: the walk as it was).
"""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
import threading
import time
from typing import Any, Callable

# At most this many reads in flight: the guarded transport's secret registry holds the
# client secret, the token and one download URL per read in flight (bound 16).
MOST = 8
START = 4
GROW_AFTER_SECONDS = 60.0


class ReadWidth:
    """A pool of ``most`` reader threads and the width of reads it may have in flight."""

    def __init__(self, *, most: int = MOST, start: int = START,
                 throttled: Callable[[], int] | None = None,
                 grow_after: float = GROW_AFTER_SECONDS,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if isinstance(most, bool) or not isinstance(most, int) or not 1 <= most <= MOST:
            raise ValueError(f"most must be 1..{MOST}")
        if isinstance(start, bool) or not isinstance(start, int) or not 1 <= start <= most:
            raise ValueError("start must be 1..most")
        self.most = most
        self._width = start
        self._throttled = throttled
        self._grow_after = float(grow_after)
        self._clock = clock
        self._lock = threading.Lock()
        self._seen = throttled() if throttled is not None else 0
        self._since = clock()
        self._pool: ThreadPoolExecutor | None = None
        # What the run reports: the widest it read, and how often the source pushed back.
        self.widest = start
        self.narrowed = 0

    @classmethod
    def inline(cls) -> "ReadWidth":
        return cls(most=1, start=1)

    def width(self) -> int:
        """Reads that may be in flight now (asked before each new read)."""
        with self._lock:
            now = self._clock()
            seen = self._throttled() if self._throttled is not None else self._seen
            if seen > self._seen:
                self._seen = seen
                self._width = max(1, self._width // 2)
                self._since = now
                self.narrowed += 1
            elif self._width < self.most and now - self._since >= self._grow_after:
                self._width += 1
                self._since = now
                self.widest = max(self.widest, self._width)
            return self._width

    def submit(self, call: Callable[[], Any]) -> Future:
        """``call`` on a reader thread; with ``most`` 1, on the caller's thread at once."""
        if self.most == 1:
            done: Future = Future()
            try:
                done.set_result(call())
            except BaseException as exc:   # handed back where the caller reads it
                done.set_exception(exc)
            return done
        with self._lock:
            if self._pool is None:
                self._pool = ThreadPoolExecutor(self.most, thread_name_prefix="sp-read")
            pool = self._pool
        return pool.submit(call)

    def close(self) -> None:
        with self._lock:
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=True)
