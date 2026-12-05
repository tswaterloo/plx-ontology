"""The PO page's receipts and invoices carry their stored values as fields (/api/po/lifecycle):
number, amount and currency, amount due and the payment state, never only the snippet text."""
import datetime as dt
import unittest

from operating import purchasing_loop as pl
from operator_api.purchasing_routes import CitationValues, _lifecycle_po


def _inv(handle: str, number: str, amount, due, paid, ccy="CAD", due_date=None) -> dict:
    return {"handle": handle, "supplier": "Acme Supply", "document_number": number, "document_type": "invoice",
            "document_date": "2026-10-15", "original_amount": amount, "original_amount_currency": ccy,
            "amount_due": due, "amount_due_currency": ccy, "paid": paid, "po_number": "PO900", "due_date": due_date}


class PoDocumentValuesTest(unittest.TestCase):
    def _steps(self, invoices: list, receipts: list | None = None) -> dict:
        report = pl.build_purchasing_loop(
            purchase_orders=[{"handle": "po://1", "po_number": "PO100900", "supplier_po_number": "PO900",
                              "supplier": "Acme Supply", "status": "open", "order_date": "2026-10-01"}],
            receipts=receipts or [], supplier_invoices=invoices, as_of=dt.date(2026, 12, 3))
        body = _lifecycle_po(report.items[0], False).model_dump(mode="json")
        return {s["step"]: s for s in body["steps"]}

    def test_invoice_and_receipt_values_are_served_as_fields(self) -> None:
        steps = self._steps(
            [_inv("inv://1", "88101", "3581.420", "0", None),
             _inv("inv://2", "88102", "1500", "1200.00", False, "USD", "2026-11-01"),
             _inv("inv://3", "CR-1", "-40.00", "0", None),
             _inv("inv://4", "88104", None, None, None)],
            [{"handle": "rec://1", "po_number": "PO900", "receipt_number": "R-7", "received_date": "2026-10-01",
              "total_received_qty": "2990", "supplier": "Acme Supply"}])
        got = {c["values"]["number"]: c["values"] for c in steps["invoiced"]["citations"]}
        self.assertEqual(got["88101"], {"number": "88101", "quantity": None, "amount": "3581.420", "currency": "CAD",
                                        "amount_due": "0", "due_currency": "CAD", "paid": None, "due_date": None,
                                        "payment": "paid"})
        self.assertEqual((got["88102"]["payment"], got["88102"]["amount_due"], got["88102"]["due_currency"],
                          got["88102"]["due_date"], got["88102"]["paid"]), ("open", "1200.00", "USD", "2026-11-01", False))
        self.assertEqual(got["CR-1"]["payment"], "credit_applied")
        # nothing stored: no amount and no payment state, never one guessed
        self.assertEqual((got["88104"]["amount"], got["88104"]["payment"]), (None, None))
        rec = steps["received"]["citations"]
        self.assertEqual([c["values"] for c in rec], [{"number": "R-7", "quantity": "2990", "amount": None, "currency": None,
                                                       "amount_due": None, "due_currency": None, "paid": None,
                                                       "due_date": None, "payment": None}])

    def test_unknown_value_or_payment_state_fails_closed(self) -> None:
        with self.assertRaises(ValueError):
            CitationValues(number="1", guessed="x")
        with self.assertRaises(ValueError):
            CitationValues(payment="maybe")


if __name__ == "__main__":
    unittest.main()
