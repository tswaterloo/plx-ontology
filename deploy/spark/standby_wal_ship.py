#!/usr/bin/env python3
"""The s7d3d standby fed by zstd-compressed WAL batches instead of the ssh-zlib stream.

Why (12-05, measured on real WAL from sb4ec's archive): the box's WAL is the one steady
egress cost (~$0.09/GB). The old path (plx-spark-standby-tunnel@, a reverse ssh tunnel with
``Compression=yes``) streams it compressed per ssh packet with zlib: ~0.75 of the WAL bytes on
the wire. Whole 16 MB segments compressed with zstd -19 cost 0.46-0.65, and nothing better is
reachable without changing the WAL itself (34-57% of its bytes are full-page images that
``wal_compression=zstd`` already compressed).

How, in one process on the box (``ship <spark>``, unit plx-standby-wal-ship@<spark>):

* a replication client (the PostgreSQL wire protocol, stdlib only) holds the standby's own
  physical slot (``plx_s7d3d``) and writes the WAL into a spool of whole 16 MB segments
  (``/data/plx-state/wal-ship/<spark>/``);
* every ``--interval`` seconds the completed segments go as ONE batch (tar + zstd -19
  --long; a backlog over ``--burst-segments`` at ``--burst-level`` 9; ssh ``Compression=no``) to ``receive`` on the Spark, which checks every segment's
  sha256 against the batch's manifest, stores it where the standby's ``restore_command``
  already reads (``~/plx-ai/walarch/<segment>.lz4``), and answers with the standby's replay
  position once it has replayed the batch (or after ``--wait`` seconds);
* the client then reports ``flush`` = the end of what the Spark holds and ``apply`` = what
  the standby replayed. So the slot keeps exactly the WAL not yet on the Spark, and
  ``pg_stat_replication`` keeps one streaming row for ``plx_s7d3d`` whose ``replay_lsn`` is
  the standby's real replay point: every lag guard on the box (operating/pg/wal_budget.py,
  ship_swap, dp_train, convert, free_space_run.sh, the ops slot alarms) reads the truth
  without a change.

The standby lags by the time a segment takes to fill plus ``--interval`` (120 s). Quiet hours
fill a segment slowly (1-5 MB/min: 3-16 min), so WAL that sat ``--switch-after`` (180 s) in
an unfinished segment makes the shipper close it (``pg_switch_wal``, a plain session as the
unit's login) and ship it at once; a switched segment is mostly zeros and packs to almost
nothing. Lag stays under ~5 min, inside standby_guard.py's 600 s. DR: the slot never lets
the box drop WAL the Spark does not hold.

Fails closed: a protocol surprise (a gap, a timeline switch, an error) ends the process with
a message; systemd restarts it and it resumes from the last batch the Spark confirmed (the
spool is rebuilt from the slot). A batch that fails to ship stays in the spool and is retried
(the error is in the status file and the log). A spool over ``--spool-max-gb`` stops reading
the stream (the slot then holds the WAL and the box's WAL budget pauses heavy writers).

  standby_wal_ship.py ship <spark> [--interval 120] [--level 19]      (box, the unit)
  standby_wal_ship.py receive --dir DIR [--wait 60]                   (Spark, over ssh)
  standby_wal_ship.py pack OUT SEGMENT...                             (a batch from files: measuring, rehearsal)
  standby_wal_ship.py status <spark>                                  (box: the status file)

Cutover and undo: deploy/spark/standby_wal_ship_cutover.sh cutover|undo [spark].
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import io
import json
import os
import re
import shlex
import socket
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

SEG_NAME = re.compile(r"^[0-9A-F]{24}$")
PG_EPOCH = 946684800  # 2000-01-01 in Unix seconds
STATUS_EVERY = 10.0   # seconds between standby status updates (wal_sender_timeout is 60 s)


def should_switch(now: float, partial_since: float | None, last_switch: float | None,
                  after: float) -> bool:
    """Whether to close the box's current segment (``pg_switch_wal``): WAL has sat in the
    unfinished segment for ``after`` seconds (quiet hours: a segment can take 3-16 min to
    fill, the standby would fall past standby_guard's 600 s) and no switch was asked within
    ``after``. ``after`` <= 0: never."""
    if after <= 0 or partial_since is None or now - partial_since < after:
        return False
    return last_switch is None or now - last_switch >= after


class ShipError(RuntimeError):
    """Anything the shipper will not guess its way past."""


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + msg, flush=True)


# ---- LSNs and segment names --------------------------------------------------------------

def lsn_in(text: str) -> int:
    hi, lo = text.split("/")
    return (int(hi, 16) << 32) | int(lo, 16)


def lsn_out(value: int) -> str:
    return f"{value >> 32:X}/{value & 0xFFFFFFFF:X}"


def seg_name(tli: int, segno: int, seg_size: int) -> str:
    per = 0x100000000 // seg_size
    return f"{tli:08X}{segno // per:08X}{segno % per:08X}"


def seg_of(name: str, seg_size: int) -> tuple[int, int]:
    """(timeline, segment number) of a segment file name."""
    if not SEG_NAME.match(name):
        raise ShipError(f"not a WAL segment name: {name!r}")
    per = 0x100000000 // seg_size
    return int(name[:8], 16), int(name[8:16], 16) * per + int(name[16:], 16)


# ---- the PostgreSQL wire protocol (replication connection over the box's local socket) ----

class Replication:
    """A physical replication connection. Peer authentication only (the unit's login maps to
    the replication role, pg_ident ``plx_standby``); any other authentication request is
    refused rather than answered."""

    def __init__(self, socket_path: str, user: str, application: str, timeout: float = 30,
                 database: str | None = None):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(timeout)
        self.sock.connect(socket_path)
        self.buf = b""
        # database=None: a physical replication connection; else a plain session there
        pairs = [("user", user), ("application_name", application)]
        pairs.append(("replication", "true") if database is None else ("database", database))
        params = b"".join(k.encode() + b"\0" + v.encode() + b"\0" for k, v in pairs)
        body = struct.pack("!i", 196608) + params + b"\0"
        self.sock.sendall(struct.pack("!i", len(body) + 4) + body)
        while True:
            kind, data = self.read()
            if kind == b"R":
                code = struct.unpack("!i", data[:4])[0]
                if code != 0:
                    raise ShipError(f"the box asked for authentication {code}: peer only")
            elif kind == b"E":
                raise ShipError("connect: " + error_text(data))
            elif kind == b"Z":
                return

    def _fill(self, n: int) -> None:
        while len(self.buf) < n:
            chunk = self.sock.recv(1 << 20)
            if not chunk:
                raise ShipError("the box closed the replication connection")
            self.buf += chunk

    def read(self) -> tuple[bytes, bytes]:
        self._fill(5)
        kind, size = self.buf[:1], struct.unpack("!i", self.buf[1:5])[0]
        self._fill(1 + size)
        data, self.buf = self.buf[5:1 + size], self.buf[1 + size:]
        return kind, data

    def close(self) -> None:
        try:
            self.send(b"X", b"")
        except OSError:
            pass
        self.sock.close()

    def pending(self) -> bool:
        return bool(self.buf)

    def send(self, kind: bytes, data: bytes) -> None:
        self.sock.sendall(kind + struct.pack("!i", len(data) + 4) + data)

    def query(self, sql: str) -> list[list[str | None]]:
        self.send(b"Q", sql.encode() + b"\0")
        rows: list[list[str | None]] = []
        err = None
        while True:
            kind, data = self.read()
            if kind == b"D":
                n = struct.unpack("!h", data[:2])[0]
                pos, row = 2, []
                for _ in range(n):
                    ln = struct.unpack("!i", data[pos:pos + 4])[0]
                    pos += 4
                    row.append(None if ln < 0 else data[pos:pos + ln].decode())
                    pos += max(ln, 0)
                rows.append(row)
            elif kind == b"E":
                err = error_text(data)
            elif kind == b"Z":
                if err:
                    raise ShipError(f"{sql.split()[0]}: {err}")
                return rows

    def start(self, slot: str, lsn: int, tli: int) -> None:
        self.send(b"Q", f"START_REPLICATION SLOT {slot} PHYSICAL {lsn_out(lsn)} TIMELINE {tli}"
                  .encode() + b"\0")
        kind, data = self.read()
        if kind == b"E":
            raise ShipError("START_REPLICATION: " + error_text(data))
        if kind != b"W":
            raise ShipError(f"START_REPLICATION answered {kind!r}")

    def status(self, write: int, flush: int, apply: int, reply: bool = False) -> None:
        now = int((time.time() - PG_EPOCH) * 1e6)
        self.send(b"d", b"r" + struct.pack("!QQQqB", write, flush, apply, now, int(reply)))


def error_text(data: bytes) -> str:
    fields = {}
    for part in data.split(b"\0"):
        if part:
            fields[part[:1]] = part[1:].decode(errors="replace")
    return f"{fields.get(b'S', 'ERROR')}: {fields.get(b'M', '?')}"


# ---- the spool: whole segments on the box until the Spark holds them -----------------------

class Spool:
    def __init__(self, path: Path, tli: int, seg_size: int):
        self.path, self.tli, self.seg_size = path, tli, seg_size
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.fd: int | None = None
        self.segno = -1

    def reset(self) -> None:
        """A restart re-receives everything after the last confirmed batch: what an earlier
        run left in the spool is not trusted."""
        for p in self.path.iterdir():
            if SEG_NAME.match(p.name.split(".")[0]):
                p.unlink()

    def write(self, lsn: int, data: bytes) -> list[str]:
        """Writes ``data`` starting at ``lsn``; returns the segments it completed."""
        done = []
        while data:
            segno, off = divmod(lsn, self.seg_size)
            if segno != self.segno:
                if self.fd is not None:
                    raise ShipError(f"segment {self.segno:X} left incomplete")
                if off:
                    raise ShipError(f"stream starts mid-segment at {lsn_out(lsn)}")
                self.segno = segno
                self.fd = os.open(self.partial(), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            take = min(len(data), self.seg_size - off)
            os.pwrite(self.fd, data[:take], off)
            data, lsn = data[take:], lsn + take
            if off + take == self.seg_size:
                os.fsync(self.fd)
                os.close(self.fd)
                self.fd = None
                name = seg_name(self.tli, self.segno, self.seg_size)
                os.rename(self.partial(), self.path / name)
                dfd = os.open(self.path, os.O_RDONLY)
                os.fsync(dfd)
                os.close(dfd)
                done.append(name)
                self.segno = -1
        return done

    def partial(self) -> Path:
        return self.path / (seg_name(self.tli, self.segno, self.seg_size) + ".partial")

    def ready(self) -> list[str]:
        return sorted(p.name for p in self.path.iterdir() if SEG_NAME.match(p.name))

    def ready_bytes(self) -> int:
        return len(self.ready()) * self.seg_size


# ---- batches -----------------------------------------------------------------------------

def pack(out: Path, segments: list[Path], level: int = 19, threads: int = 2) -> dict[str, Any]:
    """One batch: a tar (MANIFEST.json first: names, sizes, sha256) through zstd --long.
    Returns the manifest plus the raw and packed byte counts."""
    manifest = {"segments": []}
    for p in segments:
        h = hashlib.sha256()
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        manifest["segments"].append({"name": p.name, "size": p.stat().st_size,
                                     "sha256": h.hexdigest()})
    with open(out, "wb") as dst:
        z = subprocess.Popen(["zstd", "-q", f"-{level}", "--long=27", f"-T{threads}", "-c"],
                             stdin=subprocess.PIPE, stdout=dst)
        assert z.stdin is not None
        with tarfile.open(fileobj=z.stdin, mode="w|", format=tarfile.USTAR_FORMAT) as tar:
            body = json.dumps(manifest).encode()
            info = tarfile.TarInfo("MANIFEST.json")
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
            for p in segments:
                tar.add(str(p), arcname=p.name, recursive=False)
        z.stdin.close()
        if z.wait() != 0:
            raise ShipError(f"zstd exited {z.returncode}")
    manifest["raw_bytes"] = sum(s["size"] for s in manifest["segments"])
    manifest["packed_bytes"] = out.stat().st_size
    return manifest


def receive(src: Any, dest: Path, seg_size: int, store: Callable[[Path, Path], None],
            replay: Callable[[], int | None], wait: float,
            sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """The Spark side: unpack one batch from ``src`` (a zstd stream), check every segment
    against the manifest, store each with ``store(raw, final)`` (atomic), then wait up to
    ``wait`` s for the standby to replay past the batch and report where it is."""
    dest.mkdir(parents=True, exist_ok=True)
    tmpdir = Path(tempfile.mkdtemp(prefix=".wal-ship-", dir=dest))
    z = subprocess.Popen(["zstd", "-q", "-d", "--long=27", "-c"], stdin=src,
                         stdout=subprocess.PIPE)
    stored: list[str] = []
    try:
        assert z.stdout is not None
        with tarfile.open(fileobj=z.stdout, mode="r|") as tar:
            manifest = None
            want: list[dict[str, Any]] = []
            for member in tar:
                f = tar.extractfile(member)
                if f is None:
                    raise ShipError(f"batch member {member.name!r} is not a file")
                if manifest is None:
                    if member.name != "MANIFEST.json":
                        raise ShipError("batch does not start with its manifest")
                    manifest = json.loads(f.read())
                    want = list(manifest["segments"])
                    continue
                if not want or member.name != want[0]["name"]:
                    raise ShipError(f"batch member {member.name!r} is not the next in the manifest")
                spec = want.pop(0)
                seg_of(spec["name"], seg_size)
                if spec["size"] != seg_size or member.size != seg_size:
                    raise ShipError(f"{member.name}: {member.size} bytes, a segment is {seg_size}")
                raw = tmpdir / member.name
                h = hashlib.sha256()
                with open(raw, "wb") as out:
                    for chunk in iter(lambda: f.read(1 << 20), b""):
                        h.update(chunk)
                        out.write(chunk)
                if h.hexdigest() != spec["sha256"]:
                    raise ShipError(f"{member.name}: sha256 differs from the manifest")
                store(raw, dest / member.name)
                raw.unlink()
                stored.append(member.name)
            if manifest is None or want:
                raise ShipError(f"batch ended early: {len(want)} segment(s) missing")
        if z.wait() != 0:
            raise ShipError(f"zstd -d exited {z.returncode}")
    finally:
        for p in tmpdir.iterdir():
            p.unlink()
        tmpdir.rmdir()
        if z.poll() is None:
            z.kill()
        z.wait()
        if z.stdout is not None:
            z.stdout.close()
    dfd = os.open(dest, os.O_RDONLY)
    os.fsync(dfd)
    os.close(dfd)
    end = 0
    if stored:
        tli, segno = seg_of(stored[-1], seg_size)
        end = (segno + 1) * seg_size
    pos = replay()
    deadline = time.monotonic() + wait
    # done when replay reached the batch's end, or sits inside the last segment and stopped
    # moving: a record spanning into the next (unshipped) segment holds replay just short of
    # the end, so "reached the end" alone would wait the full ``wait`` on most batches
    prev = None
    while stored and time.monotonic() < deadline:
        # strictly inside: exactly the segment's start is a standby that has not picked the
        # file up yet (restore_command is polled every ~5 s)
        if pos is not None and (pos >= end or (pos > end - seg_size and pos == prev)):
            break
        prev = pos
        sleep(1)
        pos = replay()
    return {"ok": True, "stored": len(stored), "last": stored[-1] if stored else None,
            "replay_lsn": lsn_out(pos) if pos is not None else None}


def store_lz4(lz4: list[str]) -> Callable[[Path, Path], None]:
    """Stores a segment as ``<name>.lz4`` (what the standby's restore_command reads)."""
    def store(raw: Path, final: Path) -> None:
        tmp = final.with_name(final.name + ".lz4.tmp")
        try:
            _compress(raw, tmp)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        os.rename(tmp, final.with_name(final.name + ".lz4"))

    def _compress(raw: Path, tmp: Path) -> None:
        with open(raw, "rb") as src, open(tmp, "wb") as dst:
            r = subprocess.run([*lz4, "-q", "-c"], stdin=src, stdout=dst,
                               stderr=subprocess.PIPE)
            if r.returncode != 0:
                raise ShipError(f"{' '.join(lz4)} exited {r.returncode}: "
                                f"{r.stderr.decode(errors='replace').strip()[:200]}")
            dst.flush()
            os.fsync(dst.fileno())
    return store


def replay_reader(psql: list[str]) -> Callable[[], int | None]:
    def read() -> int | None:
        r = subprocess.run([*psql, "-XAtc", "select pg_last_wal_replay_lsn()"],
                           capture_output=True, text=True, timeout=30)
        got = r.stdout.strip()
        if r.returncode != 0 or not got:
            print(f"receive: replay position unreadable: {r.stderr.strip()[:200]}",
                  file=sys.stderr)
            return None
        return lsn_in(got)
    return read


def prune(dest: Path, ledger_name: str, replay: int | None, seg_size: int, keep: int) -> int:
    """Deletes stored segments the standby replayed, keeping the last ``keep``; only files
    this receiver stored (its ledger), never anything else in the folder."""
    ledger = dest / ledger_name
    names = ledger.read_text().split() if ledger.exists() else []
    if replay is None:
        return 0
    cut = replay // seg_size - keep
    gone, kept = 0, []
    for n in names:
        if seg_of(n, seg_size)[1] < cut:
            (dest / (n + ".lz4")).unlink(missing_ok=True)
            gone += 1
        else:
            kept.append(n)
    tmp = ledger.with_suffix(".tmp")
    tmp.write_text("\n".join(kept) + "\n")
    os.replace(tmp, ledger)
    return gone


# ---- the box side ------------------------------------------------------------------------

class Shipper:
    def __init__(self, a: argparse.Namespace):
        self.a = a
        self.state_dir = Path(a.state_dir) / a.spark
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.state_file = self.state_dir / "state.json"
        self.status_file = self.state_dir / "status.json"
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.wake = threading.Event()   # a switched segment ships at once, not next interval
        self.received = self.shipped = self.applied = 0
        self.totals = {"batches": 0, "raw_bytes": 0, "sent_bytes": 0, "switches": 0}
        # the egress meter charges this unit by ``sent_bytes`` (its ledger): a restart
        # starts the count again, told by ``started_at``
        self.started_at = time.time()
        self.last_error: str | None = None
        self.last_ship_at: float | None = None
        self.held = False

    # the remote end
    def remote(self, *args: str) -> list[str]:
        cmd = " ".join(shlex.quote(x) for x in args)
        if self.a.transport == "local":   # rehearsal: the "Spark" is this host
            return ["sh", "-c", f"cd && {cmd}"]
        return ["ssh", "-F", self.a.ssh_config, "-o", "BatchMode=yes", "-o", "Compression=no",
                "-o", "ConnectTimeout=30", "-o", "ServerAliveInterval=20", self.a.spark, cmd]

    def install_receiver(self) -> None:
        """Puts this very file on the Spark (so both ends run the same code) and checks it."""
        body = Path(__file__).read_bytes()
        digest = hashlib.sha256(body).hexdigest()
        path = self.a.remote_script
        r = subprocess.run(self.remote("sh", "-c", f'mkdir -p "$(dirname {path})" && '
                                       f"cat > {path}.tmp && mv {path}.tmp {path} && "
                                       f"sha256sum {path}"),
                           input=body, capture_output=True, timeout=120)
        if r.returncode != 0 or digest not in r.stdout.decode():
            raise ShipError(f"receiver install on {self.a.spark} failed: "
                            f"{r.stderr.decode()[:300]}")

    def ship_once(self, spool: Spool) -> None:
        names = spool.ready()[: self.a.batch_max]
        if not names:
            return
        out = self.state_dir / "batch.tar.zst"
        t0 = time.monotonic()
        # a backlog (a write burst) ships at --burst-level: zstd -19 runs ~3.4 MB/s per
        # thread, -9 ~100 MB/s for ~3% more bytes (12-05, real WAL); -19 there would let the
        # spool fall behind and the slot hold the box's WAL
        level = self.a.level if len(names) <= self.a.burst_segments else self.a.burst_level
        m = pack(out, [spool.path / n for n in names], level, self.a.threads)
        with open(out, "rb") as src:
            r = subprocess.run(self.remote("python3", "-I", self.a.remote_script, "receive",
                                           "--dir", self.a.remote_dir, "--wait",
                                           str(self.a.wait), *self.a.remote_args),
                               stdin=src, capture_output=True, timeout=self.a.ship_timeout)
        out.unlink()
        try:
            got = json.loads(r.stdout.decode().strip().splitlines()[-1])
        except (ValueError, IndexError):
            got = {}
        if r.returncode != 0 or not got.get("ok") or got.get("last") != names[-1]:
            raise ShipError(f"batch of {len(names)} ({names[0]}..{names[-1]}) not confirmed: "
                            f"exit {r.returncode} {r.stderr.decode().strip()[-300:]}")
        tli, segno = seg_of(names[-1], spool.seg_size)
        end = (segno + 1) * spool.seg_size
        with self.lock:
            self.shipped = end
            if got.get("replay_lsn"):
                self.applied = min(lsn_in(got["replay_lsn"]), end)
            self.totals["batches"] += 1
            self.totals["raw_bytes"] += m["raw_bytes"]
            self.totals["sent_bytes"] += m["packed_bytes"]
            self.last_ship_at = time.time()
            self.last_error = None
        self.save_state(tli)
        for n in names:
            (spool.path / n).unlink()
        log(f"shipped {len(names)} segment(s) {names[0]}..{names[-1]}: "
            f"{m['raw_bytes'] / 1e6:.0f} MB -> {m['packed_bytes'] / 1e6:.1f} MB "
            f"({m['packed_bytes'] / m['raw_bytes']:.3f}, zstd -{level}) in "
            f"{time.monotonic() - t0:.0f} s; "
            f"standby at {got.get('replay_lsn')}")

    def shipping_loop(self, spool: Spool) -> None:
        while not self.stop.is_set():
            try:
                while spool.ready() and not self.stop.is_set():
                    self.ship_once(spool)
            except (ShipError, OSError, subprocess.SubprocessError) as e:
                with self.lock:
                    self.last_error = f"{type(e).__name__}: {e}"
                log(f"ship failed (kept in the spool, retried): {e}")
            self.write_status(spool)
            self.wake.wait(self.a.interval)
            self.wake.clear()

    def switch_wal(self) -> str:
        """Closes the box's current segment. A plain session as this unit's login (peer; it
        needs pg_switch_wal, a superuser function by default), not the replication one."""
        conn = Replication(self.a.socket, self.a.switch_user, f"{self.a.application}_switch",
                           database=self.a.switch_db)
        try:
            return str(conn.query("SELECT pg_switch_wal()")[0][0])
        finally:
            conn.close()

    def save_state(self, tli: int) -> None:
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps({"shipped_lsn": lsn_out(self.shipped), "timeline": tli,
                                   "at": time.time()}))
        os.replace(tmp, self.state_file)

    def write_status(self, spool: Spool) -> None:
        with self.lock:
            s = {"spark": self.a.spark, "received_lsn": lsn_out(self.received),
                 "shipped_lsn": lsn_out(self.shipped), "replay_lsn": lsn_out(self.applied),
                 "spool_segments": len(spool.ready()), "held_by_spool_cap": self.held,
                 "last_ship_at": self.last_ship_at, "last_error": self.last_error,
                 "switch_after_s": self.a.switch_after,
                 "level": self.a.level, "burst_level": self.a.burst_level, "interval_s": self.a.interval, **self.totals,
                 "started_at": self.started_at, "at": time.time()}
        tmp = self.status_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(s, indent=1))
        os.replace(tmp, self.status_file)

    def run(self) -> int:
        a = self.a
        self.install_receiver()
        conn = Replication(a.socket, a.user, a.application)
        ident = conn.query("IDENTIFY_SYSTEM")[0]
        tli = int(ident[1])
        seg_size = parse_size(conn.query("SHOW wal_segment_size")[0][0])
        slot = conn.query(f"READ_REPLICATION_SLOT {a.slot}")
        if not slot or slot[0][0] != "physical" or not slot[0][1]:
            raise ShipError(f"slot {a.slot} is missing or not a reserved physical slot: {slot}")
        restart = lsn_in(slot[0][1])
        state = json.loads(self.state_file.read_text()) if self.state_file.exists() else {}
        if state and int(state["timeline"]) != tli:
            raise ShipError(f"the box is on timeline {tli}, the last batch on {state['timeline']}")
        shipped = lsn_in(state["shipped_lsn"]) if state else 0
        # the slot keeps WAL from its restart point; the Spark holds everything before
        # max(shipped, restart) (the slot's flush came from the Spark or from the stream)
        start = max(shipped, restart) // seg_size * seg_size
        self.received = self.shipped = self.applied = start
        spool = Spool(Path(a.spool or self.state_dir / "spool"), tli, seg_size)
        spool.reset()
        log(f"start: timeline {tli}, slot {a.slot} restart {lsn_out(restart)}, last shipped "
            f"{lsn_out(shipped)}, streaming from {lsn_out(start)} into {spool.path}")
        conn.start(a.slot, start, tli)
        shipper = threading.Thread(target=self.shipping_loop, args=(spool,), daemon=True)
        shipper.start()
        expect, last_status = start, 0.0
        partial_since: float | None = None   # when the unfinished segment got its first bytes
        last_switch: float | None = None
        switch_pending = False
        cap = a.spool_max_gb * 1024 ** 3
        conn.sock.settimeout(1.0)
        while True:
            held = spool.ready_bytes() >= cap
            if held != self.held:
                self.held = held
                log(("spool at its cap: not reading the stream (the slot holds the WAL)"
                     if held else "spool under its cap: reading again"))
            reply = False
            if not held:
                try:
                    kind, data = conn.read()
                except (socket.timeout, TimeoutError):
                    kind = None
                if kind == b"d" and data[:1] == b"w":
                    begin, _end, _t = struct.unpack("!QQq", data[1:25])
                    if begin != expect:
                        raise ShipError(f"WAL gap: expected {lsn_out(expect)}, got {lsn_out(begin)}")
                    chunk = data[25:]
                    done = spool.write(begin, chunk)
                    expect = begin + len(chunk)
                    if done:
                        partial_since = time.monotonic() if expect % seg_size else None
                        if switch_pending:
                            switch_pending = False
                            self.wake.set()
                    elif partial_since is None and expect % seg_size:
                        partial_since = time.monotonic()
                    with self.lock:
                        self.received = expect
                elif kind == b"d" and data[:1] == b"k":
                    reply = bool(data[17])
                elif kind == b"c":
                    raise ShipError("the box ended the stream (timeline switch?): refusing to follow")
                elif kind == b"E":
                    raise ShipError("stream: " + error_text(data))
                elif kind is not None:
                    raise ShipError(f"unexpected message {kind!r}")
            else:
                time.sleep(1)
            if should_switch(time.monotonic(), partial_since, last_switch, a.switch_after):
                last_switch = time.monotonic()
                try:
                    at = self.switch_wal()
                    switch_pending = True
                    with self.lock:
                        self.totals["switches"] += 1
                    log(f"segment open {last_switch - partial_since:.0f} s: switched at {at}")
                except (ShipError, OSError) as e:
                    with self.lock:
                        self.last_error = f"pg_switch_wal: {e}"
                    log(f"pg_switch_wal failed (the standby lags until the segment fills): {e}")
            if not shipper.is_alive():
                raise ShipError("the shipping thread stopped")
            now = time.monotonic()
            if reply or now - last_status >= STATUS_EVERY:
                with self.lock:
                    conn.status(self.received, self.shipped, self.applied)
                last_status = now


