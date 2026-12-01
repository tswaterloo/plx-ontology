"""Focused unit tests for Fix 3 (AutopilotPrepared prepared_writes/prepared_documents/next_act)
and Fix 5 (memory.item wiring into operating.assist_plan)."""
from __future__ import annotations

import datetime as dt
import unittest
from typing import Any

from operating import assist_matters as am
from operating import assist_plan as ap
from operator_api import assist_routes as ar
from operator_api import models as m


class _Cursor:
    def __init__(self, rows: list[tuple[Any, ...]], cols: list[str] | None = None) -> None:
        self._rows = rows
        self.description = [type("D", (), {"name": c})() for c in (cols or [])]

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None


class _MemoryPlanPg:
    def __init__(self, *, has_memory_table: bool, memory_rows: list[tuple[Any, ...]] | None = None) -> None:
        self.has_memory_table = has_memory_table
        self.memory_rows = memory_rows or []
        self.saved: list[Any] = []

    def execute(self, sql: str, params: Any = None) -> _Cursor:
        low = " ".join(sql.lower().split())
        if "to_regclass('memory.item')" in low:
            return _Cursor([("memory.item" if self.has_memory_table else None,)])
        if "from memory.item" in low:
            return _Cursor(self.memory_rows)
        if "from assist.matters" in low and "select m.matter_id" in low:
            now = dt.datetime(2026, 12, 1, 12, 0, tzinfo=dt.timezone.utc)
            cols = [
                "matter_id", "owner_person", "kind", "title", "detail", "basis_at",
                "counterpart", "sources", "next_act", "due_at", "touched_at",
            ]
            return _Cursor([(
                "m-1", "29e05178-0bd1-49b9-be6e-b01be1975f70", "conversation",
                "Review technical spec & links",
                "Please review the attached deck and prepare a summary report",
                now, "Alice", {}, "reply", None, now,
            )], cols=cols)
        if "update assist.matters" in low:
            self.saved.append(params)
            return _Cursor([(1,)])
        return _Cursor([])


class AssistDraftsPreparedExposureTests(unittest.TestCase):
    def test_item_of_and_prepared_expose_next_act_writes_and_documents(self):
        now = dt.datetime(2026, 12, 1, 10, 0, tzinfo=dt.timezone.utc)
        row = {
            "matter_id": "mat-123",
            "owner_person": "owner-1",
            "kind": "conversation",
            "source": "emails",
            "subject": "Q4 Margin Deck & PO Update",
            "title": "Q4 Margin Deck & PO Update",
            "detail": "Please prepare the Q4 margin deck and update PO 106001.",
            "quote": "Can you build a slide deck and update the PO date?",
            "sender": "jane@co.example",
            "counterpart": "Jane Doe",
            "next_act": "prepare_document",
            "state": "open",
            "verified_at": now,
            "plan_status": "drafted",
            "plan_reason": "",
            "plan_at": now,
            "requested_at": None,
            "basis_at": now,
            "due_at": None,
            "touched_at": now,
            "legacy_item_id": None,
            "sources": {},
            "audiences": [],
            "markings": [],
            "handles": ["em://1"],
            "plan": {
                "ver": 1,
                "acts": [{"act": "prepare_document", "about": "Q4 margin deck"}],
                "prepared_documents": [
                    {
                        "artifact_id": "doc_abc123",
                        "filename": "Q4_Margin_Deck.pptx",
                        "kind": "pptx",
                        "summary": "Q4 margin summary deck for Three Ships",
                    }
                ],
                "prepared": {
                    "draft": {"body": "Here is the Q4 margin deck draft.", "to": ["jane@co.example"]},
                    "write_intents": [
                        {
                            "prepared_id": "pw-99",
                            "system": "bc",
                            "operation": "update_purchase_order",
                            "summary": "Update PO 106001 expected date to Dec 10",
                            "status": "dry_run",
                            "dry_run": True,
                        }
                    ],
                },
            },
        }
        raw_item = am.item_of(row, now=now)
        self.assertEqual(raw_item["next_act"], "prepare_document")
        self.assertEqual(len(raw_item["prepared_writes"]), 1)
        self.assertEqual(raw_item["prepared_writes"][0]["prepared_id"], "pw-99")
        self.assertEqual(raw_item["prepared_writes"][0]["system"], "bc")
        self.assertEqual(raw_item["prepared_writes"][0]["operation"], "update_purchase_order")
        self.assertTrue(raw_item["prepared_writes"][0]["dry_run"])
        self.assertEqual(len(raw_item["prepared_documents"]), 1)
        self.assertEqual(raw_item["prepared_documents"][0]["file_id"], "doc_abc123")
        self.assertEqual(raw_item["prepared_documents"][0]["name"], "Q4_Margin_Deck.pptx")
        self.assertEqual(raw_item["prepared_documents"][0]["kind"], "pptx")
        self.assertEqual(raw_item["prepared_documents"][0]["download_url"], "/api/instruct/files/doc_abc123")

        model = ar._prepared(raw_item)
        self.assertIsInstance(model, m.AutopilotPrepared)
        self.assertEqual(model.next_act, "prepare_document")
        self.assertEqual(len(model.prepared_writes), 1)
        self.assertEqual(model.prepared_writes[0]["prepared_id"], "pw-99")
        self.assertEqual(len(model.prepared_documents), 1)
        self.assertEqual(model.prepared_documents[0]["file_id"], "doc_abc123")
        self.assertEqual(model.prepared_documents[0]["download_url"], "/api/instruct/files/doc_abc123")


