"""Outlook links that open (``integrations.mail_links``) and the one POST the guard allows.

Boundaries: the guard accepts a ``translateExchangeIds`` POST only for restImmutableEntryId ->
restId with 1..1000 well-formed ids on a user object id (checked before I/O and again in the
sender); the link is built the way Graph builds its own ``webLink`` for a REST id; the sync
stores one row per captured message (N=1/10/60 and across a 1000 split), resumes after an
interruption without losing or repeating a row, and leaves capture rows untouched; the
link builder serves only the REST link, never the stored immutable-id link, and no link for
a message Graph could not translate. Evidence label: injected-transport.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from integrations import live_source_guard as guard
from integrations import mail_links
from integrations.live_source_guard import ReadOnlyGuardError
from operator_api import source_links

MB = "2fa886e4-3afa-47bc-8b5e-f8b9764281d5"
URL = f"https://graph.microsoft.com/v1.0/users/{MB}/translateExchangeIds"


def _imm(n: int) -> str:
    return "AAkALgAAAAAAHYQDEapmEc2byACqAC-EWg0A" + f"{n:08d}" + "-cgwAA"


def _body(ids, src="restImmutableEntryId", dst="restId", **extra):
    return json.dumps({"inputIds": ids, "sourceIdType": src, "targetIdType": dst, **extra}).encode()


class GuardTests(unittest.TestCase):
    def test_accepts_the_exact_shape(self):
        self.assertEqual(guard.check_translate_request(URL, _body([_imm(1)])), [_imm(1)])
        guard._refuse_non_read_send("POST", URL, _body([_imm(1)]))

    def test_refuses_everything_else(self):
        bad = [
            (URL, _body([_imm(1)], dst="immutableId")),
            (URL, _body([_imm(1)], src="restId", dst="restImmutableEntryId")),
            (URL, _body([_imm(1)], extra="x")),
            (URL, _body([])),
            (URL, _body([_imm(i) for i in range(1001)])),
            (URL, _body(["short"])),
            (URL, _body([_imm(1) + "/../x"])),
            (URL, b'{"inputIds":["' + _imm(1).encode() + b'"],"sourceIdType":"restId",'
                  b'"sourceIdType":"restImmutableEntryId","targetIdType":"restId"}'),
            (URL + "?x=1", _body([_imm(1)])),
            (f"https://graph.microsoft.com/v1.0/users/me/translateExchangeIds", _body([_imm(1)])),
            (f"https://graph.microsoft.com/v1.0/users/{MB}/sendMail", _body([_imm(1)])),
            (f"https://graph.microsoft.com/beta/users/{MB}/translateExchangeIds", _body([_imm(1)])),
        ]
        for url, body in bad:
            with self.assertRaises(ReadOnlyGuardError, msg=url):
                guard.check_translate_request(url, body)
        with self.assertRaises(ReadOnlyGuardError):
            guard._refuse_non_read_send("POST", URL, _body([_imm(1)], dst="immutableId"))
        with self.assertRaises(ReadOnlyGuardError):
            guard._refuse_non_read_send("POST", f"https://graph.microsoft.com/v1.0/users/{MB}/messages",
                                        _body([_imm(1)]))


class TransportTests(unittest.TestCase):
    def test_api_posts_only_the_checked_body_and_maps_answers(self):
        from integrations import graph_read
        from integrations.tests import test_capture_mail as tm
        seen = []

        def sender(method, url, headers, body, timeout, max_bytes):
            if "oauth2" in url:
                return 200, {}, json.dumps({"access_token": "t", "expires_in": 3600,
                                            "token_type": "Bearer"}).encode()
            seen.append((method, url, json.loads(body)))
            ids = seen[-1][2]["inputIds"]
            return 200, {}, json.dumps({"value": [
                {"sourceId": i, **({"targetId": "AAMk" + i[4:]} if k else {"errorDetails": {"code": "x"}})}
                for k, i in enumerate(ids) if k < len(ids) - 0] }).encode()

        api, _ = graph_read.build_graph(tm.ENV, sender=sender)
        out = api.translate_immutable_ids(MB, [_imm(1), _imm(2)])
        self.assertEqual(seen[0][0], "POST")
        self.assertEqual(out[_imm(1)], None)            # errorDetails: no target, no guess
        self.assertEqual(out[_imm(2)], "AAMk" + _imm(2)[4:])
        with self.assertRaises(ReadOnlyGuardError):
            api.translate_immutable_ids("me", [_imm(1)])
        self.assertEqual(len(seen), 1)                  # the refused call sent nothing


class LinkShape(unittest.TestCase):
    def test_matches_graph_own_weblink(self):
        # a REST id and the webLink Graph returned for it (live, 2026-12-02)
        rest = ("AAMkADQwN2Y4OGU4LTIwYTEtNDhlNS1iOTdhLTRjOTQwNzA5MzBlNABGAAAAAAD6UF4CWSjeT7xzc2eSX0sFBwBPi-2z6vy"
                "DRpWtvdkx3TN0AAAAAAEMAABPi-2z6vyDRpWtvdkx3TN0AADLT2CYAAA=")
        native = ("https://outlook.office365.com/owa/?ItemID=AAMkADQwN2Y4OGU4LTIwYTEtNDhlNS1iOTdhLTRjOTQwNzA5MzBlNA"
                  "BGAAAAAAD6UF4CWSjeT7xzc2eSX0sFBwBPi%2F2z6vyDRpWtvdkx3TN0AAAAAAEMAABPi%2F2z6vyDRpWtvdkx3TN0AADLT2CYAAA%3D"
                  "&exvsurl=1&viewmodel=ReadMessageItem")
        self.assertEqual(mail_links.rest_web_link(rest), native)


class FakeApi:
    """translate_immutable_ids over an in-memory map; ids in ``gone`` are not found. ``where``
    names a message's folder now: its REST id carries the folder (as Exchange's does)."""
    def __init__(self, gone=(), fail_after=None, where=None):
        self.calls, self.gone, self.fail_after = [], set(gone), fail_after
        self.where, self.ids = dict(where or {}), []

    def translate_immutable_ids(self, user, ids):
        if self.fail_after is not None and len(self.calls) >= self.fail_after:
            raise RuntimeError("throttled")
        assert 1 <= len(ids) <= 1000
        self.calls.append((user, len(ids)))
        self.ids.extend(ids)
        return {i: (None if i in self.gone else "AAMk" + i[4:] + self.where.get(i, "F1")) for i in ids}


def _capture(tmp: Path, n: int, mailboxes=(MB,)) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp / "capture.db")
    conn.execute("CREATE TABLE messages (version_id INTEGER PRIMARY KEY, l1_handle TEXT, mailbox_id TEXT,"
                 " message_id TEXT, record TEXT, superseded_at TEXT, folder_id TEXT, recorded_at TEXT)")
    k = 0
    for mb in mailboxes:
        for i in range(n):
            k += 1
            url = "https://outlook.office365.com/owa/?ItemID=" + _imm(i) + "&exvsurl=1&viewmodel=ReadMessageItem"
            conn.execute("INSERT INTO messages VALUES (?,?,?,?,?,NULL,'F1','2026-12-01T00:00:00Z')",
                         (k, f"graph-mail://{mb}/{_imm(i)}", mb, _imm(i), json.dumps({"original_url": url})))
    conn.commit()
    return conn


class SyncTests(unittest.TestCase):
    def test_cardinality_and_split(self):
        for n in (1, 10, 60, 2300):
            with tempfile.TemporaryDirectory() as d:
                tmp = Path(d)
                cap = _capture(tmp, n, mailboxes=(MB, "11111111-1111-1111-1111-111111111111"))
                store = mail_links.open_store(tmp, create=True)
                api = FakeApi()
                stats = mail_links.sync(api, cap, store)
                self.assertEqual(store.execute("SELECT count(*) FROM links").fetchone()[0], 2 * n)
                self.assertEqual(stats["translated"], 2 * n)
                self.assertTrue(all(c <= 1000 for _, c in api.calls))
                self.assertEqual(sum(c for _, c in api.calls), 2 * n)
                again = FakeApi()
                mail_links.sync(again, cap, store)
                self.assertEqual(again.calls, [])      # nothing repeated

    def test_resumes_after_interruption(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            cap = _capture(tmp, 2500)
            store = mail_links.open_store(tmp, create=True)
            with self.assertRaises(RuntimeError):
                mail_links.sync(FakeApi(fail_after=1), cap, store)
            self.assertEqual(store.execute("SELECT count(*) FROM links").fetchone()[0], 1000)
            mail_links.sync(FakeApi(), cap, store)
            self.assertEqual(store.execute("SELECT count(*) FROM links").fetchone()[0], 2500)
            self.assertEqual(cap.execute("SELECT count(*) FROM messages").fetchone()[0], 2500)

    def test_graph_busy_defers_that_mailbox_and_the_run_finishes(self):
        from integrations.http import SourceUnavailable

        class Busy(FakeApi):
            def translate_immutable_ids(self, user, ids):
                if user == MB:
                    raise SourceUnavailable("graph translateExchangeIds returned HTTP 503")
                return super().translate_immutable_ids(user, ids)

        other = "11111111-1111-1111-1111-111111111111"
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            cap = _capture(tmp, 20, mailboxes=(MB, other))
            store = mail_links.open_store(tmp, create=True)
            stats = mail_links.sync(Busy(), cap, store)       # no exception: the timer's run succeeds
            self.assertEqual(stats["deferred"], 1)
            self.assertEqual(stats["translated"], 20)          # the other mailbox went through
            mail_links.sync(FakeApi(), cap, store)             # the next run picks the busy one up
            self.assertEqual(store.execute("SELECT count(*) FROM links").fetchone()[0], 40)

    def test_not_found_has_no_link_and_new_rows_follow(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            cap = _capture(tmp, 3)
            store = mail_links.open_store(tmp, create=True)
            mail_links.sync(FakeApi(gone={_imm(1)}), cap, store)
            self.assertIsNone(mail_links.lookup(store, MB, _imm(1)))
            self.assertIsNotNone(mail_links.lookup(store, MB, _imm(0)))
            cap.execute("INSERT INTO messages VALUES (99,'graph-mail://x/new',?,?,'{}',NULL,'F1',"
                        "'2026-12-02T00:00:00Z')", (MB, _imm(50)))
            cap.commit()
            mail_links.sync(FakeApi(), cap, store)
            self.assertIsNotNone(mail_links.lookup(store, MB, _imm(50)))


def _move(cap: sqlite3.Connection, i: int, folder: str, at: str = "2026-12-16T03:41:23Z") -> None:
    """The capture's record of a move: the old version superseded, a new one in ``folder``."""
    vid = cap.execute("SELECT max(version_id) FROM messages").fetchone()[0] + 1
    cap.execute("UPDATE messages SET superseded_at=? WHERE message_id=? AND superseded_at IS NULL",
                (at, _imm(i)))
    url = "https://outlook.office365.com/owa/?ItemID=" + _imm(i) + "&exvsurl=1&viewmodel=ReadMessageItem"
    cap.execute("INSERT INTO messages VALUES (?,?,?,?,?,NULL,?,?)",
                (vid, f"graph-mail://{MB}/{_imm(i)}@v2", MB, _imm(i),
                 json.dumps({"original_url": url}), folder, at))
    cap.commit()


