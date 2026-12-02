"""Unit tests for Round 2 Audit (Track R2-A) data-truth, KPI, role-access, View-As,
Weekly Review, Assist badge, Data Health/Trust, and Ops fixes."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from operating import briefing as bf
from operating import briefs as op_briefs
from operating import employee_permissions as ep
from operating import ops_health
from operating.pg import alerts as pg_alerts
from operating.pg import business_views as bv
from operating.pg import measure_values as mv
from operator_api import assist_jobs
from operator_api import backend_screens as bs
from operator_api import home_needs as hn
from operator_api import insights as ins
from operator_api import models as m
from operator_api import page_sql
from operator_api import team_view
from operator_api import trust
from operator_api import view_as


def _need(**kw) -> m.HomeNeedItem:
    base = {
        "id": "alert:1",
        "kind": "alert",
        "source": "alerts",
        "source_label": "Alerts",
        "title": "Customer",
        "line": "Detail",
        "action": "check",
        "action_label": "Review",
        "href": "/account?kind=customer&h=c1",
        "rank": 1,
    }
    base.update(kw)
    return m.HomeNeedItem(**base)


class P01HomePricingAndDemandTests(unittest.TestCase):
    def test_pricing_alerts_routed_to_pricing_section_with_event_type_alert_kind(self) -> None:
        for et in ("price_below_cost", "price_below_typical", "customer_price_drop", "negative_margin"):
            bi = m.BriefingItem(
                id=f"a-{et}",
                rank=1,
                new_since_visit=False,
                new_this_generation=False,
                event_type=et,
                alert_kind="margin_loss" if "cost" in et or "margin" in et else "price_exception",
                section="financials",
                label="Pricing",
                subject_label="A1 American",
                summary="A1 American 's price for Soap 1L dropped 25%.",
                object_id="Customer:bc:A1",
                object_type="Customer",
                open_url="/account?kind=customer&h=A1",
                next_action=m.NextAction(rule=et, text="Review pricing."),
            )
            item = hn._alert_item(bi)
            self.assertEqual(item.section, "pricing", et)
            self.assertEqual(item.alert_kind, et, et)
            self.assertEqual(item.line, "Price for Soap 1L dropped 25%.", et)

    def test_demand_drop_line_strips_redundant_customer_prefix_and_capitalizes(self) -> None:
        bi = m.BriefingItem(
            id="dd-1",
            rank=1,
            new_since_visit=False,
            new_this_generation=False,
            event_type="customer_demand_drop",
            alert_kind="demand_drop",
            section="financials",
            label="Customer ordering less",
            subject_label="EUROFINA",
            summary="EUROFINA ordered USD 2,000 in the last 90 days vs USD 18,000 usual.",
            object_id="Customer:bc:EU",
            object_type="Customer",
            open_url="/account?kind=customer&h=EU",
            next_action=m.NextAction(rule="customer_demand_drop", text="Check in."),
        )
        item = hn._alert_item(bi)
        self.assertEqual(item.section, "financials")
        self.assertEqual(item.alert_kind, "demand_drop")
        self.assertTrue(item.line.startswith("Ordered USD 2,000"))

    def test_demand_drop_materiality_floor_filters_tiny_ymcas_and_keeps_material_drops(self) -> None:
        # Baseline < 15,000 CAD -> filtered out everywhere (home_needs, pg.alerts, page_sql)
        small_summary = (
            "YMCA Saskatoon ordered CAD 1,200 in the last 90 days vs CAD 3,200 usual "
            "(CAD 12,800 annual)."
        )
        self.assertTrue(pg_alerts.is_below_demand_drop_floor(rule="customer_demand_drop", text=small_summary))
        self.assertTrue(
            page_sql._drop_reply_alert({"rule": "customer_demand_drop", "why": small_summary})
        )
        small_item = _need(
            id="alert:dd-small",
            title="YMCA Saskatoon",
            line=small_summary,
            event_type="customer_demand_drop",
            alert_kind="demand_drop",
        )
        self.assertTrue(hn._demand_drop_below_floor(small_item))

        # Baseline >= 15,000 AND shortfall >= 2,500 -> kept
        big_summary = (
            "EUROFINA ordered USD 12,000 in the last 90 days vs USD 24,000 usual "
            "(USD 96,000 annual)."
        )
        self.assertFalse(pg_alerts.is_below_demand_drop_floor(rule="customer_demand_drop", text=big_summary))
        self.assertFalse(
            page_sql._drop_reply_alert({"rule": "customer_demand_drop", "why": big_summary})
        )
        big_item = _need(
            id="alert:dd-big",
            title="EUROFINA",
            line=big_summary,
            event_type="customer_demand_drop",
            alert_kind="demand_drop",
        )
        self.assertFalse(hn._demand_drop_below_floor(big_item))

    def test_distinct_alert_types_on_same_customer_never_collapse(self) -> None:
        a = _need(
            id="alert:1", title="EUROFINA",
            line="Ordered USD 12,000 vs USD 24,000 usual.",
            object_id="Customer:bc:EU", event_type="customer_demand_drop",
        )
        b = _need(
            id="alert:2", title="EUROFINA",
            line="Price for Soap dropped 20%.",
            object_id="Customer:bc:EU", event_type="customer_price_drop",
        )
        self.assertFalse(hn._are_duplicate_needs(a, b))


class P02RoleVisibilityAndRoutingTests(unittest.TestCase):
    def test_routing_departments_map_real_org_departments_and_titles(self) -> None:
        diane = ep._routing_departments_for((), "Customer Service", "Sourcing and Procurement Coordinator")
        self.assertIn("PROC", diane)
        self.assertIn("ACCTMGMT", diane)
        ali = ep._routing_departments_for((), "QA/QC", "QA/QC Manager")
        self.assertTrue({"QUALITY", "QA", "QC"} <= ali)
        connie = ep._routing_departments_for((), "Accounting", None)
        self.assertIn("FIN", connie)
        vince = ep._routing_departments_for((), "IT", None, full_read=object())
        self.assertIn("EXEC", vince)

    def test_enrich_routing_from_staff_recovers_empty_view_as_departments(self) -> None:
        empty = bf.Routing(departments=frozenset(), basis="no_department")
        for email, role_key, expected in (
            ("connie@petrasoap.com", "finance", "FIN"),
            ("keenan@petrasoap.com", "warehouse", "WH"),
            ("ali@petrasoap.com", "quality", "QUALITY"),
            ("diane@petrasoap.com", "purchasing", "PROC"),
            ("vince@petrasoap.com", "executive", "EXEC"),
        ):
            reader = SimpleNamespace(key=email, display_name=email, mode="view_as")
            with mock.patch("operator_api.home_needs.reader_primary_role", return_value=role_key):
                enriched = page_sql._enrich_routing_from_staff(SimpleNamespace(), reader, empty)
            self.assertIn(expected, enriched.departments, email)
            self.assertEqual(enriched.basis, "employee", email)

    def test_executive_and_owner_keep_all_insights_not_filtered_to_it(self) -> None:
        specs = [
            ins.Spec("revenue", "Revenue", "Finance", "sales_invoice_lines", "SELECT 1", "table"),
            ins.Spec("late_pos", "Late POs", "Purchasing", "purchase_orders", "SELECT 1", "table"),
        ]
        reader = SimpleNamespace(key="vince@petrasoap.com", display_name="Vince Alton", mode="view_as")
        for role in ("executive", "owner"):
            with mock.patch("operator_api.home_needs.reader_primary_role", return_value=role):
                kept = ins._dept_filtered_specs(SimpleNamespace(), reader, specs, everyone=False)
            self.assertEqual([s.id for s in kept], ["revenue", "late_pos"], role)

    def test_my_roles_falls_back_to_staff_primary_role_when_team_activity_has_no_roles(self) -> None:
        class FakeBackend(team_view.TeamViewMixin):
            def _team_reader(self, _reader):
                return False
            def _team_me(self, _reader):
                return "vince@petrasoap.com"
            def _team_read(self):
                return {"people": {"vince@petrasoap.com": {"name": "Vince Alton", "roles": []}}}

        reader = SimpleNamespace(key="vince@petrasoap.com", display_name="Vince Alton")
        with mock.patch("operator_api.home_needs.reader_primary_role", return_value="executive"):
            got = FakeBackend().my_roles(reader)
        self.assertEqual(got, ["finance"])

    def test_home_needs_alerts_falls_back_when_briefing_is_cold_reading_stub(self) -> None:
        stub_briefing = m.Briefing(
            status="unavailable", count=0, new_since_visit=0, since_visit=False,
            other_teams=0, rank_basis="", routing_basis="", complete=False,
            digest_preview="", reading=True,
        )
        live_briefing = m.Briefing(
            status="read", count=1, new_since_visit=0, since_visit=False,
            other_teams=0, rank_basis="oldest", routing_basis="employee", complete=True,
            digest_preview="", reading=False,
            items=[m.BriefingItem(
                id="a1", rank=1, new_since_visit=False, new_this_generation=False,
                event_type="customer_demand_drop", alert_kind="demand_drop",
                label="Customer ordering less", subject_label="BigCo",
                summary="BigCo ordered USD 5,000 in the last 90 days vs USD 20,000 usual (USD 80,000 annual).",
                object_id="Customer:bc:BIG", object_type="Customer",
                open_url="/account?kind=customer&h=BIG",
                next_action=m.NextAction(rule="customer_demand_drop", text="Check in."),
            )],
        )
        backend = SimpleNamespace(doors=object(), briefing=lambda _r, **_k: stub_briefing)
        with mock.patch("operator_api.page_sql.alerts_on", return_value=True), \
             mock.patch("operator_api.page_sql.alert_briefing", return_value=live_briefing):
            items, part = hn._alerts(backend, SimpleNamespace(key="connie"))
        self.assertEqual(part.status, "ok")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].title, "BigCo")


class P03MeasuresFreshnessAndCaveatsTests(unittest.TestCase):
    def test_view_newer_than_stored_triggers_live_fallback(self) -> None:
        class FakeConn:
            def __init__(self, built_at):
                self._built = built_at
            def execute(self, sql, _params=None):
                if "to_regclass" in sql:
                    return SimpleNamespace(fetchone=lambda: ("biz_page.view_state",))
                return SimpleNamespace(fetchone=lambda: (self._built,))

        stale_as_of = datetime(2026, 11, 27, 5, 38, tzinfo=timezone.utc)
        newer_view = datetime(2026, 12, 1, 0, 30, tzinfo=timezone.utc)
        self.assertTrue(mv._view_newer_than_stored(FakeConn(newer_view), "receivables_documents", stale_as_of))
        close_view = stale_as_of + timedelta(seconds=30)
        self.assertFalse(mv._view_newer_than_stored(FakeConn(close_view), "receivables_documents", stale_as_of))

    def test_stale_measure_views_detects_missing_or_lagging_measures(self) -> None:
        class FakeMeta:
            def execute(self, sql, _params=None):
                if "to_regclass" in sql:
                    return SimpleNamespace(fetchone=lambda: ("ok",))
                if f"{bv.SCHEMA}.state" in sql:
                    return SimpleNamespace(fetchall=lambda: [
                        ("sales_invoice_lines", "2026-12-01T00:30:00+00:00"),
                    ])
                return SimpleNamespace(fetchall=lambda: [
                    ("revenue", "v1", datetime(2026, 11, 27, 5, 38, tzinfo=timezone.utc)),
                ])

        stale = bv._stale_measure_views(FakeMeta())
        self.assertIn("sales_invoice_lines", stale)

    def test_measure_specs_include_bc_exclusion_caveat_in_about(self) -> None:
        specs = {s.id: s for s in ins.measure_specs()}
        rev = specs.get("measure_revenue")
        self.assertIsNotNone(rev, sorted(specs))
        self.assertIn("Business Central", rev.about)


class P04ViewAsTests(unittest.TestCase):
    def test_route_allowed_permits_assist_and_order_while_refusing_me(self) -> None:
        self.assertTrue(view_as.route_allowed("/api/order"))
        self.assertTrue(view_as.route_allowed("/api/account"))
        self.assertTrue(view_as.route_allowed("/api/assist/jobs"))
        self.assertTrue(view_as.route_allowed("/api/assist/suggestions"))
        self.assertTrue(view_as.route_allowed("/api/autopilot/items/abc123"))
        self.assertTrue(view_as.route_allowed("/api/records/purchase_orders"))
        self.assertFalse(view_as.route_allowed("/api/me"))
        self.assertFalse(view_as.route_allowed("/api/ops/status"))
        self.assertFalse(view_as.route_allowed("/api/feedback"))

    def test_dedupe_sister_domain_collapses_1hr_tag_into_primary_petra_account(self) -> None:
        # Tuple layout: (key, oid, email, base_name)
        rows = [
            ("k1", "oid-1hr", "vince@1hourafter.com", "Vince Alton [1HR]"),
            ("k2", "oid-petra", "vince@petrasoap.com", "Vince Alton"),
            ("k3", "oid-diane", "diane@petrasoap.com", "Diane Matriz"),
        ]
        deduped = view_as._dedupe_sister_domain_people(rows)
        self.assertEqual([r[1] for r in deduped], ["oid-petra", "oid-diane"])
        self.assertEqual(deduped[0][3], "Vince Alton")


class P1WeeklyReviewAssistTrustOpsTests(unittest.TestCase):
    def test_weekly_review_alert_rows_attach_concrete_batch_and_clean_prose(self) -> None:
        reads = SimpleNamespace(label=lambda oid: ("Batch 261015-A", None))
        gap = {
            "id": "g1",
            "kind": "lot_on_hold",
            "object_id": "Batch:portal:261015-A",
            "summary": "Batch 261015-A on hold per Sage Oe invoice header (not rechecked since the rules changed; last checked 2026-11-28).",
            "follow_up": {"priority": "high", "days_late": 5},
            "event": {"batch_code": "261015-A", "product": "Castile Soap 1L"},
        }
        rows = op_briefs._alert_rows([gap], reads=reads)
        self.assertEqual(len(rows), 1)
        self.assertIn("261015-A", rows[0]["label"])
        self.assertIn("Castile Soap 1L", rows[0]["label"])
        self.assertNotIn("not rechecked since the rules changed", rows[0]["detail"])
        self.assertNotIn("Sage Oe invoice header", rows[0]["detail"])
        self.assertIn("Sage sales invoices", rows[0]["detail"])

    def test_assist_test_artifact_job_filter_and_sidebar_alignment(self) -> None:
        self.assertTrue(assist_jobs.is_test_artifact_job({"text": "New Assist screen test", "pieces": []}))
        self.assertTrue(assist_jobs.is_test_artifact_job({"text": "Workbench execution test", "pieces": []}))
        self.assertFalse(assist_jobs.is_test_artifact_job({"text": "Follow up with Croda on PO100109", "pieces": []}))

        class FakeScreens(bs.ScreensMixin):
            def _held_good(self, key):   # the warm inbox is empty: the badge counts the jobs
                return ("ts", SimpleNamespace(items=[])) if key[2][0] == "assist_drafts" else None
            def assist_jobs(self, _reader):
                return {"jobs": [
                    {"text": "New Assist screen test", "pieces": [{"status": "prepared", "decision": None}]},
                    {"text": "Follow up with Croda", "pieces": [{"status": "prepared", "decision": None}]},
                ]}

        _, assist_ready = FakeScreens()._cached_sidebar_counts(SimpleNamespace(key="r1", mode="dev"))
        self.assertEqual(assist_ready, 1)

    def test_keenan_requester_attribution_does_not_label_stefan_as_owner(self) -> None:
        item = hn._matter_item({
            "matter_id": "m-keenan-1",
            "kind_of_matter": "task",
            "channel": "teams",
            "next_act": "decide",
            "title": "Stefan asks Keenan to send packaging spec to vendor",
            "summary": "Stefan asks Keenan to send packaging spec to vendor",
            "ask": "Send the updated packaging spec to Croda.",
            "sender": "Stefan Andrée",
            "basis_at": "2026-11-30T15:00:00Z",
        })
        self.assertIsNone(item.person)
        self.assertTrue(item.line.startswith("Requested by Stefan Andrée:"), item.line)

    def test_trust_suppresses_stale_meetings_failure_and_dedupes_alerts(self) -> None:
        now = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
        iso = lambda mins: (now - timedelta(minutes=mins)).isoformat().replace("+00:00", "Z")
        with tempfile.TemporaryDirectory() as td:
            state = Path(td)
            (state / "host").mkdir()
            conn = sqlite3.connect(state / "host" / "host.sqlite")
            conn.execute("CREATE TABLE source_state (source TEXT, configured INT, captured_at TEXT, error TEXT, attempted_at TEXT)")
            conn.execute("INSERT INTO source_state VALUES ('meetings', 1, ?, 'child_timeout', ?)", (iso(120), iso(60)))
            conn.commit(); conn.close()
            from integrations import capture_meetings
            store = state / capture_meetings.STORE_DIR / capture_meetings.DB_FILE
            store.parent.mkdir(parents=True)
            mconn = sqlite3.connect(store)
            mconn.execute("CREATE TABLE runs (kind TEXT, state TEXT, finished_at TEXT)")
            mconn.executemany("INSERT INTO runs VALUES (?, ?, ?)", [
                ("calendar_event", "complete", iso(10)),
                ("planner_tasks", "complete", iso(180)),
            ])
            mconn.commit(); mconn.close()
            rows = {r.system: r for r in trust.carried(state, {}, now)}
            self.assertFalse(rows["Calendar"].stale)
            self.assertIsNone(rows["Calendar"].capture)
            self.assertTrue(rows["Planner"].stale)
            self.assertIn("Planner (via Meetings)", rows["Planner"].state_words)

        rule, alert_rows = trust.alerts()
        self.assertNotIn("precision.value", rule)
        self.assertEqual(trust.SERVED_BEHIND_SECONDS, 900)
        reply_rows = [a for a in alert_rows if a.label == "Needs your reply"]
        self.assertEqual(len(reply_rows), 1)
        by_type = {a.type: a for a in alert_rows}
        if "lot_near_expiry" in by_type and not by_type["lot_near_expiry"].on:
            self.assertIn("kept off by design", (by_type["lot_near_expiry"].note or "").lower())

    def test_ops_health_plain_error_and_age_within_target_not_breached(self) -> None:
        self.assertEqual(ops_health._plain_error("MeetingsCaptureError"), "sync stopped with an error")
        self.assertEqual(
            ops_health._plain_error("Failed with GraphTimeoutException on sync"),
            "Failed with sync error on sync",
        )
        now = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
        iso = lambda mins: (now - timedelta(minutes=mins)).isoformat().replace("+00:00", "Z")
        with tempfile.TemporaryDirectory() as td:
            state = Path(td)
            (state / "host").mkdir()
            conn = sqlite3.connect(state / "host" / "host.sqlite")
            conn.execute(
                "CREATE TABLE source_state (source TEXT, configured INT, captured_at TEXT, "
                "error TEXT, stale_since TEXT)"
            )
            conn.execute(
                "INSERT INTO source_state VALUES ('meetings', 1, ?, 'MeetingsCaptureError', ?)",
                (iso(180), iso(200)),
            )
            conn.commit(); conn.close()
            t = {**ops_health.DEFAULT_TARGETS, "capture_minutes": 240}
            checks = {c["name"]: c for c in ops_health.capture_checks(state, now, t)}
            self.assertEqual(checks["capture:meetings"]["state"], "ok")

    def test_gap_inbox_briefing_items_serves_promoted_non_sql_detectors(self) -> None:
        class FakeView:
            def gap_inbox(self, kinds, limit=200):
                self.kinds = kinds
                return {
                    "status": "read",
                    "gaps": [{
                        "id": "gap-ar-1",
                        "kind": "overdue_receivable",
                        "object_id": "Customer:sage:THREE",
                        "object_type": "Customer",
                        "summary": "Three Ships has $282k CAD overdue.",
                        "citations": ["api://public.ar/1"],
                        "first_seen": "2026-11-30T10:00:00Z",
                    }],
                }

        class FakeBackend(bs.ScreensMixin):
            def __init__(self):
                self.reads = SimpleNamespace(run=lambda _r, fn, timeout=0: fn(FakeView()))

        scope = page_sql.ReaderScope(
            visit="2026-11-29T00:00:00Z",
            routing=bf.Routing(departments=frozenset({"FIN"})),
            enabled=(),
        )
        with mock.patch("operator_api.page_sql.reader_scope", return_value=scope):
            got = FakeBackend()._gap_inbox_briefing_items(
                SimpleNamespace(key="connie"), "overdue_receivable", offset=0, limit=10
            )
        self.assertEqual(got.total, 1)
        self.assertEqual(got.items[0].event_type, "overdue_receivable")
        self.assertIn("Three Ships", got.items[0].summary)


class O1TeamsSourceAndMemoryFixTests(unittest.TestCase):
    def test_teams_handle_variants_handles_encoded_unencoded_double_encoded_and_versionless(self) -> None:
        canon = "teams-chat://19%3Afd611bccbd304dec9a785d32971ac96a%40thread.v2/1795773366808@c7f46f0e7f4f3f3b-642465"
        base = "teams-chat://19%3Afd611bccbd304dec9a785d32971ac96a%40thread.v2/1795773366808"

        # 1. Standard encoded versioned handle
        self.assertEqual(bs.ScreensMixin._teams_handle_variants(canon), (canon, base, base))

        # 2. Unencoded chat_id with @thread.v2 AND version suffix (must not split at @thread.v2!)
        unenc = "teams-chat://19:fd611bccbd304dec9a785d32971ac96a@thread.v2/1795773366808@c7f46f0e7f4f3f3b-642465"
        ch, cb, rb = bs.ScreensMixin._teams_handle_variants(unenc)
        self.assertEqual(ch, canon)
        self.assertEqual(cb, base)
        self.assertEqual(rb, "teams-chat://19:fd611bccbd304dec9a785d32971ac96a@thread.v2/1795773366808")

        # 3. Unencoded + versionless
        unenc_verless = "teams-chat://19:fd611bccbd304dec9a785d32971ac96a@thread.v2/1795773366808"
        ch2, cb2, _ = bs.ScreensMixin._teams_handle_variants(unenc_verless)
        self.assertEqual((ch2, cb2), (base, base))

        # 4. Double-encoded
        dbl = "teams-chat://19%253Afd611bccbd304dec9a785d32971ac96a%2540thread.v2/1795773366808@c7f46f0e7f4f3f3b-642465"
        self.assertEqual(bs.ScreensMixin._teams_handle_variants(dbl)[:2], (canon, base))

        # 5. Teams channel with team_id / unencoded channel_id / msg_id@ver
        chan_unenc = "teams-channel://team-1/19:abc@thread.tacv2/1795773366808@v1"
        chan_canon = "teams-channel://team-1/19%3Aabc%40thread.tacv2/1795773366808@v1"
        self.assertEqual(bs.ScreensMixin._teams_handle_variants(chan_unenc)[0], chan_canon)

    def test_pg_teams_source_resolves_unencoded_and_superseded_handles_through_person_view(self) -> None:
        captured: dict = {}
        stored_handle = "teams-chat://19%3Afd611bccbd304dec9a785d32971ac96a%40thread.v2/1795773366808@c7f46f0e7f4f3f3b-642465"

        rishi = json.dumps({"id": "rishi-oid", "display_name": "Rishi"})
        at = datetime(2026, 11, 27, 9, 56, 6, tzinfo=timezone.utc)
        sec = timedelta(seconds=1)
        # the chat around it: three links Rishi posted seconds before (walk 12-01), then someone else
        chat = [(f"{stored_handle[:-6]}{n}", rishi, at - k * sec, text) for n, k, text in (
            ("01", 30, "https://portal.research.lu.se/en/publications/searchable-encrypted"),
            ("02", 28, "Encryption - AWS Prescriptive Guidance"),
            ("03", 10, "Cryptographic Storage - OWASP Cheat Sheet Series"))] + [
            (stored_handle, rishi, at, "Alex Morgan - Kindly go through these"),
            (stored_handle[:-6] + "05", json.dumps({"id": "alex-oid"}), at + 20 * sec, "Will do")]

        class FakeConn:
            def execute(self, sql, params):
                if "chat = %s" in sql:                      # the sender's turn (``message_turn``)
                    return SimpleNamespace(fetchall=lambda: list(chat))
                if "handle = ANY" in sql:
                    return SimpleNamespace(fetchall=lambda: [(stored_handle, "19:fd61@thread.v2", rishi, at)])
                captured["sql"] = sql
                captured["params"] = dict(params)
                return SimpleNamespace(fetchone=lambda: (
                    None, "Team chat", "Rishi", None, at,
                    "Alex Morgan - Kindly go through these",
                    ["Rishi", "Alex Morgan"], "group", stored_handle,
                ))

        class FakePool:
            def connection(self):
                class _Ctx:
                    def __enter__(self_inner):
                        return FakeConn()
                    def __exit__(self_inner, *exc):
                        return False
                return _Ctx()

        class FakeScreens(bs.ScreensMixin):
            doors = SimpleNamespace(get=lambda _r: (object(), "postgresql:///fake", {"plx.reader_teams": "{}"}))

        unenc_old = "teams-chat://19:fd611bccbd304dec9a785d32971ac96a@thread.v2/1795773366808@c7f46f0e7f4f3f3b-642301"
        with mock.patch("operating.page_reads.pool_for", return_value=FakePool()), \
             mock.patch("operating.ontology_tools_sql.scoped_read",
                        side_effect=lambda pg, door, fn, *a, **k: fn(pg)):
            sv = FakeScreens()._pg_teams_source(SimpleNamespace(key="r1"), unenc_old, 0)

        self.assertIsNotNone(sv)
        self.assertEqual(sv.title, "Team chat")
        self.assertIn("Kindly go through these", sv.text or "")
        self.assertIn("OWASP Cheat Sheet", sv.text or "")                 # the links "these" points at
        self.assertEqual([t.text[:10] for t in sv.turn],
                         ["https://po", "Encryption", "Cryptograp", "Alex Morga"])
        self.assertNotIn("Will do", sv.text or "")                         # another person's message
        self.assertEqual(
            captured["params"]["cb"],
            "teams-chat://19%3Afd611bccbd304dec9a785d32971ac96a%40thread.v2/1795773366808",
        )
        self.assertIn("handle = %(cb)s", captured["sql"])
        self.assertIn("handle >= %(cb_at)s AND handle < %(cb_hi)s", captured["sql"])

    def test_source_view_retries_canonical_teams_handle_on_view_source_miss(self) -> None:
        seen_handles: list[str] = []
        canon = "teams-chat://19%3Afd611bccbd304dec9a785d32971ac96a%40thread.v2/1795773366808@c7f46f0e7f4f3f3b-642465"
        unenc = "teams-chat://19:fd611bccbd304dec9a785d32971ac96a@thread.v2/1795773366808@c7f46f0e7f4f3f3b-642465"

        class FakeView:
            def source(self, handle, text_offset=0):
                seen_handles.append(handle)
                if handle != canon:
                    raise KeyError("citation_unresolvable_for_actor")
                return {"citation": canon, "title": "Rishi chat", "text": "Kindly go through these"}

        class FakeScreens(bs.ScreensMixin):
            doors = None
            agent_ask = None
            reads = SimpleNamespace(run=lambda _r, fn, timeout=0: fn(FakeView()))

        sv = FakeScreens()._source_view(SimpleNamespace(key="r1", session=SimpleNamespace()), unenc, 0)
        self.assertEqual(seen_handles, [unenc, canon])
        self.assertEqual(sv.title, "Rishi chat")

    def test_memory_graph_names_short_circuits_zero_excluded_guard(self) -> None:
        from operator_api import memory as mem
        clear_guard = SimpleNamespace(unavailable=None, count=0)
        with mock.patch("operator_api.feedback.exclusion", return_value=clear_guard), \
             mock.patch("integrations.graph_read.build_graph", side_effect=AssertionError("must not call Graph")):
            self.assertEqual(mem._graph_names(), frozenset())

    def test_memory_items_settles_cold_excluded_names_once_and_does_not_wait_after_failure(self) -> None:
        import time
        from operator_api import memory as mem

        class ClearGuard:
            unavailable = None
            count = 1
            _ids = frozenset({"11111111-1111-4111-8111-111111111111"})
            directory = {"u1@plx.example": "22222222-2222-4222-8222-222222222222"}
            internal = ("plx.example",)
            def is_excluded(self, who):
                return str(who).lower() in self._ids
            def identity_clear(self, who):
                return not self.is_excluded(who)

        # 1. Cold start where ExcludedNames finishes in ~40ms -> items() succeeds instead of returning []
        names = mem.ExcludedNames(read=lambda: (time.sleep(0.04), frozenset({"ola berg"}))[1],
                                  key=lambda: mem._list_key(ClearGuard()))
        executed: list[tuple] = []

        class FakeConn:
            def execute(self, sql, args=()):
                executed.append((sql, args))
                return SimpleNamespace(fetchall=lambda: [])
            def rollback(self):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                return False

        store = mem.Memory(lambda: FakeConn(), guard=ClearGuard, names=names, sync=True)
        reader = SimpleNamespace(
            key="employee:22222222-2222-4222-8222-222222222222",
            email="u1@plx.example",
            session=SimpleNamespace(
                identities=("22222222-2222-4222-8222-222222222222",),
                subject_oid="22222222-2222-4222-8222-222222222222",
                view_as=False,
                canary=False,
            ),
        )
        self.assertEqual(store.items(reader), [])
        self.assertIsNotNone(store._reading(reader))
        self.assertTrue(any("statement_timeout" in sql for sql, _ in executed))

        # 2. Failed read sets _at -> subsequent items() returns immediately without sleeping
        failing = mem.ExcludedNames(read=lambda: (_ for _ in ()).throw(RuntimeError("down")),
                                    key=lambda: mem._list_key(ClearGuard()))
        self.assertIsNone(failing.refresh())
        store_fail = mem.Memory(lambda: FakeConn(), guard=ClearGuard, names=failing, sync=True)
        t0 = time.monotonic()
        self.assertEqual(store_fail.items(reader), [])
        self.assertLess(time.monotonic() - t0, 0.15)
        self.assertIsNone(store_fail._reading(reader))

    def test_memory_decisions_coalesces_warm_and_wait_single_flight(self) -> None:
        import threading
        from operator_api import memory as mem

        started = threading.Event()
        release = threading.Event()
        calls: list[list[str]] = []

        def ask(_reader, handles):
            calls.append(list(handles))
            started.set()
            release.wait(2.0)
            return {h: None for h in handles}

        decisions = mem.Decisions(ask)
        reader = SimpleNamespace(key="employee:u1")
        decisions.warm(reader, ["api://po/1"])
        self.assertTrue(started.wait(1.0))

        got_holder: list[dict] = []
        t = threading.Thread(target=lambda: got_holder.append(dict(decisions.decider(reader, wait=True)(["api://po/1"]))))
        t.start()
        release.set()
        t.join(2.0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(got_holder, [{"api://po/1": None}])


if __name__ == "__main__":
    unittest.main()
