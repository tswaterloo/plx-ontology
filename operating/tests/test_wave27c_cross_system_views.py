"""Wave 27C tests — Cross-System ``biz.*`` Views Truth Overhaul:
1. ``p35``: ``biz.sales_invoices.order_handle`` & ``shipment_handle`` (with Door v2 column ACLs)
2. ``p39``: ``biz.sales_order_lines`` canonical ``item_code`` + ``source_item_code``, and
   ``biz.stock`` ``product_handle`` + ``stock_source``
3. ``h11``: ``SalesOrder.erp_order`` corroborated clustering in ``biz.sales_orders`` (with
   ``NEVER_AUTHORITY_LINEAGES`` & Sage-uniqueness guards)
4. ``R-1531``: FileMaker-migrated Portal PO ``fm_po_number`` canonicalization +
   ``portal_po_number`` eliminating BC↔Portal ``PO100xxx`` collisions
5. Full Postgres end-to-end Door v2 ``assert_classes_cover_inputs``, index, and people-exclusion
   verification.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
import unittest
from decimal import Decimal
from unittest import mock

from operating import ontology_tools as ot
from operating import ontology_tools_business as tb
from operating import ontology_tools_sql_catalog as sql_cat
from operating.pg import business_views as bv
from operating.pg import business_views_supply as bvs
from operating.tests import test_business_views as tbv
from operating.tests import test_ontology_tools_table as tab
from tests import test_ontology_tools_evidence as ev


def _cell(value, *, prop="x", num=None, currency=None, marks="[]", handle="api://h",
          unit=None, lineage="test"):
    return bv.Cell(
        value=value, num=num, currency=currency, field_path=prop,
        recorded_at=None, marks=marks, handle=handle, unit=unit, tax_basis=None, lineage=lineage,
    )


def _rec(oid, otype, binding, cells, *, aud="api:public.test", handle=None,
         lineages=None, vm="[]"):
    r = bv.Rec(oid, otype, binding, aud)
    r.handles[handle or f"api://{oid}"] = vm
    if lineages:
        r.lineages.update(lineages)
    for k, c in cells.items():
        r.cells[k] = [c]
    return r


class _StubReader(bv.Reader):
    def __init__(self, by_type, *, links=None, linked=None, id_types=None):
        super().__init__(None, None)
        self._by_type = by_type
        self._links = list(links or ())
        self._linked = linked or {}
        self._id_types = id_types or {}

    def records(self, object_type, props=None, *, include_empty=False):
        return dict(self._by_type.get(object_type, {}))

    def ids(self, object_type):
        return {oid: r.audience_key for oid, r in self._by_type.get(object_type, {}).items()}

    def identity_types(self, object_type):
        return list(self._id_types.get(object_type, ()))

    def link_rows(self, link_types, tiers=None):
        lt = set(link_types)
        ts = None if tiers is None else set(tiers)
        return [row for row in self._links if row[3] in lt and (ts is None or row[4] in ts)]

    def linked(self, link_type, ends, targets, tiers=None):
        raw = self._linked.get(link_type, {})
        if raw:
            return {k: [(t, m) for t, m in v if t in targets] for k, v in raw.items() if k in ends}
        return super().linked(link_type, ends, targets, tiers=tiers or bv.SOLID_TIERS)


class Wave27CUnitTests(unittest.TestCase):
    AS_OF = dt.date(2026, 12, 4)

    # ------------------------------------------------------------------ Fix 1: p35
    def test_p35_sales_invoices_order_and_shipment_handles_and_acls(self) -> None:
        cust = _rec("Customer:portal.sage_ar_customer:c1", "Customer", "portal.sage_ar_customer",
                    {"name": _cell("Acme Corp"), "erp_code": _cell("ACME1")})
        # Clustered SalesOrder (Portal + FM + Sage)
        so_portal = _rec("SalesOrder:portal.app_sales_order:57", "SalesOrder", "portal.app_sales_order",
                         {"order_number": _cell("SO-FM-57")}, aud="api:portal",
                         handle="api://portal.app_sales_order/57", lineages={"gold_etl_from_fm"})
        so_sage = _rec("SalesOrder:portal.sage_oe_order_header:57", "SalesOrder", "portal.sage_oe_order_header",
                       {"order_number": _cell("OR1000147779")}, aud="api:sage",
                       handle="api://portal.sage_oe_order_header/57", lineages={"sage_bronze"})
        so_multi = _rec("SalesOrder:portal.sage_oe_order_header:99", "SalesOrder", "portal.sage_oe_order_header",
                        {"order_number": _cell("OR999")}, aud="api:sage",
                        handle="api://portal.sage_oe_order_header/99", lineages={"sage_bronze"})
        sh1 = _rec("Shipment:portal.sage_oe_shipment_header:1", "Shipment", "portal.sage_oe_shipment_header",
                   {"sage_shipment_number": _cell("SH-1")}, aud="api:ship1",
                   handle="api://portal.sage_oe_shipment_header/1")
        sh2a = _rec("Shipment:portal.sage_oe_shipment_header:2a", "Shipment", "portal.sage_oe_shipment_header",
                    {"sage_shipment_number": _cell("SH-2A")}, aud="api:ship2a",
                    handle="api://portal.sage_oe_shipment_header/2a")
        sh2b = _rec("Shipment:portal.sage_oe_shipment_header:2b", "Shipment", "portal.sage_oe_shipment_header",
                    {"sage_shipment_number": _cell("SH-2B")}, aud="api:ship2b",
                    handle="api://portal.sage_oe_shipment_header/2b")
        inv1 = _rec("SalesInvoice:portal.sage_oe_invoice_header:1", "SalesInvoice", "portal.sage_oe_invoice_header",
                    {"invoice_number": _cell("IN-1"), "subtotal": _cell("100", num=Decimal("100"), currency="CAD")},
                    aud="api:inv1", handle="api://inv/1")
        inv2 = _rec("SalesInvoice:portal.sage_oe_invoice_header:2", "SalesInvoice", "portal.sage_oe_invoice_header",
                    {"invoice_number": _cell("IN-2"), "subtotal": _cell("200", num=Decimal("200"), currency="CAD")},
                    aud="api:inv2", handle="api://inv/2")
        inv3 = _rec("SalesInvoice:portal.sage_oe_invoice_header:3", "SalesInvoice", "portal.sage_oe_invoice_header",
                    {"invoice_number": _cell("IN-3"), "subtotal": _cell("300", num=Decimal("300"), currency="CAD")},
                    aud="api:inv3", handle="api://inv/3")
        il2 = _rec("SalesInvoiceLine:portal.sage_oe_invoice_detail:2", "SalesInvoiceLine",
                   "portal.sage_oe_invoice_detail", {}, aud="api:il2", handle="api://il/2")

        rd = _StubReader(
            {
                "Customer": {cust.object_id: cust},
                "SalesOrder": {
                    so_portal.object_id: so_portal,
                    so_sage.object_id: so_sage,
                    so_multi.object_id: so_multi,
                },
                "Shipment": {
                    sh1.object_id: sh1,
                    sh2a.object_id: sh2a,
                    sh2b.object_id: sh2b,
                },
                "SalesInvoice": {
                    inv1.object_id: inv1,
                    inv2.object_id: inv2,
                    inv3.object_id: inv3,
                },
                "SalesInvoiceLine": {il2.object_id: il2},
            },
            links=[
                (so_portal.object_id, so_sage.object_id, '["so-link"]', "SalesOrder.same_record_as", "verified"),
                (inv1.object_id, cust.object_id, "[]", "SalesInvoice.billed_to", "verified"),
                (inv2.object_id, cust.object_id, "[]", "SalesInvoice.billed_to", "verified"),
                (inv3.object_id, cust.object_id, "[]", "SalesInvoice.billed_to", "verified"),
                (inv1.object_id, so_sage.object_id, '["finance"]', "SalesInvoice.bills", "verified"),
                (inv2.object_id, so_multi.object_id, "[]", "SalesInvoice.bills", "verified"),
                (inv3.object_id, so_multi.object_id, "[]", "SalesInvoice.bills", "verified"),
                (sh1.object_id, so_sage.object_id, '["ship-mark"]', "Shipment.ships", "verified"),
                (sh2a.object_id, so_multi.object_id, "[]", "Shipment.ships", "verified"),
                (sh2b.object_id, so_multi.object_id, "[]", "Shipment.ships", "verified"),
                # inv2 disambiguates sh2a via SalesInvoiceLine.of_shipment; inv3 has 2 shipments -> None
                (il2.object_id, inv2.object_id, '["line-of"]', "SalesInvoiceLine.line_of", "verified"),
                (il2.object_id, sh2a.object_id, '["of-ship"]', "SalesInvoiceLine.of_shipment", "verified"),
            ],
            id_types={"SalesOrder": ["SalesOrder.same_record_as", "SalesOrder.erp_order"]},
        )

        heads = bv._invoice_heads(rd)
        r1, r2, r3 = heads[inv1.object_id], heads[inv2.object_id], heads[inv3.object_id]
        # Canonical order_handle resolves to clustered SalesOrder rep (Portal rank 1 < Sage rank 2)
        self.assertEqual(r1.values["order_handle"], "api://portal.app_sales_order/57")
        self.assertEqual(r1.values["shipment_handle"], "api://portal.sage_oe_shipment_header/1")
        # Column-scoped ACL propagation (NOT row.reads):
        self.assertNotIn(so_sage.object_id, r1.reads)
        self.assertNotIn(sh1.object_id, r1.reads)
        self.assertIn(so_portal.object_id, r1.col_reads["order_handle"])
        self.assertIn(so_sage.object_id, r1.col_reads["order_handle"])
        self.assertIn('["finance"]', r1.col_link_marks["order_handle"])
        self.assertIn('["so-link"]', r1.col_link_marks["order_handle"])
        # shipment_handle derived through order_thing includes order, shipment, and both links' marks
        self.assertIn(sh1.object_id, r1.col_reads["shipment_handle"])
        self.assertIn(so_portal.object_id, r1.col_reads["shipment_handle"])
        self.assertIn(so_sage.object_id, r1.col_reads["shipment_handle"])
        self.assertIn('["finance"]', r1.col_link_marks["shipment_handle"])
        self.assertIn('["ship-mark"]', r1.col_link_marks["shipment_handle"])
        self.assertIn('["so-link"]', r1.col_link_marks["shipment_handle"])

        # inv2: disambiguated to sh2a via SalesInvoiceLine.of_shipment with line & link ACLs
        self.assertEqual(r2.values["order_handle"], "api://portal.sage_oe_order_header/99")
        self.assertEqual(r2.values["shipment_handle"], "api://portal.sage_oe_shipment_header/2a")
        self.assertIn(sh2a.object_id, r2.col_reads["shipment_handle"])
        self.assertIn(il2.object_id, r2.col_reads["shipment_handle"])
        self.assertIn('["line-of"]', r2.col_link_marks["shipment_handle"])
        self.assertIn('["of-ship"]', r2.col_link_marks["shipment_handle"])

        # inv3: order has 2 shipments and no line-level shipment link -> ambiguous -> None
        self.assertEqual(r3.values["order_handle"], "api://portal.sage_oe_order_header/99")
        self.assertIsNone(r3.values["shipment_handle"])

    # ------------------------------------------------------------------ Fix 2: p39
    def test_p39_sales_order_lines_canonical_item_code_and_stock_alignment(self) -> None:
        cust = _rec("Customer:portal.sage_ar_customer:1", "Customer", "portal.sage_ar_customer",
                    {"name": _cell("Acme Corp"), "erp_code": _cell("ACME1")})
        so = _rec("SalesOrder:portal.sage_oe_order_header:1", "SalesOrder", "portal.sage_oe_order_header",
                  {"order_number": _cell("OR-100"), "order_date": _cell("2026-11-20"),
                   "currency": _cell("CAD")})
        # Canonical BC/Portal product with BC item_code CG-HR-1OZ and on_hand stock
        prod_bc = _rec("Product:bc.items:1", "Product", "bc.items",
                       {"name": _cell("Hair Rinse 1oz"), "code": _cell("CG-HR-1OZ"),
                        "quantity_on_hand": _cell("250", num=Decimal("250"), unit="EA",
                                                  marks='["finance"]')},
                       handle="bc://prod/co1/items/1")
        prod_sage = _rec("Product:portal.sage_ic_item:1", "Product", "portal.sage_ic_item",
                         {"name": _cell("HAIR RINSE 1OZ"), "erp_code": _cell("CG-144-1")},
                         handle="api://sage/item/1")
        # Sage order line carrying legacy Sage code CG-144-1, linked to prod_sage (same cluster as prod_bc)
        sol_linked = _rec("SalesOrderLine:portal.sage_oe_order_detail:1", "SalesOrderLine",
                          "portal.sage_oe_order_detail",
                          {"sage_item_code": _cell("CG-144-1"),
                           "ordered_quantity": _cell("10", num=Decimal("10"), unit="EA"),
                           "unit_price": _cell("5.00", num=Decimal("5.00"), currency="CAD")})
        # Unlinked order line falls back to raw sage_item_code
        sol_unlinked = _rec("SalesOrderLine:portal.sage_oe_order_detail:2", "SalesOrderLine",
                            "portal.sage_oe_order_detail",
                            {"sage_item_code": _cell("LEGACY-ONLY"),
                             "ordered_quantity": _cell("4", num=Decimal("4"), unit="EA"),
                             "unit_price": _cell("2.00", num=Decimal("2.00"), currency="CAD")})

        rd = _StubReader(
            {
                "Customer": {cust.object_id: cust},
                "Product": {prod_bc.object_id: prod_bc, prod_sage.object_id: prod_sage},
            },
            links=[
                (prod_bc.object_id, prod_sage.object_id, "[]", "Product.same_record_as", "verified"),
            ],
            linked={
                "SalesOrder.ordered_by": {so.object_id: [(cust.object_id, "[]")]},
                "SalesOrderLine.for_item": {sol_linked.object_id: [(prod_sage.object_id, '["item-link"]')]},
            },
            id_types={"Product": ["Product.same_record_as"]},
        )
        fake_order = bv.Order(
            thing=bv.Thing([so]), status="open", reason=None, wanted=None, value=None,
            lines=[sol_linked.object_id, sol_unlinked.object_id], carrier=so,
            reads={}, link_marks=set(), basis="sage", currency="CAD",
            ordered_on=dt.date(2026, 11, 20),
        )
        # primed through the cache (ef68d14cdf: it holds (value, reads))
        rd.memo("sales_orders", lambda: {
            "orders": {so.object_id: fake_order},
            "lines": {sol_linked.object_id: sol_linked, sol_unlinked.object_id: sol_unlinked},
            "settle_days": 30,
        })

        sol_rows = {r.objects[0]: r for r in bv._sales_order_lines(rd, self.AS_OF)}
        stock_rows = list(bvs._stock(rd, self.AS_OF))
        self.assertEqual(len(stock_rows), 1)
        st = stock_rows[0]

        linked_row = sol_rows[sol_linked.object_id]
        self.assertEqual(linked_row.values["item_code"], "CG-HR-1OZ")
        self.assertEqual(linked_row.values["source_item_code"], "CG-144-1")
        self.assertEqual(linked_row.values["item_code"], st.values["item_code"])
        self.assertEqual(linked_row.values["product_handle"], st.values["product_handle"])
        self.assertEqual(st.values["product_handle"], st.handle)
        # 25d54de440: BC's on-hand is a pilot system's and not read; an item only BC states
        # has no source (not_stated), never a BC figure
        self.assertIsNone(st.values["stock_source"])
        self.assertEqual(st.values["status"], "not_stated")
        # no source states the figure, so there is no finance mark to inherit either
        self.assertIsNone(st.col_marks.get("stock_source"))
        # Door v2: linked product & link marks propagated onto sales_order_lines row
        self.assertIn('["item-link"]', linked_row.marks)
        self.assertIn(prod_bc.object_id, linked_row.reads)

        unlinked_row = sol_rows[sol_unlinked.object_id]
        self.assertEqual(unlinked_row.values["item_code"], "LEGACY-ONLY")
        self.assertEqual(unlinked_row.values["source_item_code"], "LEGACY-ONLY")
        self.assertIsNone(unlinked_row.values["product_handle"])

    # ------------------------------------------------------------------ Fix 3: h11
    def test_h11_sales_order_erp_order_clusters_fm_portal_sage_safely(self) -> None:
        cust = _rec("Customer:portal.sage_ar_customer:c1", "Customer", "portal.sage_ar_customer",
                    {"name": _cell("Client A"), "erp_code": _cell("CLI1")})
        # PO 242 scenario: Portal (gold_etl_from_fm) + FM + Sage clustered via verified + corroborated erp_order
        so_portal = _rec("SalesOrder:portal.app_sales_order:57", "SalesOrder", "portal.app_sales_order",
                         {"order_number": _cell("SO-FM-57"), "customer_po": _cell("242"),
                          "order_date": _cell("2026-01-10"), "status": _cell("SHIPPED")},
                         lineages={"gold_etl_from_fm"})
        so_fm = _rec("SalesOrder:portal.fm_order_entry:57", "SalesOrder", "portal.fm_order_entry",
                     {"customer_po": _cell("242"), "fm_status": _cell("Closed")},
                     lineages={"fm_bronze"})
        so_sage = _rec("SalesOrder:portal.sage_oe_order_header:57", "SalesOrder", "portal.sage_oe_order_header",
                       {"order_number": _cell("OR1000147779"), "customer_po": _cell("242"),
                        "order_date": _cell("2026-01-10"), "sage_complete": _cell("5"),
                        "sage_order_type": _cell("1")},
                       lineages={"sage_bronze"})
        # Staging copy (NEVER_AUTHORITY_LINEAGES) must NOT merge into authoritative cluster
        so_staging = _rec("SalesOrder:portal.app_sales_order:57s", "SalesOrder", "portal.app_sales_order",
                          {"order_number": _cell("SO-STG-57"), "customer_po": _cell("242"),
                           "status": _cell("OPEN")},
                          lineages={"gold_native_staging"})
        # Guard: two distinct Sage orders must NEVER merge even if one FM order links to both
        so_fm_ambig = _rec("SalesOrder:portal.fm_order_entry:88", "SalesOrder", "portal.fm_order_entry",
                           {"customer_po": _cell("AMBIG"), "fm_status": _cell("Open")},
                           lineages={"fm_bronze"})
        so_sage_a = _rec("SalesOrder:portal.sage_oe_order_header:88a", "SalesOrder", "portal.sage_oe_order_header",
                         {"order_number": _cell("OR-88A"), "sage_complete": _cell("1"),
                          "sage_order_type": _cell("1")}, lineages={"sage_bronze"})
        so_sage_b = _rec("SalesOrder:portal.sage_oe_order_header:88b", "SalesOrder", "portal.sage_oe_order_header",
                         {"order_number": _cell("OR-88B"), "sage_complete": _cell("1"),
                          "sage_order_type": _cell("1")}, lineages={"sage_bronze"})

        rd = _StubReader(
            {
                "Customer": {cust.object_id: cust},
                "SalesOrder": {
                    so_portal.object_id: so_portal,
                    so_fm.object_id: so_fm,
                    so_sage.object_id: so_sage,
                    so_staging.object_id: so_staging,
                    so_fm_ambig.object_id: so_fm_ambig,
                    so_sage_a.object_id: so_sage_a,
                    so_sage_b.object_id: so_sage_b,
                },
                "SalesOrderLine": {},
                "SalesInvoice": {},
                "Shipment": {},
            },
            links=[
                (so_portal.object_id, so_fm.object_id, "[]", "SalesOrder.same_record_as", "verified"),
                (so_fm.object_id, so_sage.object_id, '["erp-corrob"]', "SalesOrder.erp_order", "corroborated"),
                (so_staging.object_id, so_fm.object_id, "[]", "SalesOrder.same_record_as", "verified"),
                (so_fm_ambig.object_id, so_sage_a.object_id, "[]", "SalesOrder.erp_order", "corroborated"),
                (so_fm_ambig.object_id, so_sage_b.object_id, "[]", "SalesOrder.erp_order", "corroborated"),
            ],
            linked={
                "SalesOrder.ordered_by": {
                    oid: [(cust.object_id, "[]")] for oid in (
                        so_portal.object_id, so_fm.object_id, so_sage.object_id,
                        so_staging.object_id, so_fm_ambig.object_id,
                        so_sage_a.object_id, so_sage_b.object_id,
                    )
                },
            },
            id_types={"SalesOrder": ["SalesOrder.same_record_as", "SalesOrder.erp_order"]},
        )

        rows = list(bv._sales_orders(rd, self.AS_OF))
        # ea3df4d5eb: copies that state different numbers show every one, joined by " / "
        by_num = {n: r for r in rows if r.values.get("order_number")
                  for n in str(r.values["order_number"]).split(" / ")}
        # PO 242 authoritative copies collapsed into ONE unified row!
        unified = by_num["SO-FM-57"]
        self.assertEqual(unified.copies, 3)
        self.assertTrue(unified.values["of_record"])
        self.assertEqual(unified.values["status"], "closed")
        self.assertEqual(unified.values["status_basis"], "sage")
        self.assertEqual(unified.systems, ["filemaker", "portal", "sage"])
        self.assertEqual(unified.values["linked_systems"], "filemaker,portal,sage")
        self.assertIn("sage:OR1000147779", unified.values["linked_orders"])
        self.assertIn("filemaker", unified.values["linked_orders"])
        self.assertIn("SO-STG-57", unified.values["linked_orders"])
        # Door v2: corroborated erp_order link marks propagated to row.marks!
        self.assertIn('["erp-corrob"]', unified.marks)
        # Staging row stayed separate (NEVER_AUTHORITY_LINEAGES preserved)
        self.assertIn("SO-STG-57", by_num)
        self.assertEqual(by_num["SO-STG-57"].copies, 1)
        # Ambiguous FM order never merged the two Sage orders
        self.assertIn("OR-88A", by_num)
        self.assertIn("OR-88B", by_num)
        self.assertEqual(by_num["OR-88A"].copies, 1)
        self.assertEqual(by_num["OR-88B"].copies, 1)

    # ------------------------------------------------------------------ Fix 4: R-1531
    def test_r1531_fm_migrated_portal_po_uses_fm_po_number_and_avoids_bc_collision(self) -> None:
        sup_fm = _rec("Supplier:portal.app_supplier:1", "Supplier", "portal.app_supplier",
                      {"name": _cell("Actera"), "code": _cell("ACT")})
        sup_bc = _rec("Supplier:bc.vendors:2", "Supplier", "bc.vendors",
                      {"name": _cell("Univar"), "code": _cell("UNI")})
        # FileMaker-migrated Portal PO with synthetic PO100083 and real FM PO5148
        po_migrated = _rec(
            "PurchaseOrder:portal.app_purchase_order:83", "PurchaseOrder",
            "portal.app_purchase_order",
            {
                "po_number": _cell("PO100083", marks='["portal-num"]', lineage="gold_etl_from_fm"),
                "fm_po_number": _cell("PO5148", lineage="gold_etl_from_fm"),
                "currency": _cell("CAD"),
                "status": _cell("Complete"),
            },
            lineages={"gold_etl_from_fm"},
        )
        # Unrelated BC pilot PO whose genuine BC number is ALSO PO100083
        po_bc_pilot = _rec(
            "PurchaseOrder:bc.purchase_orders:83", "PurchaseOrder",
            "bc.purchase_orders",
            {
                "po_number": _cell("PO100083", lineage="bc_production"),
                "currency": _cell("USD"),
                "bc_status": _cell("Open"),
            },
            lineages={"bc_production"},
        )
        # Native Portal PO (not FM-migrated, no fm_po_number) keeps its own po_number
        po_native = _rec(
            "PurchaseOrder:portal.app_purchase_order:900", "PurchaseOrder",
            "portal.app_purchase_order",
            {
                "po_number": _cell("PO200900", lineage="gold_native"),
                "currency": _cell("CAD"),
                "status": _cell("Pending"),
            },
            lineages={"gold_native"},
        )
        ln_mig = _rec(
            "PurchaseOrderLine:portal.app_purchase_order_line:83a", "PurchaseOrderLine",
            "portal.app_purchase_order_line",
            {"ordered_quantity": _cell("10", num=Decimal("10")), "item_code": _cell("RM-1")},
        )

        class _FakeRead:
            need = None
            promise = None
            status = type("S", (), {"cls": "open", "reason": None})()

        p_mig = bvs.Purchase(bv.Thing([po_migrated]), _FakeRead(), "unknown", "no_requested_date",
                             None, set(), [(ln_mig.object_id, "[]")], bvs.Sources(), {},
                             carrier=po_migrated.object_id, pilot=False)
        p_bc = bvs.Purchase(bv.Thing([po_bc_pilot]), _FakeRead(), "unknown", "no_requested_date",
                            None, set(), [], bvs.Sources(), {},
                            carrier=po_bc_pilot.object_id, pilot=True)
        p_nat = bvs.Purchase(bv.Thing([po_native]), _FakeRead(), "unknown", "no_requested_date",
                             None, set(), [], bvs.Sources(), {},
                             carrier=po_native.object_id, pilot=False)

        rd = _StubReader(
            {
                "Supplier": {sup_fm.object_id: sup_fm, sup_bc.object_id: sup_bc},
                "Product": {},
                "PurchaseOrder": {
                    po_migrated.object_id: po_migrated,
                    po_bc_pilot.object_id: po_bc_pilot,
                    po_native.object_id: po_native,
                },
                "PurchaseOrderLine": {ln_mig.object_id: ln_mig},
            },
            linked={
                "PurchaseOrder.ordered_from": {
                    po_migrated.object_id: [(sup_fm.object_id, "[]")],
                    po_bc_pilot.object_id: [(sup_bc.object_id, "[]")],
                    po_native.object_id: [(sup_fm.object_id, "[]")],
                },
                "PurchaseOrderLine.for_item": {},
            },
        )
        # primed through the cache (ef68d14cdf: it holds (value, reads))
        rd.memo("purchase_orders", lambda: {
            "orders": {
                po_migrated.object_id: p_mig,
                po_bc_pilot.object_id: p_bc,
                po_native.object_id: p_nat,
            }
        })

        po_rows = {r.objects[0]: r for r in bv.VIEWS["purchase_orders"].build(rd, self.AS_OF)}
        mig_row = po_rows[po_migrated.object_id]
        bc_row = po_rows[po_bc_pilot.object_id]
        nat_row = po_rows[po_native.object_id]

        # Zero collision: migrated Portal PO uses fm_po_number PO5148; BC keeps PO100083
        self.assertEqual(mig_row.values["po_number"], "PO5148")
        self.assertEqual(mig_row.values["portal_po_number"], "PO100083")
        self.assertEqual(mig_row.values["supplier_po_number"], "PO5148")
        self.assertEqual(mig_row.col_marks.get("portal_po_number"), '["portal-num"]')

        self.assertEqual(bc_row.values["po_number"], "PO100083")
        self.assertIsNone(bc_row.values["portal_po_number"])

        # a native Portal order: its own number, and the Portal's statement of it beside it
        # (each system's number side by side since c3f67fdddf, 12-10)
        self.assertEqual(nat_row.values["po_number"], "PO200900")
        self.assertEqual(nat_row.values["portal_po_number"], "PO200900")

        # purchase_order_lines inherits both canonical po_number and portal_po_number
        line_rows = list(bv.VIEWS["purchase_order_lines"].build(rd, self.AS_OF))
        self.assertEqual(len(line_rows), 1)
        self.assertEqual(line_rows[0].values["po_number"], "PO5148")
        self.assertEqual(line_rows[0].values["portal_po_number"], "PO100083")
        self.assertEqual(line_rows[0].col_marks.get("portal_po_number"), '["portal-num"]')

    def test_catalog_and_view_versions_document_new_canonical_columns(self) -> None:
        self.assertGreaterEqual(bv.VIEWS["sales_invoices"].version, 3)
        self.assertGreaterEqual(bv.VIEWS["sales_orders"].version, 4)
        self.assertGreaterEqual(bv.VIEWS["sales_order_lines"].version, 4)
        self.assertGreaterEqual(bv.VIEWS["stock"].version, 3)
        self.assertGreaterEqual(bv.VIEWS["purchase_orders"].version, 8)
        self.assertGreaterEqual(bv.VIEWS["purchase_order_lines"].version, 8)

        d = sql_cat._dictionary()
        self.assertIn("order_handle", d["sales_invoices"]["columns"])
        self.assertIn("shipment_handle", d["sales_invoices"]["columns"])
        self.assertIn("source_item_code", d["sales_order_lines"]["columns"])
        self.assertIn("product_handle", d["stock"]["columns"])
        self.assertIn("stock_source", d["stock"]["columns"])
        self.assertIn("portal_po_number", d["purchase_orders"]["columns"])
        self.assertIn("portal_po_number", d["purchase_order_lines"]["columns"])

    def test_neon_review_fixes_p1_and_nits(self) -> None:
        # P1 #1: multi-shipment direct or line-level links return NULL (never fall through to order)
        cust = _rec("Customer:portal.sage_ar_customer:c1", "Customer", "portal.sage_ar_customer",
                    {"name": _cell("Acme"), "erp_code": _cell("ACME")})
        so_one = _rec("SalesOrder:portal.sage_oe_order_header:1", "SalesOrder",
                      "portal.sage_oe_order_header", {"order_number": _cell("OR-1")},
                      handle="api://so/1")
        sh_a = _rec("Shipment:portal.sage_oe_shipment_header:a", "Shipment",
                    "portal.sage_oe_shipment_header", {}, handle="api://sh/a")
        sh_b = _rec("Shipment:portal.sage_oe_shipment_header:b", "Shipment",
                    "portal.sage_oe_shipment_header", {}, handle="api://sh/b")
        inv_direct2 = _rec("SalesInvoice:portal.sage_oe_invoice_header:d2", "SalesInvoice",
                           "portal.sage_oe_invoice_header", {"invoice_number": _cell("IN-D2")},
                           handle="api://inv/d2")
        inv_lines2 = _rec("SalesInvoice:portal.sage_oe_invoice_header:l2", "SalesInvoice",
                          "portal.sage_oe_invoice_header", {"invoice_number": _cell("IN-L2")},
                          handle="api://inv/l2")
        il_a = _rec("SalesInvoiceLine:portal.sage_oe_invoice_detail:a", "SalesInvoiceLine",
                    "portal.sage_oe_invoice_detail", {}, handle="api://il/a")
        il_b = _rec("SalesInvoiceLine:portal.sage_oe_invoice_detail:b", "SalesInvoiceLine",
                    "portal.sage_oe_invoice_detail", {}, handle="api://il/b")
        rd_inv = _StubReader(
            {
                "Customer": {cust.object_id: cust},
                "SalesOrder": {so_one.object_id: so_one},
                "Shipment": {sh_a.object_id: sh_a, sh_b.object_id: sh_b},
                "SalesInvoice": {inv_direct2.object_id: inv_direct2, inv_lines2.object_id: inv_lines2},
                "SalesInvoiceLine": {il_a.object_id: il_a, il_b.object_id: il_b},
            },
            links=[
                (inv_direct2.object_id, cust.object_id, "[]", "SalesInvoice.billed_to", "verified"),
                (inv_lines2.object_id, cust.object_id, "[]", "SalesInvoice.billed_to", "verified"),
                (inv_direct2.object_id, so_one.object_id, "[]", "SalesInvoice.bills", "verified"),
                (inv_lines2.object_id, so_one.object_id, "[]", "SalesInvoice.bills", "verified"),
                # Order has exactly ONE shipment (sh_a), yet both invoices hit TWO shipments directly/via lines
                (sh_a.object_id, so_one.object_id, "[]", "Shipment.ships", "verified"),
                (inv_direct2.object_id, sh_a.object_id, "[]", "SalesInvoice.for_shipment", "verified"),
                (inv_direct2.object_id, sh_b.object_id, "[]", "SalesInvoice.for_shipment", "verified"),
                (il_a.object_id, inv_lines2.object_id, "[]", "SalesInvoiceLine.line_of", "verified"),
                (il_b.object_id, inv_lines2.object_id, "[]", "SalesInvoiceLine.line_of", "verified"),
                (il_a.object_id, sh_a.object_id, "[]", "SalesInvoiceLine.of_shipment", "verified"),
                (il_b.object_id, sh_b.object_id, "[]", "SalesInvoiceLine.of_shipment", "verified"),
            ],
        )
        heads = bv._invoice_heads(rd_inv)
        self.assertIsNone(heads[inv_direct2.object_id].values["shipment_handle"])
        self.assertIsNone(heads[inv_lines2.object_id].values["shipment_handle"])

        # P1 #2 + Nit #2: cell marks on mcell/pcell forwarded to linked_orders, AND cluster-level
        # multi-target ambiguity skips corroborated erp_order cleanly
        so_p = _rec("SalesOrder:portal.app_sales_order:10", "SalesOrder", "portal.app_sales_order",
                    {"order_number": _cell("SO-10"), "status": _cell("SHIPPED")},
                    lineages={"gold_etl_from_fm"})
        so_s = _rec("SalesOrder:portal.sage_oe_order_header:10", "SalesOrder",
                    "portal.sage_oe_order_header",
                    {"order_number": _cell("OR-10", marks='["mcell-mark"]'),
                     "sage_complete": _cell("5"), "sage_order_type": _cell("1")},
                    lineages={"sage_bronze"})
        so_stg = _rec("SalesOrder:portal.app_sales_order:10s", "SalesOrder", "portal.app_sales_order",
                      {"order_number": _cell("SO-STG-10", marks='["pcell-mark"]'),
                       "status": _cell("OPEN")},
                      lineages={"gold_native_staging"})
        # Two FM records already in one verified cluster pointing to two different Sage orders
        fm_c1 = _rec("SalesOrder:portal.fm_order_entry:c1", "SalesOrder", "portal.fm_order_entry",
                     {"fm_status": _cell("Open")}, lineages={"fm_bronze"})
        fm_c2 = _rec("SalesOrder:portal.fm_order_entry:c2", "SalesOrder", "portal.fm_order_entry",
                     {"fm_status": _cell("Open")}, lineages={"fm_bronze"})
        sg_x = _rec("SalesOrder:portal.sage_oe_order_header:x", "SalesOrder",
                    "portal.sage_oe_order_header",
                    {"order_number": _cell("OR-X"), "sage_complete": _cell("1"),
                     "sage_order_type": _cell("1")}, lineages={"sage_bronze"})
        sg_y = _rec("SalesOrder:portal.sage_oe_order_header:y", "SalesOrder",
                    "portal.sage_oe_order_header",
                    {"order_number": _cell("OR-Y"), "sage_complete": _cell("1"),
                     "sage_order_type": _cell("1")}, lineages={"sage_bronze"})
        rd_so = _StubReader(
            {
                "Customer": {cust.object_id: cust},
                "SalesOrder": {
                    so_p.object_id: so_p, so_s.object_id: so_s, so_stg.object_id: so_stg,
                    fm_c1.object_id: fm_c1, fm_c2.object_id: fm_c2,
                    sg_x.object_id: sg_x, sg_y.object_id: sg_y,
                },
                "SalesOrderLine": {}, "SalesInvoice": {}, "Shipment": {},
            },
            links=[
                (so_p.object_id, so_s.object_id, "[]", "SalesOrder.same_record_as", "verified"),
                (so_stg.object_id, so_s.object_id, "[]", "SalesOrder.same_record_as", "verified"),
                (fm_c1.object_id, fm_c2.object_id, "[]", "SalesOrder.same_record_as", "verified"),
                (fm_c1.object_id, sg_x.object_id, "[]", "SalesOrder.erp_order", "corroborated"),
                (fm_c2.object_id, sg_y.object_id, "[]", "SalesOrder.erp_order", "corroborated"),
            ],
            linked={"SalesOrder.ordered_by": {}},
            id_types={"SalesOrder": ["SalesOrder.same_record_as", "SalesOrder.erp_order"]},
        )
        so_rows = {n: r for r in bv._sales_orders(rd_so, self.AS_OF)
                   if r.values.get("order_number")
                   for n in str(r.values["order_number"]).split(" / ")}   # ea3df4d5eb: copies joined
        self.assertIn('["mcell-mark"]', so_rows["SO-10"].col_link_marks["linked_orders"])
        self.assertIn('["pcell-mark"]', so_rows["SO-10"].col_link_marks["linked_orders"])
        # Cluster-level ambiguity: neither OR-X nor OR-Y absorbed the [fm_c1, fm_c2] cluster
        self.assertEqual(so_rows["OR-X"].copies, 1)
        self.assertEqual(so_rows["OR-Y"].copies, 1)

        # Nit #1: FM-migrated Portal PO where po_number == fm_po_number: the canonical number is
        # FileMaker's, and the Portal's own statement stays beside it in portal_po_number (each
        # system's statement side by side since c3f67fdddf, 12-10; no longer blanked when equal)
        po_same = _rec(
            "PurchaseOrder:portal.app_purchase_order:555", "PurchaseOrder",
            "portal.app_purchase_order",
            {"po_number": _cell("PO5555", lineage="gold_etl_from_fm"),
             "fm_po_number": _cell("PO5555", lineage="gold_etl_from_fm"),
             "currency": _cell("CAD"), "status": _cell("Complete")},
            lineages={"gold_etl_from_fm"},
        )
        fake_read = type("R", (), {
            "need": None, "promise": None,
            "status": type("S", (), {"cls": "closed", "reason": None, "code": None})(),
        })()
        p_same = bvs.Purchase(bv.Thing([po_same]), fake_read, "neither", None,
                              None, set(), [], bvs.Sources(), {},
                              carrier=po_same.object_id, pilot=False)
        row_same = bvs._po_row(p_same, {}, {}, self.AS_OF, {}, bv.Counter())
        self.assertEqual(row_same.values["po_number"], "PO5555")
        self.assertEqual(row_same.values["portal_po_number"], "PO5555")


class Wave27CPostgresDoorV2Tests(unittest.TestCase):
    """End-to-end Postgres build verifying joins, indexes, people exclusion, and Door v2
    ``assert_classes_cover_inputs`` across every Wave 27C view."""

    AS_OF = dt.date(2026, 12, 4)

    @classmethod
    def setUpClass(cls) -> None:
        from operating.tests import pg_store_mode
        import psycopg
        from operating.pg.migrate import MIGRATIONS_DIR

        cls._no_floor = mock.patch.dict(os.environ, {"PLX_BIZ_MIN_FREE_GB": "0"})
        cls._no_floor.start()
        cls.addClassCleanup(cls._no_floor.stop)

        domain = json.loads(json.dumps(tbv.DOMAIN))
        # Add SalesOrder.erp_order, SalesInvoiceLine.of_shipment, and PurchaseOrder.fm_po_number
        for ot_spec in domain["object_types"]:
            if ot_spec["id"] == "SalesOrder":
                ot_spec["bindings"].append({
                    "id": "portal.fm_order_entry",
                    "relation": "portal.fm_order_entry",
                    "source": "portal_api",
                })
                ot_spec["properties"].append({"name": "fm_status", "type": "text"})
            elif ot_spec["id"] == "PurchaseOrder":
                ot_spec["properties"].append({"name": "fm_po_number", "type": "text"})
            elif ot_spec["id"] == "Product":
                ot_spec["bindings"].append({
                    "id": "bc.items", "relation": "bc.items", "source": "bc",
                })
        domain["link_types"].append({
            **ev._link("SalesOrder.erp_order", "SalesOrder", "SalesOrder", "same_record"),
            "name": "erp_order", "cardinality": "N:1",
        })
        domain["link_types"].append({
            **ev._link("SalesInvoiceLine.of_shipment", "SalesInvoiceLine", "Shipment"),
            "name": "of_shipment", "cardinality": "N:1",
        })
        cls.schema = ot.SchemaView.from_documents([domain])

        s = tab.Store()
        cust = tbv.cust(s, "portal.sage_ar_customer", "c1", "Botanical Co", "BOT01", "CAD")

        # 1. PO 242 clustered across Portal (gold_etl_from_fm) + FM + Sage via SalesOrder.erp_order
        so_p = tbv.so(s, "portal.app_sales_order", "57", "SO-FM-57", cust,
                      status="SHIPPED", po="242")
        so_fm = tbv.obj(s, "SalesOrder", "portal.fm_order_entry", "57",
                        {"customer_po": "242", "fm_status": "Closed"})
        so_s = tbv.so(s, "portal.sage_oe_order_header", "57", "OR1000147779", cust,
                      sage="5", order_type="1", po="242")
        s.link("tw-57-pf", "SalesOrder.same_record_as", so_p, so_fm, "verified")
        s.link("tw-57-fs", "SalesOrder.erp_order", so_fm, so_s, "corroborated")

        # Finance-marked SalesOrder + Shipment linked to an invoice (for OPS ACL masking check)
        so_fin = tbv.so(s, "portal.sage_oe_order_header", "fin", "OR-FIN", cust,
                        sage="5", order_type="1", markings='["finance"]')
        sh_fin = tbv.obj(s, "Shipment", "portal.app_shipment", "shfin",
                         {"shipment_number": "SH-FIN"}, markings='["finance"]')
        s.link("sh-fin-o", "Shipment.ships", sh_fin, so_fin, "verified")

        # Excluded-person SalesOrder (people_excluded_objects -> order_handle & shipment_handle NULL)
        cls.excl_so = tbv.so(s, "portal.sage_oe_order_header", "excl", "OR-EXCL", cust,
                             sage="5", order_type="1")
        sh_excl = tbv.obj(s, "Shipment", "portal.app_shipment", "shexcl",
                          {"shipment_number": "SH-EXCL"})
        s.link("sh-excl-o", "Shipment.ships", sh_excl, cls.excl_so, "verified")

        # Normal shipment + invoices
        sh_57 = tbv.obj(s, "Shipment", "portal.app_shipment", "sh57",
                        {"shipment_number": "SH-57"})
        s.link("sh-57-o", "Shipment.ships", sh_57, so_s, "verified")

        tbv.sinv(s, "inv57", "IN-57", "2026-11-10", "113.00", "CAD", cust,
                 sub="100.00", order=so_s)
        tbv.sinv(s, "invfin", "IN-FIN-ORD", "2026-11-11", "226.00", "CAD", cust,
                 sub="200.00", order=so_fin)
        tbv.sinv(s, "invexcl", "IN-EXCL-ORD", "2026-11-12", "339.00", "CAD", cust,
                 sub="300.00", order=cls.excl_so)

        # 2. Product (BC code CG-HR-1OZ, Sage erp_code CG-144-1) + Stock + Sage order line
        prod_bc = "Product:bc.items:hr1"
        s.obj(prod_bc, f"bc:{ev.CO}/items", ev.make_handle(
            ev.BC_KIND, ("production", ev.CO, "items", "hr1"), "00000000000000c1", 1),
            "bc_production")
        s.val(prod_bc, "name", "text", "Hair Rinse 1oz")
        s.val(prod_bc, "code", "text", "CG-HR-1OZ")
        s.val(prod_bc, "quantity_on_hand", "text", "120")
        s.conn.execute("UPDATE object_values SET unit = 'EA' WHERE object_id = ? AND "
                       "property = 'quantity_on_hand'", (prod_bc,))
        prod_sg = tbv.obj(s, "Product", "portal.sage_ic_item", "hr1",
                          {"name": "HAIR RINSE 1OZ", "erp_code": "CG-144-1"})
        s.link("tw-hr1", "Product.same_record_as", prod_bc, prod_sg, "verified")

        sol1 = tbv.line(s, "l57", so_s, "5", "20.00", desc="Hair Rinse")
        s.val(sol1, "sage_item_code", "text", "CG-144-1")
        s.link("sol1-item", "SalesOrderLine.for_item", sol1, prod_sg, "verified")

        # 3. PO collision pair: FM-migrated Portal PO100083 (fm_po_number PO5148) vs BC pilot PO100083
        sup = tbv.obj(s, "Supplier", "portal.app_supplier", "s1", {"name": "Actera", "code": "ACT"})
        po_mig = tbv.purchase(s, "p83", "PO100083", sup, "2026-12-20", [("10", "0")], status="Pending")
        s.val(po_mig, "fm_po_number", "text", "PO5148")
        po_bc = "PurchaseOrder:bc.purchase_orders:bc83"
        s.obj(po_bc, f"bc:{ev.CO}/purchaseOrders", ev.make_handle(
            ev.BC_KIND, ("production", ev.CO, "purchaseOrders", "bc83"), "00000000000000d1", 1),
            "bc_production")
        s.val(po_bc, "po_number", "text", "PO100083")
        s.val(po_bc, "bc_status", "text", "Open")
        s.val(po_bc, "bc_fully_received", "text", "false")
        s.val(po_bc, "currency", "text", "CAD")
        s.link("of-bc83", "PurchaseOrder.ordered_from", po_bc, sup, "verified")
        ln_bc = tbv.obj(s, "PurchaseOrderLine", "bc.purchase_order_lines", "bc83-0",
                        {"ordered_quantity": "2", "received_quantity": "0", "item_code": "RM-BC"})
        s.link("bpl-bc83-0", "PurchaseOrderLine.line_of", ln_bc, po_bc, "verified")

        s.conn.commit()
        cls.store = s
        cls.dsn = pg_store_mode._load("", cls.store.conn)

        with psycopg.connect(cls.dsn, autocommit=True) as c:
            for mig in ("0038_own_issued_documents.sql",
                        "0040_people_excluded_objects.sql",
                        "0041_business_views.sql"):
                c.execute((MIGRATIONS_DIR / mig).read_text())
            c.execute("INSERT INTO ontology.people_excluded_objects VALUES (%s, %s, 'own_unit')",
                      (tbv._api("portal.sage_oe_order_header", "excl"), cls.excl_so))
            c.execute("INSERT INTO ontology.people_excluded_state (exclusion, built_at, objects, "
                      "handles, covered_ver) VALUES ('fixture', 'now', 1, 1, "
                      "(SELECT COALESCE(MAX(ver), 0) FROM ontology.object_versions))")

        cls.views_built = [
            "customers", "suppliers", "products", "stock",
            "sales_orders", "sales_order_lines", "shipments", "sales_invoices",
            "purchase_orders", "purchase_order_lines",
        ]
        bv.build(cls.dsn, cls.views_built, schema=cls.schema, as_of=cls.AS_OF)

    def test_door_v2_classes_cover_inputs_and_indexes_and_joins(self) -> None:
        import psycopg
        with psycopg.connect(self.dsn) as c:
            # 1. Door v2 ACL coverage invariant on every built view
            helper = tbv.BusinessViews()
            for vname in self.views_built:
                helper.assert_classes_cover_inputs(c, vname)

            # 2. Indexes on new handle & number columns exist
            idx_defs = {
                t: [d for (d,) in c.execute(
                    "SELECT indexdef FROM pg_indexes WHERE schemaname = 'biz' AND tablename = %s",
                    (t,))]
                for t in ("sales_invoices", "sales_order_lines", "stock",
                          "purchase_orders", "purchase_order_lines")
            }
            self.assertTrue(any("(order_handle)" in d for d in idx_defs["sales_invoices"]))
            self.assertTrue(any("(shipment_handle)" in d for d in idx_defs["sales_invoices"]))
            self.assertTrue(any("(product_handle)" in d for d in idx_defs["stock"]))
            self.assertTrue(any("source_item_code" in d for d in idx_defs["sales_order_lines"]))
            self.assertTrue(any("portal_po_number" in d for d in idx_defs["purchase_orders"]))
            self.assertTrue(any("portal_po_number" in d for d in idx_defs["purchase_order_lines"]))

            # 3. p35 + h11: sales_invoices joins directly to clustered sales_orders & shipments!
            joined = c.execute(
                "SELECT i.invoice_number, o.order_number, o.source_systems, s.shipment_number "
                "FROM biz.sales_invoices i "
                "JOIN biz.sales_orders o ON o.handle = i.order_handle "
                "JOIN biz.shipments s ON s.handle = i.shipment_handle "
                "WHERE i.invoice_number = 'IN-57'"
            ).fetchall()
            # the order's copies state different numbers: none picked (every one shown), the
            # join still holds
            self.assertEqual(joined, [("IN-57", "SO-FM-57 / OR1000147779",
                                       "filemaker,portal,sage", "SH-57")])

            # 4. People exclusion: excluded SalesOrder empties order_handle & shipment_handle!
            excl_row = c.execute(
                "SELECT order_handle, shipment_handle FROM biz.sales_invoices "
                "WHERE invoice_number = 'IN-EXCL-ORD'"
            ).fetchone()
            self.assertEqual(excl_row, (None, None))

            # 5. p39: sales_order_lines joins stock on BOTH canonical item_code AND product_handle!
            sol_stock = c.execute(
                "SELECT l.item_code, l.source_item_code, s.on_hand, s.stock_source "
                "FROM biz.sales_order_lines l "
                "JOIN biz.stock s ON s.item_code = l.item_code AND s.product_handle = l.product_handle"
            ).fetchall()
            self.assertEqual(sol_stock, [("CG-HR-1OZ", "CG-144-1", None, None)])   # 25d54de440: BC's figure is not read

            # 6. R-1531: PO100083 collision eliminated
            pos = {
                po_num: (portal_num, pilot)
                for po_num, portal_num, pilot in c.execute(
                    "SELECT po_number, portal_po_number, pilot FROM biz.purchase_orders"
                ).fetchall()
            }
            self.assertEqual(pos["PO5148"], ("PO100083", False))
            self.assertEqual(pos["PO100083"], (None, True))

            # 7. Restricted reader (OPS) cannot read finance-marked order_handle / shipment_handle
            # while still seeing the invoice row itself
            from operating.pg.sqlite_compat import PgCompatConnection
            from operating.pg.ontology_reader import PgStoreReader
            conn = PgCompatConnection(self.dsn, link_guard=True)
            self.addCleanup(conn.close)
            base = ot.OntologyTools(
                PgStoreReader(conn, ot.StoreReader(self.store.conn)),
                tab.POLICY, item_gate=lambda a, h: True, schema=self.schema,
                grammar=None, contracts=ev.CONTRACTS, clock=lambda: ev.NOW,
            )
            tool = tb.BusinessTool(base)
            # OPS sees IN-FIN-ORD when not requesting order_handle/shipment_handle
            seen_plain = tool.call("plx.business", {
                "view": "sales_invoices",
                "where": [{"field": "invoice_number", "op": "=", "value": "IN-FIN-ORD"}],
                "select": ["invoice_number", "total"],
            }, tab.OPS)
            self.assertEqual(len(seen_plain["rows"]), 1)
            # When OPS requests order_handle or shipment_handle, the finance-marked linked row is withheld
            seen_with_oh = tool.call("plx.business", {
                "view": "sales_invoices",
                "where": [{"field": "invoice_number", "op": "=", "value": "IN-FIN-ORD"}],
                "select": ["invoice_number", "order_handle"],
            }, tab.OPS)
            self.assertEqual(seen_with_oh["rows"], [])
            seen_with_sh = tool.call("plx.business", {
                "view": "sales_invoices",
                "where": [{"field": "invoice_number", "op": "=", "value": "IN-FIN-ORD"}],
                "select": ["invoice_number", "shipment_handle"],
            }, tab.OPS)
            self.assertEqual(seen_with_sh["rows"], [])


if __name__ == "__main__":
    unittest.main()
