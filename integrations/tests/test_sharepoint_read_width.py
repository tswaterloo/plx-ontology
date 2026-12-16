"""A SharePoint walk reads several listed children at once (``integrations.read_width``;
``capture_sharepoint`` module docstring, Reading ahead) over the injected Graph transport
of ``test_capture_sharepoint``. No network, no credentials. Evidence: injected-transport."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from integrations.capture_sharepoint import SharePointCaptureStore
from integrations.read_width import ReadWidth
from integrations.tests.test_capture_sharepoint import (SP_HOST, CaptureCase, Clock, FakeDrive,
                                                        scope, seeded_drive)


class ReadWidthTests(CaptureCase):
    """A walk reads several listed children at once (module docstring, Reading ahead):
    live 12-16 it waited on Graph one request at a time at 1% of a core."""

    def big_folder(self, drive: FakeDrive, size: int) -> list[str]:
        drive.folder("01BIG", "Big", parent="01AOS")
        ids = [f"01BIG{n:03d}" for n in range(size)]
        for n, iid in enumerate(ids):   # each its own reader and bytes
            drive.file(iid, f"b{n}.txt", "01BIG", b"big %d" % n, mime="text/plain",
                       acl=(f"user{n}@example-plx.com",))
        return ids

    def current(self, store: SharePointCaptureStore) -> list[tuple]:
        return [(r["item_id"], r["etag"], r["path"], r["content_sha256"], r["text_status"],
                 json.loads(r["source_acl"])["identities"])
                for r in store.db.execute("SELECT * FROM items WHERE superseded_at IS NULL "
                                          "ORDER BY item_id")]

    def streams_left(self, store: SharePointCaptureStore) -> list[str]:
        return [p.name for p in store.blobs.glob(".stream.*")]

    def test_children_read_at_once_are_recorded_as_one_at_a_time_records_them(self):
        # N=1/10/60 new files of one folder, each with its own reader: the store holds
        # the same versions, bytes, texts and permissions whether the walk reads one child
        # at a time or four at once; at once really overlaps reads, each file's bytes are
        # read once and no streamed file is left behind.
        for size in (1, 10, 60):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as tmp:
                results = []
                for reads in (None, ReadWidth(most=4, start=4)):
                    self.drive = seeded_drive()
                    ids = self.big_folder(self.drive, size)
                    lock, busy, most = threading.Lock(), [0], [0]
                    plain = self.drive

                    def overlapping(*args, plain=plain, lock=lock, busy=busy, most=most):
                        with lock:
                            busy[0] += 1
                            most[0] = max(most[0], busy[0])
                        try:
                            time.sleep(0.002)
                            return plain(*args)
                        finally:
                            with lock:
                                busy[0] -= 1

                    self.drive = overlapping
                    store = SharePointCaptureStore(Path(tmp) / f"state-{reads is None}",
                                                   clock=Clock())
                    self.store, kept = store, self.store
                    try:
                        run = self.capture(reads=reads).run(scope())
                        self.assertTrue(run["complete"], run)
                        results.append(self.current(store))
                        self.assertEqual(self.streams_left(store), [])
                        downloads = [u for _m, u in plain.calls if SP_HOST in urlsplit(u).netloc]
                        self.assertEqual(len(downloads), len(set(downloads)))
                        self.assertEqual(len(downloads), size + 3)   # each file's once
                        for row in results[-1]:
                            if row[0] in ids:   # each file holds its own reader only
                                self.assertEqual(row[5], [f"user{ids.index(row[0])}"
                                                          "@example-plx.com"])
                        if reads is not None and size > 1:
                            self.assertGreater(most[0], 1)
                    finally:
                        store.close()
                        self.store = kept
                self.assertEqual(results[0], results[1])

    def test_a_cut_with_children_read_ahead_loses_and_repeats_no_file(self):
        # A budget that ends while reads are in flight (each download one second): the
        # children read ahead of the cut are neither recorded nor counted, their streamed
        # files removed, and later runs end with every file current exactly once.
        for size in (1, 10, 60):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as tmp:
                self.drive = seeded_drive()
                ids = self.big_folder(self.drive, size)
                store = SharePointCaptureStore(Path(tmp) / "state", clock=Clock())
                self.store, kept = store, self.store
                try:
                    for _run in range(size + 5):
                        run = self.capture(reads=ReadWidth(most=4, start=4),
                                           budget_seconds=4,
                                           monotonic=self.drive.downloads).run(scope())
                        self.assertEqual(self.streams_left(store), [])
                        if run["complete"]:
                            break
                    self.assertTrue(run["complete"], run)
                    rows = store.db.execute(
                        "SELECT item_id, COUNT(*) FROM items GROUP BY item_id").fetchall()
                    self.assertEqual({r[0]: r[1] for r in rows if r[0] in ids},
                                     {iid: 1 for iid in ids})
                    self.assertEqual([r[0] for r in self.current(store) if r[0] in ids], ids)
                finally:
                    store.close()
                    self.store = kept

    def test_a_throttled_answer_halves_how_many_children_are_read_at_once(self):
        # Graph answers one permission read 429 (Retry-After 0): the width halves at
        # once and the walk still records every file with its permissions.
        ids = self.big_folder(self.drive, 10)
        plain, refused = self.drive, []

        def throttling(method, url, *rest):
            if url.split("?")[0].endswith("/permissions") and not refused:
                refused.append(url)
                return 429, {"Retry-After": "0"}, b'{"error": {"code": "throttled"}}'
            return plain(method, url, *rest)

        self.drive = throttling
        capture = self.capture()
        capture.reads = reads = ReadWidth(most=4, start=4,
                                          throttled=self.transport.throttled_total)
        run = capture.run(scope())
        self.assertTrue(run["complete"], run)
        self.assertEqual((len(refused), reads.narrowed), (1, 1))
        self.assertLessEqual(reads.width(), 2)
        self.assertEqual([r[0] for r in self.current(self.store) if r[0] in ids], ids)

    def test_a_run_removes_the_streams_a_killed_capture_left_and_only_those(self):
        # A capture killed mid-download leaves its .stream.<pid>.<thread>.<n>.tmp behind.
        dead, mine = os.getpid(), os.getpid()
        while True:   # a pid no process holds
            dead += 7919
            try:
                os.kill(dead, 0)
            except ProcessLookupError:
                break
            except OSError:
                continue
        self.store.blobs.mkdir(parents=True, exist_ok=True)
        left = self.store.blobs / f".stream.{dead}.1.0.tmp"
        own = self.store.blobs / f".stream.{mine}.1.0.tmp"
        left.write_bytes(b"partial")
        own.write_bytes(b"in flight")
        self.assertTrue(self.capture().run(scope())["complete"])
        self.assertEqual((left.exists(), own.exists()), (False, True))


if __name__ == "__main__":
    unittest.main()
