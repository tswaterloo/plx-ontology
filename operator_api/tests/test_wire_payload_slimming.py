"""Unit tests for API response payload slimming (wire-byte optimizations).

Verifies that every wire-byte reduction preserves all user-visible features, UI null-check
invariants, and API schema contracts while eliminating redundant raw-dict dumps, unused
internal prompts, default /source?handle= URL duplication, and full production lists on
Home's summary banner.
"""
from __future__ import annotations

import json
import unittest

from operator_api import assist_jobs, briefing_view, briefs, models as m, schedule_routes
from operator_api.mock import MockBackend
from operator_api.tests.test_schedule_routes import _make_client


class TestAssistJobsSlimming(unittest.TestCase):
    def test_clean_reads_extracts_handles_from_dict_dumps_and_deduplicates(self) -> None:
        raw = [
            "{'result': 'sql://de2f451347070fc8f479', 'scope': 'reads sales_orders', 'rows': [{'cite': 'sql://de2f451347070fc8f479#row=0', 'cells': ['a'] * 50}]}",
            "sql://de2f451347070fc8f479",
            "{'opened': [{'citation': 'teams-chat://chat1/msg1', 'text': 'long body'}]}",
            "{'documents': [{'citation': 'graph-mail://m1', 'body': 'full email'}]}",
            "{'searched': {'queries': ['foo'], 'hits': [{'citation': 'mail://ignore-search-dump'}] * 20}}",
            "https://example.com/spec",
            "{unparseable dict repr ...}",
        ]
        cleaned = assist_jobs._clean_reads(raw)
        self.assertEqual(
            cleaned,
            [
                "sql://de2f451347070fc8f479",
                "teams-chat://chat1/msg1",
                "graph-mail://m1",
                "https://example.com/spec",
            ],
        )

    def test_compact_tool_reads_trims_prepare_write_body_only(self) -> None:
        tool_reads = [
            {
                "tool": "plx.sql",
                "failed": False,
                "arguments": {"sql": "SELECT id FROM biz.sales_orders LIMIT 5"},
            },
            {
                "tool": "plx.search",
                "failed": False,
                "arguments": {"query": "Soapbox PO"},
            },
            {
                "tool": "plx.prepare_write",
                "failed": False,
                "arguments": {
                    "system": "mail",
                    "action": "send",
                    "change": {
                        "to": ["buyer@example.com"],
                        "subject": "Order status",
                        "body": "X" * 3000,
                        "html": "<p>huge</p>",
                        "lines": [{"item": "SKU-1", "qty": 10}],
                    },
                },
            },
        ]
        compacted = assist_jobs._compact_tool_reads(tool_reads)
        self.assertEqual(compacted[0], tool_reads[0])
        self.assertEqual(compacted[1], tool_reads[1])
        pw_change = compacted[2]["arguments"]["change"]
        self.assertEqual(pw_change, {"to": ["buyer@example.com"], "subject": "Order status"})

    def test_shown_list_mode_omits_unused_piece_instruction(self) -> None:
        job = {
            "job_id": "job-1",
            "text": "Follow up on late order",
            "status": "finished",
            "reason": "",
            "message": "",
            "progress": "Done",
            "requested_at": "2026-12-02T12:00:00Z",
            "summary": "Done",
            "checklist": [],
            "found": "",
            "not_found": "",
            "nothing": "",
            "planned": 1,
            "unread": [],
            "fallbacks": [],
            "unread_reads": [],
            "plan_reads": ["{'result': 'sql://aaaa1111bbbb2222cccc'}"],
            "usd": 0.02,
            "from_item": None,
            "pieces": [
                {
                    "n": 1,
                    "title": "Follow up",
                    "instruction": "LONG INTERNAL WORKER PROMPT " * 100,
                    "status": "prepared",
                    "why": "",
                    "message": "",
                    "summary": "Prepared reply",
                    "reply": "Hi team",
                    "proposals": [],
                    "reads": ["{'result': 'sql://aaaa1111bbbb2222cccc', 'rows': []}"],
                    "tool_reads": [],
                }
            ],
        }
        full = assist_jobs.shown(job)
        self.assertTrue(full.pieces[0].instruction.startswith("LONG INTERNAL"))
        self.assertEqual(full.pieces[0].reads, ["sql://aaaa1111bbbb2222cccc"])
        self.assertEqual(full.plan_reads, ["sql://aaaa1111bbbb2222cccc"])

        listed = assist_jobs.shown(job, include_instruction=False)
        self.assertEqual(listed.pieces[0].instruction, "")
        self.assertEqual(listed.pieces[0].reads, ["sql://aaaa1111bbbb2222cccc"])


