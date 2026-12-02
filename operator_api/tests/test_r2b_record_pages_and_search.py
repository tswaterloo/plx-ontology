"""Regression tests for Track R2-B: Record Pages, Cold-Click Speed, Invoice/Customer/SO/PO/Batch/AO
Data Truth, Chase Drafts, History Noise Filtering, Copy Polish, and Cmd+K Search Ranking."""
from __future__ import annotations

import datetime
from decimal import Decimal
import unittest
from unittest.mock import MagicMock

from operating import drafts, page_reads
from operator_api import backend as be
from operator_api import explorer, history, models as m, page_parts, page_sql, presentation, proposals, suggest
from operator_api.workspace import object_workspace as ow


class _FakeBackend:
    """Minimal backend stand-in for pure record-page enrichment unit tests."""

    today = staticmethod(lambda: datetime.date(2026, 12, 1))

    def _source(self, view, handle: str, *, fields=None, openable: bool = True) -> m.Source:
        sys_name = "BC" if handle.startswith("bc://") else ("Sage" if "sage" in handle else "Portal")
        return m.Source(
            handle=handle,
            system=sys_name,
            label=f"{sys_name} record",
            fields=dict(fields or {}),
        )

    def _conflicts(self, view, raw, label):
        return []

    def freshness(self, page=None, handles=None):
        return m.Freshness()


class _FakeView:
    def __init__(self, *, page_reads_map=None, page_ids=None, resolve_map=None, objects=None, around=None):
        self._page_reads = page_reads_map or {}
        self._page_ids = page_ids or {}
        self._resolve = resolve_map or {}
        self._objects = objects or {}
        self._around = around or {}
        self.tools = {"plx.page", "plx.object", "plx.around", "plx.find"}

    def _request(self):
        from contextlib import nullcontext
        return nullcontext()

    def _call(self, name: str, arguments: dict):
        if name == "plx.page":
            if "resolve" in arguments:
                ask = arguments["resolve"]
                return {"handle": self._resolve.get((ask["view"], ask["object_id"]))}
            out = {}
            for r in arguments.get("reads") or ():
                key = r["name"]
                val = self._page_reads.get(key)
                if callable(val):
                    val = val(r.get("params") or {})
                rows = val or []
                if rows:
                    cols = list(rows[0].keys())
                    out[key] = {"columns": cols, "rows": [[row[c] for c in cols] for row in rows]}
                else:
                    out[key] = {"columns": [], "rows": []}
            resp = {"reads": out}
            if arguments.get("ids"):
                resp["ids"] = dict(self._page_ids)
            return resp
        if name == "plx.object":
            return self._objects.get(arguments.get("object_id"), {})
        if name == "plx.around":
            key = (arguments.get("from"), (arguments.get("path") or [{}])[0].get("link_type"))
            return self._around.get(key, {"objects": []})
        if name == "plx.find":
            return {"candidates": []}
        return {}


