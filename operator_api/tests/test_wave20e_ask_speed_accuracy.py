"""Wave 20E regression tests: Ask speed breakthrough, prompt compaction, measure listing fit,
paid-status visibility, repair-loop capping, and zero-leak prose/ref guards (synthetic fixtures)."""
from __future__ import annotations

import datetime as dt
import os
import unittest
from unittest import mock

from operating import humanize, mcp_server, measures, ontology_tools_sql as sqlt
from operating import ontology_tools_packages as pkgs, purchasing_loop as pl
from operator_api import (
    ask_queries,
    ask_refs,
    simple_ask as sa,
)


class Wave20ESpeedAndAccuracyTests(unittest.TestCase):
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
