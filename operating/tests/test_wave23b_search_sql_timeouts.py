"""Wave 23B tests: per-source plx.search timeout tuning (a longer mail leg than the
sharepoint/original leg), per-source comms PG statement_timeout (each inside its own leg, the
mail one the longer), and hard interactive
SqlTool._read() statement_timeout (25000ms default, PLX_SQL_READ_TIMEOUT_MS override)."""
from __future__ import annotations

import threading
import time
import unittest
from unittest import mock

from operating import ontology_tools_search as ots
from operating import ontology_tools_sql as sqlt
from operating.ontology_tools_identity import ToolError


class PerSourceSearchTimeoutTests(unittest.TestCase):
    def test_default_budgets_give_mail_the_longer_leg_and_both_fit_the_outer_deadline(self) -> None:
        # owner 12-08: one safety ceiling (operating.runaway): every leg the same, inside
        # the outer deadline
        source, mail = ots.SOURCE_TIMEOUT_SECONDS, ots.MAIL_SOURCE_TIMEOUT_SECONDS
        self.assertLessEqual(source, mail)
        self.assertLess(mail, ots.OUTER_TIMEOUT_SECONDS)
        self.assertLessEqual(ots.OUTER_TIMEOUT_SECONDS, ots.OUTER_TIMEOUT_MAX_SECONDS)
        self.assertLessEqual(mail, ots.SOURCE_TIMEOUT_MAX_SECONDS)
        self.assertEqual(ots._leg_timeout_seconds(["graph_mail"]), mail)
        self.assertEqual(ots._leg_timeout_seconds(["graph_mail", "teams"]), mail)
        self.assertEqual(ots._leg_timeout_seconds(["sharepoint"]), source)
        self.assertEqual(ots._leg_timeout_seconds(["sharepoint", "original"]), source)
        self.assertEqual(ots._leg_timeout_seconds(["records"]), source)
        self.assertEqual(ots._leg_timeout_seconds(["graph_mail", "sharepoint"], allow_mail=False), source)

    def test_slow_mail_succeeds_while_hung_sharepoint_times_out_at_shorter_budget(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)

        def slow_mail_comms(arguments):
            time.sleep(0.25)
            return {
                "documents": [{"citation": "graph-mail://m/42", "kind": "email", "date": "2026-11-20"}],
                "searched": {"sources": ["graph_mail"]},
                "completeness": {"complete": True, "truncated": False},
            }

        def hung_docs(arguments):
            release.wait(30)
            return {
                "documents": [],
                "searched": {"sources": list(arguments.get("sources") or ())},
                "completeness": {"complete": True, "truncated": False},
            }

        with mock.patch.object(ots, "SOURCE_TIMEOUT_SECONDS", 0.12), \
                mock.patch.object(ots, "MAIL_SOURCE_TIMEOUT_SECONDS", 1.0):
            t0 = time.monotonic()
            got = ots.run(
                hung_docs,
                {"query": "shipment update", "sources": ["graph_mail", "sharepoint", "original"]},
                call_comms=slow_mail_comms,
            )
            elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 1.5)
        self.assertEqual([d["citation"] for d in got["documents"]], ["graph-mail://m/42"])
        self.assertEqual(got.get("timed_out_sources"), ["sharepoint", "original"])
        self.assertTrue(any(g.get("reason") == "timeout" for g in got.get("gaps") or ()))

    def test_p1_5_parse_timeout_seconds_validates_bad_nan_inf_negative_and_clamps(self) -> None:
        for bad in ("bad", "nan", "NaN", "0", "-5", "inf", "-inf", "", None):
            self.assertEqual(ots._parse_timeout_seconds(bad, 10.0), 10.0, repr(bad))
        self.assertEqual(ots._parse_timeout_seconds("1e300", 10.0), ots.SOURCE_TIMEOUT_MAX_SECONDS)
        self.assertEqual(ots._parse_timeout_seconds("0.001", 10.0), ots.SOURCE_TIMEOUT_MIN_SECONDS)
        self.assertEqual(ots._parse_timeout_seconds("15.5", 10.0), 15.5)

    def test_p1_6_default_all_sources_isolates_sharepoint_on_its_budget_from_the_mail_budget(self) -> None:
        """Full-reader default search (sources=None): SharePoint runs in its own isolated
        comms leg so a stalled SharePoint scan times out cleanly without cancelling or stalling
        a slow graph_mail search on the longer mail budget."""
        release = threading.Event()
        self.addCleanup(release.set)
        seen_comms_sources: list[list[str]] = []

        def comms(arguments):
            srcs = list(arguments.get("sources") or ())
            seen_comms_sources.append(srcs)
            if srcs == ["sharepoint"]:
                # SharePoint stalls past its (0.12s patched) budget
                release.wait(30)
                return {"documents": [], "searched": {"sources": ["sharepoint"]},
                        "completeness": {"complete": True, "truncated": False}}
            # Mail/Teams takes 0.25s (> 0.12s SP budget, < 1.0s mail budget) and succeeds!
            time.sleep(0.25)
            return {
                "documents": [{"citation": "graph-mail://m/99", "kind": "email", "date": "2026-11-22"}],
                "searched": {
                    "sources": ["graph_mail", "teams"],
                    "words": ["batch", "release"],
                    "since": "2026-11-01",
                    "data_as_of": {"read_from": "standby", "as_of": "2026-12-03T12:00:00Z"},
                },
                "completeness": {"complete": True, "truncated": False},
            }

        def fast_docs(arguments):
            return {"documents": [], "searched": {"sources": list(arguments.get("sources") or ())},
                    "completeness": {"complete": True, "truncated": False}}

        with mock.patch.object(ots, "SOURCE_TIMEOUT_SECONDS", 0.12), \
                mock.patch.object(ots, "MAIL_SOURCE_TIMEOUT_SECONDS", 1.0):
            t0 = time.monotonic()
            got = ots.run(fast_docs, {"query": "batch release"}, call_comms=comms)
            elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 1.5)
        self.assertEqual(sorted(seen_comms_sources), [["graph_mail", "teams"], ["sharepoint"]])
        self.assertEqual([d["citation"] for d in got["documents"]], ["graph-mail://m/99"])
        self.assertEqual(got.get("timed_out_sources"), ["sharepoint"])
        self.assertTrue(any(g.get("reason") == "timeout" for g in got.get("gaps") or ()))
        # SharePoint timeout stub must NOT drop comms_leg's searched metadata!
        self.assertEqual(got["searched"].get("words"), ["batch", "release"])
        self.assertEqual(got["searched"].get("since"), "2026-11-01")
        self.assertEqual(got["searched"].get("data_as_of"), {"read_from": "standby", "as_of": "2026-12-03T12:00:00Z"})
        # Matching PG budgets: the mail leg's statement the longer, each inside its own leg
        self.assertEqual(sqlt._comms_pg_timeout_ms("graph_mail" in ["graph_mail", "teams"], {}),
                         sqlt.COMMS_MAIL_TIMEOUT_MS_DEFAULT)
        self.assertEqual(sqlt._comms_pg_timeout_ms("graph_mail" in ["sharepoint"], {}),
                         sqlt.COMMS_SOURCE_TIMEOUT_MS_DEFAULT)

    def test_comms_pg_timeout_sits_inside_its_leg_and_mail_is_the_longer(self) -> None:
        mail_ms, source_ms = sqlt._comms_pg_timeout_ms(True, {}), sqlt._comms_pg_timeout_ms(False, {})
        self.assertLessEqual(source_ms, mail_ms)
        self.assertLess(mail_ms, ots.MAIL_SOURCE_TIMEOUT_SECONDS * 1000)
        self.assertLess(source_ms, ots.SOURCE_TIMEOUT_SECONDS * 1000)
        self.assertEqual(sqlt._comms_pg_timeout_ms(True, {"PLX_SEARCH_MAIL_PG_TIMEOUT_MS": "18000"}), 18000)
        self.assertEqual(sqlt._comms_pg_timeout_ms(False, {"PLX_SEARCH_PG_TIMEOUT_MS": "7500"}), 7500)


