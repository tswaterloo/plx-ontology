"""Regression tests for Wave 16A data-graph cleanup, cross-system PO line cost
reconciliation, and Needs-you / Assist next_step hygiene (synthetic data only)."""
from __future__ import annotations

from decimal import Decimal
import unittest

from operating import assist_matters as am
from operating import assist_readings as ar
from operating import assist_waits as aw
from operating import record_evidence as rev
from operating.pg import business_views as bv
from operating.pg import business_views_supply as bvs
from operator_api import home_needs as hn


def _cell(value, *, num=None, currency="CAD", handle="api://portal.app_purchase_order_line/1@v1"):
    return bv.Cell(
        value=str(value),
        num=num if num is not None else value,
        currency=currency,
        field_path="row.x",
        rank=1,
        marks="[]",
        handle=handle,
    )


def _rec(oid: str, binding: str, props: dict) -> bv.Rec:
    rec = bv.Rec(oid, "PurchaseOrderLine", binding, "all",
                 handles={f"api://{binding}/{oid.rsplit(':', 1)[-1]}@v1": "[]"})
    for k, cell in props.items():
        rec.cells[k] = [cell]
    return rec


class GeneralizedLeadLinkContradictionTests(unittest.TestCase):
    def test_blocks_system_container_member_files_on_lead_only(self):
        self.assertTrue(rev.contradictory_lead_record_link(
            "ContainerMember.mentions_purchase_order", "lead",
            "PO0620.xml", "PO#0620", {"po_number": "PO620"},
            other_type="ContainerMember",
            other_fields={"name": "PO0620.xml", "path": "AOM2016_r1/PO0620.xml"},
        ))
        self.assertTrue(rev.contradictory_lead_record_link(
            "ContainerMember.mentions_sales_order", "lead",
            "SKILL.md", "OR10009999", {"order_number": "OR10009999"},
            other_type="ContainerMember",
            other_fields={"name": "SKILL.md", "path": "docs/SKILL.md"},
        ))
        self.assertFalse(rev.contradictory_lead_record_link(
            "ContainerMember.mentions_purchase_order", "verified",
            "PO0620.xml", "PO#0620", {"po_number": "PO620"},
            other_type="ContainerMember",
            other_fields={"name": "PO0620.xml", "path": "AOM2016_r1/PO0620.xml"},
        ))
        self.assertFalse(rev.contradictory_lead_record_link(
            "ContainerMember.mentions_purchase_order", "lead",
            "PO#5109.pdf", "PO#5109", {"fm_po_number": "PO5109"},
            other_type="ContainerMember",
            other_fields={"name": "PO#5109.pdf", "path": "Orders/PO#5109.pdf"},
        ))

    def test_blocks_mismatched_po_fields_and_preserves_multi_po_and_aliases(self):
        self.assertTrue(rev.contradictory_lead_record_link(
            "SupplierConfirmation.confirms", "lead",
            "", "PO#5082", {"fm_po_number": "PO5082"},
            other_fields={"po_reference": "4766"},
        ))
        self.assertTrue(rev.contradictory_lead_record_link(
            "PackingSlip.for_purchase_order", "lead",
            "", "PO#0828", {"po_number": "PO828"},
            other_fields={"po_reference": "PO30020665"},
        ))
        self.assertTrue(rev.contradictory_lead_record_link(
            "SupplierInvoice.for_purchase_order", "lead",
            "INV-99", "PO#0281", {"po_number": "PO281"},
            other_fields={"po_reference": "30003669"},
        ))
        # Multi-PO reference covering both target and another PO must be preserved
        self.assertFalse(rev.contradictory_lead_record_link(
            "PackingSlip.for_purchase_order", "lead",
            "", "PO#5082", {"fm_po_number": "PO5082"},
            other_fields={"po_reference": "PO4766 / PO5082"},
        ))
        # Valid alias match on fm_po_number must be preserved
        self.assertFalse(rev.contradictory_lead_record_link(
            "SupplierConfirmation.confirms", "lead",
            "", "PO100083", {"po_number": "PO100083", "fm_po_number": "PO5148"},
            other_fields={"po_reference": "5148"},
        ))

    def test_blocks_mismatched_so_and_coa_receipt_line_lot_only(self):
        self.assertTrue(rev.contradictory_lead_record_link(
            "SupplierInvoice.for_sales_order", "lead",
            "OR10001111", "OR10002222", {"order_number": "OR10002222"},
        ))
        self.assertFalse(rev.contradictory_lead_record_link(
            "SupplierInvoice.for_sales_order", "lead",
            "OR10002222", "OR10002222", {"order_number": "OR10002222"},
        ))
        self.assertTrue(rev.contradictory_lead_record_link(
            "CertificateOfAnalysis.for_receipt_line", "lead",
            "LOT-AAA", "Lot LOT-BBB", {"supplier_lot_number": "LOT-BBB"},
            other_fields={"lot": "LOT-AAA"},
        ))
        self.assertFalse(rev.contradictory_lead_record_link(
            "CertificateOfAnalysis.for_receipt_line", "lead",
            "LOT-BBB", "Lot LOT-BBB", {"supplier_lot_number": "LOT-BBB"},
            other_fields={"lot": "lot bbb"},
        ))
        # COA.for_batch is NOT blocked when finished lot differs from bulk batch
        self.assertFalse(rev.contradictory_lead_record_link(
            "CertificateOfAnalysis.for_batch", "lead",
            "23060B", "BC-23060A", {"lot_number": "BC-23060A"},
            other_fields={"lot": "23060B"},
        ))

    def test_sql_predicate_contains_all_four_general_guards(self):
        sql = rev.contradictory_lead_link_sql("l", "f", "t")
        self.assertIn("l.tier = 'lead'", sql)
        self.assertIn("f.type = 'ContainerMember'", sql)
        self.assertIn("SupplierConfirmation.confirms", sql)
        self.assertIn("PackingSlip.for_purchase_order", sql)
        self.assertIn("CertificateOfAnalysis.for_receipt_line", sql)
        self.assertIn("regexp_matches", sql)
        # Empty-string shadowing guards and SO order_number parity
        self.assertIn("COALESCE(NULLIF(btrim(f.fields->>'po_number'), ''), NULLIF(btrim(f.fields->>'po_reference'), ''))", sql)
        self.assertIn("COALESCE(NULLIF(btrim(f.fields->>'name'), ''), f.label, '')", sql)
        self.assertIn("f.fields->>'order_number'", sql)
        self.assertIn("(?:OR[#-]?|SO\\s*[#-]?\\s*)0*([0-9]{4,})", sql)

    def test_english_or_year_filename_never_triggers_so_contradiction(self):
        # "or 2026" / "or 1000" in English prose/filenames must not match OR-prefixed SOs
        self.assertFalse(rev.contradictory_lead_record_link(
            "ContainerMember.mentions_sales_order", "lead",
            "Budget 2025 or 2026 Plan.pdf", "OR10002222", {"order_number": "OR10002222"},
            other_fields={"name": "Budget 2025 or 2026 Plan.pdf"},
        ))
        self.assertFalse(rev.contradictory_lead_record_link(
            "ContainerMember.mentions_sales_order", "lead",
            "500 or 1000 units quote.pdf", "OR10002222", {"order_number": "OR10002222"},
            other_fields={"name": "500 or 1000 units quote.pdf"},
        ))
        # Explicit OR10001111 / OR-10001111 / SO 10001 still trigger contradiction
        self.assertTrue(rev.contradictory_lead_record_link(
            "ContainerMember.mentions_sales_order", "lead",
            "Picking OR-10001111.pdf", "OR10002222", {"order_number": "OR10002222"},
            other_fields={"name": "Picking OR-10001111.pdf"},
        ))
        self.assertTrue(rev.contradictory_lead_record_link(
            "ContainerMember.mentions_sales_order", "lead",
            "Invoice SO 10001.pdf", "OR10002222", {"order_number": "OR10002222"},
            other_fields={"name": "Invoice SO 10001.pdf"},
        ))
        # Empty-string po_number must fall through to po_reference (never shadow it)
        self.assertTrue(rev.contradictory_lead_record_link(
            "PackingSlip.for_purchase_order", "lead",
            "", "PO#0828", {"po_number": "PO828"},
            other_fields={"po_number": "   ", "po_reference": "PO30020665"},
        ))
        # Empty-string ContainerMember name must fall through to label
        self.assertTrue(rev.contradictory_lead_record_link(
            "ContainerMember.mentions_purchase_order", "lead",
            "PO0620.xml", "PO#0620", {"po_number": "PO620"},
            other_type="ContainerMember",
            other_fields={"name": "  ", "path": "AOM2016_r1/PO0620.xml"},
        ))


