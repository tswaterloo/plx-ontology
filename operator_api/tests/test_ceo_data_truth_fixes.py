"""Targeted unit tests for the 6 CEO data-truth fixes across Home, Team, Data Health, and Assist."""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta, timezone
import json
import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

from operating import measures
from operating import page_reads as pr
from operating.po_pilot import bc_pilot_po_sql
from operating.pg import alerts
from operator_api import assist_routes as ar
from operator_api import backend_screens as bs
from operator_api import home_needs as hn
from operator_api import models as m
from operator_api import page_sql as ps
from operator_api import team_view as tv
from operator_api import trust


class Bug1LateBcOnlyPoTests(unittest.TestCase):
    def test_late_purchase_orders_leave_bc_pilot_orders_out_and_say_them(self) -> None:
        # 12-02 left PO100109 (BC only, its BC purchase invoice INVOICETEST2) out as test data;
        # 12-04 the first measured run counted a BC pilot purchase order late and flagged it;
        # 12-05 (988c024dc9) one default for every measure's BC pilot records: ``bc_pilot`` is
        # off, so the late measure leaves a pilot order out by the record class and says how
        # many it left out; switched on, it counts them in and flags them. The measure decides.
        pilot_out = f"{bc_pilot_po_sql()} IS NOT TRUE"
        where = measures.where_sql("late_purchase_orders")
        self.assertIn("verdict = 'late'", where)
        self.assertIn(pilot_out, where)
        said = measures.counted_as("late_purchase_orders", {"n__bc_pilot": 1}, "n")
        self.assertEqual([(x["parameter"], x["count"]) for x in said["left_out"]],
                         [("bc_pilot", 1), ("test_records", None)])
        self.assertEqual(said["flagged"], [])
        counted_in = measures.counted_as("late_purchase_orders", {"n__bc_pilot": 1}, "n",
                                         {"bc_pilot": True})
        self.assertEqual([(x["parameter"], x["count"]) for x in counted_in["flagged"]],
                         [("bc_pilot", 1)])
        self.assertNotIn("bc_pilot", [x["parameter"] for x in counted_in["left_out"]])
        default_sql, _ = measures.statement("late_purchase_orders")
        self.assertIn(pilot_out, default_sql)
        counted_sql, _ = measures.statement("late_purchase_orders", parameters={"bc_pilot": True})
        self.assertNotIn(pilot_out, counted_sql)
        # the rule and the page reads name the view by an alias: the same where, read for it
        self.assertIn(measures.where_sql("late_purchase_orders", alias="r"),
                      alerts.RULES["po_late"].select)
        for name in ("alerts_late_po_count", "alerts_late_po_list", "alerts_late_po_suppliers"):
            self.assertIn(measures.where_sql("late_purchase_orders", alias="p"),
                          pr.QUERIES[name].sql, name)
        # a late order's live days_late is the view's (the list decides which orders show)
        self.assertEqual(
            ps._purchase_order_live_days_late({
                "status": "open", "verdict": "late", "source_systems": "bc", "days_late": 138,
            }),
            138,
        )


class Bug2CustomerPreviewCurrencyReconciliationTests(unittest.TestCase):
    def test_reconcile_party_source_fields_aligns_portal_preview_with_authoritative_biz_customer(self) -> None:
        raw_portal = {
            "code": "DIST-SOAPB11",
            "erp_code": "SOAPB11",
            "name": "Soapbox Soaps, LLC",
            "currency": "CAD",
            "business_line": "DISTRIBUTION",
        }
        reconciled = bs.ScreensMixin._reconcile_party_source_fields(
            raw_portal,
            auth_code="SOAPB11",
            auth_codes="portal:SOAPB11, sage:SOAPB11",
            auth_currency="USD",
        )
        self.assertEqual(reconciled["currency"], "USD")
        self.assertEqual(reconciled["code"], "SOAPB11")
        self.assertEqual(reconciled["codes"], "portal:SOAPB11, sage:SOAPB11")
        self.assertEqual(reconciled["erp_code"], "SOAPB11")


