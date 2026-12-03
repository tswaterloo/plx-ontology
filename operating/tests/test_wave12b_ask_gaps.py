"""Regression tests for Wave 12B Part B Ask accuracy & hygiene fixes:
1. X-PLX-Machine-Ask: 1 header in tools/quality_walk.mjs
2. ASK-SQL-SAVE: presentation.polished preserves CURRENT_DATE & SQL statements byte-identical
3. ASK-WINDOW-AGG: ask_refs.one_aggregate_row ignores window aggregates (OVER (...))
4. ASK-HELD-MEM: search_whole.Gathered enforces byte cap and idle TTL
5. ask-custody-1203: po_lifecycle cards & routes key by canonical handle/party/system & fail closed
6. ONE-DEF shipments.required_date: shipments view carries covering submission's entered date
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace
import unittest

from operating import purchasing_loop as pl
from operating import search_whole as sw
from operating.pg import business_views as bv
from operating.pg import business_views_shipments as bvs
from operator_api import ask_refs, models as m, presentation, purchasing_routes as pr
from operator_api import record_state_tools as rst
from operator_api.tests.test_po_lifecycle_routes import BC, PORTAL, Backend

ROOT = Path(__file__).resolve().parents[2]


class MachineAskHeaderTests(unittest.TestCase):
    def test_quality_walk_sends_machine_ask_header(self):
        text = (ROOT / "tools" / "quality_walk.mjs").read_text(encoding="utf-8")
        self.assertIn('"X-PLX-Machine-Ask": "1"', text)


class AskSqlSavePolishedTests(unittest.TestCase):
    def test_polished_preserves_current_date_and_uppercase_sql_identifiers_in_cited_query(self):
        sql = (
            "SELECT customer, document_number, ROW_NUMBER() OVER (PARTITION BY customer ORDER BY due_date) AS rn, "
            "DATE_TRUNC('month', due_date) AS due_month, (CURRENT_DATE - due_date) AS days_overdue "
            "FROM customer_balances WHERE amount_due > 0 AND due_date < CURRENT_DATE "
            "AND status != 'TEST_CODE' AND created_at <= CURRENT_TIMESTAMP"
        )
        ans = m.AnswerPayload(
            answer_id="a-sql-save",
            conversation_id="c-sql-save",
            latency_ms=120,
            question="Which customers are overdue?",
            outcome="answered",
            direct_answer="Two invoices are overdue.",
            hidden=m.Hidden(count=0),
            freshness=m.Freshness(as_of="2026-12-03T12:00:00Z"),
            cited=[m.CitedTable(
                about="customer balances",
                columns=["customer", "CURRENT_STATUS", "days_overdue"],
                rows=[["Northstar", "LINE_NOT_INVOICED", "14"]],
                records=1,
                result="sql://0123456789abcdef0123",
                query=sql,
            )],
        )
        out = presentation.polished(ans)
        self.assertEqual(out.cited[0].query, sql)
        self.assertNotIn("current date", out.cited[0].query)
        self.assertNotIn("row number", out.cited[0].query)
        self.assertNotIn("date trunc", out.cited[0].query)
        self.assertEqual(out.cited[0].columns, ["customer", "CURRENT_STATUS", "days_overdue"])
        self.assertEqual(out.cited[0].rows, [["Northstar", "LINE_NOT_INVOICED", "14"]])


class AskWindowAggregateTests(unittest.TestCase):
    def test_window_aggregates_are_not_single_row_aggregates(self):
        self.assertIn("plx.projects", ask_refs.EVIDENCE_TOOLS)
        self.assertFalse(ask_refs.one_aggregate_row({}, {"sql": "SELECT count(*) OVER () FROM sales_orders"}))
        self.assertFalse(ask_refs.one_aggregate_row(
            {}, {"sql": "SELECT sum(value) OVER (PARTITION BY customer ORDER BY order_date) FROM sales_orders"}))
        self.assertFalse(ask_refs.one_aggregate_row(
            {}, {"sql": "SELECT count(*) OVER w, max(order_date) OVER w FROM sales_orders"}))
        self.assertTrue(ask_refs.one_aggregate_row(
            {}, {"sql": "SELECT count(*), sum(value) FROM sales_orders"}))
        self.assertFalse(ask_refs.one_aggregate_row(
            {}, {"sql": "SELECT customer, count(*) FROM sales_orders GROUP BY customer"}))


class SearchWholeMemoryCapTests(unittest.TestCase):
    def test_gathered_enforces_byte_cap_and_idle_ttl(self):
        now = [1000.0]
        held = sw.Gathered(most=64, max_bytes=300, ttl_seconds=60.0, clock=lambda: now[0])

        id1 = held.keep({"payload": "a" * 160})
        self.assertIsNotNone(held.get(id1))

        # Second large entry pushes total > 300 bytes -> id1 evicted
        id2 = held.keep({"payload": "b" * 160})
        self.assertIsNone(held.get(id1))
        self.assertIsNotNone(held.get(id2))

        # Idle refresh via get() keeps id2 alive past initial 60s
        now[0] = 1040.0
        self.assertIsNotNone(held.get(id2))
        now[0] = 1090.0
        self.assertIsNotNone(held.get(id2))

        # Idle past ttl_seconds expires id2
        now[0] = 1151.0
        self.assertIsNone(held.get(id2))


class PoCardIdentityFailClosedTests(unittest.TestCase):
    def _reader(self):
        return SimpleNamespace(
            key="r",
            session=SimpleNamespace(principals=["box-ross"], identities=[], subject_oid=None, view_as=True),
        )

    def test_state_cards_carry_canonical_handle_supplier_and_system(self):
        ev = [{
            "type": "tool_call",
            "name": "plx.po_lifecycle",
            "arguments": {"po": "100109"},
            "result": json.dumps({
                "ok": True,
                "found": 1,
                "pos": [{
                    "po_number": "PO100109",
                    "supplier": "Harbor Chemicals",
                    "handle": "bc://prod/purchaseOrders/100109@v1",
                }],
            }),
        }]
        self.assertEqual(rst.state_cards(ev), [{
            "kind": "po_lifecycle",
            "ref": "PO100109",
            "handle": "bc://prod/purchaseOrders/100109@v1",
            "supplier": "Harbor Chemicals",
            "system": "bc",
        }])

    def test_lifecycle_report_fails_closed_when_canonical_handle_or_party_is_excluded(self):
        backend = Backend()
        # Same number "5950" exists in Portal (PORTAL handle), NOT in BC or for another supplier
        found_portal = pr.lifecycle_report(backend, self._reader(), "5950", handle=PORTAL)
        self.assertEqual([i.po_handle for i in found_portal.items], [PORTAL])

        # Excluded/pilot BC handle under same PO number must NOT fall back to the Portal PO
        excluded_bc = pr.lifecycle_report(
            backend, self._reader(), "5950",
            handle="bc://prod/purchaseOrders/excluded-pilot@v1",
            supplier="Other Vendor",
            system="bc",
        )
        self.assertEqual(excluded_bc.items, ())

        # Wrong supplier or wrong system also fails closed
        wrong_sup = pr.lifecycle_report(backend, self._reader(), "5950", supplier="Nonexistent Supplier")
        self.assertEqual(wrong_sup.items, ())
        wrong_sys = pr.lifecycle_report(backend, self._reader(), "5950", system="bc")
        self.assertEqual(wrong_sys.items, ())
        self.assertEqual(pl._system_of_handle(BC), {"bc"})


class ShipmentsCoveringRequiredDateTests(unittest.TestCase):
    def test_shipments_carries_covering_submission_required_date_like_sales_orders(self):
        from operating.pg.business_views import Cell, Rec

        def make_rec(oid: str, binding: str, props: dict[str, object]) -> Rec:
            h = f"api://{binding}/{oid}"
            cells = {
                k: [Cell(value=v, num=None, currency=None, field_path=f"row.{k}",
                         rank=1, marks="[]", handle=h, unit=None, tax_basis=None, lineage=None)]
                for k, v in props.items()
            }
            return Rec(object_id=oid, object_type=oid.split(":")[0], binding=binding,
                       audience_key="k", handles={h: "[]"}, lineages={}, cells=cells)

        cust_oid = "Customer:portal.sage_ar_customer:c1"
        sub_oid = "SalesOrder:portal.app_sales_order:sub1"
        ord_oid = "SalesOrder:portal.sage_oe_order_header:ord1"
        sh_oid = "Shipment:portal.sage_oe_shipment_header:sh1"

        cust_rec = make_rec(cust_oid, "portal.sage_ar_customer", {"name": "Harbor Hotels"})
        # Covering submission holds no customer_po of its own and names range PO900..PO903 ("PO900-03")
        sub_rec = make_rec(sub_oid, "portal.app_sales_order", {
            "order_number": "PO900-03",
            "order_date": "2026-10-01",
            "required_date": "2026-11-10",
        })
        # Individual order has own-day entry default (required_date == order_date) -> covered_by sub1!
        ord_rec = make_rec(ord_oid, "portal.sage_oe_order_header", {
            "order_number": "OR-901",
            "customer_po": "PO901",
            "order_date": "2026-10-05",
            "required_date": "2026-10-05",
        })
        sh_rec = make_rec(sh_oid, "portal.sage_oe_shipment_header", {
            "shipment_number": "SH-901",
            "ship_date": "2026-11-08",
        })

        class _FakeReader:
            def memo(self, key, fn):
                return fn()

            def records(self, obj_type, props):
                if obj_type == "Shipment":
                    return {sh_oid: sh_rec}
                if obj_type == "SalesOrder":
                    return {sub_oid: sub_rec, ord_oid: ord_rec}
                if obj_type == "Customer":
                    return {cust_oid: cust_rec}
                return {}

            def clusters(self, obj_type, recs):
                return [bv.Thing(members=(r,)) for r in recs.values()]

            def linked(self, link_type, src, dst, *args, **kwargs):
                if link_type == bvs.SHIPMENT_ORDER_LINK:
                    return {sh_oid: [(ord_oid, "[]")]}
                if link_type == bv.ORDER_LINK:
                    return {sub_oid: [(cust_oid, "[]")], ord_oid: [(cust_oid, "[]")]}
                return {}

        rows = list(bvs._shipments(_FakeReader(), dt.date(2026, 11, 20)))
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row.values["order_number"], "OR-901")
        self.assertEqual(row.values["required_date"], dt.date(2026, 11, 10))
        self.assertIsNone(row.values["required_date_note"])
        self.assertTrue(row.values["on_time"])
        self.assertEqual(row.values["days_late"], -2)
        # Lineage preserves covering submission's record for ACL enforcement
        self.assertIn(sub_oid, row.col_reads["required_date"])


if __name__ == "__main__":
    unittest.main()
