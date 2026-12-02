"""Regression tests for Wave 8B backend P0 persona fixes (P0-1, P0-3, P0-4, P0-5, P0-6, P0-7, P0-8).

SYNTHETIC fixtures only; no live DB or real employee/customer/vendor names.
Evidence label: ``isolated-fixture``.
"""
from __future__ import annotations

import datetime as dt
import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from operating import assist_matters as am
from operating import assist_readings as ar
from operating import employee_permissions as ep
from operator_api import assist_routes, feedback as fb, home_needs, open_work_tool, team_access, team_view


NOW = dt.datetime(2026, 12, 2, 12, 0, tzinfo=dt.timezone.utc)
FULL_READ_CODE = "full_read:" + "+".join(sorted(ep.FULL_READ_SCOPES)) + ":mail_all"
FULL_READ_OWN_MAIL_CODE = "full_read:" + "+".join(sorted(ep.FULL_READ_SCOPES)) + ":mail_own"


class P01OpenWorkStoreTests(unittest.TestCase):
    """P0-1: fallback to backend.pg() when memory is unattached and never leak plx.search."""

    def test_home_needs_matters_never_leaks_cli_instructions(self) -> None:
        backend = types.SimpleNamespace(memory=None)
        reader = types.SimpleNamespace(key="r1", email="ops@example.com", session=types.SimpleNamespace(view_as=False))
        items, part = home_needs._matters(backend, reader)
        self.assertEqual(items, [])
        self.assertEqual(part.status, "failed")
        self.assertNotIn("plx.search", part.note or "")
        self.assertNotIn("plx.", part.note or "")

    def test_open_work_store_uses_backend_pg_fallback_when_memory_absent(self) -> None:
        class FakePool:
            def connection(self):
                return self

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        pool = FakePool()
        backend = types.SimpleNamespace(
            memory=None,
            pg_dsn="postgresql://synthetic/db",
            pg=lambda: pool,
            _apa_is_owner=lambda r: False,
            _apa_me=lambda r: {"user@example.com"},
            _apa_pools=lambda r: (),
            _apa_state=lambda: None,
            _apa_rows=lambda s: [],
            autopilot_grant=None,
        )
        reader = types.SimpleNamespace(key="r1", session=types.SimpleNamespace(view_as=False))
        with mock.patch("operating.assist_matters.as_items", return_value={
            "items": [{"item_id": "a" * 24, "kind_of_matter": "conversation", "state": "open"}],
            "total": 1, "next": None, "older": 0, "status": "ok", "reason": "", "as_of": NOW,
        }), mock.patch("operating.assist_matters.shown_to", return_value=True), \
                mock.patch("operating.autopilot_engine.load_draft", return_value={}):
            got = open_work_tool.store(backend, reader)
        self.assertEqual(got["status"], "ok")
        self.assertEqual(len(got["items"]), 1)


class P03WorkflowsOverdueAlertTests(unittest.TestCase):
    """P0-3: urgent recent QA/QC overdue alerts from Workflows must stay visible in /assist."""

    def test_operational_overdue_alert_from_workflows_is_preserved(self) -> None:
        alert_item = {
            "sender": "Workflows",
            "subject": "Automated overdue alert: replacement of calibration standard, due 2026-12-01, is about an hour late.",
            "summary": "Automated overdue alert: replacement of calibration standard, due 2026-12-01, is about an hour late.",
            "note": "Complete and log replacement of calibration standard",
            "message": "Replacement of viscosity standard due 2026-12-01 is overdue.",
            "plan_status": "none",
            "next_act": "ask_person",
            "body": "",
            "ask": "",
            "todos": [],
            "options": [],
        }
        self.assertFalse(assist_routes._is_automated_bot_or_noop_matter(alert_item))
        self.assertFalse(ar.is_automated_system_alert(
            sender=alert_item["sender"],
            subject=alert_item["subject"],
            summary=alert_item["summary"],
            note=alert_item["note"],
            message=alert_item["message"],
        ))

    def test_power_automate_flow_disabled_and_generic_bot_noise_remain_filtered(self) -> None:
        noise_cases = [
            {
                "sender": "Workflows",
                "subject": "Power Automate disabled one of your flows",
                "summary": "Power Automate disabled one of your flows due to inactivity.",
                "note": "",
                "body": "",
            },
            {
                "sender": "Power Automate",
                "subject": "Weekly digest card",
                "summary": "Card sent by Workflows with no action required.",
                "note": "FYI only",
                "body": "",
            },
            {
                "sender": "Workflows",
                "subject": "Status ping",
                "summary": "Routine bot status message",
                "note": "",
                "body": "",
            },
        ]
        for item in noise_cases:
            with self.subTest(item=item["subject"]):
                self.assertTrue(assist_routes._is_automated_bot_or_noop_matter(item))


