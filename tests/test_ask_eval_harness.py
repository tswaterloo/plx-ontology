"""tools/ask_eval: the bench matches live or refuses, and a score is never made from nothing.

live_env.exports is driven with a fake systemd/sudo runner and fake files (isolated-fixture); score.py and
compare.py run as the CLI the runner calls, on reasoned-judge output."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "ask_eval"
sys.path.insert(0, str(TOOL))
import live_env  # noqa: E402

SETTINGS = json.loads((TOOL / "live_settings.json").read_text())


class _Done:
    def __init__(self, out="", rc=0):
        self.stdout, self.stderr, self.returncode = out, "", rc


class LiveEnvTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.api_env = self.tmp / "api.env"
        self.api_env.write_text("PLX_ASK_MODEL=claude-opus-5-5\nPLX_ASK_EFFORT=high\n# note\nPLX_ACTIONS_LIVE=1\n")
        self.host = {"bc": {"x": 1}, "entra_directory": True, "note": "live",
                     "marking_grants": {"finance": ["a"]}}
        self.bench = dict(self.host, entra_directory=False, note="bench", marking_grants={"finance": ["a", "b"]})
        (self.tmp / "live.json").write_text(json.dumps(self.host))
        (self.tmp / "bench.json").write_text(json.dumps(self.bench))
        self.files = [f"{self.api_env} (ignore_errors=no)", f"{self.tmp}/gone.env (ignore_errors=yes)"]
        self.started = os.stat(self.api_env).st_mtime + 60
        self.environment = "PLX_ONTOLOGY_PG=only PLX_HUMANIZE=rewrite"
        self.sudo = {}

    def run_fake(self, cmd):
        if cmd[:2] == ["systemctl", "show"]:
            lines = [f"Environment={self.environment}", "UnsetEnvironment=", "MainPID=42",
                     f"ExecMainStartTimestamp=@{self.started}"] + [f"EnvironmentFiles={f}" for f in self.files]
            return _Done("\n".join(lines))
        if cmd[:2] == ["sudo", "-n"]:
            return self.sudo.get(cmd[2], _Done("", 1))
        raise AssertionError(cmd)

    def read_bytes(self, p):
        if p == "/proc/42/cmdline":
            return b"\0".join([b"python3", b"-m", b"operator_api", b"serve", b"--host-config",
                               str(self.tmp / "live.json").encode(), b"--ask-workers", b"4"]) + b"\0"
        return Path(p).read_bytes()

    def exports(self):
        return live_env.exports(str(self.tmp / "bench.json"), run=self.run_fake, read_bytes=self.read_bytes, settings=SETTINGS)

    def test_carries_live_ask_settings_and_never_writes_or_sends(self):
        out = self.exports()
        self.assertEqual(out["PLX_ASK_EFFORT"], "high")
        self.assertEqual(out["PLX_ONTOLOGY_PG"], "only")
        self.assertEqual(out["ASK_WORKERS"], "4")
        self.assertNotIn("PLX_ACTIONS_LIVE", out)

    def test_later_env_file_wins_over_environment(self):
        self.environment += " PLX_ASK_EFFORT=low"
        self.assertEqual(self.exports()["PLX_ASK_EFFORT"], "high")

    def test_unclassified_live_setting_fails_closed(self):
        self.api_env.write_text(self.api_env.read_text() + "PLX_ASK_NEW_THING=1\n")
        os.utime(self.api_env, (self.started - 10, self.started - 10))
        with self.assertRaisesRegex(live_env.Drift, "PLX_ASK_NEW_THING.*does not classify"):
            self.exports()

    def test_carried_setting_in_unreadable_file_fails_closed(self):
        locked = self.tmp / "locked.env"
        locked.write_text("PLX_ASK_EFFORT=medium\n")
        locked.chmod(0)
        if os.access(locked, os.R_OK):
            self.skipTest("running as a user that reads mode-0 files")
        self.files.append(f"{locked} (ignore_errors=no)")
        self.sudo = {"stat": _Done(str(int(self.started - 5))), "grep": _Done("PLX_ASK_EFFORT=\n")}
        with self.assertRaisesRegex(live_env.Drift, "PLX_ASK_EFFORT: carried, but set in a file"):
            self.exports()

    def test_env_file_changed_after_start_fails(self):
        os.utime(self.api_env, (self.started + 30, self.started + 30))
        with self.assertRaisesRegex(live_env.Drift, "changed after plx-api started"):
            self.exports()

    def test_host_config_drift_fails_but_owner_superset_grants_pass(self):
        self.exports()   # bench grants a superset of live's: fine
        self.bench["marking_grants"] = {"finance": ["b"]}
        self.bench["bc"] = {"x": 2}
        (self.tmp / "bench.json").write_text(json.dumps(self.bench))
        with self.assertRaises(live_env.Drift) as cm:
            self.exports()
        self.assertIn("bc: differs from live", str(cm.exception))
        self.assertIn("marking_grants/finance", str(cm.exception))

    def test_stopped_api_fails(self):
        self.started = None
        orig = self.run_fake
        self.run_fake = lambda cmd: _Done("MainPID=0\nEnvironment=") if cmd[:2] == ["systemctl", "show"] else orig(cmd)
        with self.assertRaisesRegex(live_env.Drift, "not running"):
            self.exports()


class ScoreTest(unittest.TestCase):
    def _write(self, d, name, v):
        p = Path(d) / name
        p.write_text(json.dumps(v))
        return str(p)

    def _run(self, *args):
        return subprocess.run([sys.executable, *args], capture_output=True, text=True, cwd=str(TOOL))

    def test_reasoned_verdicts_are_scored_not_read_as_failures(self):
        with tempfile.TemporaryDirectory() as d:
            a = self._write(d, "a.json", {f"r{r}/h{i}": {"verdict": "pass" if i < 3 else "fail"} for r in (1, 2, 3) for i in range(4)})
            b = self._write(d, "b.json", {f"r{r}/h{i}": {"verdict": "pass" if i < 2 else ("undecidable" if i == 2 else "fail")}
                                          for r in (1, 2, 3) for i in range(4)})
            s = self._run("score.py", a)
            self.assertEqual(s.returncode, 0, s.stderr)
            self.assertIn("pass per run [3, 3, 3]", s.stdout)
            s = self._run("score.py", b)
            self.assertIn("UNDECIDABLE 3", s.stdout)
            c = self._run("compare.py", a, b)
            self.assertEqual(c.returncode, 0, c.stderr)
            self.assertIn("A: mean 3.00/4 over 3 run(s)   B: mean 2.00/4", c.stdout)
            self.assertIn("undecidable", c.stdout)

    def test_empty_grading_is_an_error_not_zero_of_zero(self):
        with tempfile.TemporaryDirectory() as d:
            s = self._run("score.py", self._write(d, "e.json", {}))
            self.assertNotEqual(s.returncode, 0)
            self.assertIn("no graded answers", s.stdout + s.stderr)

    def test_unknown_entry_shape_fails(self):
        with tempfile.TemporaryDirectory() as d:
            s = self._run("score.py", self._write(d, "x.json", {"r1/h1": {"grade": "A"}}))
            self.assertNotEqual(s.returncode, 0)


if __name__ == "__main__":
    unittest.main()
