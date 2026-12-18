"""tools/run_cache.py and deploy/spark/spark_test.sh's use of it (isolated fixture: a temporary
repository, and two stand-in Spark homes reached through a stand-in ssh/scp that runs the real
remote script and the real tools/main_ci.py locally). A result is reused only on the identical
tree: a changed dependency runs again, a FAIL is never reused, and a report that is not a
complete main_ci run records nothing."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from tools import run_cache  # noqa: E402

SPARK_TEST = ROOT / "deploy" / "spark" / "spark_test.sh"
TREE = "a" * 40
# ssh -F cfg [-o x]... <host> <command>: the command runs in that host's own home; a job of the protocol
# (docs/spark-protocol.md: the command is always the bundle's spark_job.py) goes through FAKE_JOB
FAKE_SSH = """#!/bin/bash
while [ $# -gt 0 ]; do case "$1" in -F|-o|-p) shift 2 ;; -*) shift ;; *) break ;; esac; done
h=$1; shift; export HOME="$FAKE_SPARKS/$h"; echo "$h $*" >> "$FAKE_SPARKS/ssh.log"
case "$*" in *spark_job.py*) cd "$HOME" && exec env -u PLX_SPARK_PROTOCOL_CONFIG python3 "$FAKE_SPARKS/fake_job.py" "$h" "$*" ;; esac
cd "$HOME" && exec env -u PLX_SPARK_PROTOCOL_CONFIG bash -c "$*"
"""
# The stand-in Spark's job entry: logs "<host> <job type> <inputs>" and runs the real spark_job.py, except
# FAKE_PROBE(_<host>) stands in for the host's capacity line "cores load1 free-GB user-scope [jobs-headroom-GB]"
# (read as the real handler reads it); for test jobs FAKE_SHARD, FAKE_END_ONCE="<reason>" (the first test run
# on a host ends early with that reason, as the Spark's watchdog or the lander's preempt says it, exit 143) and
# FAKE_CUT_ONCE="<reason>" (the first on FAKE_CUT_HOST, else any host, runs for real but is cut before its
# report: only its progress and cached lines get out, exit 143)
FAKE_JOB = r"""
import json, os, re, subprocess, sys, time
sys.path.insert(0, os.environ["FAKE_ROOT"] + "/deploy/spark")
import spark_job, spark_protocol as sp
h, cmd = sys.argv[1], sys.argv[2]
line = spark_job.read_envelope()
env = json.loads(line)
framed = f"{sp.PROTOCOL} {len(line.encode())}\n".encode() + line.encode() + b"\n"
t, inp = env["job_type"], env["inputs"]
with open(os.environ["FAKE_SPARKS"] + "/ssh.log", "a") as log:
    log.write(f"{h} {t} {json.dumps(inp, sort_keys=True)}\n")
home = os.environ["HOME"]
def answer(rc, result, out=""):
    sys.stdout.write(out)
    sys.stdout.flush()
    spark_job.say(sp.make_result(env, status="ok", exit_code=rc, started=time.time(), ended=time.time(),
                                 result=result, error=None))
    sys.exit(rc)
def real():
    return subprocess.run(["bash", "-c", cmd], input=framed, capture_output=True)
probe = os.environ.get("FAKE_PROBE_" + h, os.environ.get("FAKE_PROBE"))
if t == "test_control" and inp["action"] == "probe" and probe is not None:
    try:
        answer(0, spark_job.capacity_of(probe))
    except spark_job.Failed as e:
        spark_job.say(sp.make_result(env, status="failed", exit_code=1, started=0, ended=0, result=None, error=str(e)))
        sys.exit(1)
if t == "test":
    shard = {"s7d3d/stall": (95, ""), "sb4ec/stall": (1, "1 modules: 0 pass, 0 known red, 1 FAIL\n"),
             "s7d3d/missing": (0, ""), "s7d3d/broken": (0, "2 modules: truncated\n"),
             "s7d3d/partial": (0, "2 modules: 1 pass, 0 known red, 0 FAIL\n"),
             "sb4ec/missing": (0, "1 modules: 1 pass, 0 known red, 0 FAIL\n"),
             "sb4ec/broken": (0, "1 modules: 1 pass, 0 known red, 0 FAIL\n"),
             "sb4ec/partial": (0, "1 modules: 1 pass, 0 known red, 0 FAIL\n")}.get(f"{h}/{os.environ.get('FAKE_SHARD', '')}")
    if shard:
        answer(shard[0], {"ended": None}, shard[1])
    if os.environ.get("FAKE_END_ONCE") and not os.path.exists(home + "/ended-once"):
        open(home + "/ended-once", "w").close()
        answer(143, {"ended": os.environ["FAKE_END_ONCE"]})
    if os.environ.get("FAKE_CUT_ONCE") and not os.path.exists(home + "/cut-once") \
            and os.environ.get("FAKE_CUT_HOST", h) == h:
        open(home + "/cut-once", "w").close()
        got = real()
        kept = [l for l in got.stdout.decode().splitlines(keepends=True)
                if re.match(r"^(progress: |cached pass|cached: |sharded: |skipped )", l)]
        answer(143, {"ended": os.environ["FAKE_CUT_ONCE"]}, "".join(kept))
