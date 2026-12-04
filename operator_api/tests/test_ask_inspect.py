"""Ask's model-free inspection (``ask_inspect``) and the measures' second path
(``measures.reconcile_statement``): the figure read again another way, rows, period and
currency, said on the answer; fails closed (said ``not_checked`` with why)."""
from __future__ import annotations

import json
import unittest
from typing import Any
from types import SimpleNamespace
from unittest import mock

from operating import measures
from operating.ontology_tools_identity import ToolError
from operating.ontology_tools_sql import measure_statement
from operator_api import ask_inspect


def _event(args: dict[str, Any], cols: list[str], rows: list[list[Any]], **extra: Any
           ) -> dict[str, Any]:
    _, entry = measure_statement(args)
    got = {"columns": cols, "rows": [{"cite": f"sql://r#row={i}", "cells": r}
                                     for i, r in enumerate(rows)],
           "measure": entry, **extra}
    return {"type": "tool_call", "name": "plx.sql", "arguments": args, "result": json.dumps(got)}


JOINED = ["per", "first", "second", "first_rows", "second_rows", "unread", "parts_differ", "parts"]


class Reader:
    """A reader's plx.sql: records each statement, answers with ``rows`` (or an error)."""

    def __init__(self, rows: list[list[Any]] | None = None, error: str | None = None) -> None:
        self.rows, self.error, self.sql = rows or [], error, []

    def __call__(self, sql: str) -> dict[str, Any]:
        self.sql.append(sql)
        if self.error:
            return {"error": {"code": self.error, "message": "x"}}
        return {"columns": JOINED, "rows": [{"cells": r} for r in self.rows]}


NOV = {"measure": "revenue", "period": "2026-11"}
NOV_ROWS = [["revenue_currency", "value", "row_count", "unread_cells"],
            [["CAD", "821661.03", "1202", "0"], ["USD", "490964.95", "121", "0"]]]


class SecondPath(unittest.TestCase):
    def test_revenue_reads_the_invoice_subtotals_with_the_calls_own_period_and_exclusions(self):
        first, _ = measure_statement(NOV)
        second, entry = measures.reconcile_statement(NOV)
        self.assertIn("FROM sales_invoices", second)
        self.assertIn("sum(subtotal)", second)
        # the same window and the same stated exclusion as the measure's own statement
        for part in ("invoice_date >= '2026-11-01 00:00 America/New_York'",
                     "invoice_date < '2026-12-01 00:00 America/New_York'", "(pilot) IS NOT TRUE"):
            self.assertIn(part, first)
            self.assertIn(part, second)
        self.assertTrue(entry["period"].startswith("2026-11"))
        on = measures.reconcile_statement({**NOV, "parameters": {"bc_pilot": True}})[0]
        self.assertNotIn("(pilot) IS NOT TRUE", on)

    def test_what_the_second_path_cannot_say_is_refused_by_name(self):
        for args in ({**NOV, "compare": True}, {**NOV, "by": "item_code"},
                     {"measure": "units_sold", "period": "2026-11"},
                     {**NOV, "filter": {"category": "x"}}):
            with self.assertRaises(ToolError) as got:
                measures.reconcile_statement(args)
            self.assertEqual(got.exception.code, "not_reconciled")

    def test_a_bad_reconcile_entry_fails_the_catalogue(self):
        base = dict(measures.base_measures()["revenue"])
        for bad in ({"view": "sales_invoices"},                                  # no value
                    {**base["reconcile"], "dimensions": ["not_a_dimension"]},
                    {**base["reconcile"], "colour": "red"},                         # unknown field
                    {**base["reconcile"], "per": ""}):                              # splits unlike
            with self.assertRaises(ValueError):
                measures._validate_entry({**base, "reconcile": bad})


