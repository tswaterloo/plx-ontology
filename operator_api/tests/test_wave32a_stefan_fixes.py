"""Wave 32A unit tests: leaked grounding opener guard, SharePoint SQL 0-rows note,
Portal batch / BC product / FileMaker / SQL calculation links, and team_view PG alerts.

SYNTHETIC fixtures only. Evidence label: ``isolated-fixture``."""
from __future__ import annotations

from datetime import date, datetime, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import quote

from operating.agent_session import AgentRun
from operating import ontology_tools_sql as ots
from operating.pg import alerts as pg_alerts
from operator_api import ask_evidence, portal_ids, simple_ask as sa, source_links
from operator_api.team_view import TeamViewMixin


_BC_COMPANY = "fbd2ba74-f148-f111-b476-7ced8db443c4"
_BC_ENV = {"PLX_BC_WEB_URL": "https://businesscentral.dynamics.com/t/Production?company=Default"}
_PORTAL_ENV = {"PLX_PORTAL_WEB_URL": "https://portal.example"}


def _sql_event(
    rows: list[list[object]],
    *,
    columns: list[str] | None = None,
    sql: str = "SELECT customer, total FROM sales_invoice_lines",
    rid: str = "sql://0123456789abcdef0123",
) -> dict:
    cols = columns or ["customer", "total"]
    return {
        "type": "tool_call",
        "name": "plx.sql",
        "is_error": False,
        "arguments": {"sql": sql},
        "result": json.dumps({
            "result": rid,
            "columns": cols,
            "rows": [{"cite": f"{rid}#row={i}", "cells": r} for i, r in enumerate(rows)],
            "row_count": len(rows),
            "profile": {"rows": len(rows), "exact": True},
            "truncated": False,
        }),
    }


class GroundingOpenerGuardTests(unittest.TestCase):
    def test_strip_recheck_opener_removes_leaked_meta_sentence_and_preserves_normal_prose(self) -> None:
        self.assertEqual(
            sa._strip_recheck_opener(
                "I rechecked both figures and both are correct. A direct count gives 133 open orders."
            ),
            "A direct count gives 133 open orders.",
        )
        self.assertEqual(
            sa._strip_recheck_opener(
                "I verified the totals in plx.sql and confirmed they match.\n\nTotal revenue is $50,000 CAD."
            ),
            "Total revenue is $50,000 CAD.",
        )
        self.assertEqual(
            sa._strip_recheck_opener(
                "I rechecked both figures in plx.sql and both are correct. A direct count gives 133."
            ),
            "A direct count gives 133.",
        )
        self.assertEqual(
            sa._strip_recheck_opener(
                "After verifying both figures in SQL, both are accurate. Total is 133."
            ),
            "Total is 133.",
        )
        # Normal prose and digit-bearing opening sentences must NOT be dropped or corrupted
        for clean in (
            "A direct count gives 133 open orders.",
            "Verified total is 145,200.00 CAD.",
            "I checked Alice's email and found the quote. The price is $12.",
            "I verified with the warehouse team that PO 100432 arrived. Delivery was Tuesday.",
            # Digit-bearing opener carries real figures: never silently drop
            "I verified both figures — there are 133 open orders. Details follow.",
            "I rechecked the 2 totals and confirmed 145,200.00 CAD. Breakdown below.",
            # Single meta-sentence with nothing following is never emptied
            "I rechecked both figures and both are correct.",
        ):
            with self.subTest(clean=clean):
                self.assertEqual(sa._strip_recheck_opener(clean), clean)

    def test_numeric_grounding_gate_prompt_forbids_meta_talk_and_strips_leaked_opener(self) -> None:
        ev = _sql_event([["Alpha", "70000.00"], ["Beta", "75200.00"]])
        prompts: list[str] = []

        class _LeakySession:
            alive = True

            def turn(self, prompt: str, on_line, cancel=None, **kw):
                prompts.append(prompt)
                ev2 = _sql_event(
                    [["145200.00"]],
                    columns=["total"],
                    sql="SELECT SUM(total) AS total FROM sales_invoice_lines",
                    rid="sql://33333333333333333333",
                )
                return AgentRun(
                    events=[ev2],
                    final_text="I rechecked both figures and both are correct. A direct count gives 145,200.00 CAD.",
                    usage={"subtype": "success"},
                )

        gate = sa.numeric_grounding_for(asked=())
        bad_ran = AgentRun(
            events=[ev],
            final_text="Combined total is 145,230.50 CAD.",
            usage={"subtype": "success"},
        )
        out = gate(bad_ran, _LeakySession())
        self.assertEqual(len(prompts), 1)
        self.assertIn("NEVER mention that you rechecked, verified, or corrected figures", prompts[0])
        self.assertEqual(out.final_text, "A direct count gives 145,200.00 CAD.")