got = subprocess.run(["bash", "-c", cmd], input=framed)
sys.exit(got.returncode)
"""
# systemd-run --user --scope [-q] [-p X]... [--] <command>: logs its arguments, runs the command as is
FAKE_SYSTEMD_RUN = """#!/bin/bash
echo "systemd-run $*" >> "$FAKE_SPARKS/ssh.log"
while [ $# -gt 0 ]; do case "$1" in --) shift; break ;; -p) shift 2 ;; -*) shift ;; *) break ;; esac; done
exec "$@"
"""
FAKE_CHOOM = "#!/bin/bash\nshift 3; exec \"$@\"\n"
FAKE_SCP = """#!/bin/bash
args=(); while [ $# -gt 0 ]; do case "$1" in -F|-o) shift 2 ;; -*) shift ;; *) args+=("$1"); shift ;; esac; done
dst=${args[-1]}; cp "${args[0]}" "$FAKE_SPARKS/${dst%%:*}/${dst#*:}"
"""
STUB_OK = "#!/bin/sh\nexit 0\n"


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.com",
                           *args], check=True, text=True, capture_output=True).stdout.strip()


def report(*lines: str) -> str:
    """A main_ci report: result lines, then the summary."""
    fails = sum(1 for line in lines if line.startswith("FAIL"))
    return "\n".join([*lines, f"{len(lines)} modules: {len(lines) - fails} pass, 0 known red, "
                      f"{fails} FAIL; 3 s with 2 workers"]) + "\n"


class SparkRunCacheTests(unittest.TestCase):
    """Spark_test.sh -> stand-in hosts -> spark_test_remote.sh -> main_ci."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = self.tmp / "repo"
        files = {
            "tools/__init__.py": "", "pkg/__init__.py": "", "pkg/tests/__init__.py": "",
            "tools/smoke-tests.txt": "pkg.tests.test_smoke\n",
            "pkg/dep.py": "VALUE = 1\n",
            "pkg/tests/test_a.py": "import unittest\nfrom pkg import dep\n\n\nclass A(unittest.TestCase):\n"
                                   "    def test_value(self):\n        self.assertEqual(dep.VALUE, 1)\n",
            "pkg/tests/test_b.py": "import unittest\n\n\nclass B(unittest.TestCase):\n"
                                   "    def test_red(self):\n        self.fail('red')\n",
            "pkg/tests/test_smoke.py": "import unittest\n\n\nclass S(unittest.TestCase):\n"
                                       "    def test_ok(self):\n        pass\n",
        }
        for name, text in files.items():
            Path(self.repo, name).parent.mkdir(parents=True, exist_ok=True)
            Path(self.repo, name).write_text(text)
        shutil.copy(ROOT / "tools" / "main_ci.py", self.repo / "tools" / "main_ci.py")
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "one")
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        for name, text in {"ssh": FAKE_SSH, "scp": FAKE_SCP, "systemd-run": FAKE_SYSTEMD_RUN,
                           "choom": FAKE_CHOOM}.items():
            (bin_dir / name).write_text(text)
            (bin_dir / name).chmod(0o755)
        # the job protocol: the box's key (made for this test) and each stand-in Spark's allowed signers
        from tests.spark_fake import FakeSpark
        keys = FakeSpark()
        self.addCleanup(keys.close)
        (self.tmp / "sparks").mkdir()
        (self.tmp / "sparks" / "fake_job.py").write_text(FAKE_JOB)
        for host in ("s7d3d", "sb4ec"):
            tests = self.tmp / "sparks" / host / "plx-tests"
            (tests / "pg" / "bin").mkdir(parents=True)
            (tests / "venv" / "bin").mkdir(parents=True)
            for stub in ("pg_ctl", "psql"):
                (tests / "pg" / "bin" / stub).write_text(STUB_OK)
                (tests / "pg" / "bin" / stub).chmod(0o755)
            os.symlink(sys.executable, tests / "venv" / "bin" / "python3")
            subprocess.run(["git", "init", "-q", "--bare", str(tests / "repo.git")], check=True)
            (self.tmp / "sparks" / host / ".config/plx").mkdir(parents=True)
            (self.tmp / "sparks" / host / ".config/plx/spark-protocol.json").write_text(
                json.dumps({"allowed_signers": str(keys.allowed)}))
        self.cache = self.tmp / "cache"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("SPARK_", "PLX_", "LAND_"))}
        self.env.update({"PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_SPARKS": str(self.tmp / "sparks"),
                         "LAND_REPO": str(self.repo), "SPARK_LOGS": str(self.tmp / "logs"),
                         "SPARK_SLOT_DIR": str(self.tmp / "slots"), "PLX_RUN_CACHE": str(self.cache),
                         "PLX_SPARK_SSH_CONFIG": str(self.tmp / "ssh_config"), "SPARK_JOBS": "2",
                         "SPARK_SYSTEMCTL": str(bin_dir / "systemctl"), "SPARK_CGROUP_USER": str(self.tmp / "cg"),
                         "PLX_SPARK_PROTOCOL_CONFIG": str(keys.config), "FAKE_ROOT": str(ROOT)})
        (bin_dir / "systemctl").write_text(f'#!/bin/bash\necho "$*" >> {self.tmp}/systemctl.log\n')
        (bin_dir / "systemctl").chmod(0o755)
        (self.tmp / "cg").mkdir()
        (self.tmp / "slots").mkdir()

    def spark(self, sha: str, *modules: str) -> tuple[int, str, str]:
        args = [a for m in modules for a in ("-t", m)]
        logs = tempfile.mkdtemp(dir=self.tmp, prefix="logs-")
        run = subprocess.run(["bash", str(SPARK_TEST), sha, *args],
                             env={**self.env, "SPARK_LOGS": logs}, text=True,
                             capture_output=True, timeout=300)
        log = run.stdout.rsplit("log ", 1)[-1].strip()
        return run.returncode, run.stdout, Path(log).read_text() if Path(log).is_file() else ""

    def test_a_tree_passes_once_and_a_changed_dependency_runs_again(self) -> None:
        one = git(self.repo, "rev-parse", "HEAD")
        code, out, log = self.spark(one, "pkg.tests.test_a", "pkg.tests.test_b")
        self.assertEqual(code, 1, out + log)
        self.assertIn("2 modules: 1 pass, 0 known red, 1 FAIL", out)
        self.assertNotIn("test_smoke", log)
        self.assertNotIn("cached pass", log)

        code, out, log = self.spark(one, "pkg.tests.test_a", "pkg.tests.test_b")
        self.assertEqual(code, 1, out + log)          # the FAIL ran again and still fails
        self.assertIn("2 modules: 1 pass, 0 known red, 1 FAIL", out)
        self.assertIn("1 run, 1 cached", out)
        self.assertRegex(log, r"(?m)^cached pass +0\.0s pkg\.tests\.test_a$")
        self.assertRegex(log, r"(?m)^FAIL +[0-9.]+s pkg\.tests\.test_b$")

        # the dependency of test_a changes: a new tree, so test_a runs (and now fails)
        Path(self.repo, "pkg", "dep.py").write_text("VALUE = 2\n")
        git(self.repo, "commit", "-qam", "two")
        two = git(self.repo, "rev-parse", "HEAD")
        code, out, log = self.spark(two, "pkg.tests.test_a")
        self.assertEqual(code, 1, out + log)
        self.assertNotIn("cached pass", log)
        self.assertRegex(log, r"(?m)^FAIL +[0-9.]+s pkg\.tests\.test_a$")

        known = subprocess.run([sys.executable, str(ROOT / "tools" / "run_cache.py"), "--cache", str(self.cache),
                                "base-known", "--repo", str(self.repo), "--base", one,
                                "pkg.tests.test_a", "pkg.tests.test_b", "pkg.tests.test_c"],
                               text=True, capture_output=True, check=True).stdout.splitlines()
        self.assertTrue(known[0].startswith("pkg.tests.test_a: green on base"), known)
        self.assertTrue(known[1].startswith("pkg.tests.test_b: red on base"), known)
        self.assertTrue(known[2].startswith("pkg.tests.test_c: not run on base"), known)

        self.env["SPARK_CACHE"] = "0"                 # asked to run everything: nothing is skipped
        code, out, log = self.spark(one, "pkg.tests.test_a")
        self.assertEqual(code, 0, out + log)
        self.assertNotIn("cached pass", log)


    def remote_run(self, sha: str, *, lander: bool = False, **env: str) -> tuple[dict, str]:
        """The test job the host was given (its inputs) and the scope it ran in ("": none)."""
        ssh_log = self.tmp / "sparks" / "ssh.log"
        ssh_log.unlink(missing_ok=True)
        ids = self.tmp / "ids.txt"
        ids.write_text("pkg.tests.test_a\n")
        args = ["--ids", str(ids)] if lander else ["-t", "pkg.tests.test_a"]
        run = subprocess.run(["bash", str(SPARK_TEST), sha, *args], text=True, capture_output=True,
                             timeout=300, env={**self.env, "SPARK_HOST": "s7d3d", "SPARK_CACHE": "0", **env})
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        lines = ssh_log.read_text().splitlines()
        got = [json.loads(line.split(" test ", 1)[1]) for line in lines if " test {" in line]
        self.assertEqual(len(got), 1, got)
        self.assertEqual(got[0]["sha"], sha)
        scope = [line for line in lines if line.startswith("systemd-run ") and "spark_test_remote.sh" in line]
        self.assertLessEqual(len(scope), 1, scope)
        return got[0], (scope[0] if scope else "")

    def test_the_reserve_is_the_floor_plus_what_other_jobs_may_still_claim(self) -> None:
        """12-10: a fixed 20-24 GB reserve on 18-26 GB free gave the lander 1 worker a Spark."""
        del self.env["SPARK_JOBS"]
        sha = git(self.repo, "rev-parse", "HEAD")
        job, cmd = self.remote_run(sha, lander=True, FAKE_PROBE="20 0.0 50 1 9")      # (50 - (6 + 9)) / 2
        self.assertEqual(job["workers"], 17)
        self.assertRegex(cmd, rf"/spark_test_remote\.sh {sha} 17$")             # the ids file's lander run
        self.assertIn("-p MemoryHigh=30464M -p MemoryMax=35G", cmd)
        self.assertRegex(cmd, r"--unit=plx-test-lander-[0-9a-f]{10}-[0-9]+-0-0 ")
        job, cmd = self.remote_run(sha, lander=True, FAKE_PROBE="20 0.0 50 1 9", SPARK_MEM_FLOOR_GB="2")
        self.assertEqual(job["workers"], 19)                                       # (50 - 11) / 2
        # an unreadable headroom falls back to the old fixed reserve (never a smaller one)
        job, cmd = self.remote_run(sha, lander=True, FAKE_PROBE="20 0.0 50 1 lots")
        self.assertEqual(job["workers"], 15)                                       # (50 - 20) / 2

    def test_the_lander_preempts_lane_runs_and_a_preempted_lane_share_runs_again(self) -> None:
        sha = git(self.repo, "rev-parse", "HEAD")
        lane = self.tmp / "cg" / "app.slice" / "plx-test-lane-abc-1-0-0.scope"
        lane.mkdir(parents=True)
        (lane / "cgroup.procs").write_text("")
        (lane / "memory.current").write_text(str(3 << 30))
        self.remote_run(sha, lander=True, FAKE_PROBE="20 0.0 50 1 0")
        self.assertIn("--user stop plx-test-lane-abc-1-0-0.scope", (self.tmp / "systemctl.log").read_text())
        end = self.tmp / "sparks" / "s7d3d" / "plx-tests" / "out" / "plx-test-lane-abc-1-0-0.scope.end"
        self.assertTrue(end.read_text().startswith("preempted by the lander"))
        lane.rmdir() if not any(lane.iterdir()) else shutil.rmtree(lane)
        claim = self.tmp / "sparks" / "s7d3d" / "plx-tests" / "lander.claim"
        claim.write_text("0")                                    # the lander's claim expired
        ssh_log = self.tmp / "sparks" / "ssh.log"
        ssh_log.unlink(missing_ok=True)
        run = subprocess.run(["bash", str(SPARK_TEST), sha, "-t", "pkg.tests.test_a"], text=True, capture_output=True,
                             timeout=300, env={**self.env, "SPARK_HOST": "s7d3d", "SPARK_CACHE": "0",
                                               "FAKE_PROBE": "20 0.0 50 1 0", "FAKE_END_ONCE": "preempted by the lander"})
        log = Path(run.stdout.rsplit("log ", 1)[-1].strip()).read_text()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr + log)
        self.assertIn("1 modules: 1 pass, 0 known red, 0 FAIL", run.stdout, log)
        self.assertIn("run ended early: preempted by the lander", log)
        self.assertIn("re-running after the lander (try 1)", log)
        self.assertEqual(sum(" test {" in l for l in ssh_log.read_text().splitlines()), 2)

    def cut_run(self, sha: str, *modules: str, **env: str) -> tuple[subprocess.CompletedProcess, str, list[dict]]:
        """spark_test.sh on ``modules`` with ``env``: (the run, its log, the test jobs' inputs each host was given)."""
        ssh_log = self.tmp / "sparks" / "ssh.log"
        ssh_log.unlink(missing_ok=True)
        run = subprocess.run(["bash", str(SPARK_TEST), sha, *(a for m in modules for a in ("-t", m))], text=True,
                             capture_output=True, timeout=300, env={**self.env, "FAKE_PROBE": "20 0.0 50 1 0", **env})
        log = Path(run.stdout.rsplit("log ", 1)[-1].strip()).read_text()
        sent = [json.loads(line.split(" test ", 1)[1]) for line in ssh_log.read_text().splitlines()
                if " test {" in line]
        return run, log, sent

    def test_a_preempted_share_runs_only_what_it_has_not_passed(self) -> None:
        """12-15 nightly: sb4ec was preempted 4 times, each try re-ran its whole share from the start
        and the suite gave up with no verdict. A try's passes are kept; the next try runs the rest."""
        sha = git(self.repo, "rev-parse", "HEAD")
        run, log, sent = self.cut_run(sha, "pkg.tests.test_a", "pkg.tests.test_b", SPARK_HOST="s7d3d",
                                      FAKE_CUT_ONCE="preempted by the lander")
        self.assertEqual(run.returncode, 1, run.stdout + log)            # test_b's FAIL is the verdict
        self.assertIn("2 modules: 1 pass, 0 known red, 1 FAIL", run.stdout)
        self.assertIn("1 run, 1 cached", run.stdout)                       # test_a ran once, in the cut try
        self.assertIn("kept 1 passes of a run cut short", log)
        self.assertRegex(log, r"(?m)^cached pass +0\.0s pkg\.tests\.test_a$")
        self.assertRegex(log, r"(?m)^FAIL +[0-9.]+s pkg\.tests\.test_b$")
        self.assertEqual(len(sent), 2, sent)
        self.assertTrue(sent[0]["share_out"].startswith("share-"), sent[0])
        self.assertEqual(sent[1]["ids"], {"name": sent[0]["share_out"], "sha256": None})   # its own share
        self.assertTrue(sent[1]["skip"]["name"].startswith("skip2-"))       # what passed, by its hash
        self.assertRegex(sent[1]["skip"]["sha256"], r"^[0-9a-f]{64}$")
        self.assertIsNone(sent[1]["shard"])                                 # never a new split
        self.assertIsNone(sent[1]["share_out"])
        # FAIL ids are never kept from a cut run: only the pass is in the cache
        self.assertEqual(run_cache.passed(self.cache, git(self.repo, "rev-parse", "HEAD^{tree}"), "spark"),
                         {"pkg.tests.test_a"})

    def test_a_preempted_host_keeps_its_own_share_beside_the_other_host(self) -> None:
        """Both hosts, one preempted after its modules ran: every id has exactly one result, none
        moved to the other host's share and none lost."""
        sha = git(self.repo, "rev-parse", "HEAD")
        for cut in ("s7d3d", "sb4ec"):
            with self.subTest(cut=cut):
                for host in ("s7d3d", "sb4ec"):
                    (self.tmp / "sparks" / host / "cut-once").unlink(missing_ok=True)
                run, log, sent = self.cut_run(sha, "pkg.tests.test_a", "pkg.tests.test_b", "pkg.tests.test_smoke",
                                              SPARK_HOST="both", SPARK_CACHE="0", FAKE_CUT_HOST=cut,
                                              FAKE_CUT_ONCE="preempted by the lander")
                self.assertEqual(run.returncode, 1, run.stdout + log)
                self.assertIn("3 modules: 2 pass, 0 known red, 1 FAIL", run.stdout, log)
                self.assertEqual(len(sent), 3, sent)                        # two shares, one re-run
                self.assertIn("re-running after the lander (try 1)", log)

    def test_a_run_past_its_bound_says_how_far_it_got_and_keeps_it(self) -> None:
        Path(self.repo, "pkg", "tests", "test_slow.py").write_text(
            "import time\nimport unittest\n\n\nclass S(unittest.TestCase):\n"
            "    def test_slow(self):\n        time.sleep(120)\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "slow")
        sha = git(self.repo, "rev-parse", "HEAD")
        started = time.monotonic()
        run, log, _sent = self.cut_run(sha, "pkg.tests.test_a", "pkg.tests.test_slow", SPARK_HOST="s7d3d",
                                       SPARK_RUN_BOUND_S="15")
        self.assertLess(time.monotonic() - started, 100)                   # ended at the bound, not the sleep
        self.assertEqual(run.returncode, 95, run.stdout + log)
        self.assertIn("incomplete: 1 of 2 modules ran, 0 failed", run.stdout, log)
        self.assertIn("run ended early: bound: the run's 15 s ran out mid-run", log)
        self.assertNotIn("infrastructure", run.stdout)
        tree = git(self.repo, "rev-parse", "HEAD^{tree}")
        self.assertEqual(run_cache.passed(self.cache, tree, "spark"), {"pkg.tests.test_a"})

    def test_incomplete_shard_cannot_be_overruled_by_another_shard(self) -> None:
        sha = git(self.repo, "rev-parse", "HEAD")
        for failure in ("stall", "missing", "broken", "partial"):
            with self.subTest(failure=failure):
                self.env.update(SPARK_HOST="both", SPARK_CACHE="0", FAKE_SHARD=failure)
                code, out, log = self.spark(sha, "pkg.tests.test_a")
                self.assertEqual(code, 95, log)
                self.assertIn("HOST s7d3d GAVE NO RESULT", log)
                # no verdict: how far it got, never a total that reads as one
                self.assertRegex(out, r"exit 95 \([0-9]+ s\): incomplete: [0-9]+ of ")
                self.assertNotIn(" modules:", out)

    def test_both_hosts_share_the_list_by_their_workers(self) -> None:
        """12-14 nightly suite: s7d3d sized to 1 worker got half the list beside sb4ec's 5."""
        del self.env["SPARK_JOBS"]
        sha = git(self.repo, "rev-parse", "HEAD")
        self.env.update(SPARK_HOST="both", SPARK_CACHE="0", FAKE_PROBE_s7d3d="20 0.0 10 1 2",
                        FAKE_PROBE_sb4ec="20 0.0 30 1 2")
        self.spark(sha, "pkg.tests.test_a")
        sent = [line for line in (self.tmp / "sparks" / "ssh.log").read_text().splitlines() if " test {" in line]
        self.assertEqual(sorted(line.split()[0] + " SHARD=" + json.loads(line.split(" test ", 1)[1])["shard"]
                                for line in sent),
                         ["s7d3d SHARD=0/2:1,11", "sb4ec SHARD=1/2:1,11"])   # (10-8)/2, (30-8)/2

    def test_a_stalled_run_is_no_verdict_and_says_why(self) -> None:
        sha = git(self.repo, "rev-parse", "HEAD")
        run = subprocess.run(["bash", str(SPARK_TEST), sha, "-t", "pkg.tests.test_a"], text=True, capture_output=True,
                             timeout=300, env={**self.env, "SPARK_HOST": "s7d3d", "SPARK_CACHE": "0", "FAKE_PROBE": "20 0.0 50 1 0",
                                               "FAKE_END_ONCE": "STALLED: under 1 CPU-second of progress in 20 min"})
        self.assertEqual(run.returncode, 95, run.stdout + run.stderr)
        log = Path(run.stdout.rsplit("log ", 1)[-1].strip()).read_text()
        self.assertIn("run ended early: STALLED", log)
        self.assertIn("HOST s7d3d GAVE NO RESULT", log)

    def test_the_lander_outweighs_a_lane_and_no_run_is_niced_pinned_or_capped(self) -> None:
        """11-18 owner: no nice, no CPU pins or caps; the lander's priority is its CPU weight;
        workers come from the host's free cores, bounded only by its free memory."""
        del self.env["SPARK_JOBS"]
        sha = git(self.repo, "rev-parse", "HEAD")
        busy_host = "20 3.4 60 1"                      # 20 cores, ~3 busy, 60 GB free, user scopes
        lane_job, lane = self.remote_run(sha, FAKE_PROBE=busy_host)
        lander_job, lander = self.remote_run(sha, lander=True, FAKE_PROBE=busy_host)
        for cmd in (lane, lander):
            self.assertNotRegex(cmd, r"\bnice\b|taskset", cmd)
        self.assertRegex(lane, r"systemd-run --user --scope -q --unit=plx-test-lane-\S+ -p CPUWeight=100 -p MemoryHigh=34816M -p MemoryMax=40G -p MemorySwapMax=512M -- choom -n 800 -- bash")
        self.assertEqual(lane_job["workers"], 17)                     # the idle cores
        self.assertIn("-p CPUWeight=1000 -p MemoryHigh=34816M -p MemoryMax=40G -p MemorySwapMax=512M -- choom -n 800 -- bash", lander)
        self.assertEqual(lander_job["workers"], 20)                   # every core
        # little free memory bounds both (the OOM guard): (24 - 20 reserve) / 2 GB a worker
        job, cmd = self.remote_run(sha, lander=True, FAKE_PROBE="20 0.0 24 1")
        self.assertRegex(cmd, r"MemoryHigh=3481M -p MemoryMax=4G -p MemorySwapMax=512M -- choom -n 800 -- bash \S+/spark_test_remote.sh ")
        self.assertEqual(job["workers"], 2)

    def test_lanes_running_together_share_the_free_memory(self) -> None:
        """Each takes
        its share, so together they never claim it several
        times; the lander keeps the whole of it."""
        import fcntl
        del self.env["SPARK_JOBS"]
        sha = git(self.repo, "rev-parse", "HEAD")
        slots = self.tmp / "slots"
        slots.mkdir(exist_ok=True)
        held = []
        for n in (1, 2):                               # two other modules hold slots 1 and 2
            f = open(slots / f"spark-slot.{n}.lock", "w")
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held.append(f)
        try:
            lane_job, lane = self.remote_run(sha, FAKE_PROBE="20 1.0 76 1")
            lander_job, lander = self.remote_run(sha, lander=True, FAKE_PROBE="20 1.0 76 1")
        finally:
            for f in held:
                f.close()
        self.assertIn("-p CPUWeight=100 -p MemoryHigh=15667M -p MemoryMax=18G -p MemorySwapMax=512M -- choom -n 800 -- bash", lane)
        self.assertEqual(lane_job["workers"], 9)                      # 18 GB / 2 GB a worker
        self.assertIn("-p CPUWeight=1000 -p MemoryHigh=48742M -p MemoryMax=56G -p MemorySwapMax=512M -- choom -n 800 -- bash", lander)
        self.assertEqual(lander_job["workers"], 20)

    def test_an_unreadable_host_or_bad_setting_fails_closed_to_a_small_unscoped_run(self) -> None:
        del self.env["SPARK_JOBS"]
        sha = git(self.repo, "rev-parse", "HEAD")
        for probe in ("", "garbage", "20 x 60 1", "0 1.0 60 1", "20 1.0 60 yes"):
            with self.subTest(probe=probe):
                job, cmd = self.remote_run(sha, lander=True, FAKE_PROBE=probe)
                self.assertEqual((cmd, job["unit"]), ("", None))     # no scope
                self.assertEqual(job["workers"], 4)                  # never "every core"
        # no user scope on the host: the run goes unscoped, still unthrottled
        job, cmd = self.remote_run(sha, FAKE_PROBE="20 1.0 60 0")
        self.assertEqual((cmd, job["unit"]), ("", None))
        self.assertEqual(job["workers"], 19)
        # nonsense settings fall back to their defaults instead of breaking the arithmetic
        job, cmd = self.remote_run(sha, lander=True, FAKE_PROBE="20 0.0 60 1", SPARK_WORKER_GB="0",
                                   SPARK_MEM_RESERVE_GB="x", SPARK_JOBS="many", SPARK_LANDER_WEIGHT="-5")
        self.assertIn("-p CPUWeight=1000 -p MemoryHigh=34816M -p MemoryMax=40G -p MemorySwapMax=512M -- choom -n 800 -- bash", cmd)
        self.assertEqual(job["workers"], 20)


class ResultRulesTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name)
        self.log = self.cache / "host.log"

    def test_only_a_complete_report_records_and_failure_tails_are_never_read(self) -> None:
        self.log.write_text("pass    1.0s pkg.tests.test_a\n")            # no summary: cut short
        self.assertEqual(run_cache.record(self.cache, TREE, "spark", [self.log]), 0)
        self.log.write_text(report("pass    1.0s pkg.tests.test_a").replace("1 modules", "2 modules"))
        self.assertEqual(run_cache.record(self.cache, TREE, "spark", [self.log]), 0)   # count mismatch
        forged = report("FAIL    1.0s pkg.tests.test_b").replace(
            "1 modules", "::error::pkg.tests.test_b failed\npass    1.0s pkg.tests.test_c\n1 modules")
        self.log.write_text(forged)                   # a test printing a result line in its tail
        self.assertEqual(run_cache.record(self.cache, TREE, "spark", [self.log]), 1)
        self.assertEqual(run_cache.passed(self.cache, TREE, "spark"), set())

    def test_a_cut_run_keeps_only_whole_pass_lines_before_any_tail(self) -> None:
        text = ("sharded: 3 modules -> 6 jobs\ncached pass    0.0s pkg.tests.test_c\n"
                "progress: pass    1.0s pkg.tests.test_a\nprogress: FAIL    2.0s pkg.tests.test_b\n"
                "progress: known red    1.0s pkg.tests.test_k\n"
                "progress: pass    1.0s pkg.tests.test_d")             # torn: no newline
        self.log.write_text(text)
        self.assertEqual(run_cache.partial_passes(text), [("pkg.tests.test_a", 1.0)])
        self.assertEqual(run_cache.record_partial(self.cache, TREE, "spark", [self.log]), ["pkg.tests.test_a"])
        self.assertEqual(run_cache.passed(self.cache, TREE, "spark"), {"pkg.tests.test_a"})
        # a torn class line never passes its whole module
        torn = "progress: pass    1.0s pkg.tests.test_d.SomeTests\nprogress: pass    1.0s pkg.tests.test_e"
        self.assertEqual(run_cache.partial_passes(torn), [("pkg.tests.test_d.SomeTests", 1.0)])
        # a failing test's output cannot forge a pass
        self.assertEqual(run_cache.partial_passes("::error::x failed\nprogress: pass 1.0s pkg.tests.test_f\n"), [])
        # the tally: every id once, a later line wins, the planned count from land_shard
        later = text + "\npass    3.0s pkg.tests.test_b\n::error::y failed\nFAIL    1.0s pkg.tests.test_z\n"
        self.assertEqual(run_cache.tally([later]), (5, 6, 0))   # c, a, b (passed later), k, d (now whole)
        self.assertEqual(run_cache.tally([text + "\n"], planned=9), (5, 6, 1))   # land_shard's count wins
        self.assertEqual(run_cache.tally(["progress: FAIL 1.0s pkg.tests.test_b\n"], planned=7), (1, 7, 1))
        self.assertEqual(run_cache.tally_line(["x\n"]), "incomplete: 0 of an unknown number of modules ran, 0 failed")

    def test_a_pass_is_reused_only_on_its_runner_kind_unmixed_and_fresh(self) -> None:
        self.log.write_text(report("pass    1.0s pkg.tests.test_a", "pass    1.0s pkg.tests.test_f.Slow",
                                   "flaky, passed alone    2.0s pkg.tests.test_g"))
        run_cache.record(self.cache, TREE, "spark", [self.log])
        self.assertEqual(run_cache.passed(self.cache, TREE, "local:box"), set())
        self.assertEqual(run_cache.passed(self.cache, TREE, "spark", now=time.time() + 25 * 3600), set())
        done = run_cache.passed(self.cache, TREE, "spark")
        self.assertEqual(done, {"pkg.tests.test_a", "pkg.tests.test_f.Slow", "pkg.tests.test_g"})
        # a module covers its classes; one class never covers its module
        self.assertTrue(run_cache.covered("pkg.tests.test_a.SomeTests", done))
        self.assertFalse(run_cache.covered("pkg.tests.test_f", done))
        self.log.write_text(report("FAIL    1.0s pkg.tests.test_g"))  # the same tree failed once too
        run_cache.record(self.cache, TREE, "spark", [self.log])
        self.assertNotIn("pkg.tests.test_g", run_cache.passed(self.cache, TREE, "spark"))

    def test_concurrent_writers_lose_and_tear_no_line(self) -> None:
        code = ("import sys; sys.path.insert(0, sys.argv[1]); from pathlib import Path; from tools import run_cache\n"
                "for k in range(100): run_cache.append(Path(sys.argv[2]), sys.argv[3], "
                "[{'id': f'm{sys.argv[4]}_{k}', 'ok': True, 'at': 1, 'env': 'spark', 'pad': 'x' * 3000}])\n")
        procs = [subprocess.Popen([sys.executable, "-c", code, str(ROOT), str(self.cache), TREE, str(n)])
                 for n in range(8)]
        self.assertEqual([p.wait() for p in procs], [0] * 8)
        lines = run_cache._results_file(self.cache, TREE).read_text().splitlines()
        self.assertEqual(len(lines), 800)
        self.assertEqual(len({json.loads(line)["id"] for line in lines}), 800)

    def test_split_balances_by_time_and_reports_cached_ids_once(self) -> None:
        ids = ["m.a", "m.b", "m.c", "m.d.Slow", "m.d.Fast"]
        timings = {"m.a": 10, "m.b": 10, "m.c": 1, "m.d": 4}
        shares = [run_cache.split(ids, {"m.c", "m.d"}, (i, 2), timings) for i in range(2)]
        self.assertEqual(sorted(shares[0][0] + shares[1][0]), ["m.a", "m.b"])
        self.assertEqual((sorted(shares[0][1]), shares[1][1]), (["m.c", "m.d.Fast", "m.d.Slow"], []))
        # a class without its own seconds never weighs its whole module's
        timings = {"m.e": 900, "m.a": 100, "m.b": 100}
        shares = [run_cache.split(["m.e.Quick", "m.a", "m.b"], set(), (i, 2), timings)[0] for i in range(2)]
        self.assertIn(["m.a", "m.e.Quick"], [sorted(s) for s in shares])
        # 12-14 suite: hosts of 1 and 5 workers share by speed, the heaviest id on the fast
        # host, never an equal half on the slow one
        ids = [f"m.x{n}" for n in range(12)]
        timings = {"m.x0": 50, **{f"m.x{n}": 10 for n in range(1, 12)}}
        spec = "{}/2:1,5"
        shares = [run_cache.split(ids, set(), run_cache.parse_shard(spec.format(i)), timings)[0]
                  for i in range(2)]
        self.assertEqual(sorted(shares[0] + shares[1]), sorted(ids))
        self.assertIn("m.x0", shares[1])
        self.assertLessEqual(sum(timings[m] for m in shares[0]), 30)
        self.assertEqual(run_cache.parse_shard("1/2"), (1, 2, [1.0, 1.0]))
        for bad in ("2/2", "0/2:1", "0/2:1,0", "x/2"):
            with self.assertRaises(ValueError):
                run_cache.parse_shard(bad)

