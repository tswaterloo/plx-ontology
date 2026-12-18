"""Wave 21E unit tests: BC deep-links, Planner/SharePoint-List/Calendar source schemes,
Ask evidence schemes & systems, Home staff TTL cache, and fail-closed reply exclusion.

Evidence label: isolated-fixture (synthetic handles/records only)."""
from __future__ import annotations

from datetime import date, datetime, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from operating.mcp_server_catalog import CAPTURED_RECORD_SCHEMES
from operator_api import ask_evidence, briefs, home_needs, models as m, source_links
from operator_api.backend_screens import ScreensMixin
from operator_api.workspace.object_workspace import CAPTURED_SOURCE_SCHEMES, SOURCE_SCHEMES


_BC_COMPANY_GUID = "fbd2ba74-f148-f111-b476-7ced8db443c4"
_BC_ENV = {"PLX_BC_WEB_URL": "https://businesscentral.dynamics.com/t/Production?company=Default"}


class BcDeepLinkTests(unittest.TestCase):
    def test_po_line_never_uses_item_code_and_fails_closed_without_header_number(self) -> None:
        line_h = f"bc://production/{_BC_COMPANY_GUID}/purchaseOrderLines/line-uuid-1"
        url, label = source_links.resolve_external_link(
            line_h,
            record_type="PurchaseOrderLine",
            fields={"item_code": "SYNTH-ITEM-99", "description": "Synthetic component"},
            environ=_BC_ENV,
        )
        self.assertIsNone(url)
        self.assertIsNone(label)

        # Even if caller mistakenly passes item_code as explicit number alongside fields
        url2, _ = source_links.resolve_external_link(
            line_h,
            record_type="PurchaseOrderLine",
            number="SYNTH-ITEM-99",
            fields={"item_code": "SYNTH-ITEM-99"},
            environ=_BC_ENV,
        )
        self.assertIsNone(url2)

        # Regression: ask_evidence passing header record_type="PurchaseOrder" on a
        # purchaseOrderLines handle with fields={"number": "5254", "item_code": "5254"}
        # MUST fail closed to (None, None) because the handle entity is a line type!
        url_header_override, lbl_header_override = source_links.resolve_external_link(
            line_h,
            record_type="PurchaseOrder",
            number="5254",
            fields={"number": "5254", "item_code": "5254"},
            environ=_BC_ENV,
        )
        self.assertIsNone(url_header_override)
        self.assertIsNone(lbl_header_override)

        # Boolean explicit_number is ignored rather than stringified to "True"
        url_bool, _ = source_links.resolve_external_link(
            line_h,
            record_type="PurchaseOrderLine",
            number=True,  # type: ignore[arg-type]
            environ=_BC_ENV,
        )
        self.assertIsNone(url_bool)

        # When parent po_number IS present, line links cleanly to PurchaseOrder header page 50
        url3, label3 = source_links.resolve_external_link(
            line_h,
            record_type="PurchaseOrderLine",
            fields={"item_code": "SYNTH-ITEM-99", "po_number": "PO-SYNTH-500"},
            environ=_BC_ENV,
        )
        self.assertIsNotNone(url3)
        self.assertIn("page=50", url3)
        self.assertIn("PO-SYNTH-500", url3)
        self.assertNotIn("SYNTH-ITEM-99", url3)
        self.assertEqual(label3, "Open in Business Central")

    def test_bc_odata_single_quote_escaped_and_doc_header_rejects_item_code(self) -> None:
        cust_h = f"bc://production/{_BC_COMPANY_GUID}/customers/cust-quote-1"
        url, _ = source_links.resolve_external_link(
            cust_h,
            record_type="Customer",
            fields={"erp_code": "O'BRIEN-01"},
            environ=_BC_ENV,
        )
        self.assertIsNotNone(url)
        self.assertIn("O%27%27BRIEN-01", url)

        po_h = f"bc://production/{_BC_COMPANY_GUID}/purchaseOrders/po-uuid-1"
        url_bad, _ = source_links.resolve_external_link(
            po_h,
            record_type="PurchaseOrder",
            fields={"number": "5254", "item_code": "5254"},
            environ=_BC_ENV,
        )
        self.assertIsNone(url_bad)

    def test_so_and_si_lines_never_use_item_code(self) -> None:
        so_line = f"bc://production/{_BC_COMPANY_GUID}/salesOrderLines/sol-1"
        si_line = f"bc://production/{_BC_COMPANY_GUID}/salesInvoiceLines/sil-1"
        self.assertEqual(
            source_links.resolve_external_link(
                so_line, fields={"item_code": "SKU-1", "sku": "SKU-1"}, environ=_BC_ENV
            ),
            (None, None),
        )
        self.assertEqual(
            source_links.resolve_external_link(
                si_line, fields={"item_no": "SKU-2"}, environ=_BC_ENV
            ),
            (None, None),
        )
        so_url, _ = source_links.resolve_external_link(
            so_line, fields={"item_code": "SKU-1", "order_number": "SO-SYNTH-77"}, environ=_BC_ENV
        )
        self.assertIn("page=42", so_url or "")
        self.assertIn("SO-SYNTH-77", so_url or "")

    def test_customer_resolves_via_erp_code(self) -> None:
        cust_h = f"bc://production/{_BC_COMPANY_GUID}/customers/cust-uuid-1"
        url, label = source_links.resolve_external_link(
            cust_h,
            record_type="Customer",
            fields={"erp_code": "CUST-SYNTH-01", "name": "Synthetic Customer"},
            environ=_BC_ENV,
        )
        self.assertIsNotNone(url)
        self.assertIn("page=21", url)
        self.assertIn("CUST-SYNTH-01", url)
        self.assertEqual(label, "Open in Business Central")

    def test_purchase_invoice_receipt_shipment_pages_configured(self) -> None:
        cases = [
            ("purchaseInvoices", "PurchaseInvoice", "PI-SYNTH-10", "page=138"),
            ("purchaseReceipts", "Receipt", "PR-SYNTH-20", "page=136"),
            ("salesShipments", "Shipment", "SH-SYNTH-30", "page=130"),
        ]
        for entity, rtype, num, expected_page in cases:
            with self.subTest(rtype=rtype):
                h = f"bc://production/{_BC_COMPANY_GUID}/{entity}/id-1"
                url, label = source_links.resolve_external_link(
                    h,
                    record_type=rtype,
                    fields={"bc_number": num},
                    environ=_BC_ENV,
                )
                self.assertIsNotNone(url)
                self.assertIn(expected_page, url)
                self.assertIn(num, url)
                self.assertEqual(label, "Open in Business Central")


