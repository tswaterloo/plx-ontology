"""Several SharePoint roots walked at once within one capture run
(``integrations.capture_sharepoint``, module docstring: Walks at once). Plumbing only: which
roots walk and how each walk reads is the capture's; this decides how many run at once."""

from __future__ import annotations

import threading
from typing import Any, Callable

# At most this many roots walked at once; the capture CLI's default.
MOST_WALKS = 4


class ConcurrentWalks:
    """Several roots' walks at once within one run (``SharePointCapture.walk_width``).

    A walk spends its time waiting on Graph (live 12-16: ~1% of a core, ~5 requests a
    second), so one root at a time left six open walks ~1/6 of the walk phase each and the
    first walks of two OneDrives and VincePersonal could not finish (capture_current:
    sharepoint). Each walk runs on a walker thread with its own sibling capture
    (:meth:`SharePointCapture._walker`: its own store connection, slice and extraction),
    in the order the jobs were added (the scheduler's rank). How many run at once follows
    the source: at most ``walk_width``, and never more than half the shared read width
    (``ReadWidth.width``), which halves on every 429/503 the transport sees and grows back
    while Graph answers; at width 1 one walk runs. The reads of every walk share the one
    reader pool (``reads``), so what is in flight at once stays bounded as before.

    ``add(job, defer)``: ``job(walker, slices)`` runs a walk, ``slices`` the number of
    turns its share of the budget left is divided by (the jobs not started over the walks
    that may run at once); ``defer()`` stands in for a job the run's budget left unstarted.
    ``finish()`` waits for every job added; ``close()`` ends the walkers and folds what
    they counted into the capture. An error in a walk is raised by ``finish``."""

    def __init__(self, capture: "SharePointCapture") -> None:
        self.capture = capture
        self._cond = threading.Condition()
        self._pending: list[tuple[Callable[[Any, int], Any], Callable[[], Any]]] = []
        self._active = 0
        self._feeding = False
        self._threads: list[threading.Thread] = []
        self._errors: list[BaseException] = []
        self.widest = 0
        capture._walk_pools.append(self)

    def allowed(self) -> int:
        return max(1, min(self.capture.walk_width, self.capture.reads.width() // 2))

    def start(self) -> None:
        with self._cond:
            self._feeding = True
        for n in range(self.capture.walk_width):
            thread = threading.Thread(target=self._work, name=f"sp-walk-{n}", daemon=True)
            self._threads.append(thread)
            thread.start()

    def add(self, job: Callable[[Any, int], Any], defer: Callable[[], Any]) -> None:
        with self._cond:
            self._pending.append((job, defer))
            self._cond.notify_all()

    def finish(self) -> None:
        with self._cond:
            self._feeding = False
            self._cond.notify_all()
        for thread in self._threads:
            thread.join()
        self._threads = []
        if self._errors:
            error, self._errors = self._errors[0], []
            raise error

    def _work(self) -> None:
        walker: "SharePointCapture | None" = None   # this thread's own (SQLite: one thread)
        try:
            while True:
                with self._cond:
                    while True:
                        if self._errors:
                            return
                        if self._pending and self._active < self.allowed():
                            break
                        if not self._pending and not self._feeding:
                            return
                        self._cond.wait(1.0)
                    job, defer = self._pending.pop(0)
                    self._active += 1
                    self.widest = max(self.widest, self._active)
                    slices = max(1, -(-(len(self._pending) + self._active)
                                      // self.allowed()))
                try:
                    if self.capture._run_spent():
                        defer()
                        continue
                    if walker is None:
                        walker = self.capture._walker()
                    job(walker, slices)
                    if walker.throttle_hold:   # Graph holds the app: no walk starts after
                        self.capture.throttle_hold = True
                except BaseException as exc:  # noqa: BLE001 - raised by finish()
                    with self._cond:
                        self._errors.append(exc)
                finally:
                    with self._cond:
                        self._active -= 1
                        self._cond.notify_all()
        finally:
            if walker is not None:
                self._retire(walker)

    def _retire(self, walker: "SharePointCapture") -> None:
        """Fold what a walker counted into the capture and close it (on its own thread)."""
        capture = self.capture
        with capture._waits_lock:
            capture.retry_after_waits += walker.retry_after_waits
            capture.retry_after_seconds += walker.retry_after_seconds
            capture.throttle_hold = capture.throttle_hold or walker.throttle_hold
            capture._downloads_ok += walker._downloads_ok
            capture._reread_auth = capture._reread_auth or walker._reread_auth
        walker.close_extractors()
        walker.store.db.close()

    def close(self) -> None:
        """End the walkers (each folds its counts into the capture and closes its store
        connection and extraction processes on its own thread; idempotent)."""
        with self._cond:
            self._feeding = False
            self._cond.notify_all()
        for thread in self._threads:
            thread.join()
        self._threads = []
        if self in self.capture._walk_pools:
            self.capture._walk_pools.remove(self)
