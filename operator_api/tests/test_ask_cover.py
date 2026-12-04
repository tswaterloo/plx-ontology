"""The covering-read pass (operator_api.ask_cover)."""
import json
import unittest

from operator_api import ask_cover as ac


def sql_event(rows):
    result = {"result": "sql://" + "a" * 20, "scope": {"untrusted_text": "reads x; where a = 1; 2 of 2 rows shown"},
              "columns": ["a"], "rows": [{"cite": "c", "cells": ["SECRET-ROW-CELL"]}] * rows,
              "profile": {"rows": rows, "limit_hit": True,
                          "columns": [{"column": "a", "values": [{"cell": "x", "n": 2}]}]}}
    return {"type": "tool_call", "name": "plx.sql", "arguments": {"sql": "SELECT a FROM x WHERE a = 1 LIMIT 2"},
            "result": json.dumps(result)}


class CoverTests(unittest.TestCase):
    def test_the_check_sees_each_reads_scope_and_counts_never_its_rows(self):
        text = ac.task("q?", "Only two exist.", [sql_event(2)])
        self.assertIn("scope: reads x; where a = 1", text)
        self.assertIn("limit reached: True", text)
        self.assertIn('"x" x2', text)
        self.assertNotIn("SECRET-ROW-CELL", text)

    def test_the_prompt_is_the_probes_and_a_flag_of_another_kind_is_refused(self):
        self.assertIn("Find only these four kinds of statement", ac.PROMPT)
        with self.assertRaises(ac.Unreadable):
            ac.parse('{"flags": [{"kind": "E", "sentence": "s"}]}')
        with self.assertRaises(ac.Unreadable):
            ac.parse('{"flags": [{"kind": "d", "sentence": "s"}]}')
        with self.assertRaises(ac.Unreadable):
            ac.parse("no json")
        self.assertEqual(ac.parse('{"flags": []}'), [])

    def test_a_failed_call_is_not_checked_and_says_why(self):
        got = ac.check(object(), "q", "a", [sql_event(1)], call=lambda p: None)
        self.assertEqual((got.status, got.why), ("not_checked", "no reply"))
        got = ac.check(object(), "q", "a", [sql_event(1)], call=lambda p: "garbage")
        self.assertEqual((got.status, got.why), ("not_checked", "could not read its reply"))

    def test_checking_hook_emits_charts_without_blocking_sync_cover(self):
        """Wave 28A: ``Checking.hook`` emits validated charts immediately and never blocks
        on synchronous ``ask_cover.check``."""
        from dataclasses import dataclass, field
        from types import SimpleNamespace
        from unittest import mock
        from operator_api import ask_check, simple_ask as sa

        rid = "sql://0123456789abcdef0123"
        chart_block = (
            '```chart\n'
            f'{{"type": "bar", "title": "2026 Monthly Revenue (CAD)", "result": "{rid}", '
            '"x": "month", "y": ["total"]}\n'
            '```'
        )
        sql_ev = {
            "type": "tool_call",
            "name": "plx.sql",
            "arguments": {"sql": "SELECT month, total FROM rev WHERE currency = 'CAD'"},
            "result": json.dumps({
                "result": rid,
                "columns": ["month", "total"],
                "rows": [
                    {"cite": "c1", "cells": ["2026-01", 100.0]},
                    {"cite": "c2", "cells": ["2026-02", 200.0]},
                ],
                "row_count": 2,
                "profile": {"rows": 2, "limit_hit": False, "columns": []},
            }),
        }
        written = (
            f"Monthly revenue for 2026 in CAD totals {{{{sum({rid}.total, CAD)}}}}. "
            f"All {{{{count({rid})}}}} months of 2026 are complete.\n\n{chart_block}"
        )

        @dataclass
        class FakeRun:
            final_text: str
            events: list = field(default_factory=list)
            usage: dict = field(default_factory=dict)

        emitted: list[tuple[str, dict]] = []
        cover_calls = []
        asker = SimpleNamespace(_cover_call=lambda _prompt: cover_calls.append(1) or '{"flags": []}')
        checking = sa.Checking(asker, "Plot monthly revenue for 2026 in CAD",
                               lambda k, d: emitted.append((k, dict(d))))
        first = FakeRun(final_text=written, events=[sql_ev], usage={"subtype": "success"})

        with mock.patch.dict("os.environ", {ask_check.ENABLE_ENV: "cover"}):
            got = checking.hook(first)

        self.assertIsNone(got)
        self.assertEqual(cover_calls, [])
        self.assertIsNone(checking.verdict)
        event_kinds = [k for k, _ in emitted]
        self.assertIn("charts", event_kinds)
        chart_ev = next(d for k, d in emitted if k == "charts")
        self.assertEqual(len(chart_ev["charts"]), 1)
        self.assertEqual(chart_ev["charts"][0]["title"], "2026 Monthly Revenue (CAD)")
        self.assertEqual(first.final_text, written)
        self.assertIn(chart_block, first.final_text)

    def test_call_for_uses_low_effort_and_bounded_timeout(self):
        from unittest import mock

        captured = {}

        def fake_rewriter(**kwargs):
            captured.update(kwargs)
            return lambda prompt: '{"flags": []}'

        with mock.patch("operating.humanize.rewriter", side_effect=fake_rewriter), \
                mock.patch.dict("os.environ", {}, clear=False):
            import os
            os.environ.pop(ac.MODEL_ENV, None)
            ac.call_for(object())

        self.assertEqual(captured["effort"], "low")
        self.assertEqual(captured["seconds"], ac.SECONDS)
        self.assertEqual(captured["feature"], ac.FEATURE)
        self.assertEqual(captured["model"], "claude-sonnet-5-5")
        self.assertEqual(captured["system_prompt"], ac.PROMPT)
        self.assertEqual(captured["caller"], "operator_api.ask_cover")
        with mock.patch.dict("os.environ", {ac.MODEL_ENV: "opus"}):
            self.assertEqual(ac.model(), "opus")

    def test_needs_sync_check_skips_low_risk_and_triggers_on_risky_or_untraced_answers(self):
        complete_sql = {
            "type": "tool_call",
            "name": "plx.sql",
            "arguments": {"names": "Croda"},
            "result": json.dumps({
                "result": "sql://" + "b" * 20,
                "columns": ["kind", "n"],
                "rows": [{"cite": "c", "cells": ["supplier", "2"]}],
                "row_count": 1,
                "profile": {"rows": 1, "limit_hit": False, "columns": []},
            }),
        }
        # Plain factual lookup with complete reads and no untraced figures skips blocking sync cover
        sync, reason = ac.needs_sync_check("Croda Canada is listed as a supplier.", [complete_sql])
        self.assertFalse(sync)
        self.assertEqual(reason, "low_risk_reads_complete")

        # Non-empty untraced figures ALWAYS require synchronous check
        sync, reason = ac.needs_sync_check("Croda Canada has 2 records.", [complete_sql], untraced=["2"])
        self.assertTrue(sync)
        self.assertEqual(reason, "untraced_figures")

        # Limit-hit SQL ALWAYS requires synchronous check
        sync, reason = ac.needs_sync_check("Here are the orders.", [sql_event(2)])
        self.assertTrue(sync)
        self.assertEqual(reason, "sql_limit_or_truncated")

        # Widened meaning_continue cursor after exhaustive exact match does NOT trigger truncation sync
        widened_search = {
            "type": "tool_call",
            "name": "plx.search",
            "arguments": {"query": "20311 Terminal City"},
            "result": json.dumps({
                "documents": [],
                "searched": {"sources": ["graph_mail"], "widened": "also items holding some of the words"},
                "completeness": {
                    "complete": False,
                    "truncated": True,
                    "returned": 0,
                    "next_cursor": "m1:1:35:w",
                    "reason": "meaning_continue",
                },
            }),
        }
        sync, reason = ac.needs_sync_check("Here are the related orders.", [widened_search])
        self.assertFalse(sync)
        self.assertEqual(reason, "low_risk_reads_complete")

    def test_checking_hook_never_blocks_under_cover_and_shadows_under_shadow(self):
        from dataclasses import dataclass, field
        from types import SimpleNamespace
        from unittest import mock
        from operator_api import ask_check, simple_ask as sa

        @dataclass
        class FakeRun:
            final_text: str
            events: list = field(default_factory=list)
            usage: dict = field(default_factory=dict)

        complete_sql = {
            "type": "tool_call",
            "name": "plx.sql",
            "arguments": {"names": "Croda"},
            "result": json.dumps({
                "result": "sql://" + "c" * 20,
                "columns": ["kind", "n"],
                "rows": [{"cite": "c", "cells": ["supplier", "2"]}],
                "row_count": 1,
                "profile": {"rows": 1, "limit_hit": False, "columns": []},
            }),
        }
        bg_called = []
        asker = SimpleNamespace(
            _cover_call=lambda p: (bg_called.append(p) or '{"flags": []}'),
            _check_call=lambda p, seconds=None: (bg_called.append(p) or '{"claims": []}'),
        )
        emitted = []
        checking = sa.Checking(asker, "Who is Croda?", lambda k, d: emitted.append((k, d)))
        with mock.patch.dict("os.environ", {ask_check.ENABLE_ENV: "cover", ac.MODE_ENV: "smart"}):
            got = checking.hook(FakeRun("Croda Canada is a supplier.", events=[complete_sql]))
        self.assertIsNone(got)
        self.assertIsNone(checking.shadow)
        self.assertIsNone(checking.verdict)
        self.assertEqual(bg_called, [])
        self.assertNotIn("check", [k for k, _ in emitted])

        # Under PLX_ASK_CHECK=shadow: runs asynchronously in background daemon thread
        checking2 = sa.Checking(asker, "How many exist?", lambda k, d: None)
        with mock.patch.dict("os.environ", {ask_check.ENABLE_ENV: "shadow"}):
            got2 = checking2.hook(FakeRun("Only two exist.", events=[sql_event(2)]))
        self.assertIsNone(got2)
        self.assertIsNotNone(checking2.shadow)
        checking2.shadow.join(timeout=2.0)
        self.assertEqual(len(bg_called), 1)

    def test_cover_card_notes_widened_meaning_continue_and_untraced_figures(self):
        widened_ev = {
            "type": "tool_call",
            "name": "plx.search",
            "arguments": {"query": "20311 Terminal City", "since": "2026-11-01"},
            "result": json.dumps({
                "documents": [],
                "searched": {"sources": ["graph_mail"], "widened": "also items holding some words"},
                "completeness": {
                    "complete": False,
                    "truncated": True,
                    "returned": 0,
                    "next_cursor": "m1:1:35:w",
                    "reason": "meaning_continue",
                },
            }),
        }
        prompt = ac.task("Is PO 20311 in mail?", "No exact match.", [widened_ev], untraced=["20311"])
        self.assertIn("exact_matches_complete", prompt)
        self.assertIn("widened: also items holding some words", prompt)
        self.assertIn("UNTRACED FIGURES", prompt)
        self.assertIn("20311", prompt)

    def test_needs_sync_check_defers_complete_rankings_and_totals_but_syncs_absence_claims(self):
        agg_sql = {
            "type": "tool_call",
            "name": "plx.sql",
            "arguments": {"sql": "SELECT customer, SUM(amount) AS total FROM invoices GROUP BY 1"},
            "result": json.dumps({
                "result": "sql://" + "d" * 20,
                "columns": ["customer", "total"],
                "rows": [{"cite": "c", "cells": ["Acme", "1000"]}],
                "row_count": 1,
                "profile": {"rows": 1, "limit_hit": False, "grouped_by": ["customer"], "columns": []},
            }),
        }
        sync_total, reason_total = ac.needs_sync_check(
            "Both currencies show totals; the largest top 5 accounts are listed below.", [agg_sql])
        self.assertFalse(sync_total)
        self.assertEqual(reason_total, "low_risk_reads_complete")

        sync_abs, reason_abs = ac.needs_sync_check(
            "There are no open orders and only 2 invoices were billed.", [agg_sql])
        self.assertTrue(sync_abs)
        self.assertEqual(reason_abs, "scoped_universal_or_aggregate")