class TestScheduleOverviewSlimming(unittest.TestCase):
    def setUp(self) -> None:
        self.client = _make_client(MockBackend())

    def test_limit_1_and_summary_omit_heavy_production_lists_keep_all_summary_metrics(self) -> None:
        full_resp = self.client.get("/api/schedule/overview")
        self.assertEqual(full_resp.status_code, 200)
        # Compact JSON (no default Python ", " separator spacing)
        self.assertNotIn('": ', full_resp.text)
        full = full_resp.json()
        self.assertGreater(len(full["runs"]), 0)
        self.assertGreater(len(full["orders"]), 0)
        self.assertIsNotNone(full["inbound"])
        # UI strict !== null checks on blockers/areas remain intact
        self.assertIn("age_days", full["blockers"][0])
        self.assertIn("oldest_blocker_days", full["areas"][0])

        for params in ({"limit": 1}, {"summary": "1"}):
            resp = self.client.get("/api/schedule/overview", params=params)
            self.assertEqual(resp.status_code, 200, params)
            body = resp.json()
            self.assertEqual(body["throughput"], full["throughput"])
            self.assertEqual(body["open_backlog"], full["open_backlog"])
            self.assertEqual(body["blocker_summary"], full["blocker_summary"])
            self.assertEqual(body["run_summary"], full["run_summary"])
            self.assertEqual(body["orders_total"], full["orders_total"])
            self.assertEqual(body["runs"], [])
            self.assertEqual(body["orders"], [])
            self.assertEqual(body["qc_holds"], [])
            self.assertEqual(body["areas"], [])
            self.assertIsNone(body["inbound"])
            self.assertLess(len(resp.content), len(full_resp.content))

    def test_filtered_limit_1_preserves_full_sections(self) -> None:
        resp = self.client.get("/api/schedule/overview", params={"limit": 1, "category": "material_po"})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertGreater(len(body["runs"]), 0)
        self.assertIsNotNone(body["inbound"])


class TestSourceUrlSlimming(unittest.TestCase):
    def test_briefs_slim_source_strips_default_handle_url_only(self) -> None:
        default_src = m.Source(
            system="Sage",
            handle="api://sage.ar_open_document/1",
            label="Sage open document",
            open_url="/source?handle=api%3A%2F%2Fsage.ar_open_document%2F1",
        )
        field_src = m.Source(
            system="BC",
            handle="bc://po/1",
            label="BC PO",
            open_url="/source?handle=bc%3A%2F%2Fpo%2F1&field=total",
        )
        ext_src = m.Source(
            system="Email",
            handle="graph-mail://m/1",
            label="Email",
            open_url="https://outlook.office.com/mail/id/123",
        )
        self.assertIsNone(briefs._slim_source(default_src).open_url)
        self.assertEqual(briefs._slim_source(field_src).open_url, field_src.open_url)
        self.assertEqual(briefs._slim_source(ext_src).open_url, ext_src.open_url)

    def test_briefing_view_slim_briefing_sources(self) -> None:
        item = m.BriefingItem(
            rank=1,
            id="alert:1",
            event_type="po_late",
            label="Late PO",
            evidence="live",
            object_id="PurchaseOrder:1",
            object_type="PurchaseOrder",
            subject_label="PO-1",
            summary="Late",
            open_url="/object/PurchaseOrder/PurchaseOrder%3A1",
            sources=[
                m.Source(
                    system="Portal",
                    handle="api://po/1",
                    label="Portal PO",
                    open_url="/source?handle=api%3A%2F%2Fpo%2F1",
                ),
                m.Source(
                    system="Email",
                    handle="graph-mail://m/1",
                    label="Mail",
                    open_url="https://outlook.office.com/mail/1",
                ),
            ],
            next_action=m.NextAction(text="Check", rule="po_late"),
            new_since_visit=False,
            new_this_generation=False,
        )
        briefing = m.Briefing(
            status="read",
            count=1,
            new_since_visit=0,
            other_teams=0,
            rank_basis="impact",
            routing_basis="default",
            complete=True,
            digest_preview="Daily digest",
            items=[item],
            pages=[m.BriefingItems(event_type="po_late", total=1, offset=0, items=[item])],
        )
        slimmed = briefing_view.slim_briefing_sources(briefing)
        self.assertIsNone(slimmed.items[0].sources[0].open_url)
        self.assertEqual(slimmed.items[0].sources[1].open_url, "https://outlook.office.com/mail/1")
        self.assertIsNone(slimmed.pages[0].items[0].sources[0].open_url)
        self.assertEqual(slimmed.items[0].open_url, "/object/PurchaseOrder/PurchaseOrder%3A1")


if __name__ == "__main__":
    unittest.main()
