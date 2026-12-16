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


class SharedRoom(unittest.TestCase):
    """12-15: the delta's cgroup sat at its 13G High, 3-4 GB of it cold file cache it had
    read once; the views counted it all (memory.current) and built every view in one
    process (89 min). Both jobs now size by one definition (``ontology.cgroup_room``):
    a level holds its anonymous, shared and active file pages; cold cache is not held."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.slice = self.root / "plx.slice" / "plx-bg.slice"
        self.unit = self.slice / "plx-business-views.service"
        self.unit.mkdir(parents=True)
        self.cg = self.root / "cgroup"
        self.cg.write_text("0::/plx.slice/plx-bg.slice/plx-business-views.service\n")
        (self.root / "plx.slice" / "memory.high").write_text("max\n")
        (self.root / "plx.slice" / "memory.max").write_text("max\n")
        (self.slice / "memory.high").write_text(str(22 << 30))
        (self.unit / "memory.high").write_text(str(16 << 30))
        (self.unit / "memory.stat").write_text(f"anon {1 << 30}\nshmem 0\nactive_file 0\n")
        (self.unit / "memory.current").write_text(str(1 << 30))

    def slice_holds(self, anon, active, inactive):
        (self.slice / "memory.current").write_text(str(anon + active + inactive))
        (self.slice / "memory.stat").write_text(
            f"anon {anon}\nshmem 0\nactive_file {active}\ninactive_file {inactive}\n")

    def test_a_siblings_cold_cache_is_room_its_hot_pages_are_not(self):
        self.slice_holds(anon=12 << 30, active=1 << 30, inactive=4 << 30)
        mb, where = par.memory_budget_mb(str(self.root), str(self.cg))
        self.assertEqual(mb, 9 * 1024)   # 22 - 12 - 1: the 4 GB of cold cache is room
        self.assertEqual(where, "plx.slice/plx-bg.slice/memory.high minus held "
                                "(anon+shmem+active file)")
        self.slice_holds(anon=12 << 30, active=5 << 30, inactive=0)
        self.assertEqual(par.memory_budget_mb(str(self.root), str(self.cg))[0], 5 * 1024)

    def test_the_delta_sizes_by_the_same_room(self):
        from ontology import delta
        from ontology import cgroup_room
        self.slice_holds(anon=12 << 30, active=1 << 30, inactive=4 << 30)
        proc = self.root / "proc"
        (proc / "self").mkdir(parents=True)
        (proc / "self" / "cgroup").write_text(self.cg.read_text())
        (proc / "meminfo").write_text(f"MemAvailable: {(40 << 30) // 1024} kB\n")
        got = delta.memory_room("high", proc=proc, cgroup_root=self.root)
        self.assertEqual(got, 9 << 30)
        self.assertEqual(got // (1 << 20), par.memory_budget_mb(str(self.root), str(self.cg))[0])
        (proc / "meminfo").write_text(f"MemAvailable: {(3 << 30) // 1024} kB\n")
        self.assertEqual(delta.memory_room("high", proc=proc, cgroup_root=self.root), 3 << 30)
        self.assertEqual(cgroup_room.room("high", system=None, cgroup_file=self.cg,
                                          root=self.root)[0], 9 << 30)


class FittingPlan(unittest.TestCase):

    def test_views_too_large_side_by_side_share_one_group_and_the_rest_run_beside(self):
        peaks = {"gl_postings": 8959, "stock_history": 4637, "staff": 2400, "quotes": 2400}
        names = list(peaks)
        groups, why = par.fitting_plan(2, names, peaks, 11617)
        self.assertEqual(groups[0], ["gl_postings", "stock_history"])
        self.assertEqual(sorted(groups[1]), ["quotes", "staff"])
        # every pair of views that can run at once (one per group) fits the budget
        for a in groups[0]:
            for b in groups[1]:
                self.assertLessEqual(peaks[a] + peaks[b], 11617)
        self.assertRegex(why, "11359 MB fit in 11617 MB")
        # no split fits: one worker, said
        groups, why = par.fitting_plan(2, names, peaks, 9000)
        self.assertEqual([sorted(g) for g in groups], [sorted(names)])
        self.assertRegex(why, "1 worker")
        # everything fits side by side: the time plan as before
        self.assertEqual(par.fitting_plan(2, names, peaks, 20000)[0],
                         par.plan(names, {}, 2))

    def test_a_paired_view_goes_with_its_pair(self):
        peaks = {"sales_orders": 6000, "sales_order_lines": 2000, "staff": 2000}
        groups, _ = par.fitting_plan(2, list(peaks), peaks, 8500)
        self.assertEqual(groups, [["sales_orders", "sales_order_lines"], ["staff"]])
