"""Schema-contract unit tests for all 14 ``operating.assist_workflows.EVENT_KINDS`` triggers.

Verifies every event kind queries ONLY real ``biz.*`` tables, columns, and alert rules
(matching the live business views in ``operating/pg/business_views.py`` and
``operating/pg/alerts.py``), and tests ``metric_threshold`` operators and unknown-metric fallback.
"""
from __future__ import annotations

import datetime as dt
import os
import re
import unittest
from typing import Any

from operating import assist_workflows as aw


# Canonical live ``biz.*`` table columns verified against information_schema.columns.
LIVE_BIZ_SCHEMA: dict[str, set[str]] = {
    "emails": {
        "handle", "mailbox", "sender", "subject", "received_at", "is_bulk",
        "ai_ok", "excluded", "rec_marks", "object_ids",
    },
    "teams_messages": {
        "handle", "sender", "author", "subject", "said", "created_at",
        "ai_ok", "excluded", "rec_marks", "object_ids", "audience_keys",
    },
    "alerts": {
        "rule", "kind", "record_table", "handle", "topic", "concerns",
        "private", "mailbox", "why", "since", "first_seen", "last_seen",
        "state", "units", "objects", "access_class", "needs", "col_needs", "ai_ok",
    },
    "purchase_orders": {
        "handle", "po_number", "supplier_po_number", "supplier", "verdict", "days_late",
        "record_class", "access_class", "ai_ok",
    },
    "sales_orders": {
        "order_number", "customer", "customer_code", "order_date",
        "required_date", "status", "handle", "ai_ok",
    },
    "shipments": {
        "shipment_number", "ship_date", "delivery_date", "status",
        "customer", "order_number", "handle", "ai_ok",
    },
    "supplier_invoices": {
        "supplier", "supplier_code", "document_number", "document_type",
        "document_date", "due_date", "amount_due", "handle", "ai_ok",
    },
    "customer_balances": {
        "customer", "customer_code", "document_number", "document_type",
        "document_date", "due_date", "amount_due", "amount_due_currency",
        "days_overdue", "aging_bucket", "as_of", "handle", "ai_ok",
    },
    "receipts": {
        "receipt_number", "received_date", "status", "po_number",
        "supplier", "vendor_number", "handle", "ai_ok",
    },
    "batches": {
        "batch_code", "lot_number", "product", "item_code", "status",
        "quality_status", "on_hold", "released_date", "handle", "ai_ok",
    },
    "sharepoint_files": {
        "modified_at", "modified_date", "name", "path", "size", "mime_type",
        "handle", "object_ids", "audience_keys", "rec_marks", "ai_ok", "excluded",
    },
    "measure_values": {
        "measure", "version", "dims", "period", "access_class", "col_class",
        "n", "sum", "as_of", "handle",
    },
    "measure_stamps": {"measure", "version", "as_of"},
}

VALID_ALERT_RULES: frozenset[str] = frozenset({
    "customer_demand_drop",
    "customer_order_late",
    "customer_order_open_long",
    "customer_order_slower_than_usual",
    "customer_price_drop",
    "lot_on_hold",
    "model_alert",
    "needs_my_reply",
    "negative_margin",
    "po_late",
    "po_undated",
    "price_below_cost",
    "price_below_typical",
    "vendor_no_reply",
})


class _Cursor:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None


