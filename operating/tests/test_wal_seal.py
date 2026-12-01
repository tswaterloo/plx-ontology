"""The sealed WAL archive (deploy/backup/wal_seal.py) at its boundary: every finished file of
the RAM spool ends up sealed in the archive and only then leaves the spool (none lost, none
twice, WAL order kept), unknown files are never touched, the archive holds no plaintext, a
restore_command opens exactly the segment asked for and refuses a changed one, gaps are
found; and end to end on a throwaway cluster: a sealed base backup plus the sealed WAL that
pg_receivewal streamed restore to the last committed row."""
from __future__ import annotations

import gzip
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from operating.crypto import filestream as fs

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("wal_seal", ROOT / "deploy" / "backup" / "wal_seal.py")
wal_seal = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wal_seal)
DEV = {"PLX_CRYPTO_LOCAL_DEV": "1"}


def seg(n: int, tli: int = 1) -> str:
    return f"{tli:08X}{n // 256:08X}{n % 256:08X}"


class WalSealTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="plx-walseal-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        patcher = mock.patch.dict(os.environ, DEV)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.recipient_path = fs.dev_keygen(self.tmp / "keys")
        self.recipient = fs.load_recipient(self.recipient_path)
        self.spool, self.archive = self.tmp / "spool", self.tmp / "archive"
        self.spool.mkdir()

    def put(self, name: str, data: bytes) -> None:
        (self.spool / name).write_bytes(data)

    def test_cardinality_order_and_no_plaintext(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                shutil.rmtree(self.archive, ignore_errors=True)
                want = {}
                for i in range(n):
                    data = f"WAL {i} alice@example.com said the Croda price is 41.20".encode() * 50
                    want[seg(i + 1)] = data
                    self.put(seg(i + 1), data)
                out = wal_seal.seal_pass(self.spool, self.archive, self.recipient)
                self.assertEqual((out["sealed"], out["failed"]), (n, []))
                self.assertEqual(os.listdir(self.spool), [])
                sealed = sorted(os.listdir(self.archive))
                self.assertEqual(sealed, sorted(s + ".plxf" for s in want))
                for name in sealed:
                    self.assertNotIn(b"alice@example.com", (self.archive / name).read_bytes())
                for name, data in want.items():
                    dest = self.tmp / "pg_wal_dest"
                    self.assertEqual(wal_seal.restore(name, dest, self.archive, self.recipient), 0)
                    self.assertEqual(dest.read_bytes(), data)
                self.assertEqual(wal_seal.gaps(sealed), [])

    def test_partial_and_unknown_files_are_left_and_reported(self):
        self.put(seg(1), b"a")
        self.put(seg(2) + ".partial", b"b")
        self.put("00000002.history", b"1\t0/3000000\tbefore 2000-01-01\n")
        self.put("notes.txt", b"?")
        out = wal_seal.seal_pass(self.spool, self.archive, self.recipient)
        self.assertEqual(out["sealed"], 2)
        self.assertEqual(sorted(os.listdir(self.spool)), [seg(2) + ".partial", "notes.txt"])
        self.assertEqual(out["unexpected"], ["notes.txt"])
        code, status = wal_seal.status(self.spool, self.archive)
        self.assertEqual((code, status["unexpected"]), (1, ["notes.txt"]))

    def test_a_failed_seal_keeps_wal_order_and_the_plain_file(self):
        for i in (1, 2, 3):
            self.put(seg(i), b"x" * 10)
        real = fs.seal_file
        calls = []

        def flaky(src, dst, recipient, label):
            calls.append(src.name)
            if src.name == seg(2):
                raise OSError("disk full")
            return real(src, dst, recipient, label)
        with mock.patch.object(wal_seal.fs, "seal_file", flaky):
            out = wal_seal.seal_pass(self.spool, self.archive, self.recipient)
        self.assertEqual((out["sealed"], out["failed"]), (1, [f"{seg(2)}:OSError"]))
        self.assertEqual(calls, [seg(1), seg(2)])            # never past the failed one
        self.assertEqual(sorted(os.listdir(self.spool)), [seg(2), seg(3)])
        out = wal_seal.seal_pass(self.spool, self.archive, self.recipient)
        self.assertEqual((out["sealed"], os.listdir(self.spool)), (2, []))

    def test_a_crash_between_rename_and_unlink_reseals_the_same_bytes(self):
        self.put(seg(5), b"same bytes")
        wal_seal.seal_pass(self.spool, self.archive, self.recipient)
        self.put(seg(5), b"same bytes")                      # the plain copy came back
        out = wal_seal.seal_pass(self.spool, self.archive, self.recipient)
        self.assertEqual((out["sealed"], len(os.listdir(self.archive))), (1, 1))
        dest = self.tmp / "d"
        self.assertEqual(wal_seal.restore(seg(5), dest, self.archive, self.recipient), 0)
        self.assertEqual(dest.read_bytes(), b"same bytes")

    def test_restore_refuses_changed_moved_and_missing_segments(self):
        self.put(seg(7), b"seven" * 100)
        self.put(seg(8), b"eight" * 100)
        wal_seal.seal_pass(self.spool, self.archive, self.recipient)
        dest = self.tmp / "d"
        self.assertEqual(wal_seal.restore(seg(9), dest, self.archive, self.recipient),
                         wal_seal.RESTORE_MISSING)
        # segment 8's sealed bytes put under segment 7's name: the label refuses it
        shutil.copy(self.archive / (seg(8) + ".plxf"), self.archive / (seg(7) + ".plxf"))
        self.assertEqual(wal_seal.restore(seg(7), dest, self.archive, self.recipient),
                         wal_seal.RESTORE_BROKEN)
        self.assertGreater(wal_seal.RESTORE_BROKEN, 125)       # PostgreSQL aborts recovery
        blob = bytearray((self.archive / (seg(8) + ".plxf")).read_bytes())
        blob[-3] ^= 1
        (self.archive / (seg(8) + ".plxf")).write_bytes(bytes(blob))
        self.assertEqual(wal_seal.restore(seg(8), dest, self.archive, self.recipient),
                         wal_seal.RESTORE_BROKEN)
        self.assertFalse(dest.exists())
        self.assertEqual([p.name for p in self.tmp.glob("d.*")], [])

    def test_compressed_segments_open_to_the_plain_segment(self):
        data = os.urandom(4000)
        self.put(seg(3) + ".gz", gzip.compress(data))
        wal_seal.seal_pass(self.spool, self.archive, self.recipient)
        dest = self.tmp / "d"
        self.assertEqual(wal_seal.restore(seg(3), dest, self.archive, self.recipient), 0)
        self.assertEqual(dest.read_bytes(), data)

    def test_gaps_and_prune_plan_blockers(self):
        names = [seg(i) + ".plxf" for i in (1, 2, 4, 5)] + [seg(1, tli=2) + ".plxf"]
        self.assertEqual(wal_seal.gaps(names), ["tli1:3..3"])
        old = self.tmp / "wal-1122"
        old.mkdir()
        (old / "x.lz4").write_bytes(b"p" * 10)
        plan = wal_seal.prune_plan(self.archive, [old], None)
        self.assertEqual((plan["may_delete"], plan["blockers"]), (False, ["no_sealed_base_backup"]))
        base = self.tmp / "base-20261201T0000Z"
        base.mkdir()
        (self.tmp / "base-20261201T0000Z.log").write_text("done\n")
        plan = wal_seal.prune_plan(self.archive, [old], base)
        self.assertEqual(plan["blockers"], ["sealed_base_restore_not_passed"])
        (self.tmp / "base-20261201T0000Z.log").write_text("done\nrestore_ok 2026-12-01\n")
        self.archive.mkdir(exist_ok=True)
        plan = wal_seal.prune_plan(self.archive, [old], base)
        self.assertEqual((plan["may_delete"], plan["bytes"]), (True, 10))
        self.assertTrue(old.exists())                         # a plan never deletes


@unittest.skipUnless(shutil.which("initdb") or Path("/usr/lib/postgresql/17/bin/initdb").exists(),
                     "no initdb")
class SealedPointInTimeRestoreTest(unittest.TestCase):
    """A throwaway primary; pg_receivewal into a spool; the seal loop; a sealed base backup
    (``pg_basebackup -Ft -D -`` streamed into the sealer: no plaintext base on disk); then a
    new cluster from the opened base replays the sealed WAL through ``wal_seal.py restore``
    and holds every row committed before the last switch."""

    def setUp(self) -> None:
        self.bin = Path(os.environ.get("PG_BIN") or (
            "/usr/lib/postgresql/17/bin" if Path("/usr/lib/postgresql/17/bin/initdb").exists()
            else str(Path(shutil.which("initdb")).parent)))
        self.tmp = Path(tempfile.mkdtemp(prefix="plx-pitr-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.env = {**os.environ, **DEV}
        for k in ("PGHOST", "PGPORT", "PGDATABASE", "PGUSER"):
            self.env.pop(k, None)
        patcher = mock.patch.dict(os.environ, DEV)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.recipient = fs.dev_keygen(self.tmp / "keys")
        self.port = str(56000 + os.getpid() % 2000)

    def pg(self, tool: str, *args: str, **kw) -> subprocess.CompletedProcess:
        return subprocess.run([str(self.bin / tool), *args], env=self.env, check=True,
                              capture_output=True, timeout=180, **kw)

    def sql(self, data: Path, query: str) -> str:
        return self.pg("psql", "-X", "-h", str(self.tmp / "run"), "-p", self.port, "-d",
                       "postgres", "-Atc", query).stdout.decode().strip()

    def start(self, data: Path) -> None:
        log = data.parent / f"{data.name}.log"
        try:
            self.pg("pg_ctl", "-D", str(data), "-l", str(log), "-w",
                    "-o", f"-p {self.port} -k {self.tmp / 'run'} -c listen_addresses=''", "start")
        except subprocess.CalledProcessError:
            self.fail("server did not start: " + log.read_text()[-1500:])
        self.addCleanup(subprocess.run, [str(self.bin / "pg_ctl"), "-D", str(data), "-m",
                                         "immediate", "stop"], env=self.env,
                        capture_output=True)

    def test_sealed_base_and_sealed_wal_restore_every_committed_row(self):
        (self.tmp / "run").mkdir()
        primary = self.tmp / "primary"
        self.pg("initdb", "-D", str(primary), "-A", "trust", "--no-sync")
        with open(primary / "postgresql.conf", "a") as conf:
            conf.write("wal_level = replica\nmax_wal_senders = 4\nfsync = off\n")
        self.start(primary)
        self.sql(primary, "CREATE TABLE t (id int, who text)")
        self.sql(primary, "INSERT INTO t SELECT g, 'alice@example.com' FROM generate_series(1, 100) g")
        self.sql(primary, "SELECT pg_create_physical_replication_slot('arch')")
        spool, archive = self.tmp / "spool", self.tmp / "archive"
        spool.mkdir()
        receiver = subprocess.Popen(
            [str(self.bin / "pg_receivewal"), "-h", str(self.tmp / "run"), "-p", self.port,
             "-D", str(spool), "--slot", "arch", "--no-loop", "-n"], env=self.env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(receiver.kill)
        deadline = time.time() + 30   # streaming before the base backup starts
        while time.time() < deadline and not any(n.endswith(".partial") for n in os.listdir(spool)):
            time.sleep(0.2)
        base = self.tmp / "base.tar.plxf"
        dump = subprocess.Popen([str(self.bin / "pg_basebackup"), "-h", str(self.tmp / "run"),
                                 "-p", self.port, "-D", "-", "-Ft", "-X", "none", "-c", "fast"],
                                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        with open(base, "wb") as out:
            fs.seal_stream(dump.stdout, out.write, fs.load_recipient(self.recipient), "base/base.tar")
        self.assertEqual(dump.wait(), 0)
        self.sql(primary, "INSERT INTO t SELECT g, 'bob@example.com' FROM generate_series(101, 250) g")
        lsn = self.sql(primary, "SELECT pg_walfile_name(pg_switch_wal())")
        deadline = time.time() + 60
        while time.time() < deadline and not (spool / lsn).exists() \
                and not (archive / (lsn + ".plxf")).exists():
            wal_seal.seal_pass(spool, archive, fs.load_recipient(self.recipient))
            time.sleep(0.5)
        wal_seal.seal_pass(spool, archive, fs.load_recipient(self.recipient))
        receiver.kill()
        receiver.wait()
        self.pg("pg_ctl", "-D", str(primary), "-m", "fast", "stop")
        self.assertTrue((archive / (lsn + ".plxf")).exists(), sorted(os.listdir(archive)))
        for name in os.listdir(archive):
            self.assertNotIn(b"bob@example.com", (archive / name).read_bytes())
        self.assertNotIn(b"alice@example.com", base.read_bytes())
        restored = self.tmp / "restored"
        restored.mkdir(mode=0o700)
        opened = subprocess.Popen(["tar", "-x", "-C", str(restored)], stdin=subprocess.PIPE)
        with open(base, "rb") as src:
            fs.open_stream(src, opened.stdin.write, fs.load_recipient(self.recipient), "base/base.tar")
        opened.stdin.close()
        self.assertEqual(opened.wait(), 0)
        (restored / "recovery.signal").touch()
        command = (f"{sys.executable} {ROOT / 'deploy' / 'backup' / 'wal_seal.py'} restore %f %p "
                   f"--archive {archive} --recipient {self.recipient}")
        with open(restored / "postgresql.conf", "a") as conf:
            conf.write(f"restore_command = '{command}'\nrecovery_target_action = 'promote'\n")
        self.start(restored)
        deadline = time.time() + 120
        while time.time() < deadline and self.sql(restored, "SELECT pg_is_in_recovery()") != "f":
            time.sleep(0.5)
        self.assertEqual(self.sql(restored, "SELECT pg_is_in_recovery()"), "f")
        self.assertEqual(self.sql(restored, "SELECT count(*), count(*) FILTER (WHERE id > 100) FROM t"),
                         "250|150")
        log = (self.tmp / "restored.log").read_text()
        self.assertIn("restored log file", log)              # replayed from the sealed archive


class RestoreCommandTest(unittest.TestCase):
    """The restore_command of physical_restore_test.sh, rendered through the same two quoting
    layers it passes (local double quotes, then the remote heredoc), run for real."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="plx-restore-cmd-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home = self.tmp / "home"
        (self.home / "plx-backup" / "wal").mkdir(parents=True)
        (self.home / "plx-backup" / "wal" / "000000010000000000000001").write_bytes(b"plain-segment")
        line = next(l for l in (ROOT / "deploy" / "backup" / "physical_restore_test.sh").read_text()
                    .splitlines() if l.startswith("restore_command = "))
        rendered = subprocess.run(
            ["bash", "-c", 'SWAL=plx-backup/wal-sealed; WAL=plx-backup/wal; REC=rec.json\n'
             'x="' + line.split(" = ", 1)[1] + '"\ncat <<EOF\n$x\nEOF'],
            env={"HOME": str(self.home), "PATH": os.environ["PATH"]}, capture_output=True, text=True, check=True)
        # the value of a single-quoted postgresql.conf string: a backslash escapes the next character
        self.command = rendered.stdout.strip()[1:-1].replace("\\$", "$")

    def run_cmd(self, name: str) -> tuple[int, bytes]:
        dest = self.tmp / "out"
        dest.unlink(missing_ok=True)
        cmd = self.command.replace("%f", name).replace("%p", str(dest))
        code = subprocess.run(["sh", "-c", cmd], env={"HOME": str(self.home), "PATH": os.environ["PATH"]},
                              capture_output=True).returncode
        return code, dest.read_bytes() if dest.exists() else b""

    def tool(self, exit_code: int) -> None:
        tools = self.home / "plx-backup" / "tools"
        tools.mkdir(parents=True, exist_ok=True)
        (tools / "wal_seal.py").write_text(f"import sys\nsys.exit({exit_code})\n")

    def test_off_or_tool_absent_is_the_plain_archive_command(self) -> None:
        # no wal_seal.py, no sealed dir: a present segment is copied, an absent one is "not found" (1)
        self.assertEqual(self.run_cmd("000000010000000000000001"), (0, b"plain-segment"))
        self.assertEqual(self.run_cmd("000000010000000000000002")[0], 1)
        # sealed dir exists but the tool was never installed: still the plain command
        (self.home / "plx-backup" / "wal-sealed").mkdir()
        self.assertEqual(self.run_cmd("000000010000000000000001"), (0, b"plain-segment"))
        self.assertEqual(self.run_cmd("000000010000000000000002")[0], 1)

    def test_sealing_on_missing_falls_to_plain_but_broken_aborts(self) -> None:
        (self.home / "plx-backup" / "wal-sealed").mkdir()
        self.tool(1)   # the tool says "not in the sealed archive"
        self.assertEqual(self.run_cmd("000000010000000000000001"), (0, b"plain-segment"))
        self.assertEqual(self.run_cmd("000000010000000000000002")[0], 1)
        self.tool(200)   # a sealed segment that does not open: recovery aborts, never "missing"
        self.assertEqual(self.run_cmd("000000010000000000000001")[0], 200)
        self.tool(2)     # the tool crashed: not "not found" either
        self.assertEqual(self.run_cmd("000000010000000000000002")[0], 2)

    def test_unreadable_recipient_is_broken_not_missing(self) -> None:
        run = subprocess.run([sys.executable, str(ROOT / "deploy" / "backup" / "wal_seal.py"), "restore",
                              "000000010000000000000001", str(self.tmp / "o"), "--archive", str(self.tmp),
                              "--recipient", str(self.tmp / "absent.json")], capture_output=True)
        self.assertEqual(run.returncode, 200)


if __name__ == "__main__":
    unittest.main()
