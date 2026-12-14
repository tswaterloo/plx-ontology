"""Mail and the people exclusion after the owner's 2026-12-13 decision ("don't keep any
mail out"), and the Postgres removal of what the capture deletes.

A fake Graph that answers only the selected fields (as Graph does) holds a message the
mailbox owner sent with the excluded person in Bcc, its received copy in a second mailbox
and a control message. ``CaptureBccTests``: the capture stores all of them in every
mailbox, never holds one back and never purges one later (INT-018's Bcc purge is retired).
``JournalPurgeTests``: what a capture-store deletion journals (``purged_handles``) is
removed from Postgres and search by every delta cycle (``purge_journalled``), once, and a
Postgres it cannot read fails the cycle loudly. The retired CLI refuses every command
(``tests/test_people_capture.py``). Injected transport and a scratch Postgres.
"""

from __future__ import annotations

import contextlib
from contextlib import ExitStack
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Any
import unittest
from unittest import mock

from integrations import graph_read
from integrations.capture_mail import MailCapture, MailCaptureStore
from integrations.live_source_guard import BoundedBackoff
from integrations.tests import test_capture_mail as tm
from operating import host
from operating import mail_exclusion_purge as mp
from operating.tests import pg_testdb

EXCLUDED = tm.ENV["PLX_EXCLUDED_PEOPLE_OIDS"]
EXCLUDED_MAIL = "quiet.watcher@example-plx.com"
OLD_SELECT = graph_read._MAIL_SELECT.replace("bccRecipients,", "")


def bcc_graph() -> tm.FakeGraph:
    graph = tm.FakeGraph()
    graph.strict_select = True
    graph.users[EXCLUDED] = {"id": EXCLUDED, "userPrincipalName": EXCLUDED_MAIL,
                             "mail": EXCLUDED_MAIL, "proxyAddresses": [f"SMTP:{EXCLUDED_MAIL}"]}
    # Sent by mailbox A to B, the excluded person only in Bcc; B holds the received copy.
    graph.put(tm.BOX_A, "M-SENT", "CK-1", subject="Quarter plan", body="Plan attached.",
              attachments=[tm.file_attachment("ATT-S", b"plan bytes\n" * 4, "plan.txt")])
    sent = graph.messages[tm.BOX_A]["M-SENT"]
    sent["from"] = {"emailAddress": {"address": tm.UPN_A}}
    sent["toRecipients"] = [{"emailAddress": {"address": tm.UPN_B}}]
    sent["bccRecipients"] = [{"emailAddress": {"address": EXCLUDED_MAIL}}]
    graph.put(tm.BOX_B, "M-COPY", "CK-1", subject="Quarter plan", body="Plan attached.")
    copy = graph.messages[tm.BOX_B]["M-COPY"]
    copy["from"] = {"emailAddress": {"address": tm.UPN_A}}
    copy["internetMessageId"] = sent["internetMessageId"]
    graph.put(tm.BOX_A, "M-KEEP", "CK-1", subject="Freight", body="Truck at nine.")
    # sent by A with a colleague (not excluded) in Bcc: kept by every check
    graph.put(tm.BOX_A, "M-BCC-OK", "CK-1", subject="Pallets", body="Two pallets.")
    graph.messages[tm.BOX_A]["M-BCC-OK"].update(
        {"from": {"emailAddress": {"address": tm.UPN_A}},
         "bccRecipients": [{"emailAddress": {"address": tm.UPN_B}}]})
    return graph


def capture(state: Path, graph: tm.FakeGraph, env: dict = tm.ENV) -> dict:
    store = MailCaptureStore(state, clock=tm.Clock())
    try:
        api, _ = graph_read.build_graph(env, sender=graph, retry=BoundedBackoff(
            sleep=lambda s: None, jitter=lambda: 0.0))
        reader = graph_read.GraphMailReader(api, tm.capture_audience())
        run = MailCapture(store, reader, tm.CAPTURE, sleep=lambda s: None).run(tm.SCOPE)
        assert run["complete"], run
        return run
    finally:
        store.close()


class JournalPurgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.pop("PLX_WORKBENCH_API_KEY", None)
        cls.name, cls.dsn = pg_testdb.create_db()
        cls.addClassCleanup(pg_testdb.drop_db, cls.name)
        import psycopg
        from operating.pg import migrate
        with psycopg.connect(cls.dsn, autocommit=True) as pg:
            migrate.migrate(pg, values={"embed_model": "m", "embed_dim": 8})

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "state"
        self.graph = bcc_graph()
        with mock.patch.object(graph_read, "_MAIL_SELECT", OLD_SELECT):
            capture(self.state, self.graph)   # before the fix: Bcc never read
        with ExitStack() as stack:
            found = host.state_captures(self.state, stack,
                                        internal_domains=tm.SCOPE.internal_domains)
            host.build_projection(self.state, found)
        self.store_path = host.projection_path(self.state)
        from operating.pg import ontology_load
        ontology_load.load(self.store_path, self.dsn, workers=1, replace=True,
                           log=io.StringIO())
        self.handles = self.capture_handles()
        import psycopg
        with psycopg.connect(self.dsn) as pg:
            pg.execute("DELETE FROM search.chunks")
            for n, handle in enumerate(sorted(h for hs in self.handles.values() for h in hs)):
                pg.execute(
                    "INSERT INTO search.chunks (chunk_id, source_handle, object_id, kind, "
                    "header, body, content_sha, audience_key, authority, updated_at) VALUES "
                    "(%s, %s, NULL, 'mail', 'h', 'b', %s, 'mail:x', 1, now())",
                    (f"c{n}", handle, f"{n:064x}"))

    def capture_handles(self) -> dict[str, set[str]]:
        db = sqlite3.connect(self.state / "mail-capture" / "capture.db")
        try:
            found: dict[str, set[str]] = {}
            for mid, handle in db.execute("SELECT message_id, l1_handle FROM messages"):
                found.setdefault(mid, set()).add(handle)
            for mid, handle in db.execute(
                    "SELECT m.message_id, a.l1_handle FROM attachments a JOIN messages m ON "
                    "m.l1_handle = a.message_handle WHERE a.l1_handle IS NOT NULL"):
                found[mid].add(handle)
            return found
        finally:
            db.close()

    def cli(self, *argv: str, environ: dict = tm.ENV) -> tuple[int, dict]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = mp.main(list(argv), environ=environ, sender=self.graph)
        return code, json.loads(out.getvalue())

    def held(self) -> dict[str, Any]:
        """What each copy holds of each message: capture rows, SQLite and Postgres
        objects citing its handles, search chunks citing them."""
        import psycopg
        result = {}
        db = sqlite3.connect(self.state / "mail-capture" / "capture.db")
        store = sqlite3.connect(self.store_path)
        try:
            with psycopg.connect(self.dsn) as pg:
                for mid, handles in self.handles.items():
                    hs = sorted(handles)
                    marks = ",".join("?" * len(hs))
                    result[mid] = (
                        db.execute("SELECT count(*) FROM messages WHERE message_id=?",
                                   (mid,)).fetchone()[0],
                        store.execute("SELECT count(DISTINCT object_id) FROM object_versions "
                                      f"WHERE l1_handle IN ({marks})", hs).fetchone()[0],
                        pg.execute("SELECT count(DISTINCT object_id) FROM "
                                   "ontology.object_versions WHERE l1_handle = ANY(%s)",
                                   (hs,)).fetchone()[0],
                        pg.execute("SELECT count(*) FROM search.chunks WHERE source_handle "
                                   "= ANY(%s)", (hs,)).fetchone()[0])
        finally:
            db.close()
            store.close()
        return result

    def test_a_delta_cycle_removes_what_a_capture_run_withheld_at_once(self):
        """11-16: a capture run deleted two stored messages (journalled their handles) and
        Postgres served their objects for nine hours, till the daily purge. Each delta
        cycle now removes them (the journal stays),
        purges nothing twice, purges again what a layer projected before the capture
        purge brings back, and fails loudly when it cannot read Postgres."""
        from ontology import delta
        import psycopg

        def forget_marks() -> None:   # the class's database: the other tests count them
            with psycopg.connect(self.dsn) as pg:
                pg.execute("DELETE FROM ontology.load_state WHERE name LIKE "
                           "'purge:mail-exclusion:%%' OR name = %s", (mp.JOURNAL_MARK,))
        self.addCleanup(forget_marks)
        before = self.held()
        store = MailCaptureStore(self.state, clock=tm.Clock())
        try:   # a capture-store deletion (and its copy in B): what the journal records
            store.purge_messages([(tm.BOX_A, "M-SENT")])
        finally:
            store.close()
        journal = self.journal()
        self.assertEqual(journal, self.handles["M-SENT"] | self.handles["M-COPY"])
        environ = {"PLX_DELTA_PG": "1", "PLX_PG_DSN": self.dsn}

        def purges() -> int:
            with psycopg.connect(self.dsn) as pg:
                return pg.execute("SELECT count(*) FROM ontology.load_state WHERE name "
                                  "LIKE 'purge:mail-exclusion:%'").fetchone()[0]

        # Postgres not served: nothing to do
        self.assertIsNone(delta.exclusion_journal(self.state, {"PLX_PG_DSN": self.dsn}))
        first = delta.exclusion_journal(self.state, environ)
        self.assertEqual((first["journal"], first["pending"]), (len(journal), len(journal)))
        self.assertGreater(first["postgres"]["ontology.objects"], 0, first)
        after = self.held()
        for mid in ("M-SENT", "M-COPY"):   # Postgres and search at once; SQLite at the daily
            self.assertEqual(after[mid][0], 0)
            self.assertEqual(after[mid][2:], (0, 0))
            self.assertEqual(after[mid][1], before[mid][1])
        self.assertEqual(after["M-KEEP"], before["M-KEEP"])
        self.assertEqual(after["M-BCC-OK"], before["M-BCC-OK"])
        self.assertEqual(self.journal(), journal)
        # the next cycle: nothing new, no purge and no record
        recorded = purges()
        self.assertEqual(delta.exclusion_journal(self.state, environ),
                         {"journal": len(journal), "pending": 0})
        self.assertEqual(purges(), recorded)
        # a load of a store projected before the capture purge serves them again: the
        # next cycle finds the versions citing them and removes them again
        from operating.pg import ontology_load
        ontology_load.load(self.store_path, self.dsn, workers=1, replace=True,
                           log=io.StringIO())
        self.assertGreater(self.held()["M-SENT"][2], 0)
        again = delta.exclusion_journal(self.state, environ)
        self.assertNotIn("error", again, again)
        self.assertGreater(again["pending"], 0, again)
        self.assertEqual(self.held()["M-SENT"][2:], (0, 0))
        self.assertEqual(self.held()["M-COPY"][2], 0)
        self.assertEqual(self.held()["M-KEEP"], before["M-KEEP"])
        # Postgres unreadable: an error the cycle line reports (and its unit fails on)
        broken = delta.exclusion_journal(self.state, {
            "PLX_DELTA_PG": "1", "PLX_PG_DSN": self.dsn.replace(self.name, self.name + "x")})
        self.assertIn("error", broken)
        self.assertNotIn(self.name, json.dumps(broken))
        (self.state / "projection" / "delta").mkdir(parents=True, exist_ok=True)
        with mock.patch.object(delta, "build_delta", return_value={"status": "ok"}), \
                mock.patch.object(delta, "exclusion_journal", return_value=broken), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            code = delta.main(["run", "--state-dir", str(self.state)])
        self.assertEqual(code, 1)
        self.assertIn("PEOPLE EXCLUSION JOURNAL PURGE FAILED", err.getvalue())
        cycles = (self.state / "projection" / "delta" / "cycles.jsonl").read_text()
        line = json.loads(cycles.splitlines()[-1])
        self.assertTrue(line["error"].startswith("exclusion_purge_failed"), line)

    def journal(self) -> set[str]:
        db = sqlite3.connect(self.state / "mail-capture" / "capture.db")
        try:
            return {h for (h,) in db.execute("SELECT l1_handle FROM purged_handles")}
        finally:
            db.close()