class AffectedCacheTests(unittest.TestCase):
    """A stand-in selector counts its runs and prints what the tree holds."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = self.tmp / "repo"
        (self.repo / "tools").mkdir(parents=True)
        (self.repo / "tools" / "affected_tests.py").write_text(
            "import os, pathlib, sys, time\n"
            "with open(os.environ['COUNT'], 'a') as f: f.write('x')\n"
            "time.sleep(0.5)\n"
            "root = pathlib.Path(sys.argv[sys.argv.index('--root') + 1])\n"
            "print((root / 'mods.txt').read_text().strip())\n")
        (self.repo / "mods.txt").write_text("pkg.tests.test_a\n")
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "one")
        self.count = self.tmp / "count"
        self.count.write_text("")
        self.cache = self.tmp / "cache"

    def select(self, *args: str) -> subprocess.Popen:
        return subprocess.Popen([sys.executable, str(ROOT / "tools" / "run_cache.py"), "--cache", str(self.cache),
                                 "affected", "--base", "HEAD", *args], text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env={**os.environ, "COUNT": str(self.count)})

    def test_one_computation_per_key_and_never_for_an_uncommitted_tree(self) -> None:
        callers = [self.select("--repo", str(self.repo), "--sha", "HEAD") for _ in range(4)]
        callers.append(self.select("--root", str(self.repo)))
        outs = [c.communicate()[0] for c in callers]
        self.assertEqual(outs, ["pkg.tests.test_a\n"] * 5)
        self.assertEqual(self.count.read_text(), "x")          # computed once for all five
        (self.repo / "mods.txt").write_text("pkg.tests.test_b\n")   # uncommitted: selected fresh
        self.assertEqual(self.select("--root", str(self.repo)).communicate()[0], "pkg.tests.test_b\n")
        git(self.repo, "commit", "-qam", "two")                 # a new tree: a new key
        self.assertEqual(self.select("--root", str(self.repo)).communicate()[0], "pkg.tests.test_b\n")
        self.assertEqual(self.count.read_text(), "xxx")
        self.assertEqual(git(self.repo, "worktree", "list").count("\n"), 0)   # no checkout left behind


class SlotStatusTests(unittest.TestCase):
    def test_held_free_and_waiting_slots_are_shown_and_dead_records_dropped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "spark-runs").mkdir()
            held = os.open(d / "spark-slot.2.lock", os.O_RDWR | os.O_CREAT)
            fcntl.flock(held, fcntl.LOCK_EX)
            self.addCleanup(os.close, held)
            now = time.time()
            me, dead = os.getpid(), 2 ** 22 + 7
            for pid, state, slot in ((me, "running", "2"), (os.getppid(), "waiting", ""), (dead, "waiting", "")):
                (d / "spark-runs" / f"{pid}.json").write_text(json.dumps(
                    {"pid": pid, "sha": "c" * 40, "ids": 12, "state": state, "slot": slot,
                     "since": now - 600, "who": "lane-x"}))
            lines = run_cache.slots(d, 3, now=now)
            self.assertEqual(lines[0], "slot 1: free")
            self.assertEqual(lines[1], "slot 2: running cccccccccc (12 ids, lane-x) for 10 min")
            self.assertEqual(lines[2], "slot 3: free")
            self.assertEqual(lines[3], "waiting 1: cccccccccc (lane-x) for 10 min")
            self.assertEqual(lines[-1], "2 of 3 slots free, 1 waiting")
            self.assertFalse((d / "spark-runs" / f"{dead}.json").exists())


class CapacityProbeTests(unittest.TestCase):
    """spark_capacity.sh probe on a stand-in cgroup tree: the test Postgres's own high-water mark is
    the test runs' memory, never another job's headroom (12-16: a ``cmdlines | grep -q`` under
    pipefail failed on SIGPIPE whenever the scope had more than one process, so the test Postgres's
    33 GB peak was reserved on both Sparks and their runs got 1-5 workers)."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def process(self, argv0: str) -> int:
        proc = subprocess.Popen(["bash", "-c", f'exec -a "{argv0}" sleep 60'])
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        for _ in range(100):     # until exec has renamed it
            if Path(f"/proc/{proc.pid}/cmdline").read_bytes().startswith(argv0.encode()):
                return proc.pid
            time.sleep(0.02)
        self.fail("the stand-in process never started")

    def scope(self, name: str, pids: list[int], *, max_gb: int, cur_gb: int, peak_gb: int) -> None:
        d = self.tmp / "cg" / "app.slice" / name
        d.mkdir(parents=True)
        (d / "cgroup.procs").write_text("".join(f"{p}\n" for p in pids))
        for key, gb in (("memory.max", max_gb), ("memory.current", cur_gb), ("memory.peak", peak_gb)):
            (d / key).write_text(f"{gb << 30}\n")

    def headroom(self) -> int:
        env = {**os.environ, "HOME": str(self.tmp), "SPARK_CGROUP_USER": str(self.tmp / "cg")}
        out = subprocess.run(["bash", str(ROOT / "deploy" / "spark" / "spark_capacity.sh"), "probe"],
                             env=env, text=True, capture_output=True, timeout=60, check=True).stdout.split()
        self.assertEqual(len(out), 5, out)
        return int(out[4])

    def test_the_test_postgres_peak_is_not_another_jobs_headroom(self) -> None:
        pg = self.process(f"{self.tmp}/plx-tests/pg/bin/postgres -D {self.tmp}/plx-tests/data")
        # a scope of many processes: enough text that a reader leaving at its first match cuts the writer off
        self.scope("run-u1.scope", [pg] * 4000, max_gb=39, cur_gb=1, peak_gb=33)
        other = self.process("python3 -m some.bounded.job")
        self.scope("plx-run-job-1.scope", [other], max_gb=8, cur_gb=1, peak_gb=5)
        self.assertEqual(self.headroom(), 4)      # the other job's 5 - 1 GB, never the Postgres's 32


if __name__ == "__main__":
    unittest.main()