class PresentationAndCopyTests(unittest.TestCase):
    def test_sage_yyyymmdd_date_formatted_never_comma_number(self):
        self.assertEqual(presentation.format_sage_date("20261216"), "Dec 16, 2026")
        self.assertEqual(presentation.sage_iso_date(20261216), "2026-12-16")
        self.assertEqual(presentation.value_words("due_date", "20261216", None), "Dec 16, 2026")
        self.assertNotIn("20,261,216", presentation.value_words("due_date", "20261216", None))

    def test_filename_iso_date_preserved(self):
        fname = "app_attachment-plxsite-eight-2026-11-05.csv"
        self.assertEqual(presentation.date_words(fname), fname)
        self.assertEqual(presentation.date_words("2026-11-05"), "Nov 5, 2026")

    def test_brand_and_system_phrases_polished(self):
        f1 = presentation.polished(m.Fact(text="Share point file", sources=[], check="read_from_record"))
        f2 = presentation.polished(m.Fact(text="Portal Customer order", sources=[], check="read_from_record"))
        self.assertEqual(f1.text, "SharePoint file")
        self.assertEqual(f2.text, "Portal customer order")

    def test_email_timeline_avoids_pluralized_subject_mangling(self):
        page = m.ObjectPage.model_construct(
            object_id="PurchaseOrder:bc.purchase_orders:1",
            type="PurchaseOrder",
            facts=[],
            timeline=[
                m.TimelineEvent(at="2026-11-20", system="Email", title="Received"),
                m.TimelineEvent(at="2026-11-21", system="Teams", title="Posted"),
            ],
        )
        events = [
            {"objects": [{"object_id": "Email:mail:1"}]},
            {"objects": [{"object_id": "TeamsChatMessage:teams:1"}]},
        ]
        labels = {"Email:mail:1": "OOS Results: PES", "TeamsChatMessage:teams:1": "Jelly Drops"}
        page_parts.label_timeline(_FakeView(), page, labels, {}, events)
        self.assertEqual(page.timeline[0].title, "Email OOS Results: PES received")
        self.assertEqual(page.timeline[1].title, "Teams message Jelly Drops posted")

    def test_dev_script_filter_excludes_repo_and_qa_scripts(self):
        self.assertTrue(page_parts.is_dev_script_doc("repo://scripts/verify-po100109-bc.mjs", "verify-po100109-bc.mjs"))
        self.assertTrue(page_parts.is_dev_script_doc("sp://docs/pr-195-body.md", "pr-195-body.md"))
        self.assertTrue(page_parts.is_dev_script_doc("sp://docs/backfill-po100109-chol-lab.mjs", "backfill-po100109-chol-lab.mjs"))
        self.assertFalse(page_parts.is_dev_script_doc("sp://docs/COA-BC-26280B.pdf", "COA-BC-26280B.pdf"))

    def test_history_humanizes_ontology_jargon_and_filters_suggested_churn(self):
        self.assertEqual(history._human_basis("by_fk"), "Linked record")
        self.assertEqual(history._human_basis("fk"), "Linked record")
        self.assertEqual(history._human_basis("bc_entity_mapping"), "Business Central sync")
        self.assertEqual(explorer.kind_label("Rel.bc_posted_as", "forward", "SalesInvoice"), "Synced in Business Central")
        noisy = {"kind": "link_removed", "link": {"tier": "suggested", "basis": "mention", "link_type": "Email.mentions_batch"}}
        real = {"kind": "changed", "changes": [{"property": "status"}]}
        firm_link = {"kind": "link_added", "link": {"tier": "firm", "basis": "fk", "link_type": "Batch.product"}}
        self.assertTrue(history._is_noisy_link_churn(noisy))
        self.assertFalse(history._is_noisy_link_churn(real))
        self.assertFalse(history._is_noisy_link_churn(firm_link))


