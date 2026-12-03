"""Tests for Wave 12D: perpetual pilot warming, ACL-verified SWR, lag-guarded standby
read offload, Spark unit offload, and safe zombie-child reaping."""
from __future__ import annotations

import contextlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from operator_api import app as app_mod
from operator_api import backend as be
from operator_api import doors as doors_mod
from operator_api import serving
from operator_api import standby_reads as sr
from operator_api import warm_process as wp
from operator_api import zombie_reaper as zr


class _FakeView:
    def __init__(self, denied: set[str] | None = None, fail_decide: bool = False) -> None:
        self.denied = set(denied or ())
        self.fail_decide = fail_decide
        self.decided: list[list[str]] = []
        self.access = SimpleNamespace(decide=self._decide)

    def _request(self):
        return contextlib.nullcontext()

    def _decide(self, handles):
        self.decided.append(list(handles))
        if self.fail_decide:
            raise RuntimeError("gate_down")
        return {h: ({"reason": "denied"} if h in self.denied else None) for h in handles}


class ReaderCacheSwrTests(unittest.TestCase):
    def test_swr_serves_verified_stale_on_generation_tick_and_triggers_async_refresh(self):
        cache = serving.ReaderCache()
        view = _FakeView()
        swr_key = ("reader-1", "home")
        access_fp = ("policy-fp-1", False, "excl-1", "code-1")
        refreshed = threading.Event()
        calls = []

        def read_v1():
            calls.append("v1")
            return {"items": ["h1", "h2"], "gen": 1}

        def read_v2():
            calls.append("v2")
            return {"items": ["h1", "h2"], "gen": 2}

        got1 = cache.kept(
            view, ("k", "gen-1"), read_v1, lambda v: v["items"],
            swr_key=swr_key, swr_access=access_fp,
        )
        self.assertEqual(got1["gen"], 1)
        self.assertEqual(calls, ["v1"])

        # Generation moves to gen-2: key misses, SWR serves gen-1 after ACL check and fires refresh
        refresh_count = []

        def on_stale():
            refresh_count.append(1)
            cache.put(("k", "gen-2"), read_v2())
            refreshed.set()

        t0 = time.monotonic()
        got2 = cache.kept(
            view, ("k", "gen-2"), read_v2, lambda v: v["items"],
            swr_key=swr_key, swr_access=access_fp, on_stale=on_stale,
        )
        self.assertLess(time.monotonic() - t0, 0.2)
        self.assertEqual(got2["gen"], 1)
        self.assertTrue(refreshed.wait(5.0))
        self.assertEqual(refresh_count, [1])
        self.assertEqual(view.decided[-1], ["h1", "h2"])

        # Subsequent call hits the refreshed gen-2 entry
        got3 = cache.kept(
            view, ("k", "gen-2"), lambda: self.fail("should hit refreshed cache"),
            lambda v: v["items"], swr_key=swr_key, swr_access=access_fp,
        )
        self.assertEqual(got3["gen"], 2)

    def test_swr_fails_closed_on_denied_handle_access_change_expiry_or_decide_error(self):
        cache = serving.ReaderCache()
        view = _FakeView()
        swr_key = ("reader-1", "briefing")
        access_fp = ("policy-fp-1", False, "excl-1", "code-1")
        cache.kept(
            view, ("k", "g1"), lambda: {"items": ["h1", "h2"], "gen": 1},
            lambda v: v["items"], swr_key=swr_key, swr_access=access_fp,
        )

        # 1. Denied handle refuses SWR and runs synchronous fresh read
        view.denied.add("h2")
        got = cache.kept(
            view, ("k", "g2"), lambda: {"items": ["h1"], "gen": 2},
            lambda v: v["items"], swr_key=swr_key, swr_access=access_fp,
        )
        self.assertEqual(got["gen"], 2)
        view.denied.clear()

        # 2. Access/exclusion/code fingerprint mismatch refuses SWR
        got = cache.kept(
            view, ("k", "g3"), lambda: {"items": ["h1"], "gen": 3},
            lambda v: v["items"], swr_key=swr_key,
            swr_access=("policy-fp-2", False, "excl-1", "code-1"),
        )
        self.assertEqual(got["gen"], 3)

        # 3. Expired past swr_max_age refuses SWR
        got = cache.kept(
            view, ("k", "g4"), lambda: {"items": ["h1"], "gen": 4},
            lambda v: v["items"], swr_key=swr_key,
            swr_access=("policy-fp-2", False, "excl-1", "code-1"),
            swr_max_age=-1.0,
        )
        self.assertEqual(got["gen"], 4)

        # 4. Gate error during decide() fails closed
        view.fail_decide = True
        got = cache.kept(
            view, ("k", "g5"), lambda: {"items": ["h1"], "gen": 5},
            lambda v: v["items"], swr_key=swr_key,
            swr_access=("policy-fp-2", False, "excl-1", "code-1"),
        )
        self.assertEqual(got["gen"], 5)


class PerpetualPilotWarmTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="plx-pilot-warm-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_pilot_readers_stay_warm_across_cookie_expiry_and_first_pass(self):
        pilot1 = "bdc76b9a-c264-41dd-97e0-710034ed760d"
        pilot2 = "29e05178-0bd1-49b9-be6e-b01be1975f70"
        signed_out = "2fa886e4-3afa-47bc-8b5e-f8b9764281d5"
        env = {
            "PLX_WARM_PILOT_READERS": pilot1,
            "PLX_FULL_READERS": f"{pilot1},{pilot2}",
            "PLX_FULL_MAIL_READERS": signed_out,
        }
        with mock.patch.dict(os.environ, env, clear=False):
            backend = be.WorkspaceBackend(lambda s: None, data_label="test", data_dir=self.tmp)
            backend.warmer = be.Worker(lambda s: None)
            backend.revoked = lambda ref: False
            backend.forget_reader(be.Reader(SimpleNamespace(
                principals=frozenset(), employee=SimpleNamespace(object_id=signed_out)), "dev", ""))
            self.assertEqual(backend.pilot_reader_oids(), [pilot1, pilot2])

            people = backend.prewarm_people()
            self.assertEqual([oid for oid, _e, _r in people], [pilot1, pilot2])

            made = []
            backend.identity_for = lambda oid, exp: (
                made.append(oid),
                SimpleNamespace(principals=frozenset({f"employee:{oid}"}),
                                employee=SimpleNamespace(object_id=oid), email=None),
            )[1]
            # Even with active_within=1800 and 0 recent clicks, first_pass warms perpetual pilots!
            self.assertEqual(backend.warm_known(active_within=1800), 2)
            self.assertEqual(made, [pilot1, pilot2])
            self.assertTrue(backend.is_pilot_oid(be.Reader(
                SimpleNamespace(employee=SimpleNamespace(object_id=pilot1)), "dev", "")))

    def test_pilot_readers_off_switch_and_delta_tick_skips_directory(self):
        pilot = "bdc76b9a-c264-41dd-97e0-710034ed760d"
        dir_oid = "00000000-0000-4000-8000-000000000099"
        with mock.patch.dict(os.environ, {"PLX_WARM_PILOT_READERS": "off", "PLX_FULL_READERS": pilot}, clear=False):
            backend = be.WorkspaceBackend(lambda s: None, data_label="test", data_dir=self.tmp)
            self.assertEqual(backend.pilot_reader_oids(), [])

        with mock.patch.dict(os.environ, {"PLX_WARM_PILOT_READERS": pilot}, clear=False):
            backend = be.WorkspaceBackend(lambda s: None, data_label="test", data_dir=self.tmp)
            backend.warmer = be.Worker(lambda s: None)
            backend.revoked = lambda ref: False
            made = []
            backend.identity_for = lambda oid, exp: (
                made.append(oid),
                SimpleNamespace(principals=frozenset({f"employee:{oid}"}),
                                employee=SimpleNamespace(object_id=oid), email=None),
            )[1]
            backend.directory_for = lambda: [dir_oid]
            # Delta tick (include_directory=False) warms pilot only, never the 60-person directory
            self.assertEqual(backend.warm_known(include_directory=False), 1)
            self.assertEqual(made, [pilot])
            # Full periodic tick includes directory
            made.clear()
            backend._warmed.clear()
            self.assertEqual(backend.warm_known(include_directory=True), 2)
            self.assertEqual(made, [pilot, dir_oid])

    def test_pinned_doors_never_expire_after_overnight_idle(self):
        doors = doors_mod.Doors(SimpleNamespace())
        r_pilot = SimpleNamespace(mode="dev", session=SimpleNamespace(
            tenant="t", principals=frozenset({"employee:pilot"}),
            clearance=None, access=None, service=None, view_as=False))
        r_guest = SimpleNamespace(mode="dev", session=SimpleNamespace(
            tenant="t", principals=frozenset({"employee:guest"}),
            clearance=None, access=None, service=None, view_as=False))
        doors.pin(r_pilot)
        doors.want(r_guest)
        # Age both past RECENT_SECONDS (8h): guest is evicted, pinned pilot remains due
        old = time.monotonic() - doors_mod.RECENT_SECONDS - 60.0
        for h in doors._held.values():
            h.served_at = old
            h.decided_at = old
        due = doors._due()
        self.assertEqual(due, [r_pilot])
        self.assertEqual(len(doors._held), 1)

    def test_warm_process_standby_worker_and_session_floors(self):
        env = {"PLX_WARM_READ_WORKERS": "1", "PLX_WARM_PG_SESSIONS": "4"}
        self.assertEqual(wp.read_workers(on_standby=False, environ=env), 1)
        self.assertEqual(wp.read_workers(on_standby=True, environ=env), wp.STANDBY_READ_WORKERS)
        self.assertEqual(wp.warm_pg_sessions(env, on_standby=False), 4)
        self.assertEqual(wp.warm_pg_sessions(env, on_standby=True), wp.STANDBY_PG_SESSIONS)
        # Explicit standby overrides are honored
        env2 = {**env, "PLX_WARM_STANDBY_READ_WORKERS": "3", "PLX_WARM_STANDBY_PG_SESSIONS": "16"}
        self.assertEqual(wp.read_workers(on_standby=True, environ=env2), 3)
        self.assertEqual(wp.warm_pg_sessions(env2, on_standby=True), 16)

    def test_hot_read_cache_swr_window_and_primary_endpoints(self):
        self.assertGreaterEqual(app_mod._HotReadCache.SWR_WINDOW_SECONDS, 1200.0)
        paths = {p for p, _q in app_mod._WARM_PRIMARY_ENDPOINTS}
        for required in ("/api/home", "/api/home/bundle", "/api/home/needs", "/api/briefing",
                         "/api/late", "/api/approvals", "/api/insights",
                         "/api/assist/workflows", "/api/records/list", "/api/team"):
            self.assertIn(required, paths)


