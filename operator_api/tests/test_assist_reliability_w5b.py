"""Unit tests for Wave 5B Assist reliability (P1-3) and record section speed (P2-3)."""
from __future__ import annotations

import datetime as dt
import os
from types import SimpleNamespace
import unittest
from unittest import mock

from operating import assist_matters as am
from operator_api import assist_routes, backend as be, backend_common, models as m, plan_section_door


class AssistStoreReliabilityTests(unittest.TestCase):
    """P1-3: Assist store timeout never poisons kept pages, door falls back, PG released early."""

    def test_is_unservable_page_flags_transient_assist_timeout_but_allows_real_stale_list(self) -> None:
        timed_out = m.AutopilotDrafts(
            items=[],
            status="stale",
            stale_since=None,
            reason="The Assist store timed out; please try again shortly.",
        )
        busy = m.AutopilotDrafts(
            items=[],
            status="stale",
            stale_since=None,
            reason="The Assist store is still being read; please try again shortly.",
        )
        self.assertTrue(backend_common.is_unservable_page(timed_out))
        self.assertTrue(backend_common.is_unservable_page(busy))

        # A legitimate stale-cycle list has a heartbeat timestamp in stale_since
        real_stale = m.AutopilotDrafts(
            items=[],
            status="stale",
            stale_since="2026-12-03T06:00:00+00:00",
            reason="the matters were last re-checked 2026-12-03T06:00:00+00:00",
        )
        ok_list = m.AutopilotDrafts(items=[], status="ok", reason="")
        self.assertFalse(backend_common.is_unservable_page(real_stale))
        self.assertFalse(backend_common.is_unservable_page(ok_list))

    def test_door_falls_back_to_reads_pool_when_access_worker_times_out(self) -> None:
        class _TimedOutWorker:
            def __init__(self) -> None:
                self.stopped = SimpleNamespace(is_set=lambda: False)
                self.timeouts: list[float] = []

            def run(self, _reader, _job, *, timeout: float = 0.0, priority: int = 0):
                self.timeouts.append(timeout)
                raise TimeoutError("access_worker_busy")

        class _ReadsPool:
            def __init__(self) -> None:
                self.calls = 0

            def run(self, _reader, job, *, timeout: float = 0.0):
                self.calls += 1
                view = SimpleNamespace(
                    _request=lambda: mock.MagicMock(__enter__=lambda s: None, __exit__=lambda s, *a: False),
                    access=SimpleNamespace(
                        grant=lambda: (lambda a: a in {"mail:user-1"}, frozenset()),
                        decide=lambda handles: {h: None for h in handles},
                    ),
                )
                return job(view)

        access_worker = _TimedOutWorker()
        reads = _ReadsPool()
        fake_backend = SimpleNamespace(access_worker=access_worker, reads=reads, autopilot_grant=None)
        fake_reader = SimpleNamespace(key="reader-1", mode="dev", session=SimpleNamespace(view_as=False))
        door = assist_routes._door(fake_backend, fake_reader)
        allowed = door([
            {"item_id": "a" * 24, "audiences": ["mail:user-1"], "markings": [], "citations": ["graph-mail://m/1"]},
        ])
        self.assertEqual(allowed, {"a" * 24})
        self.assertEqual(access_worker.timeouts, [30.0])
        self.assertEqual(reads.calls, 1)

    def test_as_items_releases_pg_connection_before_running_door(self) -> None:
        events: list[str] = []
        now = dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.timezone.utc)

        class _FakeCursor:
            def __init__(self, cols, rows):
                self.description = [SimpleNamespace(name=c) for c in cols]
                self._rows = rows

            def fetchall(self):
                return list(self._rows)

            def fetchone(self):
                return self._rows[0] if self._rows else None

        class _FakePG:
            def execute(self, sql, params=None):
                s = str(sql)
                if "assist.matters_heartbeat" in s:
                    events.append("heartbeat")
                    return _FakeCursor(["last_cycle_at"], [(now,)])
                if "FROM assist.matter_items" in s or "matter_id" in s:
                    events.append("items_sql")
                    cols = [
                        "matter_id", "owner_person", "kind", "subject_key", "sources",
                        "basis_at", "title", "detail", "next_act", "due_at", "state",
                        "verified_at", "verify_note", "plan", "plan_status", "plan_reason",
                        "audiences", "markings", "counterpart", "legacy_item_id",
                        "opened_at", "handles", "source", "quote", "sender", "subject",
                        "tsender", "plan_at", "requested_at", "touched_at",
                        "mail_handle_groups",
                    ]
                    row = (
                        "b" * 24, "u-1", "conversation", "sk-1", {}, now, "Follow up",
                        "Need confirmation", "reply", None, "open", None, "", None,
                        "none", "", ["mail:u-1"], [], "Alex", None, now, [], "emails",
                        "Please confirm", "alex@example.com", "PO 9001", "", None,
                        None, now, [],
                    )
                    return _FakeCursor(cols, [row])
                return _FakeCursor(["x"], [])

        def _release() -> None:
            events.append("pg_release")

        def _door(items):
            events.append("door")
            return {i["item_id"] for i in items}

        with mock.patch.object(am, "_expand_owner_role_pools", lambda _pg, o: list(o)), \
                mock.patch.object(am, "_with_turns", lambda _pg, _rows: None), \
                mock.patch.object(am, "_staff_names", lambda _pg: {}), \
                mock.patch.object(am, "_staff_addresses", lambda _pg: {}):
            got = am.as_items(
                _FakePG(), ["u-1"], shown=True, door=_door, now=now, pg_release=_release,
            )

        self.assertEqual(got["status"], "ok")
        self.assertEqual(len(got["items"]), 1)
        self.assertLess(events.index("pg_release"), events.index("door"))
        self.assertLess(events.index("heartbeat"), events.index("pg_release"))


