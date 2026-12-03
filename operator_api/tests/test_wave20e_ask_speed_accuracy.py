"""Wave 20E regression tests: Ask speed breakthrough, prompt compaction, measure listing fit,
paid-status visibility, repair-loop capping, and zero-leak prose/ref guards (synthetic fixtures)."""
from __future__ import annotations

import datetime as dt
import json
import os
import unittest
from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest import mock

from operating import humanize, mcp_server, measures, ontology_tools_sql as sqlt
from operating import ontology_tools_packages as pkgs, purchasing_loop as pl
from operator_api import (
    ask_check,
    ask_cover,
    ask_inspect,
    ask_patch,
    ask_queries,
    ask_refs,
    ask_round,
    simple_ask as sa,
)


class Wave20ESpeedAndAccuracyTests(unittest.TestCase):
    def test_system_prompt_is_compact_and_non_contradictory(self) -> None:
        sp = sa.system_prompt()
        self.assertLessEqual(len(sp), 22_000)
        with mock.patch.object(sqlt, "served_views", return_value=None):
            sp_all = sa.system_prompt()
        self.assertLessEqual(len(sp_all), 22_000)
        self.assertNotIn("Before each round, one short line on what you check", sp)
        self.assertNotIn("One sourced computation each; use it first, never a recount", sp)
        self.assertIn("Never mention plx.legs", sp)
        self.assertIn("Check `paid` and `amount_due`", sp)
        self.assertIn("exact computed percentages", sp)
        self.assertIn("never substitute another party's or system's record", sp)
        self.assertIn("Visual diagrams:", sp)

    def test_measure_listing_backward_compat_and_compact_fits_mcp_ceiling(self) -> None:
        full_lst = measures.listing(full=True)
        self.assertGreaterEqual(len(full_lst["measures"]), 40)
        self.assertIn("dimensions", full_lst["measures"][0])
        self.assertIn("period", full_lst["measures"][0])
        self.assertIn("owner", full_lst["reports"][0])

        compact_lst = measures.listing(full=True, compact=True)
        self.assertTrue(mcp_server.value_shown_fits(compact_lst, "plx.sql"))
        self.assertTrue(sqlt._fits_response(compact_lst))
        self.assertGreaterEqual(len(compact_lst["measures"]), 40)
        self.assertIn("owner", compact_lst["reports"][0])

    def test_joined_sql_passes_sql_validator_and_is_pg17_hash_merge_joinable(self) -> None:
        first, _ = sqlt.measure_statement({"measure": "revenue", "period": "2026-10"})
        second, _ = measures.reconcile_statement({"measure": "revenue", "period": "2026-10"})
        joined = ask_inspect.joined_sql(first, second, 1)
        self.assertNotIn("chr(", joined.lower())
        self.assertNotIn("IS NOT DISTINCT FROM", joined)
        self.assertIn("coalesce(a.k0::text, '__PLX_NULL__') = coalesce(b.k0::text, '__PLX_NULL__')", joined)
        self.assertTrue(sqlt.check(joined))

    def test_dimension_tokens_and_day_diffs_and_list_counts_trace_cleanly(self) -> None:
        back = ask_refs.Backing()
        back.read("Order for 2x2x55 corner guards.")
        self.assertEqual(
            ask_refs.typed("The goods (2 x 2 x 55 corner guards) are delayed.", back),
            [],
        )
        back2 = ask_refs.Backing()
        back2.read("Order for 2 x 2 x 55 corner guards.")
        self.assertEqual(ask_refs.typed("Item 2x2x55 is delayed.", back2), [])

        ev = {
            "type": "tool_call",
            "name": "plx.po_lifecycle",
            "arguments": {"po": "9001"},
            "result": json.dumps({
                "ok": True,
                "as_of": "2026-12-03",
                "pos": [{"po_number": "PO9001", "supplier_date": "2026-10-09"}],
                "steps": [{"step": "ordered"}, {"step": "sent"}, {"step": "invoiced"}],
            }),
        }
        # 2026-10-09 -> 2026-12-03 is exactly 55 days (same result anchor); steps has 3 items.
        rem, resolved = ask_inspect.resolve_derived(
            ["55", "3", "9999"],
            [ev],
            answer_text="PO9001 is 55 days late across 3 recorded steps (9999 unmatched).",
        )
        self.assertIn("55", resolved)
        self.assertIn("3", resolved)
        self.assertEqual(rem, ["9999"])

    def test_resolve_derived_rejects_fabricated_pct_currency_bare_open_and_cross_record_dates(self) -> None:
        # 15 items in `lines` + two separate records with dates 47 days apart (neither near today/as_of).
        ev = {
            "type": "tool_call",
            "name": "plx.purchase_order_package",
            "arguments": {"po": "9001"},
            "result": json.dumps({
                "ok": True,
                "as_of": "2026-12-03",
                "lines": [{"sku": f"ITEM-{chr(64 + i)}"} for i in range(1, 16)],
                "purchase_orders": [
                    {"po_number": "PO-A", "order_date": "2025-01-01"},
                    {"po_number": "PO-B", "order_date": "2025-02-17"},  # 47 days from PO-A (different dict!)
                ],
            }),
        }
        # Positive control: exact non-currency count "15 lines" DOES trace to len(lines)==15.
        rem_ok, res_ok = ask_inspect.resolve_derived(
            ["15"], [ev], answer_text="The PO has 15 lines.",
        )
        self.assertEqual(rem_ok, [])
        self.assertEqual(res_ok, ["15"])
        # Fabricated percentage "15%" and currency "$15" / "CAD 15" MUST NOT trace to len(lines)==15.
        rem_pct, _ = ask_inspect.resolve_derived(
            ["15"], [ev], answer_text="Discount is 15% on the lines.",
        )
        self.assertEqual(rem_pct, ["15"])
        rem_usd, _ = ask_inspect.resolve_derived(
            ["15"], [ev], answer_text="Freight fee is $15 across the lines.",
        )
        self.assertEqual(rem_usd, ["15"])
        rem_cad, _ = ask_inspect.resolve_derived(
            ["15"], [ev], answer_text="Freight fee is CAD 15 across the lines.",
        )
        self.assertEqual(rem_cad, ["15"])
        # Fabricated "47 open invoices" MUST NOT trace via bare "open" OR cross-record date diff!
        rem_open, _ = ask_inspect.resolve_derived(
            ["47"], [ev], answer_text="There are 47 open invoices.",
        )
        self.assertEqual(rem_open, ["47"])
        # Even with explicit "days", cross-record date diff (PO-A vs PO-B) MUST NOT trace!
        rem_cross, _ = ask_inspect.resolve_derived(
            ["47"], [ev], answer_text="PO-A is 47 days overdue.",
        )
        self.assertEqual(rem_cross, ["47"])

    def test_sanitize_unresolved_markers_never_leaks_question_mark_brackets(self) -> None:
        raw = "| PO | Amount |\n|---|---|\n| PO-1 | [?] |\n\nTotal is [?].\n```\n[?]\n```"
        got = ask_refs.sanitize_unresolved_markers(raw)
        self.assertIn("| PO-1 | \u2014 |", got)
        self.assertIn("Total is (not available).", got)
        self.assertIn("```\n[?]\n```", got)

    def test_strip_planning_preamble_and_clean_orphan_splices(self) -> None:
        leaked = (
            "I couldn't use the tool for listing the parts, so I split the question myself "
            "into three: orders, mail, and chat. I then read the email threads in full instead "
            "of relying on previews.\n\n"
            "Revenue was CAD 100.00.\n\n"
            "There was only one part to this question: October revenue. Both readings I took "
            "had already covered it, so there was nothing new to read."
        )
        cleaned, n = ask_cover.strip_planning_preamble(leaked)
        self.assertGreaterEqual(n, 3)
        self.assertEqual(cleaned, "Revenue was CAD 100.00.")

        spliced = (
            "````text\nsample block with 21 lines\n````\n\n"
            "- In Portal, **48,030 of 58,000** units are received across 14 lines. "
            "48,030 Twelve lines are fully received. 2 lines are short.\n"
            "- Ordered 21 cases. 21 Nov 2026 was the delivery date."
        )
        fixed, m = ask_patch.clean_orphan_ref_splices(spliced)
        self.assertEqual(m, 1)
        self.assertIn("14 lines. Twelve lines are fully received.", fixed)
        self.assertIn("2 lines are short.", fixed)
        # Day-first date "21 Nov 2026" after "Ordered 21 cases." MUST remain untouched!
        self.assertIn("Ordered 21 cases. 21 Nov 2026 was the delivery date.", fixed)

    def test_package_grounded_fast_path_defers_cover_and_skips_no_legs(self) -> None:
        ev = {
            "type": "tool_call",
            "name": "plx.po_lifecycle",
            "arguments": {"po": "9001"},
            "result": json.dumps({
                "ok": True,
                "pos": [{"po_number": "PO9001", "status": "open"}],
                "row_count": 1,
            }),
        }
        sql_ev = {
            "type": "tool_call",
            "name": "plx.sql",
            "arguments": {"sql": "SELECT paid, amount_due FROM supplier_invoices WHERE po_number = '9001'"},
            "result": json.dumps({
                "result": "sql://" + "a" * 20,
                "columns": ["paid", "amount_due"],
                "rows": [{"cite": "sql://" + "a" * 20 + "#row=0", "cells": [True, 0]}],
                "profile": {"rows": 1, "limit_hit": False, "exact": True},
            }),
        }
        self.assertTrue(ask_inspect.package_grounded([ev, sql_ev]))
        # Paginated package with next_cursor is NOT package_grounded.
        ev_paged = {
            **ev,
            "result": json.dumps({"ok": True, "pos": [{"po_number": "PO9001"}], "next_cursor": "abc"}),
        }
        self.assertFalse(ask_inspect.package_grounded([ev_paged]))
        # repair_for with legs=True still skips NO_LEGS on package_grounded runs
        ran = SimpleNamespace(
            final_text="PO9001 is open and no receipt is posted. Invoice is paid in full.",
            events=[ev, sql_ev],
            usage={},
        )
        self.assertIsNone(sa.repair_for([], legs=True)(ran))

    def test_patched_cover_protects_grounded_numeric_lines_but_allows_kind_b_d_or_untraced_drops(self) -> None:
        @dataclass
        class _Run:
            final_text: str
            events: list = field(default_factory=list)
            usage: dict = field(default_factory=dict)

        rid = "sql://" + "c" * 20
        sql_ev = {
            "type": "tool_call",
            "name": "plx.sql",
            "arguments": {"sql": "SELECT total FROM supplier_invoices"},
            "result": json.dumps({
                "result": rid,
                "columns": ["total"],
                "rows": [{"cite": f"{rid}#row=0", "cells": [1200.0]},
                         {"cite": f"{rid}#row=1", "cells": [3]}],
                "profile": {"rows": 2, "exact": True},
            }),
        }
        # Grounded Kind C numeric reconciliation line: drop is refused.
        written = "Balance is CAD 1,200.00 across 3 invoices. All records checked."
        patched_c = [ask_patch.Patch(0, 42, "Balance is CAD 1,200.00 across 3 invoices.", "omit", kinds=("C",))]
        out_c = ask_round.patched_cover(_Run(written, [sql_ev]), _Run("1. drop"), patched_c, written)
        self.assertIn("Balance is CAD 1,200.00 across 3 invoices.", out_c.final_text)

        # Kind D contradiction: drop IS allowed even though sentence has digits.
        patched_d = [ask_patch.Patch(0, 42, "Balance is CAD 1,200.00 across 3 invoices.", "contradicts table", kinds=("D",))]
        out_d = ask_round.patched_cover(_Run(written, [sql_ev]), _Run("1. drop"), patched_d, written)
        self.assertNotIn("Balance is CAD 1,200.00 across 3 invoices.", out_d.final_text)

        # Untraced figure in Kind A sentence: drop IS allowed.
        written_u = "Balance is CAD 9,999.00. All records checked."
        patched_u = [ask_patch.Patch(0, 24, "Balance is CAD 9,999.00.", "ungrounded", kinds=("A",))]
        out_u = ask_round.patched_cover(_Run(written_u, [sql_ev]), _Run("1. drop"), patched_u, written_u)
        self.assertNotIn("9,999.00", out_u.final_text)

    def test_beside_sync_cover_rechecks_when_untraced_left_and_reuses_when_cleared(self) -> None:
        rid = "sql://" + "b" * 20
        sql_ev = {
            "type": "tool_call",
            "name": "plx.sql",
            "arguments": {"sql": "SELECT total FROM orders WHERE status = 'open'"},
            "result": json.dumps({
                "result": rid,
                "columns": ["total"],
                "rows": [{"cite": f"{rid}#row=0", "cells": [100.0]}],
                "row_count": 1,
                "profile": {"rows": 1, "limit_hit": False, "columns": []},
            }),
        }
        @dataclass
        class _Run:
            final_text: str
            events: list = field(default_factory=list)
            usage: dict = field(default_factory=dict)

        # Case 1: patch clears untraced "999" -> left is empty -> reuse beside (1 cover call total).
        calls_cleared = []
        class FixSession:
            alive = True
            def turn(self, prompt, on_line, cancel):
                return _Run(f"1. Total is {{{{{rid}#row=0.total}}}} CAD.", usage={"subtype": "success"})

        check1 = sa.Checking(SimpleNamespace(_cover_call=lambda _p: calls_cleared.append(1) or '{"flags":[]}'),
                             "Status?", lambda k, d: None)
        first = _Run(final_text="Total is 999 CAD. No other orders exist.",
                     events=[sql_ev], usage={"subtype": "success"})
        with mock.patch.dict(os.environ, {ask_check.ENABLE_ENV: "cover"}):
            ask_round.after(first, FixSession(), redo=sa.repair_for([]), check=check1.hook)
        self.assertEqual(len(calls_cleared), 1)

        # Case 2: patch leaves "999" standing -> left is non-empty -> fresh=True MUST re-run (2 calls).
        calls_left = []
        class UnchangedSession:
            alive = True
            def turn(self, prompt, on_line, cancel):
                return _Run("1. stands", usage={"subtype": "success"})

        check2 = sa.Checking(SimpleNamespace(_cover_call=lambda _p: calls_left.append(1) or '{"flags":[]}'),
                             "Status?", lambda k, d: None)
        with mock.patch.dict(os.environ, {ask_check.ENABLE_ENV: "cover"}):
            ask_round.after(first, UnchangedSession(), redo=sa.repair_for([]), check=check2.hook)
        self.assertEqual(len(calls_left), 2)

    def test_actionable_flags_keeps_broadened_kind_a_and_factual_why(self) -> None:
        flags = [
            {"kind": "A", "sentence": "Both suppliers are unpaid.", "why": "one supplier was not checked"},
            {"kind": "A", "sentence": "The account looks steady.", "why": "query had WHERE status = 'open'"},
            {"kind": "A", "sentence": "Revenue was CAD 100.", "why": "could mention it is slightly imprecise phrasing"},
        ]
        kept = ask_cover.actionable_flags(flags, events=[], untraced=[])
        self.assertEqual(len(kept), 2)
        self.assertEqual(kept[0]["sentence"], "Both suppliers are unpaid.")
        self.assertEqual(kept[1]["sentence"], "The account looks steady.")

    def test_humanize_skips_default_llm_rewrite_for_clean_plain_english_and_ignores_fences(self) -> None:
        calls = []
        clean_with_tic = "Here's the thing: PO 9001 is open and invoice 123 is paid in full."
        fenced_only = "Here's the thing: example snippet:\n```sql\nSELECT * FROM biz.purchase_orders\n```"
        jargon_with_tic = "Here's the thing: ontology.entities shows sage://ap/1 with pilot = true."
        self.assertFalse(humanize.has_internal_jargon(fenced_only))
        self.assertTrue(humanize.has_internal_jargon(jargon_with_tic))
        self.assertTrue(humanize.has_internal_jargon("Field source_systems had limit_hit."))
        with mock.patch.dict(os.environ, {humanize.MODE_ENV: "rewrite"}), \
                mock.patch.object(humanize, "default_rewriter",
                                  return_value=lambda p: calls.append(p) or "PO 9001 is open and invoice 123 is paid in full."):
            got_clean = humanize.polish(clean_with_tic)
            self.assertEqual(calls, [])
            self.assertEqual(got_clean.text, clean_with_tic)
            humanize.polish(jargon_with_tic)
            self.assertEqual(len(calls), 1)

    def test_invoice_payment_status_annotated_in_packages_and_po_lifecycle_edge_cases(self) -> None:
        paid_inv = pkgs._annotate_invoice_payment({
            "document_number": "INV-1",
            "original_amount": "500.00",
            "original_amount_currency": "CAD",
            "amount_due": "0.00",
            "amount_due_currency": "CAD",
            "paid": True,
        })
        self.assertEqual(paid_inv["payment_status"], "paid in full (0 due)")

        # $0 unpaid invoice MUST NOT be mislabeled as paid in full!
        zero_unpaid = pkgs._annotate_invoice_payment({
            "document_number": "INV-ZERO",
            "original_amount": "0.00",
            "original_amount_currency": "CAD",
            "amount_due": "0.00",
            "amount_due_currency": "CAD",
            "paid": False,
        })
        self.assertEqual(zero_unpaid["payment_status"], "unpaid")

        # Applied credit memo (negative original, 0 due) -> "credit applied (0 due)"
        credit_applied = pkgs._annotate_invoice_payment({
            "document_number": "CM-1",
            "original_amount": "-150.00",
            "original_amount_currency": "CAD",
            "amount_due": "0.00",
            "amount_due_currency": "CAD",
            "paid": None,
        })
        self.assertEqual(credit_applied["payment_status"], "credit applied (0 due)")

        open_inv = pkgs._annotate_invoice_payment({
            "document_number": "INV-2",
            "original_amount": "500.00",
            "original_amount_currency": "CAD",
            "amount_due": "250.00",
            "amount_due_currency": "CAD",
            "due_date": "2026-12-10",
            "paid": False,
        })
        self.assertIn("open, 250.00 CAD due", open_inv["payment_status"])
        self.assertIn("due 2026-12-10", open_inv["payment_status"])

        report = pl.build_purchasing_loop(
            purchase_orders=[{
                "handle": "po://1",
                "po_number": "PO100900",
                "supplier_po_number": "PO900",
                "supplier": "Acme Supply",
                "status": "open",
                "order_date": "2026-10-01",
            }],
            receipts=[],
            supplier_invoices=[
                {
                    "handle": "inv://1",
                    "supplier": "Acme Supply",
                    "document_number": "INV-900",
                    "document_type": "invoice",
                    "document_date": "2026-10-15",
                    "original_amount": "500.00",
                    "original_amount_currency": "CAD",
                    "amount_due": "0.00",
                    "amount_due_currency": "CAD",
                    "paid": True,
                    "po_number": "PO900",
                },
                {
                    "handle": "inv://2",
                    "supplier": "Acme Supply",
                    "document_number": "INV-901",
                    "document_type": "invoice",
                    "document_date": "2026-10-16",
                    "original_amount": None,
                    "amount_due": None,
                    "paid": False,
                    "po_number": "PO900",
                },
            ],
            as_of=dt.date(2026, 12, 3),
        )
        inv_step = next(s for s in report.items[0].lifecycle if s.step == "invoiced")
        # Mixed paid + unpaid invoice MUST report open balance due, never paid in full!
        self.assertIn("open balance due", inv_step.detail)
        self.assertNotIn("paid in full", inv_step.detail)

    def test_ask_queries_inline_tally_guards_against_aggregates_limits_and_untraceable_sql(self) -> None:
        base = {
            "query": "SELECT po_number, source_systems FROM purchase_orders WHERE status = 'open'",
            "columns": ["po_number", "source_systems"],
            "rows": [["PO1", ["sage"]], ["PO2", ["sage", "portal"]]],
            "records": 2,
            "profile": {"exact": True, "rows_read": 2, "rows_shown": 2},
        }
        self.assertEqual(ask_queries._tally_from_table(base), {"Sage": 2, "Portal": 1})
        # GROUP BY / DISTINCT / LIMIT / UNION / grouped_by MUST fall back (None).
        self.assertIsNone(ask_queries._tally_from_table({
            **base, "query": "SELECT source_systems, count(*) FROM purchase_orders GROUP BY source_systems",
        }))
        self.assertIsNone(ask_queries._tally_from_table({
            **base, "query": "SELECT DISTINCT po_number, source_systems FROM purchase_orders",
        }))
        self.assertIsNone(ask_queries._tally_from_table({
            **base, "query": "SELECT po_number, source_systems FROM purchase_orders LIMIT 2",
        }))
        self.assertIsNone(ask_queries._tally_from_table({
            **base, "profile": {"exact": True, "rows_read": 2, "grouped_by": ["source_systems"]},
        }))


if __name__ == "__main__":
    unittest.main()
