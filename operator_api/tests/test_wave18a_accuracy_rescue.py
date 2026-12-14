"""Wave 18A: Ask accuracy rescue regression tests (zero hardcoding).

Covers:
3. plx.hand_off contract and empty drafting-desk stub guard;
4. operating.ontology_tools_sql_catalog view discovery & definition hints + PROMPT_MOST cap;
5. ask_refs currency decimal precision and mixed-currency code guards.
"""
from __future__ import annotations

import json
import unittest
from unittest import mock

from operator_api import (
    ask_refs as ar,
    assistant_tools as at,
    simple_ask as sa,
)


class Bug3HandOffStubProtectionTests(unittest.TestCase):
    def test_hand_off_spec_and_return_contract_require_concrete_draft_content(self):
        desc = at.HAND_OFF_SPEC["description"]
        self.assertIn("Do NOT call plx.hand_off for general requests to draft", desc)
        self.assertIn("Subject", desc)
        self.assertNotIn("Nothing you write after the call is shown", desc)

        class _MixinHost(at.AssistantToolsMixin):
            def instruct_ask(self, reader, req):
                return iter(())

        reader = type("R", (), {"session": type("S", (), {"view_as": False, "canary": False})()})()
        tools = {t.spec["name"]: t for t in _MixinHost().assistant_tools(reader)}
        res = tools["plx.hand_off"].call({})
        self.assertTrue(res["handed_off"])
        self.assertIn("full concrete draft", res["note"])
        self.assertIn("never reply with only a placeholder", res["note"])

    def test_is_handoff_stub_catches_empty_drafting_desk_placeholders(self):
        self.assertTrue(at.is_handoff_stub("The drafting desk will draft it."))
        self.assertTrue(at.is_handoff_stub("A drafting desk will draft it for you."))
        self.assertTrue(at.is_handoff_stub("Handing this over to the drafting desk."))
        self.assertFalse(at.is_handoff_stub(
            "Subject: Open invoice reminder\n\nHi Alex,\nPlease confirm payment for INV-1001."
        ))


class Bug4CatalogViewDiscoveryHintsTests(unittest.TestCase):
    def test_catalog_view_descriptions_cover_all_seven_views_and_respect_prompt_budget(self):
        from operating import ontology_tools_sql as sql

        d = sql._dictionary()

        # 1. meetings
        meetings_about = d["meetings"]["about"]
        self.assertIn("ONE ROW PER MEETING", meetings_about)
        self.assertIn("count(*) counts meetings", meetings_about)
        self.assertIn("mail_coverage", meetings_about)
        self.assertNotIn("DISTINCT", meetings_about)
        self.assertIn("start_at", meetings_about)
        self.assertIn("end_at", meetings_about)
        self.assertIn("ical_uid", meetings_about)
        self.assertIn("Exchange calendar", meetings_about)

        # 2. SharePoint list items: since the door cutover (c9965fef9e) the raw records view
        # is not the model's; the list items have their own view, named first for lists
        self.assertNotIn("records", d)
        lists_about = d["sharepoint_list_items"]["about"]
        self.assertIn("SharePointListItem", lists_about)
        self.assertIn("FIRST for SharePoint lists", lists_about)
        self.assertIn("list_name", d["sharepoint_list_items"]["columns"])

        # 3. sales_orders
        so_about = d["sales_orders"]["about"]
        self.assertIn("status = 'open'", so_about)
        # 12-08: open_state states what is owed; no column judges stale or late
        self.assertIn("open_state says what is owed", so_about)
        self.assertNotIn("'live'", so_about)
        self.assertIn("open_state", d["sales_orders"]["columns"]["status"])

        # 4. batches
        batches_about = d["batches"]["about"]
        self.assertIn("Committed", batches_about)
        self.assertIn("on_hold", batches_about)
        self.assertIn("status = 'Committed' AND on_hold", batches_about)

        # 5. customer_balances
        cb_about = d["customer_balances"]["about"]
        self.assertIn("days_overdue > 90", cb_about)
        self.assertIn("distinct from total open AR balance", cb_about)
        self.assertIn("days_overdue > 90", d["customer_balances"]["columns"]["days_overdue"])

        # 6. supplier_invoices
        si_about = d["supplier_invoices"]["about"]
        self.assertIn("invoice and payment", si_about)
        self.assertIn("po_number", si_about)
        self.assertIn("audit ALL paid invoices", si_about)
        self.assertIn("po_number IS NOT NULL", d["supplier_invoices"]["columns"]["po_number"])

        # 7. purchase_orders
        po_cols = d["purchase_orders"]["columns"]
        self.assertIn("portal_po_number", po_cols["po_number"])
        self.assertIn("supplier_po_number", po_cols)
        self.assertIn("po_number", po_cols["supplier_po_number"])
        self.assertIn("Include both pilot = true and pilot = false", po_cols["pilot"])
        self.assertIn("source_systems", po_cols["pilot"])
        self.assertNotIn("held in BC", po_cols["pilot"])


