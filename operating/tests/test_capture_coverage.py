"""Whose mail and calendar are captured (``operating.pg.capture_coverage``): the table read
from the two capture stores by their own rules, and the Ask's ``mail_coverage`` view
scoped by the communications settings and the reader's own org chart. Evidence label:
isolated-fixture (made-up capture stores, made-up ids; no person's data)."""
from __future__ import annotations

import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

from operating.pg import capture_coverage as cc

CAP, INC, NONE, NEW, HR, GONE, X, LATE, SHARED = (
    f"0000000{i}-0000-4000-8000-00000000000{i}" for i in range(1, 10))
NOW = "2026-12-04T10:00:00+00:00"
# the people exclusion as it stands now: X (excluded when the listing was recorded, so not
# in it) and LATE (excluded since: still in the recorded listing)
EXCLUSION = {"PLX_EXCLUDED_PEOPLE_OIDS": f"{X},{LATE}"}


def _mail_store(root: Path, *, listing: bool = True, listed_days_ago: float = 0.0) -> Path:
    """A mail capture store (the real schema) at its own place under ``root`` holding: a
    captured mailbox, an incomplete one, one with no Exchange mailbox, one listed with no
    folder read yet, an HR person the deny list keeps out of the org chart whose personal
    mailbox the capture holds anyway (as live, 12-05), a listed person never captured, an
    excluded person's mailbox the tenant listing does not name, a person excluded since the
    listing was recorded, and a shared mailbox."""
    from integrations.capture_mail import MailCaptureStore
    from integrations.capture_mail_standing import NO_MAILBOX
    store = MailCaptureStore(root)
    db = store.db
    for box in (CAP, INC, NONE, NEW, HR, X, LATE, SHARED):
        db.execute("INSERT INTO mailboxes (mailbox_id, upn, identities, resources, source_acl, "
                   "first_captured_at, identity_checked_at) VALUES (?, ?, '[]', '[]', '[]', "
                   "?, ?)", (box, f"u{box[7]}@example-plx.com", "2026-09-01T00:00:00Z", NOW))
    folders = [(CAP, "inbox", "complete", None, "2026-09-01T00:00:00Z", NOW),
               (CAP, "sentitems", "complete", None, "2026-09-02T00:00:00Z",
                "2026-12-03T10:00:00+00:00"),
               (INC, "inbox", "complete", None, "2026-09-01T00:00:00Z", NOW),
               (INC, "sentitems", "partial", "throttled", "2026-09-01T00:00:00Z", None),
               (NONE, "inbox", NO_MAILBOX, NO_MAILBOX, None, None)]
    folders += [(box, "inbox", "complete", None, "2026-09-01T00:00:00Z", NOW)
                for box in (HR, X, LATE, SHARED)]
    for box, key, status, reason, since, done in folders:
        db.execute("INSERT INTO folders (mailbox_id, folder_key, status, reason, "
                   "received_since, last_complete_at, last_run_at, rounds_complete) VALUES "
                   "(?, ?, ?, ?, ?, ?, ?, 1)", (box, key, status, reason, since, done, NOW))
    if listing:
        for oid in (CAP, INC, NONE, NEW, HR, GONE, LATE, SHARED):
            db.execute("INSERT INTO tenant_listing VALUES (?, ?, 'user')",
                       (f"u{oid[7]}@example-plx.com", oid))
        at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=listed_days_ago)
        db.execute("INSERT INTO meta VALUES ('tenant_listing_at', ?) ON CONFLICT(key) DO "
                   "UPDATE SET value = excluded.value", (at.isoformat(),))
    db.execute("INSERT INTO mailbox_directory VALUES (?, ?, ?)",
               (HR, json.dumps("Human Resources"), NOW))
    for box, purpose in ((CAP, "personal"), (HR, "personal"), (SHARED, "shared")):
        db.execute("INSERT INTO mailbox_purpose (mailbox_id, purpose, decided_at) VALUES "
                   "(?, ?, ?)", (box, purpose, NOW))
    db.commit()
    path = Path(store.path)
    store.close()
    assert path.resolve() == (root / "mail-capture" / "capture.db").resolve(), path
    return path


