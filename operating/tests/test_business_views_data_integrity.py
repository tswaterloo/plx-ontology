"""Targeted unit tests for business-view data integrity fixes (Track 1 audit):
- ``to_date`` rejects implausible years (< 1900 or > 2100) such as OCR year 0023
- ``customer_balances`` & ``receivable_documents`` read Sage ``idordernbr`` (fallback ``idorder``)
- ``sales_order_lines.uom`` falls back to ``ordered_quantity.unit``
- ``assembly_orders`` resolves ``product``/``item_code``/``product_handle`` via ``portal.fm_assembly_order``
  (and same-name canonical Portal product fallback) when ``fm-mo-*`` links to unmerged ``fm-fp-*``
- ``purchase_orders`` falls back to linked ``Supplier.code`` for ``vendor_number`` and reads BC
  ``bc_amount_excluding_tax`` for ``lines_total``
- ``purchase_order_lines`` resolves ``item_code`` via ``PurchaseOrderLine.for_item``, ``uom`` via
  ``ordered_quantity.unit``, ``unit_price`` via ``bc_direct_unit_cost``/``fm_item_cost``, and
  ``line_total`` via ``bc_amount_excluding_tax``.
"""
from __future__ import annotations

import datetime as dt
import unittest
from decimal import Decimal
from typing import Any

from operating.pg import business_views as bv


class _FakeReader:
    """Minimal in-memory Reader double for direct view-function testing."""

    def __init__(self, records_by_type: dict[str, dict[str, bv.Rec]],
                 links_by_type: dict[str, dict[str, list[tuple[str, str]]]],
                 clusters_by_type: dict[str, list[bv.Thing]] | None = None) -> None:
        self._records = records_by_type
        self._links = links_by_type
        self._clusters = clusters_by_type or {}
        self._memos: dict[str, Any] = {}

    def memo(self, key: str, fn: Any) -> Any:
        if key not in self._memos:
            self._memos[key] = fn()
        return self._memos[key]

    def records(self, object_type: str, props: Any = None) -> dict[str, bv.Rec]:
        return dict(self._records.get(object_type, {}))

    def clusters(self, object_type: str, recs: dict[str, bv.Rec]) -> list[bv.Thing]:
        if object_type in self._clusters:
            return list(self._clusters[object_type])
        return [bv.Thing([r]) for r in recs.values()]

    def linked(self, link_type: str, ends: Any, targets: Any, tiers: Any = None
               ) -> dict[str, list[tuple[str, str]]]:
        raw = self._links.get(link_type, {})
        return {k: [(t, m) for t, m in v if t in targets]
                for k, v in raw.items() if k in ends}

    def identity_types(self, object_type: str) -> list[str]:
        return []

    def link_rows(self, link_types: Any, tiers: Any = None) -> list[Any]:
        return []


def _rec(oid: str, otype: str, binding: str, cells: dict[str, bv.Cell],
         aud: str = "api:public.test") -> bv.Rec:
    r = bv.Rec(oid, otype, binding, aud)
    r.handles[f"test://{oid}"] = "[]"
    for prop, cell in cells.items():
        r.cells[prop] = [cell]
    return r


def _cell(value: Any, *, prop: str = "x", num: Any = None, currency: str | None = None,
          unit: str | None = None, handle: str = "test://h") -> bv.Cell:
    return bv.Cell(
        value=value, num=num, currency=currency, field_path=prop,
        rank=1, marks="[]", handle=handle, unit=unit, tax_basis=None, lineage="test")


