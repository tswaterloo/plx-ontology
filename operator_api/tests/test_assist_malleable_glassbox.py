"""Unit tests for Stream B: Assist In-Place Refine, Malleable Quote/PO/SO line edits,
and automated backup/ops alert suppression.

Zero network, zero live PG, zero real employee/vendor names.
"""
from __future__ import annotations

import unittest

from operating import assist_job as aj
from operating import assist_readings as ar
from operator_api import assist_routes
from operator_api import models as m
from operator_api.tests import test_assist_jobs as jobs_base
from operator_api.tests.test_autopilot_area import COLLEAGUE, OWNER


QUOTE_PROPOSAL = {
    "tool": "plx.prepare_write",
    "arguments": {
        "system": "bc",
        "operation": "sales_quote_create",
        "target": {"company_id": "11111111-1111-1111-1111-111111111111"},
        "change": {
            "customerNumber": "C-100",
            "currencyCode": "USD",
            "lines": [
                {
                    "lineType": "Item",
                    "lineObjectNumber": "FG-100",
                    "description": "Cleansing Balm (200ml standard jar)",
                    "quantity": "100",
                    "unitPrice": "11.00",
                }
            ],
        },
        "reason": "Preliminary customer quote",
    },
}


class AutomatedBackupAlertFilterTests(unittest.TestCase):
    """Closes the remaining live Pilot QA Gate automated backup alert phrasing."""

    def test_stale_physical_backup_and_automated_alert_so_no_reply_are_filtered(self) -> None:
        pilot_card = "Check the stale physical backup on db-host-01; this is an automated alert, so no reply."
        self.assertTrue(ar.is_automated_system_alert(sender="ops@example.com", subject="Backup notice", summary=pilot_card))
        self.assertTrue(ar.is_noop_model_summary(pilot_card))
        self.assertTrue(
            assist_routes._is_automated_bot_or_noop_matter(
                {
                    "sender": "ops@example.com",
                    "subject": "Backup status",
                    "summary": pilot_card,
                    "body": "",
                    "options": [],
                    "todos": [],
                }
            )
        )

        # Variants of automated alert / warning / notice and stale physical backup
        for sample in (
            "This is an automated ops alert regarding disk usage.",
            "This is an automated system warning for overnight snapshot.",
            "This is an automated notice from backup runner.",
            "Stale physical backup detected on standby node.",
        ):
            with self.subTest(sample=sample):
                self.assertTrue(ar.is_automated_system_alert(summary=sample))

        # Legitimate business email must not be false-positived
        self.assertFalse(
            ar.is_automated_system_alert(
                sender="buyer@customer.example",
                subject="Quote request for 250ml jar packaging",
                summary="Customer asked for revised USD/CAD pricing on 500 units.",
            )
        )
        self.assertFalse(ar.is_noop_model_summary("Please confirm delivery date and revised quote by Thursday."))