class InteractiveSqlReadTimeoutTests(unittest.TestCase):
    def test_sql_read_timeout_ms_default_override_and_bounds(self) -> None:
        # owner 12-08: the default is the one safety ceiling (operating.runaway)
        self.assertEqual(sqlt._sql_read_timeout_ms({}), sqlt.SQL_READ_TIMEOUT_MS_DEFAULT)
        self.assertGreaterEqual(sqlt.SQL_READ_TIMEOUT_MS_DEFAULT, 600_000)
        self.assertEqual(sqlt._sql_read_timeout_ms({"PLX_SQL_READ_TIMEOUT_MS": "12000"}), 12000)
        self.assertEqual(sqlt._sql_read_timeout_ms({"PLX_SQL_READ_TIMEOUT_MS": "0"}), 0)
        self.assertEqual(sqlt._sql_read_timeout_ms({"PLX_SQL_READ_TIMEOUT_MS": "-500"}),
                         sqlt.SQL_READ_TIMEOUT_MS_DEFAULT)
        self.assertEqual(sqlt._sql_read_timeout_ms({"PLX_SQL_READ_TIMEOUT_MS": "20"}), 100)
        self.assertEqual(sqlt._sql_read_timeout_ms({"PLX_SQL_READ_TIMEOUT_MS": "bad"}),
                         sqlt.SQL_READ_TIMEOUT_MS_DEFAULT)
        # Existing _seconds() contract stays 0.0 for non-interactive callers/tests
        tool = sqlt.SqlTool(None)
        self.assertEqual((tool._seconds(True), tool._seconds()), (0.0, 0.0))

    def test_sql_read_passes_bounded_seconds_to_scoped(self) -> None:
        tool = sqlt.SqlTool(None)
        seen_seconds: list[float] = []

        def fake_scoped(conn, door, work, *, role=True, extra=None, after=None, full=False,
                        seconds=None, **_kw):   # raw, wide (c9965fef9e and later)
            seen_seconds.append(seconds)
            return ((["n"], [[1]], False, None, {}, {"rows": 1, "exact": True},
                     {"read_from": "primary"}), ([], None))   # (read), (sources, built)

        with mock.patch.dict("os.environ", {"PLX_SQL_READ_TIMEOUT_MS": "25000"}), \
                mock.patch.object(tool, "_full", return_value=True), \
                mock.patch.object(sqlt, "reader_grant", return_value=object()), \
                mock.patch.object(sqlt, "Door", side_effect=lambda g: mock.MagicMock(decided={"withheld": {}})), \
                mock.patch.object(tool, "_scoped", side_effect=fake_scoped):
            tool._read(conn=object(), scope=object(), sql="SELECT 1 AS n", actor=object())
        self.assertEqual(seen_seconds, [25.0])

        seen_seconds.clear()
        with mock.patch.dict("os.environ", {"PLX_SQL_READ_TIMEOUT_MS": "15000"}), \
                mock.patch.object(tool, "_full", return_value=True), \
                mock.patch.object(sqlt, "reader_grant", return_value=object()), \
                mock.patch.object(sqlt, "Door", side_effect=lambda g: mock.MagicMock(decided={"withheld": {}})), \
                mock.patch.object(tool, "_scoped", side_effect=fake_scoped):
            tool._read(conn=object(), scope=object(), sql="SELECT 1 AS n", actor=object())
        self.assertEqual(seen_seconds, [15.0])

    def test_scoped_read_query_canceled_returns_actionable_timeout_error(self) -> None:
        import psycopg

        class _Tx:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        class _FakePg:
            isolation_level = None
            read_only = False
            closed = False
            info = type("Info", (), {"transaction_status": 0})()

            def transaction(self):
                return _Tx()

            def execute(self, sql, params=None):
                return type("Cur", (), {"fetchone": lambda self: (None,)})()

        def cancel_work(_pg):
            raise psycopg.errors.QueryCanceled("canceling statement due to statement timeout")

        with mock.patch("operating.crypto.comms.keys_needed", return_value=False), \
                mock.patch("operating.pg.rls.active", return_value=False), \
                mock.patch("operating.runaway.on_primary", return_value=(False, None)):
            with self.assertRaises(ToolError) as ctx:
                sqlt.scoped_read(_FakePg(), None, cancel_work, 25.0, as_role=True)
        # said plainly as a cut at the safety ceiling, never "nothing found", and never advice
        # to narrow the read (owner 11-23/12-08: no limit on what a read covers; cut_short)
        self.assertEqual(ctx.exception.code, "query_timeout")
        self.assertIn("safety ceiling (25 s)", ctx.exception.message)
        self.assertIn("not in this answer", ctx.exception.message)
        self.assertIn("say so in the answer", ctx.exception.hint)


if __name__ == "__main__":
    unittest.main()
