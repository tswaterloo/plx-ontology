"""The purchasing chain's links (contract C6). One PO-number rule for every PO-number match
(``business_views_links.PoNumbers``): a number one order holds settles it unless the order is
another supplier's; a core (no PO prefix, line or revision mark, zero padding), or a number
several orders hold, only for the document's own supplier's order; a reference listing several
numbers names one order or none; ``supplier_invoices.po_match`` says how, or why not. An order
with no supplier link takes the one supplier its Sage PO invoices' vendor is linked to, read
into the supplier columns only (the invoices are finance-marked). Each main chain link has a
declared floor ``link_coverage`` alarms under. Evidence label: isolated-fixture."""
from __future__ import annotations

import datetime as dt
import json
import unittest
from contextlib import nullcontext

from operating.pg import business_views as bv
from operating.pg import business_views_links as links
from operating.pg import business_views_supply as bvs
from operating.tests.test_business_views_data_integrity import _FakeReader, _cell, _rec

AS_OF = dt.date(2026, 12, 7)
AP, INV = "RelSageApOpenDocument", "RelSagePoInvh1"
PO_B, SAGE_PO_B, SUP_B = "portal.app_purchase_order", "portal.sage_po_header", "portal.app_supplier"
FIN = '["finance"]'
SUPPLIERS = {1: "Northfield Oils Ltd", 2: "Quarry Labels", 3: "Brightwater Resins Inc",
             4: "Harbour Tins"}
# order n: (binding, number property, number, supplier by ordered_from or None, order date)
ORDERS = {1: (PO_B, "po_number", "PO5597", 1, "2025-01-10"),
          2: (PO_B, "po_number", "PO5598", 1, "2025-01-11"),
          3: (PO_B, "po_number", "PO5601", 2, "2025-02-01"),
          4: (PO_B, "po_number", "PO100439", 1, "2025-03-01"),
          5: ("bc.purchase_orders", "po_number", "PO100439", 3, "2025-03-02"),
          6: (SAGE_PO_B, "sage_po_number", "PO10000022", None, "2025-03-15")}
VENDORS = {1: 1, 2: 2, 3: None, 4: 4}   # AP vendor -> its supplier record (None: none)
# document: (quoted number, date, vendor)
DOCS = {"own-marked": ("5597-1", "2025-02-01", 1), "two-own": ("5597, 5598", "2025-02-01", 1),
        "theirs-exact": ("PO5601", "2025-02-10", 1), "no-supplier": ("PO5601", "2025-02-10", 3),
        "shared-number": ("PO100439", "2025-03-10", 1), "word": ("STOCK", "2025-02-01", 1),
        "absent": ("77777", "2025-02-01", 1), "billed": ("10000022", "2025-04-01", 4),
        "own-and-theirs": ("5597 & 5601", "2025-02-01", 1), "padded": ("05597", "2025-02-01", 1),
        "linked": ("whatever", "2025-02-01", 1), "none": (None, "2025-02-01", 1),
        "billed-theirs": ("PO10000022", "2025-04-01", 1)}


def sid(n):
    return f"Supplier:{SUP_B}:{n}"


def pid(n):
    return f"PurchaseOrder:{ORDERS[n][0]}:{n}"


def vid(n):
    return f"RelSageApVendor:portal.sage_ap_vendor:{n}"


INVOICE = f"{INV}:gen.sage.po_invh1:1"


