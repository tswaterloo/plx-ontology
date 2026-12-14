"""The capture's purge deletes whole mailboxes only, never mail for who it names.

Owner 2026-12-13 ("don't keep any mail out"): ``MailCaptureStore.purge_withheld`` no longer
deletes a message whose sender or recipient is an excluded person, a copy remembered as
withheld (``people_withheld``) or mail to an address it cannot decide, and it holds no
address undecided. It still deletes a mailbox the guard excludes (none for the mail
capture's guard) or the HR / payroll deny list names. Until 2026-12-14 these tests held
the incremental address purge (mail-fast-1113), retired with it. The purge slot that
serializes the purge before any SQLite snapshot stays. Injected transport only (the fake
Graph of ``test_capture_mail_all_mailboxes``); synthetic ids and ``example-plx.com``
addresses. Evidence label: ``injected-transport``.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
import unittest
from unittest import mock

from integrations import capture_mail
from integrations.capture_mail import MailCaptureStore
from integrations.graph_read import withheld_message_key
from integrations.people_exclusion import PeopleExclusion
from integrations.tests import test_capture_mail as tm
from integrations.tests.test_capture_mail_all_mailboxes import (
    EXCLUDED, EXCLUDED_ALIAS, EXCLUDED_UPN, AllMailboxesCase, DirectoryGraph, oid)
from integrations.tests.test_capture_mail_exclusion_retroactive import OTHER_ENV, cc

OTHER = OTHER_ENV["PLX_EXCLUDED_PEOPLE_OIDS"]
ZERO = dict.fromkeys(capture_mail.PURGE_COUNTS, 0)


class _Api:
    """``get_pages`` over the fake directory's ``/users`` listing (complete)."""

    def __init__(self, graph: DirectoryGraph) -> None:
        self.users = [{"id": u["_listed_id"], "mail": u["mail"],
                       "userPrincipalName": u["userPrincipalName"],
                       "proxyAddresses": u["proxyAddresses"]} for u in graph.users.values()]

    def get_all_pages(self, url, **kw):
        return self.get_pages(url, **kw)

    def get_pages(self, url, **_kw):
        return list(self.users), {"complete": True}


class PurgeSlotTests(tm.CaptureCase):
    def test_wait_uses_remaining_budget_and_never_opens_a_mailbox_or_runs_a_purge(self):
        other = MailCaptureStore(self.state)
        self.addCleanup(other.close)
        with other.purge_slot(lambda: False) as first:
            self.assertTrue(first)
            with mock.patch.object(self.store, "purge_withheld") as purge:
                report = self.capture(budget_seconds=0).run(tm.SCOPE)
                self.assertTrue(report["purge_wait_cut"])
                self.assertFalse(report["complete"])
                self.assertEqual(report["incomplete_reasons"], [capture_mail.TIME_BUDGET])
                self.assertEqual(len(report["mailboxes"]), len(tm.SCOPE.mailboxes))
                self.assertTrue(all(not box["folders"] for box in report["mailboxes"]))
                purge.assert_not_called()
            self.assertFalse(self.store.db.in_transaction)
        # An exception releases the same file for the next process.
        with mock.patch.object(self.store, "purge_withheld", side_effect=MemoryError):
            with self.assertRaises(MemoryError):
                self.capture().run(tm.SCOPE)
        with other.purge_slot(lambda: True) as acquired:
            self.assertTrue(acquired)

    def test_wait_holds_no_sqlite_snapshot_and_rechecks_published_state(self):
        other = MailCaptureStore(self.state)
        self.addCleanup(other.close)
        holder = other.purge_slot(lambda: False)
        self.assertTrue(holder.__enter__())
        seen = []
        self.store.db.set_trace_callback(seen.append)

        def publish(_seconds):
            self.assertFalse(self.store.db.in_transaction)
            self.assertEqual(seen, [])
            with other.db:   # another process publishes while this one waits
                other.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)",
                                 (capture_mail._PURGE_STATE, "{}"))
            holder.__exit__(None, None, None)

        with mock.patch.object(capture_mail.time, "sleep", side_effect=publish) as wait:
            with self.store.purge_slot(lambda: False) as acquired:
                self.assertTrue(acquired)
                self.assertIsNotNone(self.store.db.execute(
                    "SELECT 1 FROM meta WHERE key=?", (capture_mail._PURGE_STATE,)).fetchone())
            wait.assert_called_once()
        self.store.db.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaisesRegex(capture_mail.CaptureError, "mail_purge_inside_transaction"):
                with self.store.purge_slot(lambda: False):
                    self.fail("waited while holding the SQLite writer")
        finally:
            self.store.db.rollback()