def _meetings_store(root: Path) -> Path:
    """The meetings capture's runs: a captured calendar, one with no Exchange calendar, a
    failed run, and the calendars of the person excluded then and the one excluded since."""
    from integrations import capture_meetings as cm
    from integrations.tests import test_capture_meetings as tcm
    store = cm.open_store(root, tcm.audience())
    for box, state, reason in ((CAP, "complete", None), (NONE, "complete", "no_calendar"),
                               (INC, "failed", "throttled"), (X, "complete", None),
                               (LATE, "complete", None)):
        store._db.execute("INSERT INTO runs (kind, unit, state, reason, resources, "
                          "started_at, finished_at, updated_at) VALUES ('calendar_event', ?, "
                          "?, ?, '[]', ?, ?, ?)", (f"meetings:calendar:{box}", state, reason,
                                                  "2026-10-01T00:00:00Z", NOW, NOW))
    store._db.commit()
    path = Path(store.path)
    store.close()
    return path


class CoverageRead(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def rows(self, environ=None, **kw):
        root = Path(tempfile.mkdtemp(dir=self.root))   # a state directory of its own
        mail = _mail_store(root, **kw)
        meetings = _meetings_store(root)
        rows, got = cc.read(mail, meetings, environ=EXCLUSION if environ is None else environ)
        return {(r["source"], r["mailbox"]): r for r in rows}, got

    def test_each_mailbox_and_calendar_by_the_captures_own_rule(self):
        rows, got = self.rows()
        mail = {k[1]: r["status"] for k, r in rows.items() if k[0] == cc.MAIL}
        cal = {k[1]: r["status"] for k, r in rows.items() if k[0] == cc.CALENDAR}
        self.assertEqual(mail, {CAP: "captured", INC: "incomplete", NONE: "no_mailbox",
                                NEW: "capturing", HR: "captured", SHARED: "captured"})
        self.assertEqual(cal, {CAP: "captured", NONE: "no_calendar", INC: "incomplete"})
        cap = rows[(cc.MAIL, CAP)]
        self.assertEqual(cap["captured_since"], "2026-09-01T00:00:00+00:00")
        self.assertEqual(cap["last_success_at"], NOW)          # the latest complete round
        self.assertEqual(cap["mailbox_kind"], "personal")
        self.assertEqual(cap["audience_key"], f"mail:{CAP}")
        self.assertEqual(rows[(cc.MAIL, SHARED)]["mailbox_kind"], cc.SHARED)
        self.assertEqual(rows[(cc.MAIL, INC)]["reason"], "throttled")
        self.assertEqual(rows[(cc.CALENDAR, CAP)]["audience_key"], f"meetings:calendar:{CAP}")
        self.assertEqual(got["listed"], 7)   # the listing's eight, less the one excluded since

    def test_no_row_says_the_deny_list_or_counts_it(self):
        rows, got = self.rows()
        self.assertEqual({r["status"] for r in rows.values()},
                         {"captured", "incomplete", "no_mailbox", "capturing", "no_calendar"})
        self.assertFalse([r for r in rows.values() if r["audience_key"].startswith("org:")])
        self.assertNotIn("denied", got)
        self.assertNotIn("deny", json.dumps(list(rows.values()), default=str))

    def test_the_excluded_then_and_now_and_the_never_captured_are_not_rows(self):
        rows, _ = self.rows()
        self.assertFalse([k for k in rows if k[1] == X])       # not named by the listing
        self.assertFalse([k for k in rows if k[1] == LATE])    # named by it, excluded now
        self.assertFalse([k for k in rows if k[1] == GONE])    # the view says not_captured
        text = json.dumps(list(rows.values()), default=str)
        self.assertNotIn(X, text)
        self.assertNotIn(LATE, text)
        # without the exclusion naming LATE it would be a row: the current list decides
        rows, _ = self.rows(environ={"PLX_EXCLUDED_PEOPLE_OIDS": X})
        self.assertIn((cc.MAIL, LATE), rows)

    def test_no_current_listing_no_capture_or_no_exclusion_is_no_row(self):
        rows, got = self.rows(listing=False)
        self.assertEqual((rows, got["mail"]), ({}, "no_listing"))
        self.assertEqual(cc.read(self.root / "none.db", None, environ=EXCLUSION),
                         ([], {"mail": "no_listing"}))

    def test_a_stale_listing_is_no_row(self):
        rows, got = self.rows(listed_days_ago=8)   # past the people exclusion's 7 days
        self.assertEqual((rows, got["mail"]), ({}, "no_listing"))

    def test_an_unreadable_exclusion_is_no_row(self):
        rows, got = self.rows(environ={"PLX_EXCLUDED_PEOPLE_FILE": "relative/not-absolute"})
        self.assertEqual((rows, got["mail"]), ({}, "no_listing"))


class CoverageView(unittest.TestCase):
    """``mail_coverage`` on Postgres: no row about a person the reader's own org chart does
    not show (the deny-listed HR person among them, whose mailbox the capture holds), the
    details by the unit, the status alone for the rest, a shared mailbox by its unit only,
    nothing without the reader's settings."""

    @classmethod
    def setUpClass(cls):
        import psycopg
        from operating.tests import pg_testdb
        cls.db, cls.dsn = pg_testdb.create_db()
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        mail, meetings = _mail_store(root), _meetings_store(root)
        with psycopg.connect(cls.dsn, autocommit=True) as pg:
            pg.execute("CREATE SCHEMA cov; CREATE SCHEMA cov_sql")
            got = cc.apply(pg, "cov", mail_db=mail, meetings_db=meetings, environ=EXCLUSION)
            assert got["written"] == 9, got
            # the reader's own guarded org chart, as the org chart capture makes it: every
            # listed person but the deny-listed HR one (never stored) and the excluded
            pg.execute("CREATE TABLE cov_sql.staff (person_id text, email text)")
            for oid in (CAP, INC, NONE, NEW, GONE):
                pg.execute("INSERT INTO cov_sql.staff VALUES (%s, %s)",
                           (oid.upper(), f"u{oid[7]}@example-plx.com"))
            pg.execute(cc.view_ddl("cov", "cov_sql", staff=True))

    @classmethod
    def tearDownClass(cls):
        from operating.tests import pg_testdb
        pg_testdb.drop_db(cls.db)
        cls.tmp.cleanup()

    def read(self, held, settings=True):
        import psycopg
        from operating.pg import sql_views
        with psycopg.connect(self.dsn) as pg, pg.transaction(force_rollback=True):
            if settings:
                for name, value in (("plx.reader_audience", json.dumps(held)),
                                    ("plx.reader_marks", "[]"), ("plx.reader_hidden", "[]")):
                    pg.execute("SELECT set_config(%s, %s, true)", (name, value))
                self.assertEqual(set(sql_views.SETTINGS), {"plx.reader_audience",
                                                           "plx.reader_marks",
                                                           "plx.reader_hidden"})
            cur = pg.execute("SELECT * FROM cov_sql.mail_coverage")
            cols = [d.name for d in cur.description]
            return {(r["source"], r["mailbox"]): r for r in
                    (dict(zip(cols, row)) for row in cur.fetchall())}

    def test_details_by_the_unit_status_alone_for_the_rest(self):
        got = self.read([f"mail:{CAP}"])
        mine = got[(cc.MAIL, CAP)]
        self.assertTrue(mine["readable"])
        self.assertEqual(mine["status"], "captured")
        self.assertIsNotNone(mine["last_success_at"])
        other = got[(cc.MAIL, INC)]
        self.assertFalse(other["readable"])
        self.assertEqual(other["status"], "incomplete")
        self.assertIsNone(other["reason"])
        self.assertIsNone(other["captured_since"])
        self.assertIsNone(other["mailbox_kind"])
        self.assertEqual(got[(cc.MAIL, GONE)]["status"], "not_captured")
        self.assertEqual(got[(cc.CALENDAR, NEW)]["status"], "not_captured")
        # one row per source and person the org chart shows, lower-case ids as the mail
        # rows carry them; no one else
        self.assertEqual(len(got), 10)
        self.assertEqual({k[1] for k in got}, {CAP, INC, NONE, NEW, GONE})

    def test_a_person_staff_does_not_show_is_never_a_row_whatever_the_reader_holds(self):
        for held in ([], ["org:chart"], [f"mail:{HR}", f"meetings:calendar:{HR}"],
                     [f"mail:{LATE}", f"mail:{X}"]):
            with self.subTest(held=held):
                got = self.read(held)
                for who in (HR, X, LATE):
                    self.assertFalse([k for k in got if k[1] == who])
                    self.assertNotIn(who, json.dumps(list(got.values()), default=str))
                self.assertNotIn("u5@example-plx.com", json.dumps(list(got.values()),
                                                                  default=str))

    def test_a_shared_mailbox_by_its_unit_only(self):
        self.assertNotIn((cc.MAIL, SHARED), self.read([f"mail:{CAP}"]))
        got = self.read([f"mail:{SHARED}"])
        self.assertTrue(got[(cc.MAIL, SHARED)]["readable"])
        self.assertEqual(got[(cc.MAIL, SHARED)]["mailbox_kind"], cc.SHARED)

    def test_nothing_without_settings(self):
        self.assertEqual(self.read([], settings=False), {})

    def test_no_table_no_view(self):
        import psycopg
        with psycopg.connect(self.dsn) as pg, pg.transaction(force_rollback=True):
            self.assertFalse(cc.make_view(pg, "nosuch"))


if __name__ == "__main__":
    unittest.main()
