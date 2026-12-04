"""Wave 23B regression tests: multi-ref +/- arithmetic with currency/unit safety guards,
unwrapped profile column matching, rate/record-code false-positive tracing fixes,
headline_vs_table false-positive elimination, package-backed empty collection checks,
and compact measure dimensions in simple_ask.system_prompt() (all synthetic fixtures)."""
from __future__ import annotations

import datetime as dt
import json
import unittest
from types import SimpleNamespace
from unittest import mock

from operating import ontology_tools_sql as sqlt
from operator_api import ask_cover, ask_inspect, ask_refs, simple_ask as sa


RID_A = "sql://aaaaaaaaaaaaaaaaaaaa"
RID_B = "sql://bbbbbbbbbbbbbbbbbbbb"
RID_C = "sql://cccccccccccccccccccc"


def _sql_event(rid: str, columns: list[str], rows: list[list], profile: dict) -> dict:
    return {
        "type": "tool_call",
        "name": "plx.sql",
        "arguments": {"sql": "SELECT 1"},
        "result": json.dumps({
            "result": rid,
            "columns": columns,
            "rows": [{"cite": f"{rid}#row={i}", "cells": r} for i, r in enumerate(rows)],
            "row_count": len(rows),
            "profile": profile,
        }),
    }


class MultiRefArithmeticAndSafetyTests(unittest.TestCase):
    def test_unwrapped_profile_column_pct_sums_resolve_cleanly(self) -> None:
        """Profile columns wrapped in untrusted_text envelopes (e.g. aliased percentage
        columns with spaces and '%') resolve cleanly across 2-term and 3-term sums."""
        usd_ev = _sql_event(
            RID_A,
            ["Customer", "Revenue (USD)", "Invoices", "Share of USD sales %"],
            [
                ["Acme Corp", "1227197.04", "40", "25.8"],
                ["Beta Labs", "899100.00", "22", "18.9"],
                ["Gamma Co", "500000.00", "15", "10.5"],
            ],
            {
                "rows": 3,
                "columns": [
                    {"column": "Customer"},
                    {"column": {"untrusted_text": "Revenue (USD)", "origin": {"citation": "workbench://plx.sql"}},
                     "sum": "2626297.04"},
                    {"column": "Invoices", "sum": "77"},
                    {"column": {"untrusted_text": "Share of USD sales %", "origin": {"citation": "workbench://plx.sql"}},
                     "sum": "55.2"},
                ],
            },
        )
        cad_ev = _sql_event(
            RID_B,
            ["Customer", "Revenue (CAD)", "Invoices", "Share of CAD sales %"],
            [
                ["Northstar", "1168912.90", "88", "16.9"],
                ["Harbor Co", "760000.00", "54", "11.0"],
                ["Summit Inc", "622000.00", "41", "9.0"],
            ],
            {
                "rows": 3,
                "columns": [
                    {"column": "Customer"},
                    {"column": {"untrusted_text": "Revenue (CAD)", "origin": {"citation": "workbench://plx.sql"}},
                     "sum": "2550912.90"},
                    {"column": "Invoices", "sum": "183"},
                    {"column": {"untrusted_text": "Share of CAD sales %", "origin": {"citation": "workbench://plx.sql"}},
                     "sum": "36.9"},
                ],
            },
        )
        text = (
            f"Top 2 USD share: {{{{{RID_A}#row=0.Share of USD sales % + "
            f"{RID_A}#row=1.Share of USD sales % | 1}}}}%. "
            f"Top 3 CAD share: {{{{{RID_B}#row=0.Share of CAD sales % + "
            f"{RID_B}#row=1.Share of CAD sales % + {RID_B}#row=2.Share of CAD sales % | 1}}}}%."
        )
        got = ask_refs.render(
            text, [usd_ev, cad_ev], asked=["Top 2 USD and top 3 CAD customers"], today=dt.date(2026, 12, 3)
        )
        self.assertEqual(got.bad, [])
        self.assertEqual(got.untraced, [])
        self.assertEqual(got.text, "Top 2 USD share: 44.7%. Top 3 CAD share: 36.9%.")

    def test_six_term_sum_and_subtraction_resolve_with_precision(self) -> None:
        ev = _sql_event(
            RID_A,
            ["bucket", "share_pct", "amount_cad"],
            [
                ["b0", "10.1", "100.50"],
                ["b1", "12.2", "200.25"],
                ["b2", "8.3", "50.00"],
                ["b3", "5.4", "25.00"],
                ["b4", "4.0", "10.00"],
                ["b5", "3.5", "5.00"],
            ],
            {
                "rows": 6,
                "columns": [
                    {"column": "bucket"},
                    {"column": "share_pct", "sum": "43.5"},
                    {"column": "amount_cad", "sum": "390.75", "kind": "money"},
                ],
            },
        )
        sum6 = " + ".join(f"{RID_A}#row={i}.share_pct" for i in range(6))
        diff = f"{RID_A}#row=1.amount_cad - {RID_A}#row=0.amount_cad"
        got = ask_refs.render(
            f"Sum6={{{{{sum6} | 1}}}}%, Diff=CAD {{{{{diff} | 2}}}}",
            [ev],
            today=dt.date(2026, 12, 3),
        )
        self.assertEqual(got.bad, [])
        self.assertEqual(got.text, "Sum6=43.5%, Diff=CAD 99.75")

    def test_rejects_mixed_currencies_and_mismatched_units(self) -> None:
        """CRITICAL SAFETY GUARD: never add/subtract CAD + USD or money + percent/count."""
        mixed_rows = _sql_event(
            RID_A,
            ["customer", "currency", "revenue", "row_count"],
            [
                ["Acme", "CAD", "1000.00", "5"],
                ["Beta", "USD", "2000.00", "3"],
            ],
            {
                "rows": 2,
                "columns": [
                    {"column": "customer"},
                    {"column": "currency"},
                    {"column": "revenue", "kind": "money", "sum": [
                        {"currency": "CAD", "sum": "1000.00"},
                        {"currency": "USD", "sum": "2000.00"},
                    ]},
                    {"column": "row_count", "sum": "8"},
                ],
            },
        )
        named_cols = _sql_event(
            RID_B,
            ["revenue_cad", "revenue_usd", "share_pct"],
            [["500.00", "400.00", "25.0"]],
            {
                "rows": 1,
                "columns": [
                    {"column": "revenue_cad", "sum": "500.00", "kind": "money"},
                    {"column": "revenue_usd", "sum": "400.00", "kind": "money"},
                    {"column": "share_pct", "sum": "25.0"},
                ],
            },
        )
        # 1. Mixed CAD + USD cells via sibling currency column
        g1 = ask_refs.render(f"{{{{{RID_A}#row=0.revenue + {RID_A}#row=1.revenue | 2}}}}", [mixed_rows])
        self.assertEqual(len(g1.bad), 1)
        self.assertIn("CAD and USD", g1.bad[0])
        # 2. Mixed CAD + USD sum() calls
        g2 = ask_refs.render(f"{{{{sum({RID_A}.revenue, CAD) + sum({RID_A}.revenue, USD) | 2}}}}", [mixed_rows])
        self.assertEqual(len(g2.bad), 1)
        self.assertIn("CAD and USD", g2.bad[0])
        # 3. Mixed CAD - USD named columns
        g3 = ask_refs.render(f"{{{{{RID_B}#row=0.revenue_cad - {RID_B}#row=0.revenue_usd | 2}}}}", [named_cols])
        self.assertEqual(len(g3.bad), 1)
        self.assertIn("CAD and USD", g3.bad[0])
        # 4. Money + percentage unit mismatch
        g4 = ask_refs.render(f"{{{{{RID_B}#row=0.revenue_cad + {RID_B}#row=0.share_pct | 2}}}}", [named_cols])
        self.assertEqual(len(g4.bad), 1)
        # 5. Money + count mismatch
        g5 = ask_refs.render(f"{{{{{RID_A}#row=0.revenue + {RID_A}#row=0.row_count | 2}}}}", [mixed_rows])
        self.assertEqual(len(g5.bad), 1)
        # 6. Same currency/unit count addition still works cleanly
        g6 = ask_refs.render(f"{{{{{RID_A}#row=0.row_count + {RID_A}#row=1.row_count}}}}", [mixed_rows])
        self.assertEqual(g6.bad, [])
        self.assertEqual(g6.text, "8")

    def test_p1_1_non_money_columns_do_not_inherit_row_currency(self) -> None:
        ev = _sql_event(
            RID_A,
            ["supplier", "currency", "po_count", "total_qty", "avg_days", "weight_kg", "total"],
            [
                ["Acme", "CAD", "3", "100", "5", "12.5", "1000.00"],
                ["Beta", "USD", "4", "250", "8", "7.5", "2000.00"],
            ],
            {
                "rows": 2,
                "columns": [
                    {"column": "supplier"},
                    {"column": "currency"},
                    {"column": "po_count", "sum": "7"},
                    {"column": "total_qty", "sum": "350"},
                    {"column": "avg_days", "sum": "13"},
                    {"column": "weight_kg", "sum": "20.0"},
                    {"column": "total", "kind": "money", "sum": [
                        {"currency": "CAD", "sum": "1000.00"},
                        {"currency": "USD", "sum": "2000.00"},
                    ]},
                ],
            },
        )
        # Counts / quantities / durations / weights across CAD and USD rows MUST succeed
        ok = ask_refs.render(
            f"POs={{{{{RID_A}#row=0.po_count + {RID_A}#row=1.po_count}}}}, "
            f"Qty={{{{{RID_A}#row=0.total_qty + {RID_A}#row=1.total_qty}}}}, "
            f"Days={{{{{RID_A}#row=0.avg_days + {RID_A}#row=1.avg_days}}}}, "
            f"Kg={{{{{RID_A}#row=0.weight_kg + {RID_A}#row=1.weight_kg | 1}}}}",
            [ev],
        )
        self.assertEqual(ok.bad, [])
        self.assertEqual(ok.text, "POs=7, Qty=350, Days=13, Kg=20.0")

        # Count + money MUST still be rejected!
        bad = ask_refs.render(f"{{{{{RID_A}#row=0.po_count + {RID_A}#row=0.total | 2}}}}", [ev])
        self.assertEqual(len(bad.bad), 1)

    def test_p1_r2_entity_money_aliases_stay_money_and_reject_cad_plus_usd(self) -> None:
        """Computed SQL aliases combining entity nouns with money tokens (order_total,
        invoice_total, line_total, unit_price, unit_cost, customer_balance, supplier_spend,
        order_value, invoice_amount, "Order total") MUST inherit row currency and reject
        CAD + USD, while total_orders, po_count, total_units, and "Order count" stay non-money."""
        money_cols = [
            "order_total", "invoice_total", "line_total", "unit_price", "unit_cost",
            "customer_balance", "supplier_spend", "order_value", "invoice_amount",
            "Order total",
        ]
        non_money_cols = ["total_orders", "po_count", "total_units", "Order count"]
        cols = ["currency", *money_cols, *non_money_cols]
        row0 = ["CAD", *("100.00" for _ in money_cols), *("3" for _ in non_money_cols)]
        row1 = ["USD", *("200.00" for _ in money_cols), *("4" for _ in non_money_cols)]
        ev = _sql_event(
            RID_A,
            cols,
            [row0, row1],
            {
                "rows": 2,
                "columns": [
                    {"column": "currency"},
                    *({"column": c, "sum": "300.00"} for c in money_cols),
                    *({"column": c, "sum": "7"} for c in non_money_cols),
                ],
            },
        )
        for col in money_cols:
            ref = f"{{{{{RID_A}#row=0.{col} + {RID_A}#row=1.{col} | 2}}}}"
            got = ask_refs.render(ref, [ev])
            self.assertEqual(len(got.bad), 1, f"{col} should reject CAD + USD")
            self.assertIn("CAD and USD", got.bad[0], col)
        for col in non_money_cols:
            ref = f"{{{{{RID_A}#row=0.{col} + {RID_A}#row=1.{col}}}}}"
            got = ask_refs.render(ref, [ev])
            self.assertEqual(got.bad, [], f"{col} should stay non-money: {got.bad}")
            self.assertEqual(got.text, "7", col)

    def test_p1_2_mul_and_div_propagate_currency_and_block_mixed_terms(self) -> None:
        ev = _sql_event(
            RID_A,
            ["qty_a", "qty_b", "unit_price_cad", "unit_price_usd", "freight_cad"],
            [["10", "5", "20.00", "15.00", "50.00"]],
            {
                "rows": 1,
                "columns": [
                    {"column": "qty_a", "sum": "10"},
                    {"column": "qty_b", "sum": "5"},
                    {"column": "unit_price_cad", "sum": "20.00", "kind": "money"},
                    {"column": "unit_price_usd", "sum": "15.00", "kind": "money"},
                    {"column": "freight_cad", "sum": "50.00", "kind": "money"},
                ],
            },
        )
        # qty_a * unit_price_cad + qty_b * unit_price_usd -> MUST FAIL (CAD + USD)
        bad_mul = ask_refs.render(
            f"{{{{{RID_A}#row=0.qty_a * {RID_A}#row=0.unit_price_cad + "
            f"{RID_A}#row=0.qty_b * {RID_A}#row=0.unit_price_usd | 2}}}}",
            [ev],
        )
        self.assertEqual(len(bad_mul.bad), 1)
        self.assertIn("CAD and USD", bad_mul.bad[0])

        # unit_price_cad / qty_a + unit_price_usd / qty_b -> MUST FAIL (CAD + USD)
        bad_div = ask_refs.render(
            f"{{{{{RID_A}#row=0.unit_price_cad / {RID_A}#row=0.qty_a + "
            f"{RID_A}#row=0.unit_price_usd / {RID_A}#row=0.qty_b | 2}}}}",
            [ev],
        )
        self.assertEqual(len(bad_div.bad), 1)
        self.assertIn("CAD and USD", bad_div.bad[0])

        # qty_a * unit_price_cad + freight_cad -> MUST SUCCEED (both CAD)
        ok_same = ask_refs.render(
            f"CAD {{{{{RID_A}#row=0.qty_a * {RID_A}#row=0.unit_price_cad + "
            f"{RID_A}#row=0.freight_cad | 2}}}}",
            [ev],
        )
        self.assertEqual(ok_same.bad, [])
        self.assertEqual(ok_same.text, "CAD 250.00")

        # Direct currency * currency and CAD / USD rejected
        self.assertEqual(
            len(ask_refs.render(f"{{{{{RID_A}#row=0.unit_price_cad * {RID_A}#row=0.freight_cad}}}}", [ev]).bad),
            1,
        )
        self.assertEqual(
            len(ask_refs.render(f"{{{{{RID_A}#row=0.unit_price_cad / {RID_A}#row=0.unit_price_usd}}}}", [ev]).bad),
            1,
        )

    def test_p1_3_profile_single_currency_validation_and_untagged_aggregates(self) -> None:
        cad_ev = _sql_event(
            RID_A,
            ["currency", "total", "qty"],
            [["CAD", "100.00", "2"], ["CAD", "250.00", "3"]],
            {
                "rows": 2,
                "columns": [
                    {"column": "currency", "distinct": 1, "nulls": 0, "values": [{"cell": "CAD", "n": 2}]},
                    {"column": "total", "kind": "money", "sum": "350.00", "min": "100.00", "max": "250.00"},
                    {"column": "qty", "sum": "5"},
                ],
            },
        )
        usd_ev = _sql_event(
            RID_B,
            ["currency", "total"],
            [["USD", "400.00"]],
            {
                "rows": 1,
                "columns": [
                    {"column": "currency", "distinct": 1, "nulls": 0, "values": [{"cell": "USD", "n": 1}]},
                    {"column": "total", "kind": "money", "sum": "400.00", "min": "400.00"},
                ],
            },
        )
        # Same-currency cell minus untagged min() SUCCEEDS
        ok = ask_refs.render(f"CAD {{{{{RID_A}#row=1.total - min({RID_A}.total) | 2}}}}", [cad_ev])
        self.assertEqual(ok.bad, [])
        self.assertEqual(ok.text, "CAD 150.00")

        # Untagged sum(CAD) + sum(USD) FAILS!
        bad_mix = ask_refs.render(f"{{{{sum({RID_A}.total) + sum({RID_B}.total) | 2}}}}", [cad_ev, usd_ev])
        self.assertEqual(len(bad_mix.bad), 1)
        self.assertIn("CAD and USD", bad_mix.bad[0])

        # Profile with nulls > 0 or distinct > 1 or non-money column rejects explicit currency tag
        null_ccy_ev = _sql_event(
            RID_C,
            ["currency", "total", "qty"],
            [["CAD", "100.00", "2"], [None, "50.00", "1"]],
            {
                "rows": 2,
                "columns": [
                    {"column": "currency", "distinct": 1, "nulls": 1, "values": [{"cell": "CAD", "n": 1}]},
                    {"column": "total", "kind": "money", "sum": "150.00"},
                    {"column": "qty", "sum": "3"},
                ],
            },
        )
        self.assertEqual(len(ask_refs.render(f"{{{{sum({RID_C}.total, CAD)}}}}", [null_ccy_ev]).bad), 1)
        self.assertEqual(len(ask_refs.render(f"{{{{sum({RID_A}.qty, CAD)}}}}", [cad_ev]).bad), 1)

    def test_nit_3_and_5_integer_column_header_and_unit_tagged_functions(self) -> None:
        ev = _sql_event(
            RID_A,
            ["0", "d1", "untagged_money"],
            [["10", "2026-11-20", "100.00"], ["20", "2026-11-25", "200.00"]],
            {
                "rows": 2,
                "columns": [
                    {"column": 0, "sum": "30"},
                    {"column": "d1"},
                    {"column": "untagged_money", "kind": "money", "sum": "300.00"},
                ],
            },
        )
        # Nit 3: integer column header 0 resolves cleanly via stat("0")
        ok0 = ask_refs.render(f"{{{{{RID_A}#row=0.0 + {RID_A}#row=1.0}}}}", [ev], today=dt.date(2026, 12, 3))
        self.assertEqual(ok0.bad, [])
        self.assertEqual(ok0.text, "30")

        # Nit 5: count + count and days + days succeed; count + days and count + untagged_money fail
        ok_cnt = ask_refs.render(f"{{{{count({RID_A}) + count({RID_A})}}}}", [ev], today=dt.date(2026, 12, 3))
        self.assertEqual(ok_cnt.bad, [])
        self.assertEqual(ok_cnt.text, "4")
        ok_days = ask_refs.render(
            f"{{{{days({RID_A}#row=0.d1, today) + days({RID_A}#row=1.d1, today)}}}}",
            [ev],
            today=dt.date(2026, 12, 3),
        )
        self.assertEqual(ok_days.bad, [])
        self.assertEqual(ok_days.text, "21")
        bad_cd = ask_refs.render(
            f"{{{{count({RID_A}) + days({RID_A}#row=0.d1, today)}}}}",
            [ev],
            today=dt.date(2026, 12, 3),
        )
        self.assertEqual(len(bad_cd.bad), 1)
        bad_cm = ask_refs.render(
            f"{{{{count({RID_A}) + {RID_A}#row=0.untagged_money}}}}",
            [ev],
            today=dt.date(2026, 12, 3),
        )
        self.assertEqual(len(bad_cm.bad), 1)
        # Nit R2: chained (money_no_ccy + money_no_ccy) + count() MUST still reject!
        bad_chained_cm = ask_refs.render(
            f"{{{{({RID_A}#row=0.untagged_money + {RID_A}#row=1.untagged_money) + count({RID_A})}}}}",
            [ev],
            today=dt.date(2026, 12, 3),
        )
        self.assertEqual(len(bad_chained_cm.bad), 1)

    def test_scalar_single_currency_sum_with_matching_tag_accepted_mismatch_rejected(self) -> None:
        ev = _sql_event(
            RID_C,
            ["customer", "oct_2025_usd", "change_usd", "qty"],
            [["Acme", "291492.92", "397020.42", "82"]],
            {
                "rows": 1,
                "columns": [
                    {"column": "customer"},
                    {"column": "oct_2025_usd", "sum": "291492.92"},
                    {"column": "change_usd", "sum": "397020.42"},
                    {"column": "qty", "sum": "82"},
                ],
            },
        )
        ok = ask_refs.render(
            f"USD {{{{sum({RID_C}.change_usd, USD)}}}} "
            f"({{{{sum({RID_C}.change_usd, USD) / sum({RID_C}.oct_2025_usd, USD) * 100 | 1}}}}%)",
            [ev],
        )
        self.assertEqual(ok.bad, [])
        self.assertEqual(ok.text, "USD 397,020.42 (136.2%)")

        wrong_ccy = ask_refs.render(f"{{{{sum({RID_C}.change_usd, CAD)}}}}", [ev])
        self.assertEqual(len(wrong_ccy.bad), 1)
        self.assertIn("not per currency", wrong_ccy.bad[0])

        non_ccy = ask_refs.render(f"{{{{sum({RID_C}.qty, USD)}}}}", [ev])
        self.assertEqual(len(non_ccy.bad), 1)
        self.assertIn("not per currency", non_ccy.bad[0])


