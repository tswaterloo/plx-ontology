"""deploy/ops/lander/batch_land.sh, the live batch lander (isolated fixture: a temporary bare origin,
clone and scratch dir; a stand-in land-fast.sh that pushes the batch head to main).
Review_add.sh records the PASS and puts it back."""
from __future__ import annotations

import os
from pathlib import Path
import signal
import sys
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from tools import reviews_ledger
from tools.tests.test_api_contracts import GEN_PRISMA

ROOT = Path(__file__).resolve().parents[2]
LANDER = ROOT / "deploy" / "ops" / "lander" / "batch_land.sh"
REVIEW_ADD = ROOT / "deploy" / "ops" / "lander" / "review_add.sh"
PASSING = "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        pass\n"
# args: <batch branch> <head> -m <message> -t <module>...; pushes the head to main and prints LANDED
FAKE_LAND = """#!/bin/bash
echo "$@" >> "$FAKE_ARGS"
if [ "${FAKE_PUSH_FIRST:-0}" = 1 ]; then git -C "$FAKE_REPO" push -q origin "$2:refs/heads/main"; fi
touch "$FAKE_STARTED"; sleep "${FAKE_SLEEP:-0}"
if [ "${FAKE_INFRA:-0}" = 1 ]; then echo "NOT LANDED tests failed (exit 97): no summary"; exit 1; fi
if [ -n "${FAKE_FAIL_MODULE:-}" ]; then   # the loaded run fails this module (it passes alone)
  echo "FAIL   12.0s $FAKE_FAIL_MODULE" > "$BATCH_LAND_ROOT/runs/land/fake-batch-${1#lane/batch-}.log"
  echo "NOT LANDED tests failed (exit 1)"; exit 1; fi
git -C "$FAKE_REPO" push -q origin "$2:refs/heads/main" 2>/dev/null; echo "LANDED ${2:0:10}"
"""


# The lander's own configuration: never inherited by the lander under test. 12-11: the live lander exports
# REVIEWS_LEDGER (its real ledger) to every test it runs; this module, run by it, had its fixture lander read
# the live ledger and its review_add.sh calls would have
# recorded fixture PASSes in the live ledger.
OWN_CONFIG = ("LAND_", "BATCH_LAND_", "REVIEWS_", "PYTHONPATH")


def isolated_env(**env: str) -> dict[str, str]:
    """The caller's environment without any lander configuration, plus ``env``."""
    full = {k: v for k, v in os.environ.items() if not k.startswith(OWN_CONFIG)}
    full.update(env)
    return full


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, text=True,
                          capture_output=True).stdout.strip()


class BatchLanderShellTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        # every test runs as it does under the live lander, which exports its own configuration (its real
        # ledger included) to the tests it runs: none of it may reach the lander or review_add.sh under test
        live = self.tmp / "live-ledger.jsonl"
        live.write_text("")
        inherited = mock.patch.dict(os.environ, {
            "REVIEWS_LEDGER": str(live), "REVIEWS_REPO": str(self.tmp / "live-repo"),
            "BATCH_LAND_ROOT": str(self.tmp / "live-scratch"), "LAND_SCRIPT": "/bin/false",
            "LAND_REPO": str(self.tmp / "live-landtool"), "LAND_TIMINGS": str(self.tmp / "live-timings.json"),
            "LAND_STALL_MIN": "1", "LAND_ONCE": "0"})
        inherited.start()
        self.addCleanup(inherited.stop)
        self.addCleanup(lambda: self.assertEqual(live.read_text(), "", "a test wrote the inherited ledger"))
        self.origin = self.tmp / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        self.repo = self.tmp / "repo"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.repo)], check=True,
                       capture_output=True)
        git(self.repo, "config", "user.name", "Lander")
        git(self.repo, "config", "user.email", "lander@example.invalid")
        git(self.repo, "checkout", "-q", "-b", "main")
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "__init__.py").write_text("")
        (self.repo / "tests" / "test_ok.py").write_text(PASSING)
        (self.repo / "tools").mkdir()   # the lander reads the ledger with the batch tree's own code
        for name in ("__init__.py", "import_graph.py", "reviews_ledger.py", "security-paths.json"):
            (self.repo / "tools" / name).write_text((ROOT / "tools" / name).read_text())
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "base")
        git(self.repo, "push", "-q", "origin", "main")
        self.scratch = self.tmp / "scratch"
        self.scratch.mkdir()
        self.queue = self.scratch / "landq-batch.txt"
        self.inflight = self.scratch / "landq-batch.txt.inflight"
        self.failed = self.scratch / "landq-batch.failed"
        self.ledger = self.scratch / "reviews-ledger.jsonl"
        self.held = self.scratch / "landq-batch.needs-review"
        self.started = self.tmp / "started"
        self.args = self.tmp / "args"
        (self.tmp / "fake_land.sh").write_text(FAKE_LAND)
        (self.tmp / "quiet.sh").write_text("exit 0\n")
        self.alarms = self.tmp / "alarms"
        (self.tmp / "alarm.sh").write_text(f'echo "$*" >> {self.alarms}\n')
        (self.tmp / "alarm.sh").chmod(0o755)

    def lane(self, name: str, reviewed: bool = True, files: dict | None = None, human: bool = False) -> str:
        """``Files`` maps a path to its new text (None: delete it)."""
        git(self.repo, "checkout", "-q", "-B", f"lane/{name}", "origin/main")
        for path, text in (files or {f"{name}.txt": name + "\n"}).items():
            if text is None:
                git(self.repo, "rm", "-q", path)
            else:
                (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
                (self.repo / path).write_text(text)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", f"lane {name}")
        git(self.repo, "push", "-q", "origin", f"lane/{name}")
        sha = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-q", "--detach")
        if reviewed:
            reviews_ledger.add(self.ledger, self.repo, sha, "PASS", "reviewer-under-test", human=human)
        return sha

    def queue_line(self, name: str, sha: str) -> str:
        return f"lane/{name}|{sha}|tests.test_ok|lane {name}"

    def start(self, **env: str) -> subprocess.Popen:
        self.started.unlink(missing_ok=True)
        full = isolated_env()   # the ledger: the lander's own default, $BATCH_LAND_ROOT/reviews-ledger.jsonl
        full.update({"BATCH_LAND_ROOT": str(self.scratch), "BATCH_LAND_REPO": str(self.repo),
                     "LAND_SCRIPT": str(self.tmp / "fake_land.sh"), "LAND_QUIET": str(self.tmp / "quiet.sh"),
                     "LAND_DEPLOY": "true", "LAND_ONCE": "1", "FAKE_REPO": str(self.repo),
                     "FAKE_STARTED": str(self.started), "FAKE_ARGS": str(self.args),
                     "LAND_INFRA_NAP_S": "0", "LAND_ALARM_CMD": str(self.tmp / "alarm.sh"),
                     # the release gate reads a fixture release (none unless a test makes one), never the live one
                     "LAND_GATE_RELEASE": str(self.tmp / "gate-release"), **env})
        return subprocess.Popen(["bash", str(LANDER)], env=full, start_new_session=True,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def wait_started(self, proc: subprocess.Popen) -> None:
        deadline = time.monotonic() + 60
        while not self.started.exists():
            if proc.poll() is not None:   # it may have started land-fast and ended since the check above
                self.assertTrue(self.started.exists(), "the lander exited before land-fast started")
                return
            self.assertLess(time.monotonic(), deadline, "land-fast never started")
            time.sleep(0.1)

    def kill_batch(self, proc: subprocess.Popen) -> None:
        """SIGKILL the lander loop (an OOM kill or a stop past its timeout), then its leftover children."""
        if proc.poll() is None:
            os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=30)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def on_main(self, sha: str) -> bool:
        git(self.repo, "fetch", "-q", "origin")
        return subprocess.run(["git", "-C", str(self.repo), "merge-base", "--is-ancestor", sha, "origin/main"]
                              ).returncode == 0

    def text(self, path: Path) -> str:
        return path.read_text() if path.exists() else ""

    def with_prisma(self) -> dict[str, str]:
        """main holds the real api_contracts.py, a stand-in prisma generator and one migration
        with its schema; returns the env the generator logs through."""
        log = self.tmp / "prisma.log"
        env = {"PRISMA_LOG": str(log)}
        (self.repo / "tools" / "api_contracts.py").write_text((ROOT / "tools" / "api_contracts.py").read_text())
        (self.repo / "tools" / "gen_prisma.py").write_text(GEN_PRISMA)
        (self.repo / "operating" / "pg" / "migrations").mkdir(parents=True)
        (self.repo / "operating" / "pg" / "migrations" / "0001_base.sql").write_text("SELECT 0;\n")
        subprocess.run([sys.executable, "tools/gen_prisma.py", "pg", "--scratch-cluster"], cwd=self.repo,
                       check=True, env={**os.environ, **env})
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "prisma")
        git(self.repo, "push", "-q", "origin", "HEAD:main")
        return env

    def test_a_lane_adding_a_migration_lands_with_its_prisma_schema_regenerated(self) -> None:
        # 12-15: four landings added migrations 0131-0136 and left prisma/schema.prisma naming the old digest
        env = self.with_prisma()
        a = self.lane("a", files={"operating/pg/migrations/0002_a.sql": "SELECT 1;\n"})
        self.queue.write_text(self.queue_line("a", a) + "\n")
        self.assertEqual(self.start(**env).wait(timeout=120), 0)
        self.assertTrue(self.on_main(a))
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s", "origin/main"), "Batch: regenerate API contracts")
        self.assertIn("// 0002_a.sql", git(self.repo, "show", "origin/main:prisma/schema.prisma"))

    def test_a_generator_that_fails_on_the_tree_refuses_the_batch_with_its_reason(self) -> None:
        env = self.with_prisma()
        a = self.lane("a", files={"operating/pg/migrations/0002_a.sql": "SELEC 1;\n"})
        self.queue.write_text(self.queue_line("a", a) + "\n")
        self.assertEqual(self.start(STANDIN_PRISMA_FAIL="code", **env).wait(timeout=120), 0)
        self.assertFalse(self.on_main(a))
        self.assertFalse(self.started.exists(), "no test run for a batch whose generated files are unknown")
        failed = self.text(self.failed)
        self.assertTrue(failed.startswith(f"lane/a|{a}|"), failed)
        self.assertIn("|regenerate failed: python3 tools/gen_prisma.py", failed)
        self.assertIn("syntax error", failed)
        self.assertFalse(self.inflight.exists())

    def test_a_generator_that_fails_on_the_host_requeues_alarms_and_never_drops_the_lane(self) -> None:
        env = self.with_prisma()
        a = self.lane("a", files={"operating/pg/migrations/0002_a.sql": "SELECT 1;\n"})
        self.queue.write_text(self.queue_line("a", a) + "\n")
        self.assertEqual(self.start(STANDIN_PRISMA_FAIL="infra", **env).wait(timeout=120), 0)
        self.assertFalse(self.on_main(a))
        self.assertFalse(self.started.exists())
        self.assertEqual(self.text(self.failed), "", "never the failed list for the host's failure")
        self.assertEqual(self.text(self.queue).count(f"lane/a|{a}|"), 1, self.text(self.queue))
        self.assertFalse(self.inflight.exists())
        self.assertIn("raise lander-generator", self.text(self.alarms))
        self.assertIn("no_postgres_with_pgvector_installed", self.text(self.alarms))
        self.assertEqual(self.start(**env).wait(timeout=120), 0)
        self.assertTrue(self.on_main(a))
        self.assertEqual(self.text(self.alarms).splitlines()[-1], "clear lander-generator")

    def test_a_killed_batch_keeps_its_lanes_on_disk_and_the_restart_lands_them(self) -> None:
        a, b = self.lane("a"), self.lane("b")
        self.queue.write_text(self.queue_line("a", a) + "\n" + self.queue_line("b", b) + "\n")
        proc = self.start(FAKE_SLEEP="60")
        self.wait_started(proc)
        self.kill_batch(proc)
        self.assertEqual(self.text(self.queue), "")
        self.assertEqual(self.text(self.failed), "")
        self.assertEqual(self.inflight.read_text().splitlines(),
                         [self.queue_line("a", a), self.queue_line("b", b)])
        self.assertFalse(self.on_main(a) or self.on_main(b))

        proc = self.start(FAKE_SLEEP="0")
        self.assertEqual(proc.wait(timeout=120), 0)
        self.assertTrue(self.on_main(a) and self.on_main(b))
        self.assertFalse(self.inflight.exists())
        self.assertEqual(self.text(self.queue), "")
        self.assertEqual(self.text(self.failed), "")
        self.assertIn("recovered 2 in-flight lanes", self.text(self.scratch / "landq-batch.log"))

    def test_a_lane_that_landed_before_the_kill_is_not_requeued_or_landed_twice(self) -> None:
        a = self.lane("a")
        self.queue.write_text(self.queue_line("a", a) + "\n")
        proc = self.start(FAKE_SLEEP="60", FAKE_PUSH_FIRST="1")   # land-fast pushed, the lander died before reading it
        self.wait_started(proc)
        self.kill_batch(proc)
        self.assertTrue(self.on_main(a))
        self.assertIn(self.queue_line("a", a), self.text(self.inflight))
        b = self.lane("b")
        self.queue.write_text(self.queue_line("b", b) + "\n")
        self.args.unlink()

        proc = self.start(FAKE_SLEEP="0")
        self.assertEqual(proc.wait(timeout=120), 0)
        self.assertTrue(self.on_main(b))
        self.assertNotIn("lane/a", self.args.read_text())
        merges = git(self.repo, "log", "--format=%s", "origin/main").splitlines()
        self.assertEqual(sum(s.startswith("Batch: merge lane/a@") for s in merges), 1)
        self.assertEqual(self.text(self.queue), "")
        self.assertEqual(self.text(self.failed), "")
        self.assertFalse(self.inflight.exists())
        self.assertIn("already on origin/main: not requeued", self.text(self.scratch / "landq-batch.log"))

    def test_sigterm_lets_the_batch_in_flight_finish(self) -> None:
        a = self.lane("a")
        self.queue.write_text(self.queue_line("a", a) + "\n")
        proc = self.start(FAKE_SLEEP="3")
        self.wait_started(proc)
        os.kill(proc.pid, signal.SIGTERM)
        self.assertEqual(proc.wait(timeout=120), 0)
        self.assertTrue(self.on_main(a))
        self.assertFalse(self.inflight.exists())
        self.assertEqual(self.text(self.queue), "")
        self.assertIn("SIGTERM", self.text(self.scratch / "landq-batch.log"))

    def test_a_batch_with_no_verdict_on_the_code_never_drops_its_lanes(self) -> None:
        """        A run that gives no verdict re-queues every time; after 3 the next batches bisect instead."""
        a, b = self.lane("a"), self.lane("b")
        self.queue.write_text(self.queue_line("a", a) + "\n" + self.queue_line("b", b) + "\n")
        for _ in range(4):
            proc = self.start(FAKE_INFRA="1")
            proc.wait(timeout=120)
        self.assertEqual(self.text(self.failed), "")
        self.assertEqual(sorted(line.split("|")[:2] for line in self.text(self.queue).splitlines()),
                         sorted([["lane/a", a], ["lane/b", b]]))
        log = self.text(self.scratch / "landq-batch.log")
        self.assertIn("never dropped for it", log)
        self.assertNotIn("dropped lane/", log)
        self.assertEqual(self.text(self.scratch / "land-maxlanes").strip(), "1")
        proc = self.start()                    # the Sparks are back: both land (one per batch while bisecting)
        proc.wait(timeout=120)
        proc = self.start()
        proc.wait(timeout=120)
        self.assertTrue(self.on_main(a) and self.on_main(b))

    def test_nothing_landing_with_lanes_waiting_raises_the_host_alarm_even_mid_batch(self) -> None:
        a = self.lane("a")
        self.queue.write_text(self.queue_line("a", a) + "\n")
        (self.scratch / "land-last-landed").write_text(str(int(time.time()) - 7200))
        proc = self.start(LAND_ONCE="0", FAKE_SLEEP="60", LAND_STALL_EVERY_S="1", LAND_STALL_MIN="60")
        try:
            self.wait_started(proc)            # a batch is in flight: the loop itself is blocked
            deadline = time.monotonic() + 30
            while "lander-stall" not in self.text(self.alarms):
                self.assertLess(time.monotonic(), deadline, "no stall alarm")
                time.sleep(0.2)
        finally:
            self.kill_batch(proc)
        self.assertRegex(self.text(self.alarms), r"^raise lander-stall lander: 1 reviewed lanes waiting, nothing landed for 1[0-9]{2} min")
        self.assertIn("LANDER STALL", self.text(self.scratch / "landq-batch.log"))

    def test_a_failed_batch_whose_modules_pass_alone_lands_while_the_stall_watch_runs(self) -> None:
        """12-10 6:18-9:43 PM ET: after a failed batch the alone re-runs were awaited with a bare `wait`, which
        also waited on the never-ending stall watch; the lander hung in wait4 for 3.5 h with nothing landed."""
        a = self.lane("a")
        self.queue.write_text(self.queue_line("a", a) + "\n")
        proc = self.start(LAND_ONCE="0", FAKE_FAIL_MODULE="tests.test_ok", LAND_STALL_EVERY_S="1")
        try:
            log = self.scratch / "landq-batch.log"
            deadline = time.monotonic() + 90
            while "failing modules passed alone" not in self.text(log):
                self.assertIsNone(proc.poll(), "the lander loop exited")
                self.assertLess(time.monotonic(), deadline, "the lander hung after the alone re-runs")
                time.sleep(0.2)
            self.assertTrue(self.on_main(a))
            self.assertFalse(self.inflight.exists())
            os.kill(proc.pid, signal.SIGTERM)      # the loop is back at its naps: SIGTERM stops it promptly
            self.assertEqual(proc.wait(timeout=60), 0)
            self.assertIn("lander stopped (SIGTERM) between batches", self.text(log))
        finally:
            self.kill_batch(proc)

    def test_the_detached_stall_watch_ends_when_the_lander_loop_is_killed(self) -> None:
        """The watch is not a child of the loop (so no wait can block on it); a SIGKILLed loop leaves no watch behind."""
        proc = self.start(LAND_ONCE="0", LAND_STALL_EVERY_S="1")
        try:
            def lander_procs() -> list[str]:
                out = subprocess.run(["pgrep", "-s", str(proc.pid), "-f", str(LANDER)], capture_output=True, text=True)
                return [p for p in out.stdout.split() if p != str(proc.pid)]
            deadline = time.monotonic() + 30
            while not lander_procs():
                self.assertLess(time.monotonic(), deadline, "no stall watch started")
                time.sleep(0.2)
            os.kill(proc.pid, signal.SIGKILL)
            proc.wait(timeout=30)
            deadline = time.monotonic() + 30
            while lander_procs():
                self.assertLess(time.monotonic(), deadline, "the stall watch outlived the killed lander loop")
                time.sleep(0.2)
        finally:
            self.kill_batch(proc)

    def test_an_unreviewed_lane_is_held_with_a_needs_review_line_and_lands_once_review_add_records_it(self) -> None:
        a, b = self.lane("a"), self.lane("b", reviewed=False)
        c = self.lane("c")
        reviews_ledger.add(self.ledger, self.repo, c, "FAIL", "second-reviewer")   # withdraws c's PASS
        lines = [self.queue_line(x, y) for x, y in (("a", a), ("b", b), ("c", c))]
        self.queue.write_text("\n".join(lines) + "\n")
        proc = self.start()
        self.assertEqual(proc.wait(timeout=120), 0)
        self.assertTrue(self.on_main(a))
        self.assertFalse(self.on_main(b) or self.on_main(c))
        self.assertEqual(self.held.read_text().splitlines(), lines[1:])
        self.assertEqual(self.text(self.queue), "")
        self.assertEqual(self.text(self.failed), "")
        self.assertFalse(self.inflight.exists())
        log = self.text(self.scratch / "landq-batch.log")
        self.assertIn(f"needs review: held lane/b@{b[:10]}", log)
        self.assertIn(f"newest review of {c[:10]} is FAIL", log)

        env = isolated_env(LAND_GATE_RELEASE=str(self.tmp / "gate-release"), BATCH_LAND_ROOT=str(self.scratch), REVIEWS_REPO=str(self.repo),
                           REVIEWS_TREE=str(ROOT))
        bad = subprocess.run(["bash", str(REVIEW_ADD), b, "LGTM", "rev"], env=env, capture_output=True, text=True)
        self.assertEqual(bad.returncode, 2, bad.stderr)    # an unknown verdict records nothing
        done = subprocess.run(["bash", str(REVIEW_ADD), b[:10], "pass", "plx-reviewer-focused"], env=env,
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.text(self.queue).splitlines(), [lines[1]])
        self.assertEqual(self.held.read_text().splitlines(), [lines[2]])
        self.assertIn(f"RELEASED (review recorded, back in the queue) lane/b@{b[:10]}",
                      self.text(self.scratch / "landq-batch.log"))
        proc = self.start()
        self.assertEqual(proc.wait(timeout=120), 0)
        self.assertTrue(self.on_main(b))
        self.assertFalse(self.on_main(c))

    def test_before_the_ledger_is_on_main_a_lane_is_not_held_and_the_log_says_so(self) -> None:
        git(self.repo, "rm", "-q", "tools/reviews_ledger.py")
        git(self.repo, "commit", "-q", "-m", "main without the ledger")
        git(self.repo, "push", "-q", "origin", "main")
        a = self.lane("a", reviewed=False)
        self.queue.write_text(self.queue_line("a", a) + "\n")
        self.assertEqual(self.start().wait(timeout=120), 0)
        self.assertTrue(self.on_main(a))
        self.assertEqual(self.text(self.held), "")
        self.assertIn(f"review ledger not on origin/main yet: lane/a@{a[:10]} not checked",
                      self.text(self.scratch / "landq-batch.log"))

    def test_a_lane_deleting_the_ledger_code_does_not_wave_later_lanes_of_its_batch_through(self) -> None:
        x = self.lane("x", files={"tools/reviews_ledger.py": None, "tools/security-paths.json": None},
                      human=True)
        y = self.lane("y", reviewed=False)
        self.queue.write_text(self.queue_line("x", x) + "\n" + self.queue_line("y", y) + "\n")
        self.assertEqual(self.start().wait(timeout=120), 0)
        self.assertTrue(self.on_main(x))
        self.assertFalse(self.on_main(y))
        self.assertEqual(self.held.read_text().splitlines(), [self.queue_line("y", y)])
        self.assertNotIn("not on origin/main yet", self.text(self.scratch / "landq-batch.log"))

    def test_a_security_path_change_needs_a_human_recorded_pass(self) -> None:
        s = self.lane("s", files={"deploy/ops/lander/batch_land.sh": "# changed\n"})
        self.queue.write_text(self.queue_line("s", s) + "\n")
        self.assertEqual(self.start().wait(timeout=120), 0)
        self.assertFalse(self.on_main(s))
        self.assertIn("changes security paths (deploy/ops/lander/batch_land.sh)",
                      self.text(self.scratch / "landq-batch.log"))
        env = isolated_env(LAND_GATE_RELEASE=str(self.tmp / "gate-release"), BATCH_LAND_ROOT=str(self.scratch), REVIEWS_REPO=str(self.repo),
                           REVIEWS_TREE=str(ROOT))
        done = subprocess.run(["bash", str(REVIEW_ADD), s, "PASS", "a named person", "--human"], env=env,
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.start().wait(timeout=120), 0)
        self.assertTrue(self.on_main(s))


    def test_a_blocking_release_gate_holds_the_queue_and_says_why_once(self) -> None:
        """12-13 stability gate: while operating.release_gate says a broken alarm opened within an
        hour of the live release, no batch is taken (the queue is kept) and the reason is logged
        once; a gate that crashes holds too (fail closed); an open gate lands as before."""
        rel = self.tmp / "gate-release"
        (rel / "operating").mkdir(parents=True)
        (rel / "operating" / "__init__.py").write_text("")
        gate = rel / "operating" / "release_gate.py"
        sha = self.lane("gated")
        self.queue.write_text(self.queue_line("gated", sha) + "\n")
        for body, said in (("print('release gate: landings held: 1 broken alarm(s) opened within 60 min')\n"
                            "raise SystemExit(3)", "release gate: landings held"),
                           ("raise RuntimeError('boom')", "release gate failed (exit 1): landings held")):
            gate.write_text("import sys\n" + body + "\n")
            for _ in range(2):
                proc = self.start(LAND_GATE_PY=sys.executable)
                proc.wait(timeout=120)
            self.assertFalse(self.started.exists(), "a batch was taken past a closed gate")
            self.assertEqual(self.queue.read_text().strip(), self.queue_line("gated", sha))
            log = (self.scratch / "landq-batch.log").read_text()
            self.assertEqual(log.count(said), 1, log)
        gate.write_text("print('release gate: open (release x)')\n")
        proc = self.start(LAND_GATE_PY=sys.executable)
        proc.wait(timeout=300)
        self.assertIn("release gate: open", (self.scratch / "landq-batch.log").read_text())
        self.assertTrue(self.started.exists(), "an open gate did not land")

    def test_a_holding_gate_takes_only_the_lanes_reviewed_as_the_fix_for_its_alarm(self) -> None:
        """A
        pick that fails or names none takes nothing."""
        rel = self.tmp / "gate-release"
        (rel / "operating").mkdir(parents=True)
        (rel / "operating" / "__init__.py").write_text("")
        picks = self.tmp / "picks"
        (rel / "operating" / "release_gate.py").write_text(
            "print('release gate: landings held: 1 broken alarm(s) opened within 60 min')\n"
            "raise SystemExit(3)\n")
        (rel / "tools").mkdir()
        (rel / "tools" / "__init__.py").write_text("")
        (rel / "tools" / "reviews_ledger.py").write_text(   # the live release's gate-pick
            "import sys\n"
            "assert 'gate-pick' in sys.argv, sys.argv\n"
            f"text = open({str(picks)!r}).read()\n"
            "if text == 'crash':\n"
            "    raise RuntimeError('boom')\n"
            "for line in text.splitlines():\n"
            "    print(line)\n"
            "    print('release gate: ' + line.split('|')[0] + ' is the reviewed fix for unit:plx-x.service',"
            " file=sys.stderr)\n")
        fix, other = self.lane("fix"), self.lane("other")
        lines = [self.queue_line("other", other), self.queue_line("fix", fix)]
        self.queue.write_text("\n".join(lines) + "\n")
        for body in ("", "crash"):   # none named, or the pick itself broken: nothing is taken
            picks.write_text(body)
            self.start(LAND_GATE_PY=sys.executable).wait(timeout=120)
            self.assertFalse(self.started.exists(), f"a batch was taken past a closed gate ({body!r})")
            self.assertEqual(self.queue.read_text().splitlines(), lines)
        self.assertIn("release gate pick failed (exit 1): every lane held",
                      (self.scratch / "landq-batch.log").read_text())
        picks.write_text(lines[1] + "\n")
        self.start(LAND_GATE_PY=sys.executable).wait(timeout=300)
        self.assertTrue(self.on_main(fix), "the reviewed fix did not land past its alarm")
        self.assertFalse(self.on_main(other), "an unrelated lane landed past a holding gate")
        self.assertEqual(self.queue.read_text().splitlines(), [lines[0]])
        self.assertIn("lane/fix is the reviewed fix for unit:plx-x.service: taken while the gate holds",
                      (self.scratch / "landq-batch.log").read_text())

