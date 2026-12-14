"""Proactive suggestions at their output contract: the ETA answer fails closed, a draft is
worded from cited values only (never a message's text, never an uncleared sender), every
finding is either a card or counted, and nothing is ever sent."""

from __future__ import annotations

from operating.copy_gate import say_date
import json
import unittest

from operating import proactive_suggestions as ps

PO = "PurchaseOrder:t:1"
H = "bc://t/purchaseOrders/1@v"
MAIL = "graph-mail://box/messages/m1"
SECRET = "Internal: margin is thin, push them hard"   # a message's own words


def item(rank, event_type="po_late", oid=PO, days=10, **extra):
    return {"rank": rank, "id": f"g{rank}", "event_type": event_type, "object_id": oid,
            "object_type": oid.split(":")[0], "summary": extra.pop(
                "summary", "An open purchase order needed by 2026-07-14 has no supplier "
                           "confirmation"),
            "citations": [H], "facts": {
                "days": days,
                # the due date the engine judged it on, carried as a cited fact
                # (proactive_engine_purchasing._due_event through the briefing)
                "due_date": {"value": "2026-07-14", "basis": "requested", "citation": H},
                **extra.pop("facts", {})},
            "next_action": {"text": "Ask the supplier.", "rule": "late_ask_supplier"},
            **extra}


def trail(eta=None, steps=(), contact=None, hidden=0, may_hide=False):
    src = {"handle": MAIL, "label": "Email", "system": "Email", "open_url": "/s"}
    return {"kind": "purchase_order", "trails": [{
        "subject": {"object_id": PO}, "state": "late", "days_late": 12,
        "verdict": "Late: needed by 2026-07-14.", "eta": eta, "steps": list(steps),
        "next_action": {"text": "Ask the vendor.", "rule": "no_confirmation",
                        "contact": contact, "contact_source": src if contact else None},
        "hidden_steps": hidden, "may_hide_more": may_hide, "not_found": []}]}


def message(sender, at="2026-10-01T09:00:00Z"):
    return {"kind": "follow_up", "at": at, "title": SECRET, "detail": SECRET,
            "sender": sender,
            "source": {"handle": MAIL, "label": "Email", "system": "Email", "open_url": "/s"}}


def card(items, **kw):
    return ps.build(items, labels={PO: "PO100"}, **{"trails": {}, "late_drafts": {}, **kw})


class EtaAnswer(unittest.TestCase):
    def test_states_map_and_unknown_fails_closed(self):
        src = {"handle": MAIL, "label": "Email", "system": "Email", "open_url": "/s"}
        cases = {
            ("confirmed", True): ("yes", "2026-11-20", True),
            ("confirmed", False): ("unknown", None, False),   # its record is missing
            ("no_confirmation_found", True): ("no", None, True),
            ("lead_only", True): ("possibly", None, True),
            ("promises_disagree", True): ("conflicting", None, True),
            ("withheld", False): ("hidden", None, False),
            ("not_determined", False): ("unknown", None, False),
            ("something_new", True): ("unknown", None, True),
        }
        for (state, has_source), want in cases.items():
            eta = {"state": state, "text": "Yes: the vendor confirmed 2026-11-20.",
                   "source": src if has_source else None}
            got = ps.eta_answer(trail(eta)["trails"][0])
            self.assertEqual((got["answer"], got["when"], got["in_mail"]), want, state)
        self.assertEqual(ps.eta_answer(None)["answer"], "unknown")