class Inspect(unittest.TestCase):
    def test_agreeing_second_path_says_what_was_checked(self):
        reader = Reader([["CAD", "821661.03", "821661.03", "1202", "278", "0", "0", "1"],
                         ["USD", "490964.95", "490964.95", "121", "48", "0", "0", "1"]])
        got = ask_inspect.inspect([_event(NOV, *NOV_ROWS)],
                                  "We invoiced 821,661.03 CAD and 490,964.95 USD.", reader)
        self.assertEqual(got.status, "agrees")
        self.assertEqual(len(reader.sql), 1)   # one statement through the reader's door
        self.assertIn("FROM sales_invoices", reader.sql[0])
        self.assertIn("FROM sales_invoice_lines", reader.sql[0])
        self.assertTrue(got.plain.startswith("Checked: "))
        self.assertIn("1,323 rows counted", got.plain)
        self.assertIn("CAD and USD kept apart", got.plain)
        self.assertTrue(any("821,661.03 = 821,661.03" in d for d in got.detail))

    def test_a_part_that_differs_is_said_as_a_problem(self):
        reader = Reader([["CAD", "821661.03", "820000.00", "1202", "278", "0", "1", "136"]])
        got = ask_inspect.inspect([_event(NOV, *NOV_ROWS)], "x", reader)
        self.assertEqual(got.status, "disagrees")
        self.assertIn("does not match", got.plain)
        self.assertTrue(any("821,661.03 != 820,000" in d for d in got.detail))

    def test_an_answer_adding_currencies_is_caught(self):
        reader = Reader([["CAD", "821661.03", "821661.03", "1202", "278", "0", "0", "1"],
                         ["USD", "490964.95", "490964.95", "121", "48", "0", "0", "1"]])
        got = ask_inspect.inspect([_event(NOV, *NOV_ROWS)],
                                  "Revenue was 1,312,625.98 in November.", reader)
        self.assertEqual(got.status, "disagrees")
        self.assertIn("adds CAD and USD into 1,312,625.98", got.plain)

    def test_unread_values_and_left_out_rows_are_said(self):
        reader = Reader([["CAD", "100.00", "100.00", "10", "4", "3", "0", "1"]])
        ev = _event(NOV, *NOV_ROWS, excluded=[{"parameter": "bc_pilot", "n": 2,
                                               "says": "invoices held only in Business Central"}])
        got = ask_inspect.inspect([ev], "x", reader)
        self.assertIn("3 rows with no readable value not counted", got.plain)
        self.assertIn("2 rows (invoices held only in Business Central) left out", got.plain)

    def test_a_failed_read_is_not_checked_with_why(self):
        got = ask_inspect.inspect([_event(NOV, *NOV_ROWS)], "x", Reader(error="busy"))
        self.assertEqual(got.status, "not_checked")
        self.assertIn("busy", got.plain)

    def test_no_measure_is_not_checked_and_the_trace_still_counts(self):
        sql = {"type": "tool_call", "name": "plx.sql", "arguments": {"sql": "SELECT 1"},
               "result": json.dumps({"columns": ["x"], "rows": []})}
        got = ask_inspect.inspect([sql], "x", Reader())
        self.assertEqual(got.status, "not_checked")
        traced = ask_inspect.with_trace(got, 3, ["9,999"])
        self.assertEqual(traced.status, "partial")
        self.assertIn("3 figures tied to the rows read", traced.plain)
        self.assertIn("1 figure not tied to any read (9,999)", traced.plain)
        self.assertFalse(ask_inspect.only_measures([sql]))

    def test_a_measure_with_no_second_path_is_said_not_re_derived(self):
        args = {"measure": "units_sold", "period": "2026-11"}
        reader = Reader([["EA", "287514", None, "900", None, "0", "0", "1"]])
        got = ask_inspect.inspect([_event(args, ["quantity_unit", "value", "row_count",
                                                 "unread_cells"], [["EA", "287514", "900", "0"]])],
                                  "x", reader)
        self.assertEqual(got.status, "partial")
        self.assertNotIn("FROM sales_invoices", reader.sql[0])
        self.assertTrue(any("not re-derived" in d for d in got.detail))

    def test_a_running_period_is_said(self):
        with mock.patch.object(measures, "business_today",
                               return_value=__import__("datetime").date(2026, 11, 15)):
            reader = Reader([["CAD", "1", "1", "1", "1", "0", "0", "1"]])
            got = ask_inspect.inspect([_event(NOV, *NOV_ROWS)], "x", reader)
        self.assertIn("still running", got.plain)

    def test_a_comparison_is_checked_by_its_current_period_read_alone(self):
        args = {**NOV, "compare": True}
        cols = ["revenue_currency", "current", "previous", "current_rows", "previous_rows",
                "unread_cells", "data_from", "covered", "change", "share_of_change_pct",
                "incomplete"]
        rows = [["CAD", "821661.03", "637051.47", "1202", "1172", "0", None, True, "1", "1",
                 False], ["USD", "490964.95", "656774.94", "121", "161", "0", None, True,
                          "1", "1", False]]
        agree = Reader([["CAD", "821661.03", "821661.03", "1202", "278", "0", "0", "1"],
                        ["USD", "490964.95", "490964.95", "121", "48", "0", "0", "1"]])
        got = ask_inspect.inspect([_event(args, cols, rows)], "x", agree)
        self.assertEqual(got.status, "agrees", got.detail)
        self.assertNotIn("compare", agree.sql[0].lower().split("from")[0])
        self.assertIn("FROM sales_invoices", agree.sql[0])
        self.assertTrue(any("comparison's current figure" in d for d in got.detail))
        off = Reader([["CAD", "800000.00", "800000.00", "1202", "278", "0", "0", "1"],
                      ["USD", "490964.95", "490964.95", "121", "48", "0", "0", "1"]])
        got = ask_inspect.inspect([_event(args, cols, rows)], "x", off)
        self.assertEqual(got.status, "disagrees")
        self.assertIn("comparison does not match the period read alone", got.plain)


