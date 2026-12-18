"""A host process ended by the API leaves none of its pipe ends open in the API: 12-17 live,
150 pipe ends of exited Ask hosts were still open (their ``Popen`` objects kept by the
collector's schedule), and with the default soft limit of 1024 open files the API failed
with "Too many open files". Each end closes them at once (``agent_session._end_child``),
so the API's open files stay flat over any number of hosts, without a garbage collection."""
from __future__ import annotations

import gc
import os
import sys
import time
import unittest
from pathlib import Path

from operating import agent_session as ag

QUIET = [sys.executable, "-c", "import sys; sys.stdin.read()"]   # waits until stopped


def open_fds() -> int:
    return len(os.listdir("/proc/self/fd"))


@unittest.skipUnless(Path("/proc/self/fd").is_dir(), "needs /proc")
class HostPipesClosed(unittest.TestCase):
    def setUp(self):
        gc.disable()   # the collector never stands in for a close
        self.addCleanup(gc.enable)

    def test_spares_stopped_or_expired_leave_no_pipe_open(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                pool = ag.HostSpares(seconds=60, most=n)
                before = open_fds()
                for i in range(n):
                    pool.start(f"k{i}", QUIET, dict(os.environ), None)
                self.assertGreaterEqual(open_fds(), before + n)    # each holds its pipes
                pool.close()
                self.assertEqual(open_fds(), before)
        # an exited spare taken (and so stopped) leaves nothing either
        pool = ag.HostSpares(seconds=60, most=4)
        before = open_fds()
        pool.start("gone", [sys.executable, "-c", "pass"], dict(os.environ), None)
        for _ in range(200):
            held = pool._held.get("gone")
            if held is None or held.child.poll() is not None:
                break
            time.sleep(0.02)
        self.assertIsNone(pool.take("gone"))
        self.assertEqual(open_fds(), before)

    def test_ending_a_child_closes_every_pipe_and_reaps_it(self):
        import subprocess
        before = open_fds()
        children = []
        for _ in range(60):
            child = subprocess.Popen(QUIET, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, start_new_session=True)
            children.append(child)
        for child in children:
            ag._end_child(child)
        self.assertEqual(open_fds(), before)
        self.assertTrue(all(c.returncode is not None for c in children))   # reaped
        ag._end_child(children[0])   # ending one again is harmless
        self.assertEqual(open_fds(), before)


if __name__ == "__main__":
    unittest.main()
