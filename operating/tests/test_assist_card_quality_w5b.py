"""Unit tests for Wave 5B Assist card quality fixes (P2-6)."""
from __future__ import annotations

import datetime as dt
import unittest

from operating import assist_matters as am
from operating import assist_plan


class AssistWhyProseQualityTests(unittest.TestCase):
    """P2-6: No leaked internal action identifiers or stale 'today is YYYY-MM-DD' in Why prose."""

    def test_translates_sage_po_receipt_and_other_internal_action_ids(self) -> None:
        raw = (
            "The receipt is not confirmed yet. Once confirmed, the usual next step is a "
            "sage sage_po_receipt entry, as in the past cases."
        )
        cleaned = assist_plan.clean_why_text(raw)
        self.assertNotIn("sage_po_receipt", cleaned)
        self.assertNotIn("sage Sage", cleaned)
        self.assertIn("a Sage PO receipt entry", cleaned)

        combo = (
            "Past cases show handling this with a sage_po_receipt system_write, "
            "sage_oe_shipment, sage_ar_invoice, or by new_message."
        )
        cleaned2 = assist_plan.clean_why_text(combo)
        for bad in ("sage_po_receipt", "system_write", "sage_oe_shipment", "sage_ar_invoice", "new_message"):
            self.assertNotIn(bad, cleaned2)
        self.assertIn("Sage PO receipt entry", cleaned2)
        self.assertIn("Sage shipment", cleaned2)
        self.assertIn("Sage sales invoice", cleaned2)
        self.assertIn("new message", cleaned2)

    def test_strips_stale_today_is_dates_across_real_sentence_forms(self) -> None:
        cases = [
            (
                "The promise to add inventory is overdue (due 2026-11-21, today is 2026-12-01), "
                "and no later message shows receipt.",
                "The promise to add inventory is overdue (due 2026-11-21), "
                "and no later message shows receipt.",
            ),
            (
                "The promise was due 2026-11-27. Today is 2026-12-01, so it is overdue.",
                "The promise was due 2026-11-27. It is overdue.",
            ),
            (
                "No delivery is recorded since then, and today is December 1, so the promise is past due.",
                "No delivery is recorded since then, so the promise is past due.",
            ),
            (
                "The Thursday date has already passed (today is 2026-11-30), so status is unknown.",
                "The Thursday date has already passed, so status is unknown.",
            ),
            (
                "The shipment was due 2026-11-14, and today is 2026-12-01.",
                "The shipment was due 2026-11-14.",
            ),
            (
                "Promised on 2026-11-26, due 2026-11-30; today is 2026-12-03 and no later message arrived.",
                "Promised on 2026-11-26, due 2026-11-30, and no later message arrived.",
            ),
        ]
        for raw, expected in cases:
            cleaned = assist_plan.clean_why_text(raw)
            self.assertNotIn("today is", cleaned.lower())
            self.assertEqual(cleaned, expected)

    def test_item_of_sanitizes_stored_plan_why_at_read_time(self) -> None:
        now = dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.timezone.utc)
        row = {
            "matter_id": "c" * 24,
            "owner_person": "u-buyer-1",
            "kind": "promise",
            "subject_key": "sk-po",
            "sources": {},
            "basis_at": now - dt.timedelta(days=5),
            "title": "You said: add inventory into Sage once received",
            "detail": "add inventory into Sage once received",
            "next_act": "new_message",
            "due_at": now - dt.timedelta(days=3),
            "state": "open",
            "verified_at": None,
            "verify_note": "",
            "plan": {
                "ver": 1,
                "why": (
                    "The promise is overdue (due 2026-11-21, today is 2026-12-01). "
                    "Once confirmed, the usual next step is a sage sage_po_receipt entry."
                ),
                "acts": [],
            },
            "plan_status": "planned",
            "plan_reason": "",
            "audiences": ["mail:u-buyer-1"],
            "markings": [],
            "counterpart": "Alex",
            "legacy_item_id": None,
            "opened_at": now - dt.timedelta(days=5),
            "handles": [],
            "source": "emails",
            "quote": "Will add inventory once received",
            "sender": "buyer@example.com",
            "subject": "Transfer confirmation",
            "tsender": "",
            "plan_at": now - dt.timedelta(days=2),
            "requested_at": None,
            "touched_at": now - dt.timedelta(days=5),
            "mail_handle_groups": [],
        }
        item = am.item_of(row, now=now)
        self.assertNotIn("sage_po_receipt", item["why"])
        self.assertNotIn("today is 2026-12-01", item["why"].lower())
        self.assertIn("Sage PO receipt entry", item["why"])
        self.assertIn("due 2026-11-21", item["why"])

    def test_planner_prompts_forbid_internal_ids_and_hardcoded_today_dates(self) -> None:
        for prompt in (assist_plan.PROMPT, assist_plan.HEAD):
            self.assertIn("sage_po_receipt", prompt)
            self.assertIn("today is YYYY-MM-DD", prompt)


if __name__ == "__main__":
    unittest.main()