class Bug3WaitingNoSelfNudgeTests(unittest.TestCase):
    def test_waiting_items_extract_real_counterpart_and_never_nudge_signed_in_reader(self) -> None:
        reader_full = SimpleNamespace(display_name="Alex Morgan", email="alex@example.com", session=None)
        reader_email_only = SimpleNamespace(display_name="", email="alex@example.com", session=None)

        cases = [
            (
                "Waiting for Vince and Ricardo to provide the listed data, tables, and access",
                "Vince and Ricardo to provide the listed data, tables, and access",
                "",
                "Vince and Ricardo",
                "Waiting on Vince and Ricardo",
            ),
            (
                "Waiting for Stephen's answers on key access, transit and address",
                "Stephen's answers on key access, transit and address",
                "",
                "Stephen",
                "Waiting on Stephen",
            ),
            (
                "Waiting for Ricardo: Portal write endpoints and key in staging",
                "Ricardo: Portal write endpoints and key in staging",
                "Ricardo",
                "Ricardo",
                "Waiting on Ricardo",
            ),
            (
                "Waiting for confirmation on staging deploy",
                "Need confirmation on staging deploy",
                "",
                None,
                "Waiting on reply",
            ),
        ]
        for reader in (reader_full, reader_email_only):
            for subject, detail, cp, want_person, want_label in cases:
                it = hn._matter_item(
                    {
                        "item_id": "m-wait",
                        "kind_of_matter": "wait",
                        "channel": "teams",
                        "subject": subject,
                        "summary": detail,
                        "note": detail,
                        "sender": "Alex Morgan",
                        "counterpart": cp,
                        "next_act": "ask_person",
                    },
                    reader=reader,
                )
                self.assertNotEqual(it.person, "Alex Morgan")
                self.assertEqual(it.person, want_person, subject)
                self.assertEqual(it.action_label, want_label, subject)


class Bug4PricingAlertActionAndSectionTests(unittest.TestCase):
    def test_pricing_alerts_use_review_pricing_cta_distinct_from_demand_drop_checkin(self) -> None:
        def _brief(event_type: str, alert_kind: str, summary: str) -> m.BriefingItem:
            return m.BriefingItem(
                id=f"id-{event_type}",
                rank=1,
                new_since_visit=False,
                new_this_generation=False,
                event_type=event_type,
                alert_kind=alert_kind,
                section="financials",
                label=event_type,
                subject_label="Soapbox Soaps, LLC",
                summary=summary,
                object_id="Customer:portal:1",
                object_type="Customer",
                open_url="/account?kind=customer&h=c1",
                next_action=m.NextAction(rule=event_type, text="Check pricing."),
            )

        for et, ak in (
            ("price_below_cost", "margin_loss"),
            ("price_below_typical", "price_exception"),
            ("negative_margin", "margin_loss"),
            ("customer_price_drop", "price_exception"),
        ):
            item = hn._alert_item(_brief(et, ak, "Soapbox Soaps paid 94% of cost for Gallons."))
            self.assertEqual(item.section, "pricing", et)
            self.assertEqual(item.alert_kind, et, et)
            self.assertEqual(item.action_label, "Review pricing", et)
            self.assertNotEqual(item.action_label, "Draft a check-in", et)

        demand = hn._alert_item(_brief("customer_demand_drop", "demand_drop", "Orders down 40%: $5,000 CAD vs $10,000 CAD."))
        self.assertEqual(demand.action_label, "Draft a check-in")


