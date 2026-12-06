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
from operating.pg import business_views_supply_pricing as bvp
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


def _migrated(oid, qty, up, lt, *, uom=None, currency="CAD"):
    props = {"unit_price": _cell(Decimal(up), currency=currency),
             "line_total": _cell(Decimal(lt), currency=currency)}
    if qty is not None:
        props["ordered_quantity"] = _cell(Decimal(qty))
    if uom is not None:
        props["uom"] = _cell(uom, num=None, currency=None)
    rec = _rec(f"PurchaseOrderLine:portal.app_purchase_order_line:{oid}",
               "portal.app_purchase_order_line", props)
    rec.lineages = {"gold_etl_from_fm"}
    return rec


def _fm(oid, qty, cost, *, uom=None, currency=None):
    props = {"ordered_quantity": _cell(Decimal(qty)),
             "fm_item_cost": _cell(Decimal(cost), currency=currency)}
    if uom is not None:
        props["uom"] = _cell(uom, num=None, currency=None)
    rec = _rec(f"PurchaseOrderLine:portal.fm_generated_purchase_order_item:{oid}",
               "portal.fm_generated_purchase_order_item", props)
    rec.lineages = {"fm_bronze"}
    return rec


class MigratedPoLinesPricedByTheirOriginTests(unittest.TestCase):
    """A line the Portal migrated from FileMaker holds the cost as unit_price for one order and
    cost x quantity for another (measured live: 136 and 118 of 270 multi-unit orders), then
    multiplies by quantity into line_total. The FileMaker line of the same order prices it."""

    def test_origin_line_prices_a_migrated_line_whichever_way_the_migration_copied_it(self):
        # unit_price holds the extended 4,630 (qty 10,000 at 0.463): total multiplied again
        extended = _migrated(1, "10000", "4630", "46300000")
        fm = _fm(1, "10000", "0.463")
        origin = bvp.origin_price(extended, [fm])
        self.assertIs(origin, fm)
        up, lt, basis = bvp.line_money(extended, origin)
        self.assertEqual((_dec(up), _dec(lt), basis),
                         (Decimal("0.463"), Decimal("4630.00"), bvp.ORIGIN_PRICED))
        # unit_price holds the cost: the migration's total was right, the origin says the same
        per_unit = _migrated(2, "4", "446", "1784")
        fm2 = _fm(2, "4", "446")
        up, lt, basis = bvp.line_money(per_unit, bvp.origin_price(per_unit, [fm2]))
        self.assertEqual((_dec(up), _dec(lt), basis),
                         (Decimal("446"), Decimal("1784.00"), bvp.ORIGIN_PRICED))

    def test_no_single_matching_origin_line_leaves_the_migration_figure_unverified(self):
        line = _migrated(3, "10000", "4630", "46300000")
        # a different quantity, two lines, a zero cost, another system's line: none prices it
        for twins in ([_fm(3, "9", "0.463")], [_fm(4, "10000", "1"), _fm(5, "10000", "2")],
                      [_fm(6, "10000", "0")], []):
            self.assertIsNone(bvp.origin_price(line, twins))
        other = _fm(7, "10000", "0.463")
        other.lineages = {"bc_odata"}
        self.assertIsNone(bvp.origin_price(line, [other]))
        up, lt, basis = bvp.line_money(line, None)
        self.assertEqual((_dec(up), _dec(lt), basis),
                         (Decimal("4630"), Decimal("46300000"), bvp.MIGRATED_UNVERIFIED))

    def test_a_line_stating_no_quantity_matches_no_twin_and_is_unverified(self):
        """Portal line with no ordered quantity: the old pairing let it match any twin."""
        line = _migrated(13, None, "4630", "46300000")
        self.assertIsNone(bvp.origin_price(line, [_fm(13, "10000", "0.463")]))
        self.assertEqual(bvp.line_money(line, None)[2], bvp.MIGRATED_UNVERIFIED)

    def test_a_quantity_under_one_is_as_ambiguous_as_one_over_it(self):
        """Price per unit or extended cannot be told apart for any quantity but 1."""
        for qty in ("0.5", "0.25", "2", None):
            line = _migrated(19, qty, "100", "50")
            self.assertEqual(bvp.line_money(line, None)[2], bvp.MIGRATED_UNVERIFIED, qty)
        self.assertEqual(bvp.line_money(_migrated(20, "1", "100", "100"), None)[2], bvp.STATED)

    def test_a_unit_that_differs_when_both_state_one_is_no_match(self):
        line = _migrated(14, "5", "100", "500", uom="KG")
        self.assertIsNone(bvp.origin_price(line, [_fm(14, "5", "100", uom="drum")]))
        self.assertEqual(bvp.line_money(line, None)[2], bvp.MIGRATED_UNVERIFIED)
        # the same unit written another way, or one side stating none, still pairs
        same = _fm(15, "5", "100", uom="kg")
        self.assertIs(bvp.origin_price(line, [same]), same)
        silent = _fm(16, "5", "100")
        self.assertIs(bvp.origin_price(line, [silent]), silent)

    def test_an_origin_priced_line_keeps_its_own_currency_else_the_orders(self):
        usd = _migrated(17, "10", "50", "500", currency="USD")
        fm = _fm(17, "10", "5", currency="CAD")
        up, lt, _basis = bvp.line_money(usd, bvp.origin_price(usd, [fm]))
        self.assertEqual((up.currency, lt.currency), ("USD", "USD"))
        none = _migrated(18, "10", "50", "500", currency=None)
        fm2 = _fm(18, "10", "5", currency="CAD")
        up, lt, _basis = bvp.line_money(none, bvp.origin_price(none, [fm2]))
        # no currency of the line's own: left to the order's (the origin cell's never wins)
        self.assertEqual((up.currency, lt.currency), (None, None))

    def test_lines_that_need_no_check_are_stated_and_nothing_is_rewritten_by_ratio(self):
        one_unit = _migrated(8, "1", "2033.5", "2033.5")
        native = _rec("PurchaseOrderLine:bc.purchase_order_lines:9", "bc.purchase_order_lines", {
            "ordered_quantity": _cell(Decimal("10000")),
            "unit_price": _cell(Decimal("4630"), currency="CAD"),
            "line_total": _cell(Decimal("46300000"), currency="CAD")})
        for rec in (one_unit, native):
            up, lt, basis = bvp.line_money(rec, None)
            self.assertEqual(basis, bvp.STATED)
            self.assertEqual((_dec(up), _dec(lt)), (_dec(rec.cell("unit_price")),
                                                    _dec(rec.cell("line_total"))))
        self.assertFalse(hasattr(bvs, "_portal_lines_double_multiplied"))

    def _lines_total(self, line_ids, prices, *lines):
        from collections import Counter
        po_rec = bv.Rec("PurchaseOrder:portal.app_purchase_order:99", "PurchaseOrder",
                        "portal.app_purchase_order", "all",
                        handles={"api://portal.app_purchase_order/99@v1": "[]"})
        po_rec.cells["currency"] = [_cell("CAD", num=None, currency=None)]
        thing = bv.Thing([po_rec])
        po = bvs.Purchase(
            thing=thing, read=None, verdict=None, verdict_reason=None, days_late=None,
            marks=set(), lines=[(i, "[]") for i in line_ids], reads=bvs.Sources(), cols={},
            carrier=po_rec.object_id, pilot=False)
        row = bv.Row(thing)
        bvs._lines_total(row, po, {r.object_id: r for r in lines},
                         Counter({i: 1 for i in line_ids}), prices=prices)
        return row

    def test_the_orders_lines_total_uses_the_origin_and_has_no_sum_over_an_unverified_line(self):
        priced = _migrated(10, "10000", "4630", "46300000")
        fm = _fm(10, "10000", "0.463")
        frac = _migrated(12, "1", "100", "100")   # one unit: nothing to tell apart
        both = [priced.object_id, frac.object_id]
        got = self._lines_total(both, {priced.object_id: fm}, priced, frac).values
        self.assertEqual((got["lines_total"], got["lines_basis"]),
                         (Decimal("4730.00"), "verified"))
        # no origin line: the sum would be the migration's multiplied figure; there is none
        row = self._lines_total([priced.object_id], {}, priced)
        self.assertEqual((row.values["lines_total"], row.values["lines_total_currency"],
                          row.values["lines_basis"]), (None, None, "unverified"))
        self.assertTrue(row.cites["lines_basis"])
        # one unverified line among trusted ones: still no partial sum
        row = self._lines_total(both, {}, priced, frac)
        self.assertEqual((row.values["lines_total"], row.values["lines_basis"]),
                         (None, "unverified"))
        self.assertGreaterEqual(bv.VIEWS["purchase_orders"].version, 13)
        self.assertGreaterEqual(bv.VIEWS["purchase_order_lines"].version, 13)

    def test_a_total_built_from_lines_is_stated_only_when_every_line_is_trusted(self):
        """No header states a price: the lines are the only source. Trusted lines make the
        total; an unverified line leaves it unknown and says why, never a false 'agree'."""
        thing = bv.Thing([bv.Rec("PurchaseOrder:x:1", "PurchaseOrder", "portal.app_purchase_order",
                                 "all", handles={"api://x/1@v1": "[]"})])

        def settle(**values):
            row = bv.Row(thing)
            row.values.update({"total": None, "total_basis": None, "lines_total": None,
                               "lines_basis": None, "total_currency": "CAD",
                               "lines_total_currency": "CAD", **values})
            bvp.settle_total(row)
            return row.values
        unverified = settle(total=Decimal("0"), lines_basis="unverified")
        self.assertEqual((unverified["total"], unverified["total_basis"],
                          unverified["header_lines_differ"]), (None, "lines_unverified", None))
        # a header that is stated while the lines are unverified: its value stands, the
        # disagreement is unknown, never False
        header = settle(total=Decimal("100"), total_basis="header", lines_basis="unverified")
        self.assertEqual((header["total"], header["header_lines_differ"]), (Decimal("100"), None))
        built = settle(total=Decimal("50"), total_basis="lines", lines_total=Decimal("50"),
                       lines_basis="verified")
        self.assertEqual((built["total"], built["header_lines_differ"]), (Decimal("50"), False))
        none = settle(total=Decimal("0"))
        self.assertEqual((none["total"], none["total_basis"]), (None, None))


def _dec(cell):
    return Decimal(str(cell.num if cell.num is not None else cell.value))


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