class Drafts(unittest.TestCase):
    def test_vendor_draft_uses_cited_facts_and_only_a_cleared_contact(self):
        draft = {"facts": [
            {"fact": "supplier", "value": "Acme Oils", "citation": H},
            {"fact": "order_number", "value": "PO100", "citation": H},
            {"fact": "line_item", "value": "Rose oil", "line_id": "L1", "citation": H + "#1"},
            {"fact": "ordered_quantity", "value": "5", "unit": "kg", "line_id": "L1",
             "citation": H + "#1"},
            {"fact": "received_quantity", "value": "0", "unit": "kg", "line_id": "L1",
             "citation": H + "#1"}]}
        eta = {"state": "no_confirmation", "text": "No.", "source": None}
        cleared = card([item(1)], trails={PO: trail(eta, [message("v@acme.example")],
                                                     contact="v@acme.example")},
                       late_drafts={PO: draft})["suggestions"][0]
        d = cleared["draft"]
        self.assertEqual((d["sent"], d["status"], d["audience"]),
                         (False, "draft_not_sent", "vendor"))
        self.assertEqual(d["to"]["address"], "v@acme.example")
        self.assertIn("Rose oil: ordered 5 kg, received 0 kg", d["body"])
        self.assertIn(f"{say_date('2026-07-14')}", d["body"])          # the need date of the finding
        # the body stays within the staff's p75 length; the last message is cited beside it
        self.assertTrue(d["copy_check"]["ok"], d["copy_check"])
        self.assertIn("We have no delivery confirmation from you on file.", d["body"])
        self.assertEqual(cleared["eta"]["answer"], "no")
        self.assertNotIn(SECRET, json.dumps(cleared))  # a message's words never appear
        self.assertTrue(all(f["citation"] for f in d["facts"]))
        # the same message with its sender not cleared (excluded or undecided): the draft
        # neither addresses nor mentions it
        hidden = card([item(1)], trails={PO: trail(eta, [message(None)], contact=None)},
                      late_drafts={PO: draft})["suggestions"][0]
        self.assertIsNone(hidden["draft"]["to"]["address"])
        self.assertNotIn("message of", hidden["draft"]["body"])
        self.assertNotIn(SECRET, json.dumps(hidden))
        self.assertIn("No supplier contact address on record.", hidden["missing"])

    def test_the_due_date_number_and_confirmation_are_the_shared_ones(self):
        """The draft's due date and its basis are the one PO reader's (the trail's
        ``due``), never the earliest line date; its number is the one the supplier knows;
        a confirmation found only as a lead is "found, unverified", never "none on file"."""
        src = {"handle": H + "#due", "label": "PO", "system": "BC", "open_url": "/o"}
        po = trail({"state": "lead_only", "text": "Confirmation found, unverified: ...",
                    "source": {"handle": MAIL, "label": "Email", "system": "Email",
                               "open_url": "/s"}})
        po["trails"][0]["due"] = {"date": "2026-08-01", "basis": "vendor_eta", "source": src}
        po["trails"][0]["vendor_number"] = {"value": "4820", "source": {**src,
                                                                        "handle": H + "#fm"}}
        draft = {"facts": [   # a line's own (default) date: never the order's due date
            {"fact": "ordered_quantity", "value": "5", "unit": "kg", "line_id": "L1",
             "citation": H + "#1"},
            {"fact": "received_quantity", "value": "0", "unit": "kg", "line_id": "L1",
             "citation": H + "#1"},
            {"fact": "expected_receipt", "value": "2026-07-14", "line_id": "L1",
             "citation": H + "#1"}]}
        out = card([item(1, summary="An open purchase order")], trails={PO: po},
                   late_drafts={PO: draft})["suggestions"][0]
        body = out["draft"]["body"]
        self.assertIn(f"Our purchase order 4820 was due by {say_date('2026-08-01')}, your confirmed date",
                      body)
        self.assertNotIn("was needed by 2026-07-14", body)
        self.assertNotIn("confirmation from you on file", body)
        self.assertIn("confirmation found, unverified", out["headline"])
        facts = {f["fact"]: f for f in out["draft"]["facts"]}
        self.assertEqual((facts["need_date"]["value"], facts["need_date"]["citation"]),
                         ("2026-08-01", H + "#due"))
        self.assertEqual(facts["order_number"]["citation"], H + "#fm")
        # no trail due, no draft due and a finding carrying none: no due date at all,
        # never the line's date
        bare = item(1, summary="An open purchase order")
        bare["facts"].pop("due_date")
        out = card([bare], late_drafts={PO: draft})["suggestions"][0]
        self.assertIn("Our purchase order PO100 is open.", out["draft"]["body"])

    def test_unknown_eta_never_claims_there_is_no_confirmation(self):
        out = card([item(1)])["suggestions"][0]
        self.assertEqual(out["eta"]["answer"], "unknown")
        self.assertNotIn("confirmation from you", out["draft"]["body"])
        self.assertEqual(out["confidence"]["level"], "low")   # no trail was read

    def test_confirmed_date_passed_is_the_subject(self):
        eta = {"state": "confirmed", "text": "Yes: the vendor confirmed 2026-09-01.",
               "source": {"handle": MAIL, "label": "Email", "system": "Email",
                          "open_url": "/s"}, "promise": {"promised_date": "2026-09-01"}}
        out = card([item(1)], trails={PO: trail(eta)})["suggestions"][0]
        self.assertEqual((out["eta"]["answer"], out["eta"]["when"], out["eta"]["in_mail"]),
                         ("yes", "2026-09-01", True))
        self.assertIn("confirmed delivery date has passed", out["draft"]["subject"])
        self.assertIn(f"{say_date('2026-09-01')}", out["draft"]["body"])
        self.assertEqual(out["confidence"]["level"], "high")

    def test_customer_update_names_no_supplier_or_price(self):
        so = "SalesOrder:t:9"
        risk = item(1, "customer_order_at_risk", oid=so, days=59,
                    summary="59 days at risk from 1 late purchase order",
                    why="... against the required date 2026-09-04.",
                    links={"pos": [PO], "required": "2026-09-04"})
        impact = item(2, "customer_order_at_risk", days=59, summary="affects 1 sales order",
                      links={"orders": [so]},
                      facts={"amount": {"value": "50000.00", "currency": "CAD",
                                        "basis": "total_cost"}, "orders_affected": 1})
        out = ps.build([risk, impact], labels={PO: "PO100", so: "SO-77"}, trails={},
                       late_drafts={PO: {"facts": [
                           {"fact": "supplier", "value": "Acme Oils", "citation": H}]}})
        cards = {c["kind"]: c for c in out["suggestions"]}
        cust = cards["customer_update"]
        self.assertIn(f"{say_date('2026-09-04')}", cust["draft"]["body"])
        self.assertEqual(cust["draft"]["audience"], "customer")
        for leak in ("Acme", "PO100", "50000", "CAD"):
            self.assertNotIn(leak, cust["draft"]["body"] + cust["draft"]["subject"])
        po = cards["vendor_chase"]
        self.assertEqual([o["object_id"] for o in po["impact"]["orders"]], [so])
        self.assertIn("holds up 1 customer order (worst 59 days at risk)", po["headline"])
        self.assertEqual(po["impact"]["amount"]["value"], "50000.00")