class Bug5TeamDuplicatesAndAlertsVsTasksTests(unittest.TestCase):
    def test_merge_identities_collapses_calendar_brand_role_and_b2b_guest_duplicates(self) -> None:
        domains = ("petrasoap.com", "petrasoap.onmicrosoft.com", "1hourafter.com", "dignitasdigital.com")

        def mk(name: str, src: str, addrs: list[str], dept: str | None = None) -> dict:
            return {
                "name": name, "name_from": src, "addresses": addrs, "roles": [],
                "department": dept, "days": {"2026-11-28": {"mail_sent": 2}},
                "hours": [1] + [0] * 23, "group_address": False, "with": {},
                "reply": {"7": None, "28": 10}, "reply_n": {"7": 0, "28": 1}, "reply_weeks": {},
            }

        people = {
            "v1": mk("Vince Alton", "teams", ["vince@petrasoap.com"], "IT"),
            "v2": mk("Vince Alton", "calendar", ["vince@1hourafter.com"]),
            "g1": mk("Greg Mitchell", "teams", ["greg.m@petrasoap.com"], "Marketing"),
            "g2": mk("Greg Mitchell", "calendar", ["greg@1hourafter.com"]),
            "r1": mk("Roshanthy Nicholas", "calendar", ["roshanthy@petrasoap.com"], "Finance"),
            "r2": mk("Roshanthy Nicholas AP", "calendar", ["ap@petrasoap.com"], "Finance"),
            "ri1": mk("Rishi", "teams", ["rishi@petrasoap.com"], "Software"),
            "ri2": mk("Rishi Rais", "calendar", ["rishi@dignitasdigital.com", "rishi_dignitasdigital.com#ext#@petrasoap.onmicrosoft.com"]),
            "la1": mk("Laura Abate", "teams", ["laura.a@petrasoap.com"], "QA/QC"),
            "la2": mk("Laura Garrido", "calendar", ["laura@petrasoap.com"], "IT"),
        }
        merged, _counts, members = tv.merge_identities(people, list(people), {}, domains)
        self.assertEqual(members["v1"], frozenset({"v1", "v2"}))
        self.assertEqual(members["g1"], frozenset({"g1", "g2"}))
        self.assertEqual(members["r1"], frozenset({"r1", "r2"}))
        self.assertEqual(merged["r1"]["name"], "Roshanthy Nicholas")
        self.assertEqual(members["ri1"], frozenset({"ri1", "ri2"}))
        self.assertEqual(merged["ri1"]["name"], "Rishi Rais")
        # Distinct people sharing only first name stay separate
        self.assertEqual(members["la1"], frozenset({"la1"}))
        self.assertEqual(members["la2"], frozenset({"la2"}))

    def test_enrich_from_pg_separates_open_tasks_from_non_task_alerts(self) -> None:
        class FakeCur:
            def __init__(self, rows):
                self._rows = rows
            def fetchone(self):
                return self._rows[0] if self._rows else None
            def fetchall(self):
                return list(self._rows)

        class FakePg:
            def execute(self, sql, params=None):
                if "to_regclass('assist.actions')" in sql or "to_regclass('biz.meetings')" in sql:
                    return FakeCur([(False,)])
                if "to_regclass('assist.matters')" in sql:
                    return FakeCur([(True,)])
                if "FROM assist.matters" in sql:
                    # (owner, open_tasks, open_alerts, closed_14d)
                    return FakeCur([("v1", 3, 252, 40)])
                return FakeCur([])

        people = {"v1": {"name": "Vince Alton", "addresses": ["vince@petrasoap.com"], "days": {}}}
        _ep, ec, _ = tv.enrich_from_pg(FakePg(), people, {}, {"v1": frozenset({"v1"})}, until=date(2026, 11, 30))
        self.assertEqual(ec["v1"]["tasks"], 3)
        self.assertEqual(ec["v1"]["alerts"], 252)
        self.assertEqual(ec["v1"]["alerts_closed"], 40)


