"""Tests for P2-4 weekly review cold-start speed, fail-closed stale-while-revalidate,
grant stability across delta churn, and anchored ``ready_about`` ETA.

Evidence label: ``isolated-fixture`` (temp SQLite archives, fake views/workers, no live DB).
"""

from __future__ import annotations

import contextlib
from datetime import date, datetime, timedelta, timezone
import queue
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

from operating import briefs as br
from operator_api import backend_warm as bw
from operator_api import briefs, models as m, weekly_cache


class _StubView:
    def __init__(
        self,
        *,
        held: frozenset[str] = frozenset({"finance"}),
        unrestricted: bool = False,
        policy: object | None = None,
        gated: object = "actor",
        refused: set[str] | None = None,
        decide_error: Exception | None = None,
    ) -> None:
        self.refused = set(refused or ())
        self.decide_error = decide_error
        pol = policy if policy is not None else SimpleNamespace(unrestricted=unrestricted)
        self.access = SimpleNamespace(
            grant=lambda: (None, held),
            reader_policy=lambda: (gated, pol),
            decide=self._decide,
        )

    def _decide(self, hs):
        if self.decide_error is not None:
            raise self.decide_error
        return {h: ({"reason": "item_refused"} if h in self.refused else None) for h in hs}

    def _request(self):
        return contextlib.nullcontext()


def _sample_raw(week: date, *, handle: str = "bc:so#1") -> dict:
    return {
        "schema": br.WEEKLY_SCHEMA,
        "kind": "weekly",
        "title": f"Weekly review, week of {week.isoformat()}",
        "when": week.isoformat(),
        "as_of": "2026-12-03",
        "basis": "Counted from your records.",
        "sections": [
            {
                "key": "figures",
                "title": "This week",
                "state": "shown",
                "rows": [],
                "figures": [
                    {
                        "label": "Orders booked",
                        "value": "42",
                        "unit": "records",
                        "sources": [{"handle": handle, "system": "BC", "label": "SO-1"}],
                    }
                ],
            }
        ],
        "gaps": [],
        "budget": {"stopped": False, "seconds": None},
    }


