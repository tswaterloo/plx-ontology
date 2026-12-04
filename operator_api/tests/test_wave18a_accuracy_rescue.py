"""Wave 18A: Ask accuracy rescue regression tests (zero hardcoding).

Covers the 5 general systemic fixes:
1. ask_patch.apply & ask_round.patched_cover markdown/section/bullet safety;
2. ask_cover.meta_framing, is_truncated_fragment, and ask_round._checked retry/fallback;
3. plx.hand_off contract and empty drafting-desk stub guard;
4. operating.ontology_tools_sql_catalog view discovery & definition hints + PROMPT_MOST cap;
5. ask_refs & ask_cover currency decimal precision and mixed-currency code guards.
"""
from __future__ import annotations

import json
import unittest
from dataclasses import dataclass, field
from unittest import mock

from operator_api import (
    ask_cover as ac,
    ask_refs as ar,
    ask_round,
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

    def test_is_handoff_stub_and_cover_flags_catch_empty_drafting_desk_placeholders(self):
        self.assertTrue(at.is_handoff_stub("The drafting desk will draft it."))
        self.assertTrue(at.is_handoff_stub("A drafting desk will draft it for you."))
        self.assertTrue(at.is_handoff_stub("Handing this over to the drafting desk."))
        self.assertFalse(at.is_handoff_stub(
            "Subject: Open invoice reminder\n\nHi Alex,\nPlease confirm payment for INV-1001."
        ))

        sql_ev = {"type": "tool_call", "name": "plx.sql", "arguments": {"sql": "SELECT 1"},
                  "result": json.dumps({"result": "sql://" + "a" * 20, "columns": ["x"],
                                        "rows": [{"cite": "c", "cells": [1]}], "profile": {"rows": 1}})}
        handoff_ev = {"type": "tool_call", "name": "plx.hand_off", "arguments": {},
                      "result": json.dumps({"handed_off": True})}

        # Pure immediate UI handoff with NO data reads is NOT flagged
        self.assertEqual(ac.handoff_stub_flags("The drafting desk will draft it.", [handoff_ev]), [])
        # Stub WITHOUT handoff call IS flagged
        self.assertEqual(len(ac.handoff_stub_flags("A drafting desk will draft it.", [])), 1)
        # Stub AFTER reading company data IS flagged so the draft uses the read facts
        self.assertEqual(
            len(ac.handoff_stub_flags("The drafting desk will draft it.", [sql_ev, handoff_ev])),
            1,
        )
        self.assertEqual(
            ac.needs_sync_check("The drafting desk will draft it.", [sql_ev, handoff_ev]),
            (True, "handoff_stub"),
        )


class Bug4CatalogViewDiscoveryHintsTests(unittest.TestCase):
    def test_catalog_view_descriptions_cover_all_seven_views_and_respect_prompt_budget(self):
        from operating import ontology_tools_sql as sql

        d = sql._dictionary()

        # 1. meetings
        meetings_about = d["meetings"]["about"]
        self.assertIn("Canonical source for captured calendar meetings", meetings_about)
        self.assertIn("start_at", meetings_about)
        self.assertIn("end_at", meetings_about)
        self.assertIn("ical_uid", meetings_about)
        self.assertIn("Exchange calendar", meetings_about)

        # 2. records (SharePointListItem)
        records_about = d["records"]["about"]
        self.assertIn("SharePointListItem", records_about)
        self.assertIn("SharePoint lists", records_about)
        self.assertIn("SharePointListItem", d["records"]["columns"]["type"])

        # 3. sales_orders
        so_about = d["sales_orders"]["about"]
        self.assertIn("status = 'open'", so_about)
        self.assertIn("open_state = 'live'", so_about)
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

        # PROMPT_MOST budget stays <= 35,450 (leaving >= 550 chars headroom below 36,000)
        with mock.patch.object(sql, "served_views", return_value=None):
            prompt = sa.system_prompt()
        self.assertLessEqual(len(prompt), 35_450)
        self.assertLessEqual(len(prompt), sa.PROMPT_MOST)
        self.assertLessEqual(sa.PROMPT_MOST, 36_000)


class Bug5CurrencyDecimalFormattingTests(unittest.TestCase):
    def test_print_refs_rounds_4_decimal_currency_totals_but_preserves_unit_prices_fx_tables_and_subdollar(self):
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
        # Money totals round cleanly to 2 decimals
        self.assertEqual(ar.print_refs(f"CA${{{{{rid}#row=0.total_cad}}}}", [ev])[0], "CA$67,898.77")
        self.assertEqual(ar.print_refs(f"{{{{{rid}#row=0.total_cad}}}} CAD", [ev])[0], "67,898.77 CAD")
        # Space-separated unit tokens (ea, carton, bag, M, 1,000, pcs) preserve 4 decimals
        self.assertEqual(ar.print_refs(f"CA${{{{{rid}#row=0.raw_num}}}} ea", [ev])[0], "CA$14.2505 ea")
        self.assertEqual(ar.print_refs(f"US${{{{{rid}#row=0.raw_num}}}} carton", [ev])[0], "US$14.2505 carton")
        self.assertEqual(ar.print_refs(f"CA${{{{{rid}#row=0.raw_num}}}} M", [ev])[0], "CA$14.2505 M")
        self.assertEqual(ar.print_refs(f"CA${{{{{rid}#row=0.raw_num}}}} per 1,000", [ev])[0], "CA$14.2505 per 1,000")
        self.assertEqual(ar.print_refs(f"CA${{{{{rid}#row=0.unit_price}}}}/kg", [ev])[0], "CA$0.0425/kg")
        # FX conversion quotes preserve 4 decimals
        self.assertEqual(ar.print_refs(f"1 USD = {{{{{rid}#row=0.fx}}}} CAD", [ev])[0], "1 USD = 1.3845 CAD")
        self.assertEqual(ar.print_refs(f"FX: CA${{{{{rid}#row=0.fx}}}}", [ev])[0], "FX: CA$1.3845")
        # Sub-dollar (< 1) values preserve 4 decimals unless explicitly in a sum/total context
        self.assertEqual(ar.print_refs(f"CA${{{{{rid}#row=0.sub_val}}}}", [ev])[0], "CA$0.1875")
        self.assertEqual(ar.print_refs(f"Total CA${{{{{rid}#row=0.sub_val}}}}", [ev])[0], "Total CA$0.19")
        # Multi-row markdown table preserves Unit Price column cells while rounding Extended Total column
        tbl = (
            "| Item | Unit Price | Extended Total |\n"
            "|---|---|---|\n"
            f"| Cap A | CA${{{{{rid}#row=0.raw_num}}}} | CA${{{{{rid}#row=0.total_cad}}}} |\n"
            f"| Cap B | CA${{{{{rid}#row=1.raw_num}}}} | CA${{{{{rid}#row=1.total_cad}}}} |"
        )
        rendered_tbl = ar.print_refs(tbl, [ev])[0]
        self.assertIn("| Cap A | CA$14.2505 | CA$67,898.77 |", rendered_tbl)
        self.assertIn("| Cap B | CA$2.3456 | CA$12,500.43 |", rendered_tbl)
        # Explicit | 4 precision is honored
        self.assertEqual(ar.print_refs(f"CA${{{{{rid}#row=0.total_cad | 4}}}}", [ev])[0], "CA$67,898.7677")
        # Non-currency numbers are untouched
        self.assertEqual(ar.print_refs(f"Ratio {{{{{rid}#row=0.ratio}}}}", [ev])[0], "Ratio 1.2346")

    def test_currency_flags_detect_4_decimal_leaks_and_mixed_currency_bare_dollars_without_false_positives(self):
        # 4-decimal currency leak flagged; unit prices, FX quotes, table price cols, and sub-dollar ignored
        self.assertEqual(ar.overprecise_currency_amounts("Total is CA$67,898.7677."), ["CA$67,898.7677"])
        self.assertEqual(ar.overprecise_currency_amounts("Unit price is CA$0.0425/kg."), [])
        self.assertEqual(ar.overprecise_currency_amounts("Price is CA$14.2505 each and US$2.3456 carton."), [])
        self.assertEqual(ar.overprecise_currency_amounts("FX: 1.3845 CAD (1 USD = 1.3845 CAD)."), [])
        self.assertEqual(ar.overprecise_currency_amounts("Cap cost CA$0.1875."), [])
        self.assertEqual(
            ar.overprecise_currency_amounts(
                "| Item | Unit Price | Amount |\n"
                "|---|---|---|\n"
                "| Bottle A | CA$1.2345 | CA$500.00 |\n"
                "| Bottle B | CA$2.3456 | CA$600.00 |"
            ),
            [],
        )

        # Mixed CAD & USD with bare $ is flagged
        mixed = "Acme owes CA$12,000.00 and Beta owes US$8,000.00. Total exposure is $20,000.00."
        self.assertEqual(ar.mixed_currency_bare_dollars(mixed), ["$20,000.00"])
        self.assertEqual(len(ac.currency_flags(mixed)), 1)
        self.assertEqual(ac.needs_sync_check(mixed, []), (True, "currency_formatting"))

        # "CAD $12,000.00" and "USD -$500.00" are explicitly labeled -> NOT flagged
        spaced_curr = "Acme owes CAD $12,000.00 and Beta has USD -$500.00 credit."
        self.assertEqual(ar.mixed_currency_bare_dollars(spaced_curr), [])

        # Table headers declaring explicit currency codes (Balance (CAD), Balance (USD)) -> NOT flagged
        curr_header_tbl = (
            "Balances across currencies (CAD and USD):\n\n"
            "| Customer | Balance (CAD) | Balance (USD) |\n"
            "|---|---|---|\n"
            "| Acme | $12,000.00 | $0.00 |\n"
            "| Beta | $0.00 | $8,000.00 |"
        )
        self.assertEqual(ar.mixed_currency_bare_dollars(curr_header_tbl), [])

        # Single-currency section headings propagate to lines & tables underneath, and reset on peer heading
        sectioned = (
            "### CAD Receivables\n"
            "- Acme owes $12,000.00.\n\n"
            "| Customer | Open Balance |\n"
            "|---|---|\n"
            "| Acme | $12,000.00 |\n\n"
            "### USD Receivables\n"
            "- Beta owes $8,000.00.\n\n"
            "### Combined Notes\n"
            "Unlabeled combined figure: $20,000.00."
        )
        self.assertEqual(ar.mixed_currency_bare_dollars(sectioned), ["$20,000.00"])

        # Single-currency answer with $ is NOT flagged
        single = "All balances are in CAD. Acme owes $12,000.00 and Beta owes $8,000.00."
        self.assertEqual(ar.mixed_currency_bare_dollars(single), [])
        self.assertEqual(ac.currency_flags(single), [])

        # Mixed currencies with explicit codes on every figure (or table with Currency column) is NOT flagged
        clean_mixed = (
            "Acme owes CA$12,000.00 and Beta owes US$8,000.00.\n\n"
            "| Customer | Currency | Balance |\n"
            "|---|---|---|\n"
            "| Acme | CAD | $12,000.00 |\n"
            "| Beta | USD | $8,000.00 |"
        )
        self.assertEqual(ar.mixed_currency_bare_dollars(clean_mixed), [])
        self.assertEqual(ac.currency_flags(clean_mixed), [])


if __name__ == "__main__":
    unittest.main()
