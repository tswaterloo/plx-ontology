"""Wave 28A regression tests: deep Ask gutting, prompt wiring, plx.legs removal, and
task/formatting bug fixes (strictly synthetic fixtures)."""
from __future__ import annotations

import base64
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from operator_api import (
    ask_answer_cache,
    ask_dates,
    ask_legs,
    ask_refs,
    assistant_tools,
    autopilot_context,
    models as m,
    simple_ask as sa,
)


class PromptWiringAndTaskRuleTests(unittest.TestCase):
    def test_prompt_uses_capture_views_and_source_joins_not_cleaned_view_joins(self) -> None:
        from operating import ontology_tools_sql as sqlt, ontology_tools_sql_catalog as catalog
        from operating.pg import raw_sources
        with mock.patch.object(sqlt, "served_views", return_value=None):
            sp = sa.system_prompt()
        # Wave 26B views listed in the generated index
        self.assertIn("mission_control_items", sp)
        self.assertIn("sharepoint_list_items", sp)

        # Ask reads the source map. The business-view joins still belong
        # to the internal catalogue and must not be presented as raw joins.
        self.assertIn("sage.oe_shipment_detail.shiuniq = oe_shipment_header.shiuniq", sp)
        for schema in raw_sources.VIEW_SCHEMAS:
            for line in raw_sources.map_lines(schema):
                self.assertIn(line, sp)
        for join in ("stock.product_handle = sales_order_lines.product_handle",
                     "sales_invoices.order_handle = sales_orders.handle",
                     "sales_invoices.shipment_handle = shipments.handle"):
            self.assertIn(join, catalog.RULES)
            self.assertNotIn(join, sp)
        views = catalog._dictionary()
        for table, column in (("stock", "stock_source"), ("sales_order_lines", "source_item_code"),
                              ("purchase_orders", "portal_po_number")):
            self.assertIn(column, views[table]["columns"])
            self.assertNotIn(f"- {table}:", sp)
        self.assertNotIn("PO5148", sp)

    def test_macros_relaxed_to_optional_while_passive_render_and_days_work(self) -> None:
        self.assertIn(sa.REFERENCES_LINE, sa.system_prompt())
        rid = "sql://" + "a" * 20
        ev = {
            "type": "tool_call",
            "name": "plx.sql",
            "arguments": {"sql": "SELECT due_date FROM purchase_orders"},
            "result": json.dumps({
                "result": rid,
                "columns": ["due_date"],
                "rows": [{"cite": f"{rid}#row=0", "cells": ["2026-11-20"]}],
                "row_count": 1,
            }),
        }
        rendered = ask_refs.render(
            f"PO is {{{{days({rid}#row=0.due_date, today)}}}} days late.",
            [ev],
            today=dt.date(2026, 12, 4),
        )
        self.assertEqual(rendered.bad, [])
        self.assertEqual(rendered.text, "PO is 14 days late.")


class LegsRemovalTests(unittest.TestCase):
    def test_plx_legs_removed_from_tools_and_prompts(self) -> None:
        self.assertFalse(hasattr(sa, "legs_tool"))
        self.assertNotIn("plx.legs", sa.system_prompt())
        self.assertNotIn("plx.legs", sa.format_thread_state({"entities": ["PO-1"]}))
        tools = sa.write_tools(SimpleNamespace(), SimpleNamespace(key="r"))
        self.assertNotIn("plx.legs", [t.spec["name"] for t in tools])
        ap_tools = autopilot_context.session_tools([])
        self.assertEqual(ap_tools, [])

    def test_ask_answer_cache_opened_sources_works_without_ask_legs_import(self) -> None:
        self.assertFalse(hasattr(ask_answer_cache, "ask_legs"))
        got = ask_answer_cache._opened_sources({
            "citation": "graph-mail://m/1",
            "nested": [{"handle": "sharepoint://drive/item1"}],
        })
        self.assertEqual(got, {"graph_mail", "sharepoint"})

    def test_coverage_ledger_populates_from_reads_without_plx_legs_call(self) -> None:
        ev = {
            "type": "tool_call",
            "name": "plx.sql",
            "is_error": False,
            "arguments": {"sql": "SELECT * FROM purchase_orders"},
            "result": json.dumps({"views": ["purchase_orders"], "row_count": 3}),
        }
        payload = ask_legs.ledger([ev]).payload()
        self.assertTrue(len(payload) >= 1)
        self.assertEqual(payload[0]["reads"], 1)