class PlannerAndSharePointListLinksTests(unittest.TestCase):
    def test_planner_task_url_builder_and_fail_closed(self) -> None:
        h = "planner-task://Plan%20One/Task_42@gen1-10"
        url, label = source_links.resolve_external_link(h)
        self.assertEqual(
            url,
            "https://planner.cloud.microsoft/webui/plan/Plan%20One/view/board/task/Task_42",
        )
        self.assertEqual(label, "Open in Planner")
        # Malformed or path-traversal planner handle fails closed
        self.assertEqual(source_links.resolve_external_link("planner-task://only-one-part"), (None, None))
        self.assertEqual(source_links.resolve_external_link("planner-task://p/a/b"), (None, None))
        self.assertEqual(source_links.resolve_external_link("planner-task://../t1"), (None, None))
        self.assertEqual(source_links.resolve_external_link("planner-task://p1/.."), (None, None))
        self.assertEqual(source_links.resolve_external_link("planner-task://./t1"), (None, None))

    def test_sharepoint_list_url_reads_capture_db_weburl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / "sharepoint-list-capture").mkdir(parents=True)
            site = "contoso.sharepoint.com,11111111-1111-4111-8111-111111111111,22222222-2222-4222-8222-222222222222"
            list_id = "33333333-3333-4333-8333-333333333333"
            stored_path = f"{site.replace(',', '%2C')}/{list_id}/42"
            with sqlite3.connect(state / "sharepoint-list-capture" / "capture.db") as c:
                c.execute(
                    "CREATE TABLE versions (capture_id INTEGER PRIMARY KEY, kind TEXT, "
                    "path TEXT, payload TEXT, superseded_at TEXT)"
                )
                c.execute(
                    "INSERT INTO versions VALUES (1, 'sharepoint_list', ?, ?, NULL)",
                    (
                        stored_path,
                        json.dumps({"row": {"id": "42", "webUrl": "https://contoso.sharepoint.com/sites/Ops/Lists/Tracker/42_.000"}}),
                    ),
                )
            h_enc = f"sharepoint-list://{stored_path}@gen1-1"
            h_raw = f"sharepoint-list://{site}/{list_id}/42@gen1-1"
            h_miss = f"sharepoint-list://{stored_path.replace('/42', '/999')}@gen1-2"
            got = source_links.resolve_external_links_batch(
                [{"handle": h_enc}, {"handle": h_raw}, {"handle": h_miss}],
                state_dir=state,
            )
            self.assertEqual(
                got[h_enc],
                ("https://contoso.sharepoint.com/sites/Ops/Lists/Tracker/DispForm.aspx?ID=42", "Open in SharePoint"),
            )
            self.assertEqual(
                got[h_raw],
                ("https://contoso.sharepoint.com/sites/Ops/Lists/Tracker/DispForm.aspx?ID=42", "Open in SharePoint"),
            )
            self.assertNotIn(h_miss, got)