def parse_size(text: str) -> int:
    m = re.fullmatch(r"(\d+)\s*(kB|MB|GB)?", text.strip())
    if not m:
        raise ShipError(f"unreadable wal_segment_size {text!r}")
    return int(m.group(1)) * {None: 1, "kB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3}[m.group(2)]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("ship")
    s.add_argument("spark")
    s.add_argument("--socket", default=os.environ.get(
        "PLX_STANDBY_PRIMARY_SOCKET", "/var/run/postgresql/.s.PGSQL.5432"))
    s.add_argument("--user", default="plx_standby")
    s.add_argument("--slot", default=None, help="default plx_<spark>")
    s.add_argument("--application", default=None, help="default plx_<spark>")
    s.add_argument("--ssh-config", default=os.environ.get(
        "PLX_SPARK_SSH_CONFIG", "/data/plx-state/ts-petra/ssh_config"))
    s.add_argument("--state-dir", default="/data/plx-state/wal-ship")
    s.add_argument("--spool", default=None)
    s.add_argument("--interval", type=float, default=120)
    s.add_argument("--level", type=int, default=19)
    s.add_argument("--switch-after", type=float, default=180,
                   help="seconds WAL may sit in an unfinished segment before pg_switch_wal "
                        "(with --interval this bounds the standby's lag; 0: never)")
    s.add_argument("--switch-user", default=getpass.getuser())
    s.add_argument("--switch-db", default="postgres")
    s.add_argument("--burst-level", type=int, default=9)
    s.add_argument("--burst-segments", type=int, default=8,
                   help="a batch of more segments than this ships at --burst-level")
    s.add_argument("--threads", type=int, default=2)
    s.add_argument("--batch-max", type=int, default=64, help="segments per batch (more ship next)")
    s.add_argument("--wait", type=float, default=60)
    s.add_argument("--ship-timeout", type=float, default=1800)
    s.add_argument("--spool-max-gb", type=float, default=4)
    s.add_argument("--remote-script", default="plx-ai/bin/standby_wal_ship.py")
    s.add_argument("--remote-dir", default="plx-ai/walarch")
    s.add_argument("--transport", choices=("ssh", "local"), default="ssh",
                   help="local: run the receiver on this host (rehearsal only)")
    s.add_argument("--remote-arg", dest="remote_args", action="append", default=[],
                   help="extra argument for receive (repeat)")
    r = sub.add_parser("receive")
    r.add_argument("--dir", required=True)
    r.add_argument("--wait", type=float, default=60)
    r.add_argument("--seg-size", type=int, default=16 * 1024 ** 2)
    r.add_argument("--lz4", default=None, help="lz4 compressor command (default: ~/plx-ai/bin/lz4"
                   " when present, else zstd --format=lz4)")
    r.add_argument("--psql", default="psql -h {home}/plx-ai/standby-run -U plx_eval -d plx")
    r.add_argument("--keep", type=int, default=64, help="replayed segments kept in --dir")
    p = sub.add_parser("pack")
    p.add_argument("out")
    p.add_argument("segments", nargs="+")
    p.add_argument("--level", type=int, default=19)
    p.add_argument("--threads", type=int, default=2)
    st = sub.add_parser("status")
    st.add_argument("spark")
    st.add_argument("--state-dir", default="/data/plx-state/wal-ship")
    a = ap.parse_args(argv)
    if a.cmd == "ship":
        a.slot = a.slot or f"plx_{a.spark}"
        a.application = a.application or f"plx_{a.spark}"
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", a.spark) or not re.fullmatch(r"\w+", a.slot):
            ap.error("give a Spark host name and a plain slot name")
        try:
            return Shipper(a).run()
        except ShipError as e:
            log(f"stopped: {e}")
            return 3
    if a.cmd == "receive":
        home = os.path.expanduser("~")
        dest = Path(a.dir if a.dir.startswith("/") else os.path.join(home, a.dir))
        lz4 = shlex.split(a.lz4) if a.lz4 else (
            [f"{home}/plx-ai/bin/lz4"] if os.access(f"{home}/plx-ai/bin/lz4", os.X_OK)
            else ["zstd", "--format=lz4"])
        replay = replay_reader(shlex.split(a.psql.format(home=home)))
        ledger = ".plx-wal-ship-ledger"
        stored: list[str] = []

        def store(raw: Path, final: Path) -> None:
            store_lz4(lz4)(raw, final)
            stored.append(final.name)
        try:
            out = receive(sys.stdin.buffer, dest, a.seg_size, store, replay, a.wait)
        except ShipError as e:
            print(f"receive: {e}", file=sys.stderr)
            return 4
        finally:
            if stored:
                with open(dest / ledger, "a") as f:
                    f.write("\n".join(stored) + "\n")
        pos = lsn_in(out["replay_lsn"]) if out["replay_lsn"] else None
        out["pruned"] = prune(dest, ledger, pos, a.seg_size, a.keep)
        print(json.dumps(out), flush=True)
        return 0
    if a.cmd == "pack":
        m = pack(Path(a.out), [Path(x) for x in a.segments], a.level, a.threads)
        print(json.dumps({"segments": len(m["segments"]), "raw_bytes": m["raw_bytes"],
                          "packed_bytes": m["packed_bytes"]}))
        return 0
    if a.cmd == "status":
        print((Path(a.state_dir) / a.spark / "status.json").read_text())
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
