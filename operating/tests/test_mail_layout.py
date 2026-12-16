"""Which mail attachments are pictures of a mail's layout (``operating.mail_layout``), at its
boundary: ``refresh`` over a mail capture store with the real capture schema
(``MailCaptureStore``) into a throwaway Postgres with a stand-in model, and what ``layout_of``
/ ``measure`` read back. The 12-15 trust watch: 4 of 20 files shown as a record's were
signature images; the 12-15 hand check: a business screenshot recurs across conversations as
a logo does. So the data only names candidates (inline, the same bytes in more than one
message) and the model decides; only its "layout" is left out. Evidence: isolated-fixture."""
from __future__ import annotations

import json
import os
import sqlite3
import struct
import tempfile
import unittest
import zlib
from pathlib import Path

from operating import mail_layout
from operating.tests import pg_testdb

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

LOGO, SHOT, ONCE, PDF = "1" * 64, "2" * 64, "3" * 64, "4" * 64


def png(w: int, h: int) -> bytes:
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", w, h) + b"\x08\x06"


class Capture:
    """A mail capture store made by the capture's own code, rows written as it writes them."""

    def __init__(self, root: str) -> None:
        from integrations.capture_mail import MailCaptureStore
        store = MailCaptureStore(root)
        self.path = Path(store.path)
        self.blobs = store.blobs
        store.db.close()
        self.db = sqlite3.connect(self.path)
        self.n = 0

    def message(self, box: str, conv: str, imid: str = "", day: str = "2026-12-01") -> str:
        self.n += 1
        handle = f"graph-mail://{box}/m{self.n}@ck"
        record = {"conversation_id": conv, "internet_message_id": imid or f"<m{self.n}@x>",
                  "sent_at": f"{day}T10:00:00Z", "subject": "Invoice 4411 for Acme"}
        self.db.execute(
            "INSERT INTO messages (l1_handle, mailbox_id, message_id, change_key, folder_id, "
            "record, digest, body_status, recorded_at, last_seen_at, sender_key) VALUES "
            "(?, ?, ?, 'ck', 'inbox', ?, 'd', 'captured', ?, ?, ?)",
            (handle, box, f"m{self.n}", json.dumps(record), day, day, f"sender-{conv}"))
        return handle

    def attach(self, message: str, sha: str, *, inline: bool, name: str = "image003.png") -> str:
        self.n += 1
        handle = f"{message}#attachment=a{self.n}&sha256={sha}"
        self.db.execute(
            "INSERT INTO attachments (message_handle, attachment_id, l1_handle, mailbox_id, "
            "metadata, content_sha256, content_status, recorded_at) VALUES (?, ?, ?, ?, ?, ?, "
            "'captured', '2026-12-01')",
            (message, f"a{self.n}", handle, message.split("/")[2],
             json.dumps({"is_inline": inline, "name": name, "size": 1048,
                         "content_type": "image/png"}), sha))
        return handle

    def mail(self, box: str, conv: str, *parts: tuple[str, bool], imid: str = "",
             day: str = "2026-12-01") -> list[str]:
        m = self.message(box, conv, imid, day)
        out = [self.attach(m, sha, inline=inline) for sha, inline in parts]
        self.db.commit()
        return out


class Model:
    """A stand-in reading model: says what ``say`` holds per digest (by the facts it is shown,
    matched on their bytes and pixel size), records every line it was shown."""

    def __init__(self, say=None, fail=False) -> None:
        self.say = say or {}
        self.fail = fail
        self.shown: list[str] = []

    def __call__(self, batch):
        self.shown += [mail_layout.line_of(i, r) for i, r in enumerate(batch, 1)]
        if self.fail:
            return None
        return [{"n": i, "picture": self.say.get(r["sha256"], "unsure"), "why": "stand-in"}
                for i, r in enumerate(batch, 1)]


