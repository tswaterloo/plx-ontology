"""Unit tests for ``operating.governed_truth`` and its wiring across alerts, record checks,
and proactive suggestions.

Covers:
  1. Unified governed SQL & row predicates (late PO, open/late sales order, overdue AR/AP
     invoice, PO received, waiting-on-someone mail) delegating to ``operating.measures``.
  2. Canonical cross-system record identity: two distinct POs sharing a bare PO number across
     BC and Portal never collapse into one identity or link.
  3. Strict recommendations gate (``has_fact_source_and_next_step`` & ``filter_recommendations``)
     plus ``proactive_suggestions.build`` hiding incomplete cards.
  4. ``assist_record_checks.po_findings`` skipping pilot POs, suppressing stale/progressed
     ``po_chase`` checks, and carrying canonical cross-system identity & ``canonical_href``.
  5. ``operating.pg.alerts.RULES`` carrying governed pilot/live/quote guards.

Evidence: isolated-fixture.
"""
from __future__ import annotations

from datetime import date
import unittest

from operating import assist_record_checks as rc
from operating import governed_truth as gt
from operating import measures as measures_mod
from operating import proactive_suggestions as ps
from operating import purchasing_loop as pl
from operating.pg import alerts as alerts_mod

TODAY = date(2026, 12, 3)


class GovernedPredicatesTests(unittest.TestCase):
    def test_sql_predicates_delegate_to_governed_measures_with_optional_alias(self) -> None:
        self.assertEqual(gt.late_po_where(), measures_mod.where_sql("late_purchase_orders"))
        self.assertEqual(gt.open_order_where(), measures_mod.where_sql("open_orders"))
        self.assertEqual(gt.late_order_where(), measures_mod.where_sql("late_orders"))
        self.assertEqual(gt.overdue_receivable_where(), measures_mod.where_sql("receivables_overdue_net"))
        # one overdue-receivables definition: no second measure of it
        self.assertNotIn("receivables_overdue_gross", measures_mod.measures())
        self.assertEqual(gt.overdue_payable_where(), measures_mod.where_sql("payables_overdue"))

        aliased_po = gt.late_po_where("p")
        self.assertIn("p.verdict", aliased_po)
        # a BC pilot order is left out of late (late_purchase_orders' bc_pilot is off by
        # default, as in every measure): the aliased predicate carries the measure's own guard
        self.assertIn(f"({measures_mod.record_class_sql('p')} = 'pilot') IS NOT TRUE", aliased_po)
        self.assertNotIn("to_jsonb", aliased_po)
        self.assertEqual(aliased_po, measures_mod.where_sql("late_purchase_orders")
                         .replace("verdict", "p.verdict")
                         .replace("purchase_orders.record_class", "p.record_class"))

        aliased_so = gt.open_order_where("o")
        self.assertIn("o.status", aliased_so)
        self.assertIn("to_jsonb(o)", aliased_so)
        self.assertIn("o.order_type", aliased_so)
        self.assertIn("o.source_systems", aliased_so)

        with self.assertRaises(KeyError):
            gt.governed_where("not_a_real_measure")
        with self.assertRaises(ValueError):
            gt.late_po_where("p; DROP TABLE x")

    def test_row_predicates_for_po_order_invoice_and_mail(self) -> None:
        # PO received vs late
        self.assertTrue(gt.is_po_received({"status": "closed"}))
        self.assertTrue(gt.is_po_received({"verdict": "received"}))
        self.assertTrue(gt.is_po_received({"verdict_reason": "delivered_no_receipt"}))
        self.assertTrue(gt.is_po_received({"ordered_quantity": 100, "received_quantity": 100}))
        self.assertFalse(gt.is_po_received({"status": "open", "ordered_quantity": 100, "received_quantity": 40}))

        self.assertTrue(gt.is_po_governed_late({"status": "open", "verdict": "late", "pilot": False}))
        # a pilot order is left out by default, as every measure leaves it out
        self.assertFalse(gt.is_po_governed_late({"status": "open", "verdict": "late", "pilot": True}))
        self.assertFalse(gt.is_po_governed_late({"status": "closed", "verdict": "late", "pilot": False}))
        self.assertFalse(gt.is_po_governed_late({"status": "open", "verdict": "on_track", "pilot": False}))

        # Open & late sales order
        live_so = {
            "status": "open",
            "order_type": "order",
            "of_record": "portal",
            "open_state": "live",
            "source_systems": "portal",
            "days_late": 4,
        }
        self.assertTrue(gt.is_order_governed_open(live_so))
        self.assertTrue(gt.is_order_governed_late(live_so))
        self.assertFalse(gt.is_order_governed_open({**live_so, "order_type": "quote"}))
        self.assertFalse(gt.is_order_governed_open({**live_so, "open_state": "stale"}))
        self.assertFalse(gt.is_order_governed_open({**live_so, "open_state": "copy_of_record"}))
        self.assertFalse(gt.is_order_governed_open({**live_so, "source_systems": "filemaker"}))
        # open_orders leaves test orders out (its test_records parameter: record_class =
        # 'test'), so does the mirror; a table built before record_class reads is_test
        self.assertFalse(gt.is_order_governed_open({**live_so, "is_test": True}))
        self.assertFalse(gt.is_order_governed_late({**live_so, "is_test": "true"}))
        self.assertTrue(gt.is_order_governed_open({**live_so, "is_test": False}))
        self.assertFalse(gt.is_order_governed_open({**live_so, "record_class": "test"}))
        # a pilot record is left out by default, an unknown one is counted (and flagged)
        self.assertFalse(gt.is_order_governed_open({**live_so, "record_class": "pilot", "pilot": True}))
        self.assertTrue(gt.is_order_governed_open({**live_so, "record_class": "unknown"}))
        self.assertFalse(gt.is_order_governed_late({**live_so, "days_late": 0}))

        # Overdue invoice (AR and AP): an invoice only, a credit is never overdue debt
        self.assertFalse(gt.is_invoice_governed_overdue({"days_overdue": 12, "document_type": "credit_note"}))
        self.assertTrue(gt.is_invoice_governed_overdue({"days_overdue": 12, "document_type": "invoice"}))
        self.assertTrue(
            gt.is_invoice_governed_overdue({"days_overdue": 12, "document_type": "invoice"}, payable=True)
        )
        self.assertFalse(gt.is_invoice_governed_overdue({"days_overdue": 0, "document_type": "invoice"}))

        # Waiting on someone mail
        good_mail = {
            "sender": "buyer@customer.example",
            "subject": "Updated delivery date",
            "owner_role": "to",
            "owner_replied_at": None,
            "is_bulk": False,
        }
        self.assertTrue(gt.is_waiting_on_someone_mail(good_mail, owner_emails={"me@company.example"}))
        self.assertFalse(gt.is_waiting_on_someone_mail({**good_mail, "owner_replied_at": "2026-12-03T10:00:00Z"}))
        self.assertFalse(gt.is_waiting_on_someone_mail({**good_mail, "owner_role": "cc"}))
        self.assertFalse(gt.is_waiting_on_someone_mail({**good_mail, "is_bulk": True}))
        self.assertFalse(gt.is_waiting_on_someone_mail({**good_mail, "sender": "noreply@vendor.example"}))
        self.assertFalse(
            gt.is_waiting_on_someone_mail({**good_mail, "sender": "me@company.example"}, owner_emails={"me@company.example"})
        )


