"""Offline Spark checkout lifetime tests with real Git, fake PG and a pausable CI worker."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest


SCRIPT = Path(__file__).resolve().parents[2] / "deploy/spark/spark_test_remote.sh"

# Both the fake server launcher and test worker check every inherited descriptor,
# including any copy Bash made while redirecting the original lock descriptor.
CHECK = """
import os
from pathlib import Path
home = Path.home()
trees = home / 'plx-tests/wt'
for fd in Path('/proc/self/fd').iterdir():
    try:
        path = Path(os.readlink(fd))
    except FileNotFoundError:
        continue
    if path == trees or trees in path.parents and path.is_dir():
        (home / 'leaked').touch()
"""


class SparkCheckout(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.base = self.home / "plx-tests"
        self.wt = self.base / "wt"
        self.wt.mkdir(parents=True)
        self.env = dict(HOME=tmp.name, PATH=f"{self.home}:/usr/bin:/bin",
                        GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="Fixture",
                        GIT_AUTHOR_EMAIL="fixture@example.invalid",
                        GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid")
        self.script = self.home / SCRIPT.name
        shutil.copyfile(SCRIPT, self.script)
        (self.home / "land_shard.py").write_text("print('fixture')\n")
        (self.home / "run_cache.py").touch()
        pg = self.base / "pg/bin"
        pg.mkdir(parents=True)
        for file, body in {
            self.home / "systemd-run": "#!/bin/sh\nexit 1\n",
            pg / "pg_ctl": "#!/usr/bin/python3\n" + CHECK + """
import sys
if 'start' not in sys.argv:
    sys.exit(1)
(home / 'started').touch()
""",
            pg / "psql": '#!/bin/sh\ncase "$*" in *SHOW*) echo 500;; esac\n',
        }.items():
            file.write_text(body)
            file.chmod(0o755)
        self.repo = self.base / "repo.git"
        self.repo.mkdir()
        self.git("init", "--bare", "-q")
        worker = CHECK + """
import sys, time
ticket = os.environ['TICKET']
(home / ticket).touch()
until = time.monotonic() + 30
while not (home / (ticket + '.done')).exists():
    if time.monotonic() > until:
        sys.exit(1)
    time.sleep(.02)
sys.exit(0 if Path('tools/main_ci.py').is_file() else 2)
"""
        blob = self.git("hash-object", "-w", "--stdin", data=worker)
        tools = self.git("mktree", data=f"100644 blob {blob}\tmain_ci.py\n")
        self.tree = self.git("mktree", data=f"040000 tree {tools}\ttools\n")

    def git(self, *args, data=""):
        return subprocess.check_output(["git", *args], cwd=self.repo, env=self.env,
                                       text=True, input=data, timeout=15).strip()

    def commit(self, label):
        return self.git("commit-tree", self.tree, "-m", label)

    def checkout(self, label, hours):
        path = self.wt / self.commit(label)
        self.git("worktree", "add", "-q", "--detach", str(path), path.name)
        then = time.time() - 3600 * hours
        os.utime(path, (then, then))
        return path

    def start(self, path, ticket):
        proc = subprocess.Popen(["bash", str(self.script), path.name, "1"], cwd=self.home,
                                env=dict(self.env, TICKET=ticket), stdout=subprocess.DEVNULL)
        self.addCleanup(self.release, proc, ticket)
        return proc

    def ready(self, proc, ticket):
        until = time.monotonic() + 15
        while not (self.home / ticket).exists():
            self.assertIsNone(proc.poll(), ticket)
            self.assertLess(time.monotonic(), until, ticket)
            time.sleep(.02)

    def release(self, proc, ticket):
        (self.home / (ticket + ".done")).touch()
        self.assertEqual(proc.wait(timeout=15), 0)

    def run_once(self, path, ticket):
        proc = self.start(path, ticket)
        self.ready(proc, ticket)
        self.release(proc, ticket)

    def test_concurrent_first_checkout_and_no_inherited_lease(self):
        path = self.wt / self.commit("new")
        readers = [(self.start(path, ticket), ticket) for ticket in ("one", "two")]
        for proc, ticket in readers:
            self.ready(proc, ticket)
        self.assertTrue((self.home / "started").exists())
        self.assertFalse((self.home / "leaked").exists())

    def test_prune_only_idle_old_registered_worktrees(self):
        current = self.checkout("old reader", 12)
        idle = self.checkout("idle", 10)
        newest = [self.checkout(str(i), 4 + i) for i in range(4)]
        refused = self.wt / ("f" * 40)
        refused.mkdir()
        os.utime(refused, (1, 1))
        first = self.start(current, "first")
        self.ready(first, "first")
        self.assertFalse(idle.exists())
        self.assertTrue(all(p.is_dir() for p in newest))
        self.assertTrue(refused.is_dir())
        second = self.start(current, "second")
        self.ready(second, "second")
        self.release(first, "first")
        recent = self.checkout("recent", 2)
        for i in range(4):
            self.checkout(f"fresh {i}", 0)
        self.run_once(recent, "peer")
        self.assertTrue(current.is_dir())
        self.release(second, "second")
        self.run_once(self.wt / self.commit("next"), "cleanup")
        self.assertFalse(current.exists())
        self.assertTrue(recent.is_dir())
        self.assertTrue(refused.is_dir())


if __name__ == "__main__":
    unittest.main()
