"""The one alerts table (operating.pg.alerts) and its door read, in a throwaway database.

The fixed-threshold rules that used to fill the table are retired (owner 12-08/12-09): the
model's judgement (``operating.alert_judge``) writes it now. What stays is plumbing: the
table is the migrations' own, the named ``read`` shows a reader only what every class,
column class and comms unit it was computed from allows (a restricted reader sees nothing
more), and migration 0124 removes the retired rules' rows without touching the model's.
isolated-fixture."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

from operating.pg import alerts as al
from operating.tests import pg_testdb

S = "biz_alert_t"
ME = "ann@ours.example"
MIGRATIONS = Path(al.__file__).parent / "migrations"


def _body(*names: str) -> str:
    sql = "".join((MIGRATIONS / n).read_text() for n in names)
    return "\n".join(ln for ln in sql.splitlines() if not ln.startswith("--"))


class AlertsTable(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        cls.name, cls.dsn = pg_testdb.create_db()
        cls.addClassCleanup(pg_testdb.drop_db, cls.name)
        cls.conn = psycopg.connect(cls.dsn, autocommit=True)
        cls.addClassCleanup(cls.conn.close)
        cls.conn.execute(f"CREATE SCHEMA IF NOT EXISTS {S}")

    def setUp(self):
        for t in ("alerts", "alert_runs"):
            self.conn.execute(f"DROP TABLE IF EXISTS {S}.{t}")
        al.ensure(self.conn, S)

    def put(self, rule, handle, *, cls=1, needs=(1,), col_needs=(), units=(), private=False,
            concerns="", mailbox=None, ai_ok=True, kind="model"):
        self.conn.execute(
            f"INSERT INTO {S}.alerts (rule, kind, record_table, handle, concerns, private, "
            "mailbox, why, since, first_seen, last_seen, state, access_class, needs, col_needs, "
            "units, ai_ok) VALUES (%s, %s, 'records', %s, %s, %s, %s, 'w', now(), now(), now(), "
            "'open', %s, %s, %s, %s, %s)",
            (rule, kind, handle, concerns, private, mailbox, cls, list(needs), list(col_needs),
             list(units), ai_ok))

    def read(self, classes, **kw):
        return {r["handle"] for r in al.read(self.conn, classes=classes, schema=S, **kw)}

    def test_the_migrations_are_the_tables_ddl(self):
        body = _body("0044_alerts.sql", "0045_alerts_read_time.sql",
                     "0086_alerts_int_classes.sql", "0122_alerts_judged.sql")
        self.assertEqual([st.strip().rstrip(";") for st in body.split(";\n") if st.strip()],
                         [st.strip() for st in al._ddl("biz")])

    def test_a_restricted_reader_sees_only_what_every_row_it_came_from_allows(self):
        self.put("model_alert", "a1", cls=1, needs=(1,))
        self.put("model_alert", "a2", cls=2, needs=(1, 2), ai_ok=False)
        self.put("model_alert", "a3", cls=1, needs=(1,), col_needs=(5,))
        self.put("model_alert", "own", cls=1, needs=(1,), private=True, concerns=ME)
        self.put("model_alert", "m1", cls=None, needs=(), units=(7,), mailbox=ME)
        self.assertEqual(self.read([1]), {"a1"})
        self.assertEqual(self.read([2]), set())                       # needs class 1 too
        self.assertEqual(self.read([1, 2]), {"a1", "a2"})
        self.assertEqual(self.read([1, 2], ai=True), {"a1"})          # never for AI
        self.assertEqual(self.read([1], col_classes=[5]), {"a1", "a3"})
        self.assertEqual(self.read([1], me=[ME]), {"a1", "own"})      # private: theirs only
        self.assertEqual(self.read([1], me=["cy@ours.example"]), {"a1"})
        self.assertEqual(self.read([], units=[7], mailboxes=[ME]), {"m1"})
        self.assertEqual(self.read([], units=[7]), set())             # not their mailbox
        self.assertEqual(self.read([]), set())                        # nothing given: nothing
        with self.assertRaises(ValueError):
            al.read(self.conn, classes=[1], units="7", schema=S)
        with self.assertRaises(ValueError):
            al.read(self.conn, classes="1", schema=S)
        with self.assertRaises(ValueError):
            al.read(self.conn, classes=[1], state="closed", schema=S)

    def test_an_alert_from_no_guarded_row_can_never_be_stored(self):
        import psycopg
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.put("model_alert", "x", cls=None, needs=(), units=())

    def test_0124_removes_the_retired_rules_rows_and_keeps_the_models(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.conn.execute(f"DELETE FROM {S}.alerts")
                for i in range(n):
                    self.put("po_late", f"r{i}")
                    self.put("model_alert", f"j{i}", private=True, concerns=ME)
                for rule in ("po_late", "model_alert"):
                    self.conn.execute(f"INSERT INTO {S}.alert_runs (rule, run_at, status) "
                                      "VALUES (%s, now(), 'ok') ON CONFLICT (rule) DO NOTHING",
                                      (rule,))
                self.conn.execute(re.sub(r"\bbiz\b", S, _body("0124_alerts_rules_retired.sql")))
                rows = self.conn.execute(f"SELECT rule, count(*) FROM {S}.alerts "
                                         "GROUP BY rule").fetchall()
                self.assertEqual(dict(rows), {"model_alert": n})
                runs = {r[0] for r in self.conn.execute(f"SELECT rule FROM {S}.alert_runs")}
                self.assertEqual(runs, {"model_alert"})

    def test_no_rule_runner_is_left(self):
        """The retired rules cannot come back through this module: no runner, no rule
        declarations, no thresholds (``tests.test_no_hardcoded_cases`` ratchets the names)."""
        for gone in ("RULES", "Rule", "run", "run_rule", "rule_sql", "OWED_TESTS",
                     "is_automated_reply_alert", "page_view_ddl"):
            self.assertFalse(hasattr(al, gone), gone)
        with self.assertRaises(SystemExit):
            al.main(["run"])


if __name__ == "__main__":
    unittest.main()
