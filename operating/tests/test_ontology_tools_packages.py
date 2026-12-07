"""Unit tests for the 4 general business-answer package tools (``operating.ontology_tools_packages``),
their MCP/agent/contract wiring, ``open_refs.Refs.package``, and the dynamic handle-LIKE SQL
guardrail in ``operating.ontology_tools_sql_check``."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
import json
import re
from types import SimpleNamespace
import unittest
from unittest import mock

from operating import (
    mcp_server_catalog,
    ontology_tools,
    ontology_tools_packages as pkg,
    ontology_tools_sql_check as sql_check,
    open_refs,
)
from operating.ontology_tools_identity import ToolError


class _FakeCursor:
    def __init__(self, cols, rows):
        self.description = [(c,) for c in cols]
        self._rows = list(rows)

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _FakePG:
    """In-memory stub executing canned responses keyed by SQL substring checks."""

    def __init__(self, responder):
        self.responder = responder
        self.calls: list[tuple[str, object]] = []

    def execute(self, sql, params=None):
        if "pg_catalog.pg_class" in sql:   # the catalog of a whole-row read: none held
            return _FakeCursor(["relname", "attname", "format_type"], [])
        self.calls.append((sql, params))
        if sql.startswith("SELECT to_regclass('email_copies') IS NULL"):
            return _FakeCursor(["old"], [(self.old_layout,)])   # which view holds the copies
        cols, rows = self.responder(sql, params)
        return _FakeCursor(cols, rows)

    old_layout = False   # the schema serves ``email_copies`` (``pkg._mail_copies``)


class MailCopiesLayout(unittest.TestCase):
    def test_mail_copies_are_read_by_the_name_the_schema_serves_them_under(self):
        """Until ``sql_views follow`` makes the one-row-per-message layout, a schema holds
        the per-copy mail view under ``emails``: a package reads its copies there."""
        pg = _FakePG(lambda sql, params: (_ for _ in ()).throw(AssertionError(sql)))
        self.assertEqual(pkg._mail_copies(pg), "email_copies")
        pg.old_layout = True
        self.assertEqual(pkg._mail_copies(pg), "emails")


class PackageWiringAndContractsTests(unittest.TestCase):
    def test_all_four_package_tools_are_wired_across_contracts_and_catalog(self):
        """The package tools stay served (the Genie MCP reads them); the Ask no longer
        offers them (``test_simple_ask.PromptStructureTest``)."""
        from operating import ontology_host
        from operator_api.workspace import object_workspace

        contracts = ontology_tools.load_contracts()["tools"]
        table_names = ontology_host.table_tool_names()
        for name in pkg.TOOL_NAMES:
            self.assertIn(name, contracts)
            self.assertTrue(contracts[name]["read_only"])
            self.assertIn(name, mcp_server_catalog.AGENDA_TOOLS)
            self.assertIn(name, mcp_server_catalog.RETURNING_TOOLS)
            self.assertIn(name, mcp_server_catalog.SELF_ENVELOPING_TOOLS)
            self.assertIn(name, table_names)
            self.assertIn(name, object_workspace.SERVED_TOOLS)

    def test_word_bounded_digit_regex_avoids_substring_false_positives(self):
        pat = pkg._word_bounded_digit_regex(["5482"])
        assert pat is not None
        rx = re.compile(pat, re.I)
        for hit in ("5482", "PO5482", "PO#5482", "PO-5482", "PO 5482", "Ref: PO#5482 - freight"):
            self.assertIsNotNone(rx.search(hit), hit)
        for miss in ("548235", "715378/548235", "PO10005482", "24545482", "69154820"):
            self.assertIsNone(rx.search(miss), miss)

    def test_open_refs_package_registers_nested_long_handles(self):
        mail_h = "graph-mail://box-1/" + ("A" * 60) + "@ck"
        att_h = mail_h + "#attachment=att1&sha256=" + ("b" * 32)
        refs = open_refs.Refs()
        payload = {
            "emails": [{"handle": mail_h, "subject": "Update"}],
            "attachments": [{"handle": att_h, "email_handle": mail_h, "name": "bol.pdf"}],
        }
        refs.package(payload)
        self.assertTrue(open_refs.is_ref(payload["emails"][0]["ref"]))
        self.assertEqual(refs.resolve(payload["emails"][0]["ref"]), mail_h)
        self.assertEqual(refs.resolve(payload["attachments"][0]["ref"]), att_h)
        self.assertEqual(refs.resolve(payload["attachments"][0]["email_ref"]), mail_h)


class DynamicHandleLikeGuardrailTests(unittest.TestCase):
    def test_rejects_dynamic_handle_like_join_and_allows_indexed_equality(self):
        bad_sqls = [
            "SELECT a.name FROM attachments a JOIN emails e ON e.handle LIKE '%' || a.message_ref || '%'",
            "SELECT * FROM emails e JOIN attachments a ON e.handle ILIKE concat('%', a.message_ref, '%')",
            "SELECT * FROM emails e JOIN attachments a ON e.handle LIKE a.message_ref || '%'",
        ]
        for sql in bad_sqls:
            with self.assertRaises(ToolError) as ctx:
                sql_check.check(sql)
            self.assertEqual(ctx.exception.code, "invalid_sql")
            self.assertIn("split_part", ctx.exception.hint or "")

        # Exact indexed equality and plain prefix literal remain allowed
        good1 = "SELECT a.name FROM attachments a JOIN emails e ON e.handle = split_part(a.handle, '#attachment=', 1)"
        good2 = "SELECT handle FROM emails WHERE handle LIKE 'graph-mail://%'"
        self.assertEqual(sql_check.check(good1), good1)
        self.assertEqual(sql_check.check(good2), good2)


class PackageToolsExecutionTests(unittest.TestCase):
    def _tool(self, responder):
        pg = _FakePG(responder)
        tool = pkg.PackageTools(base=SimpleNamespace())
        tool._run_scoped = lambda actor, work: work(pg)
        return tool, pg

    def test_purchase_order_package_bundles_lines_receipts_invoices_freight_and_comms(self):
        po_h = "api://public.app_purchase_order/po-901@v1"
        twin_h = "api://public.generated_purchase_order/fm-901@v1"
        mail_h = "graph-mail://box-a/" + ("M" * 55) + "@ck1"
        att_h = mail_h + "#attachment=f1&sha256=" + ("c" * 32)
        fb_h = "graph-mail://box-a/" + ("F" * 55) + "@ck2#attachment=fb1"

        def responder(sql, params):
            if "FROM purchase_orders" in sql:
                return (
                    ["po_number", "supplier_po_number", "supplier", "vendor_number", "order_date",
                     "requested_date", "promised_date", "status", "status_reason", "copy_statuses",
                     "receipt_note", "supplier_date_note", "verdict", "verdict_reason", "days_late",
                     "total", "total_currency", "total_basis", "lines_total", "lines_total_currency",
                     "purchaser", "line_count", "as_of", "pilot", "supplier_handle",
                     "source_systems", "handle", "withheld"],
                    [("PO90100", "PO7712", "Northwind Packaging", "V100", dt.date(2026, 10, 1),
                      dt.date(2026, 10, 15), None, "open", None, None, None, None, "late", None,
                      5, Decimal("4200.00"), "CAD", "source_total", Decimal("4200.00"), "CAD",
                      "Buyer A", 1, dt.date(2026, 10, 20), False, "api://sup/1", "filemaker,portal",
                      po_h, ["unit_cost"])],
                )
            if "FROM record_links" in sql:
                return (
                    ["from_handle", "to_handle", "link_type", "from_type", "to_type", "tier", "withheld"],
                    [
                        (po_h, twin_h, "PurchaseOrder.same_record_as", "PurchaseOrder", "PurchaseOrder", "verified", []),
                        (fb_h, twin_h, "FreightBill.for_po", "FreightBill", "PurchaseOrder", "verified", []),
                    ],
                )
            if "FROM purchase_order_lines" in sql:
                return (
                    ["po_number", "supplier", "item_code", "description", "ordered_quantity",
                     "received_quantity", "invoiced_quantity", "uom", "unit_price",
                     "unit_price_currency", "line_total", "line_total_currency", "expected_date",
                     "po_handle", "handle", "withheld"],
                    [("PO90100", "Northwind Packaging", "PKG-1", "16oz Bottle", Decimal("1000"),
                      Decimal("500"), Decimal("500"), "EA", Decimal("4.20"), "CAD",
                      Decimal("4200.00"), "CAD", dt.date(2026, 10, 15), po_h, "api://pol/1", [])],
                )
            if "FROM receipts" in sql:
                return (
                    ["receipt_number", "received_date", "status", "po_number", "supplier",
                     "line_count", "total_received_qty", "po_handle", "handle", "withheld"],
                    [("RC-10", dt.date(2026, 10, 12), "posted", "7712", "Northwind Packaging",
                      1, Decimal("500"), twin_h, "api://rec/10", [])],
                )
            if "FROM receipt_lines" in sql:
                return (
                    ["receipt_number", "received_date", "po_number", "product", "item_code",
                     "received_quantity", "unit", "unit_cost", "unit_cost_currency", "lot_number",
                     "lab_id", "expiry_date", "receipt_handle", "lot_handle", "handle", "withheld"],
                    [("RC-10", dt.date(2026, 10, 12), "7712", "16oz Bottle", "PKG-1",
                      Decimal("500"), "EA", Decimal("4.20"), "CAD", "LOT-88", None, None,
                      "api://rec/10", "api://lot/88", "api://rl/10", [])],
                )
            if "FROM supplier_invoices" in sql:
                return (
                    ["supplier", "supplier_code", "document_number", "document_type", "document_date",
                     "due_date", "original_amount", "original_amount_currency", "amount_due",
                     "amount_due_currency", "paid", "po_number", "description", "vendor_group",
                     "payee_class", "handle", "withheld"],
                    [
                        ("Northwind Packaging", "V100", "INV-1", "invoice", dt.date(2026, 10, 13),
                         dt.date(2026, 11, 12), Decimal("2100.00"), "CAD", Decimal("0.00"), "CAD",
                         True, "7712", None, "DEF", "trade", "api://inv/1", []),
                        ("Harbor Freight Logistics", "V900", "FRT-99", "invoice", dt.date(2026, 10, 14),
                         dt.date(2026, 11, 13), Decimal("385.50"), "USD", Decimal("385.50"), "USD",
                         False, None, "Freight for PO 7712", "USD", "expense", "api://inv/2", []),
                    ],
                )
            if "FROM freight_bills" in sql:
                return (
                    ["bill_number", "tracking_number", "carrier", "shipper", "consignee", "status",
                     "bill_date", "ship_date", "eta", "amount", "amount_currency", "po_reference",
                     "incoterm", "po_handle", "order_handle", "source_systems", "handle", "withheld"],
                    [("FB-77", "1Z999", "Harbor Freight", "Northwind", "Buyer Co", "posted",
                      dt.date(2026, 10, 11), dt.date(2026, 10, 10), dt.date(2026, 10, 14),
                      Decimal("385.50"), "USD", "PO#7712", "FOB", twin_h, None, "mail", fb_h, [])],
                )
            if "to_regclass('po_events')" in sql:
                return (["exists"], [(True,)])
            if "FROM po_events" in sql:
                return (
                    ["po_handle", "kind", "event_date", "eta_means", "supplier_ref", "carrier",
                     "tracking", "bol", "invoice_number", "amount", "currency", "quote",
                     "attachment", "attachment_handle", "confidence", "said_at", "sender",
                     "subject", "handle", "withheld"],
                    [(po_h, "shipped", dt.date(2026, 10, 10), None, None, "Harbor Freight",
                      "1Z999", "BOL-1", None, None, None, "Shipped today", "bol.pdf", att_h,
                      "high", dt.datetime(2026, 10, 10, 14, 0), "ops@northwind.example",
                      "PO 7712 shipped", mail_h, [])],
                )
            if "FROM email_copies WHERE handle = ANY" in sql:   # by a copy's handle
                return (
                    ["handle", "received_date", "sender", "subject", "withheld"],
                    [(mail_h, dt.date(2026, 10, 10), "ops@northwind.example", "PO 7712 shipped", [])],
                )
            if "FROM emails" in sql:
                return (
                    ["received_at", "received_date", "sender", "subject", "snippet",
                     "attachments", "handle", "withheld"],
                    [(dt.datetime(2026, 10, 10, 14, 0), dt.date(2026, 10, 10),
                      "ops@northwind.example", "PO 7712 shipped", "Tracking 1Z999",
                      ["bol.pdf"], mail_h, [])],
                )
            if "FROM teams_messages" in sql:
                return (
                    ["created_at", "created_date", "author", "chat_topic", "snippet", "handle", "withheld"],
                    [],
                )
            if "FROM attachments" in sql:
                return (
                    ["name", "extension", "size", "handle", "withheld"],
                    [("261010-PO7712-BOL.pdf", "pdf", 12345, att_h, [])],
                )
            raise AssertionError(f"Unexpected SQL: {sql}")

        tool, _pg = self._tool(responder)
        out = tool.call(pkg.PO_PACKAGE, {"po": "7712"}, actor=None)
        self.assertTrue(out["ok"])
        self.assertTrue(out["partial"])
        self.assertEqual(out["withheld_columns"], ["unit_cost"])
        self.assertEqual(out["summary"]["po_count"], 1)
        self.assertEqual(out["summary"]["freight_bill_count"], 1)
        self.assertEqual(out["summary"]["freight_carrier_ap_count"], 1)
        self.assertEqual(out["summary"]["supplier_invoiced_by_currency"], {"CAD": "2100.00"})
        self.assertEqual(out["summary"]["freight_ap_by_currency"], {"USD": "385.50"})
        self.assertEqual(len(out["receipt_lines"]), 1)
        self.assertEqual(out["receipt_lines"][0]["lot_number"], "LOT-88")
        self.assertEqual(len(out["freight_and_customs"]["freight_bills"]), 1)
        self.assertEqual(len(out["freight_and_customs"]["carrier_broker_ap_invoices"]), 1)
        self.assertTrue(out["emails"][0]["ref"].startswith("graph-mail://r."))
        self.assertTrue(out["attachments"][0]["ref"].startswith("graph-mail://r."))

    def test_party_relationship_brief_overdue_customers_with_inbound_outbound_and_teams_contact(self):
        c_h = "api://sage.ar_customer/c1@v1"
        em_in_h = "graph-mail://box-a/" + ("I" * 55) + "@in"
        em_out_h = "graph-mail://box-a/" + ("O" * 55) + "@out"
        tm_h = "teams-chat://chat-1/" + ("T" * 55)

        def responder(sql, params):
            if "FROM staff" in sql:
                return (["dom"], [("acme-internal.example",)])
            if "count(DISTINCT customer_handle)" in sql:
                return (["c"], [(1,)])
            if "FROM customer_balances" in sql and "GROUP BY customer_handle" in sql:
                return (["customer_handle", "customer", "sort_amt", "oldest_due"],
                        [(c_h, "Bluejay Hospitality", Decimal("1500.00"), dt.date(2026, 9, 1))])
            if "FROM customers" in sql:
                return (
                    ["name", "customer_code", "chain", "currency", "email", "phone",
                     "contact_person", "salesperson", "credit_limit", "credit_limit_currency",
                     "blocked", "party_handles", "source_systems", "handle", "withheld"],
                    [("Bluejay Hospitality", "BLUE01", "Bluejay", "CAD", "ap@bluejay.example",
                      None, "Dana", "Rep1", Decimal("10000"), "CAD", False, [c_h], "sage", c_h, [])],
                )
            if "FROM customer_balances" in sql:
                return (
                    ["customer_handle", "document_number", "document_type", "document_date",
                     "due_date", "amount_due", "amount_due_currency", "original_amount",
                     "original_amount_currency", "live_days_overdue", "order_number",
                     "customer_po", "handle", "withheld"],
                    [(c_h, "INV-500", "invoice", dt.date(2026, 8, 1), dt.date(2026, 9, 1),
                      Decimal("1500.00"), "CAD", Decimal("1500.00"), "CAD", 93, "SO-10",
                      "CPO-1", "api://ar/500", [])],
                )
            if "FROM sales_orders" in sql and "GROUP BY customer_handle" in sql:
                # the open_orders measure's count and the buckets it leaves out (count_columns)
                return (
                    ["customer_handle", "value_currency", "open", "open__copy_of_record",
                     "open__order_entry_forms", "open__not_live", "open_value"],
                    [(c_h, "CAD", 1, 0, 2, 4, Decimal("3200.00"))],
                )
            if "FROM sales_orders" in sql:
                return (
                    ["customer_handle", "order_number", "customer_po", "order_date",
                     "required_date", "status", "open_state", "days_late", "value",
                     "value_currency", "handle", "withheld"],
                    [(c_h, "SO-11", "CPO-2", dt.date(2026, 11, 1), dt.date(2026, 11, 20),
                      "open", "live", 13, Decimal("3200.00"), "CAD", "api://so/11", [])],
                )
            if "FROM shipments" in sql:
                return (
                    ["customer_handle", "shipment_number", "ship_date", "order_number",
                     "required_date", "on_time", "days_late", "carrier", "status", "handle", "withheld"],
                    [],
                )
            if "FROM emails" in sql:
                return (
                    ["ph", "is_outbound", "received_at", "received_date", "sender", "subject",
                     "handle", "withheld"],
                    [
                        (c_h, False, dt.datetime(2026, 11, 25, 10, 0), dt.date(2026, 11, 25),
                         "ap@bluejay.example", "Re: Statement", em_in_h, []),
                        (c_h, True, dt.datetime(2026, 11, 28, 15, 0), dt.date(2026, 11, 28),
                         "ar@acme-internal.example", "Follow-up on INV-500", em_out_h, []),
                    ],
                )
            if "FROM teams_messages" in sql:
                return (
                    ["ph", "created_at", "created_date", "author", "chat_topic", "snippet",
                     "handle", "withheld"],
                    [(c_h, dt.datetime(2026, 11, 29, 9, 0), dt.date(2026, 11, 29),
                      "Pat", "AR follow-up", "Called Bluejay AP today", tm_h, [])],
                )
            if "SELECT current_date" in sql:
                return (["current_date"], [(dt.date(2026, 12, 3),)])
            raise AssertionError(f"Unexpected SQL: {sql}")

        tool, _pg = self._tool(responder)
        out = tool.call(pkg.PARTY_BRIEF, {"overdue_customers": True, "limit": 10}, actor=None)
        self.assertTrue(out["ok"])
        self.assertEqual(out["counts"]["total_overdue_customers"], 1)
        self.assertEqual(len(out["customers"]), 1)
        cust = out["customers"][0]
        self.assertEqual(cust["balances"]["overdue_total_by_currency"], {"CAD": "1500.00"})
        self.assertEqual(cust["balances"]["max_days_overdue"], 93)
        self.assertEqual(cust["open_sales_orders"]["count"], 1)
        said = cust["open_sales_orders"]["counted_as"]["count"]
        self.assertEqual(said["measure"], "open_orders")
        self.assertEqual({x["parameter"]: x["count"] for x in said["left_out"]},
                         {"copy_of_record": 0, "order_entry_forms": 2, "not_live": 4,
                          "test_records": 0, "bc_pilot": 0})
        lc = cust["last_contact"]
        self.assertEqual(lc["most_recent_date"], "2026-11-29")
        self.assertEqual(lc["most_recent_channel"], "teams")
        self.assertEqual(lc["last_inbound_email"]["direction"], "inbound")
        self.assertEqual(lc["last_outbound_email"]["direction"], "outbound")
        self.assertTrue(lc["last_inbound_email"]["ref"].startswith("graph-mail://r."))
        self.assertTrue(lc["last_teams_message"]["ref"].startswith("teams-chat://r."))

    def test_shipment_cost_package_and_pricing_catalog_brief(self):
        att_h = "graph-mail://box-a/" + ("S" * 55) + "@ck#attachment=a1"
        em_h = "graph-mail://box-a/" + ("S" * 55) + "@ck"

        def ship_responder(sql, params):
            if "FROM shipments" in sql:
                return (
                    ["shipment_number", "ship_date", "delivery_date", "status", "carrier",
                     "tracking_number", "freight_cost", "freight_cost_currency", "total_units",
                     "customer_po", "order_number", "order_date", "required_date",
                     "required_date_note", "on_time", "days_late", "customer", "customer_chain",
                     "order_handle", "customer_handle", "handle", "withheld"],
                    [("SH-1", dt.date(2026, 11, 20), None, "shipped", "Summit Freight", "TRK1",
                      Decimal("250.00"), "USD", Decimal("100"), "PO-8", "SO-8",
                      dt.date(2026, 11, 1), dt.date(2026, 11, 22), None, True, -2,
                      "Maple Retail", "Maple", "api://so/8", "api://c/8", "api://sh/1", [])],
                )
            if "FROM freight_bills" in sql:
                return (
                    ["bill_number", "tracking_number", "carrier", "shipper", "consignee", "status",
                     "bill_date", "ship_date", "eta", "amount", "amount_currency", "po_reference",
                     "incoterm", "po_handle", "order_handle", "handle", "withheld"],
                    [("FB-1", "TRK1", "Summit Freight", "Maple", "PLX", "posted",
                      dt.date(2026, 11, 21), dt.date(2026, 11, 20), None, Decimal("250.00"),
                      "USD", "PO-8", None, None, None, "api://fb/1", [])],
                )
            if "FROM supplier_invoices" in sql:
                return (
                    ["supplier", "supplier_code", "document_number", "document_type", "document_date",
                     "due_date", "original_amount", "original_amount_currency", "amount_due",
                     "amount_due_currency", "paid", "po_number", "description", "payee_class",
                     "handle", "withheld"],
                    [("Summit Freight", "VSUM", "INV-9", "invoice", dt.date(2026, 11, 21),
                      dt.date(2026, 12, 21), Decimal("250.00"), "USD", Decimal("250.00"), "USD",
                      False, "PO-8", "Freight", "expense", "api://ap/9", [])],
                )
            if "FROM suppliers" in sql:
                return (["handle", "party_handles"], [("api://sup/sum", ["api://sup/sum"])])
            if "FROM customers" in sql:
                return (["handle", "party_handles"], [])
            if "FROM email_copies WHERE handle = ANY" in sql:   # by a copy's handle
                return (
                    ["handle", "received_date", "sender", "subject", "withheld"],
                    [(em_h, dt.date(2026, 11, 20), "dispatch@summit.example", "BOL PO-8", [])],
                )
            if "FROM emails" in sql:
                return (["handle"], [(em_h,)])
            if "FROM attachments" in sql:
                return (
                    ["name", "extension", "size", "handle", "withheld"],
                    [("261120-PO8-BOL.pdf", "pdf", 9900, att_h, [])],
                )
            raise AssertionError(f"Unexpected SQL: {sql}")

        ship_tool, _ = self._tool(ship_responder)
        sout = ship_tool.call(pkg.SHIPMENT_COST, {"carrier": "Summit Freight", "since": "2026-11-01"}, actor=None)
        self.assertTrue(sout["ok"])
        self.assertEqual(sout["summary"]["shipments_on_time"], 1)
        self.assertEqual(sout["summary"]["ap_invoices_by_currency"], {"USD": "250.00"})
        self.assertEqual(sout["summary"]["shipping_document_count"], 1)
        self.assertTrue(sout["shipping_documents"][0]["ref"].startswith("graph-mail://r."))

        def price_responder(sql, params):
            if "interval '18 months'" in sql:
                return (["d"], [(dt.date(2025, 6, 3),)])
            if "FROM products" in sql:
                return (
                    ["item_code", "name", "item_type", "category", "uom", "active", "blocked",
                     "unit_cost", "unit_cost_currency", "unit_price", "unit_price_currency",
                     "on_hand", "on_hand_unit", "source_systems", "handle", "withheld"],
                    [("FG-101", "Botanical Shampoo 1GAL", "FG", "Hair", "GAL", True, False,
                      Decimal("8.50"), "CAD", Decimal("18.00"), "CAD", Decimal("40"), "GAL",
                      "sage,bc", "api://prod/101", [])],
                )
            if "FROM sales_invoice_lines" in sql:
                return (
                    ["item_code", "item_name", "quantity_unit", "unit_price_currency",
                     "invoice_lines", "total_qty", "min_unit_price", "max_unit_price",
                     "avg_unit_price", "avg_margin_pct", "last_invoiced", "sample_invoice_handle"],
                    [("FG-101", "Botanical Shampoo 1GAL", "GAL", "CAD", 4, Decimal("200"),
                      Decimal("16.50"), Decimal("18.00"), Decimal("17.25"), Decimal("48.50"),
                      dt.date(2026, 11, 15), "api://si/1")],
                )
            if "FROM quotes" in sql:
                return (
                    ["quote_number", "quote_kind", "party", "status", "quote_date", "valid_until",
                     "total", "total_currency", "order_number", "handle", "withheld"],
                    [],
                )
            if "FROM customers" in sql:
                return (["handle", "party_handles"], [])
            if "FROM sharepoint_files" in sql:
                return (["name", "path", "modified_date", "size", "mime_type", "handle", "withheld"], [])
            if "FROM attachments" in sql:
                return (["name", "extension", "size", "handle", "withheld"], [])
            raise AssertionError(f"Unexpected SQL: {sql}")

        price_tool, _ = self._tool(price_responder)
        pout = price_tool.call(
            pkg.PRICING_BRIEF,
            {"queries": ["shampoo", "gallon"], "customer": "West Coast Hotels", "reference_customer": "Benchmark Supply"},
            actor=None,
        )
        self.assertTrue(pout["ok"])
        self.assertEqual(pout["summary"]["product_count"], 1)
        self.assertEqual(len(pout["customer_pricing"]["items"]), 1)
        self.assertEqual(len(pout["reference_pricing"]["items"]), 1)

    def test_validation_rejects_missing_or_unknown_args(self):
        tool, _ = self._tool(lambda s, p: ([], []))
        self.assertEqual(tool.call(pkg.PO_PACKAGE, {}, actor=None)["error"]["code"], "invalid_request")
        self.assertEqual(tool.call(pkg.PARTY_BRIEF, {"unknown_x": 1}, actor=None)["error"]["code"], "invalid_request")
        self.assertEqual(tool.call(pkg.SHIPMENT_COST, {"since": "bad-date"}, actor=None)["error"]["code"], "invalid_request")
        self.assertEqual(tool.call(pkg.PRICING_BRIEF, {}, actor=None)["error"]["code"], "invalid_request")

    def test_firewall_and_budget_fit_prevent_result_too_large_and_envelope_source_text(self):
        from operating import injection_guard as ig
        from operating import mcp_server, mcp_server_results as msr

        # Build an intentionally oversized 55-customer payload to verify self-fitting budget
        customers = []
        for idx in range(55):
            ch = f"api://sage.ar_customer/c-{idx:03d}@v1"
            em_h = f"graph-mail://box-a/{'M' * 48}{idx:03d}@ck"
            customers.append({
                "name": f"Customer Corp {idx}",
                "customer_code": f"CUST{idx:03d}",
                "currency": "CAD",
                "handle": ch,
                "balances": {
                    "open_doc_count": 12,
                    "overdue_doc_count": 10,
                    "open_total_by_currency": {"CAD": f"{1000 + idx}.50"},
                    "overdue_total_by_currency": {"CAD": f"{900 + idx}.25"},
                    "oldest_overdue_due_date": "2026-08-01",
                    "max_days_overdue": 120,
                    "top_overdue_invoices": [
                        {
                            "document_number": f"INV-{idx}-{j}",
                            "document_type": "invoice",
                            "due_date": "2026-08-01",
                            "amount_due": "90.00",
                            "amount_due_currency": "CAD",
                            "handle": f"api://ar/{idx}-{j}",
                        }
                        for j in range(10)
                    ],
                },
                "open_sales_orders": {"count": 1, "total_by_currency": {"CAD": "500.00"}, "orders": []},
                "recent_shipments": [],
                "last_contact": {
                    "most_recent_date": "2026-11-28",
                    "most_recent_channel": "email_inbound",
                    "last_inbound_email": {
                        "direction": "inbound",
                        "received_date": "2026-11-28",
                        "sender": f"ap{idx}@customer{idx}.example",
                        "subject": f"Statement follow-up {idx} " + ("detail " * 18),
                        "handle": em_h,
                    },
                },
            })
        raw = {
            "ok": True,
            "as_of_date": "2026-12-03",
            "customers": customers,
            "suppliers": [],
            "counts": {"customers_returned": len(customers), "suppliers_returned": 0, "total_overdue_customers": 55},
            "withheld_columns": [],
            "partial": False,
        }
        # 12-04: the Ask's result window holds all 55 (nothing is dropped to fit it)...
        import copy
        whole = pkg._finalize_package(copy.deepcopy(raw), pkg.PARTY_BRIEF)
        self.assertFalse(whole.get("truncated"))
        self.assertEqual(len(whole["customers"]), 55)
        self.assertTrue(mcp_server.shown_fits(pkg.PARTY_BRIEF, json.dumps(
            msr._firewall(whole, pkg.PARTY_BRIEF), ensure_ascii=False, separators=(",", ":"))))
        # ...and a package past its budget still fits itself and says it was cut
        from operating.tests import result_window
        final = result_window.finalize_small(raw, pkg.PARTY_BRIEF)
        fw = msr._firewall(final, pkg.PARTY_BRIEF)
        encoded = json.dumps(fw, ensure_ascii=False, separators=(",", ":"))
        self.assertTrue(mcp_server.shown_fits(pkg.PARTY_BRIEF, encoded), f"encoded len={len(encoded)}")
        self.assertLess(len(encoded), result_window.SMALL_CHARS)
        self.assertTrue(final.get("truncated"))
        self.assertEqual(final["counts"]["customers_returned"], len(final["customers"]))
        self.assertGreaterEqual(len(final["customers"]), 1)
        # Source-written fields (including subject) are enveloped; typed fields stay bare
        c0 = fw["customers"][0]
        self.assertTrue(ig.is_envelope(c0["name"]))
        self.assertTrue(ig.is_envelope(c0["last_contact"]["last_inbound_email"]["subject"]))
        self.assertEqual(c0["balances"]["oldest_overdue_due_date"], "2026-08-01")
        self.assertEqual(c0["balances"]["overdue_total_by_currency"]["CAD"], "900.25")


class PackageSectionsWholeOrCutBySizeTests(unittest.TestCase):
    """A section that fits the result window is shown whole (no small row cap); past the window
    the size budget cuts it and says so with shown/total counts; the row guard is only a
    hang guard and still names a section that reaches it."""

    PO_H = "api://public.app_purchase_order/po-501@v1"
    MAIL_H = "graph-mail://box-a/" + ("Q" * 55) + "@ck1"

    def _responder(self, n_atts: int):
        def responder(sql, params):
            cap = (params or {}).get("_cap_plus")
            if "to_regclass" in sql:
                return ["exists"], [(False,)]
            if "FROM purchase_orders" in sql:
                return (["po_number", "supplier", "order_date", "status", "total", "total_currency",
                         "pilot", "handle", "withheld"],
                        [("PO50100", "Sample Supplier Ltd", dt.date(2026, 11, 2), "open",
                          Decimal("10.00"), "CAD", False, self.PO_H, [])])
            if "FROM email_copies WHERE handle = ANY" in sql:   # by a copy's handle
                return (["handle", "received_date", "sender", "subject", "withheld"],
                        [(self.MAIL_H, dt.date(2026, 11, 3), "ops@supplier.example", "Documents", [])])
            if "FROM attachments" in sql:
                rows = [(f"doc-{i:03d}.pdf", "pdf", 1000 + i, f"{self.MAIL_H}#attachment=a{i:03d}", [])
                        for i in range(n_atts)]
                return ["name", "extension", "size", "handle", "withheld"], rows[:cap] if cap else rows
            if "FROM emails" in sql:
                rows = [(dt.datetime(2026, 11, 3, 9, i), dt.date(2026, 11, 3), "ops@supplier.example",
                         f"Update {i}", "Short note", [], f"graph-mail://box-a/{'R' * 50}{i:02d}@ck", [])
                        for i in range(3)]
                return (["received_at", "received_date", "sender", "subject", "snippet", "attachments",
                         "handle", "withheld"], rows)
            return ["handle", "withheld"], []
        return responder

    def _po_package(self, n_atts: int) -> dict:
        pg = _FakePG(self._responder(n_atts))
        tool = pkg.PackageTools(base=SimpleNamespace())
        tool._run_scoped = lambda actor, work: work(pg)
        return tool.call(pkg.PO_PACKAGE, {"po": "50100"}, actor=None)

    def test_section_past_the_old_cap_comes_back_whole_when_it_fits(self):
        out = self._po_package(120)
        self.assertEqual(len(out["attachments"]), 120)
        self.assertEqual(out["summary"]["attachment_count"], 120)
        self.assertNotIn("attachments", out.get("truncated_sections") or [])
        self.assertFalse(out["truncated"])

    def test_small_budget_cuts_the_longest_section_by_size_and_says_how_much(self):
        whole = self._po_package(120)
        budget = pkg._firewalled_len(whole, pkg.PO_PACKAGE) // 2
        cut = pkg._fit_budget(whole, pkg.PO_PACKAGE, max_chars=budget, max_envelope_bytes=None)
        self.assertLessEqual(pkg._firewalled_len(cut, pkg.PO_PACKAGE), budget)
        shown = len(cut["attachments"])
        self.assertTrue(0 < shown < 120, shown)
        self.assertEqual(cut["attachments"], whole["attachments"][:shown])  # first rows kept
        self.assertIn("attachments", cut["truncated_sections"])
        self.assertEqual(cut["truncation_counts"]["attachments"], {"shown": shown, "total": 120})
        note = cut["truncation_note"]
        self.assertIn(f"attachments {shown} of 120 shown", note)
        self.assertIn("result window", note)
        self.assertIn("plx.sql", note)
        self.assertNotIn("row bound", note)
        # one row ceiling per tier: the short sections and the PO header stay whole
        self.assertEqual(len(cut["emails"]), 3)
        self.assertNotIn("emails", cut["truncation_counts"])
        self.assertEqual(len(cut["purchase_orders"]), 1)

    def test_a_party_key_that_is_not_a_list_never_breaks_the_cut(self):
        """The fitter never raises, whatever shape a payload has (12-05 review: a number
        under ``customers`` raised TypeError once the list guard was dropped)."""
        payload = {"ok": True, "customers": 5, "suppliers": True,
                   "attachments": [{"name": f"file-{n}.pdf", "handle": f"h{n}"} for n in range(3000)]}
        cut = pkg._fit_budget(payload, pkg.PO_PACKAGE, max_chars=20_000, max_envelope_bytes=None)
        self.assertEqual(cut["customers"], 5)
        self.assertLess(len(cut["attachments"]), 3000)
        self.assertIn("attachments", cut["truncation_counts"])

    def test_row_guard_still_marks_a_section_that_reaches_it(self):
        with mock.patch.object(pkg, "_SECTION_ROWS_GUARD", 50):
            out = self._po_package(120)
        self.assertEqual(len(out["attachments"]), 50)
        self.assertIn("attachments", out["truncated_sections"])
        self.assertIn("50-row guard", out["truncation_note"])
        self.assertIn("plx.sql", out["truncation_note"])


class NestedSeqScanPlanGuardTests(unittest.TestCase):
    def test_switches_to_hash_join_on_nested_loop_seq_scan_and_restores_on_non_equijoin(self):
        from operating import ontology_tools_sql_narrow as narrow

        bad_plan = [{
            "Plan": {
                "Node Type": "Nested Loop",
                "Total Cost": 34718.5,
                "Plans": [
                    {"Node Type": "Subquery Scan", "Total Cost": 1876.8, "Plan Rows": 1},
                    {"Node Type": "Seq Scan", "Relation Name": "sales_invoice_lines", "Total Cost": 32792.9},
                ],
            }
        }]
        hash_plan = [{
            "Plan": {
                "Node Type": "Hash Join",
                "Total Cost": 34699.9,
                "Plans": [
                    {"Node Type": "Seq Scan", "Relation Name": "sales_invoice_lines", "Total Cost": 32792.9},
                    {"Node Type": "Hash", "Total Cost": 1876.8},
                ],
            }
        }]
        disabled_plan = [{
            "Plan": {
                "Node Type": "Nested Loop",
                "Total Cost": 10000034724.6,
                "Plans": [
                    {"Node Type": "Subquery Scan", "Total Cost": 1876.8},
                    {"Node Type": "Seq Scan", "Relation Name": "sales_invoice_lines", "Total Cost": 32792.9},
                ],
            }
        }]
        self.assertTrue(narrow.has_nested_seq_scan(bad_plan[0]["Plan"]))
        self.assertFalse(narrow.has_nested_seq_scan(hash_plan[0]["Plan"]))

        class _FakeExplainPG:
            def __init__(self, alt):
                self.alt = alt
                self.stmts: list[str] = []

            def execute(self, sql, params=None):
                self.stmts.append(sql)
                return _FakeCursor(["QUERY PLAN"], [(self.alt,)])

        pg_ok = _FakeExplainPG(hash_plan)
        got = narrow.avoid_nested_seq_scan(pg_ok, "SELECT 1", bad_plan)
        self.assertEqual(got, hash_plan)
        self.assertEqual(pg_ok.stmts[0], "SET LOCAL enable_nestloop = off")
        self.assertNotIn("SET LOCAL enable_nestloop = on", pg_ok.stmts)

        pg_fallback = _FakeExplainPG(disabled_plan)
        got2 = narrow.avoid_nested_seq_scan(pg_fallback, "SELECT 1", bad_plan)
        self.assertEqual(got2, bad_plan)
        self.assertIn("SET LOCAL enable_nestloop = off", pg_fallback.stmts)
        self.assertIn("SET LOCAL enable_nestloop = on", pg_fallback.stmts)


class PurchaseOrderTotalsSayWhatTheyLeaveOut(unittest.TestCase):
    """``purchase_orders.total`` is NULL where no price is verified: a sum over it leaves those
    orders out, so every package sum carries how many (never a total silently short)."""

    def test_the_all_orders_aggregate_counts_orders_with_no_total_per_scope(self):
        rows = [
            {"status": "open", "pilot": False, "currency": "CAD", "n": 5,
             "total_amt": Decimal("100"), "unpriced": 2},
            {"status": "open", "pilot": True, "currency": "CAD", "n": 3,
             "total_amt": None, "unpriced": 3},
            {"status": "closed", "pilot": False, "currency": "USD", "n": 1,
             "total_amt": Decimal("7"), "unpriced": 0},
        ]
        got = pkg._summarize_po_agg(rows, include_pilot=True)
        self.assertEqual(got["unpriced"], {"po": 5, "non_pilot": 2, "pilot": 3})
        self.assertEqual(got["po_totals_by_currency"], {"CAD": "100.00", "USD": "7.00"})
        self.assertEqual(pkg._summarize_po_agg(rows, include_pilot=False)["unpriced"]["po"], 2)

    def test_the_row_fallback_counts_a_missing_total_not_a_zero(self):
        rows = [{"total": None}, {"total": Decimal("0")}, {"total": Decimal("4")}, {}]
        self.assertEqual(pkg._unpriced_count(rows), 2)

    def test_a_suppliers_open_orders_count_those_with_no_total_beside_the_sum(self):
        import psycopg
        from operating.tests import pg_testdb
        name, dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, name)
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute("CREATE TABLE purchase_orders (handle text, supplier_handle text, "
                      "status text, total numeric, total_currency text, record_class text)")
            for h, total in (("a", "10"), ("b", "5.5"), ("c", None), ("d", None), ("e", None)):
                c.execute("INSERT INTO purchase_orders VALUES (%s, 's1', 'open', %s, 'CAD')",
                          (h, total))
            c.execute("INSERT INTO purchase_orders VALUES ('x', 's1', 'closed', NULL, 'CAD')")
            cur = c.execute(pkg.party_open_pos_sql(), {"h": ["s1"]})
            cols = [d.name for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["open"], rows[0]["open_value"], rows[0]["open_unpriced"]),
                         (5, Decimal("15.5"), 3))


if __name__ == "__main__":
    unittest.main()