def _world(invoice_vendors=(4,)):
    sups = {sid(n): _rec(sid(n), "Supplier", SUP_B, {"name": _cell(name)})
            for n, name in SUPPLIERS.items()}
    pos = {pid(n): _rec(pid(n), "PurchaseOrder", b, {prop: _cell(num), "order_date": _cell(day)})
           for n, (b, prop, num, _s, day) in ORDERS.items()}
    vendors = {vid(n): _rec(vid(n), "RelSageApVendor", "portal.sage_ap_vendor",
                            {"vendname": _cell(f"Vendor {n}"), "vendorid": _cell(f"V{n}")})
               for n in VENDORS}
    did = {k: f"{AP}:gen.sage.ap_open_document:{k}" for k in DOCS}
    docs = {did[k]: _rec(did[k], AP, "gen.sage.ap_open_document", {
        "idinvc": _cell(k), "dateinvc": _cell(day), "txttrxtype": _cell("1"),
        "swpaid": _cell("1"), **({"idponbr": _cell(text)} if text else {})})
        for k, (text, day, _v) in DOCS.items()}
    invoices = {INVOICE: _rec(INVOICE, INV, "gen.sage.po_invh1",
                              {"ponumber": _cell("PO10000022"), "vdcode": _cell("V4")})}
    invoices[INVOICE].handles[f"test://{INVOICE}"] = FIN   # Sage PO invoices are finance-marked
    link_map = {
        "PurchaseOrder.ordered_from": {pid(n): [(sid(s), "[]")] for n, o in ORDERS.items()
                                       if (s := o[3]) is not None},
        f"{AP}.vendor": {did[k]: [(vid(v), "[]")] for k, (_t, _d, v) in DOCS.items()},
        f"{AP}.purchase_order": {did["linked"]: [(pid(2), "[]")]},
        "RelSageApVendor.portal_supplier": {vid(v): [(sid(s), "[]")]
                                            for v, s in VENDORS.items() if s is not None},
        f"{INV}.purchase_order": {INVOICE: [(pid(6), FIN)]},
        f"{INV}.vendor": {INVOICE: [(vid(v), FIN) for v in invoice_vendors]},
    }
    return _FakeReader({"Supplier": sups, "PurchaseOrder": pos, "RelSageApVendor": vendors,
                        AP: docs, INV: invoices}, link_map)


class OnePoNumberRule(unittest.TestCase):
    def test_keys_strongest_first_with_marks_padding_and_lists_reduced(self):
        self.assertEqual(links.po_number_keys("PO#5597"), (["PO#5597", "5597", "PO5597"], ["5597"]))
        self.assertEqual(links.po_number_keys("5597-1")[1], ["5597-1", "5597"])
        self.assertEqual(links.po_number_keys("05597")[1], ["05597", "5597"])
        self.assertEqual(links.po_number_keys("5597A")[1], ["5597A", "5597"])
        self.assertEqual(links.po_number_keys("5597 & 5598")[0], ["5597 & 5598", "5597", "5598"])
        self.assertEqual(links.po_number_keys("  "), ([], []))

    def test_with_no_supplier_only_a_number_one_order_holds_exactly_settles(self):
        orders = [bv.Thing([r]) for r in _world()._records["PurchaseOrder"].values()]
        rule = links.PoNumbers(orders)
        got = rule.resolve("PO#5597")
        self.assertEqual((got.thing.rep.object_id, got.outcome), (pid(1), "number"))
        self.assertEqual(rule.resolve("5597")[:2], (None, "supplier unknown"))
        self.assertEqual(rule.resolve("PO100439")[:2], (None, "several orders"))