class SourceSchemesAndBackendScreensTests(unittest.TestCase):
    def test_source_schemes_include_all_rescued_schemes_without_breaking_captured_contract(self) -> None:
        self.assertEqual(set(CAPTURED_SOURCE_SCHEMES), set(CAPTURED_RECORD_SCHEMES))
        for scheme in (
            "planner-task://",
            "sharepoint-list://",
            "calendar-event://",
            "meeting-transcript://",
            "portal://",
            "mission-control://",
        ):
            self.assertIn(scheme, SOURCE_SCHEMES)

    def test_calendar_source_view_and_source_records_prefer_pg_door_over_worker(self) -> None:
        class _Harness(ScreensMixin):
            def __init__(self) -> None:
                self.reads = MagicMock()
                self.reads.run.side_effect = AssertionError("worker should not be called")
                self.agent_ask = None

            def _labelled(self, reader, payload, path):
                return payload

        harness = _Harness()
        reader = SimpleNamespace(key="r-1", session=SimpleNamespace())
        fake_sv = m.SourceView(
            handle="calendar-event://mbx-1/ev-1@v1",
            system="Calendar",
            label="Calendar event",
            kind="record",
            title="Synthetic Standup",
        )
        with patch.object(harness, "_pg_calendar_source", return_value=fake_sv) as mock_cal:
            got_sv = harness._source_view(reader, "calendar-event://mbx-1/ev-1@v1", 0)
            got_rec = harness.source_records(reader, "calendar-event://mbx-1/ev-1@v1")
        self.assertEqual(got_sv.title, "Synthetic Standup")
        self.assertTrue(got_rec.served)
        self.assertEqual(got_rec.records, [])
        self.assertEqual(mock_cal.call_count, 2)
        harness.reads.run.assert_not_called()

    def test_planner_and_sharepoint_list_use_pg_record_fast_path(self) -> None:
        class _Harness(ScreensMixin):
            def __init__(self) -> None:
                self.reads = MagicMock()
                self.reads.run.side_effect = AssertionError("worker should not be called")
                self.agent_ask = None

            def _labelled(self, reader, payload, path):
                return payload

        harness = _Harness()
        reader = SimpleNamespace(key="r-1", session=SimpleNamespace())
        for h, sys_name in (
            ("planner-task://plan-1/task-1@v1", "Planner"),
            ("sharepoint-list://site,1,2/list-1/5@v1", "File"),
        ):
            fake_sv = m.SourceView(
                handle=h,
                system=sys_name,
                label="Record",
                kind="record",
                title="Synthetic Item",
            )
            with patch.object(harness, "_pg_record_source", return_value=fake_sv) as mock_rec:
                sv = harness._source_view(reader, h, 0)
                sr = harness.source_records(reader, h)
            self.assertEqual(sv.handle, h)
            self.assertTrue(sr.served)
            self.assertEqual(mock_rec.call_count, 2)
        harness.reads.run.assert_not_called()