class _SchemaValidatingPg:
    """Fake PG connection that enforces ``LIVE_BIZ_SCHEMA`` and ``VALID_ALERT_RULES``."""

    def __init__(self, rows_by_table: dict[str, list[tuple[Any, ...]]] | None = None) -> None:
        self.rows_by_table = dict(rows_by_table or {})
        self.queries: list[tuple[str, Any]] = []

    def execute(self, sql: str, params: Any = None) -> _Cursor:
        self.queries.append((sql, params))
        low = " ".join(sql.lower().split())
        if "information_schema.columns" in low:
            _schema, table = params
            cols = sorted(LIVE_BIZ_SCHEMA.get(str(table), ()))
            return _Cursor([(c,) for c in cols])
        if "to_regclass('biz.staff')" in low:
            return _Cursor([(False,)])
        if "to_regclass('biz.access_classes')" in low or "to_regclass('biz.col_classes')" in low:
            return _Cursor([(True,)])
        if "to_regclass('search.audience_units')" in low:
            return _Cursor([(False,)])
        if "from biz.access_classes" in low:
            return _Cursor([(1, ["bc:po"], ["[]"], [], False)])
        if "from biz.col_classes" in low:
            return _Cursor([(0, {}, {})])
        if "from biz.mailbox_owners" in low:
            return _Cursor([(["owner@petralab.com"],)])
        if "from biz.staff" in low:
            return _Cursor([])
        if "from assist.matters" in low:
            return _Cursor(self.rows_by_table.get("assist.matters", []))
        if "from assist.readings" in low:
            # Verify biz.teams_messages is referenced cleanly
            assert "biz.teams_messages" in low, f"unexpected teams SQL: {sql}"
            return _Cursor(self.rows_by_table.get("teams_messages", []))

        m = re.search(r"\bfrom\s+biz\.([a-z_][a-z0-9_]*)\b", low)
        if m:
            table = m.group(1)
            assert table in LIVE_BIZ_SCHEMA, f"Query referenced nonexistent table biz.{table}: {sql}"
            if table == "alerts":
                rule = params[0] if params else None
                assert rule in VALID_ALERT_RULES, f"Query referenced nonexistent biz.alerts rule {rule!r}"
            # Ensure none of the known-bogus legacy column names appear in the SQL
            for bad_col in (
                "customer_name", "supplier_name", "invoice_date", "posting_date",
                "invoice_number", "receipt_date", "released_at", "release_date",
                "batch_number", "product_name", "biz.documents",
            ):
                assert bad_col not in low, f"Bogus legacy identifier {bad_col!r} in SQL for biz.{table}: {sql}"
            return _Cursor(self.rows_by_table.get(table, []))
        return _Cursor([])


class WorkflowEventsSchemaContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self._old_full = os.environ.get("PLX_FULL_READERS")
        os.environ["PLX_FULL_READERS"] = "owner@petralab.com"

    def tearDown(self) -> None:
        if self._old_full is None:
            os.environ.pop("PLX_FULL_READERS", None)
        else:
            os.environ["PLX_FULL_READERS"] = self._old_full

    def test_all_14_event_kinds_query_valid_biz_tables_columns_and_rules(self):
        now = dt.datetime(2026, 12, 1, 12, 0, tzinfo=dt.timezone.utc)
        since = now - dt.timedelta(days=7)
        pg = _SchemaValidatingPg(rows_by_table={
            "emails": [("em://1", "rep@croda.com", "Lead time", now)],
            "teams_messages": [("tm://1", "Jane", "Batch update", now, now, "teams:channel:1")],
            "purchase_orders": [("po://1", "106001", "DSM", 3, now.date().isoformat())],
            "alerts": [("cu://1", "Three Ships orders fell", now)],
            "assist.matters": [("mc-question:q1", "Approve formula?", now)],
            "sales_orders": [("so://1", "SO-383", "Three Ships", now.date())],
            "shipments": [("sh://1", "SH-900", "Three Ships", now.date())],
            "supplier_invoices": [("si://1", "INV-77", "Croda", now.date())],
            "customer_balances": [("cb://1", "IN000366", "Three Ships", 64103.36, "CAD", 32, now.date())],
            "receipts": [("rc://1", "RC-42", "DSM", now.date())],
            "batches": [("bt://1", "BC-26303C", "Jelly Drops", now.date())],
            "sharepoint_files": [("sp://1", "SOP-101.docx", now)],
            "measure_values": [("late_orders", {}, "now", 12, now)],
        })

        triggers: dict[str, dict[str, Any]] = {
            "mail_from": {"event": "mail_from", "sender": "croda.com"},
            "teams_from": {"event": "teams_from", "sender": "Jane"},
            "po_late": {"event": "po_late", "supplier": "DSM"},
            "mc_question": {"event": "mc_question"},
            "qc_hold": {"event": "qc_hold", "product": "Jelly"},
            "sales_order_created": {"event": "sales_order_created", "customer": "Three Ships"},
            "shipment_posted": {"event": "shipment_posted", "customer": "Three Ships"},
            "supplier_invoice_received": {"event": "supplier_invoice_received", "supplier": "Croda"},
            "invoice_overdue": {"event": "invoice_overdue", "customer": "Three Ships"},
            "receipt_posted": {"event": "receipt_posted", "supplier": "DSM"},
            "batch_released": {"event": "batch_released", "product": "Jelly"},
            "customer_change": {"event": "customer_change", "customer": "Three Ships"},
            "sharepoint_updated": {"event": "sharepoint_updated", "keyword": "SOP"},
            "metric_threshold": {"event": "metric_threshold", "metric": "late_orders", "operator": "gt", "threshold": "5"},
            "custom": {"event": "custom", "condition": "Any raw material drops below 500 kg", "check_every_hours": 4},
        }
        self.assertEqual(set(triggers.keys()), set(aw.EVENT_KINDS))
        self.assertEqual(len(aw.EVENT_KINDS), 15)

        for ev in aw.EVENT_KINDS:
            wf = {
                "workflow_id": f"wf_{ev}",
                "person": "owner@petralab.com",
                "trigger": triggers[ev],
                "active_since": since,
                "instruction": "Handle it.",
            }
            matches = aw._match_events(pg, wf)
            self.assertEqual(len(matches), 1, f"Event {ev} failed to produce expected match")

        # Verify specific fixed details
        sp_sqls = [sql for sql, _ in pg.queries if "sharepoint_files" in sql.lower()]
        self.assertTrue(sp_sqls, "sharepoint_updated must query biz.sharepoint_files")
        self.assertIn("path", sp_sqls[0].lower())

        cb_sqls = [sql for sql, _ in pg.queries if "customer_balances" in sql.lower()]
        self.assertTrue(cb_sqls, "invoice_overdue must query biz.customer_balances")

        cc_params = [p for sql, p in pg.queries if "from biz.alerts" in sql.lower() and p and p[0] == "model_alert"]
        self.assertTrue(cc_params, "customer_change must read the owner's model alerts (rule 'model_alert')")
        po_sqls = [sql for sql, _ in pg.queries if "from biz.purchase_orders" in sql.lower()]
        self.assertTrue(po_sqls, "po_late must query the purchase_orders view, not biz.alerts")

    def test_metric_threshold_operators_and_unknown_metric_safe_fallback(self):
        now = dt.datetime(2026, 12, 1, 12, 0, tzinfo=dt.timezone.utc)
        since = now - dt.timedelta(days=1)

        pg = _SchemaValidatingPg(rows_by_table={
            "measure_values": [("late_orders", {}, "now", 10, now)],
        })
        for op, thresh, should_fire in [
            ("gt", "9", True),
            ("gt", "10", False),
            ("gte", "10", True),
            ("lt", "11", True),
            ("lt", "10", False),
            ("lte", "10", True),
        ]:
            wf = {
                "person": "owner@petralab.com",
                "trigger": {"event": "metric_threshold", "metric": "late_orders", "operator": op, "threshold": thresh},
                "active_since": since,
                "instruction": "Alert me.",
            }
            got = aw._match_events(pg, wf)
            self.assertEqual(bool(got), should_fire, f"op={op} thresh={thresh}")

        # Unknown metric or invalid threshold must never crash, returning [] cleanly.
        empty_pg = _SchemaValidatingPg(rows_by_table={"measure_values": []})
        for bad_trig in [
            {"event": "metric_threshold", "metric": "nonexistent_kpi_xyz", "operator": "gt", "threshold": "5"},
            {"event": "metric_threshold", "metric": "late_orders", "operator": "gt", "threshold": "not-a-number"},
            {"event": "metric_threshold"},
        ]:
            wf = {"person": "owner@petralab.com", "trigger": bad_trig, "active_since": since, "instruction": "Alert me."}
            self.assertEqual(aw._match_events(empty_pg, wf), [])


if __name__ == "__main__":
    unittest.main()
