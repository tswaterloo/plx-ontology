"""Targeted unit tests for record-quality view fixes (Wave 2A):
- ``lots`` & ``receipt_lines``: collapse duplicate ``Lot`` records sharing ``(lot_number, product)``
  across partial deliveries (preserving lineage & DOOR v2 markings, matching ``lot_handle``),
  prefer active QC hold/quarantine status, and resolve ``received_date`` via the 4-tier ladder
  (solid direct receipt -> lead FM unique PO-line receipt -> same-PO single-date receipt ->
  Petra's ``YYDDD-N`` QC receiving code on ``lab_id`` or FM packaging ``lot_number``).
- ``batches``: ``portal.fm_batch`` speaks as system of record when ``portal.app_batch_record``
  links to an unmerged/wrong stub product, plus ``BatchSchedule`` fallback (folding schedule
  markings & audience into DOOR v2).
- ``supplier_invoices`` & ``supplier_balances``: hydrate ``document_number`` from ``sage_pk``
  (``idvend|idinvc``) when Sage ``idinvc`` cell is absent.
- ``purchase_orders`` & ``purchase_order_lines``: hydrate missing PO numbers from
  ``RelSilverPurchaseOrders.po_number`` (by ``fm_generated_po_id``) and from unique linked
  ``Receipt.po_reference`` (folding source markings & audience into DOOR v2).
Evidence: isolated-fixture."""
from __future__ import annotations

import datetime as dt
import unittest
from typing import Any
from unittest import mock

from operating.pg import business_views as bv
from operating.pg import business_views_supply as bvs
from operating.pg import business_views_chain as bvc


class _TieredReader:
    """In-memory Reader double supporting link-tier filtering and memos."""

    def __init__(
        self,
        records_by_type: dict[str, dict[str, bv.Rec]],
        links_by_type: dict[str, dict[str, list[tuple[str, str, str]]]] | None = None,
        clusters_by_type: dict[str, list[bv.Thing]] | None = None,
    ) -> None:
        self._records = records_by_type
        self._links = links_by_type or {}
        self._clusters = clusters_by_type or {}
        self._memos: dict[str, Any] = {}

    def memo(self, key: str, fn: Any) -> Any:
        if key not in self._memos:
            self._memos[key] = fn()
        return self._memos[key]

    def records(
        self, object_type: str, props: Any = None, include_empty: bool = False
    ) -> dict[str, bv.Rec]:
        del props, include_empty
        return dict(self._records.get(object_type, {}))

    def clusters(self, object_type: str, recs: dict[str, bv.Rec]) -> list[bv.Thing]:
        if object_type in self._clusters:
            return list(self._clusters[object_type])
        return [bv.Thing([r]) for r in sorted(recs.values(), key=lambda x: x.object_id)]

    def linked(
        self, link_type: str, ends: Any, targets: Any, tiers: Any = bv.SOLID_TIERS
    ) -> dict[str, list[tuple[str, str]]]:
        allowed = set(tiers or bv.SOLID_TIERS)
        raw = self._links.get(link_type, {})
        out: dict[str, list[tuple[str, str]]] = {}
        for k, vals in raw.items():
            if k not in ends:
                continue
            matched = [(t, m) for t, m, tr in vals if t in targets and tr in allowed]
            if matched:
                out[k] = matched
        return out

    def identity_types(self, object_type: str) -> list[str]:
        return []

    def link_rows(self, link_types: Any, tiers: Any = None) -> list[Any]:
        return []


def _cell(val: str, prop: str = "x", handle: str = "api://t/1@v1",
          marks: str = "[]") -> bv.Cell:
    return bv.Cell(
        value=val, num=None, currency=None, field_path=prop,
        recorded_at=None, marks=marks, handle=handle, unit=None, tax_basis=None, lineage="test",
    )


def _rec(oid: str, otype: str, binding: str, props: dict[str, str], *,
         handle: str | None = None, marks: str = "[]",
         aud: str = "api:public.test") -> bv.Rec:
    h = handle or f"api://{otype.lower()}/{oid}@v1"
    r = bv.Rec(oid, otype, binding, aud)
    r.handles[h] = marks
    for k, v in props.items():
        r.cells[k] = [_cell(v, k, h, marks)]
    return r