class PortalDoubleMultipliedPoLinesTests(unittest.TestCase):
    def test_detects_portal_etl_double_multiplied_line_totals_and_skips_normal_lines(self):
        # Synthetic PO: header total = 5,231.90 (4,630 + 13% tax), Portal stored extended
        # 4,630 in unit_price and multiplied by qty 10,000 -> 46,300,000 line_total.
        bad_line = _rec("PurchaseOrderLine:portal.app_purchase_order_line:1",
                        "portal.app_purchase_order_line", {
                            "ordered_quantity": _cell(Decimal("10000")),
                            "unit_price": _cell(Decimal("4630"), currency="CAD"),
                            "line_total": _cell(Decimal("46300000"), currency="CAD"),
                        })
        self.assertTrue(bvs._portal_lines_double_multiplied(
            [(bad_line, "[]")], Decimal("5231.90"),
            header_currency="CAD", order_currency="CAD",
        ))

        # Normal Portal line: qty=10,000, unit_price=0.463, line_total=4,630
        good_line = _rec("PurchaseOrderLine:portal.app_purchase_order_line:2",
                         "portal.app_purchase_order_line", {
                             "ordered_quantity": _cell(Decimal("10000")),
                             "unit_price": _cell(Decimal("0.463"), currency="CAD"),
                             "line_total": _cell(Decimal("4630"), currency="CAD"),
                         })
        self.assertFalse(bvs._portal_lines_double_multiplied(
            [(good_line, "[]")], Decimal("5231.90"),
            header_currency="CAD", order_currency="CAD",
        ))

        # BC line must never be rewritten
        bc_line = _rec("PurchaseOrderLine:bc.purchase_order_lines:3",
                       "bc.purchase_order_lines", {
                           "ordered_quantity": _cell(Decimal("10000")),
                           "unit_price": _cell(Decimal("4630"), currency="CAD"),
                           "line_total": _cell(Decimal("46300000"), currency="CAD"),
                       })
        self.assertFalse(bvs._portal_lines_double_multiplied(
            [(bc_line, "[]")], Decimal("5231.90"),
            header_currency="CAD", order_currency="CAD",
        ))

        # Missing or zero header total (total_basis='lines') must never trigger
        self.assertFalse(bvs._portal_lines_double_multiplied(
            [(bad_line, "[]")], Decimal("0"),
            header_currency="CAD", order_currency="CAD",
        ))
        self.assertFalse(bvs._portal_lines_double_multiplied(
            [(bad_line, "[]")], None,
            header_currency="CAD", order_currency="CAD",
        ))

    def test_rejects_negative_credit_lines_and_currency_mismatch_and_guards_fractional_qty(self):
        bad_line = _rec("PurchaseOrderLine:portal.app_purchase_order_line:10",
                        "portal.app_purchase_order_line", {
                            "ordered_quantity": _cell(Decimal("10000")),
                            "unit_price": _cell(Decimal("4630"), currency="CAD"),
                            "line_total": _cell(Decimal("46300000"), currency="CAD"),
                        })
        credit_line = _rec("PurchaseOrderLine:portal.app_purchase_order_line:11",
                           "portal.app_purchase_order_line", {
                               "ordered_quantity": _cell(Decimal("1")),
                               "unit_price": _cell(Decimal("-100"), currency="CAD"),
                               "line_total": _cell(Decimal("-100"), currency="CAD"),
                           })
        # Any negative credit/discount line disables double-multiplication heuristic
        self.assertFalse(bvs._portal_lines_double_multiplied(
            [(bad_line, "[]"), (credit_line, "[]")], Decimal("5231.90"),
            header_currency="CAD", order_currency="CAD",
        ))

        # Currency mismatch between header (USD) and line (CAD) disables heuristic
        self.assertFalse(bvs._portal_lines_double_multiplied(
            [(bad_line, "[]")], Decimal("5231.90"),
            header_currency="USD", order_currency="CAD",
        ))

        # Fractional qty (0 < qty <= 1) line keeps lt_cell in _lines_total (matching _purchase_order_lines)
        from collections import Counter
        frac_line = _rec("PurchaseOrderLine:portal.app_purchase_order_line:12",
                         "portal.app_purchase_order_line", {
                             "ordered_quantity": _cell(Decimal("0.5")),
                             "unit_price": _cell(Decimal("200"), currency="CAD"),
                             "line_total": _cell(Decimal("100"), currency="CAD"),
                         })
        po_rec = bv.Rec("PurchaseOrder:portal.app_purchase_order:99", "PurchaseOrder",
                        "portal.app_purchase_order", "all",
                        handles={"api://portal.app_purchase_order/99@v1": "[]"})
        po_rec.cells["currency"] = [_cell("CAD", num=None, currency=None)]
        thing = bv.Thing([po_rec])
        po = bvs.Purchase(
            thing=thing, read=None, verdict=None, verdict_reason=None, days_late=None,
            marks=set(),
            lines=[(bad_line.object_id, "[]"), (frac_line.object_id, "[]")],
            reads=bvs.Sources(), cols={}, carrier=po_rec.object_id, pilot=False,
        )
        lines_map = {bad_line.object_id: bad_line, frac_line.object_id: frac_line}
        held = Counter({bad_line.object_id: 1, frac_line.object_id: 1})
        row = bv.Row(thing)
        bvs._lines_total(
            row, po, lines_map, held,
            header_total=Decimal("5231.90"), header_currency="CAD",
        )
        # bad_line (qty=10000 > 1) -> 4630; frac_line (qty=0.5 <= 1) -> line_total 100 (NOT unit_price 200)
        self.assertEqual(row.values["lines_total"], Decimal("4730.00"))
        self.assertEqual(row.values["lines_total_currency"], "CAD")

        # View versions bumped to >= 6 for automatic rebuild on deploy
        self.assertGreaterEqual(bv.VIEWS["purchase_orders"].version, 6)
        self.assertGreaterEqual(bv.VIEWS["purchase_order_lines"].version, 6)


