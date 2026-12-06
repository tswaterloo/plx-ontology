"""Open purchase orders no record dates, expected from the supplier's lead time.

Served 12-06: 123 of 142 open POs had no requested-by date, supplier date or usable order
lead time in any system, while the supplier's item record (``SupplierItem.lead_time_days``:
the Portal's supplier product, FileMaker's raw material / packaging supplier rows) states a
lead time for the items on 76 of them. The one purchase-order reader (``po_status``) then
dates such an order by each open line's order day plus the lead time of the supplier item
both the line's item and the order's supplier name, as a stated lower-trust basis
(``supplier_lead_time``), used only when nothing else dates the order.

Checked at the boundary: the ``purchase_orders`` and ``purchase_order_lines`` views (basis,
date, verdict, days late; a restricted reader; 1/10/60 orders), ``plx.process``'s lateness
entry (the per-reader source), and that every place saying a basis in words knows each one.
"""
from __future__ import annotations

import copy
import datetime as dt
import json
import os
import tempfile
import typing
import unittest
from unittest import mock

from ontology.json_contract import validate
from operating import ontology_tools as ot
from operating import ontology_tools_business as tb
from operating import po_status
from operating.pg import business_views as bv
from operating.tests import test_business_views as tbv
from operating.tests import test_ontology_tools_table as tab
from tests import test_ontology_tools_evidence as ev
from tests import test_ontology_tools_process as tp

AS_OF = tbv.AS_OF   # 2026-11-17
FULL, OPS = tab.FULL, tab.OPS

_DOMAIN = copy.deepcopy(tbv.DOMAIN)
_DOMAIN["object_types"].append(ev._type(
    "SupplierItem", [("lead_time_days", "text"), ("supplier_item_number", "text")],
    [("portal.app_supplier_product", "portal_api"),
     ("portal.fm_raw_material_supplier", "portal_api")], display=["supplier_item_number"]))
for _lid, _src, _dst in (("PurchaseOrderLine.for_item", "PurchaseOrderLine", "Product"),
                         ("SupplierItem.offered_by", "SupplierItem", "Supplier"),
                         ("SupplierItem.for_item", "SupplierItem", "Product")):
    _DOMAIN["link_types"].append(dict(ev._link(_lid, _src, _dst), name=_lid.split(".", 1)[1],
                                      cardinality="N:1"))
for _spec in _DOMAIN["object_types"]:
    for _binding in _spec["bindings"]:
        _binding["relation"] = _binding["id"]
SCHEMA = ot.SchemaView.from_documents([_DOMAIN])
_SEEN = iter(range(10_000))


def supplier(s, key, name):
    return tbv.obj(s, "Supplier", "portal.app_supplier", key, {"name": name, "code": key})


def product(s, key):
    return tbv.obj(s, "Product", "portal.app_product", key, {"code": key, "name": key})


def item(s, key, seller, made, lead, *, markings="[]"):
    oid = tbv.obj(s, "SupplierItem", "portal.app_supplier_product", key,
                  {"lead_time_days": lead, "supplier_item_number": key}, markings=markings)
    s.link(f"sio-{key}", "SupplierItem.offered_by", oid, seller, "verified")
    s.link(f"sif-{key}", "SupplierItem.for_item", oid, made, "verified")
    return oid


def order(s, key, number, seller, ordered, lines, *, expected=None):
    """A Portal order (Pending) of ``seller`` placed on ``ordered``; ``lines``: (product,
    ordered, received) each."""
    oid = tbv.obj(s, "PurchaseOrder", "portal.app_purchase_order", key, {
        "po_number": number, "status": "Pending", "order_date": ordered,
        **({"expected_date": expected} if expected else {}), "currency": "CAD"})
    s.link(f"of-{key}", "PurchaseOrder.ordered_from", oid, seller, "verified")
    for i, (made, want, got) in enumerate(lines):
        ln = tbv.obj(s, "PurchaseOrderLine", "portal.app_purchase_order_line", f"{key}-{i}", {
            "ordered_quantity": want, "received_quantity": got, "item_code": f"IT-{i}"})
        s.link(f"pl-{key}-{i}", "PurchaseOrderLine.line_of", ln, oid, "verified")
        s.link(f"fi-{key}-{i}", "PurchaseOrderLine.for_item", ln, made, "verified")
    return oid


