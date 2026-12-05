"""The PO lifecycle routes (``operator_api.purchasing_routes.register_lifecycle``): one PO's
steps (recorded, found in mail with its words, missing), the buyer's groups, the review list
of record updates the mail supports, and preparing them, which writes nothing, rebuilds each
change from what the reader sees now (never from what the page sent) and never prepares a
receipt or AP flag.

Evidence: isolated-fixture (a stand-in report; the prepared-writes desk stubbed)."""
from __future__ import annotations

from datetime import date
from types import SimpleNamespace
import json
import unittest

from operating import purchasing_loop as pl
from operator_api import purchasing_routes as pr
from operator_api.tests.test_purchasing_ui_and_policy_gen import _signed_in_client
from operator_api.mock import MockBackend

TODAY = date(2026, 12, 2)
PORTAL = "api://public.app_purchase_order/%7B%22id%22%3A%22cmw-5950%22%7D@v1"
BC = "bc://production/co-1/purchaseOrders/doc-5993@v1"


def _ev(po, kind, said, quote, *, date_=None, n=1, mailbox="box-ross", **kw):
    row = {"message_key": f"mk-{po}-{kind}-{n}", "n": n, "po_handle": po, "kind": kind,
           "event_date": date_, "quote": quote, "cited_in": "message", "attachment": "",
           "attachment_handle": "", "confidence": "high", "said_at": f"{said}T15:00:00+00:00",
           "handle": f"graph-mail://{mailbox}/m-{kind}-{n}@x", "mailbox": mailbox,
           "sender": "Erin <erin@supplier.example>", "subject": "Re: PO", "eta_means": "ship",
           "supplier_ref": "", "carrier": "", "tracking": "", "bol": "", "invoice_number": "",
           "amount": None, "currency": ""}
    row.update(kw)
    return row


def report():
    pos = [
        {"handle": PORTAL, "po_number": "PO100873", "supplier_po_number": "PO5950",
         "supplier": "Harbor Cartons", "order_date": "2026-11-20", "status": "open",
         "source_systems": "filemaker,portal"},
        {"handle": BC, "po_number": "PO100819", "supplier_po_number": "PO5993",
         "supplier": "Ridge Packaging", "order_date": "2026-11-05", "status": "open",
         "source_systems": "bc", "pilot": False},
        {"handle": "api://sage.po_header/x@v1", "po_number": "PO10009714",
         "supplier": "Maple Textiles", "order_date": "2026-11-30", "status": "unknown",
         "source_systems": "sage"},
    ]
    events = [
        _ev(PORTAL, "sent", "2026-11-20", "See our new purchase order attached"),
        _ev(PORTAL, "acknowledged", "2026-11-23", "please see the attached confirmation",
            supplier_ref="83596"),
        _ev(PORTAL, "eta", "2026-11-23", "ship on Nov 28", date_="2026-11-28"),
        _ev(PORTAL, "eta", "2026-11-26", "now ships Dec 1", date_="2026-12-01", n=2),
        _ev(PORTAL, "shipped", "2026-12-01", "shipped today, tracking 1Z99", date_="2026-12-01",
            tracking="1Z99", carrier="UPS"),
        _ev(PORTAL, "delivered", "2026-12-02", "delivered this morning", date_="2026-12-02"),
        _ev(PORTAL, "invoiced", "2026-12-02", "Invoice 113704", invoice_number="113704"),
        _ev(BC, "acknowledged", "2026-11-17", "order confirmation 652107", supplier_ref="652107",
            mailbox="box-other"),
        _ev(BC, "eta", "2026-11-17", "target ship December 10th", date_="2026-11-30",
            mailbox="box-other"),
    ]
    return pl.build_purchasing_loop(purchase_orders=pos, events=events, as_of=TODAY,
                                    events_status="ok")


class Backend(MockBackend):
    def __init__(self):
        super().__init__()
        self.prepared = []

    def purchasing_lifecycle_report(self, who, po_number=None):
        r = report()
        if po_number is None:
            return r
        from operating.purchasing_events import digits
        items = tuple(i for i in r.items if digits(po_number) in (
            pl._norm_key(i.po_number).lstrip("po"), pl._norm_key(i.supplier_po_number or "").lstrip("po")))
        return pl.PurchasingLoopReport(as_of=r.as_of, items=items, stage_counts={},
                                       exception_counts={}, exceptions=(), total=len(items))

    def prepare_proposal(self, reader, proposal, *, origin, citations=()):
        self.prepared.append((proposal, origin, list(citations)))
        return f"pw-{len(self.prepared)}"