class MailboxOnlyPurgeTests(AllMailboxesCase):
    def setUp(self) -> None:
        super().setUp()
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for name in ("PLX_EXCLUDED_PEOPLE_OIDS", "PLX_EXCLUDED_PEOPLE_FILE"):
            os.environ.pop(name, None)
        self.graph = DirectoryGraph(members=8)
        cc(self.graph, oid(1), "M-cc-old", copy=[EXCLUDED_ALIAS])
        cc(self.graph, oid(2), "M-plain", to=["box1@example-plx.com"])
        code, report = self.main(self.graph, "--runs", "1", environ=OTHER_ENV)
        self.assertEqual(code, 0, report)

    # ------------------------------------------------------------------ helpers

    def guard(self, *ids: str, cls: type = PeopleExclusion) -> PeopleExclusion:
        people = cls(ids)
        people.bind(_Api(self.graph))
        return people

    def capture_guard(self, *ids: str) -> PeopleExclusion:
        """The mail capture's own guard (``people_capture.capture_guard``), bound."""
        from integrations.people_capture import IncludingExclusion
        return self.guard(*ids, cls=IncludingExclusion)

    def raw(self, sql: str, *params) -> list:
        db = sqlite3.connect(self.state / "mail-capture" / "capture.db")
        try:
            with db:
                return db.execute(sql, params).fetchall()
        finally:
            db.close()

    def purge(self, people: PeopleExclusion) -> tuple[dict, list[str]]:
        """One purge; the statements it ran that read message records with no
        ``version_id`` bound (a read of every record)."""
        store = MailCaptureStore(self.state)
        seen: list[str] = []
        store.db.set_trace_callback(seen.append)
        try:
            with store.purge_slot(lambda: False):
                counts = store.purge_withheld(people)
        finally:
            store.db.set_trace_callback(None)
            store.close()
        whole = [s for s in seen if "FROM messages" in s and "record" in s
                 and "version_id >" not in s and "version_id=" not in s
                 and "l1_handle" not in s and "temp.copy_pairs" not in s]
        return counts, whole

    def plant(self, message_id: str, address: str) -> None:
        """Rewrite a stored record below the purge's mark to name ``address`` (by SQL, as
        nothing in the capture does): what an incremental purge must not look at."""
        [(record,)] = self.raw("SELECT record FROM messages WHERE message_id=?", message_id)
        value = json.loads(record)
        value["cc"] = [*value.get("cc", []), address]
        self.raw("UPDATE messages SET record=? WHERE message_id=?", json.dumps(value),
                 message_id)

    def stored(self, message_id: str) -> int:
        return self.raw("SELECT COUNT(*) FROM messages WHERE message_id=?", message_id)[0][0]

    # ------------------------------------------------------------------ tests

    def test_mail_naming_an_excluded_person_is_never_purged_and_nothing_is_held(self):
        self.raw("CREATE TABLE IF NOT EXISTS people_withheld (message_key TEXT PRIMARY KEY, "
                 "withheld_at TEXT NOT NULL)")
        [(imid,)] = self.raw("SELECT json_extract(record, '$.internet_message_id') FROM "
                             "messages WHERE message_id='M-plain'")
        self.raw("INSERT INTO people_withheld VALUES (?, '2026-12-01')",
                 withheld_message_key(imid))   # remembered before 2026-12-14
        self.raw("CREATE TABLE IF NOT EXISTS undecided_addresses (address TEXT PRIMARY KEY, "
                 "since TEXT NOT NULL, checked_at TEXT NOT NULL)")
        self.raw("INSERT INTO undecided_addresses VALUES ('list@example-plx.com', "
                 "'2026-12-01', '2026-12-01')")
        self.plant("M-plain", EXCLUDED_UPN)
        for people in (self.capture_guard(EXCLUDED), self.guard(OTHER)):
            counts, _whole = self.purge(people)
            self.assertEqual(counts, ZERO)
        # a guard that excludes the person deletes their own mailbox only
        counts, _whole = self.purge(self.guard(EXCLUDED))
        self.assertEqual(counts["mailboxes"], 1)
        self.assertEqual(self.stored("M-cc-old"), 1)
        self.assertEqual(self.stored("M-plain"), 1)
        self.assertEqual(self.raw("SELECT COUNT(*) FROM undecided_addresses"), [(0,)])
        self.assertEqual(self.raw("SELECT COUNT(*) FROM people_withheld"), [(1,)])

    def test_an_excluded_persons_own_mailbox_is_the_only_people_purge(self):
        # a guard that excludes a captured mailbox's owner (never the mail capture's own
        # guard, which excludes no one) still deletes that mailbox whole
        boxes = [b for (b,) in self.raw("SELECT DISTINCT mailbox_id FROM messages")]
        self.assertIn(oid(1), boxes)
        counts, _whole = self.purge(self.guard(oid(1)))
        self.assertGreater(counts["messages"], 0)
        self.assertEqual(self.stored("M-cc-old"), 0)
        self.assertEqual(self.stored("M-plain"), 1)
        from integrations.people_capture import capture_guard
        before = self.raw("SELECT COUNT(*) FROM messages")
        self.assertEqual(self.purge(capture_guard({"PLX_EXCLUDED_PEOPLE_OIDS": oid(2)}))[0],
                         ZERO)
        self.assertEqual(self.raw("SELECT COUNT(*) FROM messages"), before)

    def test_n_1_10_60_messages_naming_the_person_are_all_kept(self):
        [(row,)] = self.raw("SELECT version_id FROM messages WHERE message_id='M-plain'")
        self.plant("M-plain", EXCLUDED_UPN)
        total = 0
        for n in (1, 10, 60):
            with self.subTest(n=n):
                for k in range(n):
                    self.raw(
                        "INSERT INTO messages (l1_handle, mailbox_id, message_id, "
                        "change_key, folder_id, record, digest, body_status, recorded_at, "
                        "last_seen_at) SELECT l1_handle || ?, mailbox_id, ?, change_key, "
                        "folder_id, record, digest, body_status, recorded_at, last_seen_at "
                        "FROM messages WHERE version_id=?", f"-{n}-{k}", f"M-new-{n}-{k}",
                        row)
                total += n
                started = time.monotonic()
                counts, _whole = self.purge(self.capture_guard(EXCLUDED))
                self.assertLess(time.monotonic() - started, 30)
                self.assertEqual(counts, ZERO)
                self.assertEqual(self.raw("SELECT COUNT(DISTINCT message_id) FROM messages "
                                          "WHERE message_id LIKE 'M-new-%'"), [(total,)])
        self.assertEqual(total, 71)


if __name__ == "__main__":
    unittest.main()