class InvoiceAndCustomerTruthTests(unittest.TestCase):
    def test_sales_invoice_enriches_lines_ar_due_date_tax_and_hides_plumbing(self):
        view = _FakeView(
            page_reads_map={
                "sales_invoice_by_number": [{
                    "invoice_number": "IN1000180972",
                    "subtotal": Decimal("19900.90"), "subtotal_currency": "CAD",
                    "tax": None, "tax_currency": None,
                    "total": Decimal("22462.67"), "total_currency": "CAD",
                    "remaining": None, "remaining_currency": None,
                    "due_date": None, "status": None,
                    "handle": "api://sage.oe_invoice_header/1",
                }],
                "receivable_by_number": [{
                    "document_number": "IN1000180972",
                    "due_date": datetime.date(2026, 12, 27),
                    "status": "open",
                    "amount_due": Decimal("22462.67"), "amount_due_currency": "CAD",
                    "handle": "api://sage.ar_open_document/1",
                }],
                "sales_invoice_lines_by_number": [
                    {
                        "item_code": "PC900-B", "item_name": "Petra bottle", "description": None,
                        "line_type": "item", "quantity": Decimal("75"), "quantity_unit": "EA",
                        "unit_price": Decimal("2.00"), "unit_price_currency": "USD",
                        "revenue": Decimal("150.00"), "revenue_currency": "USD",
                        "handle": "api://sage.oe_invoice_detail/1",
                    },
                    {
                        "item_code": None, "item_name": None, "description": None,
                        "line_type": "misc", "quantity": Decimal("0"), "quantity_unit": None,
                        "unit_price": None, "unit_price_currency": None,
                        "revenue": Decimal("310.00"), "revenue_currency": "USD",
                        "handle": "api://sage.oe_invoice_detail/2",
                    },
                ],
            },
            page_ids={
                "api://sage.oe_invoice_detail/1": {"object_id": "SalesInvoiceLine:sage:1", "object_type": "SalesInvoiceLine"},
                "api://sage.oe_invoice_detail/2": {"object_id": "SalesInvoiceLine:sage:2", "object_type": "SalesInvoiceLine"},
            },
        )
        bk = _FakeBackend()
        vals = [{"property": "invoice_number", "value": "IN1000180972", "citation": {"l1_handle": "api://sage.oe_invoice_header/1"}}]
        related = [m.ObjectRef(object_id="SalesInvoiceLine:sage:1", type="SalesInvoiceLine", label="SalesInvoiceLine", open_url="/x")]
        facts = be._order_line_facts(bk, view, "SalesInvoice", {"object_id": "SalesInvoice:sage:1", "card": {}}, vals, [], "CAD", related=related)
        facts = be._sales_invoice_status_facts(bk, view, "SalesInvoice:sage:1", {"object_id": "SalesInvoice:sage:1", "card": {}}, vals, facts, "CAD")
        texts = [f.text for f in facts]
        self.assertTrue(any("Due date: Dec 27, 2026" in t for t in texts))
        self.assertTrue(any("Remaining amount: 22,462.67 CAD" in t for t in texts))
        self.assertTrue(any("Payment status: Open" in t for t in texts))
        self.assertTrue(any("Total tax: 2,561.77 CAD" in t for t in texts))
        # the invoice heads with what it bills (12-02 live: the headline was Total tax)
        self.assertTrue(texts[0].startswith("Total amount: 22,462.67"), texts[:3])
        # its own total read from the record moves ahead of the tax and subtotal added
        own = [m.Fact(text="Subtotal: 19,900.90 CAD", sources=[m.Source(
                   system="Sage", handle="api://sage.oe_invoice_header/1", label="x",
                   fields={"subtotal": "19,900.90 CAD"})]),
               m.Fact(text="Total amount: 22,462.67 CAD", sources=[m.Source(
                   system="Sage", handle="api://sage.oe_invoice_header/1", label="x",
                   fields={"total_amount": "22,462.67 CAD"})])]
        vals2 = vals + [{"property": "subtotal", "value": "19900.90"},
                        {"property": "total_amount", "value": "22462.67"}]
        again = be._sales_invoice_status_facts(bk, view, "SalesInvoice:sage:1", {
            "object_id": "SalesInvoice:sage:1", "card": {}}, vals2, own, "CAD")
        self.assertEqual(again[0].text, "Total amount: 22,462.67 CAD")
        self.assertTrue(any(f.text.startswith("Total tax:") for f in again[1:]))
        self.assertTrue(any("PC900-B - Petra bottle" in t and "$150.00 USD" in t for t in texts))
        self.assertTrue(any("Miscellaneous charge · $310.00 USD" in t for t in texts))
        self.assertEqual(len(related), 2)
        self.assertTrue(all("SalesInvoiceLine" != r.label for r in related))

    def test_customer_canonical_facts_reconciles_finance_and_respects_acl(self):
        bk = _FakeBackend()
        oid = 'Customer:bc.customers:{"id":"eurofina"}'
        bc_facts = [
            m.Fact(text="Balance due: $0.00 CAD", sources=[bk._source(None, "bc://c/1")], check="read_from_record"),
            m.Fact(text="Credit limit: $0.00 CAD", sources=[bk._source(None, "bc://c/1")], check="read_from_record"),
            m.Fact(text="Blocked (BC): No", sources=[bk._source(None, "bc://c/1")], check="read_from_record"),
            m.Fact(text="ERP code: bc:C00250, portal:EUROF11", sources=[bk._source(None, "bc://c/1")], check="read_from_record"),
            m.Fact(text="Customer code: EUROF11", sources=[bk._source(None, "bc://c/1")], check="read_from_record"),
        ]
        # Finance-granted view: real balance $92,692.18 USD + Blocked: All + no $0 credit limit + cleaned code
        v_fin = _FakeView(
            resolve_map={("customers", oid): "bc://c/1"},
            page_reads_map={
                "customer_accounts": [{"handle": "bc://c/1", "currency": "USD", "blocked": "All"}],
                "customer_owed": [{"currency": "USD", "aging_bucket": "31-60", "documents": 2, "amount": Decimal("92692.18"), "hidden": 0}],
            },
        )
        out_fin, ccy_fin = be._customer_canonical_facts(bk, v_fin, oid, bc_facts, "CAD")
        txts = [f.text for f in out_fin]
        self.assertEqual(ccy_fin, "USD")
        self.assertIn("Balance due: $92,692.18 USD", txts)
        self.assertIn("Blocked: All", txts)
        self.assertFalse(any("Credit limit" in t for t in txts))
        self.assertFalse(any("bc:C00250" in t for t in txts))

        # Non-finance view (`hidden > 0`, `amount=None`): MUST NOT fabricate $0.00 balance
        v_ops = _FakeView(
            resolve_map={("customers", oid): "bc://c/1"},
            page_reads_map={
                "customer_accounts": [{"handle": "bc://c/1", "currency": "USD", "blocked": "All"}],
                "customer_owed": [{"currency": "USD", "aging_bucket": "31-60", "documents": 2, "amount": None, "hidden": 2}],
            },
        )
        out_ops, _ = be._customer_canonical_facts(bk, v_ops, oid, bc_facts, "CAD")
        ops_txts = [f.text for f in out_ops]
        self.assertFalse(any("Balance due:" in t for t in ops_txts))
        self.assertIn("Blocked: All", ops_txts)

    def test_customer_bc_zero_balance_overlaid_by_sage_ar_balance_and_overdue(self):
        bk = _FakeBackend()
        oid = 'Customer:bc.customers:{"id":"niub01"}'
        bc_facts = [
            m.Fact(text="Balance due (BC): $0.00 CAD", sources=[bk._source(None, "bc://c/niub01")], check="read_from_record"),
            m.Fact(text="Credit limit (BC): $0.00 CAD", sources=[bk._source(None, "bc://c/niub01")], check="read_from_record"),
            m.Fact(text="Customer code: NIUB01", sources=[bk._source(None, "bc://c/niub01")], check="read_from_record"),
        ]
        v_fin = _FakeView(
            resolve_map={("customers", oid): "bc://c/niub01"},
            page_reads_map={
                "customer_accounts": [{"handle": "bc://c/niub01", "currency": "CAD", "blocked": ""}],
                "customer_owed": [
                    {"currency": "CAD", "aging_bucket": "current", "documents": 4, "amount": Decimal("51501.57"), "hidden": 0},
                    {"currency": "CAD", "aging_bucket": "31-60", "documents": 4, "amount": Decimal("281812.10"), "hidden": 0},
                ],
            },
        )
        out_fin, ccy_fin = be._customer_canonical_facts(bk, v_fin, oid, bc_facts, "CAD")
        txts = [f.text for f in out_fin]
        self.assertEqual(ccy_fin, "CAD")
        self.assertIn("Balance due: $333,313.67 CAD", txts)
        self.assertIn("Overdue: $281,812.10 CAD", txts)
        self.assertFalse(any("$0.00" in t for t in txts))
        self.assertFalse(any("Balance due (BC)" in t for t in txts))
        self.assertFalse(any("Credit limit" in t for t in txts))


