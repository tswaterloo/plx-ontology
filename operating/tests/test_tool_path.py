"""The Ask's tool path (no cut-offs): no refusal rule and no
statement or call time limit on the Ask's reads; ``describe`` of a comms view never samples it
live; the view docs carry no system verdict. Fakes only: no database."""
import unittest

from operating import ontology_tools_sql as sql


class EveryRow(unittest.TestCase):
    """No row cap. A result's every row is kept (memory up to HELD_ROWS,
    then disk), read in order, paged and dropped with its result."""

    def test_a_result_past_the_held_rows_is_kept_whole_on_disk_and_read_in_pages(self):
        from operating.result_rows import RowStore
        from operating.ontology_tools_sql_rows import SHOWN_ROWS, _shown
        for n in (1, 10, 60, 4000):    # N = 1/10/60: no row lost or doubled; 4000 spills
            store = RowStore(held=50)
            store.extend((i, f"p{i}") for i in range(n))
            self.assertEqual(len(store), n)
            self.assertEqual(store.spilled(), n > 50)
            self.assertEqual([r[0] for r in store], list(range(n)))
            self.assertEqual(store[n - 1], [n - 1, f"p{n - 1}"])
            shown, cut, _ = _shown("sql://x", ["a", "b"], store, 0)
            self.assertEqual(shown[0]["cite"], "sql://x#row=0")
            self.assertEqual(shown[-1]["cite"] == f"sql://x#row={n - 1}",
                             n <= SHOWN_ROWS and not cut)
            # the next page starts where the first stopped
            if cut or n > SHOWN_ROWS:
                more, _, _ = _shown("sql://x", ["a", "b"], store, len(shown))
                self.assertEqual(more[0]["cite"], f"sql://x#row={len(shown)}")
            store.close()

    def test_the_file_goes_with_the_result_and_the_cap_constants_are_gone(self):
        import os
        from operating.result_rows import RowStore
        from operating.ontology_tools_sql_rows import _Results
        for name in ("MAX_ROWS", "FETCH_BYTES"):
            self.assertFalse(hasattr(sql, name), name)
        results = _Results(most=1)
        big = RowStore(held=2)
        big.extend([i] for i in range(10))
        path = big._path
        self.assertTrue(os.path.exists(path))
        results.put("a", {"rows": big})
        results.put("b", {"rows": []})       # "a" is the oldest past ``most``: dropped
        self.assertIsNone(results.get("a"))
        self.assertFalse(os.path.exists(path))


class NoCutOffs(unittest.TestCase):
    """Ask gets every tool with no limits: a statement is never refused for
    what it would read and has no statement time limit; the tool-path constants of the old
    refusal, deadline and budgets are gone."""

    def test_no_refusal_rule_and_no_read_budget_remains_in_the_tool_path(self):
        for name in ("COMMS_SCAN_COST", "COMMS_TABLES", "_comms_scan", "_scan_message",
                     "_bounded", "BOUND_DAYS", "STATEMENT_MS", "FULL_STATEMENT_MS",
                     "SEARCH_FULL_MS", "CANDIDATE_MS", "STEM_MS", "COUNT_MS", "ATTACH_MS",
                     "FULL_COSTLY_WAIT_SECONDS", "_costly_until"):
            self.assertFalse(hasattr(sql, name), name)

    def test_a_statement_has_no_time_limit(self):
        tool = sql.SqlTool.__new__(sql.SqlTool)
        self.assertEqual(tool._seconds(), 0.0)          # statement_timeout 0: none
        self.assertEqual(tool._seconds(True), 0.0)

    def test_the_asks_evidence_reads_are_never_cut_by_a_tool_call_limit(self):
        from operating import call_limits
        on = {call_limits.LIMITS_ENV: "on"}
        for name in ("plx.sql", "plx.search", "plx.open", "plx.sql_comms_search",
                     "plx.sql_comms_open", "plx.sql_records_search", "plx.legs",
                     "plx.read_document", "plx.prepare_write"):
            self.assertIsNone(call_limits.limit_for(name, on), name)
        self.assertIsNotNone(call_limits.limit_for("plx.investigate", on))   # others keep theirs

    def test_a_costly_statement_queues_for_a_slot_and_is_never_refused_for_waiting(self):
        import inspect
        self.assertNotIn("busy", inspect.getsource(sql.SqlTool._query)
                         if hasattr(sql.SqlTool, "_query") else "")