def lead_store():
    s = tab.Store()
    acme, other = supplier(s, "acme", "Acme"), supplier(s, "oth", "Other Co")
    p1, p2, p3, p4 = (product(s, k) for k in ("P1", "P2", "P3", "P4"))
    item(s, "si-1", acme, p1, "10")
    item(s, "si-2", other, p2, "5")               # another supplier's item: never Acme's
    item(s, "si-3a", acme, p3, "7")               # two items of one supplier disagree
    item(s, "si-3b", acme, p3, "14")
    item(s, "si-4", acme, p4, "3", markings='["finance"]')
    order(s, "sl", "PO-SL", acme, "2026-11-01", [(p1, "10", "0")])        # due 11-11: late
    order(s, "slf", "PO-SLF", acme, "2026-11-15", [(p1, "10", "4")])      # due 11-25
    order(s, "req", "PO-REQ", acme, "2026-11-01", [(p1, "10", "0")], expected="2026-12-01")
    order(s, "oth", "PO-OTH", acme, "2026-11-01", [(p2, "10", "0")])
    order(s, "amb", "PO-AMB", acme, "2026-11-01", [(p3, "10", "0")])
    # one open line dated in the future, one no supplier item dates: nothing decided
    order(s, "part", "PO-PART", acme, "2026-11-10", [(p1, "10", "0"), (p2, "5", "0")])
    # a received line says nothing; the open one dates the order
    order(s, "rcv", "PO-RCV", acme, "2026-11-02", [(p3, "10", "10"), (p1, "5", "0")])
    order(s, "fin", "PO-FIN", acme, "2026-11-01", [(p4, "10", "0")])
    # served 12-06: the Portal's copy of a FileMaker order is dated by the 2026-03-28
    # migration; the order's own day is its earliest copy's, and the lead time counts from it
    mig = order(s, "mig", "PO-MIG", acme, "2026-10-20", [(p1, "10", "0")])
    first = tbv.obj(s, "PurchaseOrder", "portal.app_purchase_order", "mig-0",
                    {"po_number": "PO-MIG", "status": "Pending", "order_date": "2026-10-01",
                     "currency": "CAD"})
    s.link("tw-mig", "PurchaseOrder.same_record_as", mig, first, "verified")
    for n in (1, 10, 60):   # cardinality: every order once, each dated
        seller = supplier(s, f"bulk{n}", f"Bulk {n}")
        made = product(s, f"B{n}")
        item(s, f"si-b{n}", seller, made, "20")
        for i in range(n):
            order(s, f"b{n}-{i}", f"PO-B{n}-{i}", seller,
                  (dt.date(2026, 9, 1) + dt.timedelta(days=i)).isoformat(), [(made, "1", "0")])
    s.conn.commit()
    return s