class Ranking(unittest.TestCase):
    def test_customer_impact_then_late_then_due_then_undated_whatever_the_money(self):
        items = [item(1, "po_undated", oid="PurchaseOrder:t:u", days=None,
                      facts={"amount": {"value": "900000", "currency": "CAD",
                                        "basis": "total_cost"}}),
                 item(2, "po_due", oid="PurchaseOrder:t:d", days=None),
                 item(3, "po_late", oid="PurchaseOrder:t:l"),
                 item(4, "customer_order_at_risk", oid="SalesOrder:t:s", days=3),
                 item(5, "po_late", oid="PurchaseOrder:t:x", acknowledged=True)]
        out = ps.build(items, labels={}, trails={}, late_drafts={})
        self.assertEqual([c["subject"]["object_id"].rsplit(":", 1)[1]
                          for c in out["suggestions"]], ["s", "l", "d", "u", "x"])
        customer = out["suggestions"][0]["draft"]["body"]
        self.assertNotIn("waiting", customer)   # nothing is said that no record states

    def test_the_need_date_is_the_findings_cited_fact_never_its_summarys_words(self):
        # 12-11: the summary says the day without its year ("Tue 14 Jul"); reading the date
        # from its words never matched, and drafts silently lost the need date
        draft = {"facts": [{"fact": "order_number", "value": "PO100", "citation": H}]}
        with_fact = card([item(1, summary="An open purchase order needed by Tue 14 Jul has "
                                          "no supplier confirmation")],
                         late_drafts={PO: draft})["suggestions"][0]["draft"]
        self.assertIn(say_date("2026-07-14"), with_fact["body"])
        self.assertIn({"fact": "need_date", "value": "2026-07-14", "citation": H},
                      [{k: f.get(k) for k in ("fact", "value", "citation")}
                       for f in with_fact["facts"]])
        # no due-date fact: the words state none, so no date is read (never guessed)
        without = item(1, summary="An open purchase order needed by 2026-07-14 has no "
                                  "supplier confirmation")
        without["facts"].pop("due_date")
        body = card([without], late_drafts={PO: draft})["suggestions"][0]["draft"]["body"]
        self.assertNotIn(say_date("2026-07-14"), body)
        self.assertIn("Our purchase order PO100 is open", body)

    def test_lines_naming_no_item_are_listed_by_quantity(self):
        draft = {"facts": [{"fact": "ordered_quantity", "value": "5", "unit": "KG",
                            "line_id": "L1", "citation": H + "#1"},
                           {"fact": "received_quantity", "value": "0", "unit": "KG",
                            "line_id": "L1", "citation": H + "#1"}]}
        out = card([item(1)], late_drafts={PO: draft})["suggestions"][0]
        self.assertIn("- Line 1: ordered 5 KG, received 0 KG", out["draft"]["body"])
        self.assertEqual({f["fact"] for f in out["draft"]["facts"]},
                         {"ordered_quantity", "received_quantity", "need_date"})
        self.assertTrue(any("name no item" in m for m in out["drafting_notes"]) and not any("name no item" in m for m in out["missing"]))