class SupplierInvoicesPoMatch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        rows = list(bv.VIEWS["supplier_invoices"].build(_world(), AS_OF))
        cls.rows = {r.values["document_number"]: r for r in rows}
        recs = _world()._records["PurchaseOrder"]
        cls.order = {bv._rep_handle(recs[pid(n)]): n for n in ORDERS}

    def got(self, key):
        v = self.rows[key].values
        return self.order.get(v["po_handle"]), v["po_match"]

    def test_a_marked_or_padded_number_reaches_its_own_suppliers_order(self):
        self.assertEqual(self.got("own-marked"), (1, "number core"))
        self.assertEqual(self.got("padded"), (1, "number core"))

    def test_a_list_naming_two_own_orders_names_none(self):
        self.assertEqual(self.got("two-own"), (None, "several orders"))

    def test_a_list_naming_its_own_and_another_suppliers_order_names_its_own(self):
        self.assertEqual(self.got("own-and-theirs"), (1, "number core"))

    def test_another_suppliers_order_is_never_linked_even_by_its_whole_number(self):
        self.assertEqual(self.got("theirs-exact"), (None, "another supplier"))
        self.assertIn(pid(3), self.rows["theirs-exact"].col_reads["po_match"])

    def test_a_whole_number_one_order_holds_settles_without_a_supplier(self):
        self.assertEqual(self.got("no-supplier"), (3, "number"))

    def test_a_number_two_orders_hold_settles_for_the_documents_own_supplier(self):
        self.assertEqual(self.got("shared-number"), (4, "number core"))

    def test_a_supplier_reached_through_po_invoices_gates_and_joins_the_column(self):
        self.assertEqual(self.got("billed"), (6, "number core"))
        reads = self.rows["billed"].col_reads["po_handle"]
        self.assertTrue({INVOICE, vid(4)} <= set(reads))
        self.assertIn(FIN, self.rows["billed"].col_link_marks["po_handle"])
        self.assertNotIn(INVOICE, self.rows["billed"].reads)

    def test_a_refusal_resting_on_finance_marked_invoices_carries_their_mark(self):
        """'another supplier' on an order whose supplier only its PO invoices state is a fact
        read from those invoices: po_match carries them and their links' finance marking, as
        a match's po_handle does, never the row."""
        row = self.rows["billed-theirs"]
        self.assertEqual(self.got("billed-theirs"), (None, "another supplier"))
        self.assertTrue({INVOICE, vid(4)} <= set(row.col_reads["po_match"]))
        self.assertIn(FIN, row.col_link_marks["po_match"])
        self.assertEqual(_world()._records[INV][INVOICE].handles[f"test://{INVOICE}"], FIN)
        self.assertNotIn(INVOICE, row.reads)
        self.assertNotIn(FIN, row.marks)

    def test_unmatched_references_say_why_and_unstated_says_nothing(self):
        self.assertEqual(self.got("word"), (None, "not a number"))
        self.assertEqual(self.got("absent"), (None, "no such order"))
        self.assertEqual(self.got("none"), (None, None))
        self.assertEqual(self.got("linked"), (2, "source link"))

    def test_the_version_moved_with_the_output(self):
        self.assertGreaterEqual(bv.VIEWS["supplier_invoices"].version, 8)


class OrderSupplierFromPoInvoices(unittest.TestCase):
    def setUp(self):
        self.rd = _world()
        self.recs = self.rd._records["PurchaseOrder"]
        _s, self.things = bvs.supplier_things(self.rd)
        self.billed = bvs.billed_suppliers(self.rd, self.recs)
        self.ordered_from = self.rd.linked("PurchaseOrder.ordered_from", self.recs, _s)

    def test_an_order_with_no_supplier_link_takes_its_invoices_vendors_supplier(self):
        row = bv.Row(bv.Thing([self.recs[pid(6)]]))
        sup = bvs.order_supplier(row, bv.Thing([self.recs[pid(6)]]), self.ordered_from,
                                 self.billed, self.things)
        self.assertEqual(sup.rep.object_id, sid(4))
        self.assertEqual(row.values["supplier"], "Harbour Tins")
        for col in bvs.SUPPLIER_COLUMNS:   # the finance-marked invoice marks these columns only
            self.assertTrue({INVOICE, vid(4)} <= set(row.col_reads[col]), col)
            self.assertIn(FIN, row.col_link_marks[col])
        self.assertNotIn(INVOICE, row.reads)
        self.assertNotIn(FIN, row.marks)

    def test_an_order_linked_to_its_supplier_keeps_that_link(self):
        got = bvs.order_supplier_of(bv.Thing([self.recs[pid(1)]]), self.ordered_from,
                                    self.billed, self.things)
        self.assertEqual((got[0].rep.object_id, got[1]), (sid(1), ()))

    def test_invoices_naming_two_suppliers_name_none(self):
        rd = _world(invoice_vendors=(1, 4))
        self.assertEqual(bvs.billed_suppliers(rd, rd._records["PurchaseOrder"]), {})

    def test_a_receipt_of_such_an_order_takes_that_supplier(self):
        from operating.tests.test_receipts_po_of_lines import _FakeRead, _Reader
        rd = _world()
        rcpt = _rec("Receipt:portal.sage_po_receipt_header:1", "Receipt",
                    "portal.sage_po_receipt_header", {"sage_receipt_number": _cell("RC1")})
        reader = _Reader({**rd._records, "Receipt": {rcpt.object_id: rcpt}, "ReceiptLine": {}},
                         {**rd._links, "Receipt.receives": {rcpt.object_id: [(pid(6), "[]")]}})
        po = self.recs[pid(6)]
        reader._memos["purchase_orders"] = {"orders": {po.object_id: bvs.Purchase(
            bv.Thing([po]), _FakeRead(), None, None, None, set(), [], bvs.Sources(), {})}}
        row = next(iter(bv.VIEWS["receipts"].build(reader, AS_OF)))
        self.assertEqual(row.values["supplier_handle"],
                         bv._rep_handle(rd._records["Supplier"][sid(4)]))
        self.assertIn(INVOICE, row.col_reads["supplier_handle"])
        self.assertNotIn(INVOICE, row.reads)
        self.assertGreaterEqual(bv.VIEWS["receipts"].version, 6)


