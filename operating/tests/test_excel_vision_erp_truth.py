"""Systemic tests for workbook sheet indexing, near-jump on files, image OCR hints,
short-ref expansion on plx.read_document, and canonical ERP/FX precedence."""
from __future__ import annotations

import unittest
import zlib

from operating import agent_session as ags
from operating import ontology_tools_search as ots
from operating import open_refs
from operating.pg import comms_search as cs
from operator_api import doc_read_tool, simple_ask


class ExcelVisionErpTruthTests(unittest.TestCase):
    def test_open_ref_tools_includes_read_document_and_expands_refs(self):
        self.assertIn("plx.open", ags.OPEN_REF_TOOLS)
        self.assertIn("plx.read_document", ags.OPEN_REF_TOOLS)
        sp_handle = "sharepoint://drive-1/item-0123456789abcdef0123456789abcdef@v2"
        ref = open_refs.short(sp_handle)
        refs: dict[str, str] = {}
        open_refs.learn(f'{{"citation":"{sp_handle}","ref":"{ref}"}}', refs)
        expanded = open_refs.expand({"citation": ref, "sheet": "Pricing", "table": True}, refs)
        self.assertEqual(expanded["citation"], sp_handle)
        self.assertEqual(expanded["sheet"], "Pricing")
        self.assertTrue(expanded["table"])

    def test_plx_open_honors_near_on_sharepoint_files(self):
        sp = "sharepoint://drive-1/workbook-pricing@v1"
        calls: list[dict] = []

        def fake_read(args: dict) -> dict:
            calls.append(dict(args))
            if (args.get("find") or "").lower() == "order size pricing":
                return {"matches": {"hits": [{"offset": 24800, "chars": 60, "text": {"untrusted_text": "[Sheet: Order Size & Pricing]"}}]}}
            off = args.get("text_offset", 0)
            return {
                "citation": sp,
                "content": {"untrusted_text": "Tier 1 500L $98.45"},
                "text_window": {"offset": off, "chars": 18, "total_chars": 30000, "next_offset": None},
            }

        got = ots.open_one(fake_read, {"citation": sp, "near": "Order Size Pricing"})
        self.assertTrue(got.get("near_found"))
        self.assertEqual(got["text_window"]["offset"], 24600)
        self.assertTrue(any((c.get("find") or "").lower() == "order size pricing" for c in calls))

    def test_plx_open_returns_sheets_index_and_read_document_hint_for_cut_workbook(self):
        sp = "sharepoint://drive-1/workbook-tiers@v3"

        def fake_read(args: dict) -> dict:
            if args.get("find") == "[Sheet:":
                return {
                    "matches": {
                        "hits": [
                            {"offset": 0, "text": {"untrusted_text": "[Sheet: Summary]"}},
                            {"offset": 12400, "text": {"untrusted_text": "[Sheet: Bulk Costs]"}},
                            {"offset": 28900, "text": {"untrusted_text": "[Sheet: Order Size & Pricing]"}},
                        ]
                    }
                }
            off = args.get("text_offset", 0)
            if off == 0:
                return {
                    "citation": sp,
                    "content": {"untrusted_text": "[Sheet: Summary]\nA1=Item | B1=Cost\n" + ("x" * 200), "truncated": True},
                    "text_window": {"offset": 0, "chars": 236, "total_chars": 40000, "next_offset": 25000},
                }
            return {
                "citation": sp,
                "content": {"untrusted_text": "more rows", "truncated": True},
                "text_window": {"offset": off, "chars": 9, "total_chars": 40000, "next_offset": 35000},
            }

        got = ots.open_one(fake_read, {"citation": sp})
        self.assertEqual(
            got.get("sheets"),
            [
                {"name": "Summary", "offset": 0},
                {"name": "Bulk Costs", "offset": 12400},
                {"name": "Order Size & Pricing", "offset": 28900},
            ],
        )
        self.assertIn("plx.read_document", got.get("read_document_hint", ""))

    def test_plx_open_returns_image_ocr_hint_for_empty_captured_image_attachment(self):
        att = "graph-mail://mbx-1/msg-1@v1#attachment=att-1&sha256=" + ("a" * 64)

        def fake_read(_args: dict) -> dict:
            return {
                "citation": att,
                "fields": {"name": "product-bottle.jpg", "content_type": "image/jpeg"},
                "content": {"untrusted_text": ""},
                "gaps": [{"reason": "unsupported"}],
            }

        got = ots.open_one(fake_read, {"citation": att})
        self.assertIn("plx.read_document", got.get("image_ocr_hint", ""))
        self.assertIn("local OCR", got.get("image_ocr_hint", ""))

    def test_comms_search_opened_extracts_workbook_sheets_index(self):
        body = "[Sheet: Overview]\nRow 1\n\n[Sheet: Tier Pricing]\nRow 2"
        rows = [
            ("emails", "graph-mail://m/1@1", "Pricing", "a@example.test", None, [], [], "body", 0, zlib.compress(body.encode("utf-8")), None, "body", "v1"),
        ]
        got = cs.opened(rows, offset=0, most=20000)
        self.assertEqual(
            got.get("sheets"),
            [
                {"name": "Overview", "offset": 0},
                {"name": "Tier Pricing", "offset": body.index("[Sheet: Tier Pricing]")},
            ],
        )

    def test_doc_read_spec_and_ask_method_enforce_erp_precedence_and_image_ocr(self):
        self.assertIn("short ref", doc_read_tool.SPEC["description"])
        self.assertIn("local OCR", doc_read_tool.SPEC["description"])
        # 12-02: which system is live is read from the data (Sage 300 live, BC idle/test
        # per PILOT-1202), never fixed in the prompt; FX from the session's own reads
        self.assertNotIn("canonical active ERP", simple_ask.METHOD)
        self.assertIn("read each system's newest dates for that kind", simple_ask.METHOD)
        self.assertIn("For FX, take the rate and its date from the invoices", simple_ask.METHOD)
        self.assertIn("plx.read_document", simple_ask.METHOD)


if __name__ == "__main__":
    unittest.main()