class GrantKeyStabilityTests(unittest.TestCase):
    def test_covered_ver_delta_churn_does_not_rotate_grant_but_exclusion_rule_change_does(self):
        view = _StubView(held=frozenset({"finance"}))
        with mock.patch("operating.pg.permissions._fingerprint", return_value="fp-1"), \
                mock.patch("operating.pg.permissions.exclusion_set_stamp", return_value=["list-a", 100]):
            g1 = weekly_cache.grant_key(view, frozenset({"finance"}), "v3")
        with mock.patch("operating.pg.permissions._fingerprint", return_value="fp-1"), \
                mock.patch("operating.pg.permissions.exclusion_set_stamp", return_value=["list-a", 999]):
            g2 = weekly_cache.grant_key(view, frozenset({"finance"}), "v3")
        with mock.patch("operating.pg.permissions._fingerprint", return_value="fp-1"), \
                mock.patch("operating.pg.permissions.exclusion_set_stamp", return_value=["list-b", 999]):
            g3 = weekly_cache.grant_key(view, frozenset({"finance"}), "v3")
        self.assertIsNotNone(g1)
        self.assertEqual(g1, g2)          # delta covered_ver moved: grant stays stable
        self.assertNotEqual(g1, g3)       # exclusion list tag changed: grant rotates!

    def test_unreadable_exclusion_set_fails_closed_to_none(self):
        view = _StubView(held=frozenset({"finance"}))
        with mock.patch("operating.pg.permissions._fingerprint", return_value="fp-1"), \
                mock.patch("operating.pg.permissions.exclusion_set_stamp", return_value=["unreadable"]):
            self.assertIsNone(weekly_cache.grant_key(view, frozenset({"finance"}), "v3"))

    def test_other_readers_audience_churn_and_full_reader_moving_parts_stay_stable(self):
        staff_view = _StubView(held=frozenset())
        parts_a = (
            ("actor", "a1"), ("audiences", "all-1"), ("audiences_held", "h1"),
            ("audiences_keys", "k1"), ("audiences_reach", "r1"),
            ("markings", "m1"), ("tenant", "t1"), ("units", "u1"),
        )
        parts_b = (
            ("actor", "a1"), ("audiences", "all-2"), ("audiences_held", "h1"),
            ("audiences_keys", "k2"), ("audiences_reach", "r1"),
            ("markings", "m1"), ("tenant", "t1"), ("units", "u1"),
        )
        parts_changed_reach = (
            ("actor", "a1"), ("audiences", "all-2"), ("audiences_held", "h1"),
            ("audiences_keys", "k2"), ("audiences_reach", "r2"),
            ("markings", "m1"), ("tenant", "t1"), ("units", "u1"),
        )
        with mock.patch("operating.pg.permissions.exclusion_set_stamp", return_value=["list-a", 1]), \
                mock.patch("operating.pg.permissions.policy_parts", return_value=parts_a):
            ga = weekly_cache.grant_key(staff_view, frozenset(), "v3")
        with mock.patch("operating.pg.permissions.exclusion_set_stamp", return_value=["list-a", 1]), \
                mock.patch("operating.pg.permissions.policy_parts", return_value=parts_b):
            gb = weekly_cache.grant_key(staff_view, frozenset(), "v3")
        with mock.patch("operating.pg.permissions.exclusion_set_stamp", return_value=["list-a", 1]), \
                mock.patch("operating.pg.permissions.policy_parts", return_value=parts_changed_reach):
            gc = weekly_cache.grant_key(staff_view, frozenset(), "v3")
        self.assertEqual(ga, gb)          # unrelated other-reader audiences moved: stable
        self.assertNotEqual(ga, gc)       # reader's own audiences_reach moved: rotated!

        full_view = _StubView(held=frozenset({"finance"}), unrestricted=True)
        with mock.patch("operating.pg.permissions.exclusion_set_stamp", return_value=["list-a", 1]), \
                mock.patch("operating.pg.permissions.policy_parts", return_value=parts_a):
            fa = weekly_cache.grant_key(full_view, frozenset({"finance"}), "v3")
        with mock.patch("operating.pg.permissions.exclusion_set_stamp", return_value=["list-a", 1]), \
                mock.patch("operating.pg.permissions.policy_parts", return_value=parts_b):
            fb = weekly_cache.grant_key(full_view, frozenset({"finance"}), "v3")
        self.assertEqual(fa, fb)          # full reader moving parts stripped: stable


