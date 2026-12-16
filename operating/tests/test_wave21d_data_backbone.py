"""Wave 21D unit tests:
1. ``biz.purchase_orders`` carrier-first total resolution (no cross-system BC Draft splice)
2. ``Product.bc_posted_as`` clustering across ``NEVER_AUTHORITY_LINEAGES`` with authoritative precedence
3. ``biz.receipts.po_handle`` & ``biz.receipt_lines.po_handle`` aligned to ``purchase_model``
4. ``party_merge`` 3-5 copy supplier cliques & BC multi-company customer/supplier dedup
5. Closed Sage ``sales_order_lines`` ``shipped_amount`` and ``short_shipped`` guard
6. ``operating.embed.store`` ``meeting`` priority + fair round-robin kind interleaving
"""
from __future__ import annotations

import datetime as dt
import hashlib
import unittest
from decimal import Decimal
from typing import Any

from operating import order_value as ov
from operating.embed import store as embed_store
from operating.pg import business_views as bv
from operating.pg import business_views_supply as bvs
from operating.pg import scratch_db


def _rec(oid: str, otype: str, binding: str, cells: dict[str, bv.Cell], *,
         aud: str = "api:public.test", lineages: set[str] | None = None,
         handle: str | None = None) -> bv.Rec:
    r = bv.Rec(oid, otype, binding, aud)
    r.handles[handle or f"api://{oid}"] = "[]"
    if lineages:
        r.lineages.update(lineages)
    for prop, cell in cells.items():
        r.cells[prop] = [cell]
    return r


def _cell(value: Any, *, prop: str = "x", num: Any = None, currency: str | None = None,
          unit: str | None = None, handle: str = "api://h", lineage: str = "test") -> bv.Cell:
    return bv.Cell(
        value=value, num=num, currency=currency, field_path=prop,
        recorded_at=None, marks="[]", handle=handle, unit=unit, tax_basis=None, lineage=lineage)


class _MiniReader(bv.Reader):
    """Lightweight in-memory Reader inheriting real ``clusters()`` logic."""

    def __init__(self, records_by_type: dict[str, dict[str, bv.Rec]],
                 link_rows_list: list[tuple[str, str, str, str, str]] | None = None,
                 linked_map: dict[str, dict[str, list[tuple[str, str]]]] | None = None,
                 id_types: dict[str, list[str]] | None = None) -> None:
        super().__init__(None, None)
        self._records = records_by_type
        self._link_rows = list(link_rows_list or ())
        self._linked = linked_map or {}
        self._id_types = id_types or {}

    def records(self, object_type: str, props: Any = None, *,
                include_empty: bool = False) -> dict[str, bv.Rec]:
        return dict(self._records.get(object_type, {}))

    def identity_types(self, object_type: str) -> list[str]:
        return list(self._id_types.get(object_type, ()))

    def link_rows(self, link_types: Any, tiers: Any = None) -> list[tuple[str, str, str, str, str]]:
        lt_set = set(link_types)
        tier_set = None if tiers is None else set(tiers)
        return [
            row for row in self._link_rows
            if row[3] in lt_set and (tier_set is None or row[4] in tier_set)
        ]

    def linked(self, link_type: str, ends: Any, targets: Any, tiers: Any = None
               ) -> dict[str, list[tuple[str, str]]]:
        raw = self._linked.get(link_type, {})
        return {k: [(t, m) for t, m in v if t in targets]
                for k, v in raw.items() if k in ends}