class AssistPlanMemoryAndGuidanceTests(unittest.TestCase):
    def test_prompts_allow_prepare_document_over_short_reply_bias(self):
        self.assertIn("Do not default to a brief reply", ap.PROMPT)
        self.assertIn("Do not default to a brief reply", ap.HEAD)
        self.assertIn("prepare_document", ap.HEAD)

    def test_run_plans_injects_active_memory_items_into_standing_block(self):
        now = dt.datetime(2026, 12, 1, 12, 0, tzinfo=dt.timezone.utc)
        pg = _MemoryPlanPg(
            has_memory_table=True,
            memory_rows=[(
                1,
                "employee:29e05178-0bd1-49b9-be6e-b01be1975f70",
                "instruction",
                "user",
                now,
                "review_requests",
                "Always prepare a structured analysis report when asked to review technical docs.",
                0.9,
                1.0,
            )],
        )
        seen_prompts: list[str] = []

        def fake_call(prompt: str, precedents: Any = None) -> str:
            seen_prompts.append(prompt)
            return '{"acts":[{"act":"prepare_document","document":{"kind":"docx","title":"Spec Review","about":"Review"}}],"why":"Requested review and standing rule."}'

        res = ap.run_plans(
            pg,
            fake_call,
            lambda _m: "Please review the attached technical spec and share an analysis.",
            lambda _batch: {"m-1": ([], 0)},
            precedent_tool=True,
            now=now,
        )
        self.assertEqual(res["planned"], 1)
        self.assertEqual(len(seen_prompts), 1)
        self.assertIn("STANDING RULES AND PREFERENCES", seen_prompts[0])
        self.assertIn("Always prepare a structured analysis report when asked to review technical docs.", seen_prompts[0])
        # Standing memory block must appear BEFORE THE MATTER so prompt caching holds across matters.
        self.assertLess(
            seen_prompts[0].index("STANDING RULES AND PREFERENCES"),
            seen_prompts[0].index("THE MATTER"),
        )

    def test_run_plans_graceful_fallback_when_memory_table_absent(self):
        now = dt.datetime(2026, 12, 1, 12, 0, tzinfo=dt.timezone.utc)
        pg = _MemoryPlanPg(has_memory_table=False)
        seen_prompts: list[str] = []

        def fake_call(prompt: str) -> str:
            seen_prompts.append(prompt)
            return '{"acts":[{"act":"reply","about":"Acknowledge"}],"why":"Standard reply."}'

        res = ap.run_plans(
            pg,
            fake_call,
            lambda _m: "Quick ping.",
            lambda _batch: {"m-1": ([], 0)},
            precedent_tool=False,
            now=now,
        )
        self.assertEqual(res["planned"], 1)
        self.assertEqual(len(seen_prompts), 1)
        self.assertNotIn("STANDING RULES AND PREFERENCES", seen_prompts[0])


if __name__ == "__main__":
    unittest.main()