class BusinessViewsDataIntegrityTest(unittest.TestCase):
    AS_OF = dt.date(2026, 11, 28)

    def test_to_date_rejects_bogus_years(self) -> None:
        self.assertIsNone(bv.to_date("0023-01-13"))
        self.assertIsNone(bv.to_date("1023-10-12"))
        self.assertIsNone(bv.to_date("2820-03-15"))
        self.assertEqual(bv.to_date("2026-11-25"), dt.date(2026, 11, 25))
        self.assertEqual(bv.to_date("20261125"), dt.date(2026, 11, 25))
        self.assertEqual(bv.to_date("2026-11-25T23:00:00Z"), dt.date(2026, 11, 25))

    def test_ar_views_read_idordernbr_and_fallback_idorder(self) -> None:
        cust = _rec("Customer:portal.sage_ar_customer:1", "Customer",
                    "portal.sage_ar_customer",
                    {"name": _cell("Acme Corp"), "erp_code": _cell("ACME1")})
        ar1 = _rec("RelSageArOpenDocument:gen.sage.ar_open_document:1", "RelSageArOpenDocument",
                   "gen.sage.ar_open_document", {
                       "idinvc": _cell("INV-100"),
                       "idcust": _cell("ACME1"),
                       "trxtypetxt": _cell("1"),
                       "dateinvc": _cell("20261101"),
                       "datedue": _cell("20261201"),
                       "amtduetc": _cell("100.00", num=Decimal("100.00")),
                       "amtinvctc": _cell("100.00", num=Decimal("100.00")),
                       "codecurn": _cell("CAD"),
                       "swpaid": _cell("0"),
                       "idordernbr": _cell("OR1000999"),
                       "idcustpo": _cell("CPO-9"),
                   })
        ar2 = _rec("RelSageArOpenDocument:gen.sage.ar_open_document:2", "RelSageArOpenDocument",
                   "gen.sage.ar_open_document", {
                       "idinvc": _cell("INV-101"),
                       "idcust": _cell("ACME1"),
                       "trxtypetxt": _cell("1"),
                       "dateinvc": _cell("20261001"),
                       "datedue": _cell("20261031"),
                       "datepaid": _cell("20261015"),
                       "amtduetc": _cell("0.00", num=Decimal("0.00")),
                       "amtinvctc": _cell("50.00", num=Decimal("50.00")),
                       "codecurn": _cell("CAD"),
                       "swpaid": _cell("1"),
                       "idorder": _cell("OR-LEGACY"),
                   })
        rd = _FakeReader(
            {"Customer": {cust.object_id: cust},
             "RelSageArOpenDocument": {ar1.object_id: ar1, ar2.object_id: ar2}},
            {"RelSageArOpenDocument.customer": {
                ar1.object_id: [(cust.object_id, "[]")],
                ar2.object_id: [(cust.object_id, "[]")],
            }},
        )
        from operating.pg import business_views_ar as bva
        bal_rows = list(bv._customer_balances(rd, self.AS_OF))
        self.assertEqual(len(bal_rows), 1)
        self.assertEqual(bal_rows[0].values["order_number"], "OR1000999")

        doc_rows = {r.values["document_number"]: r
                    for r in bva._receivable_documents(rd, self.AS_OF)}
        self.assertEqual(doc_rows["INV-100"].values["order_number"], "OR1000999")
        self.assertEqual(doc_rows["INV-101"].values["order_number"], "OR-LEGACY")

    def test_assembly_orders_resolves_product_with_unmerged_fm_fp_duplicate(self) -> None:
        # Canonical Product cluster (merged app_product + fm_finished_product)
        p_canon = _rec("Product:portal.app_product:{\"id\":\"cmnj1\"}", "Product",
                       "portal.app_product",
                       {"name": _cell("Crown Mint Rinse"), "code": _cell("CG-104")})
        p_fm = _rec("Product:portal.fm_finished_product:{\"id\":626}", "Product",
                    "portal.fm_finished_product",
                    {"name": _cell("Crown Mint Rinse"), "code": _cell("CG-104")})
        # Unmerged Portal FM-migration duplicate with -626 code suffix
        p_dup = _rec("Product:portal.app_product:{\"id\":\"fm-fp-626\"}", "Product",
                     "portal.app_product",
                     {"name": _cell("Crown Mint Rinse"), "code": _cell("CG-104-626")})

        ao_app = _rec("AssemblyOrder:portal.app_manufacturing_order:{\"id\":\"cmo1\"}",
                      "AssemblyOrder", "portal.app_manufacturing_order",
                      {"code": _cell("AO-24131A"), "status": _cell("Realized")})
        ao_fm_mo = _rec("AssemblyOrder:portal.app_manufacturing_order:{\"id\":\"fm-mo-7\"}",
                        "AssemblyOrder", "portal.app_manufacturing_order",
                        {"code": _cell("AO-24131A"), "status": _cell("Realized")})
        ao_fm = _rec("AssemblyOrder:portal.fm_assembly_order:{\"id\":7}",
                     "AssemblyOrder", "portal.fm_assembly_order",
                     {"ao_code": _cell("AO-24131A"), "status": _cell("Realized")})

        rd = _FakeReader(
            {
                "Product": {p_canon.object_id: p_canon, p_fm.object_id: p_fm, p_dup.object_id: p_dup},
                "AssemblyOrder": {ao_app.object_id: ao_app, ao_fm_mo.object_id: ao_fm_mo,
                                  ao_fm.object_id: ao_fm},
                "Batch": {},
            },
            {
                "AssemblyOrder.makes": {
                    ao_app.object_id: [(p_canon.object_id, "[]")],
                    ao_fm_mo.object_id: [(p_dup.object_id, "[]")],
                    ao_fm.object_id: [(p_fm.object_id, "[]")],
                },
            },
            clusters_by_type={
                "Product": [bv.Thing([p_canon, p_fm]), bv.Thing([p_dup])],
                "AssemblyOrder": [bv.Thing([ao_app, ao_fm_mo, ao_fm])],
            },
        )
        rows = list(bv.VIEWS["assembly_orders"].build(rd, self.AS_OF))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].values["product"], "Crown Mint Rinse")
        self.assertEqual(rows[0].values["item_code"], "CG-104")
        self.assertIsNotNone(rows[0].values["product_handle"])

    def test_po_vendor_number_and_po_lines_bc_and_for_item_fallbacks(self) -> None:
        from operating.pg import business_views_supply as bvs
        sup = _rec("Supplier:portal.app_supplier:1", "Supplier", "portal.app_supplier",
                   {"name": _cell("ChemCo"), "code": _cell("V-CHEM")})
        prod = _rec("Product:portal.app_product:1", "Product", "portal.app_product",
                    {"name": _cell("Glycerin"), "code": _cell("RM-GLY")})
        po_portal = _rec("PurchaseOrder:portal.app_purchase_order:1", "PurchaseOrder",
                         "portal.app_purchase_order", {
                             "po_number": _cell("PO-PORTAL-1"),
                             "currency": _cell("USD"),
                             "status": _cell("Complete"),
                         })
        po_bc = _rec("PurchaseOrder:bc.purchase_orders:2", "PurchaseOrder",
                     "bc.purchase_orders", {
                         "po_number": _cell("PO-BC-2"),
                         "currency": _cell("CAD"),
                         "bc_status": _cell("Open"),
                     })
        ln_portal = _rec("PurchaseOrderLine:portal.app_purchase_order_line:1",
                         "PurchaseOrderLine", "portal.app_purchase_order_line", {
                             "ordered_quantity": _cell("10", num=Decimal("10"), unit="KG"),
                             "unit_price": _cell("5.00", num=Decimal("5.00")),
                             "line_total": _cell("50.00", num=Decimal("50.00")),
                         })
        ln_bc = _rec("PurchaseOrderLine:bc.purchase_order_lines:2",
                     "PurchaseOrderLine", "bc.purchase_order_lines", {
                         "ordered_quantity": _cell("20", num=Decimal("20"), unit="ea"),
                         "bc_direct_unit_cost": _cell("3.50", num=Decimal("3.50"), currency="CAD"),
                         "bc_amount_excluding_tax": _cell("70.00", num=Decimal("70.00"), currency="CAD"),
                     })
        ln_fm = _rec("PurchaseOrderLine:portal.fm_generated_purchase_order_item:3",
                     "PurchaseOrderLine", "portal.fm_generated_purchase_order_item", {
                         "ordered_quantity": _cell("5", num=Decimal("5")),
                         "fm_item_cost": _cell("12.00", num=Decimal("12.00")),
                     })

        class _FakeRead:
            need = None
            promise = None
            status = type("S", (), {"cls": "open", "reason": None})()

        p1 = bvs.Purchase(bv.Thing([po_portal]), _FakeRead(), "unknown", "no_requested_date",
                          None, set(), [(ln_portal.object_id, "[]"), (ln_fm.object_id, "[]")],
                          bvs.Sources(), {})
        p2 = bvs.Purchase(bv.Thing([po_bc]), _FakeRead(), "unknown", "no_requested_date",
                          None, set(), [(ln_bc.object_id, "[]")], bvs.Sources(), {})
        rd = _FakeReader(
            {
                "Supplier": {sup.object_id: sup},
                "Product": {prod.object_id: prod},
                "PurchaseOrder": {po_portal.object_id: po_portal, po_bc.object_id: po_bc},
                "PurchaseOrderLine": {
                    ln_portal.object_id: ln_portal,
                    ln_bc.object_id: ln_bc,
                    ln_fm.object_id: ln_fm,
                },
            },
            {
                "PurchaseOrder.ordered_from": {
                    po_portal.object_id: [(sup.object_id, "[]")],
                    po_bc.object_id: [(sup.object_id, "[]")],
                },
                "PurchaseOrderLine.for_item": {
                    ln_portal.object_id: [(prod.object_id, "[]")],
                    ln_bc.object_id: [(prod.object_id, "[]")],
                    ln_fm.object_id: [(prod.object_id, "[]")],
                },
            },
        )
        rd._memos["purchase_orders"] = {"orders": {po_portal.object_id: p1, po_bc.object_id: p2}}

        po_rows = {r.values["po_number"]: r
                   for r in bv.VIEWS["purchase_orders"].build(rd, self.AS_OF)}
        # Portal PO has no vendor_number prop -> falls back to linked Supplier.code
        self.assertEqual(po_rows["PO-PORTAL-1"].values["vendor_number"], "V-CHEM")
        # BC PO lines_total sums bc_amount_excluding_tax
        self.assertEqual(po_rows["PO-BC-2"].values["lines_total"], Decimal("70.00"))
        self.assertEqual(po_rows["PO-BC-2"].values["lines_total_currency"], "CAD")

        line_rows = list(bv.VIEWS["purchase_order_lines"].build(rd, self.AS_OF))
        by_oid = {r.objects[0]: r for r in line_rows}
        # Portal line gets item_code via PurchaseOrderLine.for_item and uom from ordered_quantity.unit
        self.assertEqual(by_oid[ln_portal.object_id].values["item_code"], "RM-GLY")
        self.assertEqual(by_oid[ln_portal.object_id].values["uom"], "KG")
        # BC line gets unit_price from bc_direct_unit_cost, line_total from bc_amount_excluding_tax, uom from ordered_quantity.unit
        self.assertEqual(by_oid[ln_bc.object_id].values["unit_price"], Decimal("3.50"))
        self.assertEqual(by_oid[ln_bc.object_id].values["line_total"], Decimal("70.00"))
        self.assertEqual(by_oid[ln_bc.object_id].values["uom"], "EA")
        # FM line gets unit_price from fm_item_cost
        self.assertEqual(by_oid[ln_fm.object_id].values["unit_price"], Decimal("12.00"))
        self.assertEqual(by_oid[ln_fm.object_id].values["unit_price_currency"], "USD")

    def test_a_migrated_lines_zero_never_overrides_the_origin_systems_line(self) -> None:
        """Portal PO4344 (12-05): the Portal's migrated line read 0 ordered / 0.00 where
        FileMaker's own line of the same product holds 2 at 1,387.50. The line's numbers
        come as one group from FileMaker's line (its unit price, no unit it never stated, its
        quantity x item cost as the total FileMaker states none of), cited to it and in its
        permission class; a real Portal value, a Portal-native line and an ambiguous pairing
        keep their own."""
        from operating.pg import business_views_supply as bvs

        def cell(value: Any, lineage: str, handle: str, *, currency: str | None = None,
                 unit: str | None = None) -> bv.Cell:
            num = Decimal(str(value)) if isinstance(value, (int, float, Decimal)) else None
            return bv.Cell(value=value, num=num, currency=currency, field_path="row.x", rank=1,
                           marks="[]", handle=handle, unit=unit, tax_basis=None,
                           lineage=lineage)

        def rec(oid: str, otype: str, binding: str, lineage: str, aud: str,
                cells: dict[str, Any]) -> bv.Rec:
            r = bv.Rec(oid, otype, binding, aud)
            handle = f"test://{oid}"
            r.handles[handle] = "[]"
            r.lineages.add(lineage)
            for prop, value in cells.items():
                cur, unit = (value[1], None) if isinstance(value, tuple) else (None, None)
                if prop == "ordered_quantity" and isinstance(value, tuple):
                    cur, unit = None, value[1]
                raw = value[0] if isinstance(value, tuple) else value
                r.cells[prop] = [cell(raw, lineage, handle, currency=cur, unit=unit)]
            return r

        mig, fm, native = "gold_etl_from_fm", "fm_bronze", "gold_native_staging"
        sup = rec("Supplier:portal.app_supplier:9", "Supplier", "portal.app_supplier", mig,
                  "aud:portal", {"name": "Robertet"})
        prods = {k: rec(f"Product:portal.app_product:{k}", "Product", "portal.app_product",
                        mig, "aud:portal", {"code": f"R-{k}"}) for k in "abcd"}
        po_p = rec("PurchaseOrder:portal.app_purchase_order:fm-po-1", "PurchaseOrder",
                   "portal.app_purchase_order", mig, "aud:portal",
                   {"po_number": "PO4344", "fm_po_number": "PO4344", "currency": "USD",
                    "total_cost": (3135.75, "USD"), "status": "Complete"})
        po_f = rec("PurchaseOrder:portal.fm_generated_purchase_order:1", "PurchaseOrder",
                   "portal.fm_generated_purchase_order", fm, "aud:fm",
                   {"fm_po_number": "PO4344", "currency": "USD$", "fm_status": "Complete"})
        lp = {  # the Portal's (carrier) lines
            "a": rec("PurchaseOrderLine:portal.app_purchase_order_line:fm-pol-a",
                     "PurchaseOrderLine", "portal.app_purchase_order_line", mig, "aud:portal",
                     {"ordered_quantity": (0, "kg"), "received_quantity": 0,
                      "unit_price": (2011.875, "USD"), "line_total": (0, "USD")}),
            "b": rec("PurchaseOrderLine:portal.app_purchase_order_line:fm-pol-b",
                     "PurchaseOrderLine", "portal.app_purchase_order_line", mig, "aud:portal",
                     {"ordered_quantity": (600, "kg"), "unit_price": (5.99, "USD"),
                      "line_total": (3594, "USD")}),
            "c": rec("PurchaseOrderLine:portal.app_purchase_order_line:cnat",
                     "PurchaseOrderLine", "portal.app_purchase_order_line", native, "aud:portal",
                     {"ordered_quantity": (0, "kg"), "line_total": (0, "USD")}),
            "d": rec("PurchaseOrderLine:portal.app_purchase_order_line:fm-pol-d",
                     "PurchaseOrderLine", "portal.app_purchase_order_line", mig, "aud:portal",
                     {"ordered_quantity": (0, "kg"), "line_total": (0, "USD")}),
        }
        lf = {  # FileMaker's own lines (d: two of one product, so neither pairs)
            "a": [{"ordered_quantity": 2.0, "fm_item_cost": (1387.5, "USD")}],
            "b": [{"ordered_quantity": 20.0, "fm_item_cost": (5.99, "USD")}],
            "c": [{"ordered_quantity": 4.0, "fm_item_cost": (9.0, "USD")}],
            "d": [{"ordered_quantity": 1.0}, {"ordered_quantity": 3.0}],
        }
        fm_lines = {k: [rec(f"PurchaseOrderLine:portal.fm_generated_purchase_order_item:{k}{i}",
                            "PurchaseOrderLine", "portal.fm_generated_purchase_order_item", fm,
                            "aud:fm", cells) for i, cells in enumerate(v)]
                    for k, v in lf.items()}
        every = {**{r.object_id: r for r in lp.values()},
                 **{r.object_id: r for v in fm_lines.values() for r in v}}

        class _Read:
            need = None
            promise = None
            status = type("S", (), {"cls": "closed", "reason": None, "code": "RECEIVED"})()

        po = bvs.Purchase(
            bv.Thing([po_p, po_f]), _Read(), "neither", None, None, set(),
            sorted((r.object_id, "[]") for r in lp.values()), bvs.Sources(), {},
            carrier=po_p.object_id,
            copy_lines={po_p.object_id: sorted((r.object_id, "[]") for r in lp.values()),
                        po_f.object_id: sorted((r.object_id, '["fm-line"]')
                                               for v in fm_lines.values() for r in v)})
        for_item = {r.object_id: [(prods[k].object_id, "[]")] for k, r in lp.items()}
        for_item.update({r.object_id: [(prods[k].object_id, "[]")]
                         for k, v in fm_lines.items() for r in v})
        rd = _FakeReader(
            {"Supplier": {sup.object_id: sup},
             "Product": {p.object_id: p for p in prods.values()},
             "PurchaseOrder": {po_p.object_id: po_p, po_f.object_id: po_f},
             "PurchaseOrderLine": every},
            {"PurchaseOrder.ordered_from": {po_p.object_id: [(sup.object_id, "[]")]},
             "PurchaseOrderLine.for_item": for_item})
        rd._memos["purchase_orders"] = {"orders": {po_p.object_id: po}}

        lines = {r.objects[0]: r for r in bv.VIEWS["purchase_order_lines"].build(rd, self.AS_OF)}
        self.assertEqual(len(lines), 4)   # every Portal line once, none added or lost
        a = lines[lp["a"].object_id]
        twin = fm_lines["a"][0]
        self.assertEqual(a.values["ordered_quantity"], Decimal("2.0"))
        self.assertEqual((a.values["unit_price"], a.values["unit_price_currency"]),
                         (Decimal("1387.5"), "USD"))
        # FileMaker states no unit: none, never the Portal's kg; its total is 2 x 1,387.50
        self.assertIsNone(a.values["uom"])
        self.assertEqual((a.values["line_total"], a.values["line_total_currency"]),
                         (Decimal("2775.00"), "USD"))
        self.assertIsNone(a.values["received_quantity"])
        self.assertEqual(a.cites["ordered_quantity"][0], f"test://{twin.object_id}")
        self.assertIn(twin.object_id, a.reads)        # FileMaker's line joins the row's class
        self.assertIn('["fm-line"]', a.marks)          # and its link's markings
        self.assertIn("aud:fm", a.audience)
        # a real Portal value stands (another unit: 600 kg beside FileMaker's 20 drums)
        self.assertEqual(lines[lp["b"].object_id].values["ordered_quantity"], Decimal("600"))
        self.assertEqual(lines[lp["b"].object_id].values["uom"], "KG")
        # a Portal-native line is no migration's copy; two FileMaker lines of one product
        # pair with nothing: both keep their own 0
        for k in "cd":
            self.assertEqual(lines[lp[k].object_id].values["ordered_quantity"], Decimal("0"))
            self.assertNotIn(fm_lines[k][0].object_id, lines[lp[k].object_id].reads)
        head = bv.VIEWS["purchase_orders"].build(rd, self.AS_OF)
        (row,) = list(head)
        # line b is a migrated copy of 600 whose FileMaker twin states 20: no origin line checks
        # it, so it has no trusted price (NULL; the source's figures are kept apart) and the
        # order has no lines total (never a sum over it), its header stands and the
        # disagreement is unknown, not false
        b = lines[lp["b"].object_id]
        self.assertEqual((b.values["unit_price"], b.values["line_total"], b.values["amount_basis"]),
                         (None, None, "migrated_unverified"))
        self.assertEqual((b.values["stated_unit_price"], b.values["stated_line_total"]),
                         (Decimal("5.99"), Decimal("3594")))
        self.assertEqual((a.values["stated_unit_price"], a.values["stated_line_total"]), (None, None))
        self.assertEqual((row.values["lines_total"], row.values["lines_total_currency"],
                          row.values["lines_basis"]), (None, None, "unverified"))
        self.assertEqual((row.values["total"], row.values["header_lines_differ"]),
                         (Decimal("3135.75"), None))

    def test_sales_order_lines_uom_falls_back_to_ordered_quantity_unit(self) -> None:
        cust = _rec("Customer:portal.sage_ar_customer:1", "Customer",
                    "portal.sage_ar_customer",
                    {"name": _cell("Acme Corp"), "erp_code": _cell("ACME1")})
        so = _rec("SalesOrder:portal.sage_oe_order_header:1", "SalesOrder",
                  "portal.sage_oe_order_header", {
                      "order_number": _cell("OR-500"),
                      "order_date": _cell("2026-11-20"),
                      "currency": _cell("CAD"),
                  })
        sol = _rec("SalesOrderLine:portal.sage_oe_order_detail:1", "SalesOrderLine",
                   "portal.sage_oe_order_detail", {
                       "sage_item_code": _cell("AC300"),
                       "ordered_quantity": _cell("12", num=Decimal("12"), unit="cse"),
                       "unit_price": _cell("10.00", num=Decimal("10.00"), currency="CAD"),
                   })
        rd = _FakeReader(
            {"Customer": {cust.object_id: cust}, "Product": {}},
            {"SalesOrder.ordered_by": {so.object_id: [(cust.object_id, "[]")]}},
        )
        fake_order = bv.Order(
            thing=bv.Thing([so]),
            status="open",
            reason=None,
            wanted=None,
            value=None,
            lines=[sol.object_id],
            carrier=so,
            reads={},
            link_marks=set(),
            basis="sage",
            currency="CAD",
            ordered_on=dt.date(2026, 11, 20),
        )
        rd._memos["sales_orders"] = {
            "orders": {so.object_id: fake_order},
            "lines": {sol.object_id: sol},
        }
        rows = list(bv._sales_order_lines(rd, self.AS_OF))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].values["uom"], "CSE")