class CrossSystemIdentityTests(unittest.TestCase):
    def test_same_bare_po_number_in_two_systems_never_collapses(self) -> None:
        bc_po = gt.canonical_record_identity(
            record_type="PurchaseOrder",
            number="PO100999",
            party="Alpha Containers Ltd.",
            source_system="bc",
            handle="bc://production/co-1/purchaseOrders/uuid-bc-1@v1",
        )
        portal_po = gt.canonical_record_identity(
            record_type="PurchaseOrder",
            number="PO100999",
            party="Beta Packaging Inc.",
            source_system="portal",
            handle="api://public.app_purchase_order/%7B%22id%22%3A%22cmw-999%22%7D@v1",
        )
        self.assertFalse(gt.same_record_identity(bc_po, portal_po))
        self.assertNotEqual(bc_po.identity_key, portal_po.identity_key)
        self.assertNotEqual(bc_po.canonical_url(), portal_po.canonical_url())
        self.assertIn("kind=purchase_order&h=", bc_po.canonical_url())
        self.assertIn("kind=purchase_order&h=", portal_po.canonical_url())
        self.assertIn("BC", bc_po.disambiguated_label())
        self.assertIn("Portal", portal_po.disambiguated_label())
        self.assertNotEqual(bc_po.disambiguated_label(), portal_po.disambiguated_label())

    def test_same_handle_matches_and_no_handle_checks_system_and_party(self) -> None:
        a = gt.canonical_record_identity(
            record_type="PurchaseOrder",
            number="PO100999",
            party="Alpha Containers",
            source_system="bc",
        )
        b = gt.canonical_record_identity(
            record_type="PurchaseOrder",
            number="PO100999",
            party="Alpha Containers",
            source_system="portal",
        )
        c = gt.canonical_record_identity(
            record_type="PurchaseOrder",
            number="PO100999",
            party="Alpha Containers",
            source_system="bc",
        )
        self.assertFalse(gt.same_record_identity(a, b))
        self.assertTrue(gt.same_record_identity(a, c))