if __name__ == "__main__":
    unittest.main()


class SelfContradiction(unittest.TestCase):
    """h16 (HARD20 12-03): the opening said one of four figures could be checked while the
    answer's own table verified two. The cover pass reads the answer against itself (kind D),
    and reports it as an inconsistency."""

    ANSWER = ("Only one of their four numbers can be fully checked, and it's wrong.\n\n"
              "| Their figure | Ours | Verdict |\n|---|---|---|\n| 31 | 51 | Too low |\n"
              "| 4 | 18 | Too low |\n| 2 | ? | Can't confirm |\n| 97% | ? | Can't confirm |")

    def test_a_headline_the_table_contradicts_is_flagged_as_inconsistent(self):
        self.assertIn("SELF-CONTRADICTION", ac.PROMPT)
        reply = json.dumps({"flags": [{"kind": "D", "sentence": "Only one of their four "
                                       "numbers can be fully checked, and it's wrong.",
                                       "why": "the table marks two figures too low",
                                       "would_settle": ""}]})
        got = ac.check(object(), "are their numbers right?", self.ANSWER, [sql_event(1)],
                       call=lambda p: reply)
        self.assertEqual((got.status, [f["kind"] for f in got.flags]), ("checked", ["D"]))
        self.assertEqual(ac.as_claims(got.flags)[0]["verdict"], "inconsistent")



