"""Assist queue hygiene after the 12-08 audit (F4): no sender list or keyword over a message's
text drops it at intake, on Assist, on Home or in a prepared card. What a message is (an
automated notice, a "no reply needed") is the reading model's call; only a card with no work
and no words of its own is dead, and an MC approval is kept out by its kind."""
from __future__ import annotations

from collections import Counter
import unittest
from unittest import mock

from operating import assist_readings as ar
from operating import autopilot_events as ae


class AssistQueueHygieneTests(unittest.TestCase):

    def test_intake_skips_only_what_triages_one_machine_test_says_never_a_keyword(self) -> None:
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
        from operating import inbox_triage
        with mock.patch.object(inbox_triage, "bulk", return_value=False), \
                mock.patch.object(ae, "_read", return_value={"Email:1": row}), \
                mock.patch("operating.autopilot_records.body_texts", return_value={}), \
                mock.patch("operating.autopilot_records.message_body",
                           return_value="Second Brain Compile failed 2 consecutive runs on worker-1."):
            events = ae._mail_events(
                st=mock.MagicMock(),
                oids=["Email:1"],
                typed={"Email:1": ("Email", "mail:mbx-owner-1")},
                people=people,
                directory={"mbx-owner-1": "owner@example.com"},
                addresses_of={"mbx-owner-1": {"owner@example.com"}},
                domains=["example.com"],
                skipped=skipped,
            )
        self.assertEqual(len(events), 1)          # a "[VMC ALERT] ... failed 2 consecutive runs"
        self.assertEqual(skipped["automated"], 0)   # subject is read, never dropped by its words

    # the audit's own examples (12-08 F4 DEMO): each was dropped by a regex or a sender list
    AUDIT = (
        {"sender": "dispatch@carrier.example", "subject": "ALERT: carrier strike, your PO 4411 delayed",
         "summary": "The carrier warns PO 4411 will be late and asks for a new pickup date.",
         "kind_of_matter": "conversation", "channel": "mail", "body": ""},
        {"sender": "plant@supplier.example", "subject": "Line status",
         "summary": "The filler failed 3 consecutive runs overnight; they ask whether to switch lines.",
         "kind_of_matter": "conversation", "channel": "mail", "body": ""},
        {"sender": "flow-noreply@microsoft.com", "subject": "Power Automate failed: PO approval flow",
         "summary": "The PO approval flow failed; the PO waits for approval.",
         "kind_of_matter": "conversation", "channel": "mail", "body": ""},
        {"sender": "qc@ours.example", "subject": "QC Morning Headcount Logged",
         "summary": "Calibration of the conductivity meter is an hour overdue and needs action.",
         "kind_of_matter": "conversation", "channel": "teams", "body": ""},
        {"sender": "Vince", "subject": "", "summary": "Vince asks for an update on the BC go-live.",
         "message": "Any update?", "kind_of_matter": "conversation", "channel": "teams", "body": ""},
    )


if __name__ == "__main__":
    unittest.main()