class LiveStandbyRouterTests(unittest.TestCase):
    def _router(self, gap, *, stamp=10, clock=None):
        class FakeLag:
            def __init__(self, g):
                self.g = g

            def behind(self):
                return self.g() if callable(self.g) else self.g

        now = clock or (lambda: 100.0)
        return sr.LiveStandbyRouter(
            clock=now,
            lag_factory=lambda p, s: FakeLag(gap),
            stamp_reader=lambda dsn: stamp() if callable(stamp) else stamp,
        )

    def test_routes_healthy_standby_and_falls_back_on_lag_disabled_stamp_or_failure(self):
        env = {sr.DSN_ENV: "standby"}
        t = [100.0]
        r = self._router(1024, stamp=42, clock=lambda: t[0])
        self.assertEqual(r.read_dsn("primary", env, min_door_stamp=42, sync=True), "standby")
        # Door stamp behind -> falls back to primary
        self.assertEqual(r.read_dsn("primary", env, min_door_stamp=43, sync=True), "primary")
        # Explicitly disabled -> primary
        self.assertEqual(r.read_dsn("primary", {**env, sr.LIVE_READS_ENV: "0"}, sync=True), "primary")
        # Failure backoff -> primary until backoff expires
        r.mark_failed("standby")
        self.assertEqual(r.read_dsn("primary", env, sync=True), "primary")
        t[0] += sr.LIVE_FAIL_BACKOFF_SECONDS + 1.0
        self.assertEqual(r.read_dsn("primary", env, sync=True), "standby")
        # Excess lag -> primary
        r_lag = self._router(sr.LIVE_MAX_LAG_BYTES + 1, clock=lambda: t[0])
        self.assertEqual(r_lag.read_dsn("primary", env, sync=True), "primary")
        # Unreadable / promoted (None) -> primary
        r_down = self._router(None, clock=lambda: t[0])
        self.assertEqual(r_down.read_dsn("primary", env, sync=True), "primary")


