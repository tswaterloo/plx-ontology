"""A supplier document reaches the purchase order whose number it quotes without the order's
PO prefix (``supplier_invoices.po_handle``, ``QuotedPo``) only when the order is the document's
own supplier's: the same supplier record, or one the party rule (``party_keys``) holds as the
same business. A vendor's other references never settle it, however many agree (a collision
with another supplier's order looks the same), and a document dated before the order never
bills it. Evidence label: isolated-fixture."""
from __future__ import annotations

import datetime as dt
import unittest

from operating.pg import business_views as bv
from operating.pg.business_views_links import po_number_core
from operating.tests.test_business_views_data_integrity import _FakeReader, _cell, _rec

AS_OF = dt.date(2026, 12, 7)
AP = "RelSageApOpenDocument"
PO_B, SUP_B, VEND_B = "portal.app_purchase_order", "portal.app_supplier", "portal.sage_ap_vendor"
SUPPLIERS = {1: "Northfield Oils Ltd", 2: "Quarry Labels", 3: "Brightwater Resins Inc",
             4: "Delta Cartons", 5: "Ostrander Glycols", 6: "Pinecrest Freight",
             7: "Harbour Tins", 8: "OSTRANDER GLYCOLS (EFT)"}
# order n: (number, supplier, order date)
ORDERS = {1: ("PO5597", 1, "2025-01-10"), 2: ("PO5601", 3, "2025-02-01"),
          3: ("PO5602", 3, "2025-02-03"), 4: ("PO5603", 3, "2025-02-04"),
          5: ("PO5604", 4, "2025-02-05"), 6: ("PO5610", 5, "2025-03-01")}
# vendor n -> its supplier record (None: a payee no supplier record holds)
VENDORS = {1: 1, 2: 2, 3: None, 4: 6, 5: 7, 6: 8}
# document n: (quoted number, date, vendor)
DOCS = {1: ("5597", "2025-01-20", 1),       # its own supplier's order
        2: ("5597", "2024-12-01", 1),       # dated before the order
        3: ("5601", "2025-02-10", 2),       # one reference colliding with supplier 3's order
        4: ("5601", "2025-02-10", 4),       # two references of one vendor, both supplier 3's
        5: ("PO#5602", "2025-02-11", 4),
        6: ("5601", "2025-02-12", 5),       # three references of one vendor, all supplier 3's
        7: ("5602", "2025-02-12", 5),
        8: ("5603", "2025-02-13", 5),
        9: ("5601", "2025-02-12", 3),       # a payee whose references name two suppliers' orders
        10: ("5604", "2025-02-12", 3),
        11: ("PO#5610", "2025-03-05", 6)}   # another record of the order's supplier's business


def _world():
    sid = lambda n: f"Supplier:{SUP_B}:{n}"   # noqa: E731
    vid = lambda n: f"RelSageApVendor:{VEND_B}:{n}"   # noqa: E731
    did = lambda n: f"{AP}:gen.sage.ap_open_document:{n}"   # noqa: E731
    pid = lambda n: f"PurchaseOrder:{PO_B}:{n}"   # noqa: E731
    sups = {sid(n): _rec(sid(n), "Supplier", SUP_B, {"name": _cell(name)})
            for n, name in SUPPLIERS.items()}
    pos = {pid(n): _rec(pid(n), "PurchaseOrder", PO_B,
                        {"po_number": _cell(num), "order_date": _cell(day)})
           for n, (num, _s, day) in ORDERS.items()}
    vendors = {vid(n): _rec(vid(n), "RelSageApVendor", VEND_B,
                            {"vendname": _cell(f"Vendor {n}"), "vendorid": _cell(f"V{n}")})
               for n in VENDORS}
    docs = {did(n): _rec(did(n), AP, "gen.sage.ap_open_document", {
        "idinvc": _cell(f"INV-{n}"), "idponbr": _cell(text), "dateinvc": _cell(day),
        "txttrxtype": _cell("1"), "swpaid": _cell("1")}) for n, (text, day, _v) in DOCS.items()}
    links = {
        "PurchaseOrder.ordered_from": {pid(n): [(sid(s), "[]")] for n, (_x, s, _d) in ORDERS.items()},
        f"{AP}.vendor": {did(n): [(vid(v), "[]")] for n, (_t, _d, v) in DOCS.items()},
        "RelSageApVendor.portal_supplier": {vid(v): [(sid(s), "[]")]
                                            for v, s in VENDORS.items() if s is not None},
    }
    rd = _FakeReader({"Supplier": sups, "PurchaseOrder": pos, "RelSageApVendor": vendors,
                      AP: docs}, links)
    return rd


def _linked():
    rd = _world()
    rows = {r.values["document_number"]: r for r in bv.VIEWS["supplier_invoices"].build(rd, AS_OF)}
    numbers = {bv._rep_handle(rec): rec.cell("po_number").value
               for rec in rd._records["PurchaseOrder"].values()}
    return {k: numbers.get(r.values.get("po_handle")) for k, r in rows.items()}, rows


class QuotedPoNumbers(unittest.TestCase):
    def setUp(self):
        self.got, self.rows = _linked()

    def test_the_number_core_drops_only_the_po_prefix(self):
        self.assertEqual([po_number_core(x) for x in (
            "PO#5597", "P.O. 5597", "po no. 5597", "PO-5597", "5597", "PO10000022-USD",
            "POLY12", "N/A", None)],
            ["5597", "5597", "5597", "5597", "5597", "10000022-USD", "POLY12", "", ""])

    def test_a_bare_number_reaches_its_own_suppliers_order(self):
        self.assertEqual(self.got["INV-1"], "PO5597")

    def test_a_document_dated_before_the_order_never_bills_it(self):
        self.assertIsNone(self.got["INV-2"])

    def test_one_or_two_colliding_references_of_a_vendor_link_nothing(self):
        self.assertEqual((self.got["INV-3"], self.got["INV-4"], self.got["INV-5"]),
                         (None, None, None))

    def test_three_consistent_references_of_another_supplier_record_link_nothing(self):
        """Agreement among a vendor's own references is no proof the records are one business:
        a collision with another supplier's orders looks the same."""
        self.assertEqual((self.got["INV-6"], self.got["INV-7"], self.got["INV-8"]),
                         (None, None, None))

    def test_references_naming_two_suppliers_orders_link_nothing(self):
        self.assertEqual((self.got["INV-9"], self.got["INV-10"]), (None, None))

    def test_a_record_the_party_rule_holds_as_the_same_business_reaches_its_order(self):
        self.assertEqual(self.got["INV-11"], "PO5610")
        reads = self.rows["INV-11"].col_reads["po_handle"]   # both records join its class
        self.assertTrue({f"Supplier:{SUP_B}:5", f"Supplier:{SUP_B}:8"} <= set(reads))

    def test_the_version_moved_with_the_output(self):
        self.assertGreaterEqual(bv.VIEWS["supplier_invoices"].version, 7)


if __name__ == "__main__":
    unittest.main()
