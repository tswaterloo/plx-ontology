"""The cash alerts and the forecast book read receivables, payables and credits from the business
views' definition (``operating.pg.cash_reads``), not from the raw Sage and Business Central records.

The definition is stood in for by ``cash_world`` (a fixture store holds no views); a case states
otherwise than the raw record as the views do: a copy of one invoice in two systems is stated once,
a pilot document is not stated, a credit memo's remaining is its own, an unstated amount is no
figure (never 0).
SYNTHETIC rows only; evidence label: isolated-fixture."""
from __future__ import annotations

import sqlite3
from datetime import timedelta
from decimal import Decimal

from operating import cash_forecast as cf
from operating import proactive_cash as pc
from operating.pg import cash_reads
from operating.tests import cash_world
from operating.tests.test_proactive_cash import AR, FIN, ar_invoice, doc, sage
from operating.tests.test_proactive_engine import AS_OF, Engine, World
from types import SimpleNamespace


def bc_copy(w: World, number: str, amount: str, *, due: int = -3) -> str:
    return w.obj("SalesInvoice", {
        "customer_number": "SYNTHC1", "invoice_number": number, "total_amount": amount,
        "remaining_amount": amount, "currency": "CAD", "status": "Open",
        "invoice_date": str(AS_OF - timedelta(days=27)),
        "due_date": str(AS_OF - timedelta(days=due))},
        binding="bc.salesInvoices", audience="api:bc.sales", markings=FIN)


class CashCallers(Engine):
    def book(self, w: World, **stated) -> dict:
        cash_world.patch(self, **stated)
        w.build(self.store)
        return cf.read_book(str(self.store), AS_OF)

    def docs(self, w: World, **stated) -> list[pc.Doc]:
        cash_world.patch(self, **stated)
        w.build(self.store)
        conn = sqlite3.connect(self.store)
        self.addCleanup(conn.close)
        books = pc.read_docs(SimpleNamespace(conn=conn), cash_reads.RECEIVABLE)
        return [d for docs in books.values() for d in docs]

    def test_a_sage_and_bc_copy_of_one_invoice_is_counted_once(self):
        w = World()
        ar_invoice(w, "SYNTHC1", "TW-1", 27, None, due=-3, amount="1000.00")
        twin = bc_copy(w, "TW-1", "1000.00")
        book = self.book(w, leave_out=[twin])           # the definition states Sage's row only
        mine = [e for e in book["entries"] if e.number == "TW-1"]
        self.assertEqual([(e.amount, e.object_type) for e in mine],
                         [(Decimal("1000.00"), "RelSageArOpenDocument")])

    def test_a_pilot_document_is_left_out_of_the_book(self):
        w = World()
        ar_invoice(w, "SYNTHC1", "REAL-1", 27, None, due=-3, amount="1000.00")
        pilot = bc_copy(w, "PILOT-1", "9000.00")
        book = self.book(w, leave_out=[pilot])
        self.assertEqual([e.number for e in book["entries"]], ["REAL-1"])

    def test_a_credit_memos_remaining_is_the_definitions_not_its_total(self):
        w = World()
        memo = w.obj("SalesCreditMemo", {
            "customer_number": "SYNTHC1", "bc_number": "CM-1", "total_amount": "-120.00",
            "credit_memo_date": str(AS_OF - timedelta(days=5)), "currency_code": "CAD",
            "status": "Open"}, binding="bc.salesCreditMemos", audience="api:bc.sales",
            markings=FIN)
        (credit,) = [d for d in self.docs(w, states={memo: {"remaining": "-20"}})]
        self.assertEqual((credit.kind, credit.amount, credit.balance),
                         ("credit", Decimal("-120.00"), Decimal("-20")))

    def test_an_unstated_amount_is_not_counted_and_never_read_as_zero(self):
        w = World()
        unstated = ar_invoice(w, "SYNTHC1", "NONE-1", 27, None, due=-3, amount="1000.00")
        ar_invoice(w, "SYNTHC1", "OK-1", 27, None, due=-3, amount="250.00")
        book = self.book(w, states={unstated: {"remaining": None, "total": None}})
        self.assertEqual([(e.number, e.amount) for e in book["entries"]],
                         [("OK-1", Decimal("250.00"))])
        self.assertEqual(book["not_counted"], {"receivable_balance_unknown": 1})

    def test_credits_are_read_once_from_the_receivables_book(self):
        w = World()
        doc(w, AR, {"idcust": "SYNTHC1", "idinvc": "CN-1", "dateinvc": sage(10),
                    "trxtypetxt": "3", "codecurn": "CAD", "amtinvctc": "-300.00"})
        docs = self.docs(w)
        self.assertEqual([(d.kind, d.number) for d in docs], [("credit", "CN-1")])
        self.assertEqual(pc.credit_docs(SimpleNamespace()), {})

    def test_a_document_with_no_stated_remaining_is_never_chased(self):
        from datetime import date

        from operating import autopilot_collections as collections
        w = World()
        ar_invoice(w, "SYNTHC1", "STATED-1", 60, None, due=45, amount="500.00")
        ambiguous = ar_invoice(w, "SYNTHC1", "AMBIG-1", 60, None, due=45, amount="500.00")
        cash_world.patch(self, states={ambiguous: {"remaining": None}})
        w.build(self.store)
        conn = sqlite3.connect(self.store)
        self.addCleanup(conn.close)
        st = SimpleNamespace(conn=conn, memo=lambda key, make: make())
        (account,) = collections.book(st, AS_OF, 7).values()
        self.assertEqual([d.number for d in account.overdue], ["STATED-1"])
        self.assertEqual([d.number for d in account.unreadable], ["AMBIG-1"])

    def test_a_sage_invoice_record_keeps_the_sage_system_the_view_states(self):
        w = World()
        oid = ar_invoice(w, "SYNTHC1", "SI-1", 27, None, due=-3)
        docs = self.docs(w, states={oid: {"system": "sage", "oids": ["SalesInvoice:x"]}})
        self.assertEqual([(d.system, d.type) for d in docs], [("sage", "SalesInvoice")])
