"""Sage credit notes and unknown costs in the business views (split out of ``test_business_views``
for size; it shares that module's fixture): a credit note is a negative sale, ``document_kind``
says invoice or credit note, and a unit cost of 0 or none is an unknown cost."""
from __future__ import annotations

import unittest

from operating.tests import test_business_views as tbv


class CreditNotesAndCosts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tbv.BusinessViews.setUpClass.__func__(cls)

    base, call, lines = tbv.BusinessViews.base, tbv.BusinessViews.call, tbv.BusinessViews.lines
    text, sums = staticmethod(tbv.BusinessViews.text), tbv.BusinessViews.sums

    def test_sage_credit_notes_are_negative_sales_in_the_invoices_and_their_lines(self):
        """Sage's order-entry invoices hold no credit note: 15 credit notes in October and 29
        in November (CA$-42k and US$-136k, CA$-41k and US$-2k with tax) were in no revenue
        figure. A credit note (AR type 3) is a negative invoice, its subtotal the total less
        the tax Sage states, and one negative line; it states no cost, so no margin."""
        got = self.call({"view": "sales_invoices", "where": [
            {"field": "invoice_number", "op": "in", "value": ["CN-1", "CN-2"]}],
            "select": ["invoice_number", "invoice_date", "subtotal", "tax", "total",
                       "exchange_rate", "customer"], "limit": 10})
        by = {self.text(r["values"]["invoice_number"]["value"]): r["values"] for r in got["rows"]}
        self.assertEqual(set(by), {"CN-1", "CN-2"})
        cad, usd = by["CN-1"], by["CN-2"]
        self.assertEqual((cad["subtotal"]["value"], cad["tax"]["value"], cad["total"]["value"],
                          cad["total"]["currency"], self.text(cad["customer"]["value"])),
                         ("-100", "-13", "-113", "CAD", "Acme Ltd"))
        self.assertEqual((usd["subtotal"]["value"], usd["total"]["currency"]), ("-250", "USD"))
        # the rate is the document's own: its home-currency total over its total
        self.assertEqual(usd["exchange_rate"]["value"], "1.25")
        _out, lines = self.lines("CN-1")
        self.assertEqual(list(lines), ["Credit note CN-1"])
        only = lines["Credit note CN-1"]
        self.assertEqual((only["line_type"][0], only["revenue"], only["cost"], only["margin"],
                          only["margin_basis"][0]),
                         ("credit_note", ("-100", "CAD"), (None, None), (None, None),
                          "credit_note"))
        # revenue by the measure's own view: credits reduce it, per currency, never mixed
        total = self.call({"view": "sales_invoice_lines", "where": [
            {"field": "invoice_number", "op": "in", "value": ["CN-1", "CN-2"]}],
            "measures": [{"fn": "sum", "field": "revenue"}]})
        self.assertEqual(self.sums(total), {"CAD": "-100", "USD": "-250"})
        # a credit note is a row once, in the invoices and as one line
        every = self.call({"view": "sales_invoices", "where": [
            {"field": "invoice_number", "op": "in", "value": ["CN-1", "CN-2"]}],
            "measures": [{"fn": "count"}]})
        self.assertEqual(sum(int(g["measures"][0]["value"]) for g in every["groups"]), 2)


    def test_document_kind_says_invoice_or_credit_note_on_both_views(self):
        """A count of invoices is over document_kind = invoice: the credit notes are rows of
        the same views, said by one field from the source document, never by a number prefix."""
        for view in ("sales_invoices", "sales_invoice_lines"):
            got = self.call({"view": view, "where": [
                {"field": "invoice_number", "op": "in", "value": ["CN-1", "CN-2", "IN-Z0"]}],
                "select": ["invoice_number", "document_kind"], "limit": 20})
            kinds = {self.text(r["values"]["invoice_number"]["value"]):
                     self.text(r["values"]["document_kind"]["value"]) for r in got["rows"]}
            self.assertEqual(kinds, {"CN-1": "credit_note", "CN-2": "credit_note", "IN-Z0": "invoice"}, view)
            only_invoices = self.call({"view": view, "where": [
                {"field": "invoice_number", "op": "in", "value": ["CN-1", "CN-2", "IN-Z0"]},
                {"field": "document_kind", "op": "=", "value": "invoice"}],
                "select": ["invoice_number"], "limit": 20})
            self.assertEqual({self.text(r["values"]["invoice_number"]["value"])
                              for r in only_invoices["rows"]}, {"IN-Z0"}, view)


    def test_a_zero_unit_cost_is_an_unknown_cost_not_a_free_line(self):
        """43 November lines (CA$44k of item revenue) stated a unit cost of 0 and counted as
        100% margin: a cost of 0 or none is unknown, its margin unstated, its revenue still
        revenue; a line with a real cost beside it keeps its margin."""
        _out, got = self.lines("IN-Z0")
        free, costed = got["line s0-a"], got["line s0-b"]
        self.assertEqual((free["revenue"], free["cost"], free["margin"], free["margin_pct"],
                          free["margin_basis"][0]),
                         (("20", "CAD"), (None, None), (None, None), (None, None), "cost_unknown"))
        self.assertEqual((costed["revenue"], costed["cost"], costed["margin"],
                          costed["margin_basis"][0]),
                         (("10", "CAD"), ("4", "CAD"), ("6", "CAD"), "same_currency"))
        rows = self.call({"view": "sales_invoice_lines", "where": [
            {"field": "invoice_number", "op": "=", "value": "IN-Z0"},
            {"field": "margin_basis", "op": "=", "value": "cost_unknown"}],
            "measures": [{"fn": "sum", "field": "revenue"}]})
        self.assertEqual(rows["groups"][0]["measures"][0]["value"], "20")


if __name__ == "__main__":
    unittest.main()
