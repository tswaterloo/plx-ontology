"""Sage invoices keyed straight into AR and the invoice link of every AR document (12-07: 14 open
invoices, CA$294k and US$263k, were no ``sales_invoices`` row, so open receivables fell short of
Sage's ledger; 22 open invoice documents carried no ``invoice_handle``). Own small store: the
shared fixture of ``test_business_views`` holds no invoice the order-entry records and the AR
ledger both number."""
from __future__ import annotations

import unittest
from decimal import Decimal
from unittest import mock

from operating.pg import business_views as bv
from operating.tests import test_business_views as tbv
from operating.tests import test_ontology_tools_table as tab


def small_build():
    s = tab.Store()
    acme = tbv.cust(s, "portal.sage_ar_customer", "acme", "ACME LTD", "C1", currency="CAD")
    # an order-entry invoice whose AR document states no link yet (the link lags by days)
    ia = tbv.sinv(s, "sa", "IN-A", "2026-11-01", "100.00", "CAD", acme)
    s.val(ia, "customer_number", "text", "C1")
    tbv.doc(s, "da", acme, "IN-A", "100.00", "CAD")
    # one whose AR document states the link: the stated link stands
    ib = tbv.sinv(s, "sb", "IN-B", "2026-11-02", "150.00", "CAD", acme)
    s.val(ib, "customer_number", "text", "C1")
    db = tbv.doc(s, "db", acme, "IN-B", "150.00", "CAD")
    s.link("ar-si-b", f"{tbv.AR}.sales_invoice", db, ib, "verified")
    # an invoice keyed straight into AR (no order-entry record), open, with tax
    tbv.doc(s, "d1", acme, "AR-1", "250.00", "USD", tax="20")
    # one settled; a credit note and a receipt
    tbv.doc(s, "d2", acme, "AR-2", "999.00", "CAD", paid="1", paid_on="20260920")
    tbv.doc(s, "d3", acme, "CN-A", "-110.00", "CAD", kind="3", tax="-10", home="-110")
    tbv.doc(s, "d4", acme, "RC-A", "-50.00", "CAD", kind="11")
    # a test-class order-entry invoice (no sales_invoices row) its AR document states a link to
    tt = tbv.sinv(s, "st", "TEST INVOICE 9", "2026-11-03", "5.00", "CAD", acme)
    s.val(tt, "customer_number", "text", "C1")
    dt_ = tbv.doc(s, "dt", acme, "TEST INVOICE 9", "5.00", "CAD")
    s.link("ar-si-t", f"{tbv.AR}.sales_invoice", dt_, tt, "verified")
    # one number twice in AR: two documents, two rows (none dropped), the amount of each unknown
    tbv.doc(s, "d5", acme, "AR-3", "10.00", "CAD", paid="1")
    tbv.doc(s, "d6", acme, "AR-3", "20.00", "CAD", paid="1")
    return s


