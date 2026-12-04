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
    ask_queries,
    ask_refs,
    ask_round,
    simple_ask as sa,
)


class Wave20ESpeedAndAccuracyTests(unittest.TestCase):
    def test_system_prompt_is_compact_and_non_contradictory(self) -> None:
        sp = sa.system_prompt()
        self.assertLessEqual(len(sp), 24_000)
        with mock.patch.object(sqlt, "served_views", return_value=None):
            sp_all = sa.system_prompt()
        self.assertLessEqual(len(sp_all), 24_000)
        self.assertNotIn("Before each round, one short line on what you check", sp)
        self.assertNotIn("One sourced computation each; use it first, never a recount", sp)
        self.assertNotIn("plx.legs", sp)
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

    def test_dimension_tokens_trace_cleanly(self) -> None:
        back = ask_refs.Backing()
        back.read("Order for 2x2x55 corner guards.")
        self.assertEqual(
            ask_refs.typed("The goods (2 x 2 x 55 corner guards) are delayed.", back),
            [],
        )
        back2 = ask_refs.Backing()
        back2.read("Order for 2 x 2 x 55 corner guards.")
        self.assertEqual(ask_refs.typed("Item 2x2x55 is delayed.", back2), [])

    def test_sanitize_unresolved_markers_never_leaks_question_mark_brackets(self) -> None:
        raw = "| PO | Amount |\n|---|---|\n| PO-1 | [?] |\n\nTotal is [?].\n```\n[?]\n```"
        got = ask_refs.sanitize_unresolved_markers(raw)
        self.assertIn("| PO-1 | \u2014 |", got)
        self.assertIn("Total is (not available).", got)
        self.assertIn("```\n[?]\n```", got)

    def test_strip_planning_preamble(self) -> None:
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

    def test_checking_hook_never_blocks_with_sync_cover_or_sentence_patch(self) -> None:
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

        calls = []
        class FixSession:
            alive = True
            def turn(self, prompt, on_line, cancel):
                raise AssertionError("sentence_patch turn must not run")

        check1 = sa.Checking(SimpleNamespace(_cover_call=lambda _p: calls.append(1) or '{"flags":[]}'),
                             "Status?", lambda k, d: None)
        first = _Run(final_text="Total is 999 CAD. No other orders exist.",
                     events=[sql_ev], usage={"subtype": "success"})
        with mock.patch.dict(os.environ, {ask_check.ENABLE_ENV: "cover"}):
            got1 = ask_round.after(first, FixSession(), redo=sa.repair_for([]), check=check1.hook)
        self.assertEqual(calls, [])
        self.assertEqual(got1.final_text, first.final_text)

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