class RecommendationGateTests(unittest.TestCase):
    def test_strict_gate_requires_fact_source_and_next_step(self) -> None:
        valid = {
            "summary": "PO 90001 is 6 days past supplier ETA with no receipt posted.",
            "handle": "api://public.app_purchase_order/%7B%22id%22%3A%22p1%22%7D@v1",
            "next_step": "Ask Harbor Cartons for revised ship date and tracking.",
        }
        self.assertTrue(gt.has_fact_source_and_next_step(valid))

        missing_fact = {
            "summary": "check it",
            "handle": valid["handle"],
            "next_step": valid["next_step"],
        }
        v_fact = gt.check_recommendation(missing_fact)
        self.assertFalse(v_fact.ok)
        self.assertEqual(v_fact.missing, ("fact",))

        missing_source = {
            "summary": valid["summary"],
            "href": "/home",
            "next_step": valid["next_step"],
        }
        v_src = gt.check_recommendation(missing_source)
        self.assertFalse(v_src.ok)
        self.assertEqual(v_src.missing, ("source",))

        missing_step = {
            "summary": valid["summary"],
            "handle": valid["handle"],
            "next_step": "nothing",
        }
        v_step = gt.check_recommendation(missing_step)
        self.assertFalse(v_step.ok)
        self.assertEqual(v_step.missing, ("next_step",))

        kept, hidden = gt.filter_recommendations([valid, missing_fact, missing_source, missing_step])
        self.assertEqual(len(kept), 1)
        self.assertEqual(hidden, 3)

    def test_proactive_suggestions_build_hides_incomplete_recommendations(self) -> None:
        from unittest import mock

        good_card = {
            "id": "s1",
            "kind": "vendor_chase",
            "tier": 1,
            "rank": 1,
            "acknowledged": False,
            "confidence": {"level": "high"},
            "subject": {"label": "PO90001", "kind": "PurchaseOrder", "object_id": "PurchaseOrder:1"},
            "reasoning": [{"text": "ETA passed 5 days ago with no receipt.", "source": {"handle": "api://public.app_purchase_order/1"}}],
            "action": {"kind": "draft_email", "text": "Send supplier ETA follow-up."},
        }
        incomplete_card = {
            "id": "s2",
            "kind": "vendor_chase",
            "tier": 1,
            "rank": 2,
            "acknowledged": False,
            "confidence": {"level": "low"},
            "subject": {"label": "Unknown", "kind": "Record", "object_id": ""},
            "reasoning": [],
            "action": {"kind": "review", "text": "nothing"},
        }
        items = [
            {"id": "a1", "event_type": "po_late", "object_id": "PurchaseOrder:1", "rank": 1},
            {"id": "a2", "event_type": "po_late", "object_id": "PurchaseOrder:2", "rank": 2},
        ]
        by_oid = {"PurchaseOrder:1": good_card, "PurchaseOrder:2": incomplete_card}
        with mock.patch.object(ps, "compose", side_effect=lambda g, **kw: by_oid[g[0]["object_id"]]):
            result = ps.build(items, labels={"PurchaseOrder:1": "PO90001", "PurchaseOrder:2": "PO90002"},
                              trails={}, late_drafts={})
        self.assertEqual([c["id"] for c in result["suggestions"]], ["s1"])
        self.assertEqual(result["collapsed"].get("incomplete_recommendation"), 1)