class ReviewsLedgerTests(unittest.TestCase):
    """What carries a PASS from a reviewed commit to a later one: git decides, not the claim."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        origin = self.tmp / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        self.repo = self.tmp / "repo"
        subprocess.run(["git", "clone", "-q", str(origin), str(self.repo)], check=True, capture_output=True)
        git(self.repo, "config", "user.name", "T")
        git(self.repo, "config", "user.email", "t@example.invalid")
        git(self.repo, "checkout", "-q", "-b", "main")
        self.commit("base.py", "x = 1\n")
        git(self.repo, "push", "-q", "origin", "main")
        self.ledger = self.tmp / "ledger.jsonl"

    def commit(self, path: str, text: str) -> str:
        (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / path).write_text(text)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", path)
        return git(self.repo, "rev-parse", "HEAD")

    def test_only_test_files_or_clean_merges_of_main_carry_a_pass(self) -> None:
        git(self.repo, "checkout", "-q", "-b", "lane/x")
        reviewed = self.commit("pkg/code.py", "y = 2\n")
        with self.assertRaises(reviews_ledger.LedgerError):   # nothing to carry yet
            reviews_ledger.add(self.ledger, self.repo, reviewed, "PASS", "sup", of=reviewed)
        reviews_ledger.add(self.ledger, self.repo, reviewed, "PASS", "rev")
        tests_only = self.commit("pkg/tests/test_code.py", "import unittest\n")
        git(self.repo, "checkout", "-q", "main")
        self.commit("other.py", "z = 3\n")
        git(self.repo, "push", "-q", "origin", "main")
        git(self.repo, "checkout", "-q", "lane/x")
        git(self.repo, "merge", "-q", "--no-edit", "main")
        merged = git(self.repo, "rev-parse", "HEAD")
        entry = reviews_ledger.add(self.ledger, self.repo, merged, "PASS", "sup", of=reviewed)
        self.assertEqual(entry["basis"], "test-only")
        self.assertTrue(reviews_ledger.check(self.ledger, self.repo, merged)[0])
        self.assertTrue(reviews_ledger.check(self.ledger, self.repo, tests_only)[0] is False)
        code_change = self.commit("pkg/code.py", "y = 3\n")
        with self.assertRaises(reviews_ledger.LedgerError) as caught:
            reviews_ledger.add(self.ledger, self.repo, code_change, "PASS", "sup", of=reviewed)
        self.assertIn("pkg/code.py", str(caught.exception))
        self.assertFalse(reviews_ledger.check(self.ledger, self.repo, code_change)[0])
        # withdrawing the reviewed commit's PASS withdraws every PASS carried from it
        reviews_ledger.add(self.ledger, self.repo, reviewed, "CHANGES_REQUIRED", "rev2")
        ok, why = reviews_ledger.check(self.ledger, self.repo, merged)
        self.assertFalse(ok)
        self.assertIn("CHANGES_REQUIRED", why)

    def test_fixes_ride_only_on_a_pass_carry_through_equivalence_and_go_with_a_withdrawal(self) -> None:
        git(self.repo, "checkout", "-q", "-b", "lane/f")
        reviewed = self.commit("pkg/code.py", "y = 2\n")
        for bad in (dict(verdict_="FAIL", fixes=["unit:a"]),
                    dict(verdict_="PASS", fixes=["two words"]), dict(verdict_="PASS", fixes=["a|b"])):
            with self.assertRaises(reviews_ledger.LedgerError):
                reviews_ledger.add(self.ledger, self.repo, reviewed, reviewer="rev", **bad)
        self.assertEqual(reviews_ledger.reviewed_fixes([], reviewed), frozenset())
        reviews_ledger.add(self.ledger, self.repo, reviewed, "PASS", "rev",
                           fixes=["unit:plx-a.service", " timer_late:box:system:plx-a.timer ", ""])
        entries = reviews_ledger.read(self.ledger)
        self.assertEqual(reviews_ledger.reviewed_fixes(entries, reviewed),
                         {"unit:plx-a.service", "timer_late:box:system:plx-a.timer"})
        later = self.commit("pkg/tests/test_code.py", "import unittest\n")
        reviews_ledger.add(self.ledger, self.repo, later, "PASS", "sup", of=reviewed)
        entries = reviews_ledger.read(self.ledger)
        self.assertIn("unit:plx-a.service", reviews_ledger.reviewed_fixes(entries, later))
        reviews_ledger.add(self.ledger, self.repo, reviewed, "CHANGES_REQUIRED", "rev2")
        entries = reviews_ledger.read(self.ledger)
        self.assertEqual(reviews_ledger.reviewed_fixes(entries, later), frozenset())
        self.assertEqual(reviews_ledger.reviewed_fixes(entries, reviewed), frozenset())

    def test_the_gate_pick_reads_the_ledger_and_a_damaged_one_picks_nothing(self) -> None:
        from datetime import datetime, timezone
        from operating import release_gate
        sha = git(self.repo, "rev-parse", "HEAD")
        reviews_ledger.add(self.ledger, self.repo, sha, "PASS", "rev", fixes=["unit:plx-x.service"])
        queue = self.tmp / "queue.txt"
        queue.write_text(f"lane/a|{sha[:10]}|m|a\nlane/b|0123456789|m|b\n")
        switched = datetime(2026, 12, 13, 22, 57, tzinfo=timezone.utc)
        verdict = release_gate.judge(
            {"running": True, "open": [{"key": "unit:plx-x.service",
                                        "opened_at": "2026-12-13T23:07:00Z"}]},
            "r1", switched, [], switched)
        self.assertTrue(verdict["blocked"])
        with mock.patch.object(release_gate, "check", return_value=verdict):
            got = reviews_ledger.gate_pick(self.ledger, self.repo, self.tmp, queue)
            self.assertEqual(got, [(f"lane/a|{sha[:10]}|m|a", ["unit:plx-x.service"])])
            with open(self.ledger, "a") as handle:
                handle.write("{damaged\n")
            with self.assertRaises(reviews_ledger.LedgerError):
                reviews_ledger.gate_pick(self.ledger, self.repo, self.tmp, queue)

    def test_a_damaged_ledger_or_unknown_commit_is_needs_review_never_a_pass(self) -> None:
        sha = git(self.repo, "rev-parse", "HEAD")
        reviews_ledger.add(self.ledger, self.repo, sha, "PASS", "rev")
        self.assertTrue(reviews_ledger.check(self.ledger, self.repo, sha)[0])
        self.assertFalse(reviews_ledger.check(self.ledger, self.repo, "0123456789abcdef")[0])
        with open(self.ledger, "a") as handle:
            handle.write("{not json\n")
        ok, why = reviews_ledger.check(self.ledger, self.repo, sha)
        self.assertFalse(ok)
        self.assertIn("not JSON", why)


if __name__ == "__main__":
    unittest.main()
