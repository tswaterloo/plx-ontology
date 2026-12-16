"""Ask's model-free inspection (``ask_inspect``): the figure trace of an answer against the
rows its reads returned, said on the answer. The measures' second path it also read until
12-09 left with the measures catalogue (the model decides what a term means)."""
from __future__ import annotations

import json
import unittest
from types import SimpleNamespace

from operating import measures
from operator_api import ask_inspect


class Catalogue(unittest.TestCase):
    def test_a_bad_reconcile_entry_fails_the_catalogue(self):
        base = dict(measures.base_measures()["revenue"])
        for bad in ({"view": "sales_invoices"},                                  # no value
                    {**base["reconcile"], "dimensions": ["not_a_dimension"]},
                    {**base["reconcile"], "colour": "red"},                         # unknown field
                    {**base["reconcile"], "per": ""}):                              # splits unlike
            with self.assertRaises(ValueError):
                measures._validate_entry({**base, "reconcile": bad})


class Inspect(unittest.TestCase):
    def test_a_plain_statement_is_traced_and_no_measure_is_read_again(self):
        """With no measure read again, the trace alone says what was checked."""
        got = ask_inspect.Inspection("not_checked", why="nothing to check")
        traced = ask_inspect.with_trace(got, 3, ["9,999"])
        self.assertEqual(traced.status, "partial")
        self.assertIn("3 figures match the rows read", traced.plain)
        self.assertIn("1 figure not found in any read", traced.plain)
        self.assertEqual(traced.payload()["not_found"], ["9,999"])
        for gone in ("inspect", "reconcile_measure", "measure_calls", "only_measures"):
            self.assertFalse(hasattr(ask_inspect, gone), gone)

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


class FailedCalls(unittest.TestCase):
    """``ask_phases`` names every call that came back as an error by its tool, mode and
    fixed error code, never an argument's value or the error's words (a failed read is a
    model turn: 212 in 201 live Asks 12-12..15, their reasons nowhere in the log)."""

    def test_every_failed_call_is_named_by_its_code_only(self):
        from operator_api import simple_ask as sa
        bad_sql = json.dumps({"error": {"code": "sql_error", "message": 'column "Croda" x',
                                        "hint": "fix it"}})
        ev = [{"type": "tool_call", "name": "plx.sql", "arguments": {"sql": "SELECT Croda"},
               "result": [{"type": "text", "text": bad_sql}], "is_error": False},
              {"type": "tool_call", "name": "plx.sql", "arguments": {"sql": "SELECT 1"},
               "result": [{"type": "text", "text": json.dumps({"rows": []})}]},
              {"type": "tool_call", "name": "plx.open", "arguments": {"citation": "x"},
               "result": "boom", "is_error": True},
              {"type": "tool_call", "name": "plx.search", "arguments": {"query": "q"},
               "result": json.dumps({"error": {"code": "Croda price 12.40"}})},
              {"type": "text", "text": json.dumps({"error": {"code": "sql_error"}})}]
        got = sa.failed_calls(ev)
        self.assertEqual(got, [{"tool": "plx.sql", "mode": "sql", "code": "sql_error"},
                               {"tool": "plx.open", "mode": "citation", "code": "is_error"},
                               {"tool": "plx.search", "mode": "query", "code": "other"}])
        self.assertNotIn("Croda", json.dumps(got))
        phases = sa.session_phases(SimpleNamespace(events=ev, usage={}, seconds=5, check=None))
        self.assertEqual(phases["failed_calls"], got)


if __name__ == "__main__":
    unittest.main()