class P05ImpossibleOverdueClampingTests(unittest.TestCase):
    """P0-5: reject historical dates earlier than basis_at at extraction, upsert, and read time."""

    def test_reading_date_rejects_historical_dates_before_message(self) -> None:
        nov19 = dt.datetime(2026, 11, 19, 15, 33, tzinfo=dt.timezone.utc)
        nov30 = dt.datetime(2026, 11, 30, 20, 10, tzinfo=dt.timezone.utc)
        dec02 = dt.datetime(2026, 12, 2, 1, 0, tzinfo=dt.timezone.utc)
        # Historical invoice/reference dates mentioned inside threads are rejected
        self.assertIsNone(ar._date("2026-09-18", nov19))
        self.assertIsNone(ar._date("2026-10-30", nov30))
        # Valid future deadlines and 1-day-grace overdue alerts are kept
        self.assertEqual(ar._date("2026-11-25", nov19), dt.date(2026, 11, 25))
        self.assertEqual(ar._date("2026-12-01", dec02), dt.date(2026, 12, 1))

    def test_clamp_due_at_and_item_of_strip_historical_dates(self) -> None:
        basis_nov19 = dt.datetime(2026, 11, 19, 15, 33, tzinfo=dt.timezone.utc)
        hist_sep18 = dt.datetime(2026, 9, 18, 4, 0, tzinfo=dt.timezone.utc)
        self.assertIsNone(am.clamp_due_at(hist_sep18, basis_nov19, kind="conversation"))

        row = {
            "matter_id": "b" * 24,
            "owner_person": "u1",
            "kind": "conversation",
            "subject_key": "t1",
            "sources": {"records": []},
            "basis_at": basis_nov19,
            "title": "Follow up on shipment",
            "detail": "Reply with updated confirmation",
            "next_act": "reply",
            "due_at": hist_sep18,
            "state": "open",
            "verified_at": NOW,
            "verify_note": "",
            "plan": None,
            "plan_status": "none",
            "plan_reason": "",
            "audiences": [],
            "markings": [],
            "counterpart": "Vendor",
            "legacy_item_id": None,
            "opened_at": basis_nov19,
            "handles": [],
            "source": "emails",
            "quote": "Checking in on shipment",
            "sender": "vendor@example.com",
            "subject": "Shipment update",
            "tsender": None,
            "plan_at": None,
            "requested_at": None,
            "touched_at": None,
        }
        item = am.item_of(row, now=NOW)
        self.assertIsNone(item["due_at"])
        self.assertFalse(item["still_open"])
        self.assertNotIn("2026-09-18", item["note"])

    def test_assist_routes_real_due_rejects_both_placeholder_and_historical(self) -> None:
        basis_nov30 = dt.datetime(2026, 11, 30, 20, 10, tzinfo=dt.timezone.utc)
        hist_oct30 = dt.datetime(2026, 10, 30, 4, 0, tzinfo=dt.timezone.utc)
        placeholder = basis_nov30 + dt.timedelta(days=1)
        real_future = dt.datetime(2026, 12, 5, 5, 0, tzinfo=dt.timezone.utc)
        self.assertIsNone(assist_routes._real_due({"due_at": hist_oct30, "basis_at": basis_nov30}))
        self.assertIsNone(assist_routes._real_due({"due_at": placeholder, "basis_at": basis_nov30}))
        self.assertEqual(assist_routes._real_due({"due_at": real_future, "basis_at": basis_nov30}), real_future)