@unittest.skipIf(psycopg is None, "psycopg not installed")
class Layout(unittest.TestCase):
    def setUp(self) -> None:
        self.name, self.dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, self.name)
        # the migration's owner: a superuser makes the tables (0139) and the roles; the job's
        # own role is proven by SET ROLE (test_the_job_role_runs_no_ddl_and_needs_only_its_grants)
        from operating.pg import scratch_db
        self.pg = psycopg.connect(scratch_db.superuser_dsn(self.dsn), autocommit=True)
        self.addCleanup(self.pg.close)
        self.pg.execute("CREATE SCHEMA biz")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cap = Capture(tmp.name)
        self.addCleanup(self.cap.db.close)

    def run_once(self, model=None, **kw):
        ro = mail_layout.open_capture(self.cap.path)
        try:
            return mail_layout.refresh(self.pg, ro, "capture", judge_call=model,
                                       model="stand-in" if model else "",
                                       blobs=self.cap.blobs, **kw)
        finally:
            ro.close()

    def test_the_model_decides_among_candidates_and_only_its_layout_is_left_out(self):
        c = self.cap
        (self.cap.blobs / LOGO[:2]).mkdir(parents=True, exist_ok=True)
        (self.cap.blobs / LOGO[:2] / (LOGO + ".z")).write_bytes(zlib.compress(png(120, 40)))
        logo = c.mail("A", "c1", (LOGO, True), (PDF, False), day="2025-03-01")
        logo += c.mail("A", "c2", (LOGO, True), (PDF, False), day="2026-11-30")
        # a screenshot pasted, then pasted again in another discussion: a candidate too
        shot = c.mail("A", "c3", (SHOT, True)) + c.mail("B", "c9", (SHOT, True))
        # one message delivered to two mailboxes: one message, never a repeat
        once = c.mail("A", "c5", (ONCE, True), imid="<x@y>") + \
            c.mail("B", "cB", (ONCE, True), imid="<x@y>")
        pdf = [h for h in logo if PDF in h]
        # the logo's bytes attached on purpose (not inline) to another mail: stays a file
        sent = c.mail("A", "c7", (LOGO, False))
        model = Model({LOGO: "layout", SHOT: "content"})
        got = self.run_once(model)
        self.assertEqual((got["status"], got["found"], got["read"]), ("ok", 2, 9))
        self.assertEqual(got["judge"]["layout"], 1)
        self.assertEqual(got["judge"]["content"], 1)
        found = mail_layout.layout_of(self.pg, [*logo, *shot, *once, *pdf, *sent, "sharepoint://x"])
        self.assertEqual(sorted(found), sorted(h for h in logo if LOGO in h))
        self.assertIn("2 messages from 2 senders", mail_layout.basis_words(found[logo[0]]))
        # the model is shown facts only: the picture's own pixel size, never a name or subject
        line = json.loads(next(x for x in model.shown if '"width": 120' in x))
        self.assertEqual((line["height"], line["messages"], line["first"], line["last"]),
                         (40, 2, "2025-03-01", "2026-11-30"))
        self.assertNotIn("image003", " ".join(model.shown))
        self.assertNotIn("Acme", " ".join(model.shown))
        # the next run reads only what the capture added and judges only the new candidate
        more = c.mail("A", "c4", (ONCE, True))
        model.shown.clear()
        got = self.run_once(Model({ONCE: "layout"}))
        self.assertEqual((got["read"], got["found"], got["judge"]["judged"]), (1, 1, 1))
        self.assertEqual(set(mail_layout.layout_of(self.pg, once + more)), set(once + more))
        self.assertEqual(self.run_once(Model())["read"], 0)
        # nothing in the capture was changed
        self.assertEqual(c.db.execute("SELECT count(*) FROM attachments").fetchone()[0], 10)
        # a later deliberate copy of a kept digest is recorded as it arrives
        late = c.mail("B", "c8", (LOGO, False))
        self.run_once(Model())
        self.assertEqual(set(mail_layout.layout_of(self.pg, logo + late + sent)),
                         {h for h in logo if LOGO in h})

    def test_no_model_or_a_failed_one_hides_nothing_and_says_so(self):
        h = self.cap.mail("A", "c1", (LOGO, True)) + self.cap.mail("A", "c2", (LOGO, True))
        off = self.run_once(None)
        self.assertEqual((off["status"], off["judge"]), ("ok", "off"))
        failed = self.run_once(Model(fail=True))
        self.assertEqual(failed["status"], "failed")
        self.assertIn("still shown", failed["reason"])
        garbled = self.run_once(lambda batch: [{"n": 1, "picture": "logo-ish"}])
        self.assertEqual((garbled["judge"]["no_verdict"], garbled["judge"]["unjudged"]), (1, 1))
        self.assertEqual(mail_layout.layout_of(self.pg, h), {})
        self.assertEqual(mail_layout.measure(self.pg), {
            "status": "not_run", "reason": "biz.attachments is not in this database"})
        # after two calls with no verdict it is never sent again and stays a file
        again = Model({LOGO: "layout"})
        self.assertEqual(self.run_once(again)["judge"]["calls"], 0)
        self.assertEqual(again.shown, [])
        self.assertEqual(mail_layout.layout_of(self.pg, h), {})
        self.assertEqual(self.pg.execute(f"SELECT attempts, unjudged, verdict FROM "
                                         f"{mail_layout.TABLE}").fetchall(), [(2, True, None)])

    def test_a_run_makes_at_most_its_calls(self):
        for i in range(9):
            d = f"{i:064d}"
            self.cap.mail("A", f"x{i}", (d, True))
            self.cap.mail("A", f"y{i}", (d, True))
        model = Model()
        got = self.run_once(model, batch=2, calls=3)
        self.assertEqual((got["judge"]["calls"], got["judge"]["judged"], got["judge"]["left"]),
                         (3, 6, 3))
        self.assertEqual(len(model.shown), 6)

    def test_the_job_role_runs_no_ddl_and_needs_only_its_grants(self):
        role = f"plx_test_jobs_{os.getpid()}"
        self.pg.execute(f"CREATE ROLE {role}")
        self.addCleanup(self.pg.execute, f"DROP ROLE {role}")
        self.pg.execute(f"GRANT USAGE ON SCHEMA biz TO {role}")
        self.addCleanup(self.pg.execute, f"REVOKE ALL ON SCHEMA biz FROM {role}")
        self.cap.mail("A", "c1", (LOGO, True))
        self.cap.mail("A", "c2", (LOGO, True))
        self.pg.execute(f"SET ROLE {role}")
        try:
            got = self.run_once(Model({LOGO: "layout"}))
        finally:
            self.pg.execute("RESET ROLE")
        self.assertEqual(got["status"], "failed")
        self.assertIn("0139", got["reason"])
        self.assertIsNone(self.pg.execute("SELECT to_regclass(%s)", (mail_layout.TABLE,)).fetchone()[0])
        # made once (the migration), then the job role works with SELECT/INSERT/UPDATE only
        self.assertEqual(mail_layout.install(self.pg), "made")
        self.assertEqual(mail_layout.install(self.pg), "present")
        tables = f"{mail_layout.TABLE}, {mail_layout.ATTACHED}, {mail_layout.STATE}"
        self.pg.execute(f"GRANT SELECT, INSERT, UPDATE ON {tables} TO {role}")
        self.addCleanup(self.pg.execute, f"REVOKE ALL ON {tables} FROM {role}")
        self.pg.execute(f"SET ROLE {role}")
        try:
            got = self.run_once(Model({LOGO: "layout"}))
        finally:
            self.pg.execute("RESET ROLE")
        self.assertEqual((got["status"], got["judge"]["layout"]), ("ok", 1))

    def test_every_candidate_once_at_1_10_60_across_pages_and_runs(self):
        for size in (1, 10, 60):
            with self.subTest(size=size):
                self.pg.execute(f"DROP TABLE IF EXISTS {mail_layout.TABLE}, {mail_layout.ATTACHED}, "
                                f"{mail_layout.STATE}")
                digests = [f"{size:02d}{i:062d}" for i in range(size)]
                for i, d in enumerate(digests):        # each in two messages
                    self.cap.mail(f"S{size}", f"x{i}", (d, True))
                    self.cap.mail(f"S{size}", f"y{i}", (d, True))
                model = Model({d: "layout" for d in digests})
                first = self.run_once(model, seconds=0, page=7, batch=4)
                self.assertEqual(first["status"], "partial" if size > 3 else "ok")
                while self.run_once(model, page=7, batch=4)["read"]:
                    pass
                self.run_once(model, page=7, batch=4)       # judges what is left
                kept = dict(self.pg.execute(f"SELECT sha256, verdict FROM {mail_layout.TABLE}"
                                            ).fetchall())
                self.assertTrue(set(digests) <= set(kept))
                self.assertEqual({kept[d] for d in digests}, {"layout"})
                # each picture was shown to the model once
                self.assertEqual(len(model.shown), len(kept))

    def test_an_absent_or_unreadable_table_hides_nothing(self):
        h = self.cap.mail("A", "c1", (LOGO, True)) + self.cap.mail("A", "c2", (LOGO, True))
        self.assertEqual(mail_layout.layout_of(self.pg, h), {})
        self.assertEqual(mail_layout.measure(self.pg)["status"], "not_run")
        self.run_once(Model({LOGO: "layout"}))
        role = f"plx_test_layout_{os.getpid()}"
        self.pg.execute(f"CREATE ROLE {role}")
        self.addCleanup(self.pg.execute, f"DROP ROLE {role}")
        self.pg.execute(f"GRANT USAGE ON SCHEMA biz TO {role}")
        self.addCleanup(self.pg.execute, f"REVOKE ALL ON SCHEMA biz FROM {role}")
        with self.pg.transaction():
            self.pg.execute(f"SET LOCAL ROLE {role}")
            self.assertEqual(mail_layout.layout_of(self.pg, h), {})   # no grant: no error
        self.assertEqual(set(mail_layout.layout_of(self.pg, h)), set(h))

    def test_measure_counts_layout_among_attachments_and_linked_ones(self):
        logo = self.cap.mail("A", "c1", (LOGO, True)) + self.cap.mail("A", "c2", (LOGO, True))
        shot = self.cap.mail("A", "c3", (SHOT, True)) + self.cap.mail("A", "c4", (SHOT, True))
        self.run_once(Model({LOGO: "layout", SHOT: "content"}))
        self.pg.execute("CREATE TABLE biz.attachments (handle text, records text[])")
        self.pg.execute("INSERT INTO biz.attachments VALUES (%s, '{po:1}'), (%s, '{}'), "
                        "(%s, '{po:1}'), (%s, '{po:2}'), (NULL, '{}')",
                        (logo[0], logo[1], shot[0], f"graph-mail://A/m9#attachment=z&sha256={PDF}"))
        self.assertEqual(mail_layout.measure(self.pg), {
            "status": "ok", "attachments": 4, "candidates": 3, "layout": 2, "not_judged_yet": 0,
            "linked_to_a_record": 3, "linked_layout": 1})

    def test_pixel_size_from_the_pictures_own_header(self):
        gif = b"GIF89a" + struct.pack("<HH", 88, 31)
        jpeg = (b"\xff\xd8\xff\xe0" + struct.pack(">H", 4) + b"JF"
                + b"\xff\xc0" + struct.pack(">HBHH", 11, 8, 300, 640) + b"\x03")
        self.assertEqual(mail_layout.pixels(png(1049, 589)), (1049, 589))
        self.assertEqual(mail_layout.pixels(gif), (88, 31))
        self.assertEqual(mail_layout.pixels(jpeg), (640, 300))
        self.assertEqual(mail_layout.pixels(b"%PDF-1.7"), (None, None))
        self.assertEqual(mail_layout.header(self.cap.blobs, "f" * 64), b"")   # bytes not kept


if __name__ == "__main__":
    unittest.main()