class Mission1PoCarrierTotalTests(unittest.TestCase):
    AS_OF = dt.date(2026, 12, 3)

    def _fake_read(self) -> Any:
        return type("R", (), {
            "need": None, "promise": None,
            "status": type("S", (), {"cls": "open", "reason": None, "code": None})(),
        })()

    def test_bc_draft_header_never_overwrites_portal_carrier_lines_total(self) -> None:
        po_portal = _rec("PurchaseOrder:portal.app_purchase_order:101", "PurchaseOrder",
                         "portal.app_purchase_order", {
                             "po_number": _cell("PO-SYN-101"),
                             "currency": _cell("CAD"),
                             "total_cost": _cell("0", num=Decimal("0"), currency="CAD"),
                             "status": _cell("Pending"),
                         })
        po_fm = _rec("PurchaseOrder:portal.fm_generated_purchase_order:101", "PurchaseOrder",
                     "portal.fm_generated_purchase_order", {
                         "fm_po_number": _cell("PO9001"),
                         "fm_status": _cell("Pending"),
                     })
        po_bc = _rec("PurchaseOrder:bc.purchase_orders:101", "PurchaseOrder",
                     "bc.purchase_orders", {
                         "po_number": _cell("PO100999"),
                         "currency": _cell("CAD"),
                         "total_cost": _cell("53.34", num=Decimal("53.34"), currency="CAD"),
                         "bc_status": _cell("Draft"),
                     })
        ln1 = _rec("PurchaseOrderLine:portal.app_purchase_order_line:101a", "PurchaseOrderLine",
                   "portal.app_purchase_order_line", {
                       "ordered_quantity": _cell("100", num=Decimal("100")),
                       "unit_price": _cell("438.00", num=Decimal("438.00"), currency="CAD"),
                       "line_total": _cell("43800.00", num=Decimal("43800.00"), currency="CAD"),
                   })
        thing = bv.Thing([po_bc, po_portal, po_fm])
        po = bvs.Purchase(
            thing, self._fake_read(), "unknown", "no_requested_date", None, set(),
            [(ln1.object_id, "[]")], bvs.Sources(), {},
            carrier=po_portal.object_id, pilot=False,
        )
        row = bvs._po_row(po, {}, {}, self.AS_OF, {ln1.object_id: ln1},
                          bv.Counter({ln1.object_id: 1}))
        # Each system's own statement side by side, none chosen (c3f67fdddf, 12-10): the
        # BC draft's header never stands for the order, nor overwrites the lines' sum.
        self.assertEqual((row.values["portal_total"], row.values["bc_total"]),
                         (Decimal("0"), Decimal("53.34")))
        self.assertIsNone(row.values["total"])
        self.assertEqual(row.disputes["total"][0], "total_cost")
        self.assertEqual((row.values["lines_total"], row.values["lines_total_currency"]),
                         (Decimal("43800.00"), "CAD"))

    def test_a_non_carrier_header_is_its_own_systems_statement_never_the_orders(self) -> None:
        po_portal = _rec("PurchaseOrder:portal.app_purchase_order:102", "PurchaseOrder",
                         "portal.app_purchase_order", {
                             "po_number": _cell("PO-SYN-102"),
                             "currency": _cell("CAD"),
                             "total_cost": _cell("0", num=Decimal("0"), currency="CAD"),
                             "status": _cell("Pending"),
                         })
        po_sage = _rec("PurchaseOrder:portal.sage_po_header:102", "PurchaseOrder",
                       "portal.sage_po_header", {
                           "sage_po_number": _cell("PO-SYN-102"),
                           "currency": _cell("CAD"),
                           "total_cost": _cell("500.00", num=Decimal("500.00"), currency="CAD"),
                       })
        ln_unpriced = _rec("PurchaseOrderLine:portal.app_purchase_order_line:102a",
                           "PurchaseOrderLine", "portal.app_purchase_order_line", {
                               "ordered_quantity": _cell("5", num=Decimal("5")),
                           })
        thing = bv.Thing([po_portal, po_sage])
        po = bvs.Purchase(
            thing, self._fake_read(), "unknown", "no_requested_date", None, set(),
            [(ln_unpriced.object_id, "[]")], bvs.Sources(), {},
            carrier=po_portal.object_id, pilot=False,
        )
        row = bvs._po_row(po, {}, {}, self.AS_OF, {ln_unpriced.object_id: ln_unpriced},
                          bv.Counter({ln_unpriced.object_id: 1}))
        # The Sage header is Sage's statement, the Portal's stated 0 the Portal's: neither
        # stands for the other (c3f67fdddf, 12-10); unpriced lines sum to nothing.
        self.assertEqual((row.values["portal_total"], row.values["sage_total"]),
                         (Decimal("0"), Decimal("500.00")))
        self.assertIsNone(row.values["total"])
        self.assertEqual(row.disputes["total"][0], "total_cost")
        self.assertIsNone(row.values["lines_total"])


