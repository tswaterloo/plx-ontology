"""R3 Multi-Persona Ground-Truth Audit tests: verifies diverse real-shaped employee roles
(Owner, Executive/Ops, Engineering/Tech, Purchasing/Sourcing, Customer Service/Account Mgmt,
Finance AP, Finance AR, QA/QC Manager, QA/QC Technician, Production) across Home Needs-you,
Assist Inbox, Mined Routines, Starter Workflows, Role-Tailored Insights, Reply/Meeting noise
filters, and View-As read-only access without cross-person or cross-department leaks.
Synthetic identities; evidence isolated-fixture."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from operating import assist_routines as ar
from operating import briefs as op_briefs
from operating import employee_permissions as ep
from operating import session_identity as si
from operating.pg import alerts as pg_alerts
from operator_api import feedback as fb
from operator_api import assist_routes as api_assist
from operator_api import assist_workflows as api_wf
from operator_api import briefs as api_briefs
from operator_api import home_needs as hn
from operator_api import insights as api_ins
from operator_api import open_work_tool as ow
from operator_api import simple_ask
from operator_api import view_as as va
from operator_api import work_log as wl
from operator_api.app import create_app
from operator_api.auth import DevAuth
from operator_api.mock import MockBackend


NOW = datetime(2026, 11, 28, 17, 0, tzinfo=timezone.utc)
TID = "11111111-2222-4333-8444-555555555555"

STAFF_ROSTER = [
    {"person_id": "aaaaaaaa-bbbb-4ccc-8ddd-000000000001", "email": "alex@example.com",
     "name": "Alex Morgan", "department": "Production", "title": "", "reports_count": 0, "manager": "Oleg Okayev"},
    {"person_id": "aaaaaaaa-bbbb-4ccc-8ddd-000000000002", "email": "vince@petrasoap.com",
     "name": "Vince Alton", "department": "IT", "title": "", "reports_count": 27, "manager": ""},
    {"person_id": "aaaaaaaa-bbbb-4ccc-8ddd-000000000003", "email": "ricardo@petrasoap.com",
     "name": "Ricardo Savelli Fuzito", "department": "Production", "title": "", "reports_count": 0, "manager": "Oleg Okayev"},
    {"person_id": "aaaaaaaa-bbbb-4ccc-8ddd-000000000004", "email": "diane@petrasoap.com",
     "name": "Diane Matriz", "department": "Customer Service", "title": "Sourcing and Procurement Coordinator",
     "reports_count": 0, "manager": "Vince Alton"},
    {"person_id": "aaaaaaaa-bbbb-4ccc-8ddd-000000000005", "email": "viktoria@petrasoap.com",
     "name": "Viktoria Bernardini", "department": "Customer Service", "title": "Account Manager",
     "reports_count": 0, "manager": "Vince Alton"},
    {"person_id": "aaaaaaaa-bbbb-4ccc-8ddd-000000000006", "email": "urmela@petrasoap.com",
     "name": "Urmela Ramkissoon", "department": "Finance", "title": "Accounts Payable Clerk",
     "reports_count": 0, "manager": ""},
    {"person_id": "aaaaaaaa-bbbb-4ccc-8ddd-000000000007", "email": "connie@petrasoap.com",
     "name": "Connie Bartolo", "department": "Finance", "title": "", "reports_count": 0, "manager": ""},
    {"person_id": "aaaaaaaa-bbbb-4ccc-8ddd-000000000008", "email": "ali@petrasoap.com",
     "name": "Ali Torabi", "department": "QA/QC", "title": "QA/QC Manager", "reports_count": 8, "manager": "Vince Alton"},
    {"person_id": "aaaaaaaa-bbbb-4ccc-8ddd-000000000009", "email": "nichole@petrasoap.com",
     "name": "Nichole Brillantes", "department": "QA/QC", "title": "QC/QA Technician",
     "reports_count": 0, "manager": "Ali Torabi"},
    {"person_id": "aaaaaaaa-bbbb-4ccc-8ddd-000000000010", "email": "hannah@petrasoap.com",
     "name": "Hannah Ma", "department": "Production", "title": "", "reports_count": 1, "manager": "Vince Alton"},
    {"person_id": "aaaaaaaa-bbbb-4ccc-8ddd-000000000011", "email": "greg.m@petrasoap.com",
     "name": "Greg Mitchell", "department": "Marketing", "title": "", "reports_count": 1, "manager": "Vince Alton"},
    {"person_id": "aaaaaaaa-bbbb-4ccc-8ddd-000000000012", "email": "oleg@petrasoap.com",
     "name": "Oleg Okayev", "department": "Production", "title": "", "reports_count": 6, "manager": "Vince Alton"},
]


def _reader(email: str, *, view_as: bool = False) -> SimpleNamespace:
    row = next(r for r in STAFF_ROSTER if r["email"] == email)
    pid = row["person_id"]
    return SimpleNamespace(
        key=f"emp:{pid}",
        email=email,
        display_name=row["name"],
        mode="entra",
        session=SimpleNamespace(
            subject_oid=pid,
            identities=frozenset({pid, email}),
            principals=frozenset({f"employee:{pid}"}),
            view_as=view_as,
            access=None,
        ),
    )


class MultiPersonaBroadcastAndRoleTests(unittest.TestCase):
    def test_broadcast_scopes_match_each_employees_actual_department_and_title(self) -> None:
        with patch.object(hn, "_load_staff_rows", return_value=STAFF_ROSTER):
            # Owner sees all company-wide scopes
            with patch("operator_api.feedback.owner_open", return_value=True):
                self.assertEqual(
                    hn._reader_broadcast_scopes(None, _reader("alex@example.com")),
                    hn.ALL_BROADCAST_SCOPES,
                )
            with patch("operator_api.feedback.owner_open", return_value=False):
                # GM / top ops leader (27 reports, no manager) sees all scopes
                self.assertEqual(
                    hn._reader_broadcast_scopes(None, _reader("vince@petrasoap.com")),
                    hn.ALL_BROADCAST_SCOPES,
                )
                # IC Production/Tech gets zero broadcast clutter
                self.assertEqual(
                    hn._reader_broadcast_scopes(None, _reader("ricardo@petrasoap.com")),
                    frozenset(),
                )
                # Diane: Sourcing & Procurement Coordinator under AD dept Customer Service -> purchasing ONLY
                self.assertEqual(
                    hn._reader_broadcast_scopes(None, _reader("diane@petrasoap.com")),
                    frozenset({"purchasing"}),
                )
                # Viktoria: Account Manager -> sales ONLY
                self.assertEqual(
                    hn._reader_broadcast_scopes(None, _reader("viktoria@petrasoap.com")),
                    frozenset({"sales"}),
                )
                # Urmela: Accounts Payable Clerk -> purchasing ONLY (never sales demand drops)
                self.assertEqual(
                    hn._reader_broadcast_scopes(None, _reader("urmela@petrasoap.com")),
                    frozenset({"purchasing"}),
                )
                # Connie: Finance (AR/general) -> sales
                self.assertEqual(
                    hn._reader_broadcast_scopes(None, _reader("connie@petrasoap.com")),
                    frozenset({"sales"}),
                )
                # Ali: QA/QC Manager with 8 direct reports -> qc ONLY (never late POs or sales margin loss)
                self.assertEqual(
                    hn._reader_broadcast_scopes(None, _reader("ali@petrasoap.com")),
                    frozenset({"qc"}),
                )
                # Nichole: QC/QA Technician -> qc ONLY
                self.assertEqual(
                    hn._reader_broadcast_scopes(None, _reader("nichole@petrasoap.com")),
                    frozenset({"qc"}),
                )
                # Hannah & Oleg: Production managers -> purchasing ONLY (never QC or sales)
                self.assertEqual(
                    hn._reader_broadcast_scopes(None, _reader("hannah@petrasoap.com")),
                    frozenset({"purchasing"}),
                )
                self.assertEqual(
                    hn._reader_broadcast_scopes(None, _reader("oleg@petrasoap.com")),
                    frozenset({"purchasing"}),
                )
                # Greg: Marketing manager (1 report) -> sales ONLY (never 111 Late POs)
                self.assertEqual(
                    hn._reader_broadcast_scopes(None, _reader("greg.m@petrasoap.com")),
                    frozenset({"sales"}),
                )

    def test_role_tailored_insights_and_workflow_templates_differ_by_department(self) -> None:
        builtins = list(api_ins.declared())
        with patch.object(hn, "_load_staff_rows", return_value=STAFF_ROSTER), \
                patch("operator_api.feedback.owner_open", return_value=False):
            diane_ins = [s.id for s in api_ins._role_ordered_specs(None, _reader("diane@petrasoap.com"), builtins)]
            viktoria_ins = [s.id for s in api_ins._role_ordered_specs(None, _reader("viktoria@petrasoap.com"), builtins)]
            connie_ins = [s.id for s in api_ins._role_ordered_specs(None, _reader("connie@petrasoap.com"), builtins)]
            urmela_ins = [s.id for s in api_ins._role_ordered_specs(None, _reader("urmela@petrasoap.com"), builtins)]
            ali_ins = [s.id for s in api_ins._role_ordered_specs(None, _reader("ali@petrasoap.com"), builtins)]
            hannah_ins = [s.id for s in api_ins._role_ordered_specs(None, _reader("hannah@petrasoap.com"), builtins)]

            # Every persona keeps the exact same full set of tiles (none hidden), only ordered by role
            full_set = {s.id for s in builtins}
            for ordered in (diane_ins, viktoria_ins, connie_ins, urmela_ins, ali_ins, hannah_ins):
                self.assertEqual(set(ordered), full_set)
                self.assertEqual(len(ordered), len(builtins))

            self.assertEqual(diane_ins[0], "supplier_lead_time")
            self.assertEqual(viktoria_ins[0], "customers_waiting")
            self.assertEqual(connie_ins[0], "receivables_to_chase")
            self.assertEqual(urmela_ins[0], "supplier_lead_time")
            self.assertEqual(ali_ins[0], "complaints_latest")
            self.assertEqual(hannah_ins[0], "stock_vs_open_orders")

            # Starter workflow templates also lead with each department's real workflows
            self.assertEqual(api_wf._templates(None, _reader("diane@petrasoap.com"))[0].template_id, "late-pos-weekly")
            self.assertEqual(api_wf._templates(None, _reader("viktoria@petrasoap.com"))[0].template_id, "customer-order-status-digest")
            self.assertEqual(api_wf._templates(None, _reader("urmela@petrasoap.com"))[0].template_id, "reconcile-supplier-invoices")
            self.assertEqual(api_wf._templates(None, _reader("connie@petrasoap.com"))[0].template_id, "ap-ar-overdue-review")
            self.assertEqual(api_wf._templates(None, _reader("ali@petrasoap.com"))[0].template_id, "qc-hold-impact")
            self.assertEqual(api_wf._templates(None, _reader("nichole@petrasoap.com"))[0].template_id, "qc-hold-impact")


class OpenWorkUnlockAndFailClosedTests(unittest.TestCase):
    def test_non_opted_in_employee_with_open_matters_sees_home_needs_while_unreadable_fails_closed(self) -> None:
        class _FakeConn:
            def __init__(self, has_rows: bool) -> None:
                self.has_rows = has_rows

            def __enter__(self): return self
            def __exit__(self, *e): return False

            def execute(self, sql: str, params=None):
                if "to_regclass" in sql:
                    return SimpleNamespace(fetchone=lambda: (True,))
                return SimpleNamespace(fetchone=lambda: (self.has_rows,))

        class _FakePool:
            def __init__(self, has_rows: bool) -> None:
                self.has_rows = has_rows

            def connection(self):
                return _FakeConn(self.has_rows)

        class _Backend:
            def __init__(self, has_rows: bool, opt_in_rows) -> None:
                self.memory = SimpleNamespace(pool=_FakePool(has_rows))
                self.autopilot_grant = None
                self._opt_in_rows = opt_in_rows

            def _apa_is_owner(self, _r): return False
            def _apa_me(self, r): return {r.session.subject_oid, r.email}
            def _apa_pools(self, _r): return ()
            def _apa_state(self): return None
            def _apa_rows(self, _s): return self._opt_in_rows

        seen: list[dict] = []

        def fake_as_items(_pg, _owners, **kw):
            seen.append(kw)
            return {"status": "ok" if kw["shown"] else "off", "items": [], "older": 0, "reason": ""}

        diane = _reader("diane@petrasoap.com", view_as=True)
        with patch("operating.assist_matters.as_items", fake_as_items), \
                patch("operating.autopilot_engine.load_draft", return_value={"vince@petrasoap.com": []}):
            # Non-opted-in employee WITH open matters gets effective_shown=True
            out = ow.store(_Backend(has_rows=True, opt_in_rows=[]), diane)
            self.assertEqual(out["status"], "ok")
            self.assertTrue(seen[-1]["shown"])

            # Unreadable opt-in journal (rows=None -> shown=None) MUST stay fail-closed
            with patch("operating.assist_matters.shown_to", return_value=None):
                out_closed = ow.store(_Backend(has_rows=True, opt_in_rows=[]), diane)
                self.assertEqual(out_closed["status"], "off")
                self.assertIsNone(seen[-1]["shown"])


class NoiseAndRoutineQualityTests(unittest.TestCase):
    def test_reply_and_matter_noise_filters_catch_ooo_asns_calendar_and_planner_notices(self) -> None:
        noisy_whys = [
            'ap@petrasoap.com wrote "Automatic reply: Petra Hygienic Systems INVOICE" on Nov 24 with no reply from you.',
            'ap@petrasoap.com wrote "Out of Office" on Nov 19 with no reply from you in the thread yet.',
            'vince@petrasoap.com wrote "New Time Proposed: IT-Data Projects Meeting" on Nov 25 with no reply from you.',
            'jesse@petrasoap.com wrote "Jesse Vieira shared "JV portal testing" with you" on Nov 23 with no reply from you.',
            'crodriguez@coastsouthwest.com wrote "Your Order #5672 has been placed with Coast Southwest, Inc." on Nov 25.',
            'dbettencourt@lbbspecialties.com wrote "Advance Ship Notification for PETRA HYGIENIC SYSTEMS PO: PO-5499" on Nov 24.',
            'dbettencourt@lbbspecialties.com wrote "Order Confirmation for PETRA HYGIENIC SYSTEMS PO:PO-5647" on Nov 23.',
            'luis@petrasoap.com wrote "QC Morning Headcount Logged — 2026-11-25" on Nov 25 with no reply from you.',
        ]
        for why in noisy_whys:
            with self.subTest(why=why[:55]):
                self.assertTrue(pg_alerts.is_automated_reply_alert(why))
                self.assertTrue(api_briefs._is_reply_noise(why))

        # Real customer/supplier/colleague emails MUST NOT be filtered
        real_whys = [
            'maryanne@chemsynergyinc.com wrote "RE: SpecPure Inulin & SpecWhite AP" on Nov 25 with no reply from you.',
            'robync@clarionmedical.com wrote "RE: [EXTERNAL] RE: Bottle Quantity" on Nov 25 with no reply from you.',
            'erin@petrasoap.com wrote "RE: Retain Pull - FUR-013" on Nov 25 with no reply from you.',
            'brianv@petrasoap.com wrote "AR Listing" on Nov 25 with no reply from you.',
        ]
        for why in real_whys:
            with self.subTest(why=why[:55]):
                self.assertFalse(pg_alerts.is_automated_reply_alert(why))
                self.assertFalse(api_briefs._is_reply_noise(why))

        # PlannerTaskAssigned @odspnotify & HR-withheld placeholder matters are filtered
        self.assertTrue(hn._filtered_reply_matter({
            "kind_of_matter": "conversation",
            "summary": "Planner notice assigning Ali Torabi to check that cleaning records are complete.",
            "sources_detail": {"readings": [["emails", "PlannerTaskAssigned-abc@odspnotify"]]},
        }, now=NOW))
        self.assertTrue(hn._filtered_reply_matter({
            "kind_of_matter": "conversation",
            "summary": "Internal staff scheduling message between colleagues; details withheld as HR-related.",
        }, now=NOW))
        self.assertTrue(hn._filtered_reply_matter({
            "kind_of_matter": "conversation",
            "summary": "Automated escalation: melting point standards replacement is overdue.",
        }, now=NOW))

        # Stale >90d past-due recurring Planner task is zombie; future-due Planner task stays open
        self.assertTrue(hn._is_legacy_zombie_matter({
            "kind_of_matter": "task",
            "subject": "PlannerTask:meetings.planner_tasks:abc",
            "basis_at": (NOW - timedelta(days=150)).isoformat(),
            "due_at": (NOW - timedelta(days=145)).isoformat(),
        }, now=NOW))
        self.assertFalse(hn._is_legacy_zombie_matter({
            "kind_of_matter": "task",
            "subject": "PlannerTask:meetings.planner_tasks:future",
            "basis_at": (NOW - timedelta(days=200)).isoformat(),
            "due_at": (NOW + timedelta(days=30)).isoformat(),
        }, now=NOW))

    def test_routines_drop_generic_clock_tautologies_and_single_act_flukes_but_keep_real_workflows(self) -> None:
        # Generic clock tautologies dropped even with validated.acted > 0
        for kind in ("mail_sent", "teams_sent", "meeting_attended", "meeting_organized"):
            self.assertTrue(ar.is_low_signal_routine({
                "kind": kind, "status": "candidate", "description": "",
                "trigger": {"relation": "clock", "weekday": "Tue"},
                "mined": {"acts": 250, "days": 24},
                "validated": {"fired": 3, "acted": 2},
            }), kind)
        # Single-act clock fluke dropped
        self.assertTrue(ar.is_low_signal_routine({
            "kind": "sharepoint_edit", "status": "candidate", "description": "",
            "trigger": {"relation": "clock", "weekday": "Wed"},
            "mined": {"acts": 1, "days": 1},
            "validated": {"fired": 3, "acted": 1},
        }))
        # Genuine validated domain workflows preserved across departments
        for kind in ("sage_ar_receipt", "sage_oe_shipment", "qc_test_entered", "approval"):
            self.assertFalse(ar.is_low_signal_routine({
                "kind": kind, "status": "candidate", "description": "",
                "trigger": {"relation": "clock", "weekday": "Thu"},
                "mined": {"acts": 15, "days": 10},
                "validated": {"fired": 3, "acted": 2},
            }), kind)

    def test_canceled_subject_meetings_excluded_even_when_flag_is_false(self) -> None:
        rows = [
            ("h1", ["Meeting:1"], NOW + timedelta(hours=2), NOW + timedelta(hours=3),
             "Canceled: Incoming ETAs", "ross@petrasoap.com", ["diane@petrasoap.com"],
             "", False, True, False, False, "uid-1", "mb1", ["meetings:calendar:mb1"], [], [], []),
            ("h2", ["Meeting:2"], NOW + timedelta(hours=4), NOW + timedelta(hours=5),
             "Progress Huddle", "vince@petrasoap.com", ["diane@petrasoap.com"],
             "", False, True, False, False, "uid-2", "mb1", ["meetings:calendar:mb1"], [], [], []),
        ]

        class _FakePg:
            def execute(self, sql: str, params=None):
                if "to_regclass" in sql:
                    return SimpleNamespace(fetchone=lambda: (False,))
                return SimpleNamespace(fetchall=lambda: rows)

        got = op_briefs.upcoming_meetings_pg(_FakePg(), (), may_read=lambda _a: True, now=NOW)
        self.assertEqual([m["label"] for m in got], ["Progress Huddle"])


class MultiPersonaViewAsTests(unittest.TestCase):
    def test_service_mailboxes_excluded_and_all_six_plus_personas_previewable_read_only(self) -> None:
        for svc in (
            "ltcustomercare@petrasoap.com", "purchase-order@petrasoap.com",
            "ap@petrasoap.com", "csr1@petrasoap.com", "csr4@petrasoap.onmicrosoft.com",
            "plxbot-2brain@petrasoap.com", "qc-qa@petrasoap.com", "cos@petrasoap.com",
            "torontowh@petrasoap.com", "order@petrasoap.com", "invoice@petrasoap.com",
        ):
            self.assertTrue(va.is_service_mailbox(svc), f"Service mailbox not filtered: {svc}")

        for row in STAFF_ROSTER:
            self.assertFalse(va.is_service_mailbox(row["email"]), f"Real staff filtered: {row['email']}")

        # View-As routes cover all read-only workspace surfaces and keep writes/admin refused
        for allowed in (
            "/api/home", "/api/home/needs", "/api/autopilot/drafts", "/api/assist/workflows",
            "/api/insights", "/api/insights/supplier_lead_time", "/api/sharepoint/folders",
            "/api/records/views", "/api/records/list", "/api/templates", "/api/ask/chats",
            "/api/work-log", "/api/work-log/autopilot-days", "/api/time-saved",
            "/api/actions/log", "/api/memory", "/api/object/po/PO-100",
            "/api/page/purchase_order/PO-100", "/api/brief/meetings", "/api/brief/meeting/M-1",
            "/api/alerts/a1/playbook", "/api/data-health",
        ):
            self.assertTrue(va.route_allowed(allowed), f"Should be allowed read-only: {allowed}")

        for refused in (
            "/api/me", "/api/view-as/people", "/api/ops/status", "/api/feedback",
            "/api/answers/gaps", "/api/writes", "/api/team", "/api/labour",
            "/api/object/../me", "/api/alerts/a1/dismiss",
        ):
            self.assertFalse(va.route_allowed(refused), f"Should stay refused: {refused}")

        # simple_ask.ready never warms a session during view_as
        self.assertFalse(simple_ask.ready(SimpleNamespace(agent_ask=object()), _reader("diane@petrasoap.com", view_as=True)))

        # Live TestClient sweep across 6 diverse non-owner personas
        with tempfile.TemporaryDirectory() as tmp:
            backend = MockBackend()
            backend._is_owner = lambda r: fb.owner_open(r.session)   # the declared full-read employee session
            backend.work_log = wl.WorkLog(None, guard=lambda: SimpleNamespace(
                unavailable=None, is_excluded=lambda _v: False, decides=lambda _a: True,
                known_domains=lambda: {"petrasoap.com"}))
            by_oid = {r["person_id"]: r for r in STAFF_ROSTER[1:]}

            def make_view_session(oid, exp):
                row = by_oid[oid]
                p = ep.EmployeePrincipal(TID, oid)
                return si.SessionIdentity(
                    tenant="plx", channel=si.CHANNEL_CONSOLE, author_kind=si.AUTHOR_HUMAN,
                    proof=si.PROOF_VIEW_AS, employee=p, principals=frozenset({p.principal}),
                    expires_at=exp, identities=frozenset({oid, row["email"]}),
                )

            owner_oid = STAFF_ROSTER[0]["person_id"]
            backend.view_as = va.ViewAs(
                candidates=lambda: [(r["person_id"], r["email"], r["name"]) for r in STAFF_ROSTER]
                + [("aaaaaaaa-bbbb-4ccc-8ddd-000000000099", "ltcustomercare@petrasoap.com", "LifeTime Customer Care"),
                   ("aaaaaaaa-bbbb-4ccc-8ddd-000000000098", "purchase-order@petrasoap.com", "Purchase Order PS/PS1"),
                   ("aaaaaaaa-bbbb-4ccc-8ddd-000000000097", "ap@petrasoap.com", "AP"),
                   ("aaaaaaaa-bbbb-4ccc-8ddd-000000000096", "csr1@petrasoap.com", "CSR1")],
                excluded=lambda: (lambda _oid: False),
                identity=make_view_session,
                audit=va.Audit(Path(tmp)),
            )
            # viewing as someone needs an employee owner who also reads every mailbox (owner
            # decision 2026-12-02): a declared full-read employee session with full_mail
            owner_p = ep.EmployeePrincipal(TID, owner_oid)
            owner_session = si.SessionIdentity(
                tenant="plx", channel=si.CHANNEL_CONSOLE, author_kind=si.AUTHOR_HUMAN,
                proof=si.PROOF_CONFIGURED, employee=owner_p,
                principals=frozenset({owner_p.principal}),
                access="full_read:" + "+".join(sorted(ep.FULL_READ_SCOPES)) + ":mail_all",
                full_mail=True, identities=frozenset({owner_oid, "alex@example.com"}))
            client = TestClient(create_app(backend, DevAuth(lambda: owner_session, mode="mock"), secure_cookie=False))
            self.assertEqual(client.post("/api/auth/dev-login", json={}).status_code, 200)

            people = client.get("/api/view-as/people").json()["people"]
            names = {p["name"] for p in people}
            self.assertNotIn("LifeTime Customer Care", names)
            self.assertNotIn("Purchase Order PS/PS1", names)
            self.assertNotIn("AP", names)
            self.assertNotIn("CSR1", names)

            for email in (
                "vince@petrasoap.com", "ricardo@petrasoap.com", "diane@petrasoap.com",
                "viktoria@petrasoap.com", "urmela@petrasoap.com", "ali@petrasoap.com",
                "nichole@petrasoap.com",
            ):
                row = next(r for r in STAFF_ROSTER if r["email"] == email)
                key = va.key_of(row["person_id"])
                hdrs = {va.HEADER: key}
                first = row["name"].split()[0]
                for path in ("/api/home", "/api/records/views",
                             "/api/templates", "/api/ask/chats", "/api/work-log",
                             "/api/actions/log", "/api/memory", "/api/sharepoint/folders"):
                    resp = client.get(path, headers=hdrs)
                    self.assertEqual(resp.status_code, 200, f"{email} {path}: {resp.text}")
                    if path == "/api/home":
                        self.assertEqual(resp.json()["greeting_name"], first)
                # Insights & record detail are allowed through View-As (MockBackend has no insights/record, never 403)
                for path in ("/api/insights", "/api/object/po/PO-100"):
                    self.assertNotEqual(client.get(path, headers=hdrs).status_code, 403, f"{email} {path}")
                # Write attempt is strictly refused for every viewed persona
                self.assertEqual(client.post("/api/ask", json={"question": "hi"}, headers=hdrs).status_code, 403)
                # /api/me stays refused
                self.assertEqual(client.get("/api/me", headers=hdrs).status_code, 403)


if __name__ == "__main__":
    unittest.main()
