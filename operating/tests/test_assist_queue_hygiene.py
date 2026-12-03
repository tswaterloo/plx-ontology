"""Unit tests for Assist queue hygiene: filtering automated system alerts, VMC/compute/
trading alerts, self-addressed system alerts, and automatic-alert no-op model summaries
at intake without hiding genuine operational or business emails."""
from __future__ import annotations

from collections import Counter
import unittest
from unittest import mock

from operating import assist_readings as ar
from operating import autopilot_events as ae


class AssistQueueHygieneTests(unittest.TestCase):
    def test_automated_vmc_trading_compute_and_ops_alerts_filtered(self) -> None:
        spam_cases = [
            {
                "sender": "cos@petrasoap.com",
                "subject": "[VMC ALERT] Second Brain Compile failed 2 consecutive runs",
                "recipients": ["ops-lead@example.com"],
            },
            {
                "sender": "cos@petrasoap.com",
                "subject": "[VMC ALERT] Knowledge Lint failed 2 consecutive runs",
                "recipients": ["ops-lead@example.com"],
            },
            {
                "sender": "cos@petrasoap.com",
                "subject": "[VMC ALERT] Dispatch Ingest failed 3 consecutive runs",
                "recipients": ["ops-lead@example.com"],
            },
            {
                "sender": "ops-lead@example.com",
                "subject": "[VMC ALERT] Second Brain Compile failed 7 consecutive runs",
                "recipients": ["ops-lead@example.com"],
            },
            {
                "sender": "onboarding@resend.dev",
                "subject": "[TRADING ALERT] Market data stale — 18 stale (symbol, timeframe) pair(s)",
                "recipients": ["ops-lead@example.com"],
            },
            {
                "sender": "onboarding@resend.dev",
                "subject": "[COMPUTE ALERT] 1 silent compute worker(s) (no heartbeat)",
                "recipients": ["ops-lead@example.com"],
            },
            {
                "sender": "ops-lead@example.com",
                "subject": "Synchronization Log:",
                "recipients": ["ops-lead@example.com"],
            },
            {
                "sender": "ops-lead@example.com",
                "subject": "Certificate Exchange Local Response Expiration Warning for LexiCom",
                "recipients": ["ops-lead@example.com"],
            },
            {
                "sender": "cos@petrasoap.com",
                "subject": "[STAGING → tester@example.com] Ready for retest: MRP (Ready for UAT)",
                "recipients": ["cos@petrasoap.com"],
            },
            {
                "sender": "ops-lead@example.com",
                "subject": "Disk notice",
                "summary": "No reply: this is an automatic alert. Check what is filling the Postgres disk on dev-host-1.",
            },
            {
                "sender": "ops-lead@example.com",
                "subject": "Backup restore notice",
                "summary": "This is an automated critical alert about your own dev host, so it needs no reply. Check why the backup restore test failed.",
            },
        ]
        for case in spam_cases:
            with self.subTest(case=case):
                self.assertTrue(ar.is_automated_system_alert(**case))

    def test_automatic_alert_and_needs_no_reply_noop_summaries(self) -> None:
        for text in (
            "No reply: this is an automatic alert. Free up space on the database disk.",
            "This is an automated critical alert about your own dev host, so it needs no reply.",
            "This is an automatic warning from the nightly runner.",
        ):
            with self.subTest(text=text):
                self.assertTrue(ar.is_noop_model_summary(text))

    def test_legitimate_business_self_notes_and_operational_alerts_preserved(self) -> None:
        legit_cases = [
            {
                "sender": "ops-lead@example.com",
                "subject": "Notes for Thursday supplier pricing review",
                "message": "Compare revised bottle quotes from Vendor A and Vendor B.",
                "recipients": ["ops-lead@example.com"],
            },
            {
                "sender": "Workflows",
                "subject": "Automated overdue alert: replacement of calibration standard, due 2026-12-01, is about an hour late.",
                "summary": "Automated overdue alert: replacement of calibration standard, due 2026-12-01, is about an hour late.",
                "note": "Complete and log replacement of calibration standard",
                "message": "Replacement of viscosity standard due 2026-12-01 is overdue.",
            },
            {
                "sender": "buyer@customer.example",
                "subject": "Quote request for 250ml jar packaging",
                "summary": "Customer asked for revised USD/CAD pricing on 500 units.",
                "recipients": ["sales@example.com"],
            },
        ]
        for case in legit_cases:
            with self.subTest(case=case):
                self.assertFalse(ar.is_automated_system_alert(**case))

    def test_autopilot_mail_events_skips_automated_system_alerts_at_intake(self) -> None:
        row = {
            "mailbox": {"value": "mbx-owner-1"},
            "sender": {"value": "cos@petrasoap.com"},
            "to_addresses": {"value": "owner@example.com"},
            "cc_addresses": {"value": ""},
            "subject": {"value": "[VMC ALERT] Second Brain Compile failed 2 consecutive runs"},
            "body": {"value": "Second Brain Compile failed 2 consecutive runs on worker-1."},
            "received_at": {"value": "2026-12-02T10:00:00Z"},
            "conversation_id": {"value": "conv-1"},
            "internet_message_id": {"value": "<msg-vmc-1@example.com>"},
        }
        people = mock.MagicMock()
        people.unit_clear.return_value = True
        people.identity_clear.return_value = True
        skipped: Counter = Counter()
        with mock.patch.object(ae, "_read", return_value={"Email:1": row}), \
                mock.patch("operating.autopilot_records.body_texts", return_value={}), \
                mock.patch("operating.autopilot_records.message_body",
                           return_value="Second Brain Compile failed 2 consecutive runs on worker-1."):
            events = ae._mail_events(
                st=object(),
                oids=["Email:1"],
                typed={"Email:1": ("Email", "mail:mbx-owner-1")},
                people=people,
                directory={"mbx-owner-1": "owner@example.com"},
                addresses_of={"mbx-owner-1": {"owner@example.com"}},
                domains=["example.com"],
                skipped=skipped,
            )
        self.assertEqual(events, [])
        self.assertEqual(skipped["automated"], 1)


if __name__ == "__main__":
    unittest.main()