class ArchiveFastPathAndSWRTests(unittest.TestCase):
    WEEK = date(2026, 11, 23)
    TODAY = date(2026, 12, 3)

    def _make_backend(self, tmp: str, view: _StubView):
        submitted: list[tuple] = []
        weekly_runs: list[str] = []
        b = SimpleNamespace(
            data_dir=Path(tmp),
            reads=SimpleNamespace(run=lambda r, job, timeout=None, priority=0: job(view)),
            check_worker=SimpleNamespace(
                stopped=SimpleNamespace(is_set=lambda: False),
                run=lambda r, job, timeout=None, priority=0: job(view),
            ),
            late_list=lambda reader, limit=None: m.LateList(total=0, offset=0, items=[]),
            weekly_run=lambda reader, job: weekly_runs.append(reader.key) or None,
            weekly_submit=lambda reader, job, warmer: submitted.append((reader.key, job)),
            _submitted=submitted,
            _weekly_runs=weekly_runs,
        )
        for name in ("_weekly_archive", "_weekly_times", "_weekly_seconds", "_weekly_took",
                     "weekly_reading"):
            setattr(b, name, getattr(briefs.BriefsMixin, name).__get__(b))
        return b

    def test_exact_archive_hit_serves_immediately_without_touching_weekly_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            view = _StubView(held=frozenset({"finance"}))
            b = self._make_backend(tmp, view)
            acl = "a" * 64
            grant = f"{briefs.WEEKLY_ARCHIVE_VERSION}:{acl}"
            archive = b._weekly_archive()
            self.assertTrue(archive.put("r1", self.WEEK, grant, _sample_raw(self.WEEK), self.TODAY))
            with mock.patch.object(briefs, "_grant_key", return_value=grant):
                got = briefs.BriefsMixin.weekly_review(b, SimpleNamespace(key="r1"), self.WEEK)
            self.assertFalse(got.reading)
            self.assertIsNone(got.stale_since)
            figs = [s for s in got.sections if s.key == "figures"]
            self.assertEqual(len(figs), 1)
            self.assertEqual(figs[0].figures[0].value, "42")
            self.assertEqual(b._weekly_runs, [])      # never blocked on weekly_jobs
            self.assertEqual(b._submitted, [])

    def test_same_acl_older_version_serves_stale_while_revalidating_and_deduplicates_bg(self):
        with tempfile.TemporaryDirectory() as tmp:
            view = _StubView(held=frozenset({"finance"}))
            b = self._make_backend(tmp, view)
            acl = "b" * 64
            old_grant = f"v2:{acl}"
            new_grant = f"v3:{acl}"
            archive = b._weekly_archive()
            self.assertTrue(archive.put("r1", self.WEEK, old_grant, _sample_raw(self.WEEK), self.TODAY))
            with mock.patch.object(briefs, "_grant_key", return_value=new_grant):
                got1 = briefs.BriefsMixin.weekly_review(b, SimpleNamespace(key="r1"), self.WEEK)
                got2 = briefs.BriefsMixin.weekly_review(b, SimpleNamespace(key="r1"), self.WEEK)
            self.assertFalse(got1.reading)
            self.assertIsNotNone(got1.stale_since)
            figs = [s for s in got1.sections if s.key == "figures"]
            self.assertEqual(len(figs), 1)
            self.assertEqual(figs[0].figures[0].value, "42")
            self.assertEqual(got2.stale_since, got1.stale_since)
            self.assertEqual(b._weekly_runs, [])      # served immediately without waiting
            self.assertEqual(len(b._submitted), 1)    # deduplicated background refresh!

    def test_fail_closed_on_different_reader_acl_revoked_handle_or_legacy_grant(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = br.WeeklyArchive(Path(tmp) / briefs.WEEKLY_FILE)
            acl_a = "c" * 64
            acl_b = "d" * 64
            ok_decide = lambda hs: {h: None for h in hs}  # noqa: E731
            archive.put("r1", self.WEEK, f"v2:{acl_a}", _sample_raw(self.WEEK), self.TODAY)
            # Different reader -> NEVER served
            self.assertIsNone(weekly_cache.read_archive_swr(
                archive, "r2", self.WEEK, f"v3:{acl_a}", ok_decide))
            # Different ACL -> NEVER served
            self.assertIsNone(weekly_cache.read_archive_swr(
                archive, "r1", self.WEEK, f"v3:{acl_b}", ok_decide))
            # Revoked handle -> NEVER served
            self.assertIsNone(weekly_cache.read_archive_swr(
                archive, "r1", self.WEEK, f"v3:{acl_a}",
                lambda hs: {h: {"reason": "denied"} for h in hs}))
            # Missing decide -> NEVER served
            self.assertIsNone(weekly_cache.read_archive_swr(
                archive, "r1", self.WEEK, f"v3:{acl_a}", None))
            # Decide raises -> NEVER served
            def boom(_hs):
                raise RuntimeError("access down")
            self.assertIsNone(weekly_cache.read_archive_swr(
                archive, "r1", self.WEEK, f"v3:{acl_a}", boom))
            # Legacy unversioned hex grant -> NEVER matches SWR
            archive.put("r3", self.WEEK, "e" * 64, _sample_raw(self.WEEK), self.TODAY)
            self.assertIsNone(weekly_cache.read_archive_swr(
                archive, "r3", self.WEEK, f"v3:{'e' * 64}", ok_decide))


class AnchoredReadyAboutTests(unittest.TestCase):
    def test_ready_about_anchors_to_start_time_and_never_slides_forward_on_polls(self):
        host = SimpleNamespace()
        t0 = datetime(2026, 12, 3, 6, 0, 0, tzinfo=timezone.utc)
        week_last = date(2026, 11, 23)
        week_this = date(2026, 11, 30)

        # First poll anchors start at t0 -> ETA = t0 + 600s = 06:10:00Z
        eta1 = weekly_cache.anchored_ready_about(host, "r1", week_last, 600.0, now=t0)
        # Poll 3 minutes later -> EXACT same ETA (never slides to 06:13:00Z!)
        eta2 = weekly_cache.anchored_ready_about(
            host, "r1", week_last, 600.0, now=t0 + timedelta(minutes=3))
        # Poll 9 minutes later -> STILL exact same ETA!
        eta3 = weekly_cache.anchored_ready_about(
            host, "r1", week_last, 600.0, now=t0 + timedelta(minutes=9))
        self.assertEqual(eta1, "2026-12-03T06:10:00+00:00")
        self.assertEqual(eta2, eta1)
        self.assertEqual(eta3, eta1)

        # Separate week has its own slot and does not clobber week_last
        weekly_cache.mark_began(host, "r1", week_this, now=t0 + timedelta(minutes=4))
        weekly_cache.clear_began(host, "r1", week_this)
        eta_still = weekly_cache.anchored_ready_about(
            host, "r1", week_last, 600.0, now=t0 + timedelta(minutes=5))
        self.assertEqual(eta_still, eta1)

        # Once past ETA, returns None instead of sliding forward to now
        eta_past = weekly_cache.anchored_ready_about(
            host, "r1", week_last, 600.0, now=t0 + timedelta(minutes=11))
        self.assertIsNone(eta_past)

        # Clearing after build completion allows a later build to anchor fresh
        weekly_cache.clear_began(host, "r1", week_last)
        t_next = t0 + timedelta(hours=1)
        eta_next = weekly_cache.anchored_ready_about(host, "r1", week_last, 600.0, now=t_next)
        self.assertEqual(eta_next, "2026-12-03T07:10:00+00:00")

    def test_interactive_weekly_run_has_higher_priority_than_warmup_submit(self):
        q: queue.PriorityQueue = queue.PriorityQueue()
        stopped = SimpleNamespace(is_set=lambda: False)
        backend = SimpleNamespace(
            weekly_jobs=q,
            weekly_workers=[object()],
            weekly_expected=1,
            reads=SimpleNamespace(stopped=stopped),
        )
        reader = SimpleNamespace(session=SimpleNamespace(principals=frozenset({"r1"})))
        bw.WarmMixin.weekly_submit(backend, reader, lambda v: "warm", backend.reads)
        # Put an interactive item directly via submit_job path and verify priority ordering
        import threading
        done = threading.Event()
        err: list[Exception] = []

        def run_interactive():
            try:
                bw.WarmMixin.weekly_run(backend, reader, lambda v: "live")
            except Exception as exc:  # noqa: BLE001
                err.append(exc)
            finally:
                done.set()

        t = threading.Thread(target=run_interactive, daemon=True)
        t.start()
        # Wait briefly for both items to be queued
        while q.qsize() < 2:
            pass
        first = q.get_nowait()
        second = q.get_nowait()
        # PriorityQueue orders lower priority integer first: -1 (live) before 0 (warm)
        self.assertLess(first[0], second[0])
        self.assertEqual(first[0], -1)
        self.assertEqual(second[0], 0)
        # Resolve both futures cleanly so thread exits (payload is (future, reader, job))
        first[2][0].set_result("live")
        second[2][0].set_result("warm")
        t.join(5)
        self.assertEqual(err, [])


if __name__ == "__main__":
    unittest.main()
