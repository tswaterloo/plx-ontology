"""Synthetic cgroup v2 files only. No running services or Postgres required."""
from pathlib import Path
import tempfile
import unittest

from operating.pg import business_views_parallel as par


class ViewWorkerHeadroom(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.parent = self.root / "bg.slice"
        self.unit = self.parent / "views.service"
        self.unit.mkdir(parents=True)
        self.cg = self.root / "cgroup"
        self.cg.write_text("0::/bg.slice/views.service\n")
        (self.parent / "memory.high").write_text(str(16 << 30))
        (self.unit / "memory.high").write_text("max")
        (self.unit / "memory.max").write_text(str(12 << 30))

    def budget(self):
        return par.memory_budget_mb(str(self.root), str(self.cg))

    def test_sibling_charge_reduces_parallelism_then_release_restores_it(self):
        peaks = {"stock_history": 4620, "gl_postings": 8740}
        names = list(peaks)
        # A 12 GiB unit already serializes these two on their latest peaks.
        self.assertEqual(par.fitting_workers(2, names, peaks, self.budget()[0])[0], 1)
        # When the shared slice alone binds, even 3 GiB charged there matters.
        (self.unit / "memory.max").write_text("max")
        (self.unit / "memory.current").write_text(str(32 << 20))
        usage = self.parent / "memory.current"
        usage.write_text(str(3 << 30))
        mb, source = self.budget()
        self.assertEqual((mb, source), (13312, "bg.slice/memory.high minus memory.current"))
        self.assertEqual(par.fitting_workers(2, names, peaks, mb)[0], 1)
        self.assertEqual(sorted(par.plan(names, {}, 1)[0]), sorted(names))
        usage.write_text(str(2 << 30))
        self.assertEqual(self.budget()[0], 14336)
        self.assertEqual(par.fitting_workers(2, names, peaks, self.budget()[0])[0], 2)
        # A stale smaller pair can fit the unit and still breach the parent.
        (self.unit / "memory.max").write_text(str(12 << 30))
        usage.write_text(str(6 << 30))
        prior = {"stock_history": 4620, "gl_postings": 7000}
        self.assertEqual(par.fitting_workers(2, names, prior, self.budget()[0])[0], 1)
        usage.write_text(str(2 << 30))
        self.assertEqual(self.budget()[0], 12256)
        self.assertEqual(par.fitting_workers(2, names, prior, self.budget()[0])[0], 2)

    def test_over_high_still_builds_serially_and_rounds_headroom_down(self):
        (self.unit / "memory.high").write_text(str(8 << 30))
        usage = self.unit / "memory.current"
        usage.write_text(str(1 + (1 << 30)))
        self.assertEqual(self.budget()[0], 7167)
        usage.write_text(str(9 << 30))
        mb, _ = self.budget()
        self.assertEqual(mb, 0)
        self.assertEqual(par.fitting_workers(3, ["a", "b"], {"a": 1, "b": 2}, mb)[0], 1)

    def test_missing_or_malformed_usage_keeps_static_limit_at_that_level(self):
        self.assertEqual(self.budget(), (12288, "bg.slice/views.service/memory.max"))
        (self.unit / "memory.current").write_text("-1")
        self.assertEqual(self.budget()[0], 12288)
        (self.parent / "memory.current").write_text(str(7 << 30))
        self.assertEqual(self.budget()[0], 9216)
