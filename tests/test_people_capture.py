"""No mail is kept out of the mail capture (owner 2026-12-13, "don't keep any mail out"):
whatever ``PLX_CAPTURE_PEOPLE`` says, a mail capture opens the excluded people's mailboxes
and keeps mail they send or receive, recording their addresses offline as before (the
people set decides who reads it after capture: their own mailbox the owner alone). No
message is dropped or held back for who it names (an excluded person, an address the guard
cannot decide), a remembered withheld message (``people_withheld``) is neither refused nor
purged, and an attachment carrying such mail is stored. A list that does not load still
captures nothing; a OneDrive stays refused; a live (non-capture) reader still refuses to
open an excluded person's own mailbox but returns other people's mail naming them. The
re-capture plan counts what the capture held back before. Their own mail stays out of
style mining (``StyleMiningBarTests``). Evidence label: injected-transport (the capture
tests' in-process FakeGraph, made-up ids and addresses)."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from integrations import graph_read
from integrations.capture_mail import MailCapture, MailCaptureStore
from integrations.graph_read import GraphMailReader, withheld_message_key
from integrations.live_source_guard import BoundedBackoff
from integrations.people_capture import IncludingExclusion, capture_guard

INCLUDE_ENV = "PLX_CAPTURE_PEOPLE"   # the retired switch: decides nothing any more
from integrations.people_exclusion import (ExclusionUnavailable, PeopleExcluded,
                                           PeopleExclusion, address_digest)
from integrations.tests.test_capture_mail import (BOX_A, BOX_B, CAPTURE, ENV, SCOPE, UPN_B,
                                                   Clock, FakeGraph, capture_audience)

EXCLUDED_B = {**ENV, "PLX_EXCLUDED_PEOPLE_OIDS": BOX_B}   # the finance mailbox's owner
NOBACKOFF = BoundedBackoff(sleep=lambda s: None, jitter=lambda: 0.0)


def world():
    graph = FakeGraph()
    graph.put(BOX_A, "MSG-CC", "CK-1", subject="Copied to the excluded person")
    graph.messages[BOX_A]["MSG-CC"]["ccRecipients"] = [{"emailAddress": {"address": UPN_B}}]
    graph.put(BOX_A, "MSG-UND", "CK-4", subject="To an address no listing decides")
    graph.messages[BOX_A]["MSG-UND"]["toRecipients"] = [
        {"emailAddress": {"address": "some-list@example-plx.com"}}]
    graph.put(BOX_A, "MSG-OK", "CK-2", subject="Plain")
    graph.put(BOX_B, "MSG-OWN", "CK-3", subject="In the excluded person's own mailbox")
    return graph


def capture(env, *, remembered=(), runs=1):
    tmp = tempfile.TemporaryDirectory()
    state = Path(tmp.name) / "mail"
    graph = world()
    store = MailCaptureStore(state, clock=Clock())
    if remembered:   # what a capture before 2026-12-14 remembered as withheld
        store.db.execute("CREATE TABLE IF NOT EXISTS people_withheld (message_key TEXT "
                         "PRIMARY KEY, withheld_at TEXT NOT NULL)")
        store.db.executemany("INSERT INTO people_withheld VALUES (?, '2026-12-01')",
                             [(withheld_message_key(f"<{m}@x>"),) for m in remembered])
        store.db.commit()
    api, _ = graph_read.build_graph(env, sender=graph, capture="mail", retry=NOBACKOFF)
    for _ in range(runs):
        run = MailCapture(store, GraphMailReader(api, capture_audience()), CAPTURE,
                          sleep=lambda s: None).run(SCOPE)
    ids = {r[0] for r in store.db.execute("SELECT message_id FROM messages")}
    record = dict(store.db.execute("SELECT key, value FROM meta WHERE key IN "
                                   "('tenant_withheld_at', 'tenant_listing_at')").fetchall())
    kinds = dict(store.db.execute("SELECT digest, kind FROM tenant_withheld").fetchall()) \
        if record.get("tenant_withheld_at") else {}
    undecided = store.undecided_since()["addresses"]
    store.close()
    return tmp, run, ids, kinds, undecided


ALL = {"MSG-CC", "MSG-UND", "MSG-OK", "MSG-OWN"}


class MailKeepsEverythingTests(unittest.TestCase):
    def test_every_message_and_mailbox_is_kept_whatever_the_switch_says(self):
        for env in (EXCLUDED_B, {**EXCLUDED_B, INCLUDE_ENV: "include"},
                    {**EXCLUDED_B, INCLUDE_ENV: "exclude"}):
            tmp, run, ids, kinds, undecided = capture(env)
            self.addCleanup(tmp.cleanup)
            self.assertEqual(ids, ALL, env.get(INCLUDE_ENV))
            self.assertEqual(undecided, 0)   # no address held undecided
            # offline the capture still says whose the addresses are (the set decides by them)
            self.assertEqual(kinds.get(address_digest(UPN_B)), "excluded")

    def test_a_remembered_withheld_message_is_stored_and_survives_the_purge(self):
        tmp, _run, ids, _kinds, _u = capture(EXCLUDED_B, remembered=("MSG-CC", "MSG-OK"),
                                             runs=2)   # the second run purges again
        self.addCleanup(tmp.cleanup)
        self.assertEqual(ids, ALL)
        db = MailCaptureStore(Path(tmp.name) / "mail", clock=Clock()).db
        # the record of what was dropped before stays (the backfill plan reads it)
        self.assertEqual(db.execute("SELECT count(*) FROM people_withheld").fetchone()[0], 2)

    def test_the_guards_exclude_no_one_but_fail_closed_and_keep_onedrive_out(self):
        for guard in (capture_guard(EXCLUDED_B), capture_guard({**EXCLUDED_B, INCLUDE_ENV: "no"}),
                      capture_guard({**EXCLUDED_B, INCLUDE_ENV: "include"})):
            self.assertIsInstance(guard, IncludingExclusion)
            self.assertFalse(guard.is_excluded(BOX_B))
            guard.refuse([BOX_B, UPN_B], "mailbox")   # never refuses
            self.assertFalse(guard.excluded([BOX_B]))
            guard.attach_directory([(BOX_B, UPN_B, [UPN_B])])
            with self.assertRaises(PeopleExcluded):   # their OneDrive stays out
                guard.refuse_onedrive_path("finance_example-plx_com")
        for unloaded in (capture_guard({}), capture_guard({INCLUDE_ENV: "include"})):
            self.assertTrue(unloaded.unavailable)
            with self.assertRaises(ExclusionUnavailable):
                unloaded.is_excluded(BOX_B)

    def test_a_list_that_does_not_load_captures_nothing(self):
        tmp, run, ids, _kinds, _u = capture({k: v for k, v in ENV.items()
                                             if k != "PLX_EXCLUDED_PEOPLE_OIDS"})
        self.addCleanup(tmp.cleanup)
        self.assertEqual(ids, set())


class LiveReaderTests(unittest.TestCase):
    """A reader that is not a capture (the case runtime's live mail reads)."""

    def reader(self):
        api, _ = graph_read.build_graph(EXCLUDED_B, sender=world(), retry=NOBACKOFF)
        self.assertNotIsInstance(api.people, IncludingExclusion)
        return GraphMailReader(api, capture_audience())

    def test_mail_naming_an_excluded_person_or_an_undecided_address_is_returned(self):
        reader = self.reader()
        for mid in ("MSG-CC", "MSG-UND", "MSG-OK"):
            self.assertEqual(reader.get_message(CAPTURE, BOX_A, mid)["citation"].split("/")[-1]
                             .split("@")[0], mid)

    def test_their_own_mailbox_stays_refused_to_a_live_reader(self):
        with self.assertRaises(PeopleExcluded):
            self.reader().get_message(CAPTURE, BOX_B, "MSG-OWN")


class RecapturePlanTests(unittest.TestCase):
    def test_plan_counts_what_was_held_back_and_apply_refuses_without_disk(self):
        from scripts import partners_recapture as pr
        tmp, _run, _ids, _kinds, _u = capture(EXCLUDED_B, remembered=("MSG-CC",))
        self.addCleanup(tmp.cleanup)
        state = Path(tmp.name) / "mail"
        db = pr._db(state, write=False)
        try:
            found = pr.counts(db)
        finally:
            db.close()
        self.assertEqual(found["withheld_messages"], 1)
        self.assertEqual(found["attachments_carried_undecided"], 0)
        out = pr.apply(state, Path(tmp.name) / "backup", "postgresql:///nonexistent-db")
        self.assertFalse(out["ok"])
        self.assertIn("lag_ok", out["refused"])
        self.assertNotIn("include_on", out["refused"])   # the mail capture always includes
        self.assertFalse((Path(tmp.name) / "backup" / pr.BACKUP).exists())

    def test_apply_backs_up_then_forgets_and_undo_restores(self):
        from unittest import mock
        from scripts import partners_recapture as pr
        from integrations.capture_mail import (ATTACHMENT_CARRIED_UNDECIDED,
                                               ATTACHMENT_DEFERRED, ATTACHMENT_EXCLUDED)
        tmp, _run, _ids, _kinds, _u = capture(EXCLUDED_B, remembered=("MSG-CC",))
        self.addCleanup(tmp.cleanup)
        state, backup = Path(tmp.name) / "mail", Path(tmp.name) / "backup"
        raw = pr._db(state, write=True)
        handle = raw.execute("SELECT l1_handle FROM messages LIMIT 1").fetchone()[0]
        cols = {r[1]: (r[3], r[2]) for r in raw.execute("PRAGMA table_info(attachments)")}
        for n, status in ((1, ATTACHMENT_EXCLUDED), (2, ATTACHMENT_CARRIED_UNDECIDED)):
            row = {c: ("{}" if c == "metadata" else 0 if "INT" in kind.upper() else "")
                   for c, (notnull, kind) in cols.items() if notnull}
            row.update(message_handle=handle, attachment_id=f"ATT-{n}", mailbox_id=BOX_A,
                       content_status=status)
            raw.execute(f"INSERT INTO attachments ({','.join(row)}) VALUES "
                        f"({','.join('?' * len(row))})", list(row.values()))
        raw.commit()
        raw.close()
        ok = {"disk_ok": True, "lag_ok": True}
        with mock.patch.object(pr, "guards", lambda *a: ok):
            before = pr.counts(pr._db(state, write=False))
            self.assertEqual((before["attachments_excluded"],
                              before["attachments_carried_undecided"]), (1, 1))
            out = pr.apply(state, backup, None)
            self.assertTrue(out["ok"], out)
            self.assertEqual(oct((backup / pr.BACKUP).stat().st_mode)[-3:], "600")
            after = pr.counts(pr._db(state, write=False))
            self.assertEqual((after["withheld_messages"], after["attachments_excluded"],
                              after["attachments_carried_undecided"]), (0, 0, 0))
            deferred = pr._db(state, write=False).execute(
                "SELECT count(*) FROM attachments WHERE content_status=?",
                (ATTACHMENT_DEFERRED,)).fetchone()[0]
            self.assertEqual(deferred, 2)
            again = pr.apply(state, backup, None)   # never over an earlier backup
            self.assertEqual(again["refused"], ["backup_exists"])
        pr.undo(state, backup)
        self.assertEqual(pr.counts(pr._db(state, write=False)), before)


class NothingPurgedTests(unittest.TestCase):
    def test_the_exclusion_purge_refuses_whatever_the_environment_says(self):
        import contextlib
        import io
        from operating import mail_exclusion_purge as mp
        with tempfile.TemporaryDirectory() as tmp:
            for env in (EXCLUDED_B, {**EXCLUDED_B, INCLUDE_ENV: "include"}, {}):
                for argv in (["scan", "--state-dir", tmp, "--live-audience", "x.json"],
                             ["purge", "--state-dir", tmp, "--apply"],
                             ["carried", "--state-dir", tmp, "--apply"]):
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        code = mp.main(argv, environ=env)
                    self.assertEqual(code, 2, argv)
                    self.assertIn("nothing is purged", out.getvalue())


class StyleMiningBarTests(unittest.TestCase):
    def test_a_sent_document_bcc_to_an_excluded_person_is_never_mined(self):
        import sqlite3
        from operating import doc_style_mine as dm
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "mail-capture"
            root.mkdir()
            db = sqlite3.connect(root / "capture.db")
            db.execute("CREATE TABLE messages (l1_handle, record, mailbox_id, superseded_at)")
            db.execute("CREATE TABLE attachments (message_handle, metadata, l1_handle, "
                       "content_sha256, content_status)")
            me = "staff@example-plx.com"
            for n, bcc in (("plain", []), ("bcc", ["partner@example-plx.com"])):
                rec = {"from": me, "mailbox_upn": me, "to": ["buyer@outside.example"],
                       "cc": [], "bcc": bcc, "sent_at": "2026-11-01T10:00:00Z",
                       "internet_message_id": f"<{n}>", "subject": n}
                db.execute("INSERT INTO messages VALUES (?, ?, ?, NULL)",
                           (f"m-{n}", json.dumps(rec), BOX_A))
                db.execute("INSERT INTO attachments VALUES (?, ?, ?, ?, 'captured')",
                           (f"m-{n}", json.dumps({"name": "Quote.docx", "size": 10}),
                            f"a-{n}", "d" * 64))
            db.commit()
            db.close()
            guard = PeopleExclusion([BOX_B])
            guard.attach_directory([(BOX_B, "partner@example-plx.com",
                                     ["partner@example-plx.com"]),
                                    (BOX_A, me, [me])])
            guard.known_domains = lambda: {"example-plx.com"}
            import re
            got = [d["subject"] for d in dm.mail_documents(
                Path(tmp), guard, [("quote", re.compile("quote"))])]
            self.assertEqual(got, ["plain"])

if __name__ == "__main__":
    unittest.main()
