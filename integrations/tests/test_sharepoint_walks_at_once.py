"""Several SharePoint libraries walked at once (``capture_sharepoint._ConcurrentWalks``) and a
walk that keeps its position as it goes (``WALK_CHECKPOINT_SECONDS``), over the injected
Graph transports of ``test_capture_sharepoint`` and ``test_capture_sharepoint_estate``.
No network, no credentials. Evidence: injected-transport.

12-16 live: six open walks shared the walk phase one library at a time (~7-minute turns),
the first walks of two OneDrives and VincePersonal could not finish, and the ingest
restarted 7 times in a day (capture_current:sharepoint)."""

from __future__ import annotations

from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib.parse import unquote
import re

from integrations import capture_sharepoint as cs
from integrations.capture_sharepoint import SharePointCaptureStore
from integrations.read_width import ReadWidth
from integrations.tests import test_capture_sharepoint as ts
from integrations.tests import test_capture_sharepoint_estate as te


def estate_with_onedrives(n: int) -> te.EstateDrive:
    """The estate fake plus ``n`` more OneDrive libraries on the personal site, each with a
    folder and two files of its own."""
    personal = {te.PERSONAL_DRIVE: te.personal_drive()}
    for k in range(n):
        drive = te.personal_drive()
        drive.file(f"01EXTRA{k:03d}", f"extra {k}.txt", "01NOTES", b"extra %d" % k,
                   mime="text/plain", acl=(te.OWNER,))
        personal[f"b!onedrive-{k:03d}"] = drive
    libraries = dict(te.LIBRARIES)
    libraries[te.PERSONAL_SITE] = [(d, "Documents") for d in personal]
    return te.EstateDrive(personal=personal, libraries=libraries)


def _scope_all_libraries():
    return te.CaptureScope([], discover={"max_depth": 4, "max_folders": 50,
                                         "max_libraries_per_site": 200,
                                         "exclude": [{"site": "HR"}, {"library": "Site Assets"}]})


class WalksAtOnceTests(te.EstateCase):

    def current(self, store: SharePointCaptureStore) -> list[tuple]:
        return [tuple(r) for r in store.db.execute(
            "SELECT drive_id, item_id, etag, path, content_sha256, text_status, source_acl "
            "FROM items WHERE superseded_at IS NULL ORDER BY drive_id, item_id")]

    def test_libraries_walk_at_once_and_record_what_one_at_a_time_records(self):
        # N=1/10/60 more libraries: walked four at once they overlap (several drives read
        # in the same moment), every file of every library is recorded exactly once, and
        # the store holds what the one-at-a-time walk records.
        for n in (1, 10, 60):
            with self.subTest(n=n):
                results = []
                for width in (1, 4):
                    with tempfile.TemporaryDirectory() as tmp:
                        fake = estate_with_onedrives(n)
                        lock, busy, most = threading.Lock(), {}, [0]

                        def overlapping(method, url, *rest, fake=fake, lock=lock,
                                        busy=busy, most=most):
                            drive = re.search(r"/drives/([^/?]+)", unquote(url))
                            key = drive[1] if drive else None
                            with lock:
                                if key:
                                    busy[key] = busy.get(key, 0) + 1
                                    most[0] = max(most[0], len(busy))
                            try:
                                time.sleep(0.001)
                                return fake(method, url, *rest)
                            finally:
                                with lock:
                                    if key:
                                        busy[key] -= 1
                                        if not busy[key]:
                                            del busy[key]

                        self.drive = overlapping
                        store = SharePointCaptureStore(Path(tmp) / "state", clock=ts.Clock())
                        self.store, kept = store, self.store
                        try:
                            capture = self.capture(reads=ReadWidth(most=8, start=8),
                                                   walk_width=width, budget_seconds=3600)
                            # every OneDrive is a library of the one personal site here: the
                            # per-site bound holds them all
                            run = capture.run(_scope_all_libraries())
                            planned = [t for t in run["targets"] if t.get("discovered")]
                            self.assertGreaterEqual(len(planned), n + 1)
                            rows = self.current(store)
                            results.append(rows)
                            once = store.db.execute(
                                "SELECT item_id, drive_id, COUNT(*) FROM items "
                                "GROUP BY drive_id, item_id HAVING COUNT(*) > 1").fetchall()
                            self.assertEqual(once, [])
                            extra = {r[1] for r in rows if r[1].startswith("01EXTRA")}
                            self.assertEqual(extra, {f"01EXTRA{k:03d}" for k in range(n)})
                            self.assertEqual(store.db.execute(
                                "SELECT COUNT(*) FROM walk_positions").fetchone()[0], 0)
                            if width > 1 and n > 1:
                                self.assertGreater(most[0], 1, "walks did not overlap")
                            self.assertEqual(capture._walk_pools, [])
                        finally:
                            store.close()
                            self.store = kept
                self.assertEqual(results[0], results[1])

    def test_throttling_narrows_walks_to_one_at_a_time(self):
        # Graph's 429s halve the shared read width; at width 1 no second walk starts.
        capture = self.capture(reads=ReadWidth(most=8, start=1), walk_width=4,
                               budget_seconds=3600)
        pool = cs._ConcurrentWalks(capture)
        self.assertEqual(pool.allowed(), 1)
        capture.reads = ReadWidth(most=8, start=8)
        self.assertEqual(pool.allowed(), 4)
        pool.close()
        with self.assertRaises(cs.CaptureError):
            self.capture(walk_width=cs.MOST_WALKS + 1)