class MovedMessages(unittest.TestCase):
    """12-16 measure: 2 of 60 recent messages' links said "moved or deleted": both were moved
    after their REST id was translated, and the sync never translated them again."""

    def test_a_moved_message_is_translated_again_and_never_linked_stale(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            cap = _capture(tmp, 3)
            store = mail_links.open_store(tmp, create=True)
            mail_links.sync(FakeApi(), cap, store)
            _move(cap, 1, "F2")
            handle = f"graph-mail://{MB}/{_imm(1)}@v2"
            # moved, not yet synced: no link (the kept REST id is the old folder's)
            self.assertIsNone(source_links._mail_url(cap, handle, store))
            self.assertIsNotNone(source_links._mail_url(cap, f"graph-mail://{MB}/{_imm(0)}@ck", store))
            api = FakeApi(where={_imm(1): "F2"})
            stats = mail_links.sync(api, cap, store)
            self.assertEqual((stats["moved"], api.ids), (1, [_imm(1)]))   # only the moved one
            self.assertTrue(source_links._mail_url(cap, handle, store).endswith(
                "F2&exvsurl=1&viewmodel=ReadMessageItem"))

    def test_links_kept_before_folders_were_recorded_are_checked_once(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            cap = _capture(tmp, 60)
            # the 12-02 store: no folder column, every message translated in folder F1
            (tmp / mail_links.STORE_DIR).mkdir()
            old = sqlite3.connect(mail_links.store_path(tmp))
            old.executescript("CREATE TABLE links (mailbox_id TEXT NOT NULL, message_id TEXT NOT NULL,"
                              " rest_id TEXT, checked_at TEXT NOT NULL, PRIMARY KEY (mailbox_id, message_id))"
                              " WITHOUT ROWID; CREATE TABLE progress (k TEXT PRIMARY KEY, v TEXT NOT NULL);")
            old.executemany("INSERT INTO links VALUES (?,?,?,?)",
                            [(MB, _imm(i), "AAMk" + _imm(i)[4:] + "F1", "2026-12-02T17:36:49Z")
                             for i in range(60)])
            old.execute("INSERT INTO progress VALUES ('version_id', '60')")
            old.commit()
            old.close()
            for i in (7, 41):
                _move(cap, i, "F9")
            store = mail_links.open_store(tmp, create=True)
            api = FakeApi(where={_imm(7): "F9", _imm(41): "F9"})
            stats = mail_links.sync(api, cap, store)
            self.assertEqual(sorted(api.ids), sorted([_imm(7), _imm(41)]))
            self.assertEqual((stats["legacy_checked"], stats["legacy_moved"]), (60, 2))
            self.assertEqual(store.execute("SELECT count(*) FROM links").fetchone()[0], 60)
            self.assertEqual(store.execute("SELECT count(*) FROM links WHERE folder_id IS NULL")
                             .fetchone()[0], 0)
            for i in range(60):
                url = source_links._mail_url(cap, f"graph-mail://{MB}/{_imm(i)}@x", store)
                self.assertTrue(url.endswith(("F9" if i in (7, 41) else "F1")
                                             + "&exvsurl=1&viewmodel=ReadMessageItem"), i)
            again = FakeApi()
            mail_links.sync(again, cap, store)
            self.assertEqual(again.calls, [])      # checked once, nothing repeated


class LinkBuilder(unittest.TestCase):
    def test_serves_rest_link_never_the_stored_immutable_one(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            cap = _capture(tmp, 2)
            store = mail_links.open_store(tmp, create=True)
            mail_links.sync(FakeApi(gone={_imm(1)}), cap, store)
            store.close()
            ro = mail_links.open_store(tmp)
            handle = f"graph-mail://{MB}/{_imm(0)}@ck"
            url = source_links._mail_url(cap, handle, ro)
            self.assertIn("ItemID=AAMk", url)
            self.assertNotIn("ItemID=AAkA", url)
            # an untranslated or vanished message: no link, not the dead one
            self.assertIsNone(source_links._mail_url(cap, f"graph-mail://{MB}/{_imm(1)}@ck", ro))
            # no sidecar (fixture stores): the stored link, as before
            self.assertIn("ItemID=AAkA", source_links._mail_url(cap, handle, None))

    def test_batch_resolver_ignores_field_link_for_mail(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            (tmp / "mail-capture").mkdir()
            cap = _capture(tmp / "mail-capture", 1)
            cap.close()
            (tmp / "mail-capture" / "capture.db").stat()
            store = mail_links.open_store(tmp, create=True)
            cap = sqlite3.connect(tmp / "mail-capture" / "capture.db")
            mail_links.sync(FakeApi(), cap, store)
            store.close()
            handle = f"graph-mail://{MB}/{_imm(0)}@ck"
            got = source_links.resolve_external_links_batch(
                [{"handle": handle, "fields": {"webLink": "https://outlook.office365.com/owa/?ItemID=AAkAdead"}}],
                state_dir=tmp)
            self.assertIn("ItemID=AAMk", got[handle][0])
            self.assertEqual(got[handle][1], "Open in Outlook")


if __name__ == "__main__":
    unittest.main()
