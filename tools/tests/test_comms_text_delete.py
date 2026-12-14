"""The stored mail/Teams text deletion step (``tools/comms_text_delete.py``): only message
bodies move, into a table no login role may read; ``undo`` puts every byte back; ``confirm``
drops it only after a green restore test taken after staging; ``check`` fails closed while a
module still reads the stored text, the owner has not approved the plan, or the comparison
is missing or not clean.

Evidence label: isolated-fixture (a throwaway database on the test cluster)."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import comms_text_delete as ctd


def _summary(**over):
    s = {"read": 5, "same_text": 5, "changed_text": 0, "status": {"ok": 5},
         "said_same": 2, "said_compared": 2}
    s.update(over)
    return {"summary": s}


class Check(unittest.TestCase):
    def test_fails_closed_until_every_precondition_holds(self):
        now = dt.datetime.now(dt.timezone.utc)
        with tempfile.TemporaryDirectory() as d:
            state = Path(d)
            (state / "restore-status.json").write_text(json.dumps(
                {"status": "green", "finished_at": now.isoformat(), "snapshot_id": "ab"}))
            good, bad = Path(d, "good.json"), Path(d, "bad.json")
            good.write_text(json.dumps(_summary()))
            bad.write_text(json.dumps(_summary(changed_text=1)))
            approved = Path(d, "ok")
            approved.write_text("digest1\n")
            args = argparse.Namespace(compare=[str(good)], backup_state=str(state),
                                      owner_approved=str(approved))
            with mock.patch.object(ctd, "consumers", return_value=[]):
                self.assertTrue(ctd.check(args, "digest1")["ok"])
                self.assertFalse(ctd.check(args, "digest2")["ok"])      # another plan
                self.assertFalse(ctd.check(argparse.Namespace(
                    **{**vars(args), "compare": [str(good), str(bad)]}), "digest1")["ok"])
                self.assertFalse(ctd.check(argparse.Namespace(
                    **{**vars(args), "compare": None}), "digest1")["ok"])
            with mock.patch.object(ctd, "consumers", return_value=["operating/x.py"]):
                self.assertFalse(ctd.check(args, "digest1")["ok"])
            (state / "restore-status.json").write_text(json.dumps(
                {"status": "green", "snapshot_id": "ab",
                 "finished_at": (now - dt.timedelta(hours=30)).isoformat()}))
            with mock.patch.object(ctd, "consumers", return_value=[]):
                self.assertFalse(ctd.check(args, "digest1")["backup"]["ok"])

    def test_this_tree_still_has_stored_text_readers(self):
        # the gate is real today: Assist, autopilot, chasers, the search chunker, teams_text
        left = ctd.consumers()
        self.assertIn("operating/pg/teams_text.py", left)
        self.assertIn("operating/assist_readings.py", left)
        self.assertNotIn("operating/pg/comms_search.py", left)


class Moves(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from operating.tests import pg_testdb
        if pg_testdb.psycopg is None:
            raise unittest.SkipTest("psycopg missing")
        cls.pgt = pg_testdb
        cls.db, cls.dsn = pg_testdb.create_db()
        cls.pg = pg_testdb.psycopg.connect(cls.dsn, autocommit=True)

    @classmethod
    def tearDownClass(cls):
        cls.pg.close()
        cls.pgt.drop_db(cls.db)

    def setUp(self):
        pg = self.pg
        pg.execute("DROP SCHEMA IF EXISTS ontology CASCADE")
        pg.execute(f"DROP SCHEMA IF EXISTS {ctd.HELD_SCHEMA} CASCADE")
        pg.execute("CREATE SCHEMA ontology")
        pg.execute("CREATE TABLE ontology.text_fields (field_id bigint, field_path text, "
                   "document_kind text, text_digest text)")
        pg.execute("CREATE TABLE ontology.text_chunks (chunk_id bigint, field_id bigint, "
                   "start int, body bytea, unit int)")
        self.journal = []

    def fill(self, n: int) -> None:
        cid = 0
        for i in range(n):
            kind = ("email", "teams_message", "document")[i % 3]
            path = "row.body_text" if i % 5 else ("row.body_text" if kind == "document"
                                                  else "row.subject")
            self.pg.execute("INSERT INTO ontology.text_fields VALUES (%s, %s, %s, %s)",
                            (i, path, kind, "a" * 64))
            for start in (0, 100):
                cid += 1
                self.pg.execute("INSERT INTO ontology.text_chunks VALUES (%s,%s,%s,%s,0)",
                                (cid, i, start, f"text {i} {start}".encode()))

    def chunks(self):
        return sorted(self.pg.execute("SELECT * FROM ontology.text_chunks").fetchall())

    def comms_body(self):
        return {r[0] for r in self.pg.execute(
            "SELECT field_id FROM ontology.text_fields WHERE field_path = 'row.body_text' "
            "AND document_kind IN ('email', 'teams_message')").fetchall()}

    def test_stage_moves_only_message_bodies_and_undo_puts_every_byte_back(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.setUp()
                self.fill(n)
                before = self.chunks()
                with mock.patch.object(ctd, "BATCH_FIELDS", 7):
                    moved = ctd.stage(self.pg, lambda: None, self.journal.append)
                    left = self.chunks()
                    self.assertEqual(moved, 2 * len(self.comms_body()))
                    self.assertFalse({r[1] for r in left} & self.comms_body())
                    self.assertEqual(len(left) + moved, len(before))
                    held = self.pg.execute(f"SELECT count(*), count(DISTINCT chunk_id) "
                                           f"FROM {ctd.HELD}").fetchone()
                    self.assertEqual(held, (moved, moved))
                    # fingerprints stay
                    self.assertEqual(self.pg.execute(
                        "SELECT count(*) FROM ontology.text_fields").fetchone()[0], n)
                    self.assertEqual(ctd.undo(self.pg, lambda: None, self.journal.append),
                                     moved)
                self.assertEqual(self.chunks(), before)

    def test_stage_refuses_when_a_login_role_could_read_the_held_text(self):
        from operating.pg import scratch_db
        su = self.pgt.psycopg.connect(scratch_db.superuser_dsn(self.dsn), autocommit=True)
        self.addCleanup(su.close)
        if not su.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user"
                          ).fetchone()[0]:
            self.skipTest("no superuser on the test cluster")
        role = "plx_ctd_test_reader"
        if not su.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone():
            su.execute(f"CREATE ROLE {role} LOGIN")
        self.addCleanup(su.execute, f"DROP OWNED BY {role}")
        self.fill(3)
        self.pg.execute(f"CREATE SCHEMA {ctd.HELD_SCHEMA}")
        self.pg.execute(f"GRANT USAGE ON SCHEMA {ctd.HELD_SCHEMA} TO {role}")
        with self.assertRaises(SystemExit):
            ctd.stage(self.pg, lambda: None, self.journal.append)
        self.assertEqual(len(self.chunks()), 6)     # nothing moved

    def test_confirm_needs_a_green_backup_taken_after_staging(self):
        self.fill(6)
        ctd.stage(self.pg, lambda: None, self.journal.append)
        staged = dt.datetime.now(dt.timezone.utc)
        old = {"ok": True, "finished_at": (staged - dt.timedelta(hours=1)).isoformat()}
        with self.assertRaises(SystemExit):
            ctd.confirm(self.pg, self.journal.append, staged, old)
        red = {"ok": False, "finished_at": (staged + dt.timedelta(hours=1)).isoformat()}
        with self.assertRaises(SystemExit):
            ctd.confirm(self.pg, self.journal.append, staged, red)
        self.assertIsNotNone(self.pg.execute("SELECT to_regclass(%s)", (ctd.HELD,)
                                             ).fetchone()[0])
        new = {"ok": True, "snapshot_id": "s1",
               "finished_at": (staged + dt.timedelta(hours=1)).isoformat()}
        ctd.confirm(self.pg, self.journal.append, staged, new)
        self.assertIsNone(self.pg.execute("SELECT to_regclass(%s)", (ctd.HELD,)
                                          ).fetchone()[0])
        self.assertEqual(self.journal[-1]["backup_snapshot"], "s1")

    def test_plan_digest_is_stable_and_counts_fingerprints(self):
        self.fill(9)
        a, b = ctd.plan(self.pg), ctd.plan(self.pg)
        self.assertEqual(a["digest"], b["digest"])
        self.assertEqual(a["fields"], len(self.comms_body()))
        self.assertEqual(a["fields_with_fingerprint"], a["fields"])


if __name__ == "__main__":
    unittest.main()
