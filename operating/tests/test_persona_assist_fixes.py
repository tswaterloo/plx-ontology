"""Regression tests for persona day-in-the-life replay fixes:
1. Org-chart role routing when legacy AD department='IT' has an explicit operational title.
2. Assist queue precision filters (withheld personal/HR, unsolicited spam/rate-lists,
   planned next_act='nothing', and Teams already-replied created_at + JSON sender SQL).
3. Assist plan parser resilience on unambiguous act synonyms and reasoning keys.
4. Assist full-job execution: MCP trace read citation recovery, rich multi-step upstream
   chaining + failed-dependency warnings, and dry-run system-write proposal validation.
5. Assist writes: honest Portal readiness (no longer 'unprobed') and idempotent session
   write deduplication.
"""
from __future__ import annotations

import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

from operating import assist_job as aj
from operating import assist_plan as plan
from operating import assist_writes as asw
from operating import autopilot_roster as roster
from operating import prepared_writes as pw
from operating.tests.test_autopilot_write import OWNER as OWNER_EMAIL
from operating.tests.test_autopilot_write_guards import people_guard
from operator_api import assist_routes as ar


class RoleRoutingFixTests(unittest.TestCase):
    def test_no_title_or_department_puts_anyone_in_or_out_of_a_role(self) -> None:
        """Owner 12-08 (people, not boxes): a role's members come from what they did only."""
        for gone in ("DEPARTMENT_RULES", "is_non_operational_staff", "staff_matches_role",
                     "derive_from_staff", "_non_operational_ids"):
            self.assertFalse(hasattr(roster, gone), gone)


class AssistPlanResilienceTests(unittest.TestCase):
    def test_parse_normalizes_unambiguous_act_synonyms_and_reason_key(self) -> None:
        raw = json.dumps({
            "acts": [
                {"act": "draft_reply", "to": ["buyer@vendor.example"], "about": "Confirm ETA"},
                {"act": "update_record", "system": {"system": "Business Central", "operation": "update PO", "record": "PO-5444"}},
            ],
            "reason": "Buyer always replies and updates the PO receipt date.",
        })
        got = plan.parse(raw)
        self.assertEqual(got["status"], "planned")
        self.assertEqual([a["act"] for a in got["plan"]["acts"]], ["reply", "system_write"])
        self.assertEqual(got["plan"]["acts"][1]["system"]["system"], "bc")
        self.assertEqual(got["plan"]["why"], "Buyer always replies and updates the PO receipt date.")

    def test_parse_still_fails_closed_when_reasoning_missing_or_act_unknown(self) -> None:
        self.assertEqual(plan.parse('{"acts": [{"act": "reply"}]}'), {"status": "failed", "reason": "unparsable"})
        self.assertEqual(plan.parse('{"acts": [{"act": "teleport"}], "why": "x"}'), {"status": "failed", "reason": "unparsable"})


class AssistJobFullExecutionTests(unittest.TestCase):
    def test_extract_reads_from_trace_recovers_mcp_tool_handles(self) -> None:
        calls = [
            {"tool": "plx.open", "arguments": {"handle": "bc://purchaseOrders/po-1"}, "failed": False},
            {"tool": "plx.open", "arguments": {"handles": ["graph-mail://m/1@1", "bc://purchaseOrders/po-1"]}, "failed": False},
            {"tool": "plx.open", "arguments": {"handle": "bc://failed/99"}, "failed": True},
        ]
        got = aj._extract_reads_from_trace([], calls, looked=["api://public.app_sales_order/so-1"])
        self.assertEqual(got, [
            "api://public.app_sales_order/so-1",
            "bc://purchaseOrders/po-1",
            "graph-mail://m/1@1",
        ])

    def test_canonicalize_and_check_proposals_normalizes_and_flags_errors(self) -> None:
        cid = "11111111-1111-1111-1111-111111111111"
        did = "22222222-2222-2222-2222-222222222222"
        props = [
            {
                "tool": "plx.prepare_write",
                "arguments": {
                    "system": "Dynamics 365 Business Central",
                    "operation": "update_purchase_order",
                    "target": {"company_id": cid, "document_id": did},
                    "change": {"requestedReceiptDate": "2026-12-10"},
                    "precondition": {"etag": 'W/"1"', "status": "Open", "prior": {"requestedReceiptDate": "2026-12-01"}},
                    "reason": "Supplier updated ETA",
                },
            },
            {
                "tool": "plx.prepare_write",
                "arguments": {
                    "system": "Sage 300",
                    "operation": "ar_receipt",
                    "target": {},
                    "change": {"amount": 100},
                    "reason": "Post receipt",
                },
            },
        ]
        checked, warnings = aj._canonicalize_and_check_proposals(
            props,
            environ={"PLX_AUTOPILOT_BC_COMPANY_ID": cid, "PLX_BC_SANDBOX_ENVIRONMENT": "Sandbox2"},
        )
        self.assertEqual(checked[0]["arguments"]["system"], "bc")
        self.assertEqual(checked[0]["arguments"]["operation"], "purchase_order_update")
        self.assertEqual(len(warnings), 1)
        self.assertIn("Sage has no write path", warnings[0])


class AssistWritesPortalAndDedupeTests(unittest.TestCase):
    def test_portal_readiness_reports_honest_blocked_dry_run_and_live(self) -> None:
        from operating import autopilot_write as aw
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "autopilot-write"
            state.mkdir(parents=True, exist_ok=True)
            blocked = asw.readiness_of("portal", state=state, environ={})
            self.assertEqual(blocked["status"], "blocked")
            self.assertTrue(blocked["dry_run_only"])
            self.assertTrue(any("PORTAL_WRITE_URL" in m for m in blocked["missing"]))
            self.assertTrue(any("PORTAL_WRITE_KEY" in m for m in blocked["missing"]))

            env_ok = {"PORTAL_WRITE_URL": "https://portal.petrasoap.com", "PORTAL_WRITE_KEY": "plx_test_key_123"}
            dry = asw.readiness_of("portal", state=state, environ=env_ok)
            self.assertEqual(dry["status"], "ready-dry-run")
            self.assertEqual(dry["missing"], [])

            ctrl = aw.control_dir(state, env_ok)
            ctrl.mkdir(parents=True, exist_ok=True)
            (ctrl / "live-portal").write_text("on\n", encoding="utf-8")
            live = asw.readiness_of("portal", state=state, environ=env_ok)
            self.assertEqual(live["status"], "ready-live")
            self.assertFalse(live["dry_run_only"])

    def test_prepare_session_writes_deduplicates_identical_proposals(self) -> None:
        step = {
            "tool": "plx.prepare_write",
            "arguments": {
                "system": "portal",
                "operation": "activity.note",
                "target": {"record_type": "sales_order", "record_id": "42"},
                "change": {"content": "Customer confirmed Tuesday pickup."},
                "reason": "Log pickup confirmation",
            },
        }
        owner = pw.Person(ids=(OWNER_EMAIL,), full=True)
        intents, refusals = asw.prepare_session_writes(
            [step, step],
            owner,
            guard=people_guard(),
            known_domains=("plx.example",),
            environ={},
            now=dt.datetime(2026, 11, 30, 12, 0, tzinfo=dt.timezone.utc),
        )
        self.assertEqual(refusals, [])
        self.assertEqual(len(intents), 1)


if __name__ == "__main__":
    unittest.main()