class RecordSectionSpeedTests(unittest.TestCase):
    """P2-3: Inapplicable sections bypass section_pool; Supplier late_po never hangs live."""

    def test_supplier_late_po_is_answered_not_run_when_plan_sections_enabled(self) -> None:
        view = SimpleNamespace(
            _request=lambda: mock.MagicMock(__enter__=lambda s: None, __exit__=lambda s, *a: False),
        )
        fake_backend = SimpleNamespace(today=None, page_cache=None)
        with mock.patch.dict(os.environ, {plan_section_door.SWITCH: "1"}), \
                mock.patch.object(be, "plan_runs", side_effect=AssertionError("must not run live")), \
                plan_section_door.not_run_scope() as not_run:
            got = be.kept_plan_run(fake_backend, view, "Supplier", "Supplier:portal:s-1", "late_po")
        self.assertEqual(got, {})
        self.assertEqual(len(not_run), 1)
        self.assertEqual(not_run[0]["family"], "late_po")
        self.assertEqual(not_run[0]["why"], "not_precomputed")
        self.assertFalse(not_run[0]["requested"])

    def test_run_section_skips_section_pool_for_inapplicable_object_type(self) -> None:
        pool = mock.Mock()
        pool.slot_for.side_effect = AssertionError("section pool must not be used for inapplicable section")
        expected = m.ObjectSection(object_id="SalesOrder:1", section="late", applies=False)
        reads = mock.Mock()
        reads.run.return_value = expected
        fake_self = SimpleNamespace(
            sections=pool,
            ask_workers=(),
            _spreaders=lambda: (),
            reads=reads,
            _spread=lambda _r, fn: fn,
        )
        reader = SimpleNamespace(key="r1", mode="dev", session=SimpleNamespace(view_as=False))
        got = be.WorkspaceBackend._run_section(fake_self, reader, "SalesOrder", "SalesOrder:1", "late")
        self.assertIs(got, expected)
        pool.slot_for.assert_not_called()
        reads.run.assert_called_once()


if __name__ == "__main__":
    unittest.main()