def stored(state: Path) -> set[str]:
    db = sqlite3.connect(state / "mail-capture" / "capture.db")
    try:
        return {m for (m,) in db.execute("SELECT message_id FROM messages")}
    finally:
        db.close()


class CaptureBccTests(unittest.TestCase):
    """The capture itself: Bcc is selected and recorded, and decides nothing since
    2026-12-14 (owner 2026-12-13, "don't keep any mail out")."""

    def setUp(self):
        os.environ.pop("PLX_WORKBENCH_API_KEY", None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "state"

    def test_a_message_with_the_excluded_person_only_in_bcc_is_captured_everywhere(self):
        graph = bcc_graph()
        for _ in range(3):   # later runs purge nothing either
            capture(self.state, graph)
            self.assertEqual(stored(self.state), {"M-SENT", "M-COPY", "M-KEEP", "M-BCC-OK"})
        db = sqlite3.connect(self.state / "mail-capture" / "capture.db")
        self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT json_extract(record, '$.bcc') FROM messages "
                                    "WHERE message_id = 'M-SENT'").fetchone()[0],
                         json.dumps([EXCLUDED_MAIL]).replace(" ", ""))
        self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name="
                                    "'people_withheld'").fetchone()
                         and db.execute("SELECT 1 FROM people_withheld").fetchone())

    def test_a_listing_without_bcc_and_a_failed_full_read_store_the_listing(self):
        """A delta cursor stored before Bcc was selected lists messages without it; when
        the full read fails, the message is stored from the listing (its body unread and
        retried later), never held for who it might name."""
        graph = bcc_graph()
        graph.fail_get = {r".*/messages/M-SENT": 10**6}
        store = MailCaptureStore(self.state, clock=tm.Clock())
        try:
            api, _ = graph_read.build_graph(tm.ENV, sender=graph, retry=BoundedBackoff(
                sleep=lambda s: None, jitter=lambda: 0.0))
            reader = graph_read.GraphMailReader(api, tm.capture_audience())
            with mock.patch.object(graph_read, "_MAIL_SELECT", OLD_SELECT):
                run = MailCapture(store, reader, tm.CAPTURE, sleep=lambda s: None).run(tm.SCOPE)
        finally:
            store.close()
        self.assertIn("M-SENT", stored(self.state))
        self.assertEqual(sum(f["counts"].get("people_undecided", 0)
                             for b in run["mailboxes"] for f in b["folders"]), 0, run)
        graph.fail_get = {}
        for _ in range(2):
            capture(self.state, graph)
        self.assertEqual(stored(self.state), {"M-SENT", "M-COPY", "M-KEEP", "M-BCC-OK"})

    def test_a_later_exclusion_purges_nothing(self):
        earlier = {**tm.ENV, "PLX_EXCLUDED_PEOPLE_OIDS": "0e0e0e0e-0000-4000-8000-00000000e0e9"}
        graph = bcc_graph()
        capture(self.state, graph, earlier)
        self.assertEqual(stored(self.state), {"M-SENT", "M-COPY", "M-KEEP", "M-BCC-OK"})
        run = capture(self.state, graph)   # the person is excluded now
        self.assertEqual(run["purged"]["messages"], 0, run["purged"])
        self.assertEqual(stored(self.state), {"M-SENT", "M-COPY", "M-KEEP", "M-BCC-OK"})


if __name__ == "__main__":
    unittest.main()
