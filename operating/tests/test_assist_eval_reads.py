"""plx_eval reads every assist table (migration 0133): Spark runs read the standby as
plx_eval, and on 12-14 the weekly work graph found assist.work_types (0104) unreadable and read
every message as unlabelled, because 0062's grant covered only the tables that existed then.
Applied on a fresh database the migrations leave no assist relation plx_eval cannot SELECT, a
table the migrating role adds later is readable too, and plx_eval still writes nothing."""
from __future__ import annotations

import unittest

from operating.tests import pg_testdb

MIGRATIONS = pg_testdb.schema_migrations(since="0006")


class AssistEvalReads(unittest.TestCase):
    def setUp(self):
        import psycopg
        name, self.dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, name)
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            pg.execute("DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = "
                       "'plx_eval') THEN CREATE ROLE plx_eval NOLOGIN; END IF; END $$")
            pg_testdb.apply_migrations(pg, MIGRATIONS)

    def unreadable(self, pg):
        return [r[0] for r in pg.execute(
            "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'assist' AND c.relkind IN ('r', 'p', 'v', 'm') "
            "AND NOT has_table_privilege('plx_eval', c.oid, 'SELECT') ORDER BY 1").fetchall()]

    def test_every_assist_relation_is_readable_and_none_writable(self):
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            names = [r[0] for r in pg.execute(
                "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = "
                "c.relnamespace WHERE n.nspname = 'assist' AND c.relkind IN ('r', 'p')")]
            self.assertIn("work_types", names)
            self.assertEqual(self.unreadable(pg), [])
            writable = pg.execute(
                "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'assist' AND c.relkind IN ('r', 'p') AND (has_table_privilege("
                "'plx_eval', c.oid, 'INSERT') OR has_table_privilege('plx_eval', c.oid, 'UPDATE') "
                "OR has_table_privilege('plx_eval', c.oid, 'DELETE'))").fetchone()[0]
            self.assertEqual(writable, 0)

    def test_a_table_added_later_is_readable_too(self):
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            pg.execute("CREATE TABLE assist.made_later (k text PRIMARY KEY)")
            pg.execute("REVOKE ALL ON assist.made_later FROM PUBLIC")
            self.assertEqual(self.unreadable(pg), [])
            pg.execute("REVOKE SELECT ON assist.work_types FROM plx_eval")   # the 12-14 state
            self.assertEqual(self.unreadable(pg), ["work_types"])
            pg_testdb.apply_migrations(pg, [m for m in MIGRATIONS if m.name.startswith("0133")])
            self.assertEqual(self.unreadable(pg), [])


if __name__ == "__main__":
    unittest.main()