class Mission2ProductPostingClusterTests(unittest.TestCase):
    def test_verified_bc_posted_as_clusters_gold_native_staging_while_preserving_authority(self) -> None:
        p_portal = _rec("Product:portal.app_product:p1", "Product", "portal.app_product", {
            "name": _cell("Staging Name"), "code": _cell("SKU-1"),
        }, lineages={"gold_native_staging"})
        p_bc = _rec("Product:bc.items:p1", "Product", "bc.items", {
            "name": _cell("BC Authoritative Name"), "code": _cell("SKU-1"),
        }, lineages={"bc_manufacturing"})
        p_sage = _rec("Product:portal.sage_ic_item:p1", "Product", "portal.sage_ic_item", {
            "name": _cell("Sage Name"), "code": _cell("SKU-1"),
        }, lineages={"sage_bronze"})

        # Separate staging item with only a LEAD same_record_as link must NOT merge
        p_lead_portal = _rec("Product:portal.app_product:p2", "Product", "portal.app_product", {
            "name": _cell("Unverified Item"), "code": _cell("SKU-2"),
        }, lineages={"gold_native_staging"})
        p_lead_sage = _rec("Product:portal.sage_ic_item:p2", "Product", "portal.sage_ic_item", {
            "name": _cell("Unverified Item"), "code": _cell("SKU-2"),
        }, lineages={"sage_bronze"})

        rd = _MiniReader(
            {"Product": {
                p_portal.object_id: p_portal,
                p_bc.object_id: p_bc,
                p_sage.object_id: p_sage,
                p_lead_portal.object_id: p_lead_portal,
                p_lead_sage.object_id: p_lead_sage,
            }},
            link_rows_list=[
                (p_portal.object_id, p_bc.object_id, "[]", "Product.bc_posted_as", "verified"),
                (p_bc.object_id, p_sage.object_id, "[]", "Product.same_record_as", "verified"),
                (p_lead_portal.object_id, p_lead_sage.object_id, "[]", "Product.same_record_as", "lead"),
            ],
            id_types={"Product": ["Product.bc_posted_as", "Product.same_record_as"]},
        )
        things = bvs.product_clusters(rd, rd.records("Product"))
        by_member = {r.object_id: t for t in things for r in t.members}

        # Portal staging + BC + Sage collapsed into ONE cluster
        t1 = by_member[p_portal.object_id]
        self.assertIs(t1, by_member[p_bc.object_id])
        self.assertIs(t1, by_member[p_sage.object_id])
        # Authoritative copies (BC, Sage) MUST precede gold_native_staging!
        self.assertEqual([r.object_id for r in t1.members],
                         [p_bc.object_id, p_sage.object_id, p_portal.object_id])
        # Even if BC lacks a prop, Sage wins over gold_native_staging (rank 1)!
        p_bc.cells.pop("name")
        cell, rec = bv.pick(t1, "name")
        self.assertEqual(cell.value, "Sage Name")
        self.assertIs(rec, p_sage)

        # Unverified lead merge touching gold_native_staging remains blocked
        self.assertIsNot(by_member[p_lead_portal.object_id], by_member[p_lead_sage.object_id])