class LifecycleRoutes(unittest.TestCase):
    def test_a_po_shows_each_step_recorded_found_or_missing_with_its_words(self):
        client = _signed_in_client(Backend())
        body = client.get("/api/po/lifecycle", params={"po": "5950"}).json()
        self.assertEqual(body["events_status"], "ok")
        (po,) = body["items"]
        steps = {s["step"]: s for s in po["steps"]}
        self.assertEqual(list(steps), list(pl.LIFECYCLE_STEPS))
        self.assertEqual(steps["eta"]["state"], "found")
        self.assertEqual(steps["eta"]["date"], "2026-12-01")      # the latest promise governs
        self.assertIn("the date moved once", steps["eta"]["detail"])
        self.assertEqual(steps["acknowledged"]["detail"],
                         "Supplier confirmed the order (their ref 83596)")
        self.assertEqual(steps["received"]["state"], "missing")
        self.assertEqual(steps["invoiced"]["state"], "found")
        cite = steps["shipped"]["citations"][0]
        self.assertEqual((cite["snippet"], cite["open_url"][:16]),
                         ("shipped today, tracking 1Z99", "/source?handle=g"))

    def test_a_record_page_reads_only_its_own_po_never_another_suppliers_under_its_number(self):
        """Portal PO5447 (12-05): its page asked for "PO100380" and drew BC's PO100380, a
        Compagnie Parento order, beside its own. Keyed by the page's record, the read is the
        one row that record was read into; a record that is no PO's row gets none."""
        from unittest import mock
        from operator_api import page_sql

        class Shared(Backend):
            def purchasing_lifecycle_report(self, who, po_number=None):
                r = report()   # the Portal order and BC's order share the number PO100380
                pos = [{"handle": PORTAL, "po_number": "PO5447", "portal_po_number": "PO100380",
                        "supplier_po_number": "PO5447", "supplier": "Ningbo Packaging",
                        "status": "open", "source_systems": "filemaker,portal"},
                       {"handle": BC, "po_number": "PO100380", "supplier": "Compagnie Parento",
                        "status": "draft", "source_systems": "bc", "pilot": False}]
                return pl.build_purchasing_loop(purchase_orders=pos, as_of=r.as_of)

        rows = {'PurchaseOrder:portal.app_purchase_order:{"id":"c1"}': PORTAL}

        def resolve(backend, who, kind, record):
            self.assertEqual(kind, "purchase_order")
            if record not in rows:
                raise page_sql.NotFound(kind)
            return rows[record]
        client = _signed_in_client(Shared())
        with mock.patch.object(page_sql, "resolve", resolve):
            both = client.get("/api/po/lifecycle", params={"po": "PO100380"}).json()["items"]
            own = client.get("/api/po/lifecycle", params={
                "po": "PO100380", "record": next(iter(rows))}).json()["items"]
            none = client.get("/api/po/lifecycle", params={
                "po": "PO100380", "record": "PurchaseOrderLine:x:1"}).json()["items"]
        self.assertEqual(len(both), 2)   # a bare number is both suppliers' orders
        self.assertEqual([(p["po_handle"], p["supplier"]) for p in own],
                         [(PORTAL, "Ningbo Packaging")])
        self.assertEqual(none, [])

    def test_two_partial_shipments_are_two_steps_each_with_its_own_facts(self):
        """Reviewer #78 (12-05): every shipped mention was one step dated at the first and
        carrying the last one's carrier, tracking and BOL. One step per shipment (tracking,
        else BOL, else carrier and day); a mention naming both of one shipment's ids joins it;
        receipts counted in words ("1 receipt posted", never "receipt(s)")."""
        class Split(Backend):
            def purchasing_lifecycle_report(self, who, po_number=None):
                pos = [{"handle": PORTAL, "po_number": "PO100873", "supplier_po_number": "PO5950",
                        "supplier": "Harbor Cartons", "order_date": "2026-11-20",
                        "status": "open", "source_systems": "filemaker,portal"}]
                events = [
                    _ev(PORTAL, "shipped", "2026-11-25", "first half shipped, tracking 1Z11",
                        date_="2026-11-25", tracking="1Z11", carrier="UPS"),
                    _ev(PORTAL, "shipped", "2026-11-26", "BOL 4411 for 1Z11", n=2,
                        date_="2026-11-25", tracking="1Z11", bol="4411"),
                    _ev(PORTAL, "shipped", "2026-12-01", "balance shipped, tracking 1Z22", n=3,
                        date_="2026-12-01", tracking="1Z22", carrier="FedEx"),
                ]
                return pl.build_purchasing_loop(purchase_orders=pos, events=events,
                                                as_of=TODAY, events_status="ok")
        client = _signed_in_client(Split())
        (po,) = client.get("/api/po/lifecycle", params={"po": "5950"}).json()["items"]
        shipped = [s for s in po["steps"] if s["step"] == "shipped"]
        self.assertEqual([(s["date"], s["detail"]) for s in shipped], [
            ("2026-11-25", "Shipped: carrier UPS, tracking 1Z11, BOL 4411"),
            ("2026-12-01", "Shipped: carrier FedEx, tracking 1Z22")])
        self.assertEqual([len(s["citations"]) for s in shipped], [2, 1])
        self.assertNotIn("(s)", json.dumps(po))

    def test_the_review_list_prepares_only_what_the_reader_sees_now_and_writes_nothing(self):
        backend = Backend()
        client = _signed_in_client(backend)
        mine = client.get("/api/po/mine", params={"scope": "all"}).json()
        writes = {u["kind"]: u for u in mine["updates"] if u["kind"] != "flag"}
        portal = writes["portal_po_update"]
        self.assertEqual((portal["system"], portal["operation"]), ("portal", "purchase-order.update"))
        # never expectedDate: it is a requested-by tier of PO lateness, so the supplier's date
        # there would hide the supplier's own slip
        self.assertEqual(portal["change"], {"trackingNumber": "1Z99",
                                            "shippedAt": "2026-12-01T12:00:00.000Z"})
        # BC: a comment line (the requested receipt date is the lateness reference: never
        # overwritten), the supplier's date said with what it means
        self.assertEqual(writes["bc_po_comment"]["change"],
                         {"description": "Supplier ref 652107; Supplier date: ships 2026-11-30"})
        flags = sorted(u["flag"] for u in mine["updates"] if u["kind"] == "flag")
        self.assertEqual(flags, ["delivered_no_receipt", "invoice_no_ap"])
        self.assertEqual(mine["counts"], {"past_eta": 1, "awaiting_ack": 1,
                                          "delivered_no_receipt": 1, "invoice_no_receipt": 1})
        self.assertEqual([p["po_number"] for p in mine["groups"]["past_eta"]], ["PO100819"])
        self.assertEqual([p["po_number"] for p in mine["groups"]["awaiting_ack"]], ["PO10009714"])
        flag_key = next(u["key"] for u in mine["updates"] if u["kind"] == "flag")
        got = client.post("/api/po/updates/prepare", json={"keys": [
            portal["key"], flag_key, "forged-key"]}).json()["results"]
        self.assertEqual(got[0], {"key": portal["key"], "prepared_id": "pw-1", "error": None})
        self.assertIsNone(got[1]["prepared_id"])                 # a flag is never prepared
        self.assertIsNone(got[2]["prepared_id"])                 # nor anything not listed now
        (proposal, origin, cites), = backend.prepared
        self.assertEqual((proposal["tool"], origin), ("plx.prepare_write", "po_lifecycle"))
        self.assertEqual(proposal["arguments"]["target"], {"id": "cmw-5950"})
        self.assertTrue(cites and all(c.startswith("graph-mail://") for c in cites))

    def test_mine_is_the_mail_in_the_readers_own_mailbox(self):
        who = SimpleNamespace(session=SimpleNamespace(principals=("box-ross", "group:buyers",
                                                                  "staff:purchasing")))
        out = pr.my_pos(report(), who, "mine")
        listed = {p["po_number"] for g in out.model_dump()["groups"].values() for p in g}
        self.assertEqual(listed, {"PO100873"})
        self.assertTrue(all(u.po_number == "PO100873" for u in out.updates))

        # Production Entra sessions carry employee:<oid> principals + identities
        who_entra = SimpleNamespace(session=SimpleNamespace(
            principals=("employee:box-ross", "group:buyers", "staff:purchasing"),
            identities=("box-ross", "buyer@example.com"),
        ))
        out_entra = pr.my_pos(report(), who_entra, "mine")
        listed_entra = {p["po_number"] for g in out_entra.model_dump()["groups"].values() for p in g}
        self.assertEqual(listed_entra, {"PO100873"})