class AssistNextStepAndNeedsYouPrecisionTests(unittest.TestCase):
    def test_conversation_and_wait_sql_always_populate_and_heal_next_act(self):
        conv_sql = am._readings_sql()
        self.assertIn("COALESCE(CASE b.act_class", conv_sql)
        self.assertIn(", 'reply')", conv_sql)
        self.assertIn("COALESCE(NULLIF(btrim(m.next_act), ''), 'nothing') = 'nothing'", conv_sql)

        wait_sql = aw._upsert_waits_sql()
        self.assertIn("m.kind = 'wait'", wait_sql)
        self.assertIn("COALESCE(NULLIF(btrim(m.next_act), ''), 'nothing') = 'nothing'", wait_sql)

    def test_ephemeral_promises_filtered_while_real_promises_kept(self):
        for ephemeral in (
            "You said: Printing the batch sheet now",
            "Printing the BC now",
            "You said: come talk in person",
            "You said: look into all of this shortly",
            "I'll check on this soon.",
            "Sending it right now",
        ):
            self.assertTrue(aw.is_ephemeral_promise(ephemeral), ephemeral)

        for real in (
            "You said: Share the testing spreadsheet",
            "You said: send orders of about 200 cases each",
            "You said: locate the item requested by QA",
            "You said: make sure the inventory reconciliation happens",
            "You said: revise the PO if necessary and order more",
        ):
            self.assertFalse(aw.is_ephemeral_promise(real), real)

    def test_stage_rail_and_blank_reply_and_ephemeral_promise_filtered_in_home_needs(self):
        self.assertTrue(ar.is_automated_system_alert(
            summary="COS requests signature to approve the Stage Rail Route B promotion, which expires after 72 hours",
        ))
        self.assertTrue(ar.is_noop_model_summary(
            "The reply is blank, and the earlier question is not restated.",
        ))
        self.assertTrue(hn._filtered_reply_matter({
            "kind_of_matter": "promise",
            "subject": "You said: come talk in person",
            "summary": "come talk in person",
            "next_act": "nothing",
            "due_at": "2026-12-05T00:00:00Z",
        }))
        self.assertFalse(hn._filtered_reply_matter({
            "kind_of_matter": "promise",
            "subject": "You said: Share the testing spreadsheet",
            "summary": "Share the testing spreadsheet",
            "next_act": "nothing",
            "due_at": "2026-12-05T00:00:00Z",
        }))


if __name__ == "__main__":
    unittest.main()
