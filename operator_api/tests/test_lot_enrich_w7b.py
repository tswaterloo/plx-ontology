"""Regression tests for Wave 7B Lot enrichment (Product name & Received date from biz_page.lots)."""
from __future__ import annotations

import datetime
import unittest
from decimal import Decimal

from operating import page_reads
from operator_api import models as m
from operator_api.page_core import lot_enrich


class _FakeBackend:
    def _source(self, view, handle, *, fields=None):
        return m.Source(system="Portal", handle=handle, label="Portal", fields=dict(fields or {}))


class _FakeView:
    def __init__(self, rows: list[dict]):
        self._rows = rows
        self.calls: list[tuple[str, dict]] = []

    def _call(self, tool_name: str, arguments: dict):
        self.calls.append((tool_name, arguments))
        if tool_name == page_reads.TOOL_NAME:
            reads = arguments.get("reads") or []
            out = {}
            for req in reads:
                if req.get("name") == "lot_by_handle_or_number":
                    cols = list(self._rows[0].keys()) if self._rows else [
                        "lot_number", "product", "item_code", "received_date", "handle",
                    ]
                    out["lot_by_handle_or_number"] = {
                        "columns": cols,
                        "rows": [[r.get(c) for c in cols] for r in self._rows],
                    }
            return {"reads": out}
        return {}


class LotEnrichTests(unittest.TestCase):
    def test_lot_by_handle_or_number_query_registered(self):
        self.assertIn("lot_by_handle_or_number", page_reads.QUERIES)
        q = page_reads.QUERIES["lot_by_handle_or_number"]
        self.assertEqual(q.params, ("handle", "lot_number"))
        self.assertIn("FROM lots", q.sql)
        self.assertIn("received_date", q.sql)
        self.assertIn("product", q.sql)

    def test_lot_enrich_adds_product_and_received_date_and_upgrades_related_product(self):
        handle = "api://public.receipt_raw_material/%7B%22id%22%3A9001%7D@v1"
        view = _FakeView([{
            "lot_number": "1009828033",
            "product": "Botanical Essence 100",
            "item_code": "R-9001",
            "qc_status": "Quarantine",
            "on_hold": True,
            "expiry_date": datetime.date(2028, 4, 20),
            "received_date": datetime.date(2026, 12, 2),
            "receipt_number": None,
            "lab_id": "26336-2",
            "product_handle": "api://public.app_product/p1",
            "receipt_handle": None,
            "source_systems": "filemaker",
            "handle": handle,
            "withheld": [],
        }])
        bk = _FakeBackend()
        existing = [
            m.Fact(
                text="Expiry date: 2028-04-20",
                sources=[bk._source(view, handle, fields={"expiry_date": "2028-04-20"})],
            ),
            m.Fact(
                text="Lot number: 1009828033",
                sources=[bk._source(view, handle, fields={"lot_number": "1009828033"})],
            ),
            m.Fact(
                text="QC status: Quarantine",
                sources=[bk._source(view, handle, fields={"qc_status": "Quarantine"})],
            ),
        ]
        related = [
            m.ObjectRef(
                object_id="Product:portal.app_product:p1",
                type="Product",
                label="R-9001",
                open_url="/object/Product/Product%3Aportal.app_product%3Ap1",
            ),
        ]
        values = [
            {"property": "lot_number", "value": "1009828033", "citation": {"l1_handle": handle}},
        ]

        out = lot_enrich(bk, view, "Lot 1009828033", values, existing, related=related)

        texts = [f.text for f in out]
        self.assertIn("Product: Botanical Essence 100 (R-9001)", texts)
        self.assertIn("Received date: Dec 2, 2026", texts)
        self.assertEqual(related[0].label, "Botanical Essence 100 (R-9001)")
        prod_fact = next(f for f in out if f.text.startswith("Product:"))
        rcvd_fact = next(f for f in out if f.text.startswith("Received date:"))
        self.assertEqual(prod_fact.sources[0].fields, {"product": "Botanical Essence 100 (R-9001)"})
        self.assertEqual(rcvd_fact.sources[0].fields, {"received_date": "Dec 2, 2026"})

    def test_lot_enrich_fails_closed_when_lot_number_is_ambiguous_without_handle_match(self):
        view = _FakeView([
            {
                "lot_number": "SHARED-LOT",
                "product": "Formula Alpha",
                "item_code": "R-100",
                "received_date": datetime.date(2026, 11, 1),
                "handle": "api://public.receipt_raw_material/1",
            },
            {
                "lot_number": "SHARED-LOT",
                "product": "Formula Beta",
                "item_code": "R-200",
                "received_date": datetime.date(2026, 11, 5),
                "handle": "api://public.receipt_raw_material/2",
            },
        ])
        bk = _FakeBackend()
        existing = [m.Fact(text="Lot number: SHARED-LOT", sources=[])]
        out = lot_enrich(bk, view, "Lot SHARED-LOT", [{"property": "lot_number", "value": "SHARED-LOT"}], existing)
        self.assertEqual([f.text for f in out], ["Lot number: SHARED-LOT"])


if __name__ == "__main__":
    unittest.main()


class LotStateAndRemainingAreSaidOrWithheld(unittest.TestCase):
    HANDLE = "api://public.receipt_raw_material/%7B%22id%22%3A9002%7D@v1"

    def facts(self, **over):
        row = {"lot_number": "L-1", "product": None, "item_code": None, "qc_status": "Released",
               "status": "released", "status_reason": None, "remaining_quantity": None,
               "remaining_unit": None, "expiry_date": None, "received_date": None,
               "handle": self.HANDLE, "withheld": [], **over}
        bk, view = _FakeBackend(), _FakeView([row])
        values = [{"property": "lot_number", "value": "L-1", "citation": {"l1_handle": self.HANDLE}}]
        return [f.text for f in lot_enrich(bk, view, "Lot L-1", values, [])]

    def test_a_remaining_quantity_no_ledger_states_is_not_stated(self):
        self.assertIn("Remaining: Not stated", self.facts())
        self.assertIn("Remaining: 410 KG", self.facts(remaining_quantity=Decimal("410.0"), remaining_unit="KG"))

    def test_a_masked_remaining_quantity_or_state_reads_withheld_never_not_stated(self):
        got = self.facts(status=None, remaining_quantity=None, withheld=["status", "remaining_quantity"])
        self.assertIn("Remaining: Withheld (not shared with your account)", got)
        self.assertIn("Lot state: Withheld (not shared with your account)", got)
        self.assertNotIn("Remaining: Not stated", got)
        # a state QC does not state (empty, not masked) says nothing, as before
        self.assertFalse([t for t in self.facts(status=None) if t.startswith("Lot state")])

