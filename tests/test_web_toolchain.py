"""``deploy/ask-shell/web_toolchain.py``: the offline web toolchain plx.shell binds.

At its boundaries: the licence gate (a package whose every alternative is strong-copyleft or
proprietary stops the install; an unstated one is recorded, not refused), the pnpm wrapper
(offline over the snapshot's own store, resolving only versions published before the fixed
cutoff at any later date), pruning (the snapshot ``current`` names always stays) and the
installer never running as root. The online install and its offline check in the real
sandbox are run on a host (MANIFEST.json records them)."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_PATH = Path(__file__).resolve().parents[1] / "deploy" / "ask-shell" / "web_toolchain.py"
_spec = importlib.util.spec_from_file_location("web_toolchain", _PATH)
wt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wt)


def _pkg(store: Path, entry: str, name: str, version: str, licence) -> None:
    d = store / entry / "node_modules" / name
    d.mkdir(parents=True)
    meta = {"name": name, "version": version}
    if licence is not None:
        meta["license"] = licence
    (d / "package.json").write_text(json.dumps(meta), encoding="utf-8")


class Licences(unittest.TestCase):
    def test_every_package_is_recorded_and_only_a_copyleft_only_one_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "node_modules" / ".pnpm"
            _pkg(store, "react@19.3.1", "react", "19.3.1", "MIT")
            _pkg(store, "@scope+a@1.0.0", "@scope/a", "1.0.0", "(MIT OR GPL-3.0)")
            _pkg(store, "gpl@1.0.0", "gpl", "1.0.0", "GPL-3.0-only")
            _pkg(store, "agpl@1.0.0", "agpl", "1.0.0", "AGPL-3.0 AND MIT")
            _pkg(store, "closed@1.0.0", "closed", "1.0.0", "UNLICENSED")
            _pkg(store, "bare@0.0.1", "bare", "0.0.1", None)
            # a dependency link inside an entry is its own entry's, never counted twice
            os.symlink("../../react@19.3.1/node_modules/react",
                       store / "gpl@1.0.0" / "node_modules" / "react")
            got = {p["name"]: p["license"] for p in wt.licences(Path(tmp))}
            self.assertEqual(set(got), {"react", "@scope/a", "gpl", "agpl", "closed", "bare"})
            refused = {n for n, lic in got.items() if wt.refused(lic)}
            self.assertEqual(refused, {"gpl", "agpl", "closed"})
            self.assertIsNone(got["bare"])        # unstated: recorded, not refused


class Wrapper(unittest.TestCase):
    def test_pnpm_is_offline_over_its_own_store_with_the_fixed_cutoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            top = Path(tmp)
            (top / "bin").mkdir()
            (top / "node" / "bin").mkdir(parents=True)
            node = top / "node" / "bin" / "node"   # a stand-in node: prints what pnpm gets
            node.write_text("#!/bin/sh\nenv | grep '^npm_config_' | sort\n", encoding="utf-8")
            node.chmod(0o755)
            cutoff = int(time.time()) - 30 * 86400
            (top / "bin" / "pnpm").write_text(wt.wrapper(cutoff), encoding="utf-8")
            (top / "bin" / "pnpm").chmod(0o755)
            env = {"PATH": "/usr/bin:/bin"}
            got = dict(line.split("=", 1) for line in subprocess.run(
                [str(top / "bin" / "pnpm")], env=env, capture_output=True, text=True,
                check=True).stdout.split())
            self.assertEqual(got["npm_config_offline"], "true")
            self.assertEqual(got["npm_config_store_dir"], f"{top}/store")
            self.assertEqual(got["npm_config_cache_dir"], f"{top}/cache")
            # minutes back from now to the same cutoff date: 30 days today, more later
            self.assertLessEqual(abs(int(got["npm_config_minimum_release_age"]) - 30 * 1440), 1)
            later = cutoff - 5 * 86400               # the same snapshot, five days on
            (top / "bin" / "pnpm").write_text(wt.wrapper(later), encoding="utf-8")
            got = dict(line.split("=", 1) for line in subprocess.run(
                [str(top / "bin" / "pnpm")], env=env, capture_output=True, text=True,
                check=True).stdout.split())
            self.assertLessEqual(abs(int(got["npm_config_minimum_release_age"]) - 35 * 1440), 1)


class Slots(unittest.TestCase):
    def test_runs_past_the_build_slots_wait_and_say_so_and_a_nested_run_takes_none(self):
        # A bundling session holds ~415 MB; at most --bundles pnpm runs at
        # once across every sandbox sharing the snapshot (flock on its read-only lock files)
        with tempfile.TemporaryDirectory() as tmp:
            top = Path(tmp)
            (top / "bin").mkdir()
            (top / "node" / "bin").mkdir(parents=True)
            (top / "locks").mkdir()
            (top / "locks" / "slot-1").write_text("")
            os.chmod(top / "locks" / "slot-1", 0o444)     # read-only, as in the sandbox
            node = top / "node" / "bin" / "node"   # a stand-in pnpm run: holds, then says when
            node.write_text("#!/bin/bash\nif [ \"$2\" = nested ]; then "
                            f"{top}/bin/pnpm inner; fi\nsleep 1.5; date +%s.%N\n",
                            encoding="utf-8")
            node.chmod(0o755)
            (top / "bin" / "pnpm").write_text(wt.wrapper(int(time.time())), encoding="utf-8")
            (top / "bin" / "pnpm").chmod(0o755)
            env = {"PATH": "/usr/bin:/bin"}
            runs = [subprocess.Popen([str(top / "bin" / "pnpm"), "x"], env=env, text=True,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    for _ in range(2)]
            got = [r.communicate(timeout=30) for r in runs]
            ends = sorted(float(out.split()[-1]) for out, _ in got)
            self.assertGreaterEqual(ends[1] - ends[0], 1.4)   # one after the other
            self.assertEqual(sum("waiting" in err for _, err in got), 1, got)
            t = time.monotonic()
            nested = subprocess.run([str(top / "bin" / "pnpm"), "nested"], env=env, text=True,
                                    capture_output=True, timeout=30)
            self.assertNotIn("waiting", nested.stderr)
            self.assertLess(time.monotonic() - t, 6)      # never waited on its own slot


class Install(unittest.TestCase):
    def test_prune_keeps_the_newest_and_always_current(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for s in ("a", "b", "c", "d"):
                (root / "snapshots" / s).mkdir(parents=True)
            os.symlink("snapshots/a", root / "current")    # rolled back to the oldest
            self.assertEqual(wt.prune(root, 2), ["b"])
            self.assertEqual(sorted(os.listdir(root / "snapshots")), ["a", "c", "d"])

    def test_never_as_root(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(wt.os, "geteuid", return_value=0):
            with self.assertRaises(wt.Refused):
                wt.install(Path(tmp) / "web", 30, 2)
            self.assertFalse((Path(tmp) / "web").exists())


if __name__ == "__main__":
    unittest.main()