class Mission3ReceiptsPoHandleAlignmentTests(unittest.TestCase):
    AS_OF = dt.date(2026, 12, 3)

    def test_receipts_and_receipt_lines_use_purchase_model_merged_handle(self) -> None:
        # Portal + FM copies merged by purchase_model (date_twins), NOT by rd.clusters alone
        po_portal = _rec("PurchaseOrder:portal.app_purchase_order:77", "PurchaseOrder",
                         "portal.app_purchase_order", {"po_number": _cell("PO-77")},
                         handle="api://po-portal-77")
        po_fm = _rec("PurchaseOrder:portal.fm_generated_purchase_order:77", "PurchaseOrder",
                     "portal.fm_generated_purchase_order", {"fm_po_number": _cell("FM-77")},
                     handle="api://po-fm-77")
        po_bc = _rec("PurchaseOrder:bc.purchase_orders:77", "PurchaseOrder",
                     "bc.purchase_orders", {"po_number": _cell("BC-77")},
                     handle="bc://prod/co1/purchaseOrders/77")
        merged_thing = bv.Thing([po_bc, po_portal, po_fm])  # rep is po_bc
        expected_handle = bv._rep_handle(merged_thing.rep)

        rcp = _rec("Receipt:portal.fm_receipt:901", "Receipt", "portal.fm_receipt",
                   {"received_date": _cell("2026-11-20")}, handle="api://rcp-901")
        rl = _rec("ReceiptLine:portal.fm_receipt_rm:901a", "ReceiptLine", "portal.fm_receipt_rm",
                  {"received_quantity": _cell("25", num=Decimal("25"))}, handle="api://rl-901a")

        fake_po = bvs.Purchase(
            merged_thing, None, None, None, None, set(), [], bvs.Sources(), {},
            carrier=po_portal.object_id, pilot=False,
        )
        rd = _MiniReader(
            {
                "Receipt": {rcp.object_id: rcp},
                "ReceiptLine": {rl.object_id: rl},
                "Supplier": {},
                "Product": {},
                "Lot": {},
            },
            linked_map={
                "Receipt.receives": {rcp.object_id: [(po_portal.object_id, "[]")]},
                "ReceiptLine.line_of": {rl.object_id: [(rcp.object_id, "[]")]},
            },
        )
        # primed through the cache (ef68d14cdf: it holds (value, reads))
        rd.memo("purchase_orders", lambda: {"orders": {po_bc.object_id: fake_po}})

        r_rows = list(bv.VIEWS["receipts"].build(rd, self.AS_OF))
        self.assertEqual(len(r_rows), 1)
        self.assertEqual(r_rows[0].values["po_handle"], expected_handle)
        # the BC copy is a posting of the Portal's order: plumbing, its BC-77 never speaks
        self.assertEqual(r_rows[0].values["po_number"], "PO-77")
        self.assertIn("purchase_orders", bv.VIEWS["receipts"].memos)

        rl_rows = list(bv.VIEWS["receipt_lines"].build(rd, self.AS_OF))
        self.assertEqual(len(rl_rows), 1)
        self.assertEqual(rl_rows[0].values["po_handle"], expected_handle)
        self.assertEqual(rl_rows[0].values["po_number"], "PO-77")
        self.assertIn("purchase_orders", bv.VIEWS["receipt_lines"].memos)

    def test_rebuilt_views_have_bumped_versions(self) -> None:
        expected_min = {
            "purchase_orders": 7,
            "products": 2,
            "stock": 2,
            "suppliers": 2,
            "customers": 2,
            "sales_orders": 2,
            "sales_order_lines": 3,
            "receipts": 3,
            "receipt_lines": 3,
        }
        for name, min_ver in expected_min.items():
            self.assertGreaterEqual(bv.VIEWS[name].version, min_ver, name)