class Killed(BaseException):
    """A run ended at once (a kill), past any save the walk makes when it is cut."""


class WalkCheckpointTests(ts.CaptureCase):

    def many_folders(self, size: int) -> list[str]:
        self.names = {"01AOS": "AOs", "01LOTS": "Lots", "01QUALITY": "Quality"}
        ids = []
        for k in range(size):
            self.drive.folder(f"01F{k:03d}", f"F{k}", parent="01AOS")   # under the root
            self.names[f"01F{k:03d}"] = f"F{k}"
            self.drive.file(f"01G{k:03d}", f"g{k}.txt", f"01F{k:03d}", b"g %d" % k,
                            mime="text/plain", acl=(ts.RICARDO,))
            ids.append(f"01G{k:03d}")
        return ids

    def listings(self, start: int = 0) -> list[str]:
        calls = getattr(self.drive, "calls", None) or self.plain_calls
        return [unquote(u) for _m, u in calls[start:] if "/children" in u]

    def folder_of(self, url: str) -> str | None:
        """The folder a listing reads: its name (the fake's ids map to names below)."""
        by_id = re.search(r"/items/([^/]+)/children", url)
        if by_id:
            return self.names.get(by_id[1], by_id[1])
        by_path = re.search(r"/root:(/[^:]*):/children", url)
        return by_path[1].rstrip("/").split("/")[-1] if by_path else None

    def test_a_killed_walk_resumes_where_it_last_kept_its_position(self):
        # N=1/10/60 folders: the walk keeps its position at folder ends; a run killed in
        # the middle (no cut, nothing saved at its end) resumes from there, lists no folder
        # it had finished again, and records every file once.
        for size in (1, 10, 60):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as tmp:
                self.drive = ts.seeded_drive()
                ids = self.many_folders(size)
                store = SharePointCaptureStore(Path(tmp) / "state", clock=ts.Clock())
                self.store, kept = store, self.store
                try:
                    plain, listed = self.drive, []
                    self.plain_calls = plain.calls

                    def killing(method, url, *rest):
                        if "/children" in url:
                            listed.append(url)
                            if len(listed) == max(2, (size + 2) // 2):
                                raise Killed()
                        return plain(method, url, *rest)

                    self.drive = killing
                    with mock.patch.object(cs, "WALK_CHECKPOINT_SECONDS", 0.0), \
                            self.assertRaises(Killed):
                        self.capture().run(ts.scope(max_folders=200))
                    position = store.walk_position(ts.DRIVE, ts.QUALITY_FOLDER)
                    self.assertIsNotNone(position, "no position kept before the kill")
                    done = position["folders_listed"]
                    self.assertGreater(done, 0)
                    left = {f["path"].rstrip("/").split("/")[-1] for f in position["queue"]}
                    before = {self.folder_of(u) for u in self.listings(0)}
                    finished = before - left - {None}
                    self.assertTrue(finished)
                    self.drive = plain
                    start = len(plain.calls)
                    run = self.capture().run(ts.scope(max_folders=200))
                    self.assertTrue(run["complete"], run)
                    again = {self.folder_of(u) for u in self.listings(start)}
                    # no folder the walk had finished before the kill is listed again
                    self.assertEqual(finished & again, set())
                    rows = store.db.execute(
                        "SELECT item_id, COUNT(*) FROM items GROUP BY item_id").fetchall()
                    self.assertEqual({r[0]: r[1] for r in rows if r[0] in ids},
                                     {i: 1 for i in ids})
                    self.assertIsNone(store.walk_position(ts.DRIVE, ts.QUALITY_FOLDER))
                finally:
                    store.close()
                    self.store = kept

    def test_a_walk_that_ends_in_one_run_leaves_no_position(self):
        self.many_folders(5)
        with mock.patch.object(cs, "WALK_CHECKPOINT_SECONDS", 0.0):
            run = self.capture().run(ts.scope(max_folders=200))
        self.assertTrue(run["complete"], run)
        self.assertIsNone(self.store.walk_position(ts.DRIVE, ts.QUALITY_FOLDER))


if __name__ == "__main__":
    unittest.main()