class SupplierLeadViews(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from operating.tests import pg_store_mode
        from operating.pg import business_views_supply as bvs
        cls._org_dir = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._org_dir.cleanup)
        tbv.org_capture(cls._org_dir.name)
        for env in (mock.patch.dict(os.environ, {"PLX_STATE_DIR": cls._org_dir.name,
                                                 "PLX_BIZ_MIN_FREE_GB": "0"}),):
            env.start()
            cls.addClassCleanup(env.stop)
        cls.store = lead_store()
        cls.dsn = pg_store_mode._load("", cls.store.conn)
        import psycopg
        from operating.pg.migrate import MIGRATIONS_DIR
        with psycopg.connect(cls.dsn, autocommit=True) as c:
            for mig in ("0038_own_issued_documents.sql", "0040_people_excluded_objects.sql",
                        "0041_business_views.sql"):
                c.execute((MIGRATIONS_DIR / mig).read_text())
        with mock.patch.object(bvs, "_mail_eta_rows", lambda rd: []):
            bv.build(cls.dsn, ["suppliers", "purchase_orders", "purchase_order_lines"],
                     schema=SCHEMA, as_of=AS_OF)

    def sql(self, query):
        import psycopg
        with psycopg.connect(self.dsn) as c:
            cur = c.execute(query)
            names = [d.name for d in cur.description]
            return [dict(zip(names, r)) for r in cur.fetchall()]

    def orders(self):
        return {r["po_number"]: r for r in self.sql(
            "SELECT po_number, status, verdict, verdict_reason, requested_date, date_basis, "
            "days_late, handle FROM biz.purchase_orders")}

    def call(self, args, actor):
        from operating.pg.ontology_reader import PgStoreReader
        from operating.pg.sqlite_compat import PgCompatConnection
        conn = PgCompatConnection(self.dsn, link_guard=True)
        self.addCleanup(conn.close)
        tools = ot.OntologyTools(PgStoreReader(conn, ot.StoreReader(self.store.conn)),
                                 tab.POLICY, item_gate=lambda a, h: True, schema=SCHEMA,
                                 grammar=None, contracts=ev.CONTRACTS, clock=lambda: ev.NOW)
        out = tb.BusinessTool(tools).call("plx.business", args, actor)
        self.assertEqual(validate(out, tb._CONTRACT["output"], root=ev.CONTRACTS), [],
                         json.dumps(out)[:1500])
        return out

    def test_an_order_nothing_dates_is_expected_by_the_suppliers_lead_time(self):
        rows = self.orders()
        late = rows["PO-SL"]
        self.assertEqual((late["status"], late["verdict"], str(late["requested_date"]),
                          late["date_basis"], late["days_late"]),
                         ("open", "late", "2026-11-11", "supplier_lead_time", 6))
        soon = rows["PO-SLF"]
        self.assertEqual((soon["verdict"], str(soon["requested_date"]), soon["date_basis"],
                          soon["days_late"]),
                         ("neither", "2026-11-25", "supplier_lead_time", None))
        # a received line says nothing; the open one (P1, 10 days) dates the order
        mig = rows["PO-MIG"]
        self.assertEqual((str(mig["requested_date"]), mig["date_basis"], mig["days_late"]),
                         ("2026-10-11", "supplier_lead_time", 37))
        rcv = rows["PO-RCV"]
        self.assertEqual((str(rcv["requested_date"]), rcv["date_basis"], rcv["days_late"]),
                         ("2026-11-12", "supplier_lead_time", 5))

    def test_a_stated_date_wins_and_nothing_is_guessed(self):
        rows = self.orders()
        self.assertEqual((rows["PO-REQ"]["date_basis"], str(rows["PO-REQ"]["requested_date"])),
                         ("header_requested_date", "2026-12-01"))
        for number in ("PO-OTH", "PO-AMB", "PO-PART"):
            with self.subTest(number=number):
                row = rows[number]
                self.assertEqual((row["verdict"], row["verdict_reason"], row["requested_date"],
                                  row["date_basis"]),
                                 ("unknown", "no_requested_date", None, None))

    def test_each_line_says_its_expected_date_and_basis(self):
        got = {(r["po_number"], r["item_code"]): (
            str(r["expected_date"]) if r["expected_date"] else None, r["expected_basis"])
            for r in self.sql("SELECT po_number, item_code, expected_date, expected_basis "
                              "FROM biz.purchase_order_lines WHERE po_number NOT LIKE 'PO-B%'")}
        self.assertEqual(got[("PO-SL", "IT-0")], ("2026-11-11", "supplier_lead_time"))
        self.assertEqual(got[("PO-REQ", "IT-0")], (None, None))     # the header governs
        self.assertEqual(got[("PO-AMB", "IT-0")], (None, None))
        # the order is undated, its P1 line still says when the supplier's lead time puts it
        self.assertEqual(got[("PO-PART", "IT-0")], ("2026-11-20", "supplier_lead_time"))
        self.assertEqual(got[("PO-PART", "IT-1")], (None, None))
        self.assertEqual(got[("PO-RCV", "IT-0")], (None, None))     # received in full
        self.assertEqual(got[("PO-RCV", "IT-1")], ("2026-11-12", "supplier_lead_time"))
        self.assertEqual(got[("PO-MIG", "IT-0")], ("2026-10-11", "supplier_lead_time"))

    def test_the_cited_supplier_item_is_read_and_a_reader_without_it_sees_nothing_of_it(self):
        lineage = {r["po_number"]: r["read_ids"] for r in self.sql(
            "SELECT t.po_number, l.read_ids FROM biz.purchase_orders t JOIN biz.lineage l ON "
            "l.view = 'purchase_orders' AND l.handle = t.handle "
            "WHERE t.po_number IN ('PO-SL', 'PO-FIN')")}
        self.assertIn("SupplierItem:portal.app_supplier_product:si-1", lineage["PO-SL"])
        self.assertIn("SupplierItem:portal.app_supplier_product:si-4", lineage["PO-FIN"])
        self.assertEqual(self.orders()["PO-FIN"]["date_basis"], "supplier_lead_time")
        cols = ["po_number", "requested_date", "date_basis", "days_late"]
        for view in ("purchase_orders", "purchase_order_lines"):
            with self.subTest(view=view):
                select = cols if view == "purchase_orders" else [
                    "po_number", "expected_date", "expected_basis"]
                ask = {"view": view, "select": select, "limit": 200, "where": [
                    {"field": "po_number", "op": "in", "value": ["PO-SL", "PO-FIN"]}]}
                full, ops = self.call(ask, FULL), self.call(ask, OPS)
                self.assertIn("PO-FIN", json.dumps(full))
                self.assertIn("PO-SL", json.dumps(ops))
                self.assertNotIn("PO-FIN", json.dumps(ops))
                self.assertNotIn("si-4", json.dumps(ops))

    def test_every_order_once_and_dated_whatever_the_count(self):
        rows = self.sql("SELECT po_number, requested_date, date_basis FROM biz.purchase_orders "
                        "WHERE po_number LIKE 'PO-B%'")
        for n in (1, 10, 60):
            with self.subTest(n=n):
                mine = [r for r in rows if r["po_number"].startswith(f"PO-B{n}-")]
                self.assertEqual(len(mine), n)
                self.assertEqual(len({r["po_number"] for r in mine}), n)
                self.assertTrue(all(r["date_basis"] == "supplier_lead_time" for r in mine))
                self.assertEqual(
                    sorted(str(r["requested_date"]) for r in mine),
                    sorted((dt.date(2026, 9, 21) + dt.timedelta(days=i)).isoformat()
                           for i in range(n)))