class Mission4PartyMergeTests(unittest.TestCase):
    def test_three_to_five_copy_supplier_clique_merges_cleanly(self) -> None:
        s_portal = _rec("Supplier:portal.app_supplier:1", "Supplier", "portal.app_supplier",
                        {"name": _cell("Zenith Ingredients Inc."), "code": _cell("ZEN-P")})
        s_fm = _rec("Supplier:portal.fm_supplier:1", "Supplier", "portal.fm_supplier",
                    {"name": _cell("Zenith Ingredients Inc"), "code": _cell("FM-42")})
        s_bc_mfg = _rec("Supplier:bc.vendors:1m", "Supplier", "bc.vendors",
                        {"name": _cell("ZENITH INGREDIENTS INC"), "code": _cell("V0100")},
                        lineages={"bc_manufacturing"}, handle="bc://prod/mfg/vendors/1m")
        s_bc_dist = _rec("Supplier:bc.vendors:1d", "Supplier", "bc.vendors",
                         {"name": _cell("Zenith Ingredients Inc."), "code": _cell("V0200")},
                         lineages={"bc_distribution"}, handle="bc://prod/dist/vendors/1d")
        rd = _MiniReader(
            {"Supplier": {
                s_portal.object_id: s_portal,
                s_fm.object_id: s_fm,
                s_bc_mfg.object_id: s_bc_mfg,
                s_bc_dist.object_id: s_bc_dist,
            }},
            link_rows_list=[
                (s_portal.object_id, s_fm.object_id, "[]", "Supplier.same_record_as", "lead"),
                (s_portal.object_id, s_bc_mfg.object_id, "[]", "Supplier.same_record_as", "lead"),
                (s_fm.object_id, s_bc_mfg.object_id, "[]", "Supplier.same_record_as", "lead"),
                (s_portal.object_id, s_bc_dist.object_id, "[]", "Supplier.same_record_as", "lead"),
            ],
            id_types={"Supplier": ["Supplier.same_record_as"]},
        )
        things = rd.clusters("Supplier", rd.records("Supplier"))
        self.assertEqual(len(things), 1)
        self.assertEqual(len(things[0].members), 4)
        self.assertIn("same_name", things[0].merged_by)

    def test_ambiguous_same_system_or_two_sage_accounts_never_merge(self) -> None:
        # Two distinct Portal accounts + one BC account with same name -> refused (3 clusters)
        c_bc = _rec("Customer:bc.customers:d0", "Customer", "bc.customers",
                    {"name": _cell("Echo Supply"), "code": _cell("DX")})
        c_p1 = _rec("Customer:portal.app_customer:d1", "Customer", "portal.app_customer",
                    {"name": _cell("Echo Supply"), "code": _cell("P1")})
        c_p2 = _rec("Customer:portal.app_customer:d2", "Customer", "portal.app_customer",
                    {"name": _cell("Echo Supply"), "code": _cell("P2")})
        # Two distinct Sage accounts + one Portal account with same name -> refused (3 clusters)
        s1 = _rec("Customer:portal.sage_ar_customer:s1", "Customer", "portal.sage_ar_customer",
                  {"name": _cell("Dual Sage Co"), "erp_code": _cell("DS1")})
        s2 = _rec("Customer:portal.sage_ar_customer:s2", "Customer", "portal.sage_ar_customer",
                  {"name": _cell("Dual Sage Co"), "erp_code": _cell("DS2")})
        sp = _rec("Customer:portal.app_customer:sp", "Customer", "portal.app_customer",
                  {"name": _cell("Dual Sage Co"), "erp_code": _cell("DSP")})
        # Generic placeholder name -> refused
        g1 = _rec("Supplier:portal.app_supplier:g1", "Supplier", "portal.app_supplier",
                  {"name": _cell("Misc"), "code": _cell("M1")})
        g2 = _rec("Supplier:bc.vendors:g2", "Supplier", "bc.vendors",
                  {"name": _cell("Misc"), "code": _cell("M2")})

        rd = _MiniReader(
            {
                "Customer": {
                    c_bc.object_id: c_bc, c_p1.object_id: c_p1, c_p2.object_id: c_p2,
                    s1.object_id: s1, s2.object_id: s2, sp.object_id: sp,
                },
                "Supplier": {g1.object_id: g1, g2.object_id: g2},
            },
            link_rows_list=[
                (c_bc.object_id, c_p1.object_id, "[]", "Customer.same_record_as", "lead"),
                (c_bc.object_id, c_p2.object_id, "[]", "Customer.same_record_as", "lead"),
                (sp.object_id, s1.object_id, "[]", "Customer.same_record_as", "lead"),
                (sp.object_id, s2.object_id, "[]", "Customer.same_record_as", "lead"),
                (g1.object_id, g2.object_id, "[]", "Supplier.same_record_as", "lead"),
            ],
            id_types={
                "Customer": ["Customer.same_record_as"],
                "Supplier": ["Supplier.same_record_as"],
            },
        )
        self.assertEqual(len(rd.clusters("Customer", rd.records("Customer"))), 6)
        self.assertEqual(len(rd.clusters("Supplier", rd.records("Supplier"))), 2)

    def test_bc_multi_company_duplicates_collapse_without_colliding_same_company(self) -> None:
        m = _rec("Customer:bc.customers:mfg1", "Customer", "bc.customers",
                 {"name": _cell("Polaris Labs"), "code": _cell("POL01")},
                 lineages={"bc_manufacturing"}, handle="bc://prod/mfg/customers/1")
        d = _rec("Customer:bc.customers:dist1", "Customer", "bc.customers",
                 {"name": _cell("POLARIS LABS"), "code": _cell("POL01")},
                 lineages={"bc_distribution"}, handle="bc://prod/dist/customers/1")
        # Same-company duplicate must NOT collapse (even when only one carries bc_* lineage,
        # canonical bc:// handle company segment keeps them in the same company key space)
        same1 = _rec("Customer:bc.customers:mfg2", "Customer", "bc.customers",
                     {"name": _cell("SameCo Corp"), "code": _cell("SC01")},
                     lineages={"bc_manufacturing"}, handle="bc://prod/guid-mfg/customers/2")
        same2 = _rec("Customer:bc.customers:mfg3", "Customer", "bc.customers",
                     {"name": _cell("SameCo Corp"), "code": _cell("SC01")},
                     lineages=set(), handle="bc://prod/guid-mfg/customers/3")
        self.assertEqual(bv._bc_company(same1), "guid-mfg")
        self.assertEqual(bv._bc_company(same2), "guid-mfg")

        rd = _MiniReader(
            {"Customer": {
                m.object_id: m, d.object_id: d,
                same1.object_id: same1, same2.object_id: same2,
            }},
            id_types={"Customer": ["Customer.same_record_as"]},
        )
        things = rd.clusters("Customer", rd.records("Customer"))
        by_id = {r.object_id: t for t in things for r in t.members}
        self.assertIs(by_id[m.object_id], by_id[d.object_id])
        self.assertIn("same_code_and_name", by_id[m.object_id].merged_by)
        self.assertIsNot(by_id[same1.object_id], by_id[same2.object_id])


