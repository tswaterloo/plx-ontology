"""The readers of a customer invoice's balance take it from the receivable definition
(``operating.pg.receivable_reads``), not from the invoice record's own raw fields: the overdue
alert, the invoice question reply and the account line of a drafted reply.

The definition is stood in for by ``receivable_world`` (a fixture store holds no views); a case
states otherwise than the raw record as the views do (a Sage invoice states no raw status, a
pilot record is left out, an unstated balance is no figure, never 0).
SYNTHETIC rows only; evidence label: isolated-fixture."""
from __future__ import annotations

import unittest

from operating import autopilot_drafter as ad
from operating import autopilot_handlers as ah
from operating import proactive_business as pb
from operating.tests import receivable_world
from operating.tests.test_autopilot import Fixture
from operating.tests.test_autopilot_sender_scope import SenderScope
from operating.tests.test_proactive_business import BusinessAlerts, invoice
from operating.tests.test_proactive_engine import World
from operating.tests.test_proactive_threads import OUTSIDE

ASK = "Has invoice 70011 been paid?"


class OverdueAlert(BusinessAlerts):
    def test_a_sage_invoice_with_no_raw_status_is_found_overdue(self):
        w = World()
        sage = invoice(w)
        w.rows["object_values"] = [r for r in w.rows["object_values"]
                                   if not (r["object_id"] == sage and r["property"] == "status")]
        receivable_world.patch(self, {sage: {"status": None}})
        self.run_rules(w)
        (gap,) = self.kinds(pb.OVERDUE)
        self.assertEqual(gap["object_id"], sage)
        self.assertIn("1200.5 CAD unpaid 48 days past its due date 2026-09-01", gap["summary"])

    def test_the_balance_is_the_definitions_not_the_records_raw_field(self):
        w = World()
        raw_paid = invoice(w, status="Paid", left="0")
        receivable_world.patch(self, {raw_paid: {"status": "Open", "remaining": "75.25"}})
        self.run_rules(w)
        (gap,) = self.kinds(pb.OVERDUE)
        self.assertIn("75.25 CAD unpaid", gap["summary"])

    def test_a_pilot_invoice_the_definition_leaves_out_is_never_alerted(self):
        w = World()
        pilot = invoice(w)                      # open and overdue on its raw record
        real = invoice(w)
        receivable_world.patch(self, {pilot: None})
        self.run_rules(w)
        (gap,) = self.kinds(pb.OVERDUE)
        self.assertEqual(gap["object_id"], real)

    def test_a_credit_is_never_overdue_and_an_unstated_balance_is_skipped(self):
        w = World()
        credit = invoice(w)
        unstated = invoice(w)
        receivable_world.patch(self, {credit: {"remaining": "-80", "kind": "credit_note"},
                                      unstated: {"remaining": None}})
        summary = self.run_rules(w)
        self.assertEqual(self.kinds(pb.OVERDUE), [])
        self.assertEqual(summary["not_evaluated"][pb.OVERDUE], {"balance_unknown": 1})

    def test_copies_whose_definition_rows_disagree_state_nothing(self):
        w = World()
        first, second = invoice(w), invoice(w)
        w.link("SalesInvoice.same_record_as", first, second)
        receivable_world.patch(self, {first: {"remaining": "10"}, second: {"remaining": "900"}})
        summary = self.run_rules(w)
        self.assertEqual(self.kinds(pb.OVERDUE), [])
        self.assertEqual(summary["not_evaluated"][pb.OVERDUE], {"balance_unknown": 1})


class InvoiceQuestion(Fixture):
    new_customer = SenderScope.new_customer
    invoice = SenderScope.invoice
    ctx = SenderScope.ctx
    mail = SenderScope.mail
    event = SenderScope.event

    def setUp(self) -> None:
        super().setUp()
        self.ids = []

    def answer(self, inv: str, **states) -> dict:
        receivable_world.patch(self, {inv: states} if states != {"gone": True} else {inv: None})
        return ah.h_ledger(self.ctx(), self.event(self.mail(ASK), ASK, records=[inv]))

    def test_paid_in_full_only_when_the_definition_states_nothing_remains(self):
        inv = self.invoice("70011", self.customer)
        got = self.answer(inv, remaining="0")
        self.assertIn("Invoice 70011 is paid in full.", got["summary"])
        self.assertEqual(got["ledger"][0]["remaining"], "0")

    def test_an_unstated_remaining_is_never_paid_in_full_and_never_zero(self):
        inv = self.invoice("70011", self.customer)      # raw record says 40.00 remains
        got = self.answer(inv, remaining=None)
        self.assertEqual(got["summary"],
                         "Invoice 70011: the open balance is not stated in our records.")
        self.assertIsNone(got["ledger"][0]["remaining"])
        self.assertNotIn("paid in full", got["draft"]["body"])
        self.assertNotIn("40.00", got["draft"]["body"])

    def test_the_balance_and_due_date_are_the_definitions(self):
        inv = self.invoice("70011", self.customer)
        got = self.answer(inv, remaining="12.5", due_date="2026-12-01")
        self.assertIn("Invoice 70011: 12.5 CAD remains open, due 2026-12-01.", got["summary"])

    def test_a_pilot_invoice_is_never_quoted_as_real(self):
        inv = self.invoice("70011", self.customer)
        got = self.answer(inv, gone=True)
        self.assertEqual(got.get("ledger"), [])
        self.assertNotIn("40.00", str(got))


class AccountLine(Fixture):
    new_customer = SenderScope.new_customer
    invoice = SenderScope.invoice
    ctx = SenderScope.ctx

    def setUp(self) -> None:
        super().setUp()
        self.ids = []
        self.inv = self.invoice("INV-1", self.customer)    # its raw record says 40.00 remains

    def lines(self, **states) -> str:
        receivable_world.patch(self, {self.inv: states if states != {"gone": True} else None})
        text = "Where is my order?"
        msg = self.message(1, text, subject="Status")
        event = {"object_id": msg, "subject": "Status", "text": text,
                 "sender": OUTSIDE, "channel": "mail"}
        return "\n".join(ad.account_lines(self.ctx(), event, text))

    def test_the_owed_line_states_the_definitions_balance(self):
        self.assertIn("INV-1: 12.5 CAD open", self.lines(remaining="12.5"))

    def test_an_unstated_or_zero_balance_and_a_pilot_invoice_state_no_owed_line(self):
        for states in ({"remaining": None}, {"remaining": "0"}, {"gone": True}):
            with self.subTest(states):
                self.assertNotIn("INV-1", self.lines(**states))


if __name__ == "__main__":
    unittest.main()