if __name__ == "__main__":
    unittest.main()


class Shipments(unittest.TestCase):
    """``operating.po_shipments.shipments`` directly: a mention naming no tracking and no BOL
    is never a shipment of its own (PO4344 showed a phantom second shipment on 9 Jul, 12-05)."""

    @staticmethod
    def mention(day, tracking="", bol="", carrier="", n=1):
        from datetime import datetime
        return SimpleNamespace(day=date.fromisoformat(day), said=datetime.fromisoformat(f"{day}T12:00:{n:02d}"),
                               tracking=tracking, bol=bol, carrier=carrier)

    def test_one_identified_and_one_bare_is_one_shipment_from_the_earliest_mention(self):
        from operating.po_shipments import shipments
        bare = self.mention("2025-07-09")
        known = self.mention("2025-07-16", tracking="2103677", bol="208164", carrier="HIGHLIGHT")
        (only,) = shipments([known, bare])
        self.assertTrue(only.identified)
        self.assertEqual(only.mentions, [bare, known])   # its first mention is the earliest

    def test_two_identified_are_two_and_a_bare_mention_beside_them_is_not_identified(self):
        from operating.po_shipments import shipments
        a = self.mention("2025-07-10", tracking="1Z11")
        a2 = self.mention("2025-07-11", tracking="1Z11", bol="4411", n=2)
        b = self.mention("2025-07-20", bol="9999")
        bare = self.mention("2025-07-15", carrier="UPS")
        got = shipments([a, b, bare, a2])
        self.assertEqual([(g.identified, len(g.mentions)) for g in got],
                         [(True, 2), (True, 1), (False, 1)])
        self.assertEqual(got[0].mentions, [a, a2])

    def test_no_identified_shipment_makes_the_bare_mentions_one(self):
        from operating.po_shipments import shipments
        got = shipments([self.mention("2025-07-09"), self.mention("2025-07-12", carrier="UPS")])
        self.assertEqual([(g.identified, len(g.mentions)) for g in got], [(True, 2)])