class Cardinality(unittest.TestCase):
    def test_every_finding_is_a_card_or_counted_once_in_rank_order(self):
        for n in (1, 10, 60):
            items = []
            for i in range(n):
                oid = f"PurchaseOrder:t:{i}"
                items.append(item(2 * i + 1, oid=oid, days=n - i))
                items.append(item(2 * i + 2, "vendor_no_reply", oid=oid))   # merged
                items.append(item(1000 + i, "lot_on_hold", oid=f"Lot:t:{i}"))
            items.append(item(5000, "po_late", oid="PurchaseOrder:t:0", acknowledged=True))
            out = ps.build(items, labels={}, trails={}, late_drafts={}, top=n)
            self.assertEqual(out["total"], n)
            self.assertEqual(out["collapsed"], {"lot_on_hold": n})
            ids = [c["subject"]["object_id"] for c in out["suggestions"]]
            self.assertEqual(len(ids), len(set(ids)))
            self.assertEqual(ids, [f"PurchaseOrder:t:{i}" for i in range(n)])
            self.assertEqual(out["suggestions"][0]["event_types"],
                             ["po_late", "vendor_no_reply"])
            self.assertTrue(all(c["draft"]["sent"] is False for c in out["suggestions"]))
        capped = ps.build(items, labels={}, trails={}, late_drafts={}, top=12)
        self.assertEqual((len(capped["suggestions"]), capped["more"]), (12, 48))


