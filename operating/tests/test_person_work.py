"""The matters cycle counts each person's work by record type into assist.person_work (0102), the
only thing Home's start reads (the API may not read assist.actions)."""

from __future__ import annotations

import json
import unittest

from operating import person_work as pw
from operating.tests import pg_testdb

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None


class PersonWork(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.name, cls.dsn = pg_testdb.create_db()
        cls.addClassCleanup(pg_testdb.drop_db, cls.name)

    def setUp(self):
        from operating.pg.migrate import MIGRATIONS_DIR
        self.pg = psycopg.connect(self.dsn, autocommit=True)
        self.addCleanup(self.pg.close)
        p = self.pg
        p.execute("DROP SCHEMA IF EXISTS assist CASCADE; DROP SCHEMA IF EXISTS biz CASCADE; "
                  "CREATE SCHEMA assist; CREATE SCHEMA biz")
        p.execute("CREATE TABLE assist.actions (action_key text, person text, at timestamptz, "
                  "fields jsonb, not_human text)")
        p.execute("CREATE TABLE biz.records (record_id text, type text)")
        p.execute((MIGRATIONS_DIR / "0102_assist_person_work.sql").read_text(encoding="utf-8"))
        for rid, t in (("PO:1", "PurchaseOrder"), ("PO:2", "PurchaseOrder"), ("B:1", "Batch")):
            p.execute("INSERT INTO biz.records VALUES (%s, %s)", (rid, t))
        self.n = 0

    def act(self, person, records, *, days_ago=1, not_human=""):
        self.n += 1
        self.pg.execute("INSERT INTO assist.actions VALUES (%s, %s, now() - make_interval(days => %s), "
                        "%s, %s)", (f"a{self.n}", person, days_ago,
                                    json.dumps({"records": records}), not_human))

    def counts(self):
        return {(p, t): n for p, t, n in self.pg.execute(
            "SELECT person, record_type, records FROM assist.person_work")}

    def test_distinct_records_per_type_window_and_people_only(self):
        self.act("ANN", ["PO:1", "PO:2"])
        self.act("ann", ["PO:1", "B:1"])            # the same PO again counts once; case folded
        self.act("ann", ["B:1"], days_ago=200)      # outside the window
        self.act("bob", ["PO:1"], not_human="scheduled_send")   # not a person's act
        self.act("bob", ["MISSING:9"])              # a record the store does not hold
        got = pw.store(self.pg)
        self.assertEqual(self.counts(), {("ann", "PurchaseOrder"): 2, ("ann", "Batch"): 1})
        self.assertEqual((got["people"], got["rows"]), (1, 2))

    def test_each_count_replaces_the_last_whole(self):
        self.act("ann", ["PO:1"])
        pw.store(self.pg)
        self.pg.execute("DELETE FROM assist.actions")
        self.act("bob", ["B:1"])
        pw.store(self.pg)
        self.assertEqual(self.counts(), {("bob", "Batch"): 1})

    def test_cardinality_1_10_60_people_nothing_lost(self):
        for n in (1, 10, 60):
            self.pg.execute("DELETE FROM assist.actions")
            for i in range(n):
                self.act(f"p{i}", ["PO:1", "B:1"])
            pw.store(self.pg)
            self.assertEqual(len(self.counts()), 2 * n)


if __name__ == "__main__":
    unittest.main()