class ArInvoices(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with mock.patch.object(tbv, "build", small_build):
            tbv.BusinessViews.setUpClass.__func__(cls)

    rows_of = tbv.BusinessViews.rows_of

    def invoices(self):
        return {(r["invoice_number"], r["document_kind"]): r for r in self.rows_of(
            "sales_invoices", ["invoice_number", "document_kind", "handle", "total", "total_currency",
                               "subtotal", "tax", "remaining", "remaining_currency", "status"])}

    def test_every_sage_invoice_is_one_row_the_order_entry_ones_and_the_ar_entered_ones(self):
        got = self.invoices()
        self.assertEqual(sorted(got), [("AR-1", "invoice"), ("AR-2", "invoice"), ("AR-3", "invoice"),
                                       ("CN-A", "credit_note"), ("IN-A", "invoice"), ("IN-B", "invoice")])
        twice = [r for r in self.rows_of("sales_invoices", ["invoice_number", "remaining", "handle"])
                 if r["invoice_number"] == "AR-3"]
        self.assertEqual(len(twice), 2)   # both documents are rows: none silently dropped
        self.assertEqual(len({r["handle"] for r in twice}), 2)
        self.assertEqual([r["remaining"] for r in twice], [None, None])   # two documents of the key: unknown
        ar = got[("AR-1", "invoice")]
        self.assertEqual((ar["total"], ar["total_currency"], ar["tax"], ar["subtotal"],
                          ar["remaining"], ar["remaining_currency"], ar["status"]),
                         (Decimal("250.00"), "USD", Decimal("20"), Decimal("230.00"),
                          Decimal("250.00"), "USD", None))
        # a settled invoice that still states an amount due leaves remaining unknown, never 0
        self.assertIsNone(got[("AR-2", "invoice")]["remaining"])

    def test_open_invoices_equal_the_sage_ledger_per_currency(self):
        ours: dict[str, Decimal] = {}
        for (_n, kind), r in self.invoices().items():
            if kind == "invoice" and r["remaining"]:
                ours[r["remaining_currency"]] = ours.get(r["remaining_currency"], 0) + r["remaining"]
        ledger: dict[str, Decimal] = {}
        for r in self.rows_of("receivable_documents", ["document_type", "status", "amount_due",
                                                       "amount_due_currency", "record_class"]):
            if r["document_type"] == "invoice" and r["status"] == "open" and r["record_class"] == "real":
                ledger[r["amount_due_currency"]] = ledger.get(r["amount_due_currency"], 0) + r["amount_due"]
        self.assertEqual(ours, ledger)
        self.assertEqual(ledger, {"CAD": Decimal("250.00"), "USD": Decimal("250.00")})

    def test_each_invoice_document_links_the_one_row_it_is(self):
        rows = self.invoices()
        docs = self.rows_of("receivable_documents", ["document_number", "invoice_handle"])
        link = {r["document_number"]: r["invoice_handle"] for r in docs if r["document_number"] != "AR-3"}
        ours = {r["handle"] for r in self.rows_of("sales_invoices", ["invoice_number", "handle"])
                if r["invoice_number"] == "AR-3"}
        self.assertEqual({r["invoice_handle"] for r in docs if r["document_number"] == "AR-3"}, ours)
        self.assertNotIn("TEST INVOICE 9", {number for number, _kind in rows})
        self.assertIsNone(link["TEST INVOICE 9"])   # its link reaches a test invoice: no row, no handle
        self.assertEqual(link["IN-A"], rows[("IN-A", "invoice")]["handle"])   # no stated link: the key
        self.assertEqual(link["IN-B"], rows[("IN-B", "invoice")]["handle"])   # the stated link
        self.assertEqual(link["AR-1"], rows[("AR-1", "invoice")]["handle"])   # its own row
        self.assertEqual(link["AR-2"], rows[("AR-2", "invoice")]["handle"])
        self.assertEqual(link["CN-A"], rows[("CN-A", "credit_note")]["handle"])
        self.assertIsNone(link["RC-A"])   # a receipt is no invoice row
        held = {r["handle"] for r in rows.values()}
        self.assertTrue(set(h for h in link.values() if h) <= held)

    def test_each_ar_keyed_invoice_is_one_line_so_revenue_by_line_is_revenue_by_invoice(self):
        heads = {r["handle"]: r for r in self.rows_of(
            "sales_invoices", ["invoice_number", "document_kind", "handle", "subtotal",
                               "subtotal_currency"]) if r["invoice_number"] in
                 ("AR-1", "AR-2", "AR-3", "CN-A")}
        lines = self.rows_of("sales_invoice_lines", [
            "invoice_number", "invoice_handle", "line_type", "revenue", "revenue_currency", "cost",
            "unit_cost", "margin", "margin_pct", "quantity", "quantity_unit", "margin_basis"])
        mine = [ln for ln in lines if ln["invoice_handle"] in heads]
        self.assertEqual(sorted(ln["invoice_handle"] for ln in mine), sorted(heads))   # exactly one each
        by = {ln["invoice_number"]: ln for ln in mine if ln["line_type"] == "ar_invoice"}
        self.assertEqual(sorted(by), ["AR-1", "AR-2", "AR-3"])
        for ln in mine:
            # unknown, never 0: no cost, margin, quantity unit
            self.assertEqual((ln["cost"], ln["unit_cost"], ln["margin"], ln["margin_pct"],
                              ln["quantity_unit"]), (None,) * 5, ln)
            self.assertEqual(ln["margin_basis"], "credit_note" if ln["line_type"] == "credit_note"
                             else "no_items")
        ar1 = by["AR-1"]
        self.assertEqual((ar1["revenue"], ar1["revenue_currency"]), (Decimal("230.00"), "USD"))
        self.assertIsNone(by["AR-2"]["revenue"])   # no tax stated, so no subtotal: no revenue, never 0
        for head in heads.values():   # every head's line revenue is its subtotal, per invoice
            line = next(ln for ln in mine if ln["invoice_handle"] == head["handle"])
            self.assertEqual((line["revenue"], line["revenue_currency"]),
                             (head["subtotal"], head["subtotal_currency"]), head["invoice_number"])
        def per_currency(pairs):
            out: dict[str, Decimal] = {}
            for cur, amount in pairs:
                if amount is not None:
                    out[cur] = out.get(cur, 0) + amount
            return out
        self.assertEqual(per_currency((ln["revenue_currency"], ln["revenue"]) for ln in mine),
                         per_currency((h["subtotal_currency"], h["subtotal"]) for h in heads.values()))

    def test_the_views_moved_with_their_output(self):
        self.assertGreaterEqual(bv.VIEWS["sales_invoices"].version, 8)
        self.assertGreaterEqual(bv.VIEWS["sales_invoice_lines"].version, 9)
        self.assertGreaterEqual(bv.VIEWS["receivable_documents"].version, 6)


if __name__ == "__main__":
    unittest.main()