class AccuracyAndRanking(unittest.TestCase):
    def test_top_level_days_and_supplier_contact_fallback_and_ranking(self):
        # SQL-backed BriefingItem carries top-level days (no facts.days)
        sql_item = {
            "rank": 1, "id": "alert:po_late:h1:", "event_type": "po_late",
            "object_id": "PurchaseOrder:t:106001", "object_type": "PurchaseOrder",
            "summary": "PO 106001 is overdue", "days": 154, "citations": [H],
            "next_action": {"text": "Ask the supplier.", "rule": "po_late"},
        }
        empty_item = {
            "rank": 1, "id": "alert:po_late:h2:", "event_type": "po_late",
            "object_id": "PurchaseOrder:t:999", "object_type": "PurchaseOrder",
            "summary": "PO 999 is overdue", "days": 200, "citations": [H],
            "next_action": {"text": "Ask the supplier.", "rule": "po_late"},
        }
        eta = {"state": "no_confirmation", "text": "No.", "source": None}
        po_trail = trail(eta)
        po_trail["trails"][0]["subject"] = {"object_id": "PurchaseOrder:t:106001"}
        po_trail["trails"][0]["days_late"] = 154
        out = ps.build(
            [empty_item, sql_item],
            labels={"PurchaseOrder:t:106001": "PO 106001", "PurchaseOrder:t:999": "PO 999"},
            trails={"PurchaseOrder:t:106001": po_trail},
            late_drafts={},
            supplier_contacts={
                "PurchaseOrder:t:106001": {
                    "name": "Croda", "address": "orders@croda.example",
                    "basis": "Supplier email address on record.",
                }
            },
        )
        # High-confidence addressed card ranks #1 ahead of unchecked+unaddressed empty draft
        self.assertEqual(out["suggestions"][0]["subject"]["object_id"], "PurchaseOrder:t:106001")
        self.assertIn("PO 106001 is 154 days late", out["suggestions"][0]["headline"])
        self.assertNotIn("vendor", out["suggestions"][0]["headline"].lower())
        self.assertEqual(out["suggestions"][0]["draft"]["to"]["address"], "orders@croda.example")
        # Fallback headline without days uses "supplier", never "vendor"
        no_days = ps.build(
            [{"rank": 1, "id": "a3", "event_type": "po_late", "object_id": PO,
              "object_type": "PurchaseOrder", "summary": "Overdue", "citations": [H],
              "next_action": {"text": "Ask.", "rule": "po_late"}}],
            labels={PO: "PO100"}, trails={}, late_drafts={},
        )["suggestions"][0]
        self.assertIn("supplier's attention", no_days["headline"])
        self.assertNotIn("vendor", no_days["headline"].lower())

    def test_excludes_test_pos_prioritizes_recent_contactable_and_uses_clean_copy(self):
        test_po = {
            "rank": 1, "id": "a-test", "event_type": "po_late",
            "object_id": "PurchaseOrder:bc.prod:INVOICETEST", "object_type": "PurchaseOrder",
            "summary": "PO INVOICETEST is overdue", "days": 5, "citations": [H],
            "next_action": {"text": "Ask.", "rule": "po_late"},
        }
        old_orphan = {
            "rank": 2, "id": "a-old", "event_type": "po_late",
            "object_id": "PurchaseOrder:t:106001", "object_type": "PurchaseOrder",
            "summary": "PO 106001 is overdue", "days": 150, "citations": [H],
            "next_action": {"text": "Ask.", "rule": "po_late"},
        }
        recent_contactable = {
            "rank": 3, "id": "a-recent", "event_type": "po_late",
            "object_id": "PurchaseOrder:t:200010", "object_type": "PurchaseOrder",
            "summary": "PO 200010 is overdue", "days": 8, "citations": [H],
            "next_action": {"text": "Ask.", "rule": "po_late"},
        }
        out = ps.build(
            [test_po, old_orphan, recent_contactable],
            labels={
                "PurchaseOrder:bc.prod:INVOICETEST": "PO INVOICETEST",
                "PurchaseOrder:t:106001": "PO 106001",
                "PurchaseOrder:t:200010": "PO 200010",
            },
            trails={},
            late_drafts={},
            supplier_contacts={
                "PurchaseOrder:t:200010": {
                    "name": "Nordic Oils", "address": "orders@nordic.example",
                    "basis": "Supplier email address on record.",
                }
            },
        )
        self.assertEqual(out["collapsed"].get("test_po"), 1)
        ids = [c["subject"]["object_id"] for c in out["suggestions"]]
        self.assertEqual(ids, ["PurchaseOrder:t:200010", "PurchaseOrder:t:106001"])
        # Clean operator wording when trail has not been checked yet
        eta_text = out["suggestions"][0]["eta"]["text"]
        conf_why = out["suggestions"][0]["confidence"]["why"]
        self.assertNotIn("not read in time", eta_text.lower())
        self.assertIn("awaiting email trail check", eta_text.lower())
        self.assertIn("based on erp due date", conf_why.lower())


if __name__ == "__main__":
    unittest.main()
