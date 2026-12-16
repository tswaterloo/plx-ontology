"""Tests for PostgreSQL per-table autovacuum tuning, automated bloat-threshold repack,
twice-weekly upkeep timer, and multi-tier disk guardrails.

Evidence label: ``isolated-fixture`` (throwaway Postgres via ``pg_testdb`` + pure unit tests).
"""
from __future__ import annotations

from collections import namedtuple
from datetime import datetime, timedelta, timezone
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import types
import unittest

from operating import disk_budget, ops_alarms_backup, ops_health
from operating.pg import chunked, maintenance
from operating.tests import pg_testdb

ROOT = Path(__file__).resolve().parents[2]
_DU = namedtuple("_DU", ("total", "used", "free"))
GB = 1024 ** 3


class _Quiet:
    def write(self, *_):
        pass

    def flush(self):
        pass


QUIET = _Quiet()


class AutovacuumTuningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.name, self.dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, self.name)
        with chunked._connect(self.dsn, autocommit=True) as conn:
            conn.execute("CREATE SCHEMA biz")
            conn.execute("CREATE SCHEMA ontology")
            conn.execute("CREATE SCHEMA search")
            for tbl in maintenance.AUTOVACUUM_TUNED_TABLES:
                conn.execute(f"CREATE TABLE {tbl} (id int PRIMARY KEY, body text)")

    def test_ensure_autovacuum_tuning_is_idempotent_and_honors_dry_run(self) -> None:
        with chunked._connect(self.dsn, autocommit=True) as conn:
            dry = maintenance.ensure_autovacuum_tuning(conn, dry_run=True)
            self.assertEqual(dry["counts"]["would_update"], 6)
            self.assertEqual(dry["counts"]["updated"], 0)
            # Verify dry_run wrote no reloptions
            for tbl in maintenance.AUTOVACUUM_TUNED_TABLES:
                opts = conn.execute(
                    "SELECT reloptions FROM pg_class WHERE oid = to_regclass(%s)",
                    (tbl,)).fetchone()[0]
                self.assertIsNone(opts, tbl)

            applied = maintenance.ensure_autovacuum_tuning(conn, dry_run=False)
            self.assertEqual(applied["counts"]["updated"], 6)
            self.assertEqual(applied["counts"]["unchanged"], 0)

            for tbl in maintenance.AUTOVACUUM_TUNED_TABLES:
                opts = maintenance._parse_reloptions(conn.execute(
                    "SELECT reloptions FROM pg_class WHERE oid = to_regclass(%s)",
                    (tbl,)).fetchone()[0])
                self.assertAlmostEqual(float(opts["autovacuum_vacuum_scale_factor"]), 0.01)
                self.assertAlmostEqual(float(opts["autovacuum_analyze_scale_factor"]), 0.01)
                self.assertEqual(int(opts["autovacuum_vacuum_cost_limit"]), 1000)

            # Second run is a clean idempotent no-op
            again = maintenance.ensure_autovacuum_tuning(conn, dry_run=False)
            self.assertEqual(again["counts"]["unchanged"], 6)
            self.assertEqual(again["counts"]["updated"], 0)

            # Missing table is reported cleanly without raising
            mixed = maintenance.ensure_autovacuum_tuning(conn, tables="biz.records,biz.no_such")
            self.assertEqual(mixed["tables"]["biz.records"]["status"], "unchanged")
            self.assertEqual(mixed["tables"]["biz.no_such"]["status"], "missing")

            # Direct _tune_one_table still validates option names/values
            with self.assertRaises(ValueError):
                maintenance._tune_one_table(conn, "biz.records", {"bad_option": 1})

    def test_chunked_autovacuum_tuning_factory_resolves_and_runs(self) -> None:
        self.assertIs(chunked._resolve("operating.pg.maintenance:autovacuum_tuning"),
                      maintenance.autovacuum_tuning)
        with chunked._connect(self.dsn, autocommit=True) as conn:
            job = maintenance.autovacuum_tuning(conn, run="t")
        out = chunked.run(self.dsn, job, workers=1, log=QUIET)
        self.assertEqual((out["state"], out["done"]), ("done", 6))


class BloatRepackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.name, self.dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, self.name)
        with chunked._connect(self.dsn, autocommit=True) as conn:
            conn.execute("CREATE TABLE bloated (id int PRIMARY KEY, pad text)")
            conn.execute("ALTER TABLE bloated SET (autovacuum_enabled = false)")
            conn.execute("INSERT INTO bloated SELECT g, repeat('a', 400) "
                         "FROM generate_series(1, 5000) g")
            conn.execute("DELETE FROM bloated WHERE id > 1000")
            conn.execute("ANALYZE bloated")

            conn.execute("CREATE TABLE clean (id int PRIMARY KEY, pad text)")
            conn.execute("INSERT INTO clean SELECT g, repeat('b', 400) "
                         "FROM generate_series(1, 2000) g")
            conn.execute("ANALYZE clean")

    def test_find_bloated_tables_selects_only_bloated_and_respects_skips(self) -> None:
        self.assertIs(chunked._resolve("operating.pg.maintenance:bloat_repack"),
                      maintenance.bloat_repack)
        with chunked._connect(self.dsn, autocommit=True) as conn:
            found = maintenance.find_bloated_tables(
                conn, min_gib=0.0, min_heap_gib=0.0, min_reclaim_gib=0.0, min_bloat_pct=35.0)
            names = [r["table"] for r in found]
            self.assertIn("public.bloated", names)
            self.assertNotIn("public.clean", names)
            # Heap minimum and reclaimable minimum guard against TOAST/index false triggers
            heap_filtered = maintenance.find_bloated_tables(
                conn, min_gib=0.0, min_heap_gib=2.0, min_reclaim_gib=0.0, min_bloat_pct=35.0)
            self.assertEqual(heap_filtered, [])
            # Default 5 GiB total / 2 GiB heap / 1 GiB reclaimable excludes tiny tables
            large_only = maintenance.find_bloated_tables(conn)
            self.assertEqual(large_only, [])
            # Explicit skip excludes public.bloated
            skipped = maintenance.find_bloated_tables(
                conn, min_gib=0.0, min_heap_gib=0.0, min_reclaim_gib=0.0, skip="public.bloated")
            self.assertEqual(skipped, [])

        # Transactional connection (autocommit=False): missing/unprivileged pgstattuple_approx
        # rolls back savepoint cleanly without aborting the transaction.
        with chunked._connect(self.dsn, autocommit=False) as tx_conn:
            pct, method = maintenance._table_bloat_pct(tx_conn, "public.bloated", 1000, 4000)
            self.assertGreater(pct, 35.0)
            self.assertIn(method, ("pgstattuple_approx", "pg_stat_dead_ratio"))
            self.assertEqual(tx_conn.execute("SELECT 1").fetchone()[0], 1)

        # InsufficientPrivilege from non-superuser falls back cleanly to dead_ratio
        class InsufficientPrivilege(Exception):
            pass

        class _UnprivConn:
            autocommit = True

            def execute(self, sql, params=None):
                raise InsufficientPrivilege("permission denied")

        pct, method = maintenance._table_bloat_pct(_UnprivConn(), "public.bloated", 1000, 4000)
        self.assertEqual((pct, method), (80.0, "pg_stat_dead_ratio"))

    def test_repack_bloated_respects_disk_floor_load_window_lock_and_dry_run(self) -> None:
        with chunked._connect(self.dsn, autocommit=True) as conn:
            # 1) Disk floor guard (60 GB floor): 59 GB free raises Refused (never checkpoints done!)
            with self.assertRaises(disk_budget.Refused):
                maintenance._repack_bloated_one(
                    conn, "public.bloated", 2, 60, 12.0, 0.0,
                    disk_floor_gb=60.0, free_gb=lambda _p: 59.0,
                    window_check=lambda _s, _r: None, load=lambda: 1.0)

            # 2) Window lock guard: active hold raises (never checkpoints done!)
            with self.assertRaisesRegex(RuntimeError, "bloat_repack_window_held"):
                maintenance._repack_bloated_one(
                    conn, "public.bloated", 2, 60, 12.0, 0.0,
                    disk_floor_gb=60.0, free_gb=lambda _p: 200.0,
                    window_check=lambda _s, _r: "window_held: migration", load=lambda: 1.0)

            # 3) High load >=12 waits then fails closed
            slept: list[float] = []
            with self.assertRaises(RuntimeError) as err:
                maintenance._repack_bloated_one(
                    conn, "public.bloated", 2, 60, 12.0, 60.0,
                    disk_floor_gb=60.0, free_gb=lambda _p: 200.0,
                    window_check=lambda _s, _r: None,
                    load=lambda: 15.0, sleep=slept.append)
            self.assertIn("bloat_repack_load_high", str(err.exception))
            self.assertEqual(len(slept), 1)

            # 4) Dry-run reports would_repack without invoking pg_repack
            called: list[str] = []
            dry = maintenance._repack_bloated_one(
                conn, "public.bloated", 2, 60, 12.0, 0.0,
                disk_floor_gb=60.0, free_gb=lambda _p: 200.0, dry_run=True,
                window_check=lambda _s, _r: None, load=lambda: 2.0,
                repack_fn=lambda _c, t, _j, _w: called.append(t) or {})
            self.assertTrue(dry["dry_run"])
            self.assertTrue(dry["would_repack"])
            self.assertEqual(called, [])

            # 5) Real window_lock integration via sys.modules stand-in (job="pg-upkeep")
            fake = types.ModuleType("ontology.window_lock")
            fake.JOB_UNITS = {"pg-upkeep": ("plx-pg-upkeep.service",)}
            fake.refusal = lambda job, **_: "held by migration" if job == "pg-upkeep" else None
            fake.holds = lambda **_: [{"window": "train", "expired": False, "reason": "ddl"}]
            sys.modules["ontology.window_lock"] = fake
            self.addCleanup(sys.modules.pop, "ontology.window_lock", None)
            with self.assertRaisesRegex(RuntimeError, "bloat_repack_window_held"):
                maintenance._repack_bloated_one(
                    conn, "public.bloated", 2, 60, 12.0, 0.0,
                    disk_floor_gb=60.0, free_gb=lambda _p: 200.0, load=lambda: 1.0)


