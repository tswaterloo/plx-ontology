"""plx_eval reads every assist table (migration 0133): Spark runs read the standby as
plx_eval, and on 12-14 the weekly work graph found assist.work_types (0104) unreadable and read
every message as unlabelled, because 0062's grant covered only the tables that existed then.
Applied on a fresh database the migrations leave no assist relation plx_eval cannot SELECT, a
table the migrating role adds later is readable too, and plx_eval still writes nothing.

One table is withheld on purpose: 0150 revokes plx_eval from
assist.meeting_items and grants its view assist.meeting_items_eval instead, which shows no hr-
or pii-marked meeting's item. So plx_eval reads exactly that view and never the table."""
from __future__ import annotations

import unittest

from operating.tests import pg_testdb

MIGRATIONS = pg_testdb.schema_migrations(since="0006")
# table plx_eval must NOT read -> (the view it reads instead, the migration that decides it)
WITHHELD = {"meeting_items": ("meeting_items_eval", "0150")}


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
            self.assertEqual(self.unreadable(pg), sorted(WITHHELD))
            for view, _ in WITHHELD.values():
                self.assertTrue(pg.execute("SELECT has_table_privilege('plx_eval', "
                                           "%s, 'SELECT')", ("assist." + view,)).fetchone()[0])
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
            self.assertEqual(self.unreadable(pg), sorted(WITHHELD))
            pg.execute("REVOKE SELECT ON assist.work_types FROM plx_eval")   # the 12-14 state
            self.assertEqual(self.unreadable(pg), sorted(["work_types", *WITHHELD]))
            # replayed in order: 0133's repair grants every table, then each later
            # migration that withholds one revokes it again
            again = ("0133", *(m for _, m in WITHHELD.values()))
            pg_testdb.apply_migrations(pg, [m for m in MIGRATIONS if m.name[:4] in again])
            self.assertEqual(self.unreadable(pg), sorted(WITHHELD))


if __name__ == "__main__":
    unittest.main()
