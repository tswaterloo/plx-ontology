"""Box isolation: the io.cost setup fails closed
on a disk it has no measurement for, hand-run test runs land in the low-weight workspaces slice,
and the deployed weights and memory protection keep their hierarchy (a weight or MemoryLow only
counts against siblings and is bounded by the parent's). Isolated fixture: temp files stand in
for the cgroup root, no systemd call is made."""
from __future__ import annotations

import configparser
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from tools import testslot

ROOT = Path(__file__).resolve().parents[1]
HOST_UNITS = ROOT / "deploy" / "ops" / "host" / "units" / "system"
HOST_DROPINS = ROOT / "deploy" / "systemd" / "host"


def load_iocost():
    spec = importlib.util.spec_from_file_location("plx_iocost_test", ROOT / "deploy/ops/host/iocost.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def unit_values(path: Path, section: str) -> dict[str, str]:
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    cp.optionxform = str
    cp.read(path)
    return dict(cp[section])


def gib(value: str) -> int:
    assert value.endswith("G"), value
    return int(value[:-1])


class IoCostTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cg, self.blk = self.root / "cg", self.root / "block"
        self.cg.mkdir()
        for name in ("io.cost.model", "io.cost.qos"):
            (self.cg / name).write_text("")
        self.mod = load_iocost()
        self.mod.CGROUP, self.mod.SYS_BLOCK = self.cg, self.blk

    def disk(self, name: str, model: str, sectors: int, devno: str) -> None:
        (self.blk / name / "device").mkdir(parents=True)
        (self.blk / name / "device" / "model").write_text(model + "\n")
        (self.blk / name / "size").write_text(f"{sectors}\n")
        (self.blk / name / "dev").write_text(devno + "\n")

    def test_a_measured_disk_gets_its_model_and_qos_and_a_foreign_disk_gets_none(self):
        data, data2 = {**self.mod.MOUNTS["/data"], "enable": True}, self.mod.MOUNTS["/data2"]
        self.disk("nvme2n1", data["model_name"], data["sectors"], "259:2")
        # /data2 now sits on a disk of another size: it was never measured
        self.disk("nvme1n1", data2["model_name"], data2["sectors"] * 2, "259:0")
        mounts = {"/data": data, "/data2": data2}
        devices = {"/data": "nvme2n1", "/data2": "nvme1n1"}
        writes: list[tuple[str, str]] = []
        real_write = self.mod.write

        def write(path, devno, values):
            writes.append((path.name, devno))
            real_write(path, devno, values)

        with mock.patch.object(self.mod, "MOUNTS", mounts), \
                mock.patch.object(self.mod, "device_of", side_effect=devices.__getitem__), \
                mock.patch.object(self.mod, "write", side_effect=write), \
                mock.patch("sys.stderr") as err, mock.patch("sys.stdout"):
            self.assertEqual(self.mod.apply(), 1)   # a disk without a model is a failure
        self.assertEqual(sorted(writes), [("io.cost.model", "259:2"), ("io.cost.qos", "259:2")])
        self.assertIn("not the device measured", "".join(str(c.args[0]) for c in err.write.call_args_list))
        qos = (self.cg / "io.cost.qos").read_text()
        self.assertIn("259:2 enable=1 ctrl=user", qos)
        self.assertIn(f"rlat={data['qos']['rlat']}", qos)

    def test_a_disk_the_measurement_kept_off_is_written_off_not_left_as_found(self):
        spec = {**self.mod.MOUNTS["/data2"], "enable": False}
        self.disk("nvme1n1", spec["model_name"], spec["sectors"], "259:0")
        (self.cg / "io.cost.qos").write_text("259:0 enable=1\n")
        with mock.patch.object(self.mod, "MOUNTS", {"/data2": spec}), \
                mock.patch.object(self.mod, "device_of", return_value="nvme1n1"), \
                mock.patch("sys.stdout"):
            self.assertEqual(self.mod.apply(), 0)
        self.assertEqual(self.mod.current(self.cg / "io.cost.qos", "259:0")["enable"], "0")

    def test_a_value_the_kernel_does_not_keep_is_an_error_not_a_success(self):
        path = self.cg / "io.cost.qos"
        with mock.patch.object(Path, "write_text", return_value=0):   # nothing lands
            with self.assertRaises(RuntimeError):
                self.mod.write(path, "259:2", {"enable": 1})

    def test_every_disk_has_a_full_linear_model_and_latency_targets(self):
        for mount, spec in self.mod.MOUNTS.items():
            self.assertEqual(set(spec["model"]), {"rbps", "rseqiops", "rrandiops", "wbps",
                                                  "wseqiops", "wrandiops"}, mount)
            self.assertTrue(all(int(v) > 0 for v in spec["model"].values()), mount)
            self.assertTrue({"rpct", "rlat", "wpct", "wlat"} <= set(spec["qos"]), mount)


class HierarchyTests(unittest.TestCase):
    """Weights rank siblings only: the API and Postgres outrank background jobs and hand-run jobs only
    if system.slice does at the root, and Postgres's slice does inside system.slice."""

    def test_the_serving_slices_outrank_background_and_lanes_at_every_level(self):
        system = unit_values(HOST_UNITS / "system.slice.d/zz-box-isolation.conf", "Slice")
        pg_slice = unit_values(HOST_UNITS / "system-postgresql.slice.d/zz-box-isolation.conf", "Slice")
        plx = unit_values(HOST_UNITS / "plx.slice.d/zz-box-isolation.conf", "Slice")
        bg = unit_values(ROOT / "deploy/systemd/plx-bg.slice", "Slice")
        workspaces = unit_values(ROOT / "deploy/jobq/plx-workspaces.slice", "Slice")
        user_slice_cpu, user_slice_io = 1000, 30   # the host's user.slice (agents)
        self.assertGreaterEqual(int(system["CPUWeight"]), 10 * user_slice_cpu)
        self.assertGreater(int(system["CPUWeight"]), int(plx["CPUWeight"]))
        self.assertGreater(int(system["IOWeight"]), 10 * max(user_slice_io, int(plx["IOWeight"])))
        api = unit_values(HOST_DROPINS / "plx-api.service.d/priority.conf", "Service")
        # inside system.slice Postgres stands with the API, not with the other services (100)
        self.assertEqual(int(pg_slice["CPUWeight"]), int(api["CPUWeight"]))
        self.assertEqual(int(pg_slice["IOWeight"]), int(api["IOWeight"]))
        self.assertLess(int(bg["IOWeight"]), int(workspaces["IOWeight"]) * 10)
        self.assertLess(int(workspaces["CPUWeight"]), 100)   # below the agents' scopes

    def test_memory_protection_is_not_cut_by_a_parent(self):
        system = gib(unit_values(HOST_UNITS / "system.slice.d/zz-box-isolation.conf", "Slice")["MemoryLow"])
        pg_slice = gib(unit_values(HOST_UNITS / "system-postgresql.slice.d/zz-box-isolation.conf", "Slice")["MemoryLow"])
        pg = unit_values(HOST_UNITS / "postgresql@17-main.service.d/zz-box-isolation.conf", "Service")
        api = gib(unit_values(HOST_DROPINS / "plx-api.service.d/zz-memory-low.conf", "Service")["MemoryLow"])
        standby = gib(unit_values(HOST_DROPINS / "plx-api@.service.d/zz-memory-low.conf", "Service")["MemoryLow"])
        self.assertEqual(api, standby)
        self.assertLessEqual(gib(pg["MemoryMin"]), gib(pg["MemoryLow"]))
        self.assertGreaterEqual(pg_slice, gib(pg["MemoryLow"]))
        self.assertGreaterEqual(system, pg_slice + api)


class TestRunPlacementTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.marker = self.tmp / "placed"

    def env(self, **extra: str) -> dict[str, str]:
        env = {**os.environ, "PLX_TEST_SLOTS": "2", "PLX_TEST_LANE_SLOTS": "0",
               "PLX_TEST_SLOT_DIR": str(self.tmp / "slots"), "PLX_JOBQ": "0", **extra}
        for name in (testslot.GATE_CHECK, testslot.LAND_HELD_ENV):
            if name not in extra:
                env.pop(name, None)
        return env

    def run_wrapped(self, env: dict[str, str], available: bool = True) -> int:
        def place(command, *, unit, slice_name="plx-workspaces.slice"):
            return [sys.executable, "-c", f"open({str(self.marker)!r}, 'w').write({slice_name + ' ' + unit!r})"]
        with mock.patch("operating.jobq.scope.available", return_value=available), \
                mock.patch("operating.jobq.scope.place", side_effect=place), \
                mock.patch.object(testslot, "_yield_cpu", return_value=None):
            return testslot.run([sys.executable, "-c", "pass"], environ=env, yield_cpu=True)

    def test_a_lanes_test_run_lands_in_the_workspaces_slice(self):
        with mock.patch("sys.stderr"):
            self.assertEqual(self.run_wrapped(self.env(PLX_LANE="box-iso")), 0)
        self.assertTrue(self.marker.read_text().startswith("plx-workspaces.slice job-box-iso-testslot-"))

    def test_a_gate_check_or_a_landing_keeps_its_own_place(self):
        for extra in ({testslot.GATE_CHECK: "1"}, {testslot.LAND_HELD_ENV: "1"}):
            with mock.patch("sys.stderr"):
                self.assertEqual(self.run_wrapped(self.env(**extra)), 0)
            self.assertFalse(self.marker.exists(), extra)

    def test_without_a_user_manager_the_run_goes_on_in_place_and_says_so(self):
        with mock.patch("sys.stderr") as err:
            self.assertEqual(self.run_wrapped(self.env(), available=False), 0)
        self.assertFalse(self.marker.exists())
        self.assertIn("stays in the caller's slice", "".join(str(c.args[0]) for c in err.write.call_args_list))


if __name__ == "__main__":
    unittest.main()
