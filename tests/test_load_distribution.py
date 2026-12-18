"""3-node load distribution invariants across deploy/systemd, deploy/backup, deploy/spark,
and deploy/ops: staggered timers, bounded background VM services, balanced Spark offload
routing with unified-RAM reserves, and clean local fallback for Spark-offloaded runners."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"


class LoadDistributionTest(unittest.TestCase):
    def test_sub_hourly_calendar_timers_do_not_pile_onto_minute_zero(self) -> None:
        """At most one periodic 5/10/15-min timer starts at :00, and every staggered
        calendar timer carries RandomizedDelaySec so the VM avoids simultaneous IO bursts."""
        zero_timers = []
        must_have_jitter = [
            DEPLOY / "systemd/plx-assist-readings.timer",
            DEPLOY / "systemd/plx-autopilot-follow.timer",
            DEPLOY / "systemd/plx-comm-text.timer",
            DEPLOY / "systemd/plx-document-readings.timer",
            DEPLOY / "systemd/plx-reply-drafts.timer",
            DEPLOY / "systemd/plx-truth-check.timer",
            DEPLOY / "systemd/plx-proactive-whole.timer",
            DEPLOY / "systemd/plx-search-dedup.timer",
            DEPLOY / "systemd/plx-qbank-refresh.timer",
            DEPLOY / "systemd/plx-assist-routines.timer",
            DEPLOY / "systemd/plx-doc-style.timer",
            DEPLOY / "systemd/plx-labour.timer",
            DEPLOY / "systemd/host/plx-proactive-inc.timer.d/calendar.conf",
            DEPLOY / "systemd/host/plx-ontology-pg-follow.timer.d/calendar.conf",
            DEPLOY / "systemd/host/plx-autopilot-follow.timer.d/zz-fallback.conf",
            DEPLOY / "systemd/host/plx-truth-check.timer.d/calendar.conf",
            DEPLOY / "backup/plx-restore-test.timer",
            DEPLOY / "backup/plx-capture-restore-test.timer",
            DEPLOY / "ops/host/units/user/plx-master-roll.timer",
            DEPLOY / "ops/host/units/user/claude-watchdog.timer",
            DEPLOY / "ops/host/units/user/plx-worktree-prune.timer",
        ]
        for path in must_have_jitter:
            text = path.read_text()
            self.assertRegex(text, r"(?m)^RandomizedDelaySec=", str(path.relative_to(ROOT)))
            cals = re.findall(r"(?m)^OnCalendar=(.+)$", text)
            if any(c.strip() in ("*:0/5", "*:0/10", "*:0/15", "hourly") for c in cals):
                zero_timers.append(str(path.relative_to(ROOT)))
        # Only plx-comm-text.timer remains on *:0/5 (asserted by test_deploy_release.py)
        self.assertEqual(zero_timers, ["deploy/systemd/plx-comm-text.timer"])

    def test_nightly_et_timers_do_not_collide_on_the_same_minute(self) -> None:
        """Nightly timers scheduled in America/New_York each occupy a distinct minute."""
        seen: dict[str, list[str]] = {}
        for folder in (DEPLOY / "systemd", DEPLOY / "backup", DEPLOY / "user",
                       DEPLOY / "ops/host/units/system", DEPLOY / "ops/host/units/user"):
            for path in sorted(folder.glob("*.timer")):
                text = path.read_text()
                for cal in re.findall(r"(?m)^OnCalendar=(.+)$", text):
                    m = re.match(r"^(?:[A-Za-z]+ )?\*-\*-\* (\d\d:\d\d):00 America/New_York$", cal.strip())
                    if m:
                        seen.setdefault(m.group(1), []).append(path.name)
        collisions = {t: names for t, names in seen.items() if len(names) > 1}
        self.assertEqual(collisions, {})

    def test_background_vm_services_carry_nice_io_cpu_and_memory_caps(self) -> None:
        """Heavy VM background services yield CPU, IO, and swap to interactive serving."""
        bounded = [
            "plx-assist-routines", "plx-qbank-refresh",
            "plx-comms-indexes", "plx-daily-changes", "plx-comm-text",
            "plx-assist-readings", "plx-assist-readings-fresh", "plx-assist-workflows",
            "plx-delta", "plx-delta-compact", "plx-ontology-pg-follow",
            "plx-rag-backfill", "plx-search-generation", "plx-search-follow",
            "plx-plan-pull", "plx-history-pull", "plx-doc-style", "plx-labour",
            "plx-learning",
        ]
        for name in bounded:
            text = (DEPLOY / "systemd" / f"{name}.service").read_text()
            for directive in (r"^Nice=[1-9]", r"^IOSchedulingClass=", r"^CPUWeight=",
                              r"^IOWeight=", r"^MemoryHigh=", r"^MemoryMax="):
                self.assertRegex(text, f"(?m){directive}", f"{name} missing {directive}")
        # plx-rag-backfill must never run at Nice=0 / CPUWeight=200
        rag = (DEPLOY / "systemd/plx-rag-backfill.service").read_text()
        self.assertRegex(rag, r"(?m)^Nice=15$")
        self.assertRegex(rag, r"(?m)^CPUWeight=20$")
        # Interactive web app gets explicit serving priority drop-in
        app_prio = (DEPLOY / "systemd/host/plx-app.service.d/priority.conf").read_text()
        self.assertRegex(app_prio, r"(?m)^CPUWeight=1000$")
        self.assertRegex(app_prio, r"(?m)^IOWeight=1000$")
        self.assertRegex(app_prio, r"(?m)^MemoryMax=4G$")

    def test_spark_offload_balances_s7d3d_and_sb4ec_with_unified_ram_protection(self) -> None:
        """Default Spark routing splits workloads across s7d3d and sb4ec with explicit caps,
        and spark_run.sh protects sb4ec's unified GPU+PG RAM with a 24G reserve + swap cap."""
        defaults = {}
        for name in ("search_follow.sh", "proactive_inc.sh", "assist_nightly.sh",
                     "qbank_refresh.sh", "precedence_measure.sh", "doc_style.sh",
                     "proactive_whole.sh", "comm_text.sh", "work_graph.sh"):
            text = (DEPLOY / "spark" / name).read_text()
            self.assertIn("SPARK_MEM_CAP_GB", text, name)
            self.assertIn("SPARK_CPU_WEIGHT", text, name)
            m = re.search(r"host=\$\{SPARK_HOST:-(s7d3d|sb4ec)\}|host=(s7d3d|sb4ec)", text)
            self.assertIsNotNone(m, name)
            defaults[name] = m.group(1) or m.group(2)
        self.assertEqual(defaults["search_follow.sh"], "s7d3d")
        self.assertEqual(defaults["proactive_inc.sh"], "s7d3d")
        self.assertEqual(defaults["qbank_refresh.sh"], "s7d3d")
        self.assertEqual(defaults["precedence_measure.sh"], "s7d3d")
        self.assertEqual(defaults["doc_style.sh"], "s7d3d")
        self.assertEqual(defaults["proactive_whole.sh"], "sb4ec")
        self.assertEqual(defaults["comm_text.sh"], "sb4ec")
        self.assertEqual(defaults["work_graph.sh"], "sb4ec")

        spark_run = (DEPLOY / "spark/spark_run.sh").read_text()
        # the reserve a run leaves each Spark's own services, one function since ed8b080a43
        # (also the fallback host's): run it as the script defines it
        fn = re.search(r"(?ms)^mem_reserve_of\(\) \{\n.*?^\}\n", spark_run)
        self.assertIsNotNone(fn, "spark_run.sh: mem_reserve_of")
        env = {k: v for k, v in os.environ.items() if k != "SPARK_MEM_RESERVE_GB"
               and "SECRET" not in k and "TOKEN" not in k}
        got = subprocess.run(["bash", "-c", fn.group(0) + "mem_reserve_of sb4ec; "
                              "mem_reserve_of s7d3d"], env=env, capture_output=True,
                             text=True, timeout=30)
        self.assertEqual(got.stdout.split(), ["24", "20"], got.stderr)
        self.assertIn('mem_reserve=$(mem_reserve_of "$host")', spark_run)
        # since the signed job protocol (ee771fc523) the run's scope is made on the Spark by the
        # run handler (deploy/spark/spark_job.py h_run) from the SCOPE_* inputs spark_run.sh signs
        for var in ("SCOPE_RESERVE_GB=$mem_reserve", "SCOPE_CAP_GB=$mem_cap",
                    "SCOPE_HIGH_PERCENT=$mem_high_percent", "SCOPE_CPU_WEIGHT=$cpu_weight",
                    "SCOPE_SWAP_MAX=$swap_max"):
            self.assertIn(var, spark_run)
        spark_job = (DEPLOY / "spark/spark_job.py").read_text()
        h_run = re.search(r"(?ms)^def h_run\(.*?^def ", spark_job)
        self.assertIsNotNone(h_run, "spark_job.py: h_run")
        for prop in ("CPUWeight=", "MemoryHigh=", "MemoryMax=", "MemorySwapMax=", '"choom", "-n", "800"'):
            self.assertIn(prop, h_run.group(0))
        sys.path.insert(0, str(DEPLOY / "spark"))
        try:
            import spark_job  # noqa: E402  (the handler's own limits, as it runs them)
        finally:
            sys.path.pop(0)
        # 128 GB available, sb4ec's 24 GB reserve: MemoryMax 104, MemoryHigh 85% of it
        self.assertEqual(spark_job.scope_limits(128, 24, None, 90), (104, 88))
        # a caller's cap that fits: its own 90%
        self.assertEqual(spark_job.scope_limits(128, 24, 40, 90), (40, 36))
        # a tight Spark never gets a cap under 4 GB
        self.assertEqual(spark_job.scope_limits(10, 24, None, 85), (4, 3))
        # Reject bad --mem-cap / --cpu-weight before touching ssh
        env = {k: v for k, v in os.environ.items() if "SECRET" not in k and "TOKEN" not in k}
        env["PLX_SPARK_SSH_CONFIG"] = "/nonexistent"
        for bad in (["--mem-cap", "0"], ["--mem-cap", "abc"], ["--cpu-weight", "0"]):
            got = subprocess.run(["bash", str(DEPLOY / "spark/spark_run.sh"), *bad, "--", "true"],
                                 cwd=ROOT, env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(got.returncode, 2, (bad, got.stderr))

        # Standby PG and oldmail units carry bounded RAM & swap caps
        standby_unit = (DEPLOY / "spark/spark-user/plx-spark-standby.service").read_text()
        self.assertRegex(standby_unit, r"(?m)^MemoryHigh=26G$")
        self.assertRegex(standby_unit, r"(?m)^MemoryMax=32G$")
        self.assertRegex(standby_unit, r"(?m)^MemorySwapMax=512M$")
        standby_pg = (DEPLOY / "spark/standby/postgresql.conf").read_text()
        self.assertIn("idle_in_transaction_session_timeout = '15min'", standby_pg)
        oldmail = (DEPLOY / "spark/oldmail/oldmail-store.service").read_text()
        self.assertRegex(oldmail, r"(?m)^MemoryMax=16G$")
        self.assertRegex(oldmail, r"(?m)^MemorySwapMax=512M$")

    def test_qbank_and_precedence_spark_runners_use_standby_and_fallback_on_96(self) -> None:
        """qbank_refresh.sh and precedence_measure.sh run on Spark standby when reachable
        and fall back cleanly to the local box on Spark setup/reachability exit 96."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "rel"
            spark = root / "deploy" / "spark"
            spark.mkdir(parents=True)
            (root / "RELEASE.json").write_text(json.dumps({"sha": "a" * 40}))
            for script in ("qbank_refresh.sh", "precedence_measure.sh"):
                dst = spark / script
                dst.write_text((DEPLOY / "spark" / script).read_text())
                dst.chmod(0o755)
            calls = Path(tmp) / "calls.log"
            py_stub = Path(tmp) / "py-stub"
            py_stub.write_text(f'#!/bin/bash\necho "py $*" >> {calls}\n')
            py_stub.chmod(0o755)

            # 1) Spark succeeds: local python is not called, staged output is installed
            spark_ok = Path(tmp) / "spark-ok"
            spark_ok.write_text(
                f'#!/bin/bash\necho "spark $*" >> {calls}\n'
                'prev=""; out_dir=""\n'
                'for a in "$@"; do\n'
                '  if [ "$a" = "--" ]; then break; fi\n'
                '  if [ "$prev" = "--out" ]; then out_dir="$a"; fi\n'
                '  prev="$a"\n'
                'done\n'
                'echo \'{"ok":true}\' > "$out_dir/measured.json"\n'
            )
            spark_ok.chmod(0o755)
            qdir = Path(tmp) / "qbank"
            target = Path(tmp) / "state/precedence/measured.json"
            work = Path(tmp) / "work"
            env = {**os.environ, "QBANK_PYTHON": str(py_stub), "QBANK_SPARK_RUN": str(spark_ok),
                   "PRECEDENCE_PYTHON": str(py_stub), "PRECEDENCE_SPARK_RUN": str(spark_ok)}
            got1 = subprocess.run(["bash", str(spark / "qbank_refresh.sh"), str(qdir)],
                                  env=env, capture_output=True, text=True)
            self.assertEqual(got1.returncode, 0, got1.stderr)
            got2 = subprocess.run(["bash", str(spark / "precedence_measure.sh"),
                                   str(target), str(work)],
                                  env=env, capture_output=True, text=True)
            self.assertEqual(got2.returncode, 0, got2.stderr)
            self.assertEqual(json.loads(target.read_text()), {"ok": True})
            log = calls.read_text()
            self.assertIn("--host s7d3d", log)
            self.assertIn("--pg standby", log)
            self.assertNotIn("py ", log)

            # 2) Spark unreachable (exit 96): falls back cleanly to local python
            calls.write_text("")
            spark_down = Path(tmp) / "spark-down"
            spark_down.write_text(f'#!/bin/bash\necho "spark $*" >> {calls}\nexit 96\n')
            spark_down.chmod(0o755)
            env["QBANK_SPARK_RUN"] = str(spark_down)
            env["PRECEDENCE_SPARK_RUN"] = str(spark_down)
            fb1 = subprocess.run(["bash", str(spark / "qbank_refresh.sh"), str(qdir)],
                                 env=env, capture_output=True, text=True)
            fb2 = subprocess.run(["bash", str(spark / "precedence_measure.sh"),
                                  str(target), str(work)],
                                 env=env, capture_output=True, text=True)
            self.assertEqual(fb1.returncode, 0, fb1.stderr)
            self.assertEqual(fb2.returncode, 0, fb2.stderr)
            log2 = calls.read_text()
            self.assertIn("py -m evals.qbank.bank refresh", log2)
            self.assertIn("py -m operating.source_precedence", log2)

    def test_doc_style_and_work_graph_spark_runners_install_atomically_and_fallback_on_96(self) -> None:
        """doc_style.sh and work_graph.sh run on Sparks when reachable, install atomically,
        and fall back cleanly to the local box on Spark setup/reachability exit 95-97."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "rel"
            spark = root / "deploy" / "spark"
            spark.mkdir(parents=True)
            (root / "RELEASE.json").write_text(json.dumps({"sha": "b" * 40}))
            for script in ("doc_style.sh", "work_graph.sh"):
                dst = spark / script
                dst.write_text((DEPLOY / "spark" / script).read_text())
                dst.chmod(0o755)
            calls = Path(tmp) / "calls.log"
            py_stub = Path(tmp) / "py-stub"
            py_stub.write_text(f'#!/bin/bash\necho "py $*" >> {calls}\n')
            py_stub.chmod(0o755)

            # 1) Spark succeeds: work_graph installs roles-derived.json atomically;
            #    doc_style bundles, runs learn-bundle on Spark, and runs install-out
            spark_ok = Path(tmp) / "spark-ok"
            spark_ok.write_text(
                f'#!/bin/bash\necho "spark $*" >> {calls}\n'
                'prev=""; out_dir=""; name=""\n'
                'for a in "$@"; do\n'
                '  if [ "$a" = "--" ]; then break; fi\n'
                '  if [ "$prev" = "--out" ]; then out_dir="$a"; fi\n'
                '  if [ "$prev" = "--name" ]; then name="$a"; fi\n'
                '  prev="$a"\n'
                'done\n'
                'if [ "$name" = "plx-work-graph" ]; then\n'
                '  echo \'{"roles":{"purchasing":["u1"]}}\' > "$out_dir/roles-derived.json"\n'
                'elif [ "$name" = "plx-doc-style" ]; then\n'
                '  echo \'{"schema":"plx-doc-style/v1","learned_at":"2026-12-03","templates":[]}\' > "$out_dir/templates.json"\n'
                'fi\n'
            )
            spark_ok.chmod(0o755)
            state_dir = Path(tmp) / "state"
            state_dir.mkdir()
            wg_target = state_dir / "work-graph/roles-derived.json"
            wg_work = Path(tmp) / "wg-work"
            ds_work = Path(tmp) / "ds-work"
            env = {**os.environ,
                   "DOC_STYLE_PYTHON": str(py_stub), "DOC_STYLE_SPARK_RUN": str(spark_ok),
                   "WORK_GRAPH_PYTHON": str(py_stub), "WORK_GRAPH_SPARK_RUN": str(spark_ok)}
            got1 = subprocess.run(["bash", str(spark / "doc_style.sh"), str(state_dir), str(ds_work)],
                                  env=env, capture_output=True, text=True)
            self.assertEqual(got1.returncode, 0, got1.stderr)
            got2 = subprocess.run(["bash", str(spark / "work_graph.sh"), str(wg_target), str(wg_work),
                                   "--store", "/data/plx-state/projection/ontology.sqlite",
                                   "--source", "postgres", "--role", "all", "--days", "91"],
                                  env=env, capture_output=True, text=True)
            self.assertEqual(got2.returncode, 0, got2.stderr)
            self.assertEqual(json.loads(wg_target.read_text()), {"roles": {"purchasing": ["u1"]}})
            log = calls.read_text()
            self.assertIn("--host s7d3d", log)
            self.assertIn("--host sb4ec", log)
            self.assertIn("--pg standby", log)
            self.assertIn("py -m operating.doc_style_mine bundle", log)
            self.assertIn("py -m operating.doc_style_mine install-out", log)
            self.assertNotIn("py -m operating.doc_style_mine learn ", log)
            self.assertNotIn("py -m operating.autopilot_roster", log)
            self.assertFalse((ds_work / "bundle").exists(), "bundle blobs must be cleaned up")

            # 2) Spark unreachable (exit 96): falls back cleanly to local box
            calls.write_text("")
            spark_down = Path(tmp) / "spark-down"
            spark_down.write_text(f'#!/bin/bash\necho "spark $*" >> {calls}\nexit 96\n')
            spark_down.chmod(0o755)
            env["DOC_STYLE_SPARK_RUN"] = str(spark_down)
            env["WORK_GRAPH_SPARK_RUN"] = str(spark_down)
            fb1 = subprocess.run(["bash", str(spark / "doc_style.sh"), str(state_dir), str(ds_work)],
                                 env=env, capture_output=True, text=True)
            fb2 = subprocess.run(["bash", str(spark / "work_graph.sh"), str(wg_target), str(wg_work)],
                                 env=env, capture_output=True, text=True)
            self.assertEqual(fb1.returncode, 0, fb1.stderr)
            self.assertEqual(fb2.returncode, 0, fb2.stderr)
            log2 = calls.read_text()
            self.assertIn("py -m operating.doc_style_mine learn --state", log2)
            self.assertIn("py -m operating.autopilot_roster", log2)


if __name__ == "__main__":
    unittest.main()