class OneBasisList(unittest.TestCase):
    """Every place that says a due-date basis knows each one ``po_status.BASES`` lists."""

    def test_every_basis_is_said_everywhere(self):
        from operating import (evidence_trail, proactive_engine_purchasing, proactive_suggestions,
                               process_lateness)
        from operator_api import models
        bases = set(po_status.BASES)
        self.assertEqual(set(typing.get_args(models.DueDate.model_fields["basis"].annotation)),
                         bases)
        self.assertEqual(set(process_lateness.GOVERNING), bases)
        self.assertEqual(set(evidence_trail.DUE_BASIS.values()), bases)
        for words in (proactive_suggestions._BASIS_SAID, proactive_suggestions._DUE_SAID,
                      proactive_engine_purchasing._DUE_WORDS):
            self.assertEqual(set(words), bases)
        self.assertEqual(set(evidence_trail.DUE_WORDS), bases - {"requested"})
        contracts = json.loads((po_status.Path(po_status.__file__).parent
                                / "ontology_tool_contracts.json").read_text())
        enums = []

        def walk(node):
            if isinstance(node, dict):
                if node.get("enum") and "lead_time" in node["enum"]:
                    enums.append(set(node["enum"]))
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)
        walk(contracts)
        self.assertTrue(enums)
        for enum in enums:
            self.assertEqual(enum, set(process_lateness.GOVERNING.values()))