class StandbyRoute(unittest.TestCase):
    """Ask's reads run on the standby when it answers as a
    replica; nothing refuses or cuts; the primary (said, with why) when it cannot be used or
    has fallen behind past the bound (WAL shipping stalled)."""

    def setUp(self):
        from operating import standby_route
        self.route = standby_route
        standby_route.reset()
        self.addCleanup(standby_route.reset)

    def test_the_standby_when_it_is_a_replica_else_the_primary_with_the_reason(self):
        env = {self.route.DSN_ENV: "postgresql://standby/plx"}
        self.assertEqual(self.route.route("postgresql:///plx", env, probe=lambda d: None),
                         ("postgresql://standby/plx", None))
        self.route.reset()
        got = self.route.route("postgresql:///plx", env,
                               probe=lambda d: "the standby could not be reached (OSError)")
        self.assertEqual(got, ("postgresql:///plx",
                               "the standby could not be reached (OSError)"))
        # no standby set: the primary, said
        dsn, why = self.route.route("postgresql:///plx", {}, probe=lambda d: None)
        self.assertEqual(dsn, "postgresql:///plx")
        self.assertIn("no standby", why)

    def test_the_asks_own_standby_is_read_before_the_warm_ups(self):
        env = {self.route.DSN_ENV: "host=/run/warm", self.route.ASK_DSN_ENV: "host=/run/ask"}
        self.assertEqual(self.route.route("host=/run/primary", env, probe=lambda d: None),
                         ("host=/run/ask", None))
        self.route.reset()
        self.assertEqual(self.route.route("host=/run/primary", {self.route.DSN_ENV: "host=/w"},
                                          probe=lambda d: None), ("host=/w", None))

    def test_a_standby_behind_past_the_bound_is_the_primary_said_never_a_refusal(self):
        # owner 12-08: the standby takes the exploration load; a stalled one (WAL shipping
        # stopped) is not read stale: the primary reads it all, and the result says why
        sb = "host=/run/ask"
        self.assertIsNone(self.route.judge(sb, {"recovering": True, "seconds": 87.0,
                                                "bytes": 2_000_000}, {}))
        self.assertEqual(self.route.lag_of(sb)["seconds"], 87.0)
        why = self.route.judge(sb, {"recovering": True, "seconds": 900.0, "bytes": 9}, {})
        self.assertIn("900 s behind", why)
        self.assertEqual(self.route.lag_of(sb)["seconds"], 900.0)
        self.assertIn("promoted", self.route.judge(sb, {"recovering": False}, {}))
        # the bound is a setting; a value that is no positive number is the default, logged
        env = {self.route.ASK_MAX_LAG_ENV: "60"}
        self.assertIn("behind", self.route.judge(sb, {"recovering": True, "seconds": 87.0}, env))
        for bad in ("0", "-5", "soon", "nan-ish"):
            with self.assertLogs("operating.standby_route", "WARNING"):
                self.assertEqual(self.route.max_lag_seconds({self.route.ASK_MAX_LAG_ENV: bad}),
                                 self.route.MAX_LAG_SECONDS)
        # the route itself: behind -> the primary with that reason
        env = {self.route.ASK_DSN_ENV: sb}
        dsn, why = self.route.route("host=/run/primary", env,
                                    probe=lambda d: self.route.judge(
                                        d, {"recovering": True, "seconds": 999.0}, {}))
        self.assertEqual(dsn, "host=/run/primary")
        self.assertIn("999 s behind", why)

    def test_the_lag_is_measured_against_the_primarys_wal_and_clock(self):
        class Conn:
            def __init__(self, row):
                self.row, self.sent = row, []

            def execute(self, sql, params=None):
                self.sent.append((sql, params))
                row = self.row

                class R:
                    def fetchone(_):
                        return row
                return R()
        standby = Conn((True, "987/E000000", "2026-12-08T21:00:00+00:00"))
        caught_up = Conn((0, 87.6))
        self.assertEqual(self.route.measure_lag(standby, caught_up),
                         {"recovering": True, "bytes": 0, "seconds": 0.0})
        self.assertEqual(caught_up.sent[0][1], ("987/E000000", "2026-12-08T21:00:00+00:00"))
        self.assertEqual(self.route.measure_lag(standby, Conn((2149688, 87.6))),
                         {"recovering": True, "bytes": 2149688, "seconds": 87.6})
        # behind with no replayed commit yet: as far behind as can be (never "current")
        never = Conn((True, "0/0", None))
        self.assertEqual(self.route.measure_lag(never, Conn((5, None)))["seconds"],
                         float("inf"))
        self.assertEqual(self.route.measure_lag(Conn((False, None, None)), Conn((0, 0))),
                         {"recovering": False})

    def test_a_standby_that_fails_to_connect_is_the_primary_until_the_next_probe(self):
        env = {self.route.DSN_ENV: "postgresql://standby/plx"}
        self.route.failed("postgresql://standby/plx", "OperationalError")
        dsn, why = self.route.route("postgresql:///plx", env, probe=lambda d: None)
        self.assertEqual(dsn, "postgresql:///plx")
        self.assertIn("OperationalError", why)

    def test_the_result_says_where_it_was_read_and_as_of_when(self):
        import datetime as dt

        class Pg:
            def __init__(self, recovering):
                self.recovering = recovering

            def execute(self, text):
                at = dt.datetime(2026, 11, 23, 22, 30, 5, tzinfo=dt.timezone.utc)
                now = dt.datetime(2026, 11, 23, 22, 31, 0, tzinfo=dt.timezone.utc)

                class R:
                    def fetchone(_):
                        return (self.recovering, at if self.recovering else None, now)
                return R()
        sql._ROUTE.last, sql._ROUTE.lag = ("standby", None), None
        self.assertEqual(sql.data_as_of(Pg(True)),
                         {"read_from": "standby", "as_of": "2026-11-23T22:30:05+00:00"})
        # the standby's lag at its last probe goes into the working
        sql._ROUTE.lag = {"seconds": 87.6, "bytes": 2149688, "checked_at": 0}
        self.assertEqual(sql.data_as_of(Pg(True))["standby_lag_seconds"], 87.6)
        self.assertNotIn("standby_lag_seconds", sql.data_as_of(Pg(False)))
        sql._ROUTE.lag = None
        sql._ROUTE.last = ("primary", "the standby could not be reached (OSError)")
        got = sql.data_as_of(Pg(False))
        self.assertEqual((got["read_from"], got["as_of"]), ("primary", "2026-11-23T22:31:00+00:00"))
        self.assertIn("the standby could not be reached", got["note"])

    def test_a_call_waits_for_a_connection_however_long_never_refused(self):
        import inspect
        self.assertNotIn("PoolTimeout", inspect.getsource(sql._lent))
        self.assertIn("timeout=None", inspect.getsource(sql._pool))


