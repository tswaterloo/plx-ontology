import unittest

from operating import exclusion_leak


class _Cur:
    def __init__(self, names):
        self.names = names

    def execute(self, sql, params):
        self.sql, self.params = sql, params

    def fetchall(self):
        return [(n,) for n in self.names]


class StagingTablesLeftOut(unittest.TestCase):
    def test_a_refreshs_build_and_swap_tables_are_not_scanned(self):
        cur = _Cur(["emails", "emails_next", "sales_invoice_lines_next", "plan_section_items_new",
                    "emails_ship", "orders_old", "next_steps", "purchase_orders"])
        self.assertEqual(exclusion_leak._tables(cur, "biz"),
                         ["emails", "next_steps", "purchase_orders"])
        self.assertEqual(cur.params, ("biz",))


class UnreadableTableFailsTheScan(unittest.TestCase):
    """A table of a door schema the scan's login may not read is still listed, so its count
    fails the scan (the finding) instead of being left out: listed from information_schema
    as plx_eval, three biz tables were silently not scanned (12-02).
    Evidence label: ``isolated-fixture`` (a scratch database, made-up schema and role)."""

    def test_a_table_the_login_may_not_read_is_listed_and_its_count_refused(self):
        import psycopg
        from operating.tests import pg_testdb
        name, dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, name)
        role = f"leak_reader_{name}"[:60]
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(f"CREATE ROLE {role} NOLOGIN")
            self.addCleanup(self._drop_role, dsn, role)
            c.execute("CREATE SCHEMA leakt")
            c.execute("CREATE TABLE leakt.door_state (k int)")
            c.execute("CREATE TABLE leakt.granted (access_class int, handle text)")
            c.execute("CREATE TABLE leakt.not_granted (access_class int, handle text)")
            c.execute("CREATE TABLE leakt.other (handle text)")
            c.execute(f"GRANT USAGE ON SCHEMA leakt TO {role}")
            c.execute(f"GRANT SELECT ON leakt.granted TO {role}")
            c.execute(f"SET ROLE {role}")
            with c.cursor() as cur:
                self.assertEqual(exclusion_leak._schemas(cur), ["leakt"])
                self.assertEqual(exclusion_leak._tables(cur, "leakt"),
                                 ["granted", "not_granted"])
                with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                    cur.execute("SELECT count(*) FROM leakt.not_granted")

    @staticmethod
    def _drop_role(dsn, role):
        import psycopg
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(f"DROP OWNED BY {role}")
            c.execute(f"DROP ROLE IF EXISTS {role}")


class OwnItemsOutsideTheSet(unittest.TestCase):
    """Since 2026-12-14 the captures read an excluded person's own calendar: a decided
    version of it the people set lacks is counted like one of their mailbox; a chat they are
    in, the transcript of a meeting they organised (read like any, owner 2026-12-13),
    another person's calendar and an undecided version (past ``covered_ver``) are not.
    Evidence label: ``isolated-fixture`` (a scratch database, made-up ids)."""

    def test_their_mailbox_and_calendar_are_checked_chats_and_transcripts_are_not(self):
        import psycopg
        from operating.tests import pg_testdb
        name, dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, name)
        them, other = "0e0e0e0e-0000-4000-8000-00000000e0e1", "0000aaaa-0000-4000-8000-0000000000a1"
        rows = [  # (handle, ver, in the set)
            (f"graph-mail://{them}/inbox/m1@g-1", 5, False),          # counted: mailbox
            (f"graph-mail://{them}/inbox/m2@g-2", 5, True),
            (f"calendar-event://{them}/ev1@g-3", 5, False),           # counted: calendar
            (f"calendar-event://{them}/ev2@g-4", 9, False),           # undecided (ver > 7)
            (f"meeting-transcript://{them}/mt/t1@g-5", 5, False),     # not theirs alone
            (f"meeting-transcript://{them}/mt/t2@g-6", 5, True),
            (f"calendar-event://{other}/ev3@g-7", 5, False),          # someone else's
            (f"teams-chat://19:{other}_{them}@unq.gbl.spaces/c1@g-8", 5, False),  # a chat
        ]
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute("CREATE SCHEMA IF NOT EXISTS ontology")
            c.execute("CREATE TABLE ontology.object_versions (l1_handle text, ver int)")
            c.execute("CREATE TABLE ontology.people_excluded_objects (l1_handle text)")
            for handle, ver, held in rows:
                c.execute("INSERT INTO ontology.object_versions VALUES (%s, %s)", (handle, ver))
                if held:
                    c.execute("INSERT INTO ontology.people_excluded_objects VALUES (%s)",
                              (handle,))
            with c.cursor() as cur:
                found = exclusion_leak.own_outside_set(cur, [them], 7)
        self.assertEqual(found, {"mailbox_versions": 1, "calendar_versions": 1})
        from operating import ops_alarms
        self.assertEqual({k for k, _label in ops_alarms.LEAK_LABELS} & set(found), set(found))


class UndefinedTable(Exception):
    pass


class SwapRetry(unittest.TestCase):
    def _run(self, outcomes):
        import tempfile
        from pathlib import Path
        calls, naps = [], []

        def scanner(*a):
            calls.append(1)
            out = outcomes[min(len(calls), len(outcomes)) - 1]
            if isinstance(out, Exception):
                raise out
            return out
        with tempfile.TemporaryDirectory() as d:
            status = exclusion_leak.run(Path(d), "dsn", {}, scanner=scanner, sleep=naps.append)
        return status, len(calls), naps

    def test_a_view_swapped_mid_scan_is_rerun_once(self):
        status, n, naps = self._run([UndefinedTable(), {"ok": True, "served_total": 0}])
        self.assertTrue(status["ok"])
        self.assertEqual((n, len(naps)), (2, 1))

    def test_a_real_fault_is_not_retried_and_a_second_swap_failure_is_reported(self):
        status, n, _ = self._run([ValueError("x")])
        self.assertEqual((status["ok"], n), (False, 1))
        status, n, _ = self._run([UndefinedTable()])
        self.assertEqual((status["ok"], n), (False, 2))
        self.assertIn("UndefinedTable", status["error"])


if __name__ == "__main__":
    unittest.main()