class TaskAndFormattingBugFixTests(unittest.TestCase):
    def test_ask_dates_skips_fenced_code_blocks_and_inline_code_spans(self) -> None:
        sample = (
            "Order placed on 2026-11-21 (period 2026-11, Nov 21, 2026).\n\n"
            "Inline ISO `2026-11-21` and month `2026-11` and ``Nov 21, 2026`` stay exact.\n\n"
            "```json\n"
            '{"order_date": "2026-11-21", "period": "2026-11", "label": "Nov 21, 2026"}\n'
            "```\n\n"
            "```csv\n"
            "id,date,month\n"
            "1,2026-11-21,2026-11\n"
            "```\n\n"
            "Follow-up due 2026-12-05."
        )
        out = ask_dates.dated(sample)
        # Prose formatted cleanly
        self.assertIn("Order placed on 21 Nov 2026 (period Nov 2026, 21 Nov 2026).", out)
        self.assertIn("Follow-up due 5 Dec 2026.", out)
        # Inline code untouched
        self.assertIn("Inline ISO `2026-11-21` and month `2026-11` and ``Nov 21, 2026`` stay exact.", out)
        # Fenced JSON & CSV untouched
        self.assertIn('{"order_date": "2026-11-21", "period": "2026-11", "label": "Nov 21, 2026"}', out)
        self.assertIn("1,2026-11-21,2026-11", out)

    def test_ask_dates_skips_tilde_fences_and_four_backtick_outer_fences(self) -> None:
        tilde_only = (
            "Before 2026-11-21.\n\n"
            "~~~json\n"
            '{"ship_date": "2026-11-21", "month": "2026-11"}\n'
            "~~~\n\n"
            "After 2026-12-05."
        )
        out_tilde = ask_dates.dated(tilde_only)
        self.assertIn("Before 21 Nov 2026.", out_tilde)
        self.assertIn('{"ship_date": "2026-11-21", "month": "2026-11"}', out_tilde)
        self.assertIn("After 5 Dec 2026.", out_tilde)

        four_tick = (
            "Outside 2026-11-21.\n\n"
            "````markdown\n"
            "```json\n"
            '{"inner": "2026-11-21"}\n'
            "```\n"
            "Still inside 4-backtick fence: 2026-11-22 and Nov 23, 2026.\n"
            "````\n\n"
            "End 2026-12-06."
        )
        out_four = ask_dates.dated(four_tick)
        self.assertIn("Outside 21 Nov 2026.", out_four)
        self.assertIn('{"inner": "2026-11-21"}', out_four)
        self.assertIn("Still inside 4-backtick fence: 2026-11-22 and Nov 23, 2026.", out_four)
        self.assertIn("End 6 Dec 2026.", out_four)

    def test_pw_edited_copy_supports_txt_csv_and_md_attachments(self) -> None:
        from operating import instruct_files
        from operator_api.prepared_area import DocumentEditMixin

        with tempfile.TemporaryDirectory() as td:
            desk_files = instruct_files.UploadDesk(Path(td))

            class _Host(DocumentEditMixin):
                def _uploads(self):
                    return desk_files

                def _pw_file(self, reader, file_id):
                    return self._files.get(file_id)

            host = _Host()
            reader = SimpleNamespace(key="reader:ana")
            desk = SimpleNamespace(executor=lambda: SimpleNamespace(guard=None))
            cases = [
                ("notes.txt", "txt", b"Ship to Unit 4\n", "Unit 4", "Dock 9"),
                ("items.csv", "csv", b"sku,qty\nSKU-1,10\n", "SKU-1,10", "SKU-1,25"),
                ("memo.md", "md", b"# Summary\nStatus: Draft\n", "Draft", "Final"),
            ]
            host._files = {}
            for fname, expected_kind, raw_bytes, find_s, repl_s in cases:
                fid = f"f_{expected_kind}1234567890"
                host._files[fid] = {
                    "name": fname,
                    "content_b64": base64.b64encode(raw_bytes).decode("ascii"),
                }
                res = host._pw_own_file_edit(
                    reader, desk, f"file:{fid}",
                    {"citation": f"file:{fid}", "find": find_s, "replace": repl_s},
                )
                self.assertNotIn("refused", res, f"{fname} unexpectedly refused: {res}")
                copy = res["edited_copy"]
                self.assertEqual(copy["kind"], expected_kind)
                self.assertEqual(copy["name"], f"{fname.rsplit('.', 1)[0]} (edited).{expected_kind}")
                # AskDocument pydantic model and assistant_tools.documents both accept it
                listed = assistant_tools.documents([{
                    "type": "tool_call",
                    "name": "plx.edit_document",
                    "result": json.dumps(res),
                }])
                self.assertEqual(len(listed), 1)
                self.assertEqual(listed[0]["kind"], expected_kind)
                doc_model = m.AskDocument(**listed[0])
                self.assertEqual(doc_model.kind, expected_kind)



if __name__ == "__main__":
    unittest.main()
