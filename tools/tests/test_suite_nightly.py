"""Exercise the nightly shell dispatcher with local stand-ins for Git, Spark and PG."""
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest


RUNNER = Path(__file__).resolve().parents[2] / "deploy/ops/suite_nightly.sh"


class NightlyTests(unittest.TestCase):
    def dispatch(self, spark, pg=0, *, enabled=True, aggregate=None, bus=True, manager=True):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        wt = root / "tree"
        out = root / "out"
        out.mkdir()
        (out / "old.json").write_text("{}")
        (out / "latest.json").symlink_to("old.json")
        (out / "latest.txt").symlink_to("previous.txt")
        (wt / "deploy/spark").mkdir(parents=True)
        (wt / ".git").touch()
        (wt / "tools").mkdir()
        git = root / "git"
        git.write_text('#!/bin/bash\nif [ "$3" = rev-parse ]; then echo abc123; fi\n')
        git.chmod(0o700)
        # No manager or system service is contacted. The socket has no listener.
        if bus:
            with socket.socket(socket.AF_UNIX) as sock:
                sock.bind(str(root / "bus"))
        for name, body in {
            "systemd-run": "exit 43",
            "systemctl": '[[ "$*" == "--user show -p Version" && "$MANAGER" == 1 && '
                         '"$DBUS_SESSION_BUS_ADDRESS" == "unix:path=$HOME/bus" ]]',
        }.items():
            stub = root / name
            stub.write_text(f"#!/bin/bash\n{body}\n")
            stub.chmod(0o700)
        red = int(spark == 1)
        if aggregate is None:
            aggregate = f"2 modules: {2 - red} pass, 0 known red, {red} FAIL"
        (wt / "deploy/spark/spark_test.sh").write_text(
            '[[ "$1" == abc123 && "$2" == @* && "$(cat "${2#@}")" == ALL ]] || exit 42\n'
            'echo "spark log: shard diagnostics"\n'
            'echo "spark_test $1 exit $SPARK_RESULT (15 s): $AGGREGATE; log fixture"\n'
            'exit "$SPARK_RESULT"\n'
        )
        (wt / "tools/main_ci.py").write_text("from pathlib import Path\nPath('ran-local').touch()\n")
        (wt / "tools/pg_store_nightly.py").write_text(
            'import os\n'
            'assert os.environ["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=" + os.environ["XDG_RUNTIME_DIR"] + "/bus"\n'
            'print("PG invoked")\nraise SystemExit(int(os.environ["PG_RESULT"]))\n'
        )
        result = subprocess.run(
            ["bash", str(RUNNER)], cwd=root, capture_output=True, text=True, timeout=10,
            env={
                "HOME": str(root), "PATH": f"{root}:/usr/bin:/bin", "PLX_DEPLOY_ENV": "/dev/null",
                "PLX_REPO": str(wt), "PLX_VENV": str(root), "PLX_SUITE_TREE": str(wt),
                "PLX_SUITE_OUT": str(out), "PLX_SUITE_PG_STORE": str(int(enabled)),
                "SPARK_RESULT": str(spark), "PG_RESULT": str(pg), "AGGREGATE": aggregate,
                "XDG_RUNTIME_DIR": str(root), "MANAGER": str(int(manager)),
            },
        )
        self.assertFalse((root / "ran-local").exists())
        self.assertFalse((out / "latest.json").is_symlink())
        self.assertTrue((out / "old.json").is_file())
        self.assertFalse(list(out.glob("*.mods")))
        self.assertTrue((out / "latest.txt").is_symlink())
        self.assertEqual((out / "latest.txt").resolve(), next(out.glob("suite-*.txt")))
        return result, (out / "latest.txt").read_text()

    def test_infrastructure_never_runs_local_suite_or_pg(self):
        for code in (75, 95, 96, 97, 98, 99, 255):
            with self.subTest(code=code):
                result, text = self.dispatch(code)
                self.assertEqual(result.returncode, code, result.stderr)
                for report in (result.stdout, text):
                    self.assertIn("infrastructure failure", report)
                    self.assertIn(f"spark_test exit {code}", report)
                    self.assertIn("no suite verdict", report)
                    self.assertNotIn("2 modules:", report)
                self.assertIn("spark log:", text)
                self.assertNotIn("PG invoked", text)

    def test_an_incomplete_run_says_how_far_it_got_not_infrastructure_failure(self):
        """12-15: the lander preempted the suite's Spark share until it gave up, and the alarm
        said "infrastructure failure" with no count of what ran or failed."""
        result, text = self.dispatch(95, aggregate="incomplete: 1700 of 1984 modules ran, 3 failed")
        self.assertEqual(result.returncode, 95, result.stderr)
        for report in (result.stdout, text):
            self.assertIn("incomplete: 1700 of 1984 modules ran, 3 failed; no full suite verdict", report)
            self.assertNotIn("infrastructure failure", report)
        self.assertNotIn("PG invoked", text)
        # only spark_test's own incomplete line counts: any other exit stays an infrastructure failure
        result, text = self.dispatch(96, aggregate="incomplete: 1700 of 1984 modules ran, 3 failed")
        self.assertIn("Spark infrastructure failure (spark_test exit 96)", result.stdout)

    def test_missing_or_invalid_aggregate_never_starts_pg(self):
        for code, aggregate in (
            (0, "no summary"), (1, ""), (1, "0 modules: 0 pass, 0 known red, 0 FAIL"),
            (1, "2 modules: 1 pass, 1 known red, 1 FAIL"), (0, "2 modules: 1 pass, 0 known red, 1 FAIL"),
        ):
            with self.subTest(code=code, aggregate=aggregate):
                result, text = self.dispatch(code, aggregate=aggregate)
                self.assertEqual(result.returncode, 97, result.stderr)
                self.assertIn("missing or invalid aggregate", text)
                self.assertIn("no suite verdict", result.stdout)
                self.assertNotIn("PG invoked", text)

    def test_pg_requires_user_bus_and_manager(self):
        for bus, manager in ((False, True), (True, False)):
            with self.subTest(bus=bus, manager=manager):
                result, text = self.dispatch(0, bus=bus, manager=manager)
                self.assertEqual(result.returncode, 97, result.stderr)
                self.assertIn("PG infrastructure failure", result.stdout)
                self.assertIn("PG checks did not run", text)
                self.assertNotIn("PG invoked", text)

    def test_known_red_and_audit_failure_are_valid_counts(self):
        for code in (0, 1):
            result, text = self.dispatch(code, aggregate="2 modules: 1 pass, 1 known red, 0 FAIL")
            self.assertEqual(result.returncode, code, result.stderr)
            self.assertIn("PG invoked", text)

    def test_completed_verdict_and_pg_exit_precedence(self):
        for spark, pg, enabled, expected in (
            (0, 0, True, 0), (1, 0, True, 1), (0, 3, True, 3),
            (1, 3, True, 1), (0, 3, False, 0),
        ):
            with self.subTest(spark=spark, pg=pg, enabled=enabled):
                result, text = self.dispatch(spark, pg, enabled=enabled)
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertEqual("PG invoked" in text, enabled)
                for report in (result.stdout, text):
                    self.assertIn(f"2 modules: {2 - spark} pass, 0 known red, {spark} FAIL", report)
                    self.assertNotIn("infrastructure failure", report)