class _Conn:
    """A connection answering column_health's link reads and the alarm's reads."""

    def __init__(self, got=None, rows=()):
        self.got, self.rows = got, list(rows)

    def transaction(self):
        return nullcontext()

    def execute(self, sql, args=None):
        rows = [] if args == ("zero",) else self.rows
        got = self.got
        return type("C", (), {"fetchall": lambda _s: rows, "fetchone": lambda _s: got})()


class CoverageFloors(unittest.TestCase):
    def test_a_floor_is_five_points_under_its_expected_reading_rounded_down(self):
        self.assertEqual(links.floor_below(0.782, None, "x").share, 0.73)
        self.assertEqual(links.floor_below(1.0, None, "x").share, 0.95)
        self.assertEqual(links.floor_below(0.916, None, "x").share, 0.86)
        self.assertEqual(links.LINK_FLOORS[("receipts", "supplier_handle")].share, 0.73)

    def test_every_floor_names_a_declared_link_of_a_registered_view(self):
        for (view, col), floor in links.LINK_FLOORS.items():
            cols = [(c.name, c.kind) for c in bv.VIEWS[view].cols]
            self.assertIn(col, links.links_of(cols, view), (view, col))
            self.assertTrue(0 < floor.share <= 1 and floor.why, (view, col))
        self.assertIn(("supplier_invoices", "po_handle"), links.LINK_FLOORS)

    def test_a_reading_carries_its_basis_and_floor_and_one_under_it_alarms(self):
        from operating.pg import column_health as ch
        view = "supplier_invoices"
        cols = [(c.name, c.kind) for c in bv.VIEWS[view].cols]
        sql = links.link_sql("biz", view, links.links_of(cols, view))
        self.assertIn("FILTER (WHERE v.po_number IS NOT NULL AND v.payee_class = 'trade')", sql)
        # rows, po links, resolved, supplier links, resolved, basis rows, basis po links
        got = ch._link_rows(_Conn(got=(1000, 120, 120, 990, 990, 100, 80)), "biz", view, cols)
        reading = dict(got)["(link) po_handle -> purchase_orders"]
        floor = reading["top_values"]["floor"]
        self.assertEqual((floor["rows"], floor["linked"], floor["share"]), (100, 80, 0.8))
        self.assertEqual(links.link_drops(reading["top_values"], reading["fill"],
                                          reading["top_share"]), ["floor"])
        alarm = ch.alarm_checks(_Conn(rows=[(view, "(link) po_handle -> purchase_orders",
                                             reading["fill"], reading["top_share"],
                                             json.loads(json.dumps(reading["top_values"])))]))
        self.assertEqual(alarm[0]["state"], "breach")
        self.assertIn("supplier_invoices.po_handle -> purchase_orders (floor)", alarm[0]["detail"])

    def test_a_reading_at_or_above_its_floor_and_an_unfloored_link_do_not_alarm(self):
        ok = links.link_reading(100, 95, 95, None,
                                links.link_basis("receipts", {"po_handle": "purchase_orders"},
                                                 (100, 95, 95), "po_handle"))
        self.assertEqual(ok["top_values"]["floor"]["share"], 0.95)
        self.assertEqual(links.link_drops(ok["top_values"], ok["fill"], ok["top_share"]), [])
        self.assertIsNone(links.link_basis("lots", {"product_handle": "products"}, (1, 0, 0),
                                           "product_handle"))


if __name__ == "__main__":
    unittest.main()
