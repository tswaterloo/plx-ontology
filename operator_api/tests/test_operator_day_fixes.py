"""Regression tests for Wave B Subagent 11 (Assist Day-in-the-Life, Suggestions & Operator
Usefulness fixes across P0.1, P0.2/P0.3, P0.4, P0.5, P1.2, P1.5, and P2).

Evidence label: isolated-fixture."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from operating import assist_prepared as ap_prep
from operating import assist_routines as ar
from operating import assist_workflows as awf
from operating import autopilot_agent as agent
from operating import learning as L
from operating import record_lists as rl
from operator_api import assist_routes
from operator_api import briefs
from operator_api import feedback as fb
from operator_api import home_needs as hn
from operator_api import models as m
from operator_api import view_as as va
from operator_api.tests import test_assist_routes as ar_base
from operator_api.tests.test_autopilot_area import COLLEAGUE, OWNER

NOW = datetime(2026, 11, 28, 15, 0, tzinfo=timezone.utc)


class P01AssistScopeAndNoiseTests(ar_base.AssistRoutes):
    """P0.1: default everyone=False, optional scope=all for owners, bot/no-op filtering,
    and conversation+wait deduplication."""

    def test_owner_defaults_to_personal_scope_and_can_opt_into_scope_all(self) -> None:
        self.listed(OWNER)
        self.assertIs(self.calls[-1]["everyone"], False)

        self.listed(OWNER, scope="all")
        self.assertIs(self.calls[-1]["everyone"], True)

        # Non-owner cannot escalate to everyone=True via scope=all
        self.listed(COLLEAGUE, scope="all")
        self.assertIs(self.calls[-1]["everyone"], False)

    def test_automated_workflows_bot_noop_and_empty_invite_filtered(self) -> None:
        m_real = "1" * 24
        m_bot = "2" * 24
        m_noop = "3" * 24
        m_invite = "4" * 24
        self.envelope["items"] = [
            ar_base.matter(m_real, subject="Confirm PO 90412", summary="Confirm PO 90412"),
            ar_base.matter(m_bot, sender="Workflows", subject="Automated escalation", summary="Escalation card"),
            ar_base.matter(m_noop, subject="FYI update", summary="No reply needed", note="FYI only", body=""),
            ar_base.matter(m_invite, subject="Accepted: Weekly ops sync", summary="Accepted: Weekly ops sync", body=""),
        ]
        listed = self.matters(self.listed(OWNER))
        self.assertEqual(listed, [m_real])

    def test_conversation_and_wait_pair_on_same_thread_deduplicates_to_conversation(self) -> None:
        m_conv = "5" * 24
        m_wait = "6" * 24
        self.envelope["items"] = [
            ar_base.matter(
                m_conv,
                kind_of_matter="conversation",
                sender="ricardo@petrasoap.com",
                subject="Portal write endpoints in staging",
                summary="Reply to Ricardo on Portal write endpoints in staging",
                note="Reply with staging key details",
                body="Hi Ricardo, the staging key is ready.",
                basis_at=NOW - timedelta(hours=2),
            ),
            ar_base.matter(
                m_wait,
                kind_of_matter="wait",
                sender="Ricardo",
                subject="No answer yet from Ricardo",
                summary="No answer yet from Ricardo",
                note="Ricardo: Portal write endpoints in staging",
                body="",
                basis_at=NOW - timedelta(hours=1),
            ),
        ]
        listed = self.matters(self.listed(OWNER))
        self.assertEqual(listed, [m_conv])


class P02P03ViewAsFixesTests(unittest.TestCase):
    """P0.2 & P0.3: read-only GET routes allowed in view-as, zero owner/self leak in
    view-as mode, biz.staff display names, duplicate name disambiguation, and service
    mailbox filtering."""

    def test_read_only_routes_added_to_view_as_whitelist(self) -> None:
        expected = {
            "/api/autopilot/drafts",
            "/api/assist/workflows",
            "/api/assist/jobs",
            "/api/brief/meetings",
            "/api/meetings/action-items",
            "/api/sidebar",
            "/api/autopilot/schedules",
            "/api/autopilot/audit",
        }
        self.assertTrue(expected <= va.ROUTES)

    def test_view_as_picker_excludes_service_mailboxes_uses_staff_names_and_disambiguates(self) -> None:
        v1 = "aaaaaaaa-bbbb-4ccc-8ddd-000000000011"
        v2 = "aaaaaaaa-bbbb-4ccc-8ddd-000000000012"
        s1 = "aaaaaaaa-bbbb-4ccc-8ddd-000000000013"
        svc_ids = [f"aaaaaaaa-bbbb-4ccc-8ddd-0000000001{i:02d}" for i in range(12)]
        svc_emails = [
            "printer@petrasoap.com",
            "filezillasync@petrasoap.com",
            "sage300@petrasoap.com",
            "report-phishing@petrasoap.com",
            "qaqc@petrasoap.com",
            "dba@petrasoap.com",
            "uat@petrasoap.com",
            "order-confirmation@petrasoap.com",
            "info@petrasoap.com",
            "admin@petrasoap.com",
            "accounting@petrasoap.com",
            "sales-archive@petrasoap.com",
        ]
        cos_id = "aaaaaaaa-bbbb-4ccc-8ddd-000000000199"
        noreply_id = "aaaaaaaa-bbbb-4ccc-8ddd-000000000198"

        cands = [
            (v1, "vince@petrasoap.com"),
            (v2, "vince@1hourafter.com"),
            (s1, "s.lee@petrasoap.com"),
            (cos_id, "cos@petrasoap.com"),
            (noreply_id, "noreply-alerts@petrasoap.com"),
            *zip(svc_ids, svc_emails),
        ]
        viewer = va.ViewAs(
            candidates=lambda: cands,
            excluded=lambda: (lambda _oid: False),
            identity=lambda oid, exp: None,
            staff_names=lambda: {s1: "Samantha Lee", v1: "Vince", v2: "Vince"},
        )
        people = viewer.people(set())
        names = [p["name"] for p in people]
        self.assertEqual(names, ["Samantha Lee", "Vince"])
        by_name = {p["name"]: p["key"] for p in people}
        self.assertEqual(by_name["Vince"], va.key_of(v1))

    def test_view_as_session_never_treated_as_owner_across_autopilot_briefs_and_feedback(self) -> None:
        from operator_api.autopilot_area import AutopilotAreaMixin
        from operator_api.briefs import BriefsMixin

        class _B(AutopilotAreaMixin, BriefsMixin):
            autopilot_owner = lambda self, r: True  # noqa: E731
            autopilot_admin = lambda self, r: True  # noqa: E731

        b = _B()
        view_as_reader = SimpleNamespace(
            key="vince",
            email="vince@petrasoap.com",
            session=SimpleNamespace(view_as=True, access="full_read:all:mail_all", principals=(), identities=()),
        )
        self.assertFalse(b._apa_is_owner(view_as_reader))
        self.assertFalse(b._apa_sees_opt_ins(view_as_reader))
        self.assertFalse(b._is_owner(view_as_reader))
        self.assertFalse(fb.owner_open(view_as_reader.session))


class P04HomeNeedsFixesTests(unittest.TestCase):
    """P0.4: strip 'Only you can see this.' from item.line, keep active QC holds out of
    older_items, align older_after_days, and apply materiality floor to customer_demand_drop."""

    def test_scope_boilerplate_never_pollutes_item_line(self) -> None:
        raw = {
            "item_id": "a" * 24,
            "kind_of_matter": "conversation",
            "state": "open",
            "channel": "mail",
            "sender": "buyer@acme.example",
            "subject": "PO 90412 ship date",
            "summary": "Buyer asked for confirmed ship date on PO 90412.",
            "message": "Can you confirm ship date?",
            "note": "Only you can see this.",
            "ask": "",
            "body": "",
            "next_act": "reply",
            "basis_at": NOW,
            "due_at": None,
            "still_open": False,
            "sources_detail": {"records": []},
            "verified_at": NOW,
            "plan_status": "deferred",
            "plan_reason": "",
        }
        got = hn._matter_item(raw)
        self.assertNotIn("Only you can see this", got.line)
        self.assertIn("confirmed ship date", got.line.lower())

        raw_other = {
            **raw,
            "note": "Confirm freight quote.\nThis is on Vince's list, not yours. Only you can see this.",
        }
        got_other = hn._matter_item(raw_other)
        self.assertEqual(got_other.line, "Confirm freight quote.")

    def test_active_qc_hold_never_moves_to_older_items_even_after_38_days(self) -> None:
        hold_38d = m.HomeNeedItem(
            id="alert:lot:BC-26280B",
            kind="alert",
            source="alerts",
            source_label="Alerts",
            title="Lot BC-26280B on hold",
            line="Lot BC-26280B has been on QC hold for 38 days.",
            basis_at=(NOW - timedelta(days=38)).isoformat(),
            days_late=38,
            event_type="lot_on_hold",
            alert_kind="quality_hold",
            section="holds",
            badge="Batch hold",
            action="decide",
            action_label="Decide",
            href="/object/Batch/BC-26280B",
            rank=1,
        )
        stale_non_hold = m.HomeNeedItem(
            id="alert:so:old",
            kind="alert",
            source="alerts",
            source_label="Alerts",
            title="SO 1001",
            line="Old alert.",
            basis_at=(NOW - timedelta(days=38)).isoformat(),
            days_late=38,
            event_type="customer_order_late",
            action="decide",
            action_label="Decide",
            href="/object/SalesOrder/SO-1001",
            rank=1,
        )
        cur, old = hn.split_older([hold_38d, stale_non_hold], now=NOW)
        self.assertEqual([r.id for r in cur], ["alert:lot:BC-26280B"])
        self.assertEqual([r.id for r in old], ["alert:so:old"])

    def test_customer_demand_drop_materiality_floor_filters_tiny_accounts(self) -> None:
        small_by_amount = SimpleNamespace(
            event_type="customer_demand_drop",
            amount=m.Money(amount="200.00", currency="CAD"),
            summary="Small Co dropped 50%.",
        )
        small_by_text = SimpleNamespace(
            event_type="customer_demand_drop",
            amount=None,
            summary="No orders in the last 90 days (down from a run-rate of 1150.11 CAD per 90 days; 4664.35 CAD on 6 orders in the 365 days before) (Stoney Creek YMCa)",
        )
        material_account = SimpleNamespace(
            event_type="customer_demand_drop",
            amount=m.Money(amount="18500.00", currency="CAD"),
            summary="Big Brand dropped 40% ($18,500).",
        )
        material_by_text = SimpleNamespace(
            event_type="customer_demand_drop",
            amount=None,
            summary="Orders down 70%: 20577.52 USD on 3 orders in the last 90 days against a run-rate of 69340.40 USD per 90 days (EUROFINA)",
        )
        self.assertTrue(hn._demand_drop_below_floor(small_by_amount))
        self.assertTrue(hn._demand_drop_below_floor(small_by_text))
        self.assertFalse(hn._demand_drop_below_floor(material_account))
        self.assertFalse(hn._demand_drop_below_floor(material_by_text))

    def test_customer_demand_drop_ranks_by_largest_dollar_drop_not_detection_time(self) -> None:
        now = datetime(2026, 11, 30, 18, 0, tzinfo=timezone.utc)
        smaller_newer = m.HomeNeedItem(
            id="alert:c1", kind="alert", source="alerts", source_label="Alerts",
            title="Small Account", line="Drop", basis_at="2026-11-30T17:00:00Z",
            state="open", action="decide", action_label="Decide",
            href="/records/Customer/c1",
            object_id="Customer:c1", object_type="Customer",
            event_type="customer_demand_drop", section="financials",
            amount=m.Money(amount="3200.00", currency="CAD"), rank=1,
        )
        bigger_older = m.HomeNeedItem(
            id="alert:c2", kind="alert", source="alerts", source_label="Alerts",
            title="EUROFINA", line="Drop", basis_at="2026-11-18T05:00:00Z",
            state="open", action="decide", action_label="Decide",
            href="/records/Customer/c2",
            object_id="Customer:c2", object_type="Customer",
            event_type="customer_demand_drop", section="financials",
            amount=m.Money(amount="48762.88", currency="USD"), rank=1,
        )
        ranked = hn.rank([smaller_newer, bigger_older], now=now)
        self.assertEqual([r.id for r in ranked], ["alert:c2", "alert:c1"])


class P05RepliesLivePgTests(unittest.TestCase):
    """P0.5: /api/replies reads live biz.alerts with callable view.access.grant(),
    filters calendar RSVP and staging/cos noise, and falls back only when PG unavailable."""

    def test_replies_of_works_with_callable_grant_and_filters_rsvp_and_staging(self) -> None:
        me = "11111111-1111-4111-8111-111111111111"

        class _Conn:
            def execute(self, sql, params=None):
                if "biz.comms_units" in sql:
                    return SimpleNamespace(fetchall=lambda: [(1, f"mail:{me}", []), (2, "mail:other", [])])
                if "biz.mailbox_owners" in sql:
                    return SimpleNamespace(fetchall=lambda: [(me, ["vince@petrasoap.com"])])
                if "biz.emails" in sql:
                    return SimpleNamespace(fetchall=lambda: [])
                return SimpleNamespace(fetchall=lambda: [])

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        pool = SimpleNamespace(connection=lambda: _Conn())
        reader = SimpleNamespace(
            email="vince@petrasoap.com",
            session=SimpleNamespace(principals=(f"employee:{me}",), identities=(me, "vince@petrasoap.com")),
        )
        # Real view.access.grant() returns a CALLABLE may_read(aud) -> bool
        view = SimpleNamespace(
            access=SimpleNamespace(grant=lambda: (lambda ak: ak == f"mail:{me}", frozenset())),
        )
        rows = [
            {
                "rule": "needs_my_reply", "kind": "reply_owed", "record_table": "emails",
                "handle": "graph-mail://me/rsvp", "topic": "", "concerns": me,
                "why": 'jane@petrasoap.com wrote "Accepted: Weekly Standup" on Nov 27 with no reply from you in the thread yet.',
                "since": datetime(2026, 11, 27, 14, 0, tzinfo=timezone.utc), "state": "open", "resolved_at": None,
            },
            {
                "rule": "needs_my_reply", "kind": "reply_owed", "record_table": "emails",
                "handle": "graph-mail://me/cos", "topic": "", "concerns": me,
                "why": 'cos@petrasoap.com wrote "Staging health alert" on Nov 27 with no reply from you in the thread yet.',
                "since": datetime(2026, 11, 27, 15, 0, tzinfo=timezone.utc), "state": "open", "resolved_at": None,
            },
            {
                "rule": "needs_my_reply", "kind": "reply_owed", "record_table": "emails",
                "handle": "graph-mail://me/real", "topic": "", "concerns": me,
                "why": 'buyer@customer.example wrote "Confirm bottle ship date" on Nov 27 with no reply from you in the thread yet.',
                "since": datetime(2026, 11, 27, 16, 0, tzinfo=timezone.utc), "state": "open", "resolved_at": None,
            },
        ]
        with patch("operating.pg.alerts.read", return_value=rows) as mock_read, \
                patch.object(briefs, "_people", return_value=None):
            got = briefs.replies_of(view, today=date(2026, 11, 28), pg=pool, reader=reader)
        self.assertIsNotNone(got)
        self.assertEqual(got["total"], 1)
        self.assertEqual(got["lines"][0]["object_id"], "graph-mail://me/real")
        self.assertEqual(got["lines"][0]["subject"], "Confirm bottle ship date")
        self.assertEqual(got["lines"][0]["draft"]["subject"], "Re: Confirm bottle ship date")
        self.assertEqual(mock_read.call_args.kwargs["units"], [1])


class P1P2RoutinesRecordsMemoryPromptsTests(unittest.TestCase):
    """P1.2 mined routines, P1.5 batches/lots default sorts, P2 memory formatting & prompts."""

    def test_routines_of_drops_unvalidated_clock_messaging_tautologies_and_synthesizes_descriptions(self) -> None:
        raw_rows = [
            # Blank clock-only teams_sent with validated.acted == 0 -> dropped
            (
                "r-noise", "vince", "teams_sent",
                {"relation": "clock", "weekday": "Wed", "event": "time"},
                "",
                {"acts": 14, "days": 5},
                {"fired": 3, "acted": 0},
                "candidate",
            ),
            # Validated clock routine with blank description -> kept with synthesized description
            (
                "r-good-clock", "vince", "qc_entry",
                {"relation": "clock", "weekday": "Mon", "event": "time"},
                "",
                {"acts": 9, "days": 4},
                {"fired": 3, "acted": 2},
                "candidate",
            ),
            # Chain routine with blank description -> kept with synthesized description
            (
                "r-good-chain", "vince", "shipment_posted",
                {"relation": "chain", "event": "act:so_created"},
                "",
                {"acts": 12, "preceded": 10},
                {"fired": 4, "acted": 3},
                "candidate",
            ),
        ]
        pg = SimpleNamespace(execute=lambda _sql, _params=(): SimpleNamespace(fetchall=lambda: raw_rows))
        got = awf.routines_of(pg, ["vince"])
        self.assertEqual([r["routine_id"] for r in got], ["r-good-clock", "r-good-chain"])
        self.assertIn("QC test results", got[0]["description"])
        self.assertIn("Mondays", got[0]["description"])
        self.assertIn("Follows creating sales orders with posting shipments", got[1]["description"])

    def test_batches_and_lots_default_sorts_surface_live_records(self) -> None:
        all_specs = rl.specs()
        self.assertEqual((all_specs["batches"].sort, all_specs["batches"].direction), ("realized_date", "desc"))
        self.assertEqual((all_specs["lots"].sort, all_specs["lots"].direction), ("on_hold", "desc"))

        qs = rl.queries()
        batches_sql = qs[rl.list_name("batches", "realized_date", "desc")].sql
        lots_sql = qs[rl.list_name("lots", "on_hold", "desc")].sql
        self.assertIn('ORDER BY "realized_date" DESC NULLS LAST, "scheduled_date" DESC NULLS LAST', batches_sql)
        self.assertIn('ORDER BY "on_hold" DESC NULLS LAST, "received_date" DESC NULLS LAST', lots_sql)

    def test_auto_learned_memory_never_renders_unknown_or_raw_slug_tuples(self) -> None:
        t1 = L._text_of("decision", "decision:job_approval|unknown|unknown", "act")
        self.assertEqual(t1, "Usually acts on prepared items (job approval)")
        self.assertNotIn("unknown", t1.lower())

        t2 = L._text_of("decision", "decision:assistant|teams|internal", "act")
        self.assertEqual(t2, "Usually acts on prepared drafts in Teams with colleagues")
        self.assertNotIn("(", t2)

        t3 = L._text_of("decision", "decision:unknown|unknown|unknown", "ignore")
        self.assertEqual(t3, "")

        # Legacy stored lesson text is also cleaned on load
        cleaned = L.clean_lesson_text(
            "decision", "decision:job_approval|unknown|unknown", "act",
            "Usually acts on prepared items (job_approval, unknown, unknown)",
        )
        self.assertEqual(cleaned, "Usually acts on prepared items (job approval)")

    def test_assist_prompts_forbid_third_person_self_referential_ask_person(self) -> None:
        self.assertIn('second person ("you" / "your")', ap_prep.LEAD)
        self.assertIn('Ask {person}', ap_prep.LEAD)
        prompt = agent.task("Vince", "Saturday 2026-11-28 10:00 AM ET", "Email from supplier", prepared=True)
        self.assertIn('second person ("you"/"your")', prompt)
        self.assertIn('Ask Vince', prompt)


if __name__ == "__main__":
    unittest.main()