class Describe(unittest.TestCase):
    def test_a_missing_or_ungranted_column_health_is_said_never_a_live_scan(self):
        class Pg:
            def transaction(self):
                raise PermissionError("denied")
        got = sql.SqlTool._health(Pg(), "emails")
        self.assertEqual(got["columns"], [])
        self.assertIn("not been measured", got["note"])

    def test_what_the_refresh_measured_is_what_describe_says(self):
        import contextlib
        import datetime as dt

        class Pg:
            @contextlib.contextmanager
            def transaction(self):
                yield

            def execute(self, text, params):
                assert params == ("emails",)

                class R:
                    def fetchall(_):
                        return [("subject", 0.9876543, 1200, 0.0, dt.date(2026, 11, 23),
                                 "text", 0.0123456, None, None),
                                ("ordered", 1.0, 80, None, dt.date(2026, 11, 23), "date",
                                 0.417, "2026-03-28", "2026-11-20")]
                return R()
        got = sql.SqlTool._health(Pg(), "emails")
        self.assertEqual(got["columns"], [
            {"column": "subject", "fill": 0.9877, "distinct": 1200, "cut_share": 0.0,
             "measured": "2026-11-23", "kind": "text", "commonest_share": 0.0123},
            {"column": "ordered", "fill": 1.0, "distinct": 80, "cut_share": None,
             "measured": "2026-11-23", "kind": "date", "commonest_share": 0.417,
             "range": ["2026-03-28", "2026-11-20"]}])


class Docs(unittest.TestCase):
    def test_the_payables_views_state_what_their_rows_are_without_a_verdict(self):
        d = sql._dictionary()
        for view in ("supplier_balances", "supplier_invoices"):
            about = d[view]["about"]
            for word in ("pilot data", "not used", "system of record", "official",
                         "still a pilot"):
                self.assertNotIn(word, about, view)
        self.assertIn("supplier_invoices (source_systems bc)", d["supplier_balances"]["about"])


if __name__ == "__main__":
    unittest.main()