class ZombieReaperTests(unittest.TestCase):
    def test_reaps_abandoned_zombie_after_grace_and_skips_protected_pids(self):
        if not Path("/proc").is_dir():
            self.skipTest("/proc required")
        # Spawn two real subprocesses that exit immediately without wait()
        p_abandoned = subprocess.Popen([sys.executable, "-c", "pass"])
        p_protected = subprocess.Popen([sys.executable, "-c", "pass"])
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                zs = zr.zombie_children()
                if p_abandoned.pid in zs and p_protected.pid in zs:
                    break
                time.sleep(0.05)
            self.assertIn(p_abandoned.pid, zr.zombie_children())
            self.assertIn(p_protected.pid, zr.zombie_children())

            now = [100.0]
            reaper = zr.ZombieReaper(
                protected=lambda: {p_protected.pid},
                grace_seconds=30.0,
                clock=lambda: now[0],
            )
            # First sweep records first-seen time; neither reaped yet (within grace)
            self.assertEqual(reaper.sweep(), [])
            self.assertIn(p_abandoned.pid, zr.zombie_children())

            # Past grace: abandoned zombie is reaped, protected zombie is untouched
            now[0] += 35.0
            reaped = reaper.sweep()
            self.assertIn(p_abandoned.pid, reaped)
            self.assertNotIn(p_protected.pid, reaped)
            self.assertNotIn(p_abandoned.pid, zr.zombie_children())
            self.assertIn(p_protected.pid, zr.zombie_children())
        finally:
            for p in (p_abandoned, p_protected):
                try:
                    p.wait(timeout=2)
                except Exception:  # noqa: BLE001
                    pass


class SparkOffloadUnitsTests(unittest.TestCase):
    def test_answer_bank_and_system_activity_spark_runners_and_units(self):
        root = Path(__file__).resolve().parents[2]
        for script_rel in ("deploy/spark/answer_bank.sh", "deploy/spark/system_activity.sh"):
            script = root / script_rel
            self.assertTrue(script.is_file(), script_rel)
            self.assertTrue(os.access(script, os.X_OK), script_rel)
            body = script.read_text(encoding="utf-8")
            self.assertIn("--pg standby", body, script_rel)
            self.assertIn("spark_run.sh", body, script_rel)
            self.assertIn("falling back to local box", body, script_rel)

        ab_unit = (root / "deploy/systemd/plx-answer-bank.service").read_text(encoding="utf-8")
        self.assertIn("deploy/spark/answer_bank.sh", ab_unit)
        self.assertIn("Environment=PLX_ONTOLOGY_PG=only", ab_unit)
        self.assertIn("MemoryMax=", ab_unit)

        sa_unit = (root / "deploy/systemd/plx-system-activity.service").read_text(encoding="utf-8")
        self.assertIn("deploy/spark/system_activity.sh", sa_unit)
        self.assertIn("--weeks 13", sa_unit)
        self.assertIn("MemoryMax=", sa_unit)


if __name__ == "__main__":
    unittest.main()
