"""Wave 24D Pass G P0 & P1 backend, Postgres and systemd balance tests."""
from __future__ import annotations

from decimal import Decimal
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from tests.host_install_env import isolated_env, lay_down

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"



def _load_install():
    spec = importlib.util.spec_from_file_location(
        "plx_host_install_w24d", DEPLOY / "ops" / "host" / "install.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class SystemdBalanceAndInstallReconcileTests(unittest.TestCase):
    def test_ingest_api_bg_slice_and_batch_units_have_safe_balanced_weights(self) -> None:
        ingest = (DEPLOY / "systemd" / "plx-ingest.service").read_text()
        for line in (
            "Slice=plx-bg.slice",
            "OOMScoreAdjust=500",
            "MemoryHigh=5.5G",
            "MemoryMax=7.5G",
            "MemorySwapMax=512M",
            "CPUWeight=20",
            "IOWeight=15",
        ):
            self.assertRegex(ingest, rf"(?m)^{re.escape(line)}$", line)
        ingest_oom = (DEPLOY / "systemd/host/plx-ingest.service.d/oom.conf").read_text()
        self.assertRegex(ingest_oom, r"(?m)^OOMScoreAdjust=500$")
        self.assertNotIn("OOMScoreAdjust=-300", ingest_oom)

        api_prio = (DEPLOY / "systemd/host/plx-api.service.d/priority.conf").read_text()
        self.assertRegex(api_prio, r"(?m)^CPUWeight=10000$")
        self.assertRegex(api_prio, r"(?m)^IOWeight=10000$")

        bg_slice = (DEPLOY / "systemd/plx-bg.slice").read_text()
        self.assertRegex(bg_slice, r"(?m)^MemoryHigh=22G$")
        self.assertRegex(bg_slice, r"(?m)^MemoryMax=24G$")
        self.assertRegex(bg_slice, r"(?m)^CPUWeight=15$")
        self.assertRegex(bg_slice, r"(?m)^IOWeight=10$")

        bg_units = (
            "plx-delta",
            "plx-ontology-pg-follow",
            "plx-business-views",
            "plx-autopilot-follow",
            "plx-search-follow",
            "plx-reply-drafts",
            "plx-pg-upkeep",
            "plx-team-activity",
        )
        for name in bg_units:
            text = (DEPLOY / "systemd" / f"{name}.service").read_text()
            self.assertRegex(text, r"(?m)^Slice=plx-bg\.slice$", name)
            cpu_m = re.search(r"(?m)^CPUWeight=(\d+)$", text)
            io_m = re.search(r"(?m)^IOWeight=(\d+)$", text)
            self.assertIsNotNone(cpu_m, f"{name} missing CPUWeight")
            self.assertIsNotNone(io_m, f"{name} missing IOWeight")
            self.assertTrue(15 <= int(cpu_m.group(1)) <= 20, f"{name} CPUWeight={cpu_m.group(1)}")
            self.assertTrue(10 <= int(io_m.group(1)) <= 15, f"{name} IOWeight={io_m.group(1)}")

        suite = (DEPLOY / "systemd/plx-suite.service").read_text()
        self.assertRegex(suite, r"(?m)^CPUWeight=20$")
        self.assertRegex(suite, r"(?m)^IOWeight=15$")

        # plx-delta: one memory bound, the unit's (no drop-in copy), inside plx-bg.slice
        # (its workers are fitted under it at each pool's start), positive OOMScoreAdjust
        delta_unit = (DEPLOY / "systemd/plx-delta.service").read_text()
        self.assertRegex(delta_unit, r"(?m)^MemoryHigh=14G$")
        self.assertRegex(delta_unit, r"(?m)^MemoryMax=16G$")
        self.assertRegex(delta_unit, r"(?m)^MemorySwapMax=512M$")
        for conf in (DEPLOY / "systemd/host/plx-delta.service.d").glob("*.conf"):
            self.assertNotRegex(conf.read_text(), r"(?m)^(Memory(High|Max)=|ExecStart=.*--workers)",
                                conf.name)
        delta_oom = (DEPLOY / "systemd/host/plx-delta.service.d/zz-oom-protect.conf").read_text()
        self.assertRegex(delta_oom, r"(?m)^OOMScoreAdjust=300$")
        self.assertNotIn("OOMScoreAdjust=-600", delta_oom)

        # plx-search-follow defaults to s7d3d (never hardcoded to sb4ec)
        sf_sh = (DEPLOY / "spark/search_follow.sh").read_text()
        self.assertIn("host=${SPARK_HOST:-s7d3d}", sf_sh)

    def test_a_drop_in_kept_only_in_host_d_is_drift_until_reviewed_in_deploy(self) -> None:
        """A drop-in of a plx unit whose only source is host.d (``--capture``) is installed
        by every install and was never reviewed in deploy/: --check names it, an install
        does not resolve it (it stays alarmed for a person); one deploy/ holds is no drift."""
        install = _load_install()
        with tempfile.TemporaryDirectory() as tmp:
            r = Path(tmp)
            env = isolated_env(r)
            values = install.render.load_env(env)
            layout = install.Layout(values)
            hand = layout.host_d / "system" / "plx-delta.service.d" / "zz-hand-quota.conf"
            hand.parent.mkdir(parents=True, exist_ok=True)
            hand.write_text("[Service]\nCPUQuota=300%\n")
            reviewed = "plx-delta.service.d/zz-oom-protect.conf"   # deploy/ holds it
            (layout.host_d / "system" / reviewed).write_text(
                (DEPLOY / "systemd/host" / reviewed).read_text())
            lay_down(install, values, layout)
            lines = install.drift(values, layout)
            self.assertEqual([ln for ln in lines if ln.startswith("host.d only")],
                             [f"host.d only (system): {hand}  -> fold it into deploy/ "
                              "(reviewed) or retire it in install.py"], lines)
            self.assertFalse(any(reviewed in ln for ln in lines), lines)
            self.assertFalse(any(ln.startswith(install.INSTALLS) for ln in lines
                                 if "zz-hand-quota" in ln))

    def test_postgres_heavy_background_units_keep_their_backends_bounded(self) -> None:
        """Postgres backends sit outside plx-bg.slice, so the follower's and the views' sessions
        are bounded where they start: the effective settings (unit, then its drop-ins in
        systemd's order) hold the follower to 4 workers, both at work_mem 64MB, and the
        follow, views and delta-compact units keep a MemoryMax."""
        def effective(unit: str, key: str) -> str:
            texts = [(DEPLOY / "systemd" / unit).read_text()]
            texts += [p.read_text() for p in sorted((DEPLOY / "systemd/host" / f"{unit}.d").glob("*.conf"))]
            found = [m for t in texts for m in re.findall(rf"(?m)^{key}=(.*)$", t)]
            found = [v for v in found if v.strip()]
            self.assertTrue(found, f"{unit} {key}")
            return found[-1]
        start = effective("plx-ontology-pg-follow.service", "ExecStart")
        self.assertLessEqual(int(re.search(r"--workers (\d+)", start).group(1)), 4, start)
        for unit, key in (("plx-ontology-pg-follow.service", "Environment"),
                          ("plx-business-views.service", "Environment")):
            texts = [(DEPLOY / "systemd" / unit).read_text()]
            texts += [p.read_text() for p in sorted((DEPLOY / "systemd/host" / f"{unit}.d").glob("*.conf"))]
            pg = [m for t in texts for m in re.findall(r'(?m)^Environment="PGOPTIONS=(.*)"$', t)]
            self.assertIn("work_mem=64MB", pg[-1], unit)
        for unit in ("plx-ontology-pg-follow.service", "plx-business-views.service",
                     "plx-delta-compact.service"):
            self.assertRegex(effective(unit, "MemoryMax"), r"^\d+G$", unit)

    def test_every_retired_host_drop_in_says_why_and_deploy_never_ships_one(self) -> None:
        """retired.json is the one list of what deploy/ retired: each entry says why, an
        entry without a reason or an unknown file stops the installer (a half-read list would
        reinstall what was retired), no retired path is also a file deploy/ ships (an install
        would write it and remove it), and a host.d copy retired as folded has its deploy/
        source."""
        install = _load_install()
        doc = json.loads(install.RETIRED_FILE.read_text())
        with tempfile.TemporaryDirectory() as tmp:
            r = Path(tmp)
            values = install.render.load_env(isolated_env(r))
            reviewed = install.wanted(values, install.Layout(values), overlay=False)
            shipped = set(reviewed["system"]) | set(reviewed["user"])
            for rel in install.RETIRED_DROPIN_PATHS:
                self.assertNotIn(rel, shipped, rel)
            for rel in shipped:
                self.assertFalse(install.is_retired_dropin(rel), rel)
            folded = [e["path"] for e in doc["host_d_retired"] if e["why"].startswith("folded")]
            self.assertGreater(len(folded), 10)
            for rel in folded:
                self.assertIn(rel, shipped, rel)
            for bad in ({"schema": "plx-host-retired/v1", "retired": [{"path": "plx-x.service.d/a.conf"}]},
                        {"schema": "plx-host-retired/v1", "retired": [{"path": "", "why": "x"}]},
                        {"schema": "something-else", "retired": []}):
                (r / "retired.json").write_text(json.dumps(bad))
                with mock.patch.object(install, "RETIRED_FILE", r / "retired.json"), \
                        self.assertRaises(ValueError):
                    install._retired("retired")

    def test_a_prefix_drop_in_is_named_for_every_unit_it_applies_to(self) -> None:
        """``plx-.service.d`` is systemd's prefix drop-in (every plx-*.service), not a unit
        named ``plx-``: a host.d-only one says so and is alarmed under its own key; deploy/'s
        own (the usage meter's zz-otel.conf) is reviewed, and its old host.d copy goes."""
        install = _load_install()
        with tempfile.TemporaryDirectory() as tmp:
            r = Path(tmp)
            values = install.render.load_env(isolated_env(r))
            layout = install.Layout(values)
            self.assertIn("plx-.service.d/zz-otel.conf",
                          install.wanted(values, layout, overlay=False)["system"])
            hand = layout.host_d / "system" / "plx-.service.d" / "zz-hand.conf"
            hand.parent.mkdir(parents=True, exist_ok=True)
            hand.write_text("[Service]\nNice=19\n")
            old = layout.host_d / "system" / "plx-.service.d" / "zz-otel.conf"
            old.write_text("[Service]\nEnvironmentFile=-/etc/plx/otel.env\n")
            lay_down(install, values, layout)
            keyed = install.drift_keyed(values, layout)
            self.assertEqual(keyed, [
                ("plx-.service", f"host.d only (system): {hand} [every plx-*.service (prefix "
                                 "drop-in)]  -> fold it into deploy/ (reviewed) or retire it in "
                                 "install.py"),
                ("plx-.service", f"retired drop-in (host.d/system): {old}  -> install.py "
                                 "removes it")])
            self.assertEqual(install.unit_of("plx-api@.service.d/a.conf"), "plx-api@.service")
            self.assertEqual(install.described("plx-delta.service"), "plx-delta.service")

    def test_drift_alarms_one_key_per_unit_and_clears_each_once_it_is_resolved(self) -> None:
        """A new drift is its own alarm (host-drift:<unit>), never one more line in a standing
        blob; a unit that stops drifting clears its key, the old single host-drift key goes,
        zero drift clears them all, and a failed alarm write is exit 2, never a quiet one."""
        install = _load_install()
        sys.path.insert(0, str(DEPLOY / "ops" / "host"))
        import unit_alarm
        with tempfile.TemporaryDirectory() as tmp:
            r = Path(tmp)
            env = isolated_env(r)
            values = install.render.load_env(env)
            layout = install.Layout(values)
            lay_down(install, values, layout)
            unit_alarm.raise_alarm("host-drift", "an old blob of 94 places", ops=layout.var)
            unit_alarm.raise_alarm("release", "another alarm", ops=layout.var)

            def keys() -> set[str]:
                held = json.loads((layout.var / "status.json").read_text())
                return {e["key"] for e in held.get("raised", [])}

            delta = layout.host_d / "system" / "plx-delta.service.d" / "zz-hand.conf"
            delta.parent.mkdir(parents=True, exist_ok=True)
            delta.write_text("[Service]\nCPUQuota=200%\n")
            ingest = layout.system / "plx-ingest.service"
            ingest.write_text(ingest.read_text() + "Nice=19\n")
            argv = ["--check", "--alarm", "--env", str(env)]
            with mock.patch("sys.stdout"):
                self.assertEqual(install.main(argv), 1)
            self.assertEqual(keys(), {"host-drift:plx-delta.service", "host-drift:plx-ingest.service",
                                      "release"})
            held = json.loads((layout.var / "status.json").read_text())
            message = [e["message"] for e in held["raised"]
                       if e["key"] == "host-drift:plx-delta.service"][0]
            self.assertIn("zz-hand.conf", message)
            self.assertNotIn("plx-ingest", message)

            delta.unlink()   # host.d only: never installed, so resolved once host.d drops it
            with mock.patch("sys.stdout"):
                self.assertEqual(install.main(argv), 1)
            self.assertEqual(keys(), {"host-drift:plx-ingest.service", "release"})

            lay_down(install, values, layout)
            with mock.patch("sys.stdout"):
                self.assertEqual(install.main(argv), 0)
            self.assertEqual(keys(), {"release"})

            ingest.write_text(ingest.read_text() + "Nice=19\n")
            broken = SimpleNamespace(raise_alarm=mock.Mock(side_effect=OSError("read-only")),
                                     read_json=lambda path: {}, clear_alarm=mock.Mock())
            with mock.patch.dict(sys.modules, {"unit_alarm": broken}), \
                    mock.patch("sys.stdout"), mock.patch("sys.stderr"):
                self.assertEqual(install.main(argv), 2)

    def test_a_drop_in_another_reviewed_tool_writes_has_that_one_source(self) -> None:
        """The key holders' no-core-dump drop-ins (deploy/ops/doors) are reviewed sources for
        the units deploy/ ships (and the API's preflight), never for a unit it does not; the
        standby slot's zzzz-slot.conf is plx-release's (never "no source"), and a host.d copy
        of it, which would pin an old ExecStart, is removed."""
        install = _load_install()
        with tempfile.TemporaryDirectory() as tmp:
            r = Path(tmp)
            values = install.render.load_env(isolated_env(r))
            layout = install.Layout(values)
            reviewed = install.wanted(values, layout, overlay=False)["system"]
            doors = DEPLOY / "ops/doors/files/key-hygiene"
            for rel in ("plx-api.service.d/zz-key-hygiene.conf",
                        "plx-ingest.service.d/zz-key-hygiene.conf"):
                self.assertEqual(reviewed[rel], (doors / rel).read_text())
            self.assertIn("plx-api-check@.service.d/zz-key-hygiene.conf", reviewed)
            self.assertFalse(any(rel.startswith("plx-sealed-search") for rel in reviewed))
            lay_down(install, values, layout)
            slot = layout.system / "plx-api@.service.d" / "zzzz-slot.conf"
            slot.write_text("[Service]\nExecStart=\nExecStart=/x --unix-socket /run/plx-api-%i/a\n")
            self.assertEqual(install.drift(values, layout), [])
            copy = layout.host_d / "system" / "plx-api@.service.d" / "zzzz-slot.conf"
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_text(slot.read_text())
            self.assertNotIn("plx-api@.service.d/zzzz-slot.conf", install.wanted(values, layout)["system"])
            self.assertEqual(install.drift(values, layout),
                             [f"retired drop-in (host.d/system): {copy}  -> install.py removes it"])

    def test_install_removes_retired_control_weights_and_reaches_zero_drift(self) -> None:
        install = _load_install()
        with tempfile.TemporaryDirectory() as tmp:
            r = Path(tmp)
            env = isolated_env(r)
            values = install.render.load_env(env)
            layout = install.Layout(values)

            # Seed stale retired drop-ins both on disk (/etc/systemd/system) and in host.d,
            # plus a stale host.d/system/plx-bg.slice override (6G/9G -> deploy/ 10G/14G must win),
            # retired symlinks (like plx-api@.service.d mirrored links), and a broken host.d symlink.
            stale_rels = (
                "plx-ingest.service.d/zzzz-control-weights.conf",
                "plx-api.service.d/zzzz-control-weights.conf",
                "plx-api.service.d/zz-priority.conf",
                "plx-bg.slice.d/zzzz-control-weights.conf",
                "plx-bg.slice.d/zz-unthrottle-1126.conf",
                "plx-bg.slice.d/zzz-box-protect-1129.conf",
                "plx-delta.service.d/zzz-box-protect-1125.conf",
                "plx-delta.service.d/zzz-box-protect-1129.conf",
                "plx-delta.service.d/zz-vm-calm.conf",
                "plx-delta.service.d/zz-calm.conf",
                "plx-delta.service.d/zz-bg-throttle.conf",
                "plx-delta.service.d/zzz-slice-bg-1129.conf",
                "plx-delta.service.d/zzz-release.conf",
                "plx-search-follow.service.d/zzz-spark-host-1125.conf",
                "plx-own-issued.service.d/zzz-spark-host-1125.conf",
            )
            for rel in stale_rels:
                for base in (layout.system, layout.host_d / "system"):
                    p = base / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text("[Service]\nCPUWeight=300\n")

            # Retired symlinks under /etc/systemd/system (plx-api@.service.d mirrors)
            stale_symlinks = (
                "plx-api@.service.d/zz-priority.conf",
                "plx-api@.service.d/zzzz-control-weights.conf",
            )
            for rel in stale_symlinks:
                link_p = layout.system / rel
                link_p.parent.mkdir(parents=True, exist_ok=True)
                link_p.symlink_to(layout.system / "plx-api.service.d" / link_p.name)

            # Stale host.d/system/plx-bg.slice (6G/9G) and a broken retired symlink in host.d
            stale_bg_host_d = layout.host_d / "system" / "plx-bg.slice"
            stale_bg_host_d.parent.mkdir(parents=True, exist_ok=True)
            stale_bg_host_d.write_text("[Slice]\nMemoryHigh=6G\nMemoryMax=9G\n")
            broken_host_d_link = layout.host_d / "system" / "plx-delta.service.d" / "zzzz-control-weights.conf"
            broken_host_d_link.parent.mkdir(parents=True, exist_ok=True)
            broken_host_d_link.symlink_to(r / "nonexistent-target.conf")

            # Lay down everything deploy/ renders: wanted() must skip retired drop-ins AND
            # host.d/system/plx-bg.slice so deploy/systemd/plx-bg.slice (10G/14G) wins!
            want = install.wanted(values, layout)
            for rel in (*stale_rels, *stale_symlinks):
                self.assertNotIn(rel, want["system"])
            self.assertIn("MemoryHigh=22G", want["system"]["plx-bg.slice"])
            self.assertIn("MemoryMax=24G", want["system"]["plx-bg.slice"])
            self.assertNotIn("MemoryHigh=6G", want["system"]["plx-bg.slice"])
            lay_down(install, values, layout)

            # --capture must NOT copy retired drop-ins into host.d
            for rel in stale_rels:
                (layout.host_d / "system" / rel).unlink()
            captured = install.capture(values, layout)
            self.assertEqual(captured, [])

            # --check flags every retired drop-in (both files AND symlinks) plus retired host.d overrides
            drift_lines = install.drift(values, layout)
            expected_drift = len(stale_rels) + len(stale_symlinks) + 2  # + plx-bg.slice + broken symlink
            self.assertEqual(len(drift_lines), expected_drift, drift_lines)
            self.assertTrue(all("retired drop-in" in ln for ln in drift_lines))
            self.assertTrue(any("plx-api@.service.d/zz-priority.conf" in ln for ln in drift_lines))
            self.assertTrue(any("plx-api@.service.d/zzzz-control-weights.conf" in ln for ln in drift_lines))
            self.assertTrue(any("host.d/system/plx-bg.slice" in ln or str(stale_bg_host_d) in ln for ln in drift_lines))

            # install_steps emits rm -f for every retired drop-in, symlink, and host.d/system/plx-bg.slice,
            # while NEVER emitting rm -f for /etc/systemd/system/plx-bg.slice!
            with tempfile.TemporaryDirectory() as stage:
                steps = install.install_steps(values, layout, Path(stage))
            rm_targets = {s[-1] for s in steps if len(s) >= 3 and s[-3:-1] == ["rm", "-f"]}
            for rel in (*stale_rels, *stale_symlinks):
                self.assertIn(str(layout.system / rel), rm_targets)
                (layout.system / rel).unlink()
            self.assertIn(str(stale_bg_host_d), rm_targets)
            self.assertIn(str(broken_host_d_link), rm_targets)
            self.assertNotIn(str(layout.system / "plx-bg.slice"), rm_targets)
            stale_bg_host_d.unlink()
            broken_host_d_link.unlink()

            # After removal, --check reports 0 drift!
            self.assertEqual(install.drift(values, layout), [])

    def test_pg_upkeep_load_threshold_and_resumable_deferral(self) -> None:
        from operating.pg import chunked, maintenance

        self.assertEqual(maintenance.REINDEX_MAX_LOAD, 24.0)
        self.assertEqual(maintenance.BLOAT_REPACK_MAX_LOAD, 24.0)
        self.assertTrue(issubclass(chunked.DeferResumable, RuntimeError))

        # Verify _reindex_one raises DeferResumable (subclass of RuntimeError) on sustained high load
        class _FakeConn:
            def execute(self, sql, params=None):
                cur = mock.MagicMock()
                if "to_regclass" in sql:
                    cur.fetchone.return_value = (False,)
                elif "pg_index" in sql:
                    cur.fetchall.return_value = []
                elif "pg_relation_size" in sql:
                    cur.fetchone.return_value = (1024 * 1024,)
                elif "pgstatindex" in sql:
                    cur.fetchone.return_value = (10, 1, 0, 90, 20.0)
                return cur

        with self.assertRaises(chunked.DeferResumable) as ctx:
            maintenance._reindex_one(
                _FakeConn(), "public.big_idx", 50.0, 10, 24.0, 0.0,
                load=lambda: 26.5, sleep=lambda _: None,
            )
        self.assertIn("reindex_load_high", str(ctx.exception))


class DoorOwnerOnlyAndMigrationTests(unittest.TestCase):
    def test_owner_only_materializes_handles_once_before_lock_and_skips_lock_when_empty(self) -> None:
        from operating.pg import door

        class _TraceConn:
            def __init__(self, has_rows: bool):
                self.has_rows = has_rows
                self.stmts: list[str] = []

            def execute(self, sql, params=None):
                self.stmts.append(sql)
                cur = mock.MagicMock()
                cur.rowcount = 3 if self.has_rows else 0
                cur.fetchone.return_value = (self.has_rows,)
                return cur

        handles_sql = "SELECT l.handle FROM biz.lineage l WHERE l.view = %(view)s AND EXISTS (SELECT 1)"

        # Case 1: rows match -> handles_sql runs ONCE into _door_handles BEFORE LOCK TABLE
        conn = _TraceConn(has_rows=True)
        moved = door.owner_only(conn, "biz", "biz.emails", handles_sql, {"view": "emails"})
        self.assertEqual(moved, 3)

        scan_idxs = [i for i, s in enumerate(conn.stmts) if "biz.lineage" in s]
        lock_idxs = [i for i, s in enumerate(conn.stmts) if "LOCK TABLE" in s]
        pk_idxs = [i for i, s in enumerate(conn.stmts) if "ADD PRIMARY KEY (handle)" in s]
        analyze_idxs = [i for i, s in enumerate(conn.stmts) if "ANALYZE pg_temp._door_handles" in s]
        update_idxs = [i for i, s in enumerate(conn.stmts) if "UPDATE biz.emails" in s]

        self.assertEqual(len(scan_idxs), 1, "handles_sql must execute ONCE, never twice!")
        self.assertEqual(len(lock_idxs), 1)
        self.assertLess(scan_idxs[0], lock_idxs[0], "lineage scan must finish BEFORE LOCK TABLE")
        self.assertLess(pk_idxs[0], lock_idxs[0])
        self.assertLess(analyze_idxs[0], lock_idxs[0])
        self.assertIn("pg_temp._door_handles", conn.stmts[update_idxs[0]])
        self.assertNotIn("biz.lineage", conn.stmts[update_idxs[0]])

        # Case 2: 0 rows match -> LOCK TABLE is never acquired at all
        empty_conn = _TraceConn(has_rows=False)
        moved_empty = door.owner_only(empty_conn, "biz", "biz.emails", handles_sql, {"view": "emails"})
        self.assertEqual(moved_empty, 0)
        self.assertFalse(any("LOCK TABLE" in s for s in empty_conn.stmts))

    def test_applied_owned_object_id_idx_migration_exists(self) -> None:
        mig = ROOT / "operating/pg/migrations/0105_applied_owned_object_id_idx.sql"
        self.assertTrue(mig.is_file())
        sql = mig.read_text()
        self.assertIn("CREATE INDEX IF NOT EXISTS applied_owned_object_id_idx", sql)
        self.assertIn("ON ontology.applied_owned (object_id)", sql)


class SimpleAskFastBypassSearchTimeoutsAndDisplayNumbersTests(unittest.TestCase):
    def test_records_search_propagates_subleg_timeouts_as_timed_out_sources_and_gaps(self) -> None:
        import psycopg
        from operating.ontology_tools_sql import SqlTool

        class _TimeoutError(psycopg.Error):
            sqlstate = "57014"

        tool = SqlTool(base=SimpleNamespace())
        timeouts: list[str] = []
        failures: list[str] = []

        # Simulate _typed_label_candidates, _records_chunks, _records_stemmed timing out
        class _FailConn:
            dsn = None
            _lock = mock.MagicMock()

            @property
            def _pg(self):
                pg = mock.MagicMock()
                pg.closed = False
                pg.info.transaction_status = 0
                pg.transaction.return_value.__enter__ = lambda s: s
                pg.transaction.return_value.__exit__ = lambda *a: False
                pg.execute.side_effect = _TimeoutError("canceling statement due to statement timeout")
                return pg

        conn = _FailConn()
        bound = {"q": "packaging", "w0": "%packaging%", "since": None, "until": None, "k": 11, "off": 0}
        dated = {"since": False, "until": False}
        self.assertEqual(
            tool._typed_label_candidates(conn, ["packaging"], bound, ["SharePointListItem"], 50, dated,
                                         timeouts=timeouts, failures=failures),
            [],
        )
        self.assertEqual(
            tool._records_chunks(conn, None, None, bound, ["packaging"], dated, set(), 10, lambda *a: [],
                                 kinds=("list_item",), timeouts=timeouts, failures=failures),
            [],
        )
        self.assertEqual(
            tool._records_stemmed(conn, bound, dated, set(), 10, lambda *a: [],
                                  timeouts=timeouts, failures=failures),
            [],
        )
        self.assertEqual(timeouts, ["typed_label", "chunks", "stem"])
        self.assertEqual(failures, [])

        out = tool._apply_subleg_gaps(
            {"documents": [], "searched": {"sources": ["records"]}, "gaps": [],
             "completeness": {"complete": True, "truncated": False, "returned": 0, "next_cursor": None}},
            "records", timeouts, failures,
        )
        self.assertEqual(out["timed_out_sources"], ["records"])
        self.assertFalse(out["completeness"]["complete"])
        self.assertEqual(out["completeness"]["reason"], "query_timeout")
        self.assertEqual(len(out["gaps"]), 1)
        self.assertEqual(out["gaps"][0]["reason"], "query_timeout")
        self.assertIn("typed_label", out["gaps"][0]["detail"])
        self.assertIn("chunks", out["gaps"][0]["detail"])
        self.assertIn("stem", out["gaps"][0]["detail"])

        # Re-gate ToolError("query_timeout", ...) inside _records_chunks also propagates (Nit 2)
        from operating.ontology_tools_identity import ToolError

        class _ChunkCandConn:
            dsn = None
            _lock = mock.MagicMock()

            @property
            def _pg(self):
                pg = mock.MagicMock()
                pg.closed = False
                pg.info.transaction_status = 0
                pg.transaction.return_value.__enter__ = lambda s: s
                pg.transaction.return_value.__exit__ = lambda *a: False

                def _exec(sql, params=None):
                    cur = mock.MagicMock()
                    if "to_regclass" in sql:
                        cur.fetchone.return_value = ("search.chunks",)
                    else:
                        cur.fetchall.return_value = [
                            ("Record:1", "mc_task", None, "Task 1", None, "packaging task")
                        ]
                    return cur

                pg.execute.side_effect = _exec
                return pg

        rg_timeouts: list[str] = []
        rg_failures: list[str] = []

        def _timeout_read(*_a, **_kw):
            raise ToolError("query_timeout", "statement timeout during re-gate")

        self.assertEqual(
            tool._records_chunks(
                _ChunkCandConn(), None, None, bound, ["packaging"], dated, set(), 10, _timeout_read,
                kinds=("mc_task",), timeouts=rg_timeouts, failures=rg_failures,
            ),
            [],
        )
        self.assertEqual(rg_timeouts, ["chunks:records"])
        self.assertEqual(rg_failures, [])

    def test_display_numbers_wired_in_sql_rows_and_ask_refs_without_altering_decimal_math(self) -> None:
        from operating import ontology_tools_sql_rows as sql_rows
        from operator_api import ask_refs

        # 1) SQL float artefact cleaned; small/large floats stay fixed-point (never scientific notation);
        #    non-finite floats stay safe strings; Decimal preserved exact
        self.assertEqual(sql_rows._cell(116.25000000000001), ("116.25", False))
        self.assertEqual(sql_rows._cell(0.30000000000000004), ("0.30", False))
        self.assertEqual(sql_rows._cell(1.5), ("1.5", False))
        self.assertEqual(sql_rows._cell(1e-5), ("0.00001", False))
        self.assertEqual(sql_rows._cell(1e20), ("100000000000000000000", False))
        self.assertEqual(sql_rows._cell(float("nan")), ("nan", False))
        self.assertEqual(sql_rows._cell(float("inf")), ("inf", False))
        self.assertEqual(sql_rows._cell(Decimal("116.25000000000001")), ("116.25000000000001", False))
        self.assertEqual(sql_rows._plain(2.9999999999999996), "3.00")
        self.assertEqual(sql_rows._plain(1e-5), "0.00001")
        self.assertEqual(sql_rows._plain(1e20), "100000000000000000000")
        self.assertEqual(sql_rows._plain(float("nan")), "nan")
        self.assertEqual(sql_rows._plain(float("inf")), "inf")
        # Fixed-point small/large floats trace cleanly in ask_refs._numbers_in
        self.assertIn(Decimal("0.00001"), ask_refs._numbers_in(sql_rows._plain(1e-5)))
        self.assertIn(Decimal("100000000000000000000"), ask_refs._numbers_in(sql_rows._plain(1e20)))

        # 2) ask_refs cleans float artefacts in prose & text cells while preserving fenced code blocks
        #    and tracing cleaned numerals against raw float-artefact evidence!
        rid = "sql://" + ("a" * 20)
        ev = {
            "type": "tool_call",
            "name": "plx.sql",
            "result": {
                "result": rid,
                "columns": ["unit_cost", "note"],
                "rows": [
                    {"cite": f"{rid}#row=0", "cells": ["116.25000000000001", {"untrusted_text": "cost 0.30000000000000004"}]},
                ],
                "profile": {
                    "rows": 1,
                    "columns": [
                        {"column": "unit_cost", "sum": "116.25000000000001"},
                        {"column": "note"},
                    ],
                },
            },
        }
        rendered = ask_refs.render(
            f"Unit cost is {{{{{rid}#row=0.unit_cost}}}} CAD (raw 116.25000000000001, clean 116.25; "
            f"note: {{{{{rid}#row=0.note}}}}).\n```json\n{{\"exact\": 116.25000000000001}}\n```",
            [ev],
        )
        self.assertEqual(rendered.bad, [])
        self.assertEqual(rendered.untraced, [])
        self.assertIn("Unit cost is 116.25 CAD (raw 116.25, clean 116.25; note: cost 0.30).", rendered.text)
        # A fenced block stays a fence; its words are the answer's own, polished as every
        # other word of the answer (a float artefact reads as shown), never a host value
        self.assertIn('```json\n{"exact": 116.25}\n```', rendered.text)


def setUpModule():
    # the service accounts deploy/service-users.json names, on a test host that lacks them
    from tests import hermetic_accounts
    hermetic_accounts.install()


def tearDownModule():
    from tests import hermetic_accounts
    hermetic_accounts.uninstall()


if __name__ == "__main__":
    unittest.main()