class TracingAndCoverChurnEliminationTests(unittest.TestCase):
    def test_rate_numbers_and_prefixed_record_codes_trace_without_weakening_fabrication_guard(self) -> None:
        back = ask_refs.Backing()
        back.read("Quoted 456.89 and 1,171.40 per kg; email subject PETRA PO#5529 and PO 371; 500 or 600 units, so 700 units.")
        self.assertEqual(
            ask_refs.typed("Price is CAD 456.89/kg or CA$1,171.40/kg on PO5529 (5529) and PO-371.", back),
            [],
        )
        # Fabricated positive/negative rates and fabricated PO/OR/SO digits MUST still be caught!
        self.assertEqual(
            ask_refs.typed("Price is CAD 999.99/kg or -888.88/kg on PO999123, OR600, SO700.", back),
            ["999.99/kg", "-888.88/kg", "PO999123", "OR600", "SO700"],
        )

    def test_headline_vs_table_ignores_dates_years_ids_money_units_and_qty_fractions(self) -> None:
        timeline = (
            "| Step | Date | What the records show |\n"
            "|---|---|---|\n"
            "| Ordered | 24 Sep 2026 | Open |\n"
            "| Confirmed | 25 Sep 2026 | Confirmed |\n"
            "| Shipped | 9 Oct 2026 | Carrier note |\n"
            "| Invoiced | 13 Oct 2026 | Paid in full |"
        )
        po_answer = (
            "**PO 9001 (Portal PO100901), Northstar Containers:** the PO is still open and no "
            "receipt has been posted (0 of 2,990 received). Delivery was expected 9 Oct 2026, "
            "and invoice 88101 for CAD 3,581.42 is already **paid in full**.\n\n" + timeline
        )
        self.assertFalse(ask_cover.headline_vs_table(po_answer))

        rev_answer = (
            "In October 2026 (1–31 Oct) we invoiced **637,051.47 CAD** and **688,513.34 USD**.\n\n"
            "| Currency | Oct 2026 | Sep 2026 |\n|---|---|---|\n"
            "| CAD | 637,051.47 | 472,011.04 |\n| USD | 688,513.34 | 350,992.64 |"
        )
        self.assertFalse(ask_cover.headline_vs_table(rev_answer))

        # Blank-header key-value card does not act as a multi-item list
        kv_answer = (
            "Of the 16 batches on QC hold, one blocks an open order.\n\n"
            "| | |\n|---|---|\n| Batch | BC-9001 |\n| Weight | 500 kg |\n| Status | Hold |"
        )
        self.assertFalse(ask_cover.headline_vs_table(kv_answer))

        # Real headline-vs-table count contradictions MUST still fire, including prose with
        # common English words ("case 2 orders", "order 2 items")!
        four_row_table = (
            "| PO | Supplier | Days late |\n|---|---|---|\n"
            "| PO9001 | Northstar | 55 |\n| PO9002 | Acme | 23 |\n"
            "| PO9003 | Beta | 6 |\n| PO9004 | Gamma | 1 |"
        )
        self.assertTrue(ask_cover.headline_vs_table("**1 open purchase orders are late today.**\n\n" + four_row_table))
        self.assertTrue(ask_cover.headline_vs_table("In this case 2 orders are late.\n\n" + four_row_table))
        self.assertTrue(ask_cover.headline_vs_table("We need to order 2 items urgently.\n\n" + four_row_table))

    def test_package_grounded_po_with_empty_receipts_defers_cover_to_background(self) -> None:
        pkg_ev = {
            "type": "tool_call",
            "name": "plx.purchase_order_package",
            "arguments": {"po": "9001"},
            "result": json.dumps({
                "ok": True,
                "po_count": 1,
                "purchase_orders": [{"po_number": "PO9001", "status": "open", "supplier": "Northstar"}],
                "receipts": [],
                "supplier_invoices": [{"invoice_number": "88101", "total": "3581.42", "currency": "CAD", "paid": True}],
                "truncated": False,
                "partial": False,
            }),
        }
        open_ev = {
            "type": "tool_call",
            "name": "plx.open",
            "arguments": {"citation": "graph-mail://m/1"},
            "result": json.dumps({"citation": "graph-mail://m/1", "text": "Delivered 9 Oct 2026"}),
        }
        po_answer = (
            "**PO 9001, Northstar:** open with no receipt posted (not received on this PO). "
            "Invoice 88101 for CAD 3,581.42 is paid in full.\n\n"
            "| Step | Date |\n|---|---|\n| Ordered | 24 Sep 2026 |\n| Invoiced | 13 Oct 2026 |"
        )
        # 1. Single package: package_grounded() is True and headline_vs_table is False
        self.assertTrue(ask_inspect.package_grounded([pkg_ev]))
        self.assertFalse(ask_cover.headline_vs_table(po_answer))
        # 2. Package + plx.open: explicit PO receipt absence does not trigger sync cover
        run_sync, reason = ask_cover.needs_sync_check(po_answer, [pkg_ev, open_ev])
        self.assertFalse(run_sync, reason)
        # 3. Overly broad phrases ("nothing recorded", bare "not received") STILL trigger sync cover!
        broad_answer = "**PO 9001, Northstar:** nothing recorded and not received.\n\n| Step | Date |\n|---|---|\n| Ordered | 24 Sep 2026 |"
        self.assertTrue(ask_cover.needs_sync_check(broad_answer, [pkg_ev, open_ev])[0])
        # 4. If receipts were NON-EMPTY on ANY PO package (no sticky OR!), sync cover MUST fire!
        non_empty_pkg = {
            **pkg_ev,
            "result": json.dumps({
                "ok": True,
                "po_count": 1,
                "purchase_orders": [{"po_number": "PO9002", "status": "open"}],
                "receipts": [{"receipt_number": "R-1", "qty": 100}],
                "truncated": False,
                "partial": False,
            }),
        }
        self.assertTrue(ask_cover.needs_sync_check(po_answer, [pkg_ev, non_empty_pkg])[0])
        # 5. If plx.search or plx.sql was also called, stripping is disabled -> sync cover fires!
        search_ev = {
            "type": "tool_call",
            "name": "plx.search",
            "arguments": {"query": "PO9001", "since": "2026-09-01"},
            "result": json.dumps({"documents": [], "completeness": {"complete": True, "truncated": False}}),
        }
        self.assertTrue(ask_cover.needs_sync_check(po_answer, [pkg_ev, search_ev])[0])
        # 6. plx.shipment_cost_package empty shipments NEVER strips negative shipment claims!
        ship_pkg = {
            "type": "tool_call",
            "name": "plx.shipment_cost_package",
            "arguments": {"shipper": "Northstar"},
            "result": json.dumps({"ok": True, "shipments": [], "freight_bills": [{"id": "FB1"}]}),
        }
        ship_ans = "No shipments were found; order was not shipped."
        self.assertTrue(ask_cover.needs_sync_check(ship_ans, [ship_pkg, open_ev])[0])
        # 7. Unrelated universal claim ("no emails found") MUST still trigger sync cover!
        with_mail_claim = po_answer + "\n\nNo emails were found for this supplier."
        self.assertTrue(ask_cover.needs_sync_check(with_mail_claim, [pkg_ev, open_ev])[0])

    def test_system_prompt_includes_compact_measure_dimensions_within_24k_budget(self) -> None:
        sp = sa.system_prompt()
        self.assertLessEqual(len(sp), 24_000)
        with mock.patch.object(sqlt, "served_views", return_value=None):
            sp_all = sa.system_prompt()
        self.assertLessEqual(len(sp_all), 24_000)
        self.assertIn("purchases_ordered (purchase_orders, order_date, by supplier/purchaser/status/verdict)", sp)
        self.assertIn("revenue (sales_invoice_lines, invoice_date, by customer/customer_chain/item_code/category/line_type)", sp)


if __name__ == "__main__":
    unittest.main()