class ProcessReaderSupplierLead(tp.Mixin, unittest.TestCase):
    """``plx.process`` reads the same rule per reader (``po_status.ContextSource``): the
    lateness entry says the basis; a supplier item the reader may not read dates nothing."""

    @classmethod
    def setUpClass(cls):
        tp.setUpModule()

    @staticmethod
    def store(item_markings="[]", lead="10"):
        s = tp.Store()
        po = s.obj("PurchaseOrder:portal.app_purchase_order:po-s")
        s.val(po, "status", "text", "ORDERED")
        s.val(po, "order_date", "date", "2099-01-05")
        seller = s.obj("Supplier:portal.app_supplier:s1")
        s.link("PurchaseOrder.ordered_from", po, seller)
        made = s.obj("Product:portal.app_product:p1")
        line = s.obj("PurchaseOrderLine:portal.app_purchase_order_line:po-s-1")
        s.val(line, "ordered_quantity", "quantity", "10", unit="each", role="ordered")
        s.link("PurchaseOrderLine.line_of", line, po)
        s.link("PurchaseOrderLine.for_item", line, made)
        si = s.obj("SupplierItem:portal.app_supplier_product:si-1", markings=item_markings)
        s.val(si, "lead_time_days", "integer", lead)
        s.link("SupplierItem.offered_by", si, seller)
        s.link("SupplierItem.for_item", si, made)
        return s, po

    def lateness(self, store, root, actor):
        base = ot.OntologyTools(ot.StoreReader(store.conn), tp.POLICY, schema=tp.SCHEMA,
                                contracts=tp.CONTRACTS, clock=lambda: tp.NOW)
        result = self.answer(tp.op.ProcessTools(base, tp.GRAPHS),
                             {"from": root, "process": "po_delivery_window"}, actor).result
        return result.get("lateness") or []

    def test_late_by_the_suppliers_lead_time_and_said_so(self):
        (late,) = self.lateness(*self.store(), tp.STAFF)
        self.assertEqual((late["late"], late["governing"], late["governing_date"],
                          late["days_late"]), (True, "supplier_lead_time", "2099-01-15", 17))

    def test_a_reader_who_cannot_read_the_supplier_item_gets_no_date_from_it(self):
        store, po = self.store(item_markings='["finance"]')
        (late,) = self.lateness(store, po, tp.STAFF)
        self.assertEqual(late["governing"], "supplier_lead_time")
        for entry in self.lateness(store, po, tp.SALES):
            self.assertNotEqual(entry.get("governing"), "supplier_lead_time", entry)
            self.assertNotIn("2099-01-15", json.dumps(entry))

    def test_the_orders_own_lead_time_comes_first(self):
        """Until 12-06 this reader read no order day or lead time at all (the store's rows
        are no ``Mapping``): an order dated by its own lead time in the views stayed
        undated here."""
        store, po = self.store()
        store.val(po, "lead_time_days", "decimal", "4")
        (late,) = self.lateness(store, po, tp.STAFF)
        self.assertEqual((late["governing"], late["governing_date"], late["days_late"]),
                         ("lead_time", "2099-01-09", 23))

    def test_no_positive_lead_time_dates_nothing(self):
        for lead in ("0", "-3", "2.5"):
            with self.subTest(lead=lead):
                for entry in self.lateness(*self.store(lead=lead), tp.STAFF):
                    self.assertNotEqual(entry.get("governing"), "supplier_lead_time")


if __name__ == "__main__":
    unittest.main()


class LateReasonSaysEstimate(unittest.TestCase):
    def test_lead_time_estimate_is_said_as_an_estimate(self):
        from operator_api.late_po_rows import late_reason
        for basis in ("supplier_lead_time", "lead_time"):
            text = late_reason({"date_basis": basis}, "2026-11-02", None)
            self.assertIn("estimate", text)
            self.assertNotIn("Needed by", text)

    def test_requested_date_still_reads_needed_by(self):
        from operator_api.late_po_rows import late_reason
        self.assertIn("Needed by", late_reason({"date_basis": "requested"}, "2026-11-02", None))