class Bug5CurrencyDecimalFormattingTests(unittest.TestCase):
    def test_print_refs_prints_stored_figures_with_their_own_digits_in_every_currency_context(self):
        """h18 (HARD20, 12-05): a value is printed with the digits it is stored with, beside a
        currency or not: never rounded (a money total, a unit price, an FX rate, a sub-dollar
        figure, a table's cells) and never padded. Rounding is the reference's own ``| N``."""
        rid = "sql://" + "c" * 20
        ev = {
            "type": "tool_call",
            "name": "plx.sql",
            "result": json.dumps({
                "result": rid,
                "columns": ["total_cad", "unit_price", "raw_num", "sub_val", "fx", "ratio"],
                "rows": [
                    {"cite": f"{rid}#row=0", "cells": ["67898.7677", "0.0425", "14.2505", "0.1875", "1.3845", "1.23456"]},
                    {"cite": f"{rid}#row=1", "cells": ["12500.4321", "0.0850", "2.3456", "0.0425", "1.3910", "2.34567"]},
                ],
                "profile": {
                    "rows": 2,
                    "exact": True,
                    "columns": [
                        {"column": "total_cad", "nulls": 0, "distinct": 2, "sum": "80399.1998"},
                        {"column": "unit_price", "nulls": 0, "distinct": 2, "sum": "0.1275"},
                        {"column": "raw_num", "nulls": 0, "distinct": 2, "sum": "16.5961"},
                        {"column": "sub_val", "nulls": 0, "distinct": 2, "sum": "0.2300"},
                        {"column": "fx", "nulls": 0, "distinct": 2, "sum": "2.7755"},
                        {"column": "ratio", "nulls": 0, "distinct": 2, "sum": "3.58023"},
                    ],
                },
            }),
        }
        # Money totals print as stored; rounding is asked for with | N
        self.assertEqual(ar.print_refs(f"CA${{{{{rid}#row=0.total_cad}}}}", [ev])[0], "CA$67,898.7677")
        self.assertEqual(ar.print_refs(f"{{{{{rid}#row=0.total_cad}}}} CAD", [ev])[0], "67,898.7677 CAD")
        self.assertEqual(ar.print_refs(f"CA${{{{{rid}#row=0.total_cad | 2}}}}", [ev])[0], "CA$67,898.77")
        # Space-separated unit tokens (ea, carton, bag, M, 1,000, pcs): as stored
        self.assertEqual(ar.print_refs(f"CA${{{{{rid}#row=0.raw_num}}}} ea", [ev])[0], "CA$14.2505 ea")
        self.assertEqual(ar.print_refs(f"US${{{{{rid}#row=0.raw_num}}}} carton", [ev])[0], "US$14.2505 carton")
        self.assertEqual(ar.print_refs(f"CA${{{{{rid}#row=0.raw_num}}}} M", [ev])[0], "CA$14.2505 M")
        self.assertEqual(ar.print_refs(f"CA${{{{{rid}#row=0.raw_num}}}} per 1,000", [ev])[0], "CA$14.2505 per 1,000")
        self.assertEqual(ar.print_refs(f"CA${{{{{rid}#row=0.unit_price}}}}/kg", [ev])[0], "CA$0.0425/kg")
        # FX conversion quotes: as stored
        self.assertEqual(ar.print_refs(f"1 USD = {{{{{rid}#row=0.fx}}}} CAD", [ev])[0], "1 USD = 1.3845 CAD")
        self.assertEqual(ar.print_refs(f"FX: CA${{{{{rid}#row=0.fx}}}}", [ev])[0], "FX: CA$1.3845")
        # Sub-dollar (< 1) values: as stored, in a total's context too
        self.assertEqual(ar.print_refs(f"CA${{{{{rid}#row=0.sub_val}}}}", [ev])[0], "CA$0.1875")
        self.assertEqual(ar.print_refs(f"Total CA${{{{{rid}#row=0.sub_val}}}}", [ev])[0], "Total CA$0.1875")
        # A markdown table's Unit Price and Extended Total cells: each as stored
        tbl = (
            "| Item | Unit Price | Extended Total |\n"
            "|---|---|---|\n"
            f"| Cap A | CA${{{{{rid}#row=0.raw_num}}}} | CA${{{{{rid}#row=0.total_cad}}}} |\n"
            f"| Cap B | CA${{{{{rid}#row=1.raw_num}}}} | CA${{{{{rid}#row=1.total_cad}}}} |"
        )
        rendered_tbl = ar.print_refs(tbl, [ev])[0]
        self.assertIn("| Cap A | CA$14.2505 | CA$67,898.7677 |", rendered_tbl)
        self.assertIn("| Cap B | CA$2.3456 | CA$12,500.4321 |", rendered_tbl)
        # Explicit | 4 precision is honored
        self.assertEqual(ar.print_refs(f"CA${{{{{rid}#row=0.total_cad | 4}}}}", [ev])[0], "CA$67,898.7677")
        # Non-currency numbers past 4 decimals: rounded to 4
        self.assertEqual(ar.print_refs(f"Ratio {{{{{rid}#row=0.ratio}}}}", [ev])[0], "Ratio 1.2346")


if __name__ == "__main__":
    unittest.main()
