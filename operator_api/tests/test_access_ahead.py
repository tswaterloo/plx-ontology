"""An access decision never waits behind the page reads queued on the read workers
(``serving.access_run``). Reproduces 12-02 11:11 AM ET: the Assist jobs list waited 60.3 s
for the reader's markings behind page reads, holding its Assist connection, then showed its
pieces unchecked (``premise check: ... workbench_busy``).
Evidence label: ``isolated-fixture`` (a real ``Worker`` queue, made-up reader and grant)."""

from __future__ import annotations

from contextlib import contextmanager
import threading
from types import SimpleNamespace
import unittest

from operator_api import assist_jobs
from operator_api import backend as be

READER = SimpleNamespace(session=SimpleNamespace(principals=frozenset({"reader-x"})))


class View:
    def __init__(self, order=None):
        def grant():
            if order is not None:
                order.append("markings")
            return (lambda key: True), frozenset({"finance"})
        self.access = SimpleNamespace(grant=grant)

    @contextmanager
    def _request(self):
        yield

    def bind(self, session):
        pass

    def close(self):
        pass


class AccessAheadTests(unittest.TestCase):
    def _worker(self, order=None):
        worker = be.Worker(lambda session: View(order))
        thread = threading.Thread(target=worker.loop, daemon=True)
        thread.start()
        self.addCleanup(worker.stop)
        return worker

    def _busy_with_page_reads(self, worker, order, n=3):
        """The worker held by one read, ``n`` more page reads queued behind it."""
        release = threading.Event()
        started = threading.Event()

        def holding(view):
            started.set()
            release.wait(10)
            order.append("held read")
        futures = [worker.submit(READER, holding)]
        self.assertTrue(started.wait(5))
        for i in range(n):
            futures.append(worker.submit(READER, lambda view, i=i: order.append(f"page read {i}")))
        return release, futures

    def _markings_after_release(self, backend, release):
        got = {}
        asking = threading.Thread(target=lambda: got.setdefault(
            "held", assist_jobs._held(backend, READER)))
        asking.start()
        # the decision is queued (or running on its own worker) before the reads go on
        threading.Event().wait(0.2)
        release.set()
        asking.join(10)
        return got

    def test_the_markings_are_decided_before_the_queued_page_reads(self):
        order = []
        reads = self._worker(order)
        release, futures = self._busy_with_page_reads(reads, order)
        backend = SimpleNamespace(reads=reads, access_worker=None)
        got = self._markings_after_release(backend, release)
        for f in futures:
            f.result(timeout=10)
        self.assertEqual(got.get("held"), frozenset({"finance"}))
        self.assertEqual(order, ["held read", "markings", "page read 0", "page read 1",
                                 "page read 2"])

    def test_an_access_worker_decides_them_off_the_read_queue(self):
        reads, order = self._worker(), []
        release, futures = self._busy_with_page_reads(reads, order)
        access = self._worker()
        backend = SimpleNamespace(reads=reads, access_worker=access)
        got = {"held": assist_jobs._held(backend, READER)}   # the reads stay held meanwhile
        self.assertEqual(got["held"], frozenset({"finance"}))
        self.assertEqual(order, [])
        release.set()
        for f in futures:
            f.result(timeout=10)

    def test_a_stopped_access_worker_falls_to_the_read_queue_still_ahead(self):
        reads, order = self._worker(), []
        release, futures = self._busy_with_page_reads(reads, order, n=1)
        stopped = SimpleNamespace(stopped=threading.Event(), run=None)
        stopped.stopped.set()
        backend = SimpleNamespace(reads=reads, access_worker=stopped)
        got = self._markings_after_release(backend, release)
        for f in futures:
            f.result(timeout=10)
        self.assertEqual(got.get("held"), frozenset({"finance"}))


if __name__ == "__main__":
    unittest.main()
