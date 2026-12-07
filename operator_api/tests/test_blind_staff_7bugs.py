"""Targeted unit tests for the 7 backend record, search, and directory bugs exposed
by blind staff testing (PO 106001 value + chase draft, SalesInvoice lines/AR + Customer
Last invoices SH* filter, SalesOrder own-stage & timeline isolation/dedup, Batch full view
units/order/hold reason, OData & formatter leaks, Cmd+K suggest ranking & batch search,
and View-As external exclusion & multi-domain deduplication)."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
import unittest
from unittest import mock

from operating import page_reads, record_lists
from operator_api import backend as bmod
from operator_api import home_needs, models as m, page_parts, page_sql, presentation, proposals, suggest, view_as as va
from operator_api.backend_serving import ServingMixin
from operator_api.page_core import clean_text
from operator_api.serving import record_words
from operator_api.workspace import object_workspace as ow


class _FakeBackend:
    def __init__(self, today: dt.date = dt.date(2026, 11, 30)):
        self._today = today

    def today(self) -> dt.date:
        return self._today

    def _source(self, view, handle: str, *, fields=None, openable: bool = True) -> m.Source:
        return m.Source(
            system="Sage" if "sage." in handle else ("BC" if handle.startswith("bc://") else "Portal"),
            handle=handle,
            label=record_words(handle),
            open_url=f"/source?handle={handle}",
            fields=dict(fields or {}),
        )

    def _conflicts(self, view, raw, label):
        return []

    def freshness(self, page=None, handles=None):
        return m.Freshness(as_of="2026-11-30T00:00:00Z")


class _FakeView:
    def __init__(self, responses=None):
        self.responses = dict(responses or {})
        self.calls = []

    class _Ctx:
        def __enter__(self):
            return None

        def __exit__(self, *a):
            return False

    def _request(self):
        return self._Ctx()

    def _call(self, tool: str, args: dict):
        self.calls.append((tool, args))
        key = (tool, args.get("object_id") or args.get("from"))
        if key in self.responses:
            val = self.responses[key]
            return val(args) if callable(val) else val
        if tool in self.responses:
            val = self.responses[tool]
            return val(args) if callable(val) else val
        return {}


class Bug1LatePoValueAndChaseDraftTests(unittest.TestCase):
    def test_late_po_uses_lines_total_when_header_missing_or_zero(self):
        row = {
            "handle": "bc://production/cid/purchaseOrders/po-106001",
            "po_number": "106001",
            "supplier": "Acme Packaging",
            "requested_date": dt.date(2026, 11, 10),
            "days_late": 20,
            "total": None,
            "total_currency": None,
            "lines_total": Decimal("1993.33"),
            "lines_total_currency": "CAD",
            "withheld": [],
        }
        got = page_sql.late_po(row, {})
        self.assertIsNotNone(got.amount)
        self.assertEqual(got.amount.amount, "1993.33")
        self.assertEqual(got.amount.currency, "CAD")

        # Zero header total also falls back to positive lines_total
        row_zero = {**row, "total": Decimal("0.00"), "total_currency": "CAD"}
        got_zero = page_sql.late_po(row_zero, {})
        self.assertIsNotNone(got_zero.amount)
        self.assertEqual(got_zero.amount.amount, "1993.33")
        self.assertEqual(got_zero.amount.currency, "CAD")

        # Header total with missing currency inherits lines_total_currency
        row_no_ccy = {**row, "total": Decimal("1993.33"), "total_currency": None}
        got_no_ccy = page_sql.late_po(row_no_ccy, {})
        self.assertIsNotNone(got_no_ccy.amount)
        self.assertEqual(got_no_ccy.amount.amount, "1993.33")
        self.assertEqual(got_no_ccy.amount.currency, "CAD")

        # Column ACL: withheld total stays hidden
        row_withheld = {**row, "withheld": ["total"]}
        got_withheld = page_sql.late_po(row_withheld, {})
        self.assertIsNone(got_withheld.amount)

    def test_late_family_sql_selects_lines_total_fallback(self):
        for name in ("late_po_list", "alerts_late_po_list", "late_po_stale_list"):
            sql = page_reads.QUERIES[name].sql
            self.assertIn("lines_total", sql, name)
            self.assertIn("lines_total_currency", sql, name)
            self.assertIn("purchase_order_lines", sql, name)

    def test_chase_draft_uses_line_facts_and_never_says_which_lines_are_late(self):
        src = m.Source(system="BC", handle="bc://production/cid/purchaseOrderLines/1",
                       label="BC purchase order line", open_url="/source?handle=x")
        trail = m.EvidenceTrail(
            kind="purchase_order",
            title="PO 106001",
            trails=[m.PoTrail(
                subject=m.ObjectRef(object_id="PurchaseOrder:bc.purchase_orders:106001",
                                    type="PurchaseOrder", label="PO 106001", open_url="/object/PurchaseOrder/106001"),
                state="late",
                steps=[m.TrailStep(kind="due_date", title="Needed by 2026-11-10",
                                   check="read_from_record", source=src)],
            )],
        )
        page = m.ObjectPage(
            object_id="PurchaseOrder:bc.purchase_orders:106001",
            type="PurchaseOrder",
            label="PO 106001",
            summary="Late PO",
            status=m.ObjectStatus(state="late", text="Late"),
            facts=[
                m.Fact(text="Line 1: 500ml Pump Bottle · 1000 EA × $1.00 CAD · $1,000.00 CAD", sources=[src]),
                m.Fact(text="Line 2: Foil Lid · 993.33 EA × $1.00 CAD · $993.33 CAD", sources=[src]),
            ],
            late_lines=[m.LateLine(line="PO number: 106001", sources=[src])],
            trail=trail,
            freshness=m.Freshness(as_of="2026-11-30T00:00:00Z"),
        )
        out = proposals.for_page(page)
        self.assertEqual(len(out), 1)
        chase = out[0]
        self.assertNotIn("Which lines are late", chase.missing)
        line_figs = [f for f in chase.figures if f.label == "Late line"]
        self.assertEqual(len(line_figs), 2)
        self.assertIn("500ml Pump Bottle", line_figs[0].value)

    def test_po_open_late_lines_states_nothing_from_raw_cards_when_the_view_is_unavailable(self):
        po_oid = "PurchaseOrder:bc.purchase_orders:106001"
        l1 = "PurchaseOrderLine:bc.purchase_order_lines:1"
        l2 = "PurchaseOrderLine:bc.purchase_order_lines:2"
        l_done = "PurchaseOrderLine:bc.purchase_order_lines:3"
        view = _FakeView({
            ("plx.around", po_oid): lambda a: (
                {"objects": [{"object_id": l1}, {"object_id": l2}, {"object_id": l_done}]}
                if a["path"][0]["link_type"] == "PurchaseOrderLine.line_of"
                else {"objects": []}
            ),
            ("plx.object", l1): {"values": [
                {"property": "description", "value": "500ml Bottle", "citation": {"l1_handle": "bc://prod/cid/purchaseOrderLines/1"}},
                {"property": "ordered_quantity", "value": "1000", "citation": {"l1_handle": "bc://prod/cid/purchaseOrderLines/1"}},
                {"property": "uom", "value": "EA", "citation": {"l1_handle": "bc://prod/cid/purchaseOrderLines/1"}},
                {"property": "expected_date", "value": "2026-11-10", "citation": {"l1_handle": "bc://prod/cid/purchaseOrderLines/1"}},
            ]},
            ("plx.object", l2): {"values": [
                {"property": "description", "value": "Foil Lid", "citation": {"l1_handle": "bc://prod/cid/purchaseOrderLines/2"}},
                {"property": "ordered_quantity", "value": "500", "citation": {"l1_handle": "bc://prod/cid/purchaseOrderLines/2"}},
                {"property": "expected_date", "value": "2026-11-15", "citation": {"l1_handle": "bc://prod/cid/purchaseOrderLines/2"}},
            ]},
            ("plx.object", l_done): {"values": [
                {"property": "description", "value": "Already Received", "citation": {"l1_handle": "bc://prod/cid/purchaseOrderLines/3"}},
                {"property": "ordered_quantity", "value": "100", "citation": {"l1_handle": "bc://prod/cid/purchaseOrderLines/3"}},
                {"property": "received_quantity", "value": "100", "citation": {"l1_handle": "bc://prod/cid/purchaseOrderLines/3"}},
                {"property": "expected_date", "value": "2026-11-01", "citation": {"l1_handle": "bc://prod/cid/purchaseOrderLines/3"}},
            ]},
        })
        lines = bmod._po_open_late_lines(_FakeBackend(), view, po_oid)
        # the view is unavailable here: the raw cards' received quantities and dates (a migrated
        # copy's own figures) are never read as a second answer; the figure is unavailable
        self.assertEqual(lines, [])


class Bug2SalesInvoiceAndCustomerLastInvoicesTests(unittest.TestCase):
    def test_a_list_says_what_its_default_scope_leaves_out_beside_the_count(self):
        note = record_lists.left_out_note(75138, [("quotes", 1500), ("pilot", 142), ("test", 40)], True)
        self.assertEqual(note, "75,138 shown; 1,500 quotes, 142 pilot, 40 test not shown "
                               "(the Show filter includes them).")
        self.assertIsNone(record_lists.left_out_note(5, [], True))
        self.assertTrue(record_lists.left_out_note(0, [], False).startswith("Nothing on record"))

    def test_still_owed_blank_for_a_reader_who_cannot_read_it_says_unknown_not_zero(self):
        shown = record_lists.invoices_note([{"remaining": Decimal("0")}, {"remaining": Decimal("5")}])
        self.assertNotIn("not 0", shown)
        hidden = record_lists.invoices_note([{"remaining": Decimal("0")}, {"remaining": None}])
        self.assertIn("Blank where it is not known (no receivable held, or you may not read it): not 0.", hidden)
        self.assertEqual(record_lists.invoices_note([]), "No invoices.")

    def test_the_invoice_page_read_carries_remaining(self):
        sql = page_reads.QUERIES["sales_invoice_by_number"].sql
        self.assertIn("remaining, remaining_currency", sql)

    def test_customer_invoices_query_has_no_number_pattern(self):
        # an SH-numbered invoice is a real Sage invoice (it is in AR with its balance): no prefix rule
        sql = page_reads.QUERIES["customer_invoices"].sql
        self.assertNotIn("SH[0-9]", sql)
        self.assertIn("remaining, remaining_currency", sql)   # the view carries it per invoice

    def test_customer_account_shows_sh_numbered_invoice(self):
        fake_rows = {
            "customer_accounts": [{"name": "Three Ships", "customer_code": "TS01", "handle": "h:c1", "withheld": []}],
            "customer_chain_size": [{"accounts": 1}],
            "customer_open_orders": [],
            "customer_open_totals": [],
            "customer_owed": [],
            "customer_invoices": [
                {"invoice_number": "SH1000086136", "invoice_date": dt.date(2026, 11, 20), "handle": "h:sh1", "withheld": []},
                {"invoice_number": "IN1000180904", "invoice_date": dt.date(2026, 11, 18), "total": Decimal("500.00"),
                 "total_currency": "CAD", "handle": "h:in1", "withheld": []},
            ],
            "customer_sales_years": [],
            "views_as_of": [],
        }
        with mock.patch.object(page_sql, "read", return_value=(fake_rows, {})):
            page = page_sql.account(_FakeBackend(), object(), "customer", handle="h:c1")
        inv_sec = next(s for s in page.sections if s.key == "invoices")
        nums = [r[0].text for r in inv_sec.rows]
        self.assertEqual(nums, ["SH1000086136", "IN1000180904"])

    def test_sales_invoice_renders_lines_related_labels_and_ar_status(self):
        inv_oid = "SalesInvoice:sage.oe_invoice_header:IN1000180904"
        line_oid = "SalesInvoiceLine:sage.oe_invoice_detail:1"
        ar_oid = "RelSageArOpenDocument:sage.arobl:1"
        view = _FakeView({
            ("plx.object", line_oid): {"object": {"object_id": line_oid, "object_type": "SalesInvoiceLine"}, "values": [
                {"property": "sage_item_code", "value": "FG-100", "citation": {"l1_handle": "api://sage.oe_invoice_detail/1"}},
                {"property": "description", "value": "Vitamin C Serum", "citation": {"l1_handle": "api://sage.oe_invoice_detail/1"}},
                {"property": "invoiced_quantity", "value": "100", "unit": "EA", "citation": {"l1_handle": "api://sage.oe_invoice_detail/1"}},
                {"property": "unit_price", "value": "4.50", "citation": {"l1_handle": "api://sage.oe_invoice_detail/1"}},
                {"property": "extended_amount", "value": "450.00", "citation": {"l1_handle": "api://sage.oe_invoice_detail/1"}},
            ]},
            ("plx.object", ar_oid): {"object": {"object_id": ar_oid, "object_type": "RelSageArOpenDocument"}, "values": [
                {"property": "due_date", "value": "2026-11-20", "citation": {"l1_handle": "api://sage.arobl/1"}},
                {"property": "amount_due", "value": "450.00", "citation": {"l1_handle": "api://sage.arobl/1"}},
                {"property": "swpaid", "value": "0", "citation": {"l1_handle": "api://sage.arobl/1"}},
            ]},
        })
        raw_page = {
            "object_id": inv_oid,
            "card": {
                "object": {"object_id": inv_oid, "object_type": "SalesInvoice", "display": "IN1000180904"},
                "values": [
                    {"property": "invoice_number", "value": "IN1000180904", "citation": {"l1_handle": "api://sage.oe_invoice_header/1"}},
                    {"property": "currency", "value": "CAD", "citation": {"l1_handle": "api://sage.oe_invoice_header/1"}},
                    {"property": "total_amount", "value": "450.00", "citation": {"l1_handle": "api://sage.oe_invoice_header/1"}},
                ],
            },
            "around": {"hops": [
                {"link_type": "SalesInvoiceLine.line_of", "direction": "reverse",
                 "result": {"objects": [{"object_id": line_oid, "object_type": "SalesInvoiceLine", "display": None}]}},
                {"link_type": "RelSageArOpenDocument.sales_invoice", "direction": "reverse",
                 "result": {"objects": [{"object_id": ar_oid, "object_type": "RelSageArOpenDocument", "display": "IN1000180904"}]}},
            ]},
            "answers": {},
            "timeline": {"events": []},
            "documents": {"result": {"documents": []}},
        }
        model = bmod._page_model(_FakeBackend(), view, raw_page)
        fact_texts = [f.text for f in model.facts]
        self.assertTrue(any("Line 1: FG-100 - Vitamin C Serum" in t and "$450.00 CAD" in t for t in fact_texts), fact_texts)
        self.assertTrue(any(t.startswith("Due date: Nov 20, 2026") for t in fact_texts), fact_texts)
        self.assertTrue(any(t.startswith("Remaining amount: 450.00 CAD") for t in fact_texts), fact_texts)
        self.assertTrue(any("Payment status: Overdue (10 days)" in t for t in fact_texts), fact_texts)
        line_ref = next(r for r in model.related if r.object_id == line_oid)
        self.assertNotEqual(line_ref.label, "Sales invoice line")
        self.assertIn("Vitamin C Serum", line_ref.label)


class Bug3SalesOrderOwnStageAndTimelineTests(unittest.TestCase):
    def test_sales_order_never_lists_sales_order_as_not_known_yet(self):
        card = {"object": {"object_id": "SalesOrder:sage.oe_order_header:OR1000154498",
                           "object_type": "SalesOrder", "display": "OR1000154498"}}
        process = {
            "status": "read",
            "result": {
                "process": "order_to_cash",
                "stages": [
                    {"stage": "sales_order", "missing": {"state": "unknown"}, "reading": {"kind": "not_decided"}},
                    {"stage": "manufacturing_order", "missing": {"state": "unknown"}, "reading": {"kind": "not_decided"}},
                    {"stage": "pick_list", "missing": {"state": "unknown"}, "reading": {"kind": "not_decided"}},
                ],
            },
        }
        ans = ow.object_answers(card, {"hops": []}, process)
        text = presentation.status_words(ans["missing"]["text"])
        self.assertNotIn("sales order", text.lower())
        self.assertIn("manufacturing order", text.lower())

    def test_hop_with_timeline_skips_customer_timeline_for_sales_order(self):
        calls = []

        def fake_call(tool, args):
            calls.append((tool, args))
            if tool == "plx.around":
                return {"set": "set:cust1", "objects": [{"object_id": "Customer:sage.ar_customer:TS", "object_type": "Customer"}]}
            return {"events": [{"event_id": "e1", "occurred_at": "2019-01-01", "event_type": "order.created"}]}

        res, tl = ow._hop_with_timeline(
            "SalesOrder:sage.oe_order_header:OR1000154498",
            {"link_type": "SalesOrder.ordered_by", "direction": "forward"},
            fake_call,
            skip_timeline=ow._skip_hop_timeline("SalesOrder", {"link_type": "SalesOrder.ordered_by", "direction": "forward"}),
        )
        self.assertIsNone(tl)
        self.assertFalse(any(t == "plx.timeline" for t, _ in calls))

    def test_timeline_deduplicates_repeated_timestamps_and_events(self):
        ev = lambda i: {
            "event_id": f"ev-{i}",
            "occurred_at": "2024-03-05T10:00:00Z",
            "event_type": "sales_order.updated",
            "objects": [{"object_id": "SalesOrder:sage.oe_order_header:OR1000154498"}],
        }
        merged = ow._timeline_of([("object", {"events": [ev(i) for i in range(9)]})])
        self.assertEqual(len(merged["events"]), 1)

        page = m.ObjectPage.model_construct(
            object_id="SalesOrder:sage.oe_order_header:OR1000154498",
            timeline=[
                m.TimelineEvent(at="2024-03-05", system="Sage", title="Updated")
                for _ in range(9)
            ],
        )
        page_parts.label_timeline(_FakeView(), page, {}, {}, [{} for _ in range(9)])
        self.assertEqual(len(page.timeline), 1)


class Bug4BatchFullViewTests(unittest.TestCase):
    def test_batch_page_preserves_kg_units_linked_sales_order_and_hold_reason(self):
        fake_rows = {
            "batch": [{
                "batch_code": "BC-26280B",
                "lot_number": "26280B",
                "product": "Vitamin C Bulk",
                "item_code": "BLK-VC-01",
                "status": "Realized",
                "quality_status": "On-Hold",
                "on_hold": True,
                "planned_quantity": Decimal("800"),
                "produced_quantity": Decimal("792.5"),
                "planned_quantity_unit": "kg",
                "produced_quantity_unit": "kg",
                "order_list": "OR1000152905",
                "hold_reason": "Awaiting micro plate count clearance",
                "handle": "api://public.app_batch/1",
                "withheld": [],
            }],
            "views_as_of": [],
        }
        with mock.patch.object(page_sql, "read", return_value=(fake_rows, {})):
            bp = page_sql.batch(_FakeBackend(), object(), "api://public.app_batch/1")
        by_label = {f.label: f.value for f in bp.facts}
        self.assertEqual(by_label["Planned"].number, "800 kg")
        self.assertEqual(by_label["Produced"].number, "792.5 kg")
        self.assertEqual(by_label["Sales order"].text, "OR1000152905")
        self.assertEqual(by_label["Hold reason"].text, "Awaiting micro plate count clearance")

    def test_card_facts_preserves_outer_unit_and_skips_blank_xml_value(self):
        page = {
            "object_id": "Batch:portal.app_batch:BC-26280B",
            "card": {
                "object": {"object_id": "Batch:portal.app_batch:BC-26280B", "object_type": "Batch", "display": "BC-26280B"},
                "values": [
                    {"property": "planned_quantity", "value": 800, "unit": "kg",
                     "citation": {"l1_handle": "api://public.app_batch/1"}},
                    {"property": "produced_quantity", "value": 792.5, "unit": "kg",
                     "citation": {"l1_handle": "api://public.app_batch/1"}},
                    {"property": "bc_blocked", "value": "_x0020_",
                     "citation": {"l1_handle": "bc://prod/cid/items/1"}},
                ],
            },
            "around": {"hops": []},
        }
        _lbl, facts, _vals, _ccy = bmod.card_facts(_FakeBackend(), _FakeView(), page)
        texts = [f.text for f in facts]
        self.assertIn("Planned quantity: 800 kg", texts)
        self.assertIn("Produced quantity: 792.5 kg", texts)
        self.assertIn("Blocked (BC): No", texts)
        self.assertFalse(any("_x0020_" in t for t in texts))


class Bug5FormatterLeaksTests(unittest.TestCase):
    def test_odata_xml_escape_and_stutters_and_acronyms(self):
        self.assertEqual(presentation.value_words("bc_blocked", "_x0020_", None), "No")
        self.assertEqual(presentation.value_words("status", "Sales_x0020_Order", None), "Sales Order")
        self.assertEqual(record_words("api://sage.sage_order/123"), "Sage order")
        self.assertEqual(record_words("bc://production/ca41a27f-809d-f111-8072-6045bd5bf768/bcPurchaseOrders/1"),
                         "BC purchase order")
        self.assertEqual(presentation.shown_words("Sage Sage order"), "Sage order")
        self.assertEqual(presentation.shown_words("Sources: BC BC Purchase order"), "Sources: BC Purchase order")
        self.assertEqual(presentation.shown_words("Bc invoiced: 12"), "BC invoiced: 12")
        self.assertEqual(presentation._plain_words("bc_invoiced: 12"), "BC invoiced: 12")
        self.assertEqual(clean_text("Sources: BC BC Purchase order"), "Sources: BC Purchase order")

    def test_singular_plural_zero_order_grammar(self):
        with open("operator_api/page_parts.py", encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("{'holds' if n == 1 else 'hold'}", src)
        self.assertIn("{'adds' if n == 1 else 'add'}", src)

    def test_waiting_topic_not_parsed_as_person_name(self):
        title, body, person, label = home_needs._clean_waiting_title_and_line(
            "Waiting for vendors' feedback on volume discount requests", "", None
        )
        self.assertIsNone(person)
        self.assertEqual(label, "Waiting on reply")
        self.assertIn("feedback", title.lower())


class Bug6SuggestRankingAndBatchTests(unittest.TestCase):
    def test_three_ships_customer_ranks_ahead_of_product_skus(self):
        rows = [
            (2, "Product:bc.items:1", "item", "Three Ships Serum 30ml", [], False, False, True, False, 0.9),
            (2, "Product:bc.items:2", "item", "Three Ships Cream 50ml", [], False, False, True, False, 0.9),
            (2, "Product:bc.items:3", "item", "Three Ships Mist 100ml", [], False, False, True, False, 0.9),
            (2, "Product:bc.items:4", "item", "Three Ships Balm 15ml", [], False, False, True, False, 0.9),
            (2, "Product:bc.items:5", "item", "Three Ships Gel 100ml", [], False, False, True, False, 0.9),
            (2, "Product:bc.items:6", "item", "Three Ships Oil 30ml", [], False, False, True, False, 0.9),
            # Even a word-match Customer must beat prefix Product SKUs!
            (2, "Customer:sage.ar_customer:TS", "customer", "The Three Ships Beauty Inc.", ["TS"], False, False, False, True, 0.92),
        ]
        got = suggest.suggestions(rows, 6, same_record=lambda ids: set())
        self.assertEqual(got[0].type, "Customer")
        self.assertIn("Three Ships", got[0].label)

    def test_pg_suggest_queries_priority_types_and_batch_keyword(self):
        executed_sql: list[tuple[str, dict]] = []

        class _FakeCursor:
            def __init__(self, rows):
                self._rows = rows

            def fetchone(self):
                return self._rows[0] if self._rows else (False,)

            def fetchall(self):
                return self._rows

        class _FakeConn:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                executed_sql.append((sql, dict(params or {})))
                if "NOT EXISTS" in sql:
                    return _FakeCursor([(False,)])
                if "e.type = ANY(%(types)s::text[])" in sql:
                    return _FakeCursor([
                        ("Batch:portal.app_batch:BC-26280B", "batch", "BC-26280B", ["BC-26280B"],
                         "portal:public", False, False, True, False, 0.95),
                    ])
                if "e.type = ANY(%(ptypes)s::text[])" in sql and str((params or {}).get("q") or "").startswith("three"):
                    return _FakeCursor([
                        ("Customer:sage.ar_customer:TS", "customer", "Three Ships Beauty", ["TS"],
                         "sage:public", False, False, True, False, 0.92),
                    ])
                return _FakeCursor([])

        class _FakePool:
            def connection(self):
                return _FakeConn()

        class _Scope:
            empty = False

            def clause(self, alias):
                return "TRUE"

            def params(self, **kw):
                return kw

        class _Host(ServingMixin):
            def pg(self):
                return _FakePool()

            def _scope(self, conn, reader):
                return _Scope()

            def _item_checked_suggestions(self, reader, rows):
                return [(*r[:5], *r[6:]) for r in rows]

            def _same_record_pairs(self, reader, ids):
                return set()

            def _pg_staff_suggest(self, reader, q, limit):
                return []

        host = _Host()
        batch_hits = host._pg_suggest(object(), "batch", 6)
        self.assertTrue(batch_hits and batch_hits[0].type == "Batch", batch_hits)
        self.assertEqual(batch_hits[0].label, "BC-26280B")

        cust_hits = host._pg_suggest(object(), "Three Ships", 6)
        self.assertTrue(cust_hits and cust_hits[0].type == "Customer", cust_hits)
        self.assertEqual(cust_hits[0].label, "Three Ships Beauty")


class Bug7ViewAsDirectoryTests(unittest.TestCase):
    def test_excludes_external_vendors_and_deduplicates_sister_domains(self):
        owner = "00000000-0000-4000-8000-000000000001"
        amrit_1ha = "00000000-0000-4000-8000-000000000002"
        amrit_petra = "00000000-0000-4000-8000-000000000003"
        greg_1ha = "00000000-0000-4000-8000-000000000004"
        greg_petra = "00000000-0000-4000-8000-000000000005"
        dignitas = "00000000-0000-4000-8000-000000000006"
        ext_guest = "00000000-0000-4000-8000-000000000007"
        diane = "00000000-0000-4000-8000-000000000008"

        viewer = va.ViewAs(
            candidates=lambda: [
                (amrit_1ha, "amrit@1hourafter.com", "Amrit Dogra"),
                (amrit_petra, "amrit@petrasoap.com", "Amrit Dogra"),
                (greg_1ha, "greg@1hourafter.com", "Greg Mitchell"),
                (greg_petra, "greg@petrasoap.com", "Greg Mitchell"),
                (dignitas, "support@dignitasdigital.com", "Dignitas Digital"),
                (ext_guest, "vendor_acme.com#ext#@petrasoap.onmicrosoft.com", "External Vendor"),
                (diane, "diane@petrasoap.com", "Diane Nguyen"),
            ],
            excluded=lambda: (lambda oid: False),
            identity=lambda oid, exp: None,
        )
        people = viewer.people({owner, "alex@example.com"})
        names = [p["name"] for p in people]
        keys = {p["name"]: p["key"] for p in people}
        self.assertEqual(names, ["Amrit Dogra", "Diane Nguyen", "Greg Mitchell"])
        # Preferred primary domain (petrasoap.com) is kept for both duplicates
        self.assertEqual(keys["Amrit Dogra"], va.key_of(amrit_petra))
        self.assertEqual(keys["Greg Mitchell"], va.key_of(greg_petra))
        self.assertNotIn("Dignitas Digital", names)
        self.assertNotIn("External Vendor", names)


if __name__ == "__main__":
    unittest.main()