class InvoiceRemainingFromItsReceivable(unittest.TestCase):
    """A Sage invoice's ``remaining`` is its own receivable document's amount due (open),
    0 (settled), and empty when none is held, the key is ambiguous, a settled one still states
    an amount, or the only document of that number is another kind (a credit note)."""

    @staticmethod
    def cell(value):
        return bv.Cell(value=value, num=None, currency=None, field_path="f", rank=0, marks="[]",
                       handle="h")

    def rec(self, oid, number, code, paid, due, kind="1"):
        r = bv.Rec(oid, bv.AR_OPEN, "sage.arobl", "k", handles={"h": "[]"})
        r.cells = {"idinvc": [self.cell(number)], "idcust": [self.cell(code)],
                   "swpaid": [self.cell(paid)], "amtduetc": [self.cell(due)],
                   "codecurn": [self.cell("CAD")], "trxtypetxt": [self.cell(kind)]}
        return r

    def run_for(self, number, code):
        docs = {"o1": self.rec("o1", "IN1", "a", "0", "125.50"),
                "o2": self.rec("o2", "IN2", "a", "1", "0"),
                "o3": self.rec("o3", "IN3", "a", "1", "40"),
                # a settled credit note numbered like an invoice that has no document of its own
                "o4": self.rec("o4", "IN4", "a", "1", "0", kind="3"),
                # the same number and customer, two invoice documents: ambiguous, never last-wins
                "o5": self.rec("o5", "IN5", "a", "0", "10"), "o6": self.rec("o6", "IN5", "a", "0", "20"),
                # a credit note beside the invoice of its number: the invoice's own document stands
                "o7": self.rec("o7", "IN1", "a", "1", "0", kind="3")}
        memo = {"ar_open": (docs, {}, {}, {})}
        rd = type("Rd", (), {"memo": lambda self_, k, f: memo[k] if k in memo else memo.setdefault(k, f())})()
        row = type("R", (), {})()
        row.values, row.cites, row.col_marks, row.marks = (
            {"invoice_number": number, "customer_code": code}, {}, {}, set())
        row.col_reads = {}
        row.read = lambda cell, column, value=None, rec=None: bv.Row.read(row, cell, column, value, rec=rec)
        row.read_record = lambda oid, handle="*", column=None: row.col_reads.setdefault(column, set()).add(oid)
        from operating.pg.business_views_credits import remaining_from_receivable
        remaining_from_receivable(row, rd)
        return row

    def test_open_settled_and_unknown_are_told_apart(self):
        open_ = self.run_for("IN1", "a")
        self.assertEqual((open_.values["remaining"], open_.values["remaining_currency"]),
                         (Decimal("125.50"), "CAD"))
        self.assertEqual(set(open_.col_reads), {"remaining", "remaining_currency"})   # cut per invoice
        self.assertEqual(open_.col_reads["remaining"], {"o1"})   # the credit note's class is never read
        self.assertEqual(self.run_for("IN2", "a").values["remaining"], Decimal("0"))
        # a settled document still stating an amount, no document held, another customer's number
        for number, code in (("IN3", "a"), ("IN9", "a"), ("IN1", "zz")):
            self.assertIsNone(self.run_for(number, code).values.get("remaining"), (number, code))

    def test_a_credit_note_of_the_same_number_is_no_receivable_and_an_ambiguous_key_is_unknown(self):
        self.assertIsNone(self.run_for("IN4", "a").values.get("remaining"))   # not read as paid (0)
        self.assertIsNone(self.run_for("IN5", "a").values.get("remaining"))   # not the last of two

if __name__ == "__main__":
    unittest.main()
