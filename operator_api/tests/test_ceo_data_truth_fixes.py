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
from operator_api import assist_routes as ar
from operator_api import backend_screens as bs
from operator_api import home_needs as hn
from operator_api import models as m
from operator_api import page_sql as ps
from operator_api import team_view as tv
from operator_api import trust


class Bug1LateBcOnlyPoTests(unittest.TestCase):
    def test_late_purchase_orders_count_bc_pilot_orders_unless_asked_not_to(self) -> None:
        # 12-02 left PO100109 (BC only, its BC purchase invoice INVOICETEST2) out as test data;
        # 12-04 the first measured run counted a BC pilot purchase order late and flagged it;
        # 12-09 one default for every measure's BC pilot records: ``bc_pilot`` is on, so the late
        # measure counts a pilot order and flags it by the record class; switched off, it leaves
        # them out and says how many. The reader's named choice; the measure never decides.
        pilot_out = f"{bc_pilot_po_sql()} IS NOT TRUE"
        where = measures.where_sql("late_purchase_orders")
        self.assertIn("verdict = 'late'", where)
        self.assertNotIn(pilot_out, where)
        said = measures.counted_as("late_purchase_orders", {"n__bc_pilot": 1}, "n")
        self.assertEqual([(x["parameter"], x["count"]) for x in said["left_out"]],
                         [("test_records", None)])
        self.assertEqual([(x["parameter"], x["count"]) for x in said["flagged"]],
                         [("bc_pilot", 1)])
        left_out = measures.counted_as("late_purchase_orders", {"n__bc_pilot": 1}, "n",
                                       {"bc_pilot": False})
        self.assertEqual([(x["parameter"], x["count"]) for x in left_out["left_out"]],
                         [("bc_pilot", 1), ("test_records", None)])
        self.assertEqual(left_out["flagged"], [])
        default_sql, _ = measures.statement("late_purchase_orders")
        self.assertNotIn(pilot_out, default_sql)
        off_sql, _ = measures.statement("late_purchase_orders", parameters={"bc_pilot": False})
        self.assertIn(pilot_out, off_sql)
        # the page reads name the view by an alias: the same where, read for it
        for name in ("late_po_count", "late_po_list", "late_po_suppliers"):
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

    def test_an_excluded_person_is_in_no_member_set_so_their_matters_count_nowhere(self) -> None:
        """Team's counts land only on the people shown (``gone``: hidden or excluded people are
        left out before ``merge_identities``): an excluded person, even one sharing a name or an
        address local part with a shown one, is no member of any row."""
        people = {
            "v1": {"name": "Vince Alton", "name_from": "teams", "addresses": ["vince@petrasoap.com"], "days": {}},
            "x1": {"name": "Vince Alton", "name_from": "teams", "addresses": ["vince@petrasoap.com"], "days": {}},
        }
        _merged, _counts, members = tv.merge_identities(people, {"v1"}, {}, ("petrasoap.com",))
        # ``enrich_from_pg`` maps matter owners through ``members`` only
        self.assertEqual(set(members), {"v1"})
        self.assertFalse(any("x1" in ms for ms in members.values()))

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
                if "FROM assist.matter_items" in sql:
                    # (owner, kind, open count): a message awaiting their act, a task, others
                    return FakeCur([("v1", "task", "", 3), ("v1", "promise", "", 200),
                                    ("v1", "wait", "", 40), ("v1", "conversation", "reply", 10),
                                    ("v1", "conversation", "ask_person", 7),
                                    ("v1", "conversation", "forward", 12),
                                    ("v1", "stale_task", "", 5),
                                    # an excluded/hidden person: not shown, so in no row
                                    ("x1", "conversation", "reply", 99)])
                if "FROM assist.person_closed" in sql:
                    return FakeCur([("v1", date(2026, 11, 29), "owner_acted", 20),
                                    ("v1", date(2026, 11, 29), "answered", 10),
                                    ("v1", date(2026, 11, 29), "aged_out", 500),
                                    ("v1", date(2026, 11, 29), "stale_aged_out", 300),
                                    ("v1", date(2026, 11, 29), "brand_new_code", 7),
                                    ("v1", date(2026, 10, 1), "kept", 10),
                                    ("x1", date(2026, 11, 29), "owner_acted", 99)])
                return FakeCur([])

        people = {"v1": {"name": "Vince Alton", "addresses": ["vince@petrasoap.com"], "days": {}}}
        with self.assertLogs("operator_api.team_view", level="WARNING") as said:
            _ep, ec, _ = tv.enrich_from_pg(FakePg(), people, {}, {"v1": frozenset({"v1"})},
                                           until=date(2026, 11, 30))
        self.assertEqual(ec["v1"]["tasks"], 3)
        # open items: promise 200 + wait 40 + the conversation to forward 12
        self.assertEqual(ec["v1"]["alerts"], 252)
        # awaiting reply: open conversations whose next act is a reply or asking a person
        self.assertEqual(ec["v1"]["awaiting_reply"], 17)
        # closed by the team: a person acted or an outcome was seen; never housekeeping
        self.assertEqual(ec["v1"]["alerts_closed"], 40)
        self.assertEqual(ec["v1"]["closed_on:2026-11-29"], 30)
        # an unknown reason code is not counted and is said
        self.assertIn("brand_new_code", "".join(said.output))
        # a person not shown on Team (excluded or hidden) lands in no row
        self.assertNotIn("x1", ec)
        self.assertEqual(set(ec), {"v1"})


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

    def test_assist_dedupe_collapses_legacy_queue_cards_by_thread_keys(self) -> None:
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

        # 2. A job's words no longer hide a matter (audit 12-08 F5: matching by shared words);
        # a job started from a card shows on that card by its key (``from_item``)
        self.assertNotIn("active_job_texts",
                         ar._dedupe_prepared_items.__code__.co_varnames)


if __name__ == "__main__":
    unittest.main()