class Mission5ClosedSageSalesOrderLinesTests(unittest.TestCase):
    AS_OF = dt.date(2026, 12, 3)

    def _run_lines(self, status: str, lines_spec: list[dict[str, bv.Cell]]) -> list[bv.Row]:
        cust = _rec("Customer:portal.sage_ar_customer:c1", "Customer", "portal.sage_ar_customer",
                    {"name": _cell("Nova Retail"), "erp_code": _cell("NOVA1")})
        so = _rec("SalesOrder:portal.sage_oe_order_header:o1", "SalesOrder",
                  "portal.sage_oe_order_header", {
                      "order_number": _cell("OR-SYN-1"),
                      "order_date": _cell("2026-10-01"),
                      "currency": _cell("CAD"),
                  })
        line_recs: dict[str, bv.Rec] = {}
        line_ids: list[str] = []
        for idx, cells in enumerate(lines_spec):
            oid = f"SalesOrderLine:portal.sage_oe_order_detail:{idx}"
            line_recs[oid] = _rec(oid, "SalesOrderLine", "portal.sage_oe_order_detail", cells)
            line_ids.append(oid)
        rd = _MiniReader(
            {"Customer": {cust.object_id: cust}, "Product": {}},
            linked_map={"SalesOrder.ordered_by": {so.object_id: [(cust.object_id, "[]")]}},
        )
        order = bv.Order(
            thing=bv.Thing([so]), status=status, reason=None, wanted=None, value=None,
            lines=line_ids, carrier=so, reads={}, link_marks=set(), basis="sage",
            currency="CAD", ordered_on=dt.date(2026, 10, 1),
        )
        # primed through the cache (ef68d14cdf: it holds (value, reads))
        rd.memo("sales_orders", lambda: {"orders": {so.object_id: order}, "lines": line_recs})
        return list(bv._sales_order_lines(rd, self.AS_OF))

    def test_closed_short_shipped_and_cancelled_lines_expose_shipped_amount_and_flag(self) -> None:
        rows = self._run_lines("closed", [
            # Clerical origqty=10000, shipped=100, price=5.00, 10% discount
            {
                "sage_item_code": _cell("IT-1"),
                "ordered_quantity": _cell("10000", num=Decimal("10000"), unit="EA"),
                "shipped_quantity": _cell("100", num=Decimal("100"), unit="EA"),
                "outstanding_quantity": _cell("0", num=Decimal("0"), unit="EA"),
                "unit_price": _cell("5.00", num=Decimal("5.00"), currency="CAD", unit="EA"),
                "line_discount_percent": _cell("10", num=Decimal("10")),
            },
            # Cancelled line: ordered=500, shipped=0, price=12.00, 0% discount
            {
                "sage_item_code": _cell("IT-2"),
                "ordered_quantity": _cell("500", num=Decimal("500"), unit="EA"),
                "shipped_quantity": _cell("0", num=Decimal("0"), unit="EA"),
                "outstanding_quantity": _cell("0", num=Decimal("0"), unit="EA"),
                "unit_price": _cell("12.00", num=Decimal("12.00"), currency="CAD", unit="EA"),
                "line_discount_percent": _cell("0", num=Decimal("0")),
            },
            # Fully shipped line: ordered=50, shipped=50, price=10.00, 0% discount
            {
                "sage_item_code": _cell("IT-3"),
                "ordered_quantity": _cell("50", num=Decimal("50"), unit="EA"),
                "shipped_quantity": _cell("50", num=Decimal("50"), unit="EA"),
                "outstanding_quantity": _cell("0", num=Decimal("0"), unit="EA"),
                "unit_price": _cell("10.00", num=Decimal("10.00"), currency="CAD", unit="EA"),
                "line_discount_percent": _cell("0", num=Decimal("0")),
            },
        ])
        self.assertEqual(rows[0].values["line_amount"], Decimal("45000.00"))
        self.assertEqual(rows[0].values["shipped_amount"], Decimal("450.00"))
        self.assertEqual(rows[0].values["shipped_amount_currency"], "CAD")
        self.assertTrue(rows[0].values["short_shipped"])

        self.assertEqual(rows[1].values["line_amount"], Decimal("6000.00"))
        self.assertEqual(rows[1].values["shipped_amount"], Decimal("0.00"))
        self.assertEqual(rows[1].values["shipped_amount_currency"], "CAD")
        self.assertTrue(rows[1].values["short_shipped"])

        self.assertEqual(rows[2].values["line_amount"], Decimal("500.00"))
        self.assertEqual(rows[2].values["shipped_amount"], Decimal("500.00"))
        self.assertFalse(rows[2].values["short_shipped"])

    def test_open_order_has_null_short_shipped_and_missing_discount_blocks_shipped_amount(self) -> None:
        rows = self._run_lines("open", [
            {
                "sage_item_code": _cell("IT-4"),
                "ordered_quantity": _cell("50", num=Decimal("50"), unit="EA"),
                "shipped_quantity": _cell("10", num=Decimal("10"), unit="EA"),
                "unit_price": _cell("10.00", num=Decimal("10.00"), currency="CAD", unit="EA"),
                "line_discount_percent": _cell("0", num=Decimal("0")),
            },
            # Missing line_discount_percent on DISCOUNT_STATED_BY_SOURCE binding
            {
                "sage_item_code": _cell("IT-5"),
                "ordered_quantity": _cell("20", num=Decimal("20"), unit="EA"),
                "shipped_quantity": _cell("20", num=Decimal("20"), unit="EA"),
                "unit_price": _cell("5.00", num=Decimal("5.00"), currency="CAD", unit="EA"),
            },
        ])
        self.assertEqual(rows[0].values["shipped_amount"], Decimal("100.00"))
        self.assertIsNone(rows[0].values["short_shipped"])
        self.assertIsNone(rows[1].values["shipped_amount"])