class RecordChecksAndAlertsWiringTests(unittest.TestCase):
    def test_po_findings_skips_pilot_pos_and_suppresses_stale_or_billed_po_chase(self) -> None:
        pilot_po = {
            "handle": "bc://production/co/purchaseOrders/p-pilot@v1",
            "po_number": "PO91001",
            "supplier": "Pilot Vendor",
            "order_date": "2026-10-01",
            "status": "open",
            "pilot": True,
            "source_systems": "bc",
        }
        unknown_po = {
            "handle": "api://sage.po/1@v1",
            "po_number": "PO91002",
            "supplier": "Legacy Vendor",
            "order_date": "2026-10-01",
            "status": "unknown",
            "source_systems": "sage",
        }
        billed_po = {
            "handle": "api://public.app_purchase_order/%7B%22id%22%3A%22p-billed%22%7D@v1",
            "po_number": "PO91003",
            "supplier": "Billed Vendor",
            "order_date": "2026-10-01",
            "status": "open",
            "source_systems": "portal",
        }
        open_chase_po = {
            "handle": "api://public.app_purchase_order/%7B%22id%22%3A%22p-open%22%7D@v1",
            "po_number": "PO91004",
            "supplier": "Open Vendor",
            "order_date": "2026-10-01",
            "status": "open",
            "source_systems": "portal",
        }
        events = [
            {
                "message_key": "mk-1", "n": 1, "po_handle": pilot_po["handle"], "kind": "eta",
                "event_date": "2026-11-10", "quote": "ships Nov 10", "cited_in": "message",
                "attachment": "", "attachment_handle": "", "confidence": "high",
                "said_at": "2026-11-01T10:00:00+00:00", "handle": "graph-mail://m/1",
                "mailbox": "m", "sender": "v@vendor.example", "subject": "PO",
            },
            {
                "message_key": "mk-2", "n": 1, "po_handle": unknown_po["handle"], "kind": "eta",
                "event_date": "2026-11-10", "quote": "ships Nov 10", "cited_in": "message",
                "attachment": "", "attachment_handle": "", "confidence": "high",
                "said_at": "2026-11-01T10:00:00+00:00", "handle": "graph-mail://m/2",
                "mailbox": "m", "sender": "v@vendor.example", "subject": "PO",
            },
            {
                "message_key": "mk-3", "n": 1, "po_handle": billed_po["handle"], "kind": "eta",
                "event_date": "2026-11-10", "quote": "ships Nov 10", "cited_in": "message",
                "attachment": "", "attachment_handle": "", "confidence": "high",
                "said_at": "2026-11-01T10:00:00+00:00", "handle": "graph-mail://m/3",
                "mailbox": "m", "sender": "v@vendor.example", "subject": "PO",
            },
            {
                "message_key": "mk-4", "n": 1, "po_handle": open_chase_po["handle"], "kind": "eta",
                "event_date": "2026-11-10", "quote": "ships Nov 10", "cited_in": "message",
                "attachment": "", "attachment_handle": "", "confidence": "high",
                "said_at": "2026-11-01T10:00:00+00:00", "handle": "graph-mail://m/4",
                "mailbox": "m", "sender": "v@vendor.example", "subject": "PO",
            },
        ]
        billed_inv = {
            "handle": "api://sage.ap/91003",
            "supplier": "Billed Vendor",
            "document_number": "INV-91003",
            "document_type": "invoice",
            "document_date": "2026-11-15",
            "po_number": "PO91003",
        }
        rep = pl.build_purchasing_loop(
            purchase_orders=[pilot_po, unknown_po, billed_po, open_chase_po],
            supplier_invoices=[billed_inv],
            events=events,
            as_of=TODAY,
            events_status="ok",
        )
        findings = rc.po_findings(rep, events, pilot_handles={pilot_po["handle"]})
        chase_pos = {f.check["po_number"] for f in findings if f.finding == "po_chase"}
        self.assertEqual(chase_pos, {"PO91004"})
        # Pilot PO produces zero findings at all
        self.assertFalse(any(f.check.get("po_number") == "PO91001" for f in findings))
        # Open chase finding carries canonical cross-system identity and canonical_href
        open_f = next(f for f in findings if f.check.get("po_number") == "PO91004")
        self.assertEqual(open_f.check["canonical_id"], open_chase_po["handle"])
        self.assertEqual(open_f.check["source_system"], "portal")
        self.assertIn("kind=purchase_order&h=", open_f.links[0]["canonical_href"])

    def test_alert_rules_carry_governed_pilot_and_live_order_guards(self) -> None:
        # purchase orders: the measures decide (a BC pilot order is left out of open and late
        # like any other measure's default); the rules carry the governed open/late where, so
        # the pilot guard in them is that where's own text and no copy of it
        # (the rule's FROM names the view ``r``: the measure's own where, read for that alias)
        self.assertIn(measures_mod.where_sql("late_purchase_orders", alias="r"),
                      alerts_mod.RULES["po_late"].select)
        self.assertEqual(measures_mod.where_sql("late_purchase_orders", alias="r"),
                         measures_mod.where_sql("late_purchase_orders").replace(
                             "purchase_orders.record_class", "r.record_class"))
        for rule_name, alias in (("po_due", "r"), ("po_undated", "r"), ("eta_slipped", "r"),
                                 ("vendor_no_reply", "p")):
            sql = alerts_mod.RULES[rule_name].select
            self.assertIn(gt.governed_where("open_purchase_orders", alias), sql, rule_name)
            self.assertNotIn(" AND NOT pilot", sql, rule_name)
        # the at-risk walk starts from late_purchase_orders' own rows too, so a pilot PO puts
        # no customer order at risk, by the measure's guard and not one of its own
        at_risk = alerts_mod.RULES["customer_order_at_risk"].select
        self.assertIn(gt.late_po_where("p"), at_risk)
        for rule_name in ("customer_order_slower_than_usual", "customer_order_open_long", "customer_order_at_risk"):
            sql = alerts_mod.RULES[rule_name].select
            self.assertIn("open_state", sql, rule_name)
            self.assertIn("quote", sql, rule_name)


if __name__ == "__main__":
    unittest.main()