class InPlaceRefineAndMalleableEditsTests(jobs_base.Jobs):
    """Tests POST /api/assist/items/{item_id}/refine and structured Quote/PO line edits."""

    def _quote_job(self, person=OWNER[1]) -> str:
        jid = "q" * 24
        aj.append(self.log, jid, person, "requested", {"text": "Prepare customer quote for C-100"}, origin="person")
        aj.append(self.log, jid, person, "started", {})
        aj.append(
            self.log,
            jid,
            person,
            "planned",
            {"summary": "Prepared quote", "checklist": [], "found": "", "not_found": "", "nothing": "", "pieces": 1},
        )
        aj.append(
            self.log,
            jid,
            person,
            "piece",
            {
                "n": 1,
                "title": "Draft Sales Quote for C-100",
                "instruction": "Prepare quote",
                "status": "prepared",
                "proposals": [QUOTE_PROPOSAL],
                "reads": ["bc://prod/customers/C-100"],
                "tool_reads": [],
            },
        )
        aj.append(self.log, jid, person, "finished", {})
        return jid

    def test_in_place_refine_multi_directive_packaging_tone_cc_and_acls(self) -> None:
        jid = self.finished_job(person=OWNER[1])
        c_owner = self.client(OWNER)
        c_colleague = self.client(COLLEAGUE)

        payload = {
            "instruction": "swap packaging to 250ml matte jar, soften paragraph 2, CC purchasing@acme.example",
            "body": "Hi Sam,\n\nYou must confirm the current packaging and ship date ASAP.\n\nThanks",
            "subject": "PO100412 delivery",
            "to": ["sam@supplier.example"],
            "cc": ["ops@acme.example"],
            "kind": "piece",
            "lines": [
                {
                    "item": "FG-100",
                    "packaging_note": "200ml tube",
                    "quantity": 100,
                    "unit_cost_cad": 7.5,
                    "unit_price": 11.0,
                }
            ],
        }

        # Owner can refine their own piece; returns structured changes and never writes externally
        res = c_owner.post(f"/api/assist/items/{jid}:1/refine", json=payload)
        self.assertEqual(res.status_code, 200, res.text)
        data = res.json()
        self.assertIn("purchasing@acme.example", data["cc"])
        self.assertIn("ops@acme.example", data["cc"])
        self.assertIn("250ml matte jar", data["body"])
        self.assertNotIn("ASAP", data["body"])
        self.assertIn("at your earliest convenience", data["body"])
        self.assertEqual(data["lines"][0]["packaging_note"], "250ml matte jar")
        self.assertGreaterEqual(len(data["changes"]), 3)
        self.assertEqual(self.bc.calls, [])

        # Colleague cannot refine owner's job piece (ACL enforced -> 404)
        denied = c_colleague.post(f"/api/assist/items/{jid}:1/refine", json=payload)
        self.assertEqual(denied.status_code, 404, denied.text)

        # Empty instruction is rejected with 422
        empty = c_owner.post(f"/api/assist/items/{jid}:1/refine", json={**payload, "instruction": "   "})
        self.assertEqual(empty.status_code, 422)

        # Card numbers are masked
        masked = c_owner.post(
            f"/api/assist/items/{jid}:1/refine",
            json={**payload, "instruction": "add reference 4111 1111 1111 1111"},
        )
        self.assertEqual(masked.status_code, 200)
        self.assertNotIn("4111 1111 1111 1111", masked.json()["body"])

    def test_malleable_quote_line_and_fx_edits_persist_into_prepare_and_reject_invalid(self) -> None:
        jid = self._quote_job(person=OWNER[1])
        c = self.client(OWNER)

        ok = c.post(
            f"/api/assist/jobs/{jid}/pieces/1/decision",
            json={
                "decision": "edited",
                "text": "Updated quote lines",
                "edits": {
                    "0": {
                        "currencyCode": "USD",
                        "fx_rate": 1.41,
                        "fx_source": "Bank of Canada daily noon rate",
                        "fx_date": "2026-12-01",
                        "salesQuoteLines": [
                            {
                                "lineObjectNumber": "FG-100",
                                "description": "Cleansing Balm (250ml matte jar)",
                                "packaging_note": "250ml matte jar",
                                "quantity": 250,
                                "unit_cost_cad": 7.8,
                                "unitPrice": 12.5,
                            }
                        ],
                    }
                },
            },
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        change = ok.json()["pieces"][0]["proposals"][0]["arguments"]["change"]
        self.assertEqual(change["fx_rate"], 1.41)
        self.assertEqual(change["currencyCode"], "USD")
        self.assertEqual(change["salesQuoteLines"][0]["quantity"], 250)
        self.assertEqual(change["salesQuoteLines"][0]["unitPrice"], 12.5)
        self.assertEqual(change["salesQuoteLines"][0]["packaging_note"], "250ml matte jar")

        # Verify prepare passes edited lines & FX into backend.prepare_proposal (still 2-step confirm!)
        prepared: list = []
        backend = self.backend
        backend.prepare_proposal = lambda who, proposal, origin, citations=(): (prepared.append(proposal) or "pw_quote")
        desk = type("D", (), {"card": lambda s, person, pid: {"prepared_id": pid}})()
        backend._pw_desk = lambda who: desk
        backend._pw_person = lambda who: "person"
        backend._pw_do = lambda step: step()
        backend._apa_job_stage = lambda card: "open"
        backend._pw_card = lambda card: m.PreparedWrite(prepared_id=card["prepared_id"], state="prepared")
        got = c.post(f"/api/assist/jobs/{jid}/pieces/1/changes/0/prepare")
        self.assertEqual(got.status_code, 200, got.text)
        self.assertEqual(len(prepared), 1)
        sent = prepared[0]["arguments"]["change"]
        self.assertEqual(sent["currencyCode"], "USD")
        self.assertEqual(sent["lines"][0]["quantity"], "250")
        self.assertEqual(sent["lines"][0]["unitPrice"], "12.5")
        self.assertIn("250ml matte jar", sent["lines"][0]["description"])
        # Commercial FX & unit cost context is preserved cleanly outside BC write fields
        pctx = prepared[0]["arguments"]["pricing_context"]
        self.assertEqual(pctx["fx_rate"], 1.41)
        self.assertEqual(pctx["fx_source"], "Bank of Canada daily noon rate")
        self.assertEqual(pctx["lines"][0]["unit_cost_cad"], 7.8)

        # Invalid line/FX edits are rejected with 422
        for bad in (
            {"decision": "edited", "edits": {"0": {"fx_rate": -1.2}}},
            {"decision": "edited", "edits": {"0": {"currencyCode": "DOLLARS"}}},
            {"decision": "edited", "edits": {"0": {"salesQuoteLines": []}}},
            {"decision": "edited", "edits": {"0": {"salesQuoteLines": [{"quantity": -5}]}}},
            {"decision": "edited", "edits": {"0": {"salesQuoteLines": [{"forbidden_field": "x"}]}}},
        ):
            with self.subTest(bad=bad):
                self.assertEqual(c.post(f"/api/assist/jobs/{jid}/pieces/1/decision", json=bad).status_code, 422)


if __name__ == "__main__":
    unittest.main()