class SharePointSqlZeroRowsNoteTests(unittest.TestCase):
    def _present_with(self, *, views: list[str], rows: list[list[object]], sp_sql_gated: bool) -> dict:
        tool = ots.SqlTool(base=object())
        got = {
            "cols": ["n"] if rows else ["handle", "name"],
            "rows": rows,
            "stopped": False,
            "built": None,
            "profile": {"rows": len(rows), "exact": True},
            "sources": [],
            "read_at": {"read_from": "primary", "as_of": "2026-12-04T12:00:00+00:00"},
            "views": views,
            "withheld": {},
            "sp_sql_gated": sp_sql_gated,
        }
        with patch.object(tool, "_meanings", return_value={}), \
                patch.object(ots.sql_governed, "part", return_value={}):
            return tool._present("SELECT * FROM " + views[0], got, actor="staff-user", started=0.0)

    def test_note_fires_for_non_full_reader_on_empty_or_zero_count_sharepoint_sql(self) -> None:
        empty = self._present_with(views=["sharepoint_files"], rows=[], sp_sql_gated=True)
        self.assertEqual(empty.get("note"), ots.SHAREPOINT_SQL_GATED_NOTE)
        self.assertIn("sources=['sharepoint']", empty["note"])

        zero_cnt = self._present_with(views=["sharepoint_files"], rows=[[0]], sp_sql_gated=True)
        self.assertEqual(zero_cnt.get("note"), ots.SHAREPOINT_SQL_GATED_NOTE)

    def test_note_does_not_fire_for_full_reader_or_non_sharepoint_views(self) -> None:
        full_sp = self._present_with(views=["sharepoint_files"], rows=[], sp_sql_gated=False)
        self.assertNotIn("note", full_sp)

        other_view = self._present_with(views=["purchase_orders"], rows=[], sp_sql_gated=False)
        self.assertNotIn("note", other_view)