class NoSupplierDateInTheRequestedByField(unittest.TestCase):
    """No prepared Portal change carries ``expectedDate``, whatever the mail's date means or
    whatever dates the record holds; the supplier's date is said with its meaning, and a date
    whose meaning the mail does not state is never taken as an arrival."""

    def test_no_portal_change_writes_expected_date(self):
        for means in ("ship", "ready", "arrive", "", "unexpected"):
            for requested in (None, "2026-12-20"):
                with self.subTest(means=means, requested=requested):
                    pos = [{"handle": PORTAL, "po_number": "PO1", "supplier": "S",
                            "order_date": "2026-11-20", "status": "open",
                            "requested_date": requested, "source_systems": "portal"},
                           {"handle": BC, "po_number": "PO2", "supplier": "S",
                            "order_date": "2026-11-20", "status": "open",
                            "requested_date": requested, "source_systems": "bc",
                            "pilot": False}]
                    events = [_ev(h, "eta", "2026-11-23", "date Dec 9", date_="2026-12-09",
                                  eta_means=means) for h in (PORTAL, BC)]
                    rep = pl.build_purchasing_loop(purchase_orders=pos, events=events,
                                                   as_of=TODAY, events_status="ok")
                    updates = [u for i in rep.items for u in i.updates]
                    portal = [u for u in updates if u.kind == "portal_po_update"]
                    for u in portal:
                        self.assertNotIn("expectedDate", u.proposal["arguments"]["change"])
                    self.assertEqual(portal, [])     # an ETA alone gives the Portal nothing
                    bc, = [u for u in updates if u.kind == "bc_po_comment"]
                    want = {"ship": "ships 2026-12-09", "ready": "ready for pickup 2026-12-09",
                            "arrive": "arrives 2026-12-09"}.get(
                                means, "2026-12-09 (ship or arrival not stated)")
                    self.assertEqual(bc.proposal["arguments"]["change"]["description"],
                                     f"Supplier date: {want}")
                    for item in rep.items:
                        eta, = [st for st in item.lifecycle if st.step == "eta"]
                        self.assertIn(want, eta.detail)
                        self.assertEqual("arrives" in eta.detail, means == "arrive")