class LotsQualityTests(unittest.TestCase):
    AS_OF = dt.date(2026, 12, 2)

    def test_collapses_duplicate_lot_per_item_and_preserves_distinct_items(self):
        p1 = _rec('Product:p:{"id":1}', "Product", "portal.fm_raw_material",
                  {"name": "Glycerin USP", "code": "R-0041"})
        p2 = _rec('Product:p:{"id":2}', "Product", "portal.fm_raw_material",
                  {"name": "Aloe Vera", "code": "R-0099"})

        # Two FileMaker receiving lines of the SAME (lot_number, item) + one on a DIFFERENT item
        lot1a = _rec('Lot:portal.fm_receipt_raw_material.lotnoqc:{"id":10}', "Lot",
                     "portal.fm_receipt_raw_material.lotnoqc",
                     {"lot_number": "LOT-DUP", "qc_status": "Finished", "expiry_date": "2028-05-01"})
        lot1b = _rec('Lot:portal.fm_receipt_raw_material.lotnoqc:{"id":20}', "Lot",
                     "portal.fm_receipt_raw_material.lotnoqc",
                     {"lot_number": "LOT-DUP", "qc_status": "Quarantine", "expiry_date": "2028-03-01"},
                     marks='["finance"]')
        lot2 = _rec('Lot:portal.fm_receipt_raw_material.lotnoqc:{"id":30}', "Lot",
                    "portal.fm_receipt_raw_material.lotnoqc",
                    {"lot_number": "LOT-DUP", "qc_status": "Released"})

        rl1a = _rec('ReceiptLine:portal.fm_receipt_raw_material:{"id":10}', "ReceiptLine",
                    "portal.fm_receipt_raw_material", {"lab_id": "26100-1"})
        rl1b = _rec('ReceiptLine:portal.fm_receipt_raw_material:{"id":20}', "ReceiptLine",
                    "portal.fm_receipt_raw_material", {"lab_id": "26090-2"})
        rl2 = _rec('ReceiptLine:portal.fm_receipt_raw_material:{"id":30}', "ReceiptLine",
                   "portal.fm_receipt_raw_material", {"lab_id": "26110-1"})
        rcpt = _rec('Receipt:portal.fm_receipt:{"id":500}', "Receipt", "portal.fm_receipt",
                    {"received_date": "2026-04-05", "sage_receipt_number": "RCP-500"})

        rd = _TieredReader(
            records_by_type={
                "Product": {p1.object_id: p1, p2.object_id: p2},
                "Lot": {lot1a.object_id: lot1a, lot1b.object_id: lot1b, lot2.object_id: lot2},
                "ReceiptLine": {rl1a.object_id: rl1a, rl1b.object_id: rl1b, rl2.object_id: rl2},
                "Receipt": {rcpt.object_id: rcpt},
            },
            links_by_type={
                "Lot.of_item": {
                    lot1a.object_id: [(p1.object_id, "[]", "verified")],
                    lot1b.object_id: [(p1.object_id, "[]", "verified")],
                    lot2.object_id: [(p2.object_id, "[]", "verified")],
                },
                "ReceiptLine.received_lot": {
                    rl1a.object_id: [(lot1a.object_id, "[]", "verified")],
                    rl1b.object_id: [(lot1b.object_id, "[]", "verified")],
                    rl2.object_id: [(lot2.object_id, "[]", "verified")],
                },
                "Lot.received_in": {
                    lot1b.object_id: [(rcpt.object_id, "[]", "verified")],
                },
            },
        )

        lots = list(bv.VIEWS["lots"].build(rd, self.AS_OF))
        self.assertEqual(len(lots), 2)
        by_code = {r.values["item_code"]: r for r in lots}

        # Collapsed lot for R-0041 merges both copies, keeps Quarantine hold, earliest expiry,
        # inherits verified receipt from copy 1b, and preserves finance marking for DOOR v2
        r1 = by_code["R-0041"]
        self.assertEqual(r1.values["lot_number"], "LOT-DUP")
        self.assertEqual(r1.values["qc_status"], "Quarantine")
        self.assertTrue(r1.values["on_hold"])
        self.assertEqual(r1.values["expiry_date"], dt.date(2028, 3, 1))
        self.assertEqual(r1.values["received_date"], dt.date(2026, 4, 5))
        self.assertEqual(r1.values["receipt_number"], "RCP-500")
        self.assertIn('["finance"]', r1.marks)
        self.assertEqual(sorted(r1.objects),
                         sorted([lot1a.object_id, lot1b.object_id]))

        # Distinct item R-0099 stays separate and resolves received_date via Tier 4 lab_id 26110-1
        r2 = by_code["R-0099"]
        self.assertEqual(r2.values["received_date"], dt.date(2026, 4, 20))
        self.assertIsNone(r2.values["receipt_handle"])

        # receipt_lines uses shared lot_things memo -> both lines of R-0041 share canonical lot_handle
        rls = {r.values["lab_id"]: r for r in bv.VIEWS["receipt_lines"].build(rd, self.AS_OF)}
        self.assertEqual(rls["26100-1"].values["lot_handle"], r1.handle)
        self.assertEqual(rls["26090-2"].values["lot_handle"], r1.handle)
        self.assertEqual(rls["26110-1"].values["lot_handle"], r2.handle)

    def test_received_date_four_tier_ladder_and_packaging_yyddd(self):
        prod = _rec('Product:p:{"id":1}', "Product", "portal.fm_packaging",
                    {"name": "Bottle 250ml", "code": "P-0100"})
        # Tier 2: lead FM receipt
        lot_lead = _rec('Lot:portal.fm_receipt_raw_material.lotnoqc:{"id":1}', "Lot",
                        "portal.fm_receipt_raw_material.lotnoqc", {"lot_number": "L-LEAD"})
        rcp_lead = _rec('Receipt:portal.fm_receipt:{"id":1}', "Receipt", "portal.fm_receipt",
                        {"received_date": "2025-07-10"})
        # Tier 3: same-PO single-date receipt
        lot_po = _rec('Lot:portal.fm_receipt_raw_material.lotnoqc:{"id":2}', "Lot",
                      "portal.fm_receipt_raw_material.lotnoqc", {"lot_number": "L-PO"})
        rl_po = _rec('ReceiptLine:portal.fm_receipt_raw_material:{"id":2}', "ReceiptLine",
                     "portal.fm_receipt_raw_material", {})
        pol = _rec('PurchaseOrderLine:p:{"id":2}', "PurchaseOrderLine", "portal.fm_po_item", {})
        po = _rec('PurchaseOrder:p:{"id":2}', "PurchaseOrder", "portal.fm_po", {})
        rcp_po = _rec('Receipt:portal.fm_receipt:{"id":2}', "Receipt", "portal.fm_receipt",
                      {"received_date": "2025-08-15"})
        # Tier 4b: FM packaging lot with YYDDD-N lot_number (24226-1 -> 2024-08-13)
        lot_pkg = _rec('Lot:portal.fm_receipt_packaging.lotnoqc:{"id":3}', "Lot",
                       "portal.fm_receipt_packaging.lotnoqc", {"lot_number": "24226-1"})
        # Negative test: raw-material lot with YYDDD-N lot_number and no lab_id is NOT parsed
        lot_raw_no_lab = _rec('Lot:portal.fm_receipt_raw_material.lotnoqc:{"id":4}', "Lot",
                              "portal.fm_receipt_raw_material.lotnoqc", {"lot_number": "24226-1"})

        rd = _TieredReader(
            records_by_type={
                "Product": {prod.object_id: prod},
                "Lot": {x.object_id: x for x in (lot_lead, lot_po, lot_pkg, lot_raw_no_lab)},
                "ReceiptLine": {rl_po.object_id: rl_po},
                "PurchaseOrderLine": {pol.object_id: pol},
                "PurchaseOrder": {po.object_id: po},
                "Receipt": {rcp_lead.object_id: rcp_lead, rcp_po.object_id: rcp_po},
            },
            links_by_type={
                "Lot.of_item": {
                    lot_lead.object_id: [(prod.object_id, "[]", "verified")],
                    lot_po.object_id: [(prod.object_id, "[]", "verified")],
                    lot_pkg.object_id: [(prod.object_id, "[]", "verified")],
                },
                "Lot.received_in": {
                    lot_lead.object_id: [(rcp_lead.object_id, "[]", "lead")],
                },
                "ReceiptLine.received_lot": {
                    rl_po.object_id: [(lot_po.object_id, "[]", "verified")],
                },
                "ReceiptLine.receives_line": {
                    rl_po.object_id: [(pol.object_id, "[]", "verified")],
                },
                "PurchaseOrderLine.line_of": {
                    pol.object_id: [(po.object_id, "[]", "verified")],
                },
                "Receipt.receives": {
                    rcp_po.object_id: [(po.object_id, "[]", "verified")],
                },
            },
        )
        rows = {r.objects[0]: r for r in bv.VIEWS["lots"].build(rd, self.AS_OF)}
        self.assertEqual(rows[lot_lead.object_id].values["received_date"], dt.date(2025, 7, 10))
        self.assertEqual(rows[lot_po.object_id].values["received_date"], dt.date(2025, 8, 15))
        self.assertEqual(rows[lot_pkg.object_id].values["received_date"], dt.date(2024, 8, 13))
        self.assertIsNone(rows[lot_raw_no_lab.object_id].values["received_date"])