class SourceLinksWave32ATests(unittest.TestCase):
    def test_portal_batch_and_batch_calibration_urls_and_batch_code_sql_resolution(self) -> None:
        # Direct FileMaker batch handle -> /mrp/batching/{id}
        fm_batch = f"api://public.batch/{quote(json.dumps({'id': 10829}, separators=(',', ':')), safe='')}@v1"
        url, label = source_links.resolve_external_link(fm_batch, environ=_PORTAL_ENV)
        self.assertEqual(url, "https://portal.example/mrp/batching/10829")
        self.assertEqual(label, "Open in Portal")

        # batch_calibration handle is declared in ontology/source_links.json with twin -> portal.fm_batch
        cal_h = f"api://public.batch_calibration/{quote(json.dumps({'id': 42}, separators=(',', ':')), safe='')}@v1"
        cal_url, cal_label = source_links.resolve_external_link(
            cal_h,
            fields={portal_ids.twin_key("portal.fm_batch"): "11732"},
            environ=_PORTAL_ENV,
        )
        self.assertEqual(cal_url, "https://portal.example/mrp/batching/11732")
        self.assertEqual(cal_label, "Open in Portal")

        # SQL query over batches selecting batch_code (without handle column) resolves via find_rows -> Portal URL
        events = [{
            "name": "plx.sql",
            "result": json.dumps({
                "views": ["batches"],
                "columns": ["batch_code", "product", "status"],
                "rows": [
                    {"cite": "sql://0123456789abcdef0123#row=0", "cells": ["BC-26101A", "Mint Wash Bulk", "Allocated"]},
                ],
            }),
        }]
        items = ask_evidence.evidence_items(
            events,
            answer_text="Batch BC-26101A is currently Allocated.",
            find_rows=lambda view, col, num: [fm_batch] if (view == "batches" and col == "batch_code" and num == "BC-26101A") else [],
            environ=_PORTAL_ENV,
        )
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["handle"], fm_batch)
        self.assertEqual(items[0]["external_url"], "https://portal.example/mrp/batching/10829")
        self.assertEqual(items[0]["external_label"], "Open in Portal")

    def test_bc_product_url_resolves_even_from_generic_record_or_bc_capture(self) -> None:
        item_h = f"bc://production/{_BC_COMPANY}/items/item-guid-1@v1"

        # Even when record_type is generic "Record" (from biz.records), handle entity "items" wins -> page=30
        url, label = source_links.resolve_external_link(
            item_h,
            record_type="Record",
            fields={"item_code": "SYNTH-SKU-30"},
            environ=_BC_ENV,
        )
        self.assertIsNotNone(url)
        self.assertIn("page=30", url or "")
        self.assertIn("'Item'.'No.'%20IS%20'SYNTH-SKU-30'", url or "")
        self.assertEqual(label, "Open in Business Central")

        # When fields omit item_code/number, bc-capture lookup fills row.number -> page=30
        with tempfile.TemporaryDirectory() as tmp:
            bc_dir = Path(tmp) / "bc-capture"
            bc_dir.mkdir()
            conn = sqlite3.connect(bc_dir / "capture.sqlite")
            conn.execute(
                "CREATE TABLE versions (capture_id INTEGER PRIMARY KEY, kind TEXT, path TEXT, payload TEXT, superseded_at TEXT)"
            )
            conn.execute(
                "INSERT INTO versions (kind, path, payload) VALUES ('bc', ?, ?)",
                (
                    f"production/{_BC_COMPANY}/items/item-guid-1",
                    json.dumps({"row": {"id": "item-guid-1", "number": "SYNTH-CAP-99"}}),
                ),
            )
            conn.commit()
            conn.close()

            url2, label2 = source_links.resolve_external_link(
                item_h,
                fields={},
                state_dir=Path(tmp),
                environ=_BC_ENV,
            )
            self.assertIsNotNone(url2)
            self.assertIn("page=30", url2 or "")
            self.assertIn("'Item'.'No.'%20IS%20'SYNTH-CAP-99'", url2 or "")
            self.assertEqual(label2, "Open in Business Central")

            # Uppercase record GUID matches lowercased bc-capture path (capture_store._bc_path)
            upper_h = f"bc://PRODUCTION/{_BC_COMPANY.upper()}/items/ITEM-GUID-1@v1"
            url3, _ = source_links.resolve_external_link(
                upper_h,
                fields={},
                state_dir=Path(tmp),
                environ=_BC_ENV,
            )
            self.assertIsNotNone(url3)
            self.assertIn("'Item'.'No.'%20IS%20'SYNTH-CAP-99'", url3 or "")

            # Malformed bc:// paths fail closed early
            for bad_h in (
                f"bc://production/{_BC_COMPANY}/items",
                f"bc://production//items/item-guid-1",
            ):
                self.assertEqual(
                    source_links.resolve_external_link(bad_h, fields={}, state_dir=Path(tmp), environ=_BC_ENV),
                    (None, None),
                )

    def test_bc_document_headers_reject_item_number_and_product_code_as_header_number(self) -> None:
        po_h = f"bc://production/{_BC_COMPANY}/purchaseOrders/po-guid-1@v1"
        for bad_fields in (
            {"number": "SKU-99", "item_number": "SKU-99"},
            {"number": "PROD-7", "product_code": "PROD-7"},
            {"row.number": "SKU-88", "row.item_number": "SKU-88"},
            {"row.number": "PROD-8", "row.product_code": "PROD-8"},
        ):
            with self.subTest(bad_fields=bad_fields):
                self.assertEqual(
                    source_links.resolve_external_link(po_h, fields=bad_fields, environ=_BC_ENV),
                    (None, None),
                )

    def test_portal_ids_twin_lookup_uses_pk_sargable_normalized_any(self) -> None:
        executed: list[tuple[str, object]] = []

        class _FakeCur:
            def __init__(self, rows):
                self._rows = rows

            def fetchall(self):
                return self._rows

        class _FakePg:
            def execute(self, sql, params=None):
                executed.append((sql, params))
                if "FROM ontology.objects" in sql:
                    return _FakeCur([
                        ('Batch:portal.app_batch_record:{"id":"cmbr1"}', "portal.app_batch_record", '{"id":"cmbr1"}'),
                    ])
                if "UNION ALL" in sql:
                    return _FakeCur([
                        ('Batch:portal.app_batch_record:{"id":"cmbr1"}', "batch_code", "bc-1a"),
                    ])
                if "WHERE identifier_kind = %s" in sql:
                    kind, candidates, tb = params
                    assert kind == "batch_code" and tb == "portal.fm_batch"
                    return _FakeCur([
                        ('Batch:portal.fm_batch:{"id":11732}', "BC-1A"),
                    ]) if "BC-1A" in candidates else _FakeCur([])
                return _FakeCur([])

        h = f"api://public.app_batch_record/{quote(json.dumps({'id': 'cmbr1'}, separators=(',', ':')), safe='')}@v1"
        pages = {
            "app_batch_record": {
                "path": "/mrp/batching/{value}",
                "binding": "portal.app_batch_record",
                "twin": {"binding": "portal.fm_batch", "own": "batch_code", "theirs": "batch_code"},
            }
        }
        got = portal_ids.read(_FakePg(), portal_ids.needs([h], pages))
        self.assertEqual(got[h][portal_ids.twin_key("portal.fm_batch")], "11732")
        twin_sql, twin_params = next((s, p) for s, p in executed if "WHERE identifier_kind = %s" in s)
        self.assertIn("AND normalized = ANY(%s)", twin_sql)
        self.assertNotIn("upper(btrim(normalized))", twin_sql)
        self.assertEqual(twin_params[1], ["BC-1A", "bc-1a"])

    def test_filemaker_and_sql_calculation_no_link_reasons(self) -> None:
        fm_reason = source_links.no_link_reason("fm://batches/123", "FileMaker")
        self.assertIn("FileMaker (desktop)", fm_reason)
        self.assertIn("opens here", fm_reason)

        sql_reason = source_links.no_link_reason("sql://0123456789abcdef0123", "Sage")
        self.assertIn("calculation", sql_reason.lower())
        self.assertIn("opens here", sql_reason)