class PoChaseDraftAndLinesTests(unittest.TestCase):
    def test_po_lines_prefer_ordered_quantity_over_zero_invoiced_quantity(self):
        bk = _FakeBackend()
        line_oid = "PurchaseOrderLine:bc:1"
        view = _FakeView(
            objects={
                line_oid: {
                    "object": {"object_id": line_oid, "object_type": "PurchaseOrderLine"},
                    "values": [
                        {"property": "item_code", "value": "5159", "citation": {"l1_handle": "bc://pl/1"}},
                        {"property": "description", "value": "Cyanocobalamin", "citation": {"l1_handle": "bc://pl/1"}},
                        {"property": "invoiced_quantity", "value": "0", "unit": "KG", "citation": {"l1_handle": "bc://pl/1"}},
                        {"property": "ordered_quantity", "value": "18", "unit": "KG", "citation": {"l1_handle": "bc://pl/1"}},
                    ],
                }
            }
        )
        page = {
            "object_id": "PurchaseOrder:bc:106001",
            "around": {"hops": [{"result": {"objects": [{"object_id": line_oid, "object_type": "PurchaseOrderLine"}]}}]},
        }
        # Remove plx.page so fallback plx.object path runs
        view.tools.discard("plx.page")
        facts = be._order_line_facts(bk, view, "PurchaseOrder", page, [], [], "CAD")
        self.assertTrue(any("18 KG" in f.text and "0 KG" not in f.text for f in facts))

    def test_chase_draft_passes_copy_check_with_real_open_lines(self):
        bk = _FakeBackend()
        src = bk._source(None, "bc://pl/1")
        page = m.ObjectPage(
            object_id="PurchaseOrder:bc:106001",
            type="PurchaseOrder",
            label="106001",
            summary="PO 106001",
            status=m.ObjectStatus(state="late", text="Late"),
            facts=[m.Fact(text="Vendor name: DSM", sources=[src], check="read_from_record")],
            late_lines=[
                m.LateLine(
                    line="5159 - Cyanocobalamin",
                    item="5159 - Cyanocobalamin",
                    quantity="17 of 18 KG remaining (1 KG received)",
                    due_date="2026-06-24",
                    days_late=160,
                    sources=[src],
                ),
                m.LateLine(
                    line="5302 - Beta-Carotene",
                    item="5302 - Beta-Carotene",
                    quantity="25 KG ordered (0 received)",
                    due_date="2026-06-24",
                    days_late=160,
                    sources=[src],
                ),
            ],
            trail=m.EvidenceTrail(
                kind="purchase_order",
                title="PO 106001",
                trails=[m.PoTrail(
                    subject=m.ObjectRef(object_id="PurchaseOrder:bc:106001", type="PurchaseOrder", label="106001", open_url="/x"),
                    state="late",
                    steps=[m.TrailStep(kind="due_date", title="Needed by 2026-06-24", detail="the governing due date", source=src, check="read_from_record")],
                )],
            ),
            freshness=m.Freshness(),
        )
        props = proposals.for_page(page)
        self.assertEqual(len(props), 1)
        body = props[0].body or ""
        self.assertIn("5159 - Cyanocobalamin", body)
        self.assertIn("17 of 18 KG remaining", body)
        self.assertIn("5302 - Beta-Carotene", body)
        self.assertIn("25 KG ordered", body)
        self.assertNotIn("—", body)