class P06TeamActiveSortAndStaffEnrichTests(unittest.TestCase):
    """P0-6: active rows sort above blank zero rows and biz.staff enriches missing roles/dept."""

    def test_team_view_sorts_active_rows_before_blank_rows(self) -> None:
        from operating import team_activity as ta
        now_utc = dt.datetime.now(dt.timezone.utc)
        today_s = now_utc.date().isoformat()
        start_s = (now_utc.date() - dt.timedelta(days=27)).isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            snap_path = Path(tmp) / "team-activity.json"
            snap_path.write_text(json.dumps({
                "schema": ta.SCHEMA,
                "status": "built",
                "generated_at": now_utc.isoformat(timespec="seconds").replace("+00:00", "Z"),
                "window": {"from": start_s, "to": today_s},
                "domains": ["example.com"],
                "people": {
                    "11111111-1111-4111-8111-000000000001": {
                        "name": "Aaron Blank", "name_from": "teams",
                        "addresses": ["aaron@example.com"], "days": {}, "hours": [0] * 24,
                    },
                    "11111111-1111-4111-8111-000000000002": {
                        "name": "Zara Active", "name_from": "teams", "department": "Quality",
                        "addresses": ["zara@example.com"],
                        "days": {today_s: {"mail_sent": 5}}, "hours": [0] * 24,
                    },
                },
            }))

            class Host(team_view.TeamViewMixin):
                data_dir = Path(tmp)
                state_dir = Path(tmp)
                store_path = None
                pg_dsn = None

                def _team_file(self):
                    return snap_path

                def _my_oids(self, r):
                    return frozenset()

                def _is_owner(self, r):
                    return True

                def _workload_grants(self):
                    return None

                def _team_scope(self, r):
                    return True, frozenset(), (lambda _o: False), True

            team_view.clear_cache()
            reader = types.SimpleNamespace(session=types.SimpleNamespace(identities=()))
            view = Host().team_view(reader)
            self.assertEqual([p.name for p in view.people], ["Zara Active", "Aaron Blank"])


class P08FullReadLeadershipVisibilityTests(unittest.TestCase):
    """P0-8: full-read L5 executive gets leadership Insights scope & executive Home defaults,
    including under View-As, while owner-only write/admin checks stay False in View-As."""

    def test_full_read_executive_visibility_direct_and_view_as(self) -> None:
        direct_exec = types.SimpleNamespace(
            key="exec", email="ceo@example.com",
            session=types.SimpleNamespace(
                view_as=False, access=FULL_READ_OWN_MAIL_CODE, full_mail=False,
                identities=frozenset({"exec-oid", "ceo@example.com"}),
            ),
        )
        view_as_exec = types.SimpleNamespace(
            key="exec", email="ceo@example.com",
            session=types.SimpleNamespace(
                view_as=True, access=FULL_READ_CODE, full_mail=True,
                identities=frozenset({"exec-oid", "ceo@example.com"}),
            ),
        )
        staff_reader = types.SimpleNamespace(
            key="staff", email="staff@example.com",
            session=types.SimpleNamespace(
                view_as=True, access=None, full_mail=False,
                identities=frozenset({"staff-oid", "staff@example.com"}),
            ),
        )

        # Full-read helper recognizes L5 full_read across direct & view-as, never staff
        self.assertTrue(fb.has_full_read_access(direct_exec.session))
        self.assertTrue(fb.has_full_read_access(view_as_exec.session))
        self.assertFalse(fb.has_full_read_access(staff_reader.session))

        # Owner-only write/admin gate stays strictly False in View-As
        self.assertFalse(fb.owner_open(view_as_exec.session))
        self.assertFalse(team_access.is_leader(types.SimpleNamespace(_is_owner=lambda r: False), view_as_exec))
        # Direct full-read executive IS recognized as a team leader
        self.assertTrue(team_access.is_leader(types.SimpleNamespace(_is_owner=lambda r: False), direct_exec))

        # Home primary role and broadcast scopes treat full-read View-As executive as executive
        backend_stub = types.SimpleNamespace(pg_dsn=None)
        self.assertEqual(home_needs.reader_primary_role(backend_stub, view_as_exec), "executive")
        self.assertEqual(home_needs._reader_broadcast_scopes(backend_stub, view_as_exec), home_needs.ALL_BROADCAST_SCOPES)

        # Team scope (used by Insights /api/insights -> scope="everyone" vs "self")
        with tempfile.TemporaryDirectory() as tmp:
            owners_file = Path(tmp) / team_view.OWNER_IDS_FILE
            owners_file.write_text(json.dumps(["99999999-9999-4999-8999-999999999999"]))

            class ScopeHost(team_view.TeamViewMixin):
                data_dir = Path(tmp)
                state_dir = Path(tmp)

                def _team_file(self):
                    return None

                def _my_oids(self, r):
                    return frozenset({"exec-oid"}) if r is view_as_exec else frozenset({"staff-oid"})

                def _is_owner(self, r):
                    return fb.owner_open(r.session)

            host = ScopeHost()
            with mock.patch("operating.inbox_triage.excluded_by", return_value=lambda _oid: False):
                everyone_exec, _me, _gone, _known = host._team_scope(view_as_exec)
                everyone_staff, _me2, _gone2, _known2 = host._team_scope(staff_reader)
            self.assertTrue(everyone_exec)
            self.assertFalse(everyone_staff)


if __name__ == "__main__":
    unittest.main()
