"""The physical backup lifecycle (deploy/backup/physical_backup.py, spark/phys_remote.py) and
its alarms (operating.ops_alarms_backup.physical_checks).

The backup Spark is a temporary HOME: the box side's ssh is replaced by running the remote
script locally, so the guard's whole path (inventory, plan, the Spark-side re-check, the
deletions and their log, the status the alarms read) runs as on the hosts.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


pb = _load("physical_backup", ROOT / "deploy/backup/physical_backup.py")
pr = pb.phys_remote
from operating import ops_alarms_backup as oab  # noqa: E402
from operating.ops_health import targets  # noqa: E402

NOW = datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc)
TB = 10 ** 12


def seg(log: int, s: int, tli: int = 1) -> str:
    return f"{tli:08X}{log:08X}{s:08X}"


def base(name, *, done=True, verified=None, restore_ok=None, restore_failed=None,
         verify_failed=None, verify_unsupported=None, start=None, size=100 * 10 ** 9,
         mtime=None):
    return {"name": name, "files": {"base.tar.zst": size}, "bytes": size,
            "mtime": mtime or NOW.timestamp() - 86400 * 3, "start_wal": start, "done": done,
            "verified": verified, "verify_failed": verify_failed,
            "verify_unsupported": verify_unsupported, "restore_ok": restore_ok,
            "restore_failed": restore_failed}


def inv(bases, before, used=2 * TB, size=4 * TB, timelines=("00000001",)):
    return {"root": "/srv/backup-host/plx-backup", "bases": bases,
            "disks": [{"mount": "/", "size": size, "used": used, "avail": size - used,
                       "used_pct": 100.0 * used / size}],
            "wal": {"plx-backup/wal-1122": {"timelines": list(timelines), "gaps": [],
                                            "before": before}}}


class PolicyTest(unittest.TestCase):
    """plan(): what goes, what stays, when a base is due."""

    def sb4ec_like(self):
        # 1 Dec 2026 on sb4ec: two 11-22 bases never checked against the archive, one
        # restore-proven, and a new one that passed its integrity check
        s1, s2, s3, s4 = seg(0x5B1, 0xE5), seg(0x5E0, 0xD4), seg(0x603, 0xCA), seg(0x7FB, 0x10)
        bases = [base("base-20261122T0154Z", start=s1), base("base-20261122T0857Z", start=s2),
                 base("base-20261122T1353Z", start=s3, restore_ok="2026-11-22T16:41Z"),
                 base("base-20261201T1700Z", start=s4, verified="2026-12-01T18:30:00Z",
                      mtime=NOW.timestamp() - 3600)]
        before = {s1: {"count": 0, "bytes": 0}, s2: {"count": 190, "bytes": 1 * 10 ** 9},
                  s3: {"count": 9000, "bytes": 55 * 10 ** 9},
                  s4: {"count": 120000, "bytes": 700 * 10 ** 9}}
        return bases, before

    def test_keep_one_removes_older_bases_and_wal_before_the_kept_base(self):
        bases, before = self.sb4ec_like()
        pl = pb.plan(inv(bases, before), NOW, pb.Policy(keep=1))
        self.assertEqual(pl["keep"], ["base-20261201T1700Z"])
        self.assertEqual(sorted(d["name"] for d in pl["delete"]),
                         ["base-20261122T0154Z", "base-20261122T0857Z", "base-20261122T1353Z"])
        self.assertEqual([(w["before"], w["bytes"]) for w in pl["wal"]],
                         [(seg(0x7FB, 0x10), 700 * 10 ** 9)])
        self.assertIsNone(pl["due"])
        self.assertEqual(pl["problems"], [])

    def test_keep_two_keeps_the_restore_proven_base_and_its_wal(self):
        bases, before = self.sb4ec_like()
        pl = pb.plan(inv(bases, before), NOW, pb.Policy(keep=2))
        self.assertEqual(pl["keep"], ["base-20261201T1700Z", "base-20261122T1353Z"])
        self.assertEqual(sorted(d["name"] for d in pl["delete"]),
                         ["base-20261122T0154Z", "base-20261122T0857Z"])
        self.assertEqual(pl["wal"][0]["before"], seg(0x603, 0xCA))

    def test_disk_over_the_bound_drops_the_oldest_kept_base_never_the_last(self):
        bases, before = self.sb4ec_like()
        # 3.6 of 4 TB used: 90%; keep 2 would free 0.39 TB (78.8%), with a 0.6 TB reserve
        # (the restore test) that is 93.8%: the older kept base and its WAL go too
        pl = pb.plan(inv(bases, before, used=int(3.6 * TB)), NOW, pb.Policy(keep=2),
                     reserve=int(0.6 * TB))
        self.assertEqual(pl["keep"], ["base-20261201T1700Z"])
        self.assertIn("base-20261122T1353Z", [d["name"] for d in pl["delete"]])
        self.assertEqual(pl["wal"][0]["before"], seg(0x7FB, 0x10))
        # still over with one base: never dropped, a page, and a new base not due yet (young)
        full = inv(bases, before, used=int(3.99 * TB))
        full["wal"]["plx-backup/wal-1122"]["bytes"] = 820 * 10 ** 9   # 700 GB of it before the cut
        pl = pb.plan(full, NOW, pb.Policy(keep=2), reserve=int(2 * TB))
        self.assertEqual(pl["keep"], ["base-20261201T1700Z"])
        self.assertTrue(any("stays over" in p for p in pl["problems"]))
        # and says how much of the used disk is the backup's own (the rest it cannot free):
        # the kept base and the 120 GB of WAL after the cut, of 3.99 TB less what it frees
        kept_bytes = next(b["bytes"] for b in bases if b["name"] == "base-20261201T1700Z")
        freed = sum(d["bytes"] for d in pl["delete"]) + sum(w["bytes"] for w in pl["wal"])
        self.assertIn(f"(base backups and WAL {(kept_bytes + 120 * 10 ** 9) / 1e9:,.0f} GB of "
                      f"{(int(3.99 * TB) - freed) / 1e9:,.0f} GB used)",
                      next(p for p in pl["problems"] if "stays over" in p))
        self.assertIsNone(pl["due"])

    def test_no_verified_base_deletes_nothing_but_dead_bases_and_no_wal(self):
        s1 = seg(0x5B1, 0xE5)
        bases = [base("base-20261122T0154Z", start=s1, verify_unsupported="2026-12-01"),
                 base("base-20261123T0100Z", done=False, mtime=NOW.timestamp() - 5 * 86400),
                 base("base-20261124T0100Z", start=s1, verify_failed="verify_failed x")]
        pl = pb.plan(inv(bases, {s1: {"count": 5, "bytes": 5}}), NOW, pb.Policy(keep=2))
        self.assertEqual(pl["keep"], [])
        # the newest finished base failed its check but nothing else counts: quarantined
        self.assertEqual([d["name"] for d in pl["delete"]], ["base-20261123T0100Z"])
        self.assertEqual(pl["quarantine"], "base-20261124T0100Z")
        self.assertTrue(any("quarantined" in p for p in pl["problems"]))
        self.assertEqual(pl["wal"], [])
        self.assertEqual(pl["due"], "no verified base")
        self.assertIn("no verified base backup", pl["problems"])

    def test_a_base_being_written_and_a_newer_unchecked_base_are_left_alone(self):
        s3 = seg(0x603, 0xCA)
        bases = [base("base-20261122T1353Z", start=s3, restore_ok="x"),
                 base("base-20261201T1900Z", done=False, mtime=NOW.timestamp() - 600),
                 base("base-20261201T1700Z", start=seg(0x7FB, 1))]
        pl = pb.plan(inv(bases, {s3: {"count": 1, "bytes": 9}}), NOW, pb.Policy(keep=1))
        self.assertEqual(pl["delete"], [])
        self.assertIsNone(pl["due"])   # the newer base is checked first
        self.assertEqual(pl["kinds"]["base-20261201T1900Z"], "writing")

    def test_restore_failed_newest_base_is_kept_while_nothing_newer_counts(self):
        s3, s4 = seg(0x603, 0xCA), seg(0x7FB, 0x10)
        bases = [base("base-20261122T1353Z", start=s3, restore_ok="x"),
                 base("base-20261201T1700Z", start=s4, verified="y", restore_failed="restore_failed z")]
        pl = pb.plan(inv(bases, {s3: {"count": 1, "bytes": 9}, s4: {"count": 2, "bytes": 99}}),
                     NOW, pb.Policy(keep=1))
        self.assertEqual(pl["delete"], [])
        self.assertEqual(pl["keep"], ["base-20261122T1353Z"])
        self.assertEqual(pl["wal"][0]["before"], s3)   # never past the older base
        self.assertTrue(any("restore_failed" in p for p in pl["problems"]))

    def test_unknown_start_or_second_timeline_never_prunes_wal(self):
        s4 = seg(0x7FB, 0x10)
        bases = [base("base-20261201T1700Z", start=None, verified="y")]
        pl = pb.plan(inv(bases, {}), NOW, pb.Policy(keep=1))
        self.assertEqual(pl["wal"], [])
        self.assertTrue(any("unknown" in p for p in pl["problems"]))
        bases = [base("base-20261201T1700Z", start=s4, verified="y")]
        pl = pb.plan(inv(bases, {s4: {"count": 3, "bytes": 3}},
                         timelines=("00000001", "00000002")), NOW, pb.Policy(keep=1))
        self.assertEqual(pl["wal"], [])
        self.assertTrue(any("timelines" in p for p in pl["problems"]))

    def test_one_failed_check_never_removes_the_only_finished_base(self):
        s = seg(0x7FB, 0x10)
        bases = [base("base-20261201T1700Z", start=s, verify_failed="verify_failed gap"),
                 base("base-20261124T1700Z", start=s, verify_failed="verify_failed old")]
        pl = pb.plan(inv(bases, {s: {"count": 9, "bytes": 9}}), NOW, pb.Policy(keep=2))
        self.assertEqual([d["name"] for d in pl["delete"]], ["base-20261124T1700Z"])
        self.assertEqual(pl["wal"], [])
        self.assertEqual(pl["due"], "no verified base")   # a new base is taken
        # once a newer base counts, the failed one goes
        bases.append(base("base-20261201T1900Z", start=s, verified="y",
                          mtime=NOW.timestamp() - 600))
        pl = pb.plan(inv(bases, {s: {"count": 9, "bytes": 9}}), NOW, pb.Policy(keep=2))
        self.assertIn("base-20261201T1700Z", [d["name"] for d in pl["delete"]])

    def test_a_base_named_in_the_future_is_dated_by_its_files(self):
        s = seg(1, 1)
        # a skewed clock named it in 2027; its files are 8 days old: a new base is due, and
        # it does not outrank a correctly named newer base
        skewed = base("base-20270601T0000Z", start=s, verified="y",
                      mtime=(NOW - timedelta(days=8)).timestamp())
        pl = pb.plan(inv([skewed], {s: {"count": 0, "bytes": 0}}), NOW, pb.Policy(keep=1))
        self.assertIn("7 days", pl["due"])
        newer = base("base-20261201T1700Z", start=s, verified="y")
        pl = pb.plan(inv([skewed, newer], {s: {"count": 0, "bytes": 0}}), NOW,
                     pb.Policy(keep=1))
        self.assertEqual(pl["keep"], ["base-20261201T1700Z"])

    def test_verify_is_tried_twice_at_idle_priority(self):
        calls, slept = [], []

        class E:
            root, backup_host = "~/plx-backup", "sb4ec"

            def wal_args(self):
                return ["--wal", "plx-backup/wal-1122"]

            def remote(self, host, args, timeout=600, idle=False):
                calls.append(idle)
                return {"ok": len(calls) > 1, "problems": ["gap"]}
        res = pb.verify_base(E(), "base-20261201T1700Z", slept.append)
        self.assertTrue(res["ok"])
        self.assertEqual(calls, [True, True])
        self.assertEqual(slept, [pb.VERIFY_RETRY_SECONDS])

    def test_base_due_after_the_target_days(self):
        s = seg(1, 1)
        bases = [base("base-20261123T1900Z", start=s, verified="y")]
        pl = pb.plan(inv(bases, {s: {"count": 0, "bytes": 0}}), NOW,
                     pb.Policy(keep=2, base_days=7))
        self.assertIn("7 days", pl["due"])
        self.assertEqual(pb.policy_from_env({}).limit_pct, targets({})["host_disk_used_pct"])

    def test_a_weekly_base_is_due_at_the_cycle_a_week_on_not_a_day_later(self):
        """12-18: base-20261211T0435Z, the daily cycle at 04:30 UTC a week on found it 5 min
        short of 7 days ("not_due") and the base waited for 12-19: 8 days of WAL."""
        from datetime import datetime, timezone
        s = seg(1, 1)
        bases = [base("base-20261211T0435Z", start=s, verified="y")]
        p = pb.Policy(keep=2, base_days=7)
        due = {}
        for day, hh, mm in ((17, 4, 30), (18, 4, 30), (18, 4, 39)):
            at = datetime(2026, 12, day, hh, mm, tzinfo=timezone.utc)
            due[(day, hh, mm)] = pb.plan(inv(bases, {s: {"count": 0, "bytes": 0}}), at, p)["due"]
        self.assertIsNone(due[(17, 4, 30)])               # six days on: not yet
        self.assertIn("7 days", due[(18, 4, 30)])         # the cycle a week on takes it
        self.assertIn("7 days", due[(18, 4, 39)])         # also when the timer runs late


class FakeEnv(pb.Env):
    """The Sparks are local directories: ssh runs the remote script under a HOME of ours."""

    def __init__(self, home: Path, state: Path, path_prefix: str = ""):
        super().__init__({"PLX_PHYSBACKUP_STATE": str(state)})
        self.home = home
        self.path_prefix = path_prefix

    def ssh(self, host, remote_cmd, stdin=b"", timeout=600):
        env = {**os.environ, "HOME": str(self.home),
               "PATH": self.path_prefix + os.environ.get("PATH", "")}
        return subprocess.run(["bash", "-c", remote_cmd.replace("python3 -I -",
                                                                f"{sys.executable} -I -")],
                              input=stdin, capture_output=True, timeout=timeout, env=env)


def write_tablespace_base(d: Path, start: str, tamper: bool = False, drop_ts_tar: bool = False) -> None:
    """A base of a database with a second tablespace, as pg_basebackup -D dir -Ft writes it:
    base.tar.zst, <oid>.tar.zst rooted at the tablespace, backup_manifest beside them."""
    label = (f"START WAL LOCATION: 0/1000028 (file {start})\nCHECKPOINT LOCATION: 0/1000060\n"
             "BACKUP METHOD: streamed\n").encode()
    base_files = {"backup_label": label, "PG_VERSION": b"17\n", "base/1/1259": os.urandom(3000)}
    ts_files = {"PG_17_202406281/5/9000": os.urandom(4000), "PG_17_202406281/5/9001": os.urandom(100)}
    allf = dict(base_files)
    allf.update({"pg_tblspc/16400/" + k: v for k, v in ts_files.items()})
    lines = ['{ "PostgreSQL-Backup-Manifest-Version": 2,', '"Files": [']
    lines.append(",\n".join(json.dumps({"Path": p, "Size": len(b), "Checksum-Algorithm": "SHA256",
                                        "Checksum": hashlib.sha256(b).hexdigest()})
                            for p, b in allf.items()) + "],")
    lines.append('"WAL-Ranges": [\n{ "Timeline": 1, "Start-LSN": "0/1000028", "End-LSN": "0/1000100" }\n],')
    body = ("\n".join(lines) + "\n").encode()
    manifest = body + f'"Manifest-Checksum": "{hashlib.sha256(body).hexdigest()}"}}\n'.encode()
    if tamper:
        v = ts_files["PG_17_202406281/5/9000"]
        ts_files["PG_17_202406281/5/9000"] = bytes([v[0] ^ 1]) + v[1:]   # always a changed byte
    d.mkdir(parents=True)

    def put(name, files):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for p, b in files.items():
                ti = tarfile.TarInfo(p)
                ti.size = len(b)
                tar.addfile(ti, io.BytesIO(b))
        (d / name).write_bytes(subprocess.run(["zstd", "-q", "-c"], input=buf.getvalue(),
                                              capture_output=True, check=True).stdout)
    put("base.tar.zst", base_files)
    if not drop_ts_tar:
        put("16400.tar.zst", ts_files)
    (d / "backup_manifest").write_bytes(manifest)


def write_tar_base(d: Path, start: str, tamper: bool = False) -> None:
    """A base like pg_basebackup -D - writes: backup_label first, the manifest last."""
    label = (f"START WAL LOCATION: 0/1000028 (file {start})\nCHECKPOINT LOCATION: 0/1000060\n"
             "BACKUP METHOD: streamed\n").encode()
    files = {"backup_label": label, "PG_VERSION": b"17\n", "base/1/1259": os.urandom(5000)}
    lines = ['{ "PostgreSQL-Backup-Manifest-Version": 2,', '"Files": [']
    ents = [json.dumps({"Path": p, "Size": len(b), "Checksum-Algorithm": "SHA256",
                        "Checksum": hashlib.sha256(b).hexdigest()}) for p, b in files.items()]
    lines.append(",\n".join(ents) + "],")
    lines.append('"WAL-Ranges": [\n{ "Timeline": 1, "Start-LSN": "0/1000028", "End-LSN": "0/1000100" }\n],')
    body = ("\n".join(lines) + "\n").encode()
    manifest = body + f'"Manifest-Checksum": "{hashlib.sha256(body).hexdigest()}"}}\n'.encode()
    if tamper:
        v = files["base/1/1259"]
        files["base/1/1259"] = bytes([v[0] ^ 1]) + v[1:]   # always a changed byte
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for p, b in list(files.items()) + [("backup_manifest", manifest)]:
            ti = tarfile.TarInfo(p)
            ti.size = len(b)
            tar.addfile(ti, io.BytesIO(b))
    d.mkdir(parents=True)
    (d / "base.tar.zst").write_bytes(subprocess.run(["zstd", "-q", "-c"], input=buf.getvalue(),
                                                    capture_output=True, check=True).stdout)


class RestoreRetryTest(unittest.TestCase):
    """A verified base whose restore test never ran (12-08: no room on sb4ec) is restored by
    the next cycle even when no new base is due, instead of waiting a week for one."""

    def run_cycle(self, base: dict, disk: dict, result: dict | None = None):
        from unittest import mock
        with tempfile.TemporaryDirectory(prefix="plx-physretry-test-") as d:
            env = pb.Env({"PLX_PHYSBACKUP_STATE": d})
            restored, marked = [], []
            inv = {"bases": [base], "wal": {}}
            with mock.patch.object(env, "inventory", lambda: inv), \
                    mock.patch.object(env, "db_bytes", lambda: 100), \
                    mock.patch.object(env, "remote", lambda host, args: marked.append(args)), \
                    mock.patch.object(pb, "plan", lambda inv, now, p: {
                        "due": False, "newest_usable": base["name"], "newest_usable_at": None,
                        "kinds": {base["name"]: "usable"}}), \
                    mock.patch.object(pb, "guard", lambda *a, **k: {"inventory": {}}), \
                    mock.patch.object(pb, "backup_disk", lambda inv: disk), \
                    mock.patch.object(pb, "restore_test", lambda env, name: restored.append(
                        name) or (result or {"restorable": True, "seconds": 5, "exit": 0})):
                code = pb.cycle(env, pb.Policy())
                status = json.loads((Path(d) / "status.json").read_text())
        return code, restored, marked, status

    def test_untested_base_is_restored_when_no_base_is_due(self):
        base = {"name": "base-20261208T0435Z", "done": True, "verified": "x", "bytes": 10}
        code, restored, marked, status = self.run_cycle(base, {"used": 0, "avail": 10_000})
        self.assertEqual((code, restored), (0, ["base-20261208T0435Z"]))
        self.assertTrue(marked and marked[0][-1].startswith("restore_ok "))
        self.assertEqual(status["restore"]["result"], "ok")

    def test_a_tested_base_is_not_restored_again(self):
        base = {"name": "base-20261208T0435Z", "done": True, "verified": "x", "bytes": 10,
                "restore_ok": "restore_ok 2026-12-08T09:00:00Z"}
        code, restored, _, status = self.run_cycle(base, {"used": 0, "avail": 10_000})
        self.assertEqual((code, restored, status["cycle"]["result"]), (0, [], "not_due"))

    def test_a_failed_restore_names_where_its_server_log_was_kept(self):
        base = {"name": "base-20261208T0435Z", "done": True, "verified": "x", "bytes": 10}
        failed = {"restorable": False, "problems": ["not_promoted"], "exit": 1,
                  "log": "sb4ec:~/plx-backup/restore-test-failed.pg.log"}
        code, restored, marked, status = self.run_cycle(base, {"used": 0, "avail": 10_000},
                                                        failed)
        self.assertEqual(code, 1)
        self.assertEqual(status["restore"]["result"], "failed")
        self.assertEqual(status["restore"]["problems"], ["not_promoted"])
        self.assertEqual(status["restore"]["log"], failed["log"])
        self.assertTrue(marked and "not_promoted" in marked[0][-1])

    def test_still_no_room_fails_and_says_so(self):
        base = {"name": "base-20261208T0435Z", "done": True, "verified": "x", "bytes": 10}
        code, restored, _, status = self.run_cycle(base, {"used": 900, "avail": 150})
        self.assertEqual((code, restored), (1, []))
        self.assertEqual(status["restore"]["result"], "no_room")
        self.assertIn("no_room", status["cycle"]["detail"])


@unittest.skipUnless(shutil.which("zstd"), "zstd not installed")
class LifecycleTest(unittest.TestCase):
    """Verify, guard and prune on a backup root in a temporary HOME."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="plx-physbackup-test-")
        self.home = Path(self._tmp.name) / "home"
        self.root = self.home / "plx-backup"
        self.wal = self.root / "wal-1122"
        self.wal.mkdir(parents=True)
        self.env = FakeEnv(self.home, Path(self._tmp.name) / "state")
        self.env.source_host = "src"

    def tearDown(self):
        self._tmp.cleanup()

    def segments(self, names):
        for n in names:
            (self.wal / n).write_bytes(b"w" * 1000)

    def run_seq(self, log: int, first: int, n: int) -> list[str]:
        out, l, s = [], log, first
        for _ in range(n):
            out.append(seg(l, s))
            s += 1
            if s == 0x100:
                l, s = l + 1, 0
        return out

    def test_verify_marks_good_base_and_refuses_tampered_or_gapped(self):
        names = self.run_seq(0x10, 0xFE, 6)   # crosses a log boundary (FF -> 00)
        self.segments(names)
        write_tar_base(self.root / "base-20261201T1700Z", names[0])
        (self.root / "base-20261201T1700Z.log").write_text("done\n")
        res = pr.verify(self.root, "base-20261201T1700Z", [str(self.wal)], "lz4")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["start_wal"], names[0])
        self.assertEqual(res["wal"]["segments"], 6)
        log = (self.root / "base-20261201T1700Z.log").read_text()
        self.assertIn("verified ", log)
        self.assertIn(f"start_wal {names[0]}", log)
        # one byte changed in one file: refused
        write_tar_base(self.root / "base-20261201T1800Z", names[0], tamper=True)
        res = pr.verify(self.root, "base-20261201T1800Z", [str(self.wal)], "lz4")
        self.assertFalse(res["ok"])
        self.assertTrue(any("differ from the manifest" in p for p in res["problems"]))
        # a segment missing after the start: refused
        (self.wal / names[3]).unlink()
        write_tar_base(self.root / "base-20261201T1900Z", names[0])
        res = pr.verify(self.root, "base-20261201T1900Z", [str(self.wal)], "lz4")
        self.assertFalse(res["ok"])
        self.assertTrue(any("gaps" in p for p in res["problems"]))
        self.assertIn("verify_failed", (self.root / "base-20261201T1900Z.log").read_text())

    def test_verify_covers_a_second_tablespace_and_refuses_one_that_is_missing_or_changed(self):
        names = self.run_seq(0x10, 0xFE, 4)
        self.segments(names)
        for ts, kw, ok in (("1700", {}, True), ("1800", {"tamper": True}, False),
                           ("1900", {"drop_ts_tar": True}, False)):
            b = f"base-20261201T{ts}Z"
            write_tablespace_base(self.root / b, names[0], **kw)
            (self.root / f"{b}.log").write_text("done\n")
            res = pr.verify(self.root, b, [str(self.wal)], "lz4")
            self.assertEqual(res["ok"], ok, res)
            if ok:
                self.assertEqual(res["files"], 5)   # 2 base files + 1 + 2 in the tablespace
            else:
                self.assertTrue(any("manifest files missing" in p or "differ from the manifest" in p
                                    for p in res["problems"]), res)

    def test_discard_removes_a_failed_transfer_but_never_a_finished_base(self):
        names = self.run_seq(0x10, 0xFE, 3)
        self.segments(names)
        (self.root / "base-20261201T1700Z").mkdir()
        (self.root / "base-20261201T1700Z" / "base.tar.zst").write_bytes(b"")
        res = pr.discard(self.root, "base-20261201T1700Z")
        self.assertTrue(res["ok"], res)
        self.assertFalse((self.root / "base-20261201T1700Z").exists())
        write_tar_base(self.root / "base-20261201T1800Z", names[0])
        (self.root / "base-20261201T1800Z.log").write_text("done\n")
        res = pr.discard(self.root, "base-20261201T1800Z")
        self.assertFalse(res["ok"])
        self.assertTrue((self.root / "base-20261201T1800Z" / "base.tar.zst").is_file())
        self.assertFalse(pr.discard(self.root, "../etc")["ok"])

    def test_guard_prunes_by_policy_logs_each_deletion_and_writes_status(self):
        for n in (1, 10, 60):   # cardinality: no segment lost or kept wrongly
            with self.subTest(n=n):
                shutil.rmtree(self.root)
                self.wal.mkdir(parents=True)
                old = self.run_seq(0x20, 0xF0, n)
                keep = self.run_seq(0x20 + (0xF0 + n) // 0x100, (0xF0 + n) % 0x100, 5)
                self.segments(old + keep)
                (self.wal / "00000002.history").write_text("1\t0/0\tx\n")
                (self.wal / (keep[-1] + ".partial")).write_bytes(b"p")
                # an old base the archive cannot roll forward, and the new verified one
                old_base = self.root / "base-20261120T0100Z"
                old_base.mkdir()
                (old_base / "base.tar.zst").write_bytes(b"x" * 10)
                (self.root / "base-20261120T0100Z.log").write_text(f"done\nstart_wal {old[0]}\n")
                write_tar_base(self.root / "base-20261201T1700Z", keep[0])
                (self.root / "base-20261201T1700Z.log").write_text("done\n")
                res = pr.verify(self.root, "base-20261201T1700Z", [str(self.wal)], "lz4")
                self.assertTrue(res["ok"], res)
                g = pb.guard(self.env, pb.Policy(keep=1), apply=True, now=NOW)
                left = sorted(p.name for p in self.wal.iterdir())
                self.assertEqual(left, sorted(keep + ["00000002.history", keep[-1] + ".partial"]))
                self.assertFalse(old_base.exists())
                self.assertFalse((self.root / "base-20261120T0100Z.log").exists())
                self.assertTrue((self.root / "base-20261201T1700Z").is_dir())
                wal_del = [d for d in g["deleted"] if "files" in d]
                self.assertEqual(wal_del[0]["files"], n)
                self.assertEqual(wal_del[0]["bytes"], 1000 * n)
                logged = [json.loads(l) for l in
                          (self.env.state / "deletions.jsonl").read_text().splitlines()]
                self.assertTrue(all(e["at"].endswith("ET") and e["why"] and "bytes" in e
                                    for e in logged))
                status = json.loads((self.env.state / "status.json").read_text())
                self.assertEqual(status["kept"], ["base-20261201T1700Z"])
                self.assertEqual(status["newest_usable"], "base-20261201T1700Z")
                (self.env.state / "deletions.jsonl").unlink()

    def test_spark_side_refuses_a_cut_past_a_kept_base_or_an_unverified_keep(self):
        names = self.run_seq(0x30, 0, 8)
        self.segments(names)
        b = self.root / "base-20261201T1700Z"
        b.mkdir()
        (self.root / "base-20261201T1700Z.log").write_text(f"done\nstart_wal {names[2]}\n")
        plan = {"keep": ["base-20261201T1700Z"], "bases": [],
                "wal": [{"dir": "plx-backup/wal-1122", "before": names[5], "why": "t"}]}
        out = pr.prune(self.root, plan, ["plx-backup/wal-1122"])
        self.assertFalse(out["ok"])
        self.assertIn("not verified", out["refused"])
        (self.root / "base-20261201T1700Z.log").write_text(
            f"done\nstart_wal {names[2]}\nverified 2026-12-01T18:00:00Z\n")
        out = pr.prune(self.root, plan, ["plx-backup/wal-1122"])
        self.assertFalse(out["ok"])
        self.assertIn("passes a kept base", out["refused"])
        self.assertEqual(len(list(self.wal.iterdir())), 8)   # nothing deleted on a refusal
        plan["wal"][0]["before"] = names[2]
        plan["bases"] = [{"name": "base-20261201T1700Z", "why": "t"}]
        out = pr.prune(self.root, plan, ["plx-backup/wal-1122"])
        self.assertFalse(out["ok"])   # a kept base is never removed
        # a plan that removes the only finished base, keeping none: refused here too
        out = pr.prune(self.root, {"keep": [], "bases": [{"name": "base-20261201T1700Z",
                                                          "why": "t"}], "wal": []},
                       ["plx-backup/wal-1122"])
        self.assertFalse(out["ok"])
        self.assertIn("no verified base", out["refused"])
        self.assertTrue(b.is_dir())

    def test_guard_only_reads_while_a_cycle_holds_the_lock(self):
        import fcntl
        old = self.run_seq(0x40, 0, 3)
        self.segments(old)
        ob = self.root / "base-20261120T0100Z"
        ob.mkdir()
        (self.root / "base-20261120T0100Z.log").write_text(f"done\nstart_wal {old[0]}\n")
        nb = self.root / "base-20261201T1700Z"
        nb.mkdir()
        (self.root / "base-20261201T1700Z.log").write_text(
            f"done\nstart_wal {old[2]}\nverified 2026-12-01T18:00:00Z\n")
        self.env.state.mkdir(parents=True)
        # the root is a temporary folder, so "the backup disk" is the test host's own: no
        # disk bound here (12-10: the test failed on s7d3d, 94% used, and passed on the box)
        policy = pb.Policy(keep=1, limit_pct=100.0)
        with open(self.env.state / "cycle.lock", "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            rc = pb.guard_command(self.env, policy)
            self.assertTrue(ob.is_dir())   # nothing removed while the cycle runs
        self.assertEqual(rc, 0)
        pb.guard_command(self.env, policy)
        self.assertFalse(ob.exists())


# the source Spark's tools, stubbed: the receiving ssh behaves like sb4ec's forced command
# (receive_base.sh) and, like a real ssh, reads its stdin unless told otherwise
STUB_SSH = """#!/bin/bash
cmd="${@: -1}"; store="$STUB_STORE"
case "$cmd" in
  put\\ *) f="$store/${cmd#put }"; mkdir -p "$(dirname "$f")"; cat > "$f" ;;
  sha\\ *) cat > /dev/null; sha256sum "$store/${cmd#sha }" | cut -d' ' -f1 ;;
  done\\ *) cat > /dev/null; echo done > "$store/${cmd#done }.log" ;;
  *) echo "stub ssh: $cmd" >&2; exit 2 ;;
esac
"""
STUB_PSQL = """#!/bin/sh
case "$*" in *pg_tablespace*) echo "${STUB_SPC:-0}" ;; *) echo t ;; esac
"""
STUB_PGBB = """#!/bin/sh
# -D - streams one tar; -D <dir> writes a tar per tablespace and the manifest into it
while [ $# -gt 0 ]; do [ "$1" = -D ] && { d="$2"; break; }; shift; done
if [ "$d" = - ]; then head -c 300000 /dev/urandom; else
  mkdir -p "$d"; head -c 300000 /dev/urandom > "$d/base.tar.zst"
  head -c 200000 /dev/urandom > "$d/16400.tar.zst"; echo '{}' > "$d/backup_manifest"
fi
"""


@unittest.skipUnless(shutil.which("bash") and shutil.which("sha256sum") and
                     shutil.which("ionice"), "bash, sha256sum, ionice needed")
class StandbyBaseScriptTest(unittest.TestCase):
    """standby_base.sh arrives on stdin (``ssh host bash -s``): its tail must still run."""

    def test_script_from_stdin_runs_to_done_and_reports_it(self):
        with tempfile.TemporaryDirectory(prefix="plx-standby-base-test-") as d:
            d = Path(d)
            stub, store, home = d / "bin", d / "store", d / "home"
            for p in (stub, store, home):
                p.mkdir()
            for name, text in (("ssh", STUB_SSH), ("psql", STUB_PSQL),
                               ("pg_basebackup", STUB_PGBB)):
                (stub / name).write_text(text)
                (stub / name).chmod(0o755)
            os.environ["STUB_STORE"] = str(store)
            os.environ["PLX_PG_BIN"] = str(stub)
            try:
                env = FakeEnv(home, d / "state", path_prefix=f"{stub}:")
                ok, err = pb.take_base(env, "base-20261201T1700Z")
            finally:
                os.environ.pop("STUB_STORE")
                os.environ.pop("PLX_PG_BIN")
            self.assertTrue(ok, err)
            # the lines after the stream ran: sha compared, `done` sent
            self.assertEqual((store / "base-20261201T1700Z.log").read_text(), "done\n")
            self.assertEqual((store / "base-20261201T1700Z/base.tar.zst").stat().st_size, 300000)

    def test_a_second_tablespace_goes_through_a_staging_folder_and_all_files_arrive(self):
        with tempfile.TemporaryDirectory(prefix="plx-standby-base-test-") as d:
            d = Path(d)
            stub, store, home = d / "bin", d / "store", d / "home"
            for p in (stub, store, home):
                p.mkdir()
            for name, text in (("ssh", STUB_SSH), ("psql", STUB_PSQL),
                               ("pg_basebackup", STUB_PGBB)):
                (stub / name).write_text(text)
                (stub / name).chmod(0o755)
            os.environ.update(STUB_STORE=str(store), PLX_PG_BIN=str(stub), STUB_SPC="1",
                              PLX_BASE_STAGE=str(d / "stage"))
            try:
                env = FakeEnv(home, d / "state", path_prefix=f"{stub}:")
                ok, err = pb.take_base(env, "base-20261201T1700Z")
            finally:
                for k in ("STUB_STORE", "PLX_PG_BIN", "STUB_SPC", "PLX_BASE_STAGE"):
                    os.environ.pop(k)
            self.assertTrue(ok, err)
            got = sorted(p.name for p in (store / "base-20261201T1700Z").iterdir())
            self.assertEqual(got, ["16400.tar.zst", "backup_manifest", "base.tar.zst"])
            self.assertEqual((store / "base-20261201T1700Z.log").read_text(), "done\n")
            self.assertFalse((d / "stage" / "base-20261201T1700Z").exists())   # staging removed

    def test_restore_test_accepts_its_own_default_recipient_path(self):
        # the default (.config/plx/backup-recipient.json) was refused as "bad RECIPIENT" on 2 Dec
        for rec, bad in ((None, False), ("../x", True), ("a/../b", True)):
            env = {k: v for k, v in os.environ.items() if k != "RECIPIENT"}
            env.update(PLX_PG_DSN="postgresql:///nonexistent-plx-test", WAL_DIR="plx-backup/wal")
            if rec:
                env["RECIPIENT"] = rec
            r = subprocess.run(["bash", str(pb.RESTORE_SCRIPT)], capture_output=True, text=True,
                               env=env, timeout=60)
            self.assertEqual("bad RECIPIENT" in r.stdout, bad, (rec, r.stdout, r.stderr[-200:]))

    def test_a_run_without_its_done_line_is_not_taken(self):
        class Cut(pb.Env):
            def ssh(self, host, remote_cmd, stdin=b"", timeout=600):
                return subprocess.CompletedProcess([], 0, b"", b"")   # exit 0, tail lost
        ok, err = pb.take_base(Cut({}), "base-20261201T1700Z")
        self.assertFalse(ok)
        self.assertIn("no BASE_DONE", err)


class AlarmTest(unittest.TestCase):
    """physical_checks: what pages from the guard's status."""

    def status(self, **over):
        s = {"guard": {"at": (NOW - timedelta(minutes=30)).isoformat(), "problems": []},
             "wal": {"receiver": "active", "newest_at": (NOW - timedelta(minutes=5)).isoformat(),
                     "gaps_after_kept": []},
             "newest_usable": "base-20261201T1700Z",
             "newest_usable_at": (NOW - timedelta(hours=3)).isoformat(),
             "bases": [{"name": "base-20261201T1700Z", "restore_ok": "2026-12-01T19:00:00Z"}],
             "restore": {"result": "ok", "base": "base-20261201T1700Z"},
             "cycle": {"result": "ok"},
             "disks": {h: {"at": (NOW - timedelta(minutes=30)).isoformat(),
                           "mounts": [{"mount": "/", "used_pct": 60.0, "avail": 10 ** 12}]}
                       for h in ("box", "sb4ec", "s7d3d")}}
        s.update(over)
        return s

    def checks(self, status, raw=None):
        with tempfile.TemporaryDirectory(prefix="plx-physalarm-test-") as d:
            (Path(d) / "status.json").write_text(raw if raw is not None else json.dumps(status))
            found = oab.physical_checks(NOW, targets({}), {oab.PHYS_STATE_ENV: d})
        return {c["name"]: c for c in found}

    def test_healthy_is_quiet(self):
        c = self.checks(self.status())
        self.assertEqual({k: v["state"] for k, v in c.items() if v["state"] != "ok"}, {})
        self.assertIn("disk_used:sb4ec:/", c)

    def test_each_failure_pages(self):
        cases = {
            "guard stale": ({"guard": {"at": (NOW - timedelta(hours=27)).isoformat()}},
                            "backup_physical", "not reported"),
            "receiver down": ({"wal": {"receiver": "failed",
                                       "newest_at": NOW.isoformat()}}, "backup_physical",
                              "receiver is failed"),
            "wal stale": ({"wal": {"receiver": "active",
                                   "newest_at": (NOW - timedelta(hours=27)).isoformat()}},
                          "backup_physical", "newest archived WAL"),
            "base old": ({"newest_usable_at": (NOW - timedelta(days=8, hours=3)).isoformat()},
                         "backup_physical", "newest verified base"),
            "cycle failed": ({"cycle": {"result": "failed", "detail": "base x failed"}},
                             "backup_physical", "last cycle failed"),
            "no room": ({"restore": {"result": "no_room", "base": "base-20261201T1700Z",
                                     "problems": ["restore needs 590 GB"]}},
                        "backup_physical_restore", "no_room"),
            "never restored": ({"bases": [{"name": "base-20261201T1700Z"}], "restore": {},
                                "newest_usable_at": (NOW - timedelta(hours=27)).isoformat()},
                               "backup_physical_restore", "no passed restore test"),
            "disk full": ({"disks": {"sb4ec": {"at": NOW.isoformat(), "mounts": [
                {"mount": "/", "used_pct": 96.0, "avail": 160 * 10 ** 9}]}}},
                "disk_used:sb4ec:/", "96.0% used"),
            "spark unread": ({"disks": {"s7d3d": {"at": None, "error": "ssh timeout"}}},
                             "disk_used:s7d3d", "not read"),
        }
        for label, (over, key, words) in cases.items():
            with self.subTest(label):
                c = self.checks(self.status(**over))
                self.assertEqual(c[key]["state"], "breach", c[key])
                self.assertIn(words, c[key]["detail"])
        c = self.checks(self.status(disks={"sb4ec": {"at": NOW.isoformat(), "mounts": [
            {"mount": "/", "used_pct": 96.0, "avail": 1}]}}))
        self.assertEqual(c["disk_used:sb4ec:/"]["level"], "critical")

    def test_unreadable_or_missing_status(self):
        c = self.checks(None, raw="{not json")
        self.assertEqual(c["backup_physical"]["state"], "breach")
        found = oab.physical_checks(NOW, targets({}), {oab.PHYS_STATE_ENV: "/nonexistent-x"})
        self.assertEqual(found[0]["state"], "unknown")


class RestoreTestRecipientValidationTest(unittest.TestCase):
    """deploy/backup/physical_restore_test.sh: RECIPIENT accepts the default leading-dot path
    while rejecting path traversal, absolute paths, bare dot, and shell metacharacters."""

    SCRIPT = ROOT / "deploy/backup/physical_restore_test.sh"

    def _run(self, recipient: str | None) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory(prefix="plx-restore-rec-") as d:
            # Stub psql so valid inputs fail cleanly on primary_settings_unread instead of
            # touching Postgres or SSH, proving RECIPIENT validation passed.
            psql = Path(d) / "psql"
            psql.write_text("#!/bin/bash\nexit 0\n")
            psql.chmod(0o755)
            env = {k: v for k, v in os.environ.items() if k != "RECIPIENT"}
            env["PATH"] = f"{d}:{env.get('PATH', '')}"
            if recipient is not None:
                env["RECIPIENT"] = recipient
            return subprocess.run(["bash", str(self.SCRIPT)], env=env,
                                  capture_output=True, text=True)

    def test_default_and_safe_recipients_pass_validation(self):
        for val in (None, ".config/plx/backup-recipient.json", "plx-backup/recipient.json"):
            with self.subTest(recipient=val):
                res = self._run(val)
                self.assertEqual(res.returncode, 3)
                payload = json.loads(res.stdout.strip())
                self.assertEqual(payload["error"], "primary_settings_unread", res.stdout)

    def test_unsafe_recipients_are_rejected(self):
        for bad in ("../etc/passwd", "a/../b", "/etc/passwd", ";rm -rf /", "a;id", ".", ".."):
            with self.subTest(recipient=bad):
                res = self._run(bad)
                self.assertEqual(res.returncode, 3)
                payload = json.loads(res.stdout.strip())
                self.assertEqual(payload["error"], "bad RECIPIENT", res.stdout)


if __name__ == "__main__":
    unittest.main()
