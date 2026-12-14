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

    def test_no_matter_is_dropped_by_its_sender_or_words(self) -> None:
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
        # audit 12-08 F4: a matter the reading model made is listed whatever its sender or words
        # say ("Workflows", "No reply needed", "Accepted:"); the model decides, not a pattern
        listed = self.matters(self.listed(OWNER))
        self.assertEqual(listed, [m_real, m_bot, m_noop, m_invite])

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
                subject_key="t-staging",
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
                subject_key="t-staging",      # one thread: one item (keys, audit 12-08 F5)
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