class BatchesQualityTests(unittest.TestCase):
    AS_OF = dt.date(2026, 12, 2)

    def test_fm_batch_disambiguates_portal_stub_and_schedule_fallback(self):
        real_bulk = _rec('Product:portal.fm_bulk_product:{"id":87}', "Product",
                         "portal.fm_bulk_product", {"name": "Econocare Concentrate", "code": "PT-EC125SC"})
        bad_stub = _rec('Product:portal.app_product:{"id":"fm-fp-87"}', "Product",
                        "portal.app_product", {"name": "Wrong Finished Good", "code": "CG-109-87"})
        sched_prod = _rec('Product:portal.fm_bulk_product:{"id":99}', "Product",
                          "portal.fm_bulk_product", {"name": "Scheduled Bulk", "code": "PT-SB99"})

        # Batch 1: Portal + FM copies disagree on Product -> portal.fm_batch speaks as system of record
        b1_app = _rec('Batch:portal.app_batch_record:{"id":"app1"}', "Batch",
                      "portal.app_batch_record", {"batch_code": "BC-26001A", "scheduled_date": "2026-05-01"})
        b1_fm = _rec('Batch:portal.fm_batch:{"id":52}', "Batch",
                     "portal.fm_batch", {"batch_code": "BC-26001A"})
        # Batch 2: No Batch.makes_bulk link -> resolves via BatchSchedule (carrying schedule marks)
        b2 = _rec('Batch:portal.app_batch_record:{"id":"app2"}', "Batch",
                  "portal.app_batch_record", {"batch_code": "BC-26002B", "scheduled_date": "2026-05-02"})
        bs = _rec('BatchSchedule:portal.app_batch_schedule:{"id":"bs1"}', "BatchSchedule",
                  "portal.app_batch_schedule", {}, marks='["ops_only"]')

        rd = _TieredReader(
            records_by_type={
                "Product": {p.object_id: p for p in (real_bulk, bad_stub, sched_prod)},
                "Batch": {b.object_id: b for b in (b1_app, b1_fm, b2)},
                "BatchSchedule": {bs.object_id: bs},
            },
            links_by_type={
                "Batch.makes_bulk": {
                    b1_app.object_id: [(bad_stub.object_id, "[]", "verified")],
                    b1_fm.object_id: [(real_bulk.object_id, "[]", "verified")],
                },
                "BatchSchedule.for_batch_record": {
                    bs.object_id: [(b2.object_id, "[]", "verified")],
                },
                "BatchSchedule.for_bulk_product": {
                    bs.object_id: [(sched_prod.object_id, "[]", "verified")],
                },
            },
            clusters_by_type={
                "Batch": [bv.Thing([b1_app, b1_fm]), bv.Thing([b2])],
            },
        )

        rows = {r.values["batch_code"]: r for r in bv.VIEWS["batches"].build(rd, self.AS_OF)}
        self.assertEqual(rows["BC-26001A"].values["product"], "Econocare Concentrate")
        self.assertEqual(rows["BC-26001A"].values["item_code"], "PT-EC125SC")
        self.assertEqual(rows["BC-26002B"].values["product"], "Scheduled Bulk")
        self.assertEqual(rows["BC-26002B"].values["item_code"], "PT-SB99")
        self.assertIn('["ops_only"]', rows["BC-26002B"].marks)