class TeamAlertsColumnTests(unittest.TestCase):
    def test_biz_page_alerts_exposes_concerns_and_excludes_mailbox(self) -> None:
        ddl = pg_alerts.page_view_ddl("biz", "biz_page")
        select_clause = ddl.split("FROM biz.alerts", 1)[0]
        self.assertIn("a.resolved_at, a.concerns", select_clause)
        self.assertNotIn("a.mailbox", select_clause)
        self.assertIn("AND NOT a.private AND a.mailbox IS NULL", ddl)

    def test_team_view_queries_concerns_without_mailbox_and_handles_missing_column(self) -> None:
        class _FakeCursor:
            def __init__(self, rows):
                self._rows = rows

            def fetchall(self):
                return self._rows

        class _FakeConn:
            def __init__(self, *, raise_undef: bool = False):
                self.sqls: list[str] = []
                self.raise_undef = raise_undef

            def execute(self, sql, params=None):
                self.sqls.append(sql)
                if ".alerts" in sql:
                    if self.raise_undef:
                        class UndefinedColumn(Exception):
                            sqlstate = "42703"
                        raise UndefinedColumn('column "concerns" does not exist')
                    return _FakeCursor([
                        ("po_late", "po_late", "bc://production/co/purchaseOrders/1", "PO late by 5 days",
                         datetime(2026, 12, 1, tzinfo=timezone.utc), "stefan@example.com"),
                    ])
                return _FakeCursor([])

        class _FakeDoors:
            def get(self, reader):
                return (type("Door", (), {"grant": object()})(), "postgres://fake")

        class _Harness(TeamViewMixin):
            def __init__(self):
                self.doors = _FakeDoors()

        harness = _Harness()
        conn_ok = _FakeConn()

        def _fake_scoped(_pg, _door, fn, *_a, **_kw):
            return fn(conn_ok), {}

        class _FakePool:
            def connection(self):
                class _CM:
                    def __enter__(self_inner):
                        return conn_ok
                    def __exit__(self_inner, *args):
                        return False
                return _CM()

        with patch("operating.page_reads.pool_for", return_value=_FakePool()), \
                patch("operating.ontology_tools_sql.scoped_read", side_effect=_fake_scoped), \
                patch("operating.ontology_tools_sql.Door", side_effect=lambda g: g):
            items = harness._pg_team_person_items(
                object(),
                person_name="Stefan",
                match_tokens={"stefan@example.com"},
                address_excluded=lambda _a: False,
                today=date(2026, 12, 4),
            )
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], "pg-alert:po_late:bc://production/co/purchaseOrders/1")
        alert_sql = next(s for s in conn_ok.sqls if ".alerts" in s)
        self.assertIn("concerns", alert_sql)
        self.assertNotIn("mailbox", alert_sql)

        # Graceful degradation when an un-refreshed view raises UndefinedColumn (42703)
        harness2 = _Harness()
        conn_missing = _FakeConn(raise_undef=True)
        with patch("operating.page_reads.pool_for", return_value=_FakePool()), \
                patch("operating.ontology_tools_sql.scoped_read", side_effect=lambda _pg, _d, fn, *_a, **_kw: (fn(conn_missing), {})), \
                patch("operating.ontology_tools_sql.Door", side_effect=lambda g: g):
            items_missing = harness2._pg_team_person_items(
                object(),
                person_name="Stefan",
                match_tokens={"stefan@example.com"},
                address_excluded=lambda _a: False,
                today=date(2026, 12, 4),
            )
        self.assertEqual(items_missing, [])


if __name__ == "__main__":
    unittest.main()