class SlowCalls(unittest.TestCase):
    """``ask_phases`` names every call of 5 s or more with its mode and long phases, never an
    argument's value (the live log says which read and leg took an Ask's time)."""

    def test_every_slow_call_is_named_without_its_words(self):
        from operator_api import simple_ask as sa
        ev = [{"type": "tool_call", "name": "plx.search", "arguments": {"query": "Croda price"},
               "elapsed_ms": 9000, "start_ms": 3, "phases": {"comms": [1, 8000], "records": [1, 200]}},
              {"type": "tool_call", "name": "plx.sql", "arguments": {"record": "OR1"},
               "elapsed_ms": 41000, "start_ms": 1, "phases": {"chain.starts": [1, 40000]}},
              {"type": "tool_call", "name": "plx.sql", "arguments": {"sql": "SELECT 1"},
               "elapsed_ms": 40},
              {"type": "tool_call", "name": "plx.sql", "arguments": {"sql": "x"}}]
        got = sa.slow_calls(ev)
        self.assertEqual([(c["tool"], c["mode"], c["ms"]) for c in got],
                         [("plx.search", "query", 9000), ("plx.sql", "record", 41000)])
        self.assertEqual(got[0]["phases"], {"comms": [1, 8000]})
        self.assertNotIn("Croda", json.dumps(got))
        self.assertIn("slow_calls", sa.session_phases(SimpleNamespace(events=ev, usage={},
                                                                      seconds=50, check=None)))

    def test_a_calls_wait_for_a_host_is_its_time_beyond_the_hosts_own(self):
        # 12-02: a 35.9 s plx.search whose legs took 2 s had waited 34 s for a host; the
        # host now says its own time (host.call), so the log says the wait, not "slow search"
        from operator_api import simple_ask as sa
        ev = [{"type": "tool_call", "name": "plx.search", "arguments": {"query": "q"},
               "elapsed_ms": 35900, "start_ms": 3,
               "phases": {"host.call": [1, 2000], "comms": [1, 1900]}},
              {"type": "tool_call", "name": "plx.sql", "arguments": {"sql": "s"},
               "elapsed_ms": 6000, "start_ms": 4, "phases": {"host.call": [1, 5990]}},
              {"type": "tool_call", "name": "plx.sql", "arguments": {"sql": "t"},
               "elapsed_ms": 7000, "start_ms": 5}]   # an older host: no wait said
        got = sa.slow_calls(ev)
        self.assertEqual([c["waited_ms"] for c in got], [33900, 10, None])
        phases = sa.session_phases(SimpleNamespace(events=ev, usage={}, seconds=50, check=None))
        self.assertEqual(phases["host_wait_calls_ms"], 33910)
        self.assertIsNone(sa.session_phases(SimpleNamespace(
            events=ev[2:], usage={}, seconds=9, check=None))["host_wait_calls_ms"])


if __name__ == "__main__":
    unittest.main()