class SupplierInvoicesAndPoQualityTests(unittest.TestCase):
    AS_OF = dt.date(2026, 12, 2)

    def test_supplier_invoices_and_balances_hydrate_document_number_from_sage_pk(self):
        v = _rec('RelSageApVendor:v:{"id":"CANA08"}', "RelSageApVendor", "gen.sage.ap_vendor",
                 {"vendname": "Canada Life", "vendorid": "CANA08", "idgrp": "DEF"})
        doc = _rec(
            'RelSageApOpenDocument:gen.sage.ap_open_document:{"_sage_pk":"CANA08|PREMIUM FEB/26"}',
            "RelSageApOpenDocument", "gen.sage.ap_open_document",
            {"idvend": "CANA08", "sage_pk": "CANA08      |PREMIUM FEB/26        ",
             "txttrxtype": "1", "dateinvc": "20260201", "dateinvcdu": "20260301",
             "amtduetc": "125.50", "amtinvctc": "125.50", "codecurn": "CAD", "swpaid": "0"},
        )
        rd = _TieredReader(
            records_by_type={
                "RelSageApOpenDocument": {doc.object_id: doc},
                "RelSageApVendor": {v.object_id: v},
            },
            links_by_type={
                "RelSageApOpenDocument.vendor": {doc.object_id: [(v.object_id, "[]", "verified")]},
            },
        )
        inv_rows = list(bv.VIEWS["supplier_invoices"].build(rd, self.AS_OF))
        bal_rows = list(bv.VIEWS["supplier_balances"].build(rd, self.AS_OF))
        self.assertEqual(len(inv_rows), 1)
        self.assertEqual(inv_rows[0].values["document_number"], "PREMIUM FEB/26")
        self.assertEqual(len(bal_rows), 1)
        self.assertEqual(bal_rows[0].values["document_number"], "PREMIUM FEB/26")

    def test_purchase_orders_hydrate_number_from_silver_and_receipt(self):
        fm_po = _rec('PurchaseOrder:portal.fm_generated_purchase_order:{"id":1262}',
                     "PurchaseOrder", "portal.fm_generated_purchase_order",
                     {"fm_generated_po_id": "1262", "order_date": "2019-07-04", "fm_status": "Cancel"})
        silver_po = _rec('RelSilverPurchaseOrders:gen.silver.purchase_orders:{"id":1262}',
                         "RelSilverPurchaseOrders", "gen.silver.purchase_orders",
                         {"po_number": "PO#B1237"})
        sage_po = _rec('PurchaseOrder:portal.sage_po_header:{"porhseq":"194970"}',
                       "PurchaseOrder", "portal.sage_po_header",
                       {"order_date": "2017-03-01", "sage_is_complete": "1"})
        rcpt = _rec('Receipt:portal.sage_po_receipt_header:{"id":147}',
                    "Receipt", "portal.sage_po_receipt_header",
                    {"po_reference": "PO10000022-USD"})

        rd = _TieredReader(
            records_by_type={
                "PurchaseOrder": {fm_po.object_id: fm_po, sage_po.object_id: sage_po},
                "RelSilverPurchaseOrders": {silver_po.object_id: silver_po},
                "Receipt": {rcpt.object_id: rcpt},
            },
            links_by_type={
                "Receipt.receives": {rcpt.object_id: [(sage_po.object_id, "[]", "verified")]},
            },
        )

        def _fake_purchase(rec: bv.Rec) -> bvs.Purchase:
            read = type("R", (), {
                "need": None, "promise": None,
                "status": type("S", (), {"cls": "closed", "reason": "cancelled", "code": None})(),
            })()
            return bvs.Purchase(
                thing=bv.Thing([rec]), read=read, verdict="neither", verdict_reason=None,
                days_late=None, marks=set(), lines=[], reads=bvs.Sources(), cols={},
            )

        fake_model = {"orders": {
            fm_po.object_id: _fake_purchase(fm_po),
            sage_po.object_id: _fake_purchase(sage_po),
        }}
        with mock.patch.object(bvs, "purchase_model", return_value=fake_model):
            rows = {r.objects[0]: r for r in bv.VIEWS["purchase_orders"].build(rd, self.AS_OF)}

        self.assertEqual(rows[fm_po.object_id].values["po_number"], "PO#B1237")
        self.assertEqual(rows[fm_po.object_id].values["supplier_po_number"], "PO#B1237")
        self.assertEqual(rows[sage_po.object_id].values["po_number"], "PO10000022-USD")
        self.assertEqual(rows[sage_po.object_id].values["supplier_po_number"], "PO10000022-USD")


if __name__ == "__main__":
    unittest.main()