class ScheduleAndDiskGuardrailTests(unittest.TestCase):
    def test_pg_upkeep_timer_runs_wed_and_sun(self) -> None:
        tmr = (ROOT / "deploy/systemd/plx-pg-upkeep.timer").read_text()
        svc = (ROOT / "deploy/systemd/plx-pg-upkeep.service").read_text()
        self.assertIn("OnCalendar=Wed,Sun *-*-* 04:20:00 America/New_York", tmr)
        # it waits for a running (or retrying) nightly backup, whose snapshot blocks the reindex
        self.assertIn("plx-backup.service)\" in activating|deactivating|reloading) sleep 30", svc)
        self.assertIn("operating.pg.maintenance:autovacuum_tuning --workers 1 --disk-floor-gb 0 --budget-minutes 10", svc)
        self.assertIn("operating.pg.maintenance:reindex --workers 1 --budget-minutes 210", svc)
        self.assertIn("operating.pg.maintenance:bloat_repack --workers 1 --budget-minutes 120 --disk-floor-gb 60", svc)
        self.assertIn("TimeoutStopSec=120", svc)
        self.assertIn("[ $rc -eq 0 ] || exit $rc", svc)
        # the backup's pg_dump snapshot blocks REINDEX CONCURRENTLY: upkeep waits for it
        after = [ln for ln in svc.splitlines() if ln.startswith("After=")]
        self.assertTrue(any("plx-backup.service" in ln.split("=", 1)[1].split()
                            for ln in after), after)

    def test_upkeep_chain_runs_the_repack_after_a_blocked_reindex_and_ends_3(self) -> None:
        # the unit's own shell, with a stub interpreter whose exit code is set per job
        svc = (ROOT / "deploy/systemd/plx-pg-upkeep.service").read_text()
        start = next(ln for ln in svc.splitlines() if ln.startswith("ExecStart="))
        script = start.split("/bin/bash -c '", 1)[1].rstrip("'")
        with tempfile.TemporaryDirectory() as tmp:
            stub, ran = Path(tmp, "py"), Path(tmp, "ran")
            stub.write_text("#!/bin/bash\njob=${4##*:}; echo $job >> " + str(ran) +
                            "\nv=RC_$job; exit ${!v:-0}\n")
            stub.chmod(0o755)
            body = script.replace("/data/venv/bin/python3", str(stub))
            for rcs, want_rc, want_ran in (
                    ({}, 0, ["autovacuum_tuning", "reindex", "bloat_repack"]),
                    ({"RC_reindex": "3"}, 3, ["autovacuum_tuning", "reindex", "bloat_repack"]),
                    ({"RC_bloat_repack": "3"}, 3, ["autovacuum_tuning", "reindex",
                                                   "bloat_repack"]),
                    ({"RC_reindex": "1"}, 1, ["autovacuum_tuning", "reindex"]),
                    ({"RC_reindex": "3", "RC_bloat_repack": "1"}, 1,
                     ["autovacuum_tuning", "reindex", "bloat_repack"]),
                    ({"RC_autovacuum_tuning": "3"}, 3, ["autovacuum_tuning"])):
                with self.subTest(rcs=rcs):
                    ran.write_text("")
                    done = subprocess.run(["/bin/bash", "-c", body], env={**os.environ, **rcs},
                                          capture_output=True, text=True, timeout=30)
                    self.assertEqual(done.returncode, want_rc, done.stderr)
                    self.assertEqual(ran.read_text().split(), want_ran)

    def test_box_disk_percentage_never_alarms_above_its_floor(self) -> None:
        """Owner 12-15: the box's disk alarm is the days left at the last 3 days' rate
        (disk_forecast); a percentage used above the mount's floor is said, never alarmed
        (12-15 live: /data at 82% warned while it lost ~20 GB a day; no percentage says
        that). Covers /, /data and /data2."""
        t = ops_health.targets({})
        self.assertNotIn("host_disk_warn_pct", t)
        self.assertEqual(t["disk_forecast_days"], 10)
        self.assertEqual(ops_health.DISK_MOUNTS, ("/", "/data", "/data2"))

        fake_du = {
            "/": _DU(100 * GB, 50 * GB, 50 * GB),
            "/data": _DU(1000 * GB, 780 * GB, 220 * GB),
            "/data2": _DU(1000 * GB, 990 * GB, 11 * GB),   # 99% used, 1 GiB above its floor
        }
        checks = {
            c["name"]: c for c in ops_health.disk_usage_checks(
                t, usage=lambda m: fake_du[m], exists=lambda m: m in fake_du)
        }
        self.assertEqual(set(checks), {"disk_used:/", "disk_used:/data", "disk_used:/data2"})
        for name, c in checks.items():
            with self.subTest(name):
                self.assertEqual((c["state"], c["tier"]), ("ok", "ok"), c)
                self.assertNotIn("level", c)
                self.assertIn("days left: disk_forecast", c["detail"])
        self.assertIn("1 GiB above its 10 GiB floor", checks["disk_used:/data2"]["detail"])

    def test_box_disk_is_critical_only_at_its_floor(self) -> None:
        """12-13: /data 90.7% used with 86e9 bytes free paged critical; its floor (the line job
        admission refuses writes below, operating.disk_floor) is 60 GB. Critical means at or
        below the floor, whatever the percentage; the floor comes from the one table."""
        t = ops_health.targets({})
        floor = ops_health.mount_floor_bytes("/data")
        cases = [("live 12-13", 90.7, int(86e9), None, "80.1 GiB free, 20.1 GiB above its 60 GiB floor"),
                 ("one byte above", 99.0, floor + 1, None, "above its 60 GiB floor"),
                 ("at the floor", 93.6, floor, "critical", "at or below its 60 GiB floor"),
                 ("below, low percentage", 40.0, floor - GB, "critical", "refused"),
                 ("roomy", 50.0, 400 * GB, None, "340 GiB above")]
        for label, pct, free, level, words in cases:
            with self.subTest(label):
                c = ops_health.box_disk_check("disk_used:/data", "/data", pct, free, t)
                self.assertEqual(c.get("level"), level, c)
                self.assertEqual(c["state"], "ok" if level is None else "breach")
                self.assertIn(words, c["detail"])
        # the one floor table decides: a host override moves the line
        c = ops_health.box_disk_check("disk_used:/data", "/data", 90.7, int(86e9), t,
                                      {"PLX_DISK_FLOOR_GB_DATA": "100"})
        self.assertEqual(c["level"], "critical")

    def test_box_small_mount_never_reads_against_the_root_floor(self) -> None:
        """12-13 live: box /boot (881 MiB, 25% used, 0.6 GiB free) paged critical 'at or below
        its 10 GiB floor', the root disk's floor it inherited. /boot has its own floor (room for
        two kernel sets); a mount whose inherited floor is not below its whole size says it
        needs a floor of its own (a warning), never 'full'."""
        now = datetime(2026, 12, 13, 23, 0, tzinfo=timezone.utc)
        t = ops_health.targets({})
        size = 923_746_304
        status = {"disks": {"box": {"at": (now - timedelta(minutes=5)).isoformat(), "mounts": [
            {"mount": "/boot", "used_pct": 24.7, "avail": 661_000_000, "size": size},
            {"mount": "/boot", "used_pct": 99.0, "avail": 150_000_000, "size": size},
            {"mount": "/srv/small", "used_pct": 20.0, "avail": 4 * GB, "size": 5 * GB},
        ]}}}
        ok, full, small = ops_alarms_backup._disks(status, now, t)
        self.assertEqual((ok["state"], ok["tier"]), ("ok", "ok"), ok)
        self.assertIn("above its 0.2 GiB floor", ok["detail"])
        self.assertEqual(full["level"], "critical", full)      # really full is still critical
        self.assertEqual((small["state"], small["level"]), ("breach", "warning"), small)
        self.assertIn("no disk floor fits it", small["detail"])
        self.assertIn("operating/disk_floor.py", small["detail"])

    def test_ops_alarms_backup_disks_box_by_its_floor_sparks_critical_at_85(self) -> None:
        now = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
        t = ops_health.targets({})
        status = {
            "disks": {
                "box": {
                    "at": (now - timedelta(minutes=10)).isoformat(),
                    "mounts": [
                        {"mount": "/", "used_pct": 55.0, "avail": 45 * GB},
                        {"mount": "/data", "used_pct": 78.0, "avail": 220 * GB},
                        {"mount": "/data2", "used_pct": 85.0, "avail": 150 * GB},
                        {"mount": "/mnt/missing", "used_pct": None, "avail": 0},
                    ],
                },
                "sb4ec": {
                    "at": (now - timedelta(minutes=10)).isoformat(),
                    "mounts": [
                        {"mount": "/", "used_pct": 80.0, "avail": 200 * GB},
                    ],
                },
            }
        }
        checks = {c["name"]: c for c in ops_alarms_backup._disks(status, now, t)}
        self.assertEqual((checks["disk_used:box:/"]["state"], checks["disk_used:box:/"]["tier"]),
                         ("ok", "ok"))
        self.assertNotIn("level", checks["disk_used:box:/"])
        # 78% and 85% used, far above their floors: said, never alarmed (the days left are
        # disk_forecast's)
        for mount in ("/data", "/data2"):
            c = checks[f"disk_used:box:{mount}"]
            self.assertEqual((c["state"], c["tier"]), ("ok", "ok"), c)
            self.assertNotIn("level", c)
        self.assertTrue(checks["disk_used:box:/data2"]["detail"].startswith("box /data2 85% used"))
        # a box reading without its free bytes is not judged by its percentage: unknown
        bare = ops_alarms_backup._disks({"disks": {"box": {
            "at": (now - timedelta(minutes=10)).isoformat(),
            "mounts": [{"mount": "/data", "used_pct": 99.0}]}}}, now, t)
        self.assertEqual((bare[0]["state"], bare[0]["tier"]), ("unknown", "unknown"), bare)
        self.assertEqual(
            (checks["disk_used:box:/mnt/missing"]["state"],
             checks["disk_used:box:/mnt/missing"]["tier"]),
            ("unknown", "unknown"))
        # Backup Spark at 80% stays ok (intentionally pruned at 85% policy limit)
        self.assertEqual((checks["disk_used:sb4ec:/"]["state"], checks["disk_used:sb4ec:/"]["tier"]),
                         ("ok", "ok"))


if __name__ == "__main__":
    unittest.main()
