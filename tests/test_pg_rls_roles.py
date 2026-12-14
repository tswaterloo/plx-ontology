"""operating.pg.rls roles on a throwaway test-cluster database: with RLS on a table, the
owner's Ask role (``plx_ask_full``) reads every row through the full policy (never by a
superuser login or BYPASSRLS), the reader role reads only what its policy admits, and a role
that may SELECT the table but that no policy admits is named (``blind_readers``) before RLS
could silently show it nothing.

Evidence label: isolated-fixture (a throwaway database on the test cluster).
"""
from __future__ import annotations

import unittest

from operating.pg import rls


class RlsRoleTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from operating.tests import pg_testdb
        if pg_testdb.psycopg is None:
            raise unittest.SkipTest("psycopg missing")
        from operating.pg import scratch_db
        cls.pgt = pg_testdb
        cls.db, dsn = pg_testdb.create_db()
        cls.su = scratch_db.superuser_dsn(dsn)
        psycopg = pg_testdb.psycopg
        cls.conn = psycopg.connect(cls.su, autocommit=True)
        if not cls.conn.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user"
                                ).fetchone()[0]:
            cls.conn.close()
            pg_testdb.drop_db(cls.db)
            raise unittest.SkipTest("no superuser login on the test cluster")
        c = cls.conn
        # roles are cluster-wide: made only when missing, NOLOGIN, as the served cluster has
        for role in ("plx_ask_full", "plx_api", "plx_rls_test_blind"):
            if not c.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone():
                c.execute(f"CREATE ROLE {role} NOLOGIN")
        c.execute("CREATE SCHEMA t")
        c.execute("CREATE TABLE t.mail (k int, aud text)")
        c.execute("INSERT INTO t.mail VALUES (1, 'a'), (2, 'b'), (3, 'b')")
        rls.ensure_roles(c, reader_members=("plx_api",),
                         full_members=("plx_api", "plx_ask_full"))
        for role in ("plx_ask_full", "plx_rls_test_blind", rls.READER_ROLE):
            c.execute(f"GRANT USAGE ON SCHEMA t TO {role}")
            c.execute(f"GRANT SELECT ON t.mail TO {role}")
        for stmt in rls.policy_ddl("t.mail", "aud = current_setting('plx.t_aud', true)"):
            c.execute(stmt)

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()
        cls.pgt.drop_db(cls.db)

    def _count_as(self, role: str, aud: str | None = None) -> int:
        with self.conn.transaction():
            self.conn.execute("SELECT set_config('role', %s, true)", (role,))
            if aud is not None:
                self.conn.execute("SELECT set_config('plx.t_aud', %s, true)", (aud,))
            n = self.conn.execute("SELECT count(*) FROM t.mail").fetchone()[0]
            self.conn.execute("RESET ROLE")
        return n

    def test_owner_role_reads_all_by_policy_reader_only_its_rows(self):
        self.conn.execute("ALTER TABLE t.mail ENABLE ROW LEVEL SECURITY")
        try:
            self.assertEqual(self._count_as("plx_ask_full"), 3)
            self.assertEqual(self._count_as(rls.READER_ROLE, "b"), 2)
            self.assertEqual(self._count_as(rls.READER_ROLE), 0)   # unset: nothing
            # a full reader by policy, not by an attribute that skips every policy
            sup, byp = self.conn.execute(
                "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = 'plx_ask_full'"
            ).fetchone()
            self.assertEqual((sup, byp), (False, False))
            # the role no policy admits reads nothing and no error: what blind_readers names
            self.assertEqual(self._count_as("plx_rls_test_blind"), 0)
        finally:
            self.conn.execute("ALTER TABLE t.mail DISABLE ROW LEVEL SECURITY")

    def test_blind_readers_names_only_the_role_no_policy_admits(self):
        got = rls.blind_readers(self.conn, ["t.mail", "t.absent"])
        self.assertEqual(got, {"t.mail": ["plx_rls_test_blind"]})

    def test_search_policy_admits_exactly_the_readers_keys_and_markings(self):
        c = self.conn
        c.execute("CREATE SCHEMA IF NOT EXISTS search")
        c.execute("CREATE TABLE search.chunks (chunk_id int, audience_key text, "
                  "markings text[])")
        c.execute("INSERT INTO search.chunks VALUES (1, 'a', '{}'), (2, 'a', '{finance}'), "
                  "(3, 'b', '{}'), (4, 'c', '{pii}')")
        c.execute("ANALYZE search.chunks")
        c.execute(f"GRANT USAGE ON SCHEMA search TO {rls.READER_ROLE}")
        c.execute(f"GRANT SELECT ON search.chunks TO {rls.READER_ROLE}")
        rls.ensure_array_op(c)
        rls.ensure_array_op(c)   # idempotent
        for stmt in rls.policy_ddl("search.chunks", rls.search_rule("chunks")):
            c.execute(stmt)
        c.execute("ALTER TABLE search.chunks ENABLE ROW LEVEL SECURITY")
        try:
            def ids(aud, held):
                with c.transaction():
                    c.execute("SELECT set_config('role', %s, true)", (rls.READER_ROLE,))
                    if aud is not None:
                        c.execute("SELECT set_config(%s, %s, true), set_config(%s, %s, true)",
                                  (rls.AUDIENCE, aud, rls.HELD_SETTING, held))
                    got = [r[0] for r in c.execute(
                        "SELECT chunk_id FROM search.chunks ORDER BY 1")]
                    c.execute("RESET ROLE")
                return got
            self.assertEqual(ids('["a","b"]', '[]'), [1, 3])
            self.assertEqual(ids('["a","b"]', '["finance"]'), [1, 2, 3])
            self.assertEqual(ids('["c"]', '["pii"]'), [4])
            self.assertEqual(ids(None, None), [])            # unset: nothing (fail closed)
            # the planner sizes the policy as it sizes no policy (neqsel's constant), so a
            # reader's statement keeps the API's plan (12-10: 48 of 19,159 rows before)
            est = c.execute("EXPLAIN (FORMAT JSON) SELECT 1 FROM search.chunks c WHERE "
                            f"ARRAY[c.audience_key] {rls.ARRAY_OP} ARRAY['a']").fetchone()[0]
            self.assertGreaterEqual(est[0]["Plan"]["Plan Rows"], 3)
        finally:
            c.execute("ALTER TABLE search.chunks DISABLE ROW LEVEL SECURITY")

    def test_classes_step_has_its_own_switch_and_kinds(self):
        self.assertEqual([rls.kind_of(t) for t in ("biz.emails", "biz.comm_text",
                                                    "search.chunks", "ontology.text_fields",
                                                    "biz.purchase_orders")],
                         ["comms", "comms", "search", "text", rls.CLASSES])
        db = self.conn.execute("SELECT current_database()").fetchone()[0]
        self.conn.execute(f'ALTER DATABASE "{db}" SET {rls.CLASSES_SWITCH} = \'on\'')
        try:
            self.assertTrue(rls.switch_on(self.conn, rls.CLASSES_SWITCH))
            self.assertFalse(rls.switch_on(self.conn))   # the reader-role switch stays off
        finally:
            self.conn.execute(f'ALTER DATABASE "{db}" RESET {rls.CLASSES_SWITCH}')
        with self.assertRaises(rls.RlsError):
            rls.enable(self.conn, only="comms")

    def test_the_served_full_members_include_the_owner_ask_role(self):
        from operating.pg import sql_views
        self.assertIn(sql_views.FULL_ROLE, rls.FULL_MEMBERS)


if __name__ == "__main__":
    unittest.main()
