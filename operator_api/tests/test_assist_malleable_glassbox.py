"""Unit tests for Stream B: Assist In-Place Refine, Malleable Quote/PO/SO line edits,
and automated backup/ops alert suppression.

Zero network, zero live PG, zero real employee/vendor names.
"""
from __future__ import annotations

import unittest
from unittest.mock import patch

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



class InPlaceRefineAndMalleableEditsTests(jobs_base.Jobs):
    """POST /api/assist/items/{item_id}/refine (the drafting model, figures bound) and Quote/PO line edits."""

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

    # The draft the 12-08 audit garbled (F1): a PO number, a quantity, a price, an invoice.
    DRAFT = ("Hi Sam,\n\nCould you confirm the ship date for PO 1045?\n\n"
             "The price stays 12.40 USD a case for 100 cases, 1,240 USD in all.\n\n"
             "The COA is required for customs.\n\nInvoice 2210 is overdue.\n\nThanks,\nAna")

    def _writer(self, answer: dict):
        from operating import autopilot_drafter as ad
        from operating.tests.test_autopilot_drafter import BIN, HOME, Model, People
        model = Model(answer=answer)
        self.backend.autopilot_people = People()
        self.backend.autopilot_writer = ad.Writer("opus", binary=BIN, home=HOME, seconds=5,
                                                  per_cycle=4, call=model)
        return model

    def _payload(self, instruction: str, **over) -> dict:
        return {"instruction": instruction, "body": self.DRAFT, "subject": "PO 1045 ship date",
                "to": ["sam@supplier.example"], "cc": ["ops@acme.example"], "kind": "piece",
                "facts": ["PO 1045 ordered 2026-11-02"], **over}

    def _answer(self, body: str, **over) -> dict:
        return {"subject": "PO 1045 ship date", "to": ["sam@supplier.example"],
                "cc": ["ops@acme.example"], "body": body, "lines": [], "fx_rate": None,
                "removed": [], "changes": ["Softened the ask"], "note": "", **over}

    def test_refine_is_written_by_the_model_with_the_instruction_and_never_sends(self) -> None:
        jid = self.finished_job(person=OWNER[1])
        c_owner = self.client(OWNER)
        softened = self.DRAFT.replace("Could you confirm", "When you have a moment, could you confirm")
        model = self._writer(self._answer(softened, cc=["ops@acme.example", "purchasing@acme.example"]))
        res = c_owner.post(f"/api/assist/items/{jid}:1/refine",
                           json=self._payload("soften it and cc purchasing@acme.example"))
        self.assertEqual(res.status_code, 200, res.text)
        data = res.json()
        self.assertEqual(data["engine"], "model")
        self.assertEqual(data["body"], softened)
        self.assertEqual(data["cc"], ["ops@acme.example", "purchasing@acme.example"])
        self.assertIn("Added CC: purchasing@acme.example", [c["summary"] for c in data["changes"]])
        self.assertIn("soften it and cc purchasing@acme.example", model.prompts[0])
        self.assertIn("PO 1045 ordered 2026-11-02", model.prompts[0])     # the card's facts go in
        self.assertEqual(self.bc.calls, [])

        # a colleague cannot refine the owner's piece; an empty instruction is refused
        denied = self.client(COLLEAGUE).post(f"/api/assist/items/{jid}:1/refine", json=self._payload("x"))
        self.assertEqual(denied.status_code, 404, denied.text)
        empty = c_owner.post(f"/api/assist/items/{jid}:1/refine", json=self._payload("   "))
        self.assertEqual(empty.status_code, 422)
        self.assertEqual(len(model.prompts), 1)

    def test_every_changed_figure_is_shown_and_none_is_blocked(self) -> None:
        """Audit F1 ("change 10 to 12" made PO 1045 into PO 1245) and the owner's 12-08
        decision: no checker blocks the rewrite; the person sees exactly which figures went
        and came, beside the Before/After diff, and confirms before any send."""
        jid = self.finished_job(person=OWNER[1])
        garbled = self.DRAFT.replace("1045", "1245").replace("100 cases", "120 cases")
        self._writer(self._answer(garbled, subject="PO 1245 ship date"))
        res = self.client(OWNER).post(f"/api/assist/items/{jid}:1/refine", json=self._payload("change 10 to 12"))
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["body"], garbled)
        said = [c["summary"] for c in res.json()["changes"] if c["field"] == "figures"]
        self.assertEqual(said, ["Figures taken out: 1045; 100 case", "Figures put in: 1245; 120 case"])
        self.assertEqual(self.bc.calls, [])

    def test_a_shorter_draft_shows_every_figure_it_dropped(self) -> None:
        """Audit F1: "shorter" deleted the price, lead-time and overdue-invoice paragraphs
        silently; now each dropped figure is said."""
        jid = self.finished_job(person=OWNER[1])
        short = "Hi Sam,\n\nCould you confirm the ship date for PO 1045?\n\nThanks,\nAna"
        self._writer(self._answer(short))
        res = self.client(OWNER).post(f"/api/assist/items/{jid}:1/refine", json=self._payload("make it shorter"))
        self.assertEqual(res.status_code, 200, res.text)
        self.assertIn("Figures taken out: 12.40 usd; 100 case; 1240 usd; 2210",
                      [c["summary"] for c in res.json()["changes"]])
        unchanged = self._writer(self._answer(self.DRAFT))
        same = self.client(OWNER).post(f"/api/assist/items/{jid}:1/refine", json=self._payload("soften"))
        self.assertFalse([c for c in same.json()["changes"] if c["field"] == "figures"])
        self.assertEqual(len(unchanged.prompts), 1)

    def test_an_unknown_address_or_a_new_line_field_is_refused(self) -> None:
        jid = self.finished_job(person=OWNER[1])
        self._writer(self._answer(self.DRAFT, cc=["ops@acme.example", "purchasing@guess.example"]))
        res = self.client(OWNER).post(f"/api/assist/items/{jid}:1/refine", json=self._payload("cc purchasing"))
        self.assertEqual(res.status_code, 422, res.text)
        self.assertIn("purchasing@guess.example", res.json()["error"]["message"])
        lines = [{"item": "FG-100", "quantity": 100, "unit_price": 12.4}]
        self._writer(self._answer(self.DRAFT, lines=[{**lines[0], "discount": 5}]))
        res = self.client(OWNER).post(f"/api/assist/items/{jid}:1/refine",
                                      json=self._payload("add a discount", lines=lines))
        self.assertEqual(res.status_code, 422, res.text)
        self.assertIn("discount", res.json()["error"]["message"])

    def test_no_model_refuses_and_never_pastes_the_instruction(self) -> None:
        """Audit F1: an instruction the parser did not know went into the email as a sentence."""
        jid = self.finished_job(person=OWNER[1])
        self.backend.autopilot_writer = None
        with patch.dict("os.environ", {"PLX_AUTOPILOT_DRAFT_MODEL": "off"}):
            res = self.client(OWNER).post(
                f"/api/assist/items/{jid}:1/refine",
                json=self._payload("make it sound less like we're blaming them"))
        self.assertEqual(res.status_code, 409, res.text)
        self.assertNotIn("blaming", res.text.split('"message"')[0])
        self.assertIn("unchanged", res.json()["error"]["message"])

    def test_the_screens_run_before_the_model_and_card_numbers_never_reach_it(self) -> None:
        jid = self.finished_job(person=OWNER[1])
        from operating.tests.test_autopilot_drafter import People
        model = self._writer(self._answer(self.DRAFT))
        self.backend.autopilot_people = People({"sam@supplier.example"})
        res = self.client(OWNER).post(f"/api/assist/items/{jid}:1/refine", json=self._payload("soften"))
        self.assertEqual(res.status_code, 422, res.text)
        self.assertEqual(model.prompts, [])
        self.backend.autopilot_people = None
        with patch.object(type(self.backend), "_apa_exclusion", lambda *_a, **_k: None):
            res = self.client(OWNER).post(f"/api/assist/items/{jid}:1/refine", json=self._payload("soften"))
        self.assertEqual(res.status_code, 409, res.text)
        self.assertEqual(model.prompts, [])
        model = self._writer(self._answer(self.DRAFT))
        res = self.client(OWNER).post(f"/api/assist/items/{jid}:1/refine",
                                      json=self._payload("add reference 4111 1111 1111 1111"))
        self.assertNotIn("4111 1111 1111 1111", model.prompts[0])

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