class Mission6EmbedFairnessTests(unittest.TestCase):
    def test_meeting_is_in_priority_ahead_of_mail(self) -> None:
        self.assertIn("meeting", embed_store.PRIORITY)
        self.assertLess(embed_store.PRIORITY.index("meeting"),
                        embed_store.PRIORITY.index("mail"))

    def test_pending_recent_and_backfill_interleave_kinds_without_mail_starvation(self) -> None:
        import psycopg

        scratch_db.use_test_cluster()
        name, dsn = scratch_db.create_db()
        try:
            with psycopg.connect(dsn) as conn:
                conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
                conn.execute("CREATE SCHEMA IF NOT EXISTS search")
                conn.execute("""
                    CREATE TABLE search.chunks (
                        chunk_id text PRIMARY KEY,
                        object_id text NOT NULL,
                        kind text NOT NULL,
                        content_sha text NOT NULL,
                        header text NOT NULL DEFAULT '',
                        body text NOT NULL DEFAULT '',
                        occurred_at timestamptz,
                        authority integer NOT NULL DEFAULT 0,
                        embed_model text,
                        embedding halfvec(4)
                    )
                """)
                now = dt.datetime.now(dt.timezone.utc)
                rows: list[tuple[Any, ...]] = []
                # 20 fresh mail chunks from today
                for i in range(20):
                    sha = hashlib.sha256(f"mail-{i}".encode()).hexdigest()
                    rows.append((f"m-{i}", f"o-m-{i}", "mail", sha,
                                 now - dt.timedelta(minutes=i), 1))
                # 3 older chunks of each starving kind (30-60 days old, or undated)
                for kind, days_ago in (
                    ("sharepoint", 40),
                    ("sheet_row", None),
                    ("meeting", 25),
                    ("list_item", 50),
                    ("mc_task", 60),
                ):
                    for i in range(3):
                        sha = hashlib.sha256(f"{kind}-{i}".encode()).hexdigest()
                        when = None if days_ago is None else now - dt.timedelta(days=days_ago + i)
                        rows.append((f"{kind}-{i}", f"o-{kind}-{i}", kind, sha, when, 2))
                # Words-only chunk must never appear
                rows.append(("rw-0", "o-rw", "record_words",
                             hashlib.sha256(b"rw-0").hexdigest(), now, 5))
                with conn.cursor() as cur:
                    cur.executemany(
                        "INSERT INTO search.chunks "
                        "(chunk_id, object_id, kind, content_sha, occurred_at, authority) "
                        "VALUES (%s, %s, %s, %s, %s, %s)",
                        rows,
                    )
                conn.commit()

                sha_to_kind = {r[3]: r[2] for r in rows}

                # order="recent" with limit=12: every one of the 6 kinds gets 2 slots!
                got_recent = embed_store.pending(conn, "test-model", limit=12, order="recent")
                self.assertEqual(len(got_recent), 12)
                kind_counts: dict[str, int] = {}
                for sha in got_recent:
                    k = sha_to_kind[sha]
                    kind_counts[k] = kind_counts.get(k, 0) + 1
                self.assertEqual(kind_counts, {
                    "sharepoint": 2, "sheet_row": 2, "meeting": 2,
                    "list_item": 2, "mc_task": 2, "mail": 2,
                })
                self.assertNotIn("record_words", kind_counts)

                # order="priority": meeting ranks before mail
                got_prio = embed_store.pending(conn, "test-model", limit=12, order="priority")
                prio_kinds = [sha_to_kind[s] for s in got_prio]
                self.assertEqual(prio_kinds[:9],
                                 ["sharepoint"] * 3 + ["sheet_row"] * 3 + ["meeting"] * 3)

                # order="backfill" with recent_days=30: recent (mail, meeting, undated sheet_row)
                # come first interleaved, then older (sharepoint, list_item, mc_task) interleaved
                got_bf = embed_store.pending(conn, "test-model", limit=6, order="backfill",
                                             recent_days=30)
                bf_counts: dict[str, int] = {}
                for sha in got_bf:
                    k = sha_to_kind[sha]
                    bf_counts[k] = bf_counts.get(k, 0) + 1
                self.assertEqual(bf_counts, {"sheet_row": 2, "meeting": 2, "mail": 2})
        finally:
            scratch_db.drop_db(name)


if __name__ == "__main__":
    unittest.main()