class BatchAoAndSearchTests(unittest.TestCase):
    def test_assembly_order_strips_upstream_batch_realized_events(self):
        bk = _FakeBackend()
        view = _FakeView(page_reads_map={
            "assembly_order_by_code": [{
                "order_number": "AO-26334E",
                "status": "Committed",
                "product": "Dandylion Fresh Coat (250mL) with Unit Carton",
                "item_code": "DPI-005-250-Z",
                "scheduled_date": datetime.date(2026, 11, 30),
                "realized_date": None,
                "ordered_pieces": Decimal("8000"),
                "handle": "api://public.app_manufacturing_order/ao1",
            }],
        })
        tl = [
            m.TimelineEvent(at="2026-11-19", system="Portal", title="Manufactured", source=bk._source(None, "api://batch/b1")),
            m.TimelineEvent(at="2026-11-27", system="Portal", title="Realized", source=bk._source(None, "api://batch/b1")),
            m.TimelineEvent(at="2026-11-28", system="Portal", title="Scheduled", source=bk._source(None, "api://public.app_manufacturing_order/ao1")),
        ]
        related = [m.ObjectRef(object_id="Product:1", type="Product", label="DPI-005-250-Z", open_url="/p")]
        facts, out_tl = be._batch_and_ao_enrich(
            bk, view, "AssemblyOrder", "AssemblyOrder:1", "AO-26334E",
            [{"property": "order_number", "value": "AO-26334E"}], [], related, tl,
        )
        self.assertEqual([e.title for e in out_tl], ["Scheduled"])
        self.assertTrue(any("Dandylion Fresh Coat" in f.text for f in facts))
        self.assertIn("Dandylion Fresh Coat", related[0].label)

    def test_skip_hop_timeline_blocks_ao_to_batch_and_line_hops(self):
        self.assertTrue(ow._skip_hop_timeline("AssemblyOrder", {"link_type": "AssemblyOrder.batch"}))
        self.assertTrue(ow._skip_hop_timeline("SalesInvoice", {"link_type": "SalesInvoiceLine.line_of"}))
        self.assertTrue(ow._skip_hop_timeline("PurchaseOrder", {"link_type": "PurchaseOrderLine.line_of"}))

    def test_suggest_ranks_customer_above_products_and_deprioritizes_uat(self):
        rows = [
            (2, "Product:p:1", "item", "Three Ships Eye Hero", [], False, False, True, True, 0.9),
            (2, "Customer:c:1", "customer", "Three Ships (NIU BODY INC.)", [], False, False, True, True, 0.9),
            (2, "SalesInvoice:inv:uat", "sales_invoice", "INVOICETEST-001", [], False, False, True, True, 0.9),
        ]
        sugs = suggest.suggestions(rows, limit=5, same_record=lambda ids: set())
        self.assertEqual(sugs[0].type, "Customer")
        self.assertEqual(sugs[-1].label, "INVOICETEST-001")

    def test_resolve_object_prefers_of_record_order_for_customer_po_stub(self):
        view = _FakeView(
            page_reads_map={
                "sales_orders_by_numbers": [
                    {"order_number": "PO0025776", "customer_po": None, "status": "unknown", "value": None, "of_record": False, "handle": "api://stub"},
                    {"order_number": "OR1000154431", "customer_po": "PO0025776", "status": "open", "value": Decimal("16250"), "of_record": True, "handle": "api://real"},
                ],
            },
            page_ids={"api://real": {"object_id": "SalesOrder:portal:real", "object_type": "SalesOrder"}},
        )
        resolved = suggest.resolve_object(view, "SalesOrder", "PO0025776")
        self.assertEqual(resolved, "SalesOrder:portal:real")

    def test_sales_order_canonical_facts_reconciles_portal_open_to_sage_closed(self):
        bk = _FakeBackend()
        view = _FakeView(
            page_reads_map={
                "sales_orders_by_numbers": [{
                    "order_number": "OR1000154498", "customer_po": "PO0105696",
                    "status": "closed", "value": Decimal("480.00"), "value_currency": "USD",
                    "of_record": True, "handle": "api://sage/so1",
                }],
            },
        )
        vals = [
            {"property": "customer_po", "value": "PO0105696"},
            {"property": "order_number", "value": "OR1000154498"},
        ]
        facts = [
            m.Fact(text="Order state: Open", sources=[bk._source(None, "api://portal/so1")], check="read_from_record"),
            m.Fact(text="Currency: CAD", sources=[bk._source(None, "api://portal/so1")], check="read_from_record"),
            m.Fact(text="Total amount: $75.00 CAD", sources=[bk._source(None, "api://portal/so1")], check="read_from_record"),
        ]
        out, _ = be._sales_order_canonical_facts(bk, view, "SalesOrder:portal:1", "OR1000154498", vals, facts, "SalesOrder", [])
        txts = [f.text for f in out]
        self.assertIn("Order state: Closed", txts)
        self.assertIn("Currency: USD", txts)
        self.assertIn("Order value: $480.00 USD", txts)
        self.assertNotIn("Order state: Open", txts)
        self.assertNotIn("Total amount: $75.00 CAD", txts)


if __name__ == "__main__":
    unittest.main()