class Bug6DataHealthAndAssistDedupeBadgeTests(unittest.TestCase):
    def test_data_health_marks_calendar_and_planner_failed_when_meetings_capture_fails(self) -> None:
        now = datetime(2026, 11, 30, 23, 0, tzinfo=timezone.utc)
        iso = lambda mins: (now - timedelta(minutes=mins)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / "host").mkdir()
            db = state / "host" / "host.sqlite"
            conn = sqlite3.connect(db)
            conn.execute(
                "CREATE TABLE source_state (source TEXT, configured INT, captured_at TEXT, error TEXT, attempted_at TEXT)"
            )
            conn.executemany(
                "INSERT INTO source_state VALUES (?, 1, ?, ?, ?)",
                [
                    ("portal", iso(5), None, iso(5)),
                    ("meetings", iso(90), "MeetingsCaptureError", iso(10)),
                ],
            )
            conn.commit()
            conn.close()

            from integrations import capture_meetings
            mstore = state / capture_meetings.STORE_DIR / capture_meetings.DB_FILE
            mstore.parent.mkdir(parents=True)
            mconn = sqlite3.connect(mstore)
            mconn.execute("CREATE TABLE runs (kind TEXT, state TEXT, finished_at TEXT, reason TEXT)")
            mconn.executemany(
                "INSERT INTO runs VALUES (?, 'complete', ?, '')",
                [("calendar_event", iso(90)), ("planner_tasks", iso(90))],
            )
            mconn.commit()
            mconn.close()

            fake_backend = SimpleNamespace(
                state_dir=state,
                freshness=lambda: m.Freshness(sources=[
                    m.FreshnessSource(system="Portal", as_of=iso(5), capture="complete", stale=False),
                ]),
            )
            with mock.patch("operator_api.trust.served_reads", return_value=None):
                rows = {r.system: r for r in trust.freshness(fake_backend, now=now)}
            self.assertFalse(rows["Portal"].stale)
            for sys_name in ("Calendar", "Planner"):
                self.assertTrue(rows[sys_name].stale, sys_name)
                self.assertEqual(rows[sys_name].capture, "failed", sys_name)
                self.assertIn("Meetings", rows[sys_name].state_words, sys_name)

    def test_cached_sidebar_counts_reads_three_tuple_assist_drafts_cache_key(self) -> None:
        drafts = SimpleNamespace(items=[
            SimpleNamespace(kind="reply"),
            SimpleNamespace(kind="your_call"),
            SimpleNamespace(kind="todo"),
        ])

        class FakeScreens(bs.ScreensMixin):
            def _held_good(self, key):
                if key[2] == ("assist_drafts", False, "mine"):
                    return ("ts", drafts)
                return None

            def assist_jobs(self, _reader):
                return {"jobs": [{"pieces": [{"status": "prepared", "decision": None}]}]}

        _home, assist_ready = FakeScreens()._cached_sidebar_counts(SimpleNamespace(key="r1", mode="dev"))
        # Sidebar Assist badge is the app's: the prepared undecided job plus the inbox's
        # reply and your-call items (not the todo), read from the kept "mine" inbox.
        self.assertEqual(assist_ready, 3)

    def test_assist_dedupe_collapses_legacy_queue_and_active_prepared_job_duplicates(self) -> None:
        rishi_matter = m.AutopilotPrepared(
            item_id="a8b765b2bcff88244e449e4f",
            sender="Rishi",
            channel="teams",
            subject="Rishi asks Alex to go through the encryption guidance references he shared in the team chat.",
            summary="Review the shared encryption guidance references.",
            kind="reply",
            created_at="2026-11-27T09:56:06+00:00",
        )
        rishi_legacy = m.AutopilotPrepared(
            item_id="ap_608491633355841cc8980ae2",
            sender="Rishi",
            channel="teams",
            subject='Prepared for you: Rishi is waiting on a reply: "Alex Morgan - Kindly go through these"',
            summary="Reply to Rishi in team chat.",
            kind="todo",
            created_at="2026-11-27T09:58:33+00:00",
        )
        vince_matter = m.AutopilotPrepared(
            item_id="4cba45149c6bc1e86e14be3b",
            sender="taylorvalton@gmail.com",
            channel="mail",
            subject="Workbench instant Teams updates: notification endpoint setup",
            summary="Vince explains the Workbench Teams notification endpoint steps and asks Alex to build it.",
            kind="reply",
            created_at="2026-11-25T18:10:29+00:00",
        )
        vince_legacy = m.AutopilotPrepared(
            item_id="ap_07a93fc0c1e1a31f4508409a",
            sender="Vince",
            channel="mail",
            subject="Prepared for you: Vince asks Alex to build the Workbench /graph/notify endpoint",
            summary="Build the Workbench /graph/notify endpoint and send URL and subscription IDs.",
            kind="todo",
            created_at="2026-11-25T18:17:37+00:00",
        )
        keys = {
            rishi_matter.item_id: ar._thread_keys_from_handles(
                ["teams-chat://19%3Afd611bccbd304dec9a785d32971ac96a%40thread.v2/1795773366808@c7f4-642465"],
                "19:fd611bccbd304dec9a785d32971ac96a@thread.v2",
            ),
            rishi_legacy.item_id: ar._thread_keys_from_handles(
                ["teams-chat://19%3Afd611bccbd304dec9a785d32971ac96a%40thread.v2/1795773366808@c7f4-642301"],
            ),
            vince_matter.item_id: ar._thread_keys_from_handles(
                ["graph-mail://box/AAk123@ver1"],
            ),
            vince_legacy.item_id: ar._thread_keys_from_handles(
                ["graph-mail://box/AAk123@ver1"],
            ),
        }

        # 1. Without an active prepared job: legacy ap_... duplicates collapse into their matters (2 total, not 4).
        deduped = ar._dedupe_prepared_items(
            [rishi_legacy, rishi_matter, vince_legacy, vince_matter],
            item_thread_keys=keys,
        )
        self.assertEqual([i.item_id for i in deduped], [rishi_matter.item_id, vince_matter.item_id])

        # 2. With an active prepared Assist job for Rishi's request: neither Rishi matter nor Rishi legacy ap_... duplicates it.
        active_jobs = [
            "Draft the reply: Rishi asks Alex to go through the encryption guidance references he shared in the team chat."
        ]
        deduped_with_job = ar._dedupe_prepared_items(
            [rishi_legacy, rishi_matter, vince_legacy, vince_matter],
            item_thread_keys=keys,
            active_job_texts=active_jobs,
        )
        self.assertEqual([i.item_id for i in deduped_with_job], [vince_matter.item_id])


if __name__ == "__main__":
    unittest.main()