class AskEvidenceSchemesAndSystemsTests(unittest.TestCase):
    def test_sharepoint_list_citations_kept_and_sage_views_not_mislabeled_bc(self) -> None:
        sp_list_h = "sharepoint-list://contoso.sharepoint.com%2C1%2C2/list-guid/7@v1"
        events = [
            {
                "name": "plx.open",
                "result": json.dumps({
                    "citation": sp_list_h,
                    "title": "Synthetic Quality Tracker Row 7",
                    "text": "Status Open",
                }),
            },
            {
                "name": "plx.sql",
                "result": json.dumps({
                    "views": ["sales_invoices"],
                    "columns": ["invoice_number", "customer", "total"],
                    "rows": [{"cite": "sql://r1#row=0", "cells": ["INV-SYNTH-900", "Synth Co", 1250]}],
                }),
            },
            {
                "name": "plx.sql",
                "result": json.dumps({
                    "views": ["records"],
                    "columns": ["number", "system", "label"],
                    "rows": [{"cite": "sql://r2#row=0", "cells": ["REC-SYNTH-44", "portal", "Synth Record"]}],
                }),
            },
        ]
        items = ask_evidence.evidence_items(events)
        by_h = {it["handle"]: it for it in items}
        self.assertIn(sp_list_h, by_h)
        self.assertEqual(by_h[sp_list_h]["kind"], "SharePoint list item")
        self.assertEqual(by_h[sp_list_h]["system"], "File")

        inv_item = by_h[ask_evidence.row_handle("sales_invoices", "INV-SYNTH-900", "Synth Co")]
        self.assertEqual(inv_item["system"], "Sage")

        rec_item = by_h["record://records/REC-SYNTH-44"]
        self.assertEqual(rec_item["system"], "Portal")

        # Verify all Sage-only AR/AP views map to Sage and generic records/record_links are not BC
        for view in ("customer_balances", "supplier_balances", "supplier_invoices",
                     "sales_invoices", "sales_orders"):
            self.assertEqual(ask_evidence._VIEW_TO_SYSTEM.get(view), "Sage")
        self.assertIsNone(ask_evidence._VIEW_TO_SYSTEM.get("records"))
        self.assertIsNone(ask_evidence._VIEW_TO_SYSTEM.get("record_links"))

    def test_ask_evidence_forwards_erp_code_and_bc_number_into_deep_links(self) -> None:
        cust_h = f"bc://production/{_BC_COMPANY_GUID}/customers/c-99"
        rcpt_h = f"bc://production/{_BC_COMPANY_GUID}/purchaseReceipts/r-99"
        events = [
            {
                "name": "plx.sql",
                "result": json.dumps({
                    "views": ["customers"],
                    "columns": ["handle", "erp_code", "name"],
                    "rows": [{"cite": "sql://c#row=0", "cells": [cust_h, "CUST-SYNTH-99", "Synth Buyer"]}],
                }),
            },
            {
                "name": "plx.sql",
                "result": json.dumps({
                    "views": ["receipts"],
                    "columns": ["handle", "bc_number"],
                    "rows": [{"cite": "sql://r#row=0", "cells": [rcpt_h, "PR-SYNTH-99"]}],
                }),
            },
        ]
        items = ask_evidence.evidence_items(events, environ=_BC_ENV)
        by_h = {it["handle"]: it for it in items}
        self.assertIn("page=21", by_h[cust_h]["external_url"] or "")
        self.assertIn("CUST-SYNTH-99", by_h[cust_h]["external_url"] or "")
        self.assertIn("page=136", by_h[rcpt_h]["external_url"] or "")
        self.assertIn("PR-SYNTH-99", by_h[rcpt_h]["external_url"] or "")


if __name__ == "__main__":
    unittest.main()


class SourceTableRowsOpenTests(unittest.TestCase):
    """12-10..16 live: a row of a source system's own table (the Ask's raw Sage reads) read no
    business view, so it became ``record://records/<number>`` titled "Records" that never
    opened (455 sources in 57 of 344 answers; 12-14 June revenue: UNIS09 404). Its number is
    looked for in its kind's views; the statement's own views still decide first."""

    def find(self, held):
        calls = []

        def find(view, column, number, party=None):
            calls.append((view, column, number))
            return held.get((view, column, number), [])
        return find, calls

    def test_a_source_table_row_opens_as_its_kinds_record(self) -> None:
        events = [{"name": "plx.sql", "result": json.dumps({
            "result": "sql://abcdef0123456789abcd", "views": [],
            "columns": ["customer_code", "customer", "amount_due"],
            "rows": [{"cite": "sql://abcdef0123456789abcd#row=0", "cells": ["SYN09", "Synth Ltd", 10]},
                     {"cite": "sql://abcdef0123456789abcd#row=1", "cells": ["SYN10", "Other Ltd", 5]}]})}]
        find, calls = self.find({("customers", "customer_code", "SYN09"): ["sage://customer/SYN09@v1"]})
        items = ask_evidence.evidence_items(events, find_rows=find)
        by_title = {it["title"]: it for it in items}
        found = by_title["Customer SYN09 · Synth Ltd"]
        self.assertEqual(found["handle"], "sage://customer/SYN09@v1")
        self.assertTrue(found["open_url"])
        # none found: the row stays its snapshot, said as a customer, never a fake link
        other = by_title["Customer SYN10 · Other Ltd"]
        self.assertTrue(other["handle"].startswith("record://"))
        self.assertFalse(other["open_url"])
        # the source page opens an old record://records handle the same way
        self.assertEqual(ask_evidence.row_record(find, "record://records/SYN09"),
                         "sage://customer/SYN09@v1")

    def test_the_statements_own_view_decides_before_the_kind(self) -> None:
        events = [{"name": "plx.sql", "result": json.dumps({
            "result": "sql://bbcdef0123456789abcd", "views": ["sales_invoices"],
            "columns": ["order_number", "customer", "total"],
            "rows": [{"cite": "sql://bbcdef0123456789abcd#row=0", "cells": ["OR9", "Synth Co", 1]}]})}]
        find, calls = self.find({
            ("sales_invoices", "order_number", "OR9"): ["sage://order/OR9@v1"],
            ("sales_orders", "order_number", "OR9"): ["portal://order/OR9-other@v1"]})
        items = ask_evidence.evidence_items(events, find_rows=find)
        self.assertEqual([it["handle"] for it in items if it.get("open_url")
                          and "OR9" in it["title"]], ["sage://order/OR9@v1"])
        self.assertNotIn(("sales_orders", "order_number", "OR9"), calls)
