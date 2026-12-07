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
        # the same window and the same stated exclusion as the measure's own statement: its
        # class condition, read over each statement's own view
        for part in ("invoice_date >= '2026-11-01 00:00 America/New_York'",
                     "invoice_date < '2026-12-01 00:00 America/New_York'"):
            self.assertIn(part, first)
            self.assertIn(part, second)
        for sql, view in ((first, "sales_invoice_lines"), (second, "sales_invoices")):
            self.assertIn(f"{measures.bc_pilot_sql(view)} IS NOT TRUE", sql)
            self.assertNotIn("sales_invoice_lines.record_class" if view == "sales_invoices"
                             else "sales_invoices.record_class", sql)
        self.assertTrue(entry["period"].startswith("2026-11"))
        on = measures.reconcile_statement({**NOV, "parameters": {"bc_pilot": True}})[0]
        self.assertNotIn(f"{measures.bc_pilot_sql('sales_invoices')} IS NOT TRUE", on)
        self.assertNotIn(f"{measures.bc_pilot_sql('sales_invoice_lines')} IS NOT TRUE",
                         measure_statement({**NOV, "parameters": {"bc_pilot": True}})[0])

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
        self.assertIn("3 figures match the rows read", traced.plain)
        self.assertIn("1 figure not found in any read", traced.plain)
        self.assertEqual(traced.payload()["not_found"], ["9,999"])
        self.assertFalse(ask_inspect.only_measures([sql]))

    def test_untraced_figures_are_sorted_against_the_rows_read_each_named_once(self):
        # live chat 12-05: "\u2212640.6 kg" from a row's -640.613, 776.9 from 776.91699, the
        # code "T - 7866" quoted as T-7866, 91 = 150 - 59, and one figure nothing holds
        from operator_api import ask_refs
        rows = [["R-0433", "-640.613", "150"], ["R-0583", "776.91699", "59"],
                ["R-0213", "Fragrance Hint: T - 7866 (Lavender)", "3"]]
        events = [{"type": "tool_call", "name": "plx.sql", "result": json.dumps(
            {"columns": ["item", "on_hand", "n"], "rows": rows})}]
        back = ask_refs.backing(events)
        text = ("SLES is at \u2212640.6 kg, betaine 776.9 kg, lavender T-7866; only 59 of the 150 "
                "batches have a formula, the other 91 unchecked; 4,321 kg.")
        untraced = ask_refs.typed(text, back)
        self.assertNotIn("T-7866", untraced)          # the code as the system spaces it
        self.assertIn("-640.6", untraced)             # the sign kept, never 640.6
        got = ask_inspect.with_trace(ask_inspect.Inspection("not_checked"), 0, untraced, back, text)
        pay = got.payload()
        self.assertEqual(pay["not_found"], ["4,321"])
        self.assertEqual(pay["worked_out"], ["91 = 150 \u2212 59"])
        self.assertEqual(pay["plain"], "Checked: 2 figures match the rows read; 1 figure worked "
                                       "out from other figures of the answer; 1 figure not found "
                                       "in any read.")
        listed = " ".join([pay["plain"], *pay["detail"], *pay["not_found"], *pay["worked_out"]])
        self.assertEqual(listed.count("4,321"), 1)    # never said twice
        # 91 with no 150 and 59 in the answer: not worked out (the rows alone never explain it)
        alone = ask_inspect.with_trace(ask_inspect.Inspection("not_checked"), 0, ["91"], back,
                                       "the other 91 unchecked")
        self.assertEqual(alone.payload()["not_found"], ["91"])
        # nothing to sort against: every figure is said as not found, never dropped
        bare = ask_inspect.with_trace(ask_inspect.Inspection("not_checked"), 0, ["12.5"], None)
        self.assertEqual(bare.payload()["not_found"], ["12.5"])

    def test_an_invented_figure_a_pool_of_read_numbers_would_explain_is_not_found(self):
        """Review 12-05: sums and ratios over every number read explain almost any small
        figure (91 matched a ratio by chance). Only the answer's own held figures count."""
        from decimal import Decimal
        from operator_api import ask_refs
        events = [{"type": "tool_call", "name": "plx.sql", "result": json.dumps(
            {"columns": ["boxes", "pallets", "note"], "rows": [["63", "3", "x"], ["40", "7", "y"]]})}]
        back = ask_refs.backing(events)
        pool = ask_inspect._build_derived_pool(back.numbers)
        self.assertTrue(ask_inspect._matches_derived_arithmetic(Decimal(21), "21", *pool))  # 63 / 3
        text = "21 boxes are short; 33% of 40 pallets."
        got = ask_inspect.with_trace(ask_inspect.Inspection("not_checked"), 0, ["21", "33"], back,
                                     text).payload()
        self.assertEqual((got["not_found"], got["worked_out"]), (["21", "33"], []))
        # the same 21 as the difference of two figures the answer itself states: worked out
        said = "63 boxes ordered, 42 came, so 21 are short."
        back2 = ask_refs.backing([{"type": "tool_call", "name": "plx.sql", "result": json.dumps(
            {"columns": ["ordered", "came"], "rows": [["63", "42"]]})}])
        got = ask_inspect.with_trace(ask_inspect.Inspection("not_checked"), 0, ["21"], back2,
                                     said).payload()
        self.assertEqual((got["worked_out"], got["not_found"]), (["21 = 63 \u2212 42"], []))

    def test_a_kept_turn_is_sorted_again_against_its_kept_rows(self):
        from operator_api import ask_refs
        old = {"status": "partial", "seconds": 0.0,
               "plain": "Checked: 2 kg kept apart; 2 figures not tied to any read (776.9, 4,321).",
               "detail": ["not in any result read: 776.9, 4,321", "x: 2 kg"]}
        events = [{"type": "tool_call", "name": "plx.sql",
                   "result": {"columns": ["v"], "rows": [["776.91699"], ["1"]]}}]
        got = ask_inspect.kept(old, ["776.9", "4,321"], ask_refs.backing(events))
        self.assertEqual(got["plain"], "Checked: 2 kg kept apart; 1 figure matches the rows read; "
                                       "1 figure not found in any read.")
        self.assertEqual(got["not_found"], ["4,321"])
        self.assertEqual(got["detail"], ["x: 2 kg"])
        self.assertEqual(got["status"], "partial")
        self.assertIs(ask_inspect.kept(got, ["1"], None), got)   # sorted already: as it was
        # a line this module did not write fails closed: every figure stays not found
        odd = ask_inspect.kept({"status": "partial", "plain": "Something else."}, ["7.5"], None)
        self.assertEqual((odd["plain"], odd["not_found"]), ("Something else.", ["7.5"]))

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
