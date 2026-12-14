"""Wave 32A unit tests: SharePoint SQL 0-rows note,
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

from operating import ontology_tools_sql as ots
from operator_api import ask_evidence, portal_ids, source_links
from operator_api.team_view import TeamViewMixin


_BC_COMPANY = "fbd2ba74-f148-f111-b476-7ced8db443c4"
_BC_ENV = {"PLX_BC_WEB_URL": "https://businesscentral.dynamics.com/t/Production?company=Default"}
_PORTAL_ENV = {"PLX_PORTAL_WEB_URL": "https://portal.example"}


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
        with patch.object(tool, "_meanings", return_value={}):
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
        # a calibration has no page of its own: it opens its batch's, and the label says so
        self.assertEqual(cal_label, "Open its batch in Portal")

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


if __name__ == "__main__":
    unittest.main()