class HeadlineAgainstTableRunsInTime(unittest.TestCase):
    """Live 12-03 (release 0ee929a862): "1 open purchase orders are late today" over the
    answer's own 4-row table went out unchecked. Kind D runs in the covering pass, and the
    smart mode ran that pass before the answer only on its risk words, none of which the
    sentence held: the check ran after the answer had gone. An opening line whose whole
    numbers are none of a table's row counts now makes it run first; an opening that
    agrees with its table, one with no number, or no table leaves the mode as it was."""

    TABLE = ("| PO | Supplier | Days late |\n|---|---|---|\n| PO5482 | Atlas | 55 |\n"
             "| PO5508 | Actera | 23 |\n| PO5483 | Azelis | 6 |\n| PO5634 | Flavex | 1 |")

    def test_a_count_the_table_does_not_hold_makes_the_check_run_before_the_answer(self):
        events = [sql_event(4)]
        cases = {"**1 open purchase orders are late today.**": True,
                 "Two suppliers, 3 open POs late.": True,
                 "**4 open purchase orders are late today.**": False,
                 "Late POs worth 12,176.07 CAD.": False,
                 "These purchase orders are late.": False}
        for head, sync in cases.items():
            answer = head + "\n\n" + self.TABLE
            self.assertEqual(ac.headline_vs_table(answer), sync, head)
            if sync:
                self.assertEqual(ac.needs_sync_check(answer, events),
                                 (True, "headline_count_vs_table"), head)
        self.assertFalse(ac.headline_vs_table("1 open purchase order is late."))
        self.assertFalse(ac.headline_vs_table(""))
