"""plx_eval reads biz.page_requests (migration 0147): the resident History builder runs on a
Spark reading the standby as plx_eval, and its first read each loop is the History tabs people
asked for. Until 0147 every shard failed "permission denied for table page_requests" (0064 had
revoked it) and no History tab was rebuilt after the 11-24 fill. Applied on a fresh database,
the migrations leave plx_eval able to read the request queue and the stored items the builder
reads, and to write neither."""
from __future__ import annotations

import unittest

from operating.tests import pg_testdb

MIGRATIONS = pg_testdb.schema_migrations(since="0006")


class HistoryRequestsEvalRead(unittest.TestCase):
    def setUp(self):
        import psycopg
        name, self.dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, name)
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            pg.execute("DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = "
                       "'plx_eval') THEN CREATE ROLE plx_eval NOLOGIN; END IF; END $$")
            pg_testdb.apply_migrations(pg, MIGRATIONS)

    def privileges(self, pg, table):
        return {p for p in ("SELECT", "INSERT", "UPDATE", "DELETE")
                if pg.execute("SELECT has_table_privilege('plx_eval', %s, %s)",
                              (table, p)).fetchone()[0]}

    def test_the_history_builder_reads_its_queue_and_writes_nothing(self):
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            self.assertEqual(self.privileges(pg, "biz.page_requests"), {"SELECT"})
            pg.execute("REVOKE SELECT ON biz.page_requests FROM plx_eval")   # the 11-24..12-16 state
            self.assertEqual(self.privileges(pg, "biz.page_requests"), set())
            pg_testdb.apply_migrations(pg, [m for m in MIGRATIONS if m.name.startswith("0147")])
            self.assertEqual(self.privileges(pg, "biz.page_requests"), {"SELECT"})


if __name__ == "__main__":
    unittest.main()
