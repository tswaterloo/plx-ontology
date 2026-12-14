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
from operating import employee_permissions as ep
from operating import ops_health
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


class P02RoleVisibilityAndRoutingTests(unittest.TestCase):
    def test_insights_are_never_hidden_or_reordered_by_role(self) -> None:
        """Owner 12-08: every built-in a reader's scope admits is listed for them in the
        catalogue's order; their door (read as them) decides what each shows."""
        self.assertFalse(hasattr(ins, "_dept_filtered_specs"))
        self.assertFalse(hasattr(ins, "_ROLE_INSIGHT_PRIORITY"))

    def test_my_roles_never_guesses_a_role_from_the_org_chart(self) -> None:
        class FakeBackend(team_view.TeamViewMixin):
            def _team_file(self):
                return None
            def _my_oids(self, _reader):
                return ["vince@petrasoap.com"]

        reader = SimpleNamespace(key="vince@petrasoap.com", display_name="Vince Alton")
        with mock.patch.object(team_view, "snapshot",
                               return_value={"people": {"vince@petrasoap.com": {"roles": []}}}):
            self.assertEqual(FakeBackend().my_roles(reader), [])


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

    def test_assist_test_artifact_job_filter_and_sidebar_alignment(self) -> None:
        self.assertTrue(assist_jobs.is_test_job({"text": "Follow up", "origin": "test"}))
        self.assertFalse(assist_jobs.is_test_job({"text": "New Assist screen test", "origin": None}))
        self.assertFalse(assist_jobs.is_test_job({"text": "Follow up with Croda", "origin": "person"}))

        class FakeScreens(bs.ScreensMixin):
            def _held_good(self, key):   # the warm inbox is empty: the badge counts the jobs
                return ("ts", SimpleNamespace(items=[])) if key[2][0] == "assist_drafts" else None
            def assist_jobs(self, _reader):
                return {"jobs": [
                    {"text": "A smoke job", "origin": "test", "pieces": [{"status": "prepared", "decision": None}]},
                    {"text": "Follow up with Croda", "pieces": [{"status": "prepared", "decision": None}]},
                ]}

        _, assist_ready = FakeScreens()._cached_sidebar_counts(SimpleNamespace(key="r1", mode="dev"))
        self.assertEqual(assist_ready, 1)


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
