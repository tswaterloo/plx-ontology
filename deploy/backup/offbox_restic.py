#!/usr/bin/env python3
"""Off-box copy of the backups to a Spark, deduplicated (restic), so unchanged data is never
sent again (12-05: the whole-file copy, offbox_copy.py, re-sent ~31-66 GB a night, ~$3-6/day
of AWS egress at $0.09/GB).

    offbox_restic.py init-key       # the repository password (~/.config/plx/offbox-restic.pass)
    offbox_restic.py copy           # back up the newest healthy sets, prune, write status.json
    offbox_restic.py restore-test   # escrow + repository check + a sample restored and hashed

What is copied: exactly what offbox_copy.py copies (its ``_healthy_set`` and ``_capture``:
the newest healthy nightly Postgres set and every piece of the capture backup), each file's
sha256 checked against its manifest before it is backed up (a piece that does not match
fails the run, never a quiet copy of a damaged piece).

How: ``restic backup`` into ``sftp:<host>:<PLX_OFFBOX_RESTIC_DIR>`` over the tailnet ssh
config. restic cuts files into content-defined chunks and stores each chunk once, encrypted
(AES-256 + Poly1305) under a key opened by the password, which lives only on this box and
its escrow host (never on the data host: refused). The capture backup writes its zstd pieces
``--rsyncable`` so a piece that changed in a few places still shares its unchanged chunks.
Retention (``retain``): the newest PLX_OFFBOX_KEEP complete snapshots of the host, over ALL
its input paths, plus the snapshot the last green restore test checked (never forgotten, even
when newer copies outnumber the keep). Each night's set has dated file names, so restic's own
``forget --keep-last`` (grouped by host AND paths) saw one snapshot per group and kept every
night for good: 12 complete snapshots, 449 GB on sb4ec by 12-18, growing ~10 GB a night.
The snapshots to forget are named by ID; a listing that cannot be read forgets nothing.

Where (``PLX_OFFBOX_RESTIC_REPO``): unset (the default) = the sftp repository on the first of
PLX_OFFBOX_HOSTS (a Spark: every byte leaves AWS at $0.09/GB, ~10-30 GB a night). Set to an S3
repository in the box's OWN region (``s3:s3.<region>.amazonaws.com/<bucket>[/<path>]``, region
equal to ``PLX_OFFBOX_SAME_REGION``, which must be stated): EC2 to S3 in one region has no
data-transfer charge, only storage (~$0.023/GB-month). Anything else (another region, another
service, no stated region) refuses the run: the switch exists to make the copy free to send.
restic's encryption is the same either way (the password never goes to the bucket; it stays
on this box and its escrow hosts). Credentials come from the box's instance role (restic reads
the instance metadata), never from this file or the environment it logs. Steps to create the
bucket: docs/offbox-s3-steps.md.

``sent_bytes`` in the status is the repository's growth on the host (``du -sb`` there, before
and after). It is neither network traffic nor the amount of input processed.
status.json and restore-status.json keep
offbox_copy.py's fields (``status``, ``finished_at``, ``host``, ``problems``), read by
``operating.ops_alarms_backup``.
"""
from __future__ import annotations

import base64
import contextlib
import gzip
import shutil
import zlib
import datetime as dt
import fcntl
import hashlib
import json
import math
import os
import random
import re
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import offbox_copy as oc  # noqa: E402  (its sources, settings and state helpers)

Fail = oc.Fail


# Upload limit for ``restic backup`` (KiB/s), derived from the egress budget, not guessed.
# The owner's target is under $5/day of AWS data transfer for the whole box; the box's other
# traffic is normally ~$1-2/day (egress meter, /data/plx-state/egress/status.json), so this
# copy gets $5.00 - $1.50 = $3.50/day. At the meter's price (status.json price_usd_per_gb,
# $0.09/GB): $3.50 / 0.09 = 38.9 GB/day. A copy's cost is the GB it sends, whatever the rate;
# the rate only decides WHEN they arrive. Until 12-16 the day's budget was spread over the
# whole 24 h (439 KiB/s), so a night's ~10 GB took ~6.5 h (12-15: 10.2 GB added, 6 h 28 min)
# and a 15 GB night ran past 8 h, into the restore test, which then hit its 3 h limit. Now the
# day's budget may arrive within COPY_WINDOW_HOURS: 38.9 GB / 6 h = 1.8 MB/s = 1,759 KiB/s, so
# an ordinary night is sent in ~1.6 h and the heaviest measured (12-13, ~30 GB new) in ~4.7 h.
# A day sending more than the budget is the egress meter's day judgement (budget_gb_day 40 in
# deploy/spark/egress_budget.json: alarmed), never cut here. 12-10 unlimited: 8.6 GB/h (2.4
# MB/s) and a full disk on the Spark (a first seed; the Spark's disk is checked since).
EGRESS_TARGET_USD_DAY = 5.0
EGRESS_OTHER_USD_DAY = 1.5
EGRESS_STATUS = "/data/plx-state/egress/status.json"
PRICE_FALLBACK_USD_GB = 0.09          # the meter's own price (deploy/spark/egress_budget.json)
COPY_WINDOW_HOURS = 6.0               # the day's budget may arrive within this (above)
# A run copies ONE pinned set until it is complete. Until 12-13 a 20 h cap (32 GB at 439
# KiB/s) ended every run since 12-10 short of its set and the next run started over on a newer
# set: the blob shards were tarred in sorted order, so each day's new blobs landed mid-archive
# and ~57% of the 65 GB of shards was new to the repository each day (measured between the
# 12-08 and 12-09 snapshots: 45.4 GB new, 37.0 GB of it shards; capture_backup now appends new
# members, an 11-blob day then re-sends 0.26% of a shard instead of 21%). A set that meets a
# big day now simply runs on (the daily timer does not start a second run). The only stops:
# no restic progress for STALL_SECONDS (a hung transfer), or the backstop below, 4 days (a set
# that old is worth replacing by a newer one; what was uploaded is kept).
DEFAULT_MAX_SECONDS = 4 * 86400       # under the unit's TimeoutStartSec=100h
STALL_SECONDS = 2 * 3600              # restic reports input progress every minute
PROGRESS_EVERY = 600.0                # seconds between progress lines


def default_limit_kib(price: float) -> int:
    gb_day = (EGRESS_TARGET_USD_DAY - EGRESS_OTHER_USD_DAY) / price
    return int(gb_day * 1e9 / (COPY_WINDOW_HOURS * 3600) / 1024)


def egress_price(path: str) -> float:
    try:
        price = float(json.loads(Path(path).read_text())["price_usd_per_gb"])
        if price > 0:
            return price
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return PRICE_FALLBACK_USD_GB


class Settings(oc.Settings):
    def __init__(self) -> None:
        super().__init__()
        try:
            self.max_seconds = float(oc._env("PLX_OFFBOX_MAX_SECONDS", str(DEFAULT_MAX_SECONDS)))
            self.stall_seconds = float(oc._env("PLX_OFFBOX_STALL_SECONDS", str(STALL_SECONDS)))
        except ValueError:
            raise Fail("time_limit_invalid") from None
        if not (math.isfinite(self.max_seconds) and math.isfinite(self.stall_seconds)
                and self.stall_seconds > 0):
            raise Fail("time_limit_invalid")
        raw = oc._env("PLX_OFFBOX_LIMIT_KIB", "")
        try:
            # 0 is an explicit "no limit" (a deliberate one-off), never the default
            self.limit_kib = int(raw) if raw else default_limit_kib(
                egress_price(oc._env("PLX_OFFBOX_EGRESS_STATUS", EGRESS_STATUS)))
        except ValueError:
            raise Fail("limit_kib_invalid") from None
        if self.limit_kib < 0 or self.max_seconds <= 0:
            raise Fail("limit_kib_invalid")
        home = Path.home()
        self.restic = oc._env("PLX_OFFBOX_RESTIC_BIN", "restic")
        self.repo_dir = oc._env("PLX_OFFBOX_RESTIC_DIR", "plx-restic")
        if not re.fullmatch(r"[A-Za-z0-9._-]+", self.repo_dir) or self.repo_dir in (".", ".."):
            raise Fail("restic_dir_invalid")
        self.password = Path(oc._env("PLX_OFFBOX_RESTIC_PASS", str(home / ".config/plx/offbox-restic.pass")))
        self.escrow_password = oc._env("PLX_OFFBOX_RESTIC_ESCROW_PATH", ".config/plx/offbox-restic.pass")
        if not re.fullmatch(r"[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*", self.escrow_password):
            raise Fail("escrow_path_invalid")
        self.sample = max(1, int(oc._env("PLX_OFFBOX_RESTIC_SAMPLE", "6")))
        self.repo_url, self.s3_region = s3_target(oc._env("PLX_OFFBOX_RESTIC_REPO", ""),
                                                  oc._env("PLX_OFFBOX_SAME_REGION", ""))

    @property
    def target(self) -> str:
        """Where the copy goes: the S3 repository when one is set, else the first host."""
        return self.repo_url or self.hosts[0]


S3_URL = re.compile(r"s3:s3\.([a-z0-9-]+)\.amazonaws\.com/([a-z0-9][a-z0-9.-]{1,61}[a-z0-9])"
                    r"(/[A-Za-z0-9._-]+)*")


def s3_target(url: str, region: str) -> tuple[str, str]:
    """``(url, region)`` of the S3 repository, or ``("", "")`` for the Spark host (unset).
    Refuses an S3 URL it cannot prove is in the box's own region (a cross-region copy is
    charged per GB) and any other repository kind."""
    if not url:
        return "", ""
    m = S3_URL.fullmatch(url)
    if not m:
        raise Fail("restic_repo_invalid (s3:s3.<region>.amazonaws.com/<bucket>[/<path>])")
    if not region:
        raise Fail("s3_region_unstated (PLX_OFFBOX_SAME_REGION: the box's own region)")
    if m.group(1) != region:
        raise Fail(f"s3_region_not_the_box_region:{m.group(1)}!={region}")
    return url, region


def load_password(path: Path) -> bytes:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise Fail("restic_password_missing (run: offbox_restic.py init-key)") from None
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise Fail("restic_password_unsafe (must be our regular file, mode 0600)")
    pw = path.read_bytes().strip()
    if len(pw) < 43:
        raise Fail("restic_password_short")
    return pw


def init_key(path: Path) -> str:
    if path.exists():
        load_password(path)
        return "kept"
    oc.private_dir(path.parent)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(base64.b64encode(os.urandom(32)) + b"\n")
    return "created"


class Repo:
    """restic on one host's repository folder over the tailnet ssh config, or (``host`` an
    ``s3:`` URL, Settings.target) on an S3 repository in the box's region."""

    def __init__(self, cfg: Settings, host: str):
        self.cfg, self.host = cfg, host
        self.s3 = host.startswith("s3:")
        if self.s3:
            # only the configured, region-checked URL (a state.json naming another is refused)
            if host != cfg.repo_url:
                raise Fail("restic_repo_not_configured:" + host)
            self.url = host
        else:
            self.url = f"sftp:{host}:{cfg.repo_dir}"
            self.sftp = f"ssh -F {shlex.quote(cfg.ssh_config)} -o BatchMode=yes {host} -s sftp"

    @property
    def opts(self) -> list[str]:
        """restic's options for this repository kind."""
        if getattr(self, "s3", False):
            return ["-o", f"s3.region={self.cfg.s3_region}"]
        return ["-o", f"sftp.command={self.sftp}"]

    def ssh(self, script: str, stdin: bytes | None = None, timeout: float = 300) -> str:
        got = subprocess.run([self.cfg.ssh, "-F", self.cfg.ssh_config, "-o", "BatchMode=yes",
                              self.host, script], input=stdin, capture_output=True, timeout=timeout)
        if got.returncode != 0:
            raise Fail(f"ssh_failed:{self.host}:{got.returncode}:{got.stderr.decode(errors='replace')[-200:]}")
        return got.stdout.decode()

    def restic(self, *args: str, timeout: float | None = 6 * 3600, stdin: bytes | None = None
               ) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "TZ", "USER")}
        env["RESTIC_PASSWORD_FILE"] = str(self.cfg.password)
        env["RESTIC_CACHE_DIR"] = str(self.cfg.state / "restic-cache")
        return subprocess.run([self.cfg.restic, "-r", self.url, *self.opts,
                               "--quiet", *args],
                              input=stdin, capture_output=True, timeout=timeout, env=env)

    def backup(self, args: list[str], timeout: float, log=print, *, cwd: Path | None = None,
               stall: float | None = None, on_progress=None
               ) -> tuple[int, dict[str, Any], str, str | None, dict[str, int]]:
        """``restic backup`` streamed: (returncode, summary, stderr tail, stopped, counts).
        ``stopped`` is None, "time_limit" or "stalled" (no new input progress for ``stall``
        seconds). A stop interrupts restic with SIGINT: restic 0.16 removes its repository
        lock on SIGINT but dies holding it on SIGTERM (measured 12-13; that stale lock failed
        the restore test that started seconds later). What was uploaded stays and the next run
        reuses it. A progress line is logged, and ``on_progress(counts)`` called, every
        PROGRESS_EVERY seconds."""
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "TZ", "USER")}
        env["RESTIC_PASSWORD_FILE"] = str(self.cfg.password)
        env["RESTIC_CACHE_DIR"] = str(self.cfg.state / "restic-cache")
        # stdout is a pipe. Request status frames explicitly on noninteractive runs.
        env["RESTIC_PROGRESS_FPS"] = str(1 / 60)
        errf = tempfile.TemporaryFile()
        proc = subprocess.Popen([self.cfg.restic, "-r", self.url, *self.opts,
                                 *args], stdout=subprocess.PIPE, stderr=errf, env=env, cwd=cwd)
        stopped: str | None = None
        summary, last_log = {}, None
        counts: dict[str, int] = {}
        started = time.monotonic()
        moved = [started, None]   # when bytes_done last grew, and its value then
        done = threading.Event()

        def interrupt(why: str) -> None:
            nonlocal stopped
            if stopped is None and proc.poll() is None:
                stopped = why
                proc.send_signal(signal.SIGINT)

        def watch() -> None:
            tick = max(0.05, min(60.0, min(timeout, stall or timeout) / 10))
            while not done.wait(tick):
                now = time.monotonic()
                if now - started >= timeout:
                    interrupt("time_limit")
                elif stall is not None and now - moved[0] >= stall:
                    interrupt("stalled")
        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
        try:
            for raw in proc.stdout:
                try:
                    rec = json.loads(raw)
                except ValueError:
                    continue
                kind = rec.get("message_type")
                if kind == "summary":
                    summary = rec
                elif kind == "status":
                    # Store counts only. Other status fields can include source paths.
                    for key in ("bytes_done", "files_done", "total_bytes", "total_files"):
                        if type(rec.get(key)) is int:
                            counts[key] = rec[key]
                    now = time.monotonic()
                    if counts.get("bytes_done") != moved[1]:
                        moved[:] = [now, counts.get("bytes_done")]
                    if last_log is None or now - last_log >= PROGRESS_EVERY:
                        last_log = now
                        log("offbox_restic: this run " + progress_text(counts))
                        if on_progress is not None:
                            on_progress(dict(counts))
            code = _wait_or_kill(proc, 120)
        finally:
            done.set()
            if proc.poll() is None:
                # stopped from outside (the unit's stop: SIGTERM -> SystemExit here): let
                # restic remove its lock first, and only then force it
                proc.send_signal(signal.SIGINT)
                _wait_or_kill(proc, 60)
            proc.stdout.close()
        with errf:
            errf.seek(0)
            tail = errf.read()[-300:].decode(errors="replace")
        return code, summary, tail, stopped, counts

    def size(self) -> int:
        if self.s3:
            # no shell on a bucket: restic's own count of the stored data its snapshots use
            got = self.restic("stats", "--mode", "raw-data", "--json", timeout=3600)
            try:
                return int(json.loads(got.stdout)["total_size"])
            except (ValueError, KeyError, TypeError):
                raise Fail(f"restic_stats_failed:{got.returncode}:"
                           f"{got.stderr.decode(errors='replace')[-200:]}") from None
        out = self.ssh(f"du -sb {shlex.quote(self.cfg.repo_dir)} 2>/dev/null | cut -f1 || echo 0")
        return int((out.strip() or "0").split()[0])

    def refuse_password_here(self) -> None:
        """The data host never holds the password (ciphertext and key on one machine). An S3
        repository has no home to look in: this box writes only restic's encrypted files
        there, and the password goes only to the escrow hosts."""
        if self.s3:
            return
        p = f'"$HOME/{self.cfg.escrow_password}"'
        if "HELD" in self.ssh(f"if [ -e {p} ] || [ -L {p} ]; then echo HELD; fi; echo CLEAR"):
            raise Fail(f"restic_password_on_data_host:{self.host}")


def _wait_or_kill(proc: subprocess.Popen, seconds: float) -> int:
    try:
        return proc.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        proc.kill()   # restic did not finish its interrupt in time: its lock may stay (stale)
        return proc.wait()


@contextlib.contextmanager
def maintenance(cfg: Settings):
    """The box's one lock around what rewrites or deletes repository files: the copy's
    publish (tag) and forget/prune, and the whole restore test (its ``check`` runs without
    restic's exclusive lock so it can run beside a long copy's upload, which only adds
    files; it must never run beside a prune). Only this box holds the password, so only
    this box can prune."""
    fd = os.open(oc.private_dir(cfg.state) / "maintenance.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def escrow(cfg: Settings, pw: bytes) -> list[str]:
    """Each escrow host holds the same password (written there once, 0600, when missing)."""
    want = hashlib.sha256(pw).hexdigest()
    problems = []
    for host in cfg.escrow_hosts:
        r = Repo(cfg, host)
        p = f'"$HOME/{cfg.escrow_password}"'
        have = r.ssh(f"[ -f {p} ] && sha256sum < {p} | cut -c1-64 || echo MISSING").strip()
        if have == "MISSING":
            r.ssh(f"umask 077; mkdir -p \"$(dirname {p})\"; cat > {p}.tmp && mv {p}.tmp {p}",
                  stdin=pw + b"\n")
            have = r.ssh(f"sha256sum < {p} | cut -c1-64").strip()
        if have != hashlib.sha256(pw + b"\n").hexdigest() and have != want:
            problems.append(f"escrow_password_differs:{host}")
    return problems


def _sources(cfg: Settings) -> tuple[str | None, dict[str, Any], list[dict[str, Any]], list[str]]:
    stamp, pg, p1 = oc._healthy_set(cfg.backup_dir)
    meta, cap, p2 = oc._capture(cfg.capture_dir)
    return stamp, meta, pg + cap, p1 + p2


def progress_text(counts: dict[str, int]) -> str:
    """Restic counts input, including deduplicated data. There is no upload ETA."""
    parts = []
    for unit in ("bytes", "files"):
        done = counts.get(f"{unit}_done")
        total = counts.get(f"total_{unit}")
        if done is not None:
            of = f" of {total:,}" if total is not None and total >= done else ""
            parts.append(f"{done:,}{of} {unit}")
    return ", ".join(parts) + " processed" if parts else "no progress counts reported"


def _capture_finished(root: Path, pinned: Path) -> bool:
    """A progress manifest can inherit 'complete' and the previous completion time."""
    try:
        marker = root / "last-run.json"
        # The writer atomically replaces this file. Bind the status and its timestamp
        # to one inode, including when a failed run is publishing its marker.
        with marker.open("rb") as handle:
            stamp = os.fstat(handle.fileno())
            last = json.load(handle)
        manifest = json.loads(pinned.read_bytes())
        done = dt.datetime.fromisoformat(manifest["completed_at"])
        finished = dt.datetime.fromisoformat(last["finished_at"])
        return (type(last["code"]) is int and last["code"] == 0
                and not any(last.get(k) for k in ("skipped", "refused", "error"))
                and manifest["complete"] is True and done.tzinfo is not None and done <= finished
                and pinned.stat().st_mtime_ns <= stamp.st_mtime_ns
                and os.path.samestat(stamp, marker.lstat())
                and pinned.samefile(root / "manifest.json"))
    except (OSError, KeyError, ValueError, TypeError, AttributeError):
        return False


def _fingerprint(path: Path) -> tuple[int, ...]:
    # Replacing the original changes the pinned inode's link count and ctime, not its data.
    st = path.lstat()
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_mode


def _listing_matches(path: Path, expected: str) -> bool:
    try:
        with gzip.open(path, "rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest() == expected
    except (OSError, EOFError, zlib.error):
        return False


def _pin(cfg: Settings, items: list[dict[str, Any]], root: Path,
         problems: list[str]) -> dict[Path, tuple[int, ...]]:
    """Pin atomic-rename outputs before hashing. Only link within the private backup volume."""
    held: dict[Path, tuple[int, ...]] = {}
    for it in items:
        src = Path(it["path"])
        base = cfg.backup_dir if it.get("group") == "pg" else cfg.capture_dir
        if (not src.is_absolute() or ".." in src.parts or not src.is_relative_to(base)
                or any(c in str(src) for c in "\r\n")
                or src.parent.resolve() != base.resolve() / src.relative_to(base).parent):
            raise Fail("backup_source_path_invalid")
        relative = src.relative_to("/")
        dest = root / relative
        if not dest.exists():
            dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                os.link(src, dest, follow_symlinks=False)
            except FileNotFoundError:
                problems.append(f"missing:{it['rel']}")
                continue
            st = dest.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                raise Fail("backup_source_unsafe")
        held[relative] = _fingerprint(dest)
    # Leave room for a complete replacement generation, plus the capture writer's floor.
    floor = int(float(oc._env("PLX_CAPTURE_BACKUP_MIN_FREE_GB", "10")) * 1e9)
    if shutil.disk_usage(root).free < sum(v[2] for v in held.values()) + floor:
        raise Fail("backup_rotation_space_low")
    manifest = (cfg.capture_dir / "manifest.json").relative_to("/")
    if manifest in held and not _capture_finished(cfg.capture_dir, root / manifest):
        problems.append("capture_generation_unfinished")
    # Check every manifest claim, even if two entries point to the same daily file.
    for it in items:
        relative = Path(it["path"]).relative_to("/")
        if relative not in held:
            continue
        path = root / relative
        if ((it.get("sha256") and oc._sha256(path) != it["sha256"])
                or ("listing" in it and not _listing_matches(path, it["listing"]))
                or ("bytes" in it and held[relative][2] != it["bytes"])):
            problems.append(f"digest_mismatch:{it['rel']}")
            del held[relative]
    return held


def _publish(repo: Repo, snapshot: str) -> str:
    """Restic may create a partial snapshot on exit 3. Only promote our successful upload."""
    if not re.fullmatch(r"[a-f0-9]{64}", snapshot):
        raise Fail("invalid_pending_snapshot")
    if repo.restic("tag", "--remove", "pending", "--add", "complete", snapshot).returncode:
        raise Fail("snapshot_promotion_failed")
    # Changing tags creates a new ID. Resolve the exact original, never 'latest'.
    got = repo.restic("snapshots", "--json", "--host", "plx-box", "--tag", "complete")
    try:
        ids = [s["id"] for s in json.loads(got.stdout) if s.get("original") == snapshot
               and "complete" in s["tags"] and "pending" not in s["tags"]]
        if got.returncode == 0 and len(ids) == 1 and re.fullmatch(r"[a-f0-9]{64}", ids[0]):
            return ids[0]
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
    raise Fail("promoted_snapshot_unconfirmed")


@contextlib.contextmanager
def _input_tree(cfg: Settings):
    # The run.lock covers this stable path. A random directory would split restic retention
    # groups by absolute source path. Do not silently reuse or remove a crashed run's tree.
    root = cfg.capture_dir.resolve().parent / ".offbox-restic-input"
    try:
        root.mkdir(mode=0o700)
    except FileExistsError:
        raise Fail("backup_input_tree_already_exists") from None
    try:
        yield root
    finally:
        shutil.rmtree(root)


def copy(cfg: Settings) -> tuple[int, dict[str, Any]]:
    started = time.monotonic()
    pw = load_password(cfg.password)
    oc.private_dir(cfg.state)
    host = cfg.target
    repo = Repo(cfg, host)
    repo.refuse_password_here()
    problems = escrow(cfg, pw)
    stamp, meta, items, src_problems = _sources(cfg)
    problems += src_problems
    if repo.restic("cat", "config", timeout=600).returncode != 0:
        init = repo.restic("init", timeout=600)
        if init.returncode != 0:
            raise Fail(f"restic_init_failed:{init.stderr.decode(errors='replace')[-300:]}")
    before = repo.size()
    run_started = oc._now().isoformat()
    source_bytes = None

    def heartbeat(counts: dict[str, int], phase: str = "running") -> None:
        # what the running copy is doing, for the alarm (status.json keeps the last result);
        # "finishing": uploaded, now publishing and pruning (may wait on a restore test)
        _write_progress(cfg, {"status": phase, "pg_set": stamp, "started_at": run_started,
                              "source_bytes": source_bytes, "files": len(paths),
                              "bytes_processed": counts.get("bytes_done"),
                              "files_processed": counts.get("files_done"),
                              "limit_kib": cfg.limit_kib, "updated_at": oc._now().isoformat()})
    try:
        with _input_tree(cfg) as root:
            paths = _pin(cfg, items, root, problems)
            if not paths:
                raise Fail("no_valid_backup_inputs")
            source_bytes = sum(v[2] for v in paths.values())
            print(f"offbox_restic: this run {len(paths):,} input files, {source_bytes:,} bytes, "
                  f"upload limit {cfg.limit_kib or 'none'} KiB/s", file=sys.stderr, flush=True)
            heartbeat({})
            with tempfile.NamedTemporaryFile("w", dir=cfg.state) as fh:
                fh.writelines(str(p) + "\n" for p in paths)
                fh.flush()
                code_b, summary, err_b, stopped, counts = repo.backup(
                    ["backup", "--json", "--limit-upload", str(cfg.limit_kib),
                     "--files-from-verbatim", str(Path(fh.name).absolute()),
                     "--host", "plx-box", "--tag", f"pg-{stamp or 'none'}",
                     "--tag", "incomplete" if problems else "pending"],
                    timeout=cfg.max_seconds, stall=cfg.stall_seconds, on_progress=heartbeat,
                    cwd=root, log=lambda m: print(m, file=sys.stderr, flush=True))
            if stopped is True:   # an older caller's plain flag
                stopped = "time_limit"
            if any(_fingerprint(root / p) != before_read for p, before_read in paths.items()):
                problems.append("backup_inputs_changed_in_place")
            if summary.get("snapshot_id") and (summary.get("total_files_processed") != len(paths)
                                               or summary.get("total_bytes_processed") != source_bytes):
                problems.append("snapshot_input_count_mismatch")
            if not problems and not stopped and code_b == 0 and summary.get("snapshot_id"):
                heartbeat(counts, "finishing")
                with maintenance(cfg):
                    summary["snapshot_id"] = _publish(repo, summary["snapshot_id"])
                _write_held(cfg, {"pg_set": stamp, "snapshot": summary["snapshot_id"],
                                  "capture_completed_at": (meta or {}).get("completed_at"),
                                  "copy_started_at": run_started,
                                  "completed_at": oc._now().isoformat()})
            elif stopped and summary.get("snapshot_id"):
                problems.append("snapshot_timeout")
    except OSError as exc:
        raise Fail(f"backup_inputs_or_transfer_failed:{exc.errno}") from None
    after = repo.size()
    seeding = False
    if stopped == "stalled":
        problems.append(f"stalled:no_input_progress_for_{cfg.stall_seconds / 3600:g}h:"
                        f"{progress_text(counts)}")
    elif stopped and not summary.get("snapshot_id"):
        # the backstop ended the run mid-set: what uploaded stays, the next run resumes.
        # Recorded as 'seeding' only while it makes progress; none is a failure.
        if after > before:
            seeding = True
        else:
            problems.append("seed_no_progress:time_limit_without_growth")
    elif code_b != 0 or not summary.get("snapshot_id"):
        problems.append(f"restic_backup_failed:{code_b}:{err_b}")
    if seeding:
        print(f"offbox_restic: seeding paused at the time limit, {progress_text(counts)}, "
              f"repository grew by {after - before:,} bytes this run, the next run resumes",
              file=sys.stderr, flush=True)
    if not problems and not seeding:   # only after a complete snapshot, and only complete ones are counted
        with maintenance(cfg):
            # A run that died holding the exclusive prune lock left it forever: every later
            # prune failed on it for 3 days (12-07 13:32 to 12-10). ``unlock`` removes only
            # stale locks (a dead process on this host, or one not refreshed for 30 min); a
            # live run's lock stays and its prune failure is said below.
            unlocked = repo.restic("unlock")
            if unlocked.returncode != 0:
                problems.append(f"restic_unlock_failed:{unlocked.returncode}:"
                                f"{unlocked.stderr.decode(errors='replace')[-300:]}")
            problems.extend(retain(repo, cfg))
    out = {"format": "restic", "host": host, "pg_set": stamp, "capture": meta,
           "files": len(items), "files_selected": len(paths),
           "files_copied": summary.get("total_files_processed") if summary.get("snapshot_id") else None,
           "snapshot": summary.get("snapshot_id"), "data_added": summary.get("data_added"),
           "sent_bytes": max(0, after - before), "repo_bytes": repo.size(),
           "seconds": round(time.monotonic() - started), "problems": problems,
           "status": "failed" if problems else ("seeding" if seeding else "green"),
           "limit_kib": cfg.limit_kib, "source_bytes": source_bytes,
           "bytes_processed": summary.get("total_bytes_processed", counts.get("bytes_done")),
           "files_processed": summary.get("total_files_processed", counts.get("files_done")),
           "uploaded_bytes": None, "estimated_remaining_hours": None,
           "started_at": run_started, "stopped": stopped,
           "finished_at": oc._now().isoformat()}
    oc._write_json(cfg.state / "status.json", out)
    oc._write_json(cfg.state / "state.json", {"host": host, "format": "restic"})
    return (0 if out["status"] in ("green", "seeding") else 1), out


def _tested_snapshot(cfg: Settings) -> str | None:
    """The snapshot the last green restore test read back (``restore-status.json``)."""
    try:
        rec = json.loads((cfg.state / "restore-status.json").read_text())
    except (OSError, ValueError):
        return None
    sid = rec.get("snapshot_id") if isinstance(rec, dict) and rec.get("status") == "green" else None
    return sid if isinstance(sid, str) and re.fullmatch(r"[a-f0-9]{64}", sid) else None


def forget_plan(snaps: Any, keep: int, tested: str | None) -> list[str]:
    """IDs of the complete snapshots to forget: all but the newest ``keep`` of the host (any
    input paths) and the restore-tested one. Pure. Raises ValueError on a listing it cannot
    read in full (a missing time or ID, a naive time), so nothing is forgotten on a guess."""
    if not isinstance(snaps, list):
        raise ValueError("snapshot listing is not a list")
    dated = []
    for s in snaps:
        sid, when = (s or {}).get("id"), (s or {}).get("time")
        if not (isinstance(sid, str) and re.fullmatch(r"[a-f0-9]{64}", sid)
                and isinstance(when, str)):
            raise ValueError(f"unreadable snapshot {str(s)[:120]}")
        t = dt.datetime.fromisoformat(when.replace("Z", "+00:00"))
        if t.tzinfo is None:
            raise ValueError(f"snapshot {sid[:8]} has no time zone")
        if "complete" not in (s.get("tags") or []) or s.get("hostname") != "plx-box":
            continue   # only the host's complete snapshots count (and only they are forgotten)
        dated.append((t, sid))
    dated.sort(reverse=True)
    kept = {sid for _, sid in dated[:max(1, keep)]} | ({tested} if tested else set())
    return [sid for _, sid in dated if sid not in kept]


def retain(repo: "Repo", cfg: Settings) -> list[str]:
    """Forget the complete snapshots :func:`forget_plan` names and prune the repository.
    Returns the problems (restic's own words); an unreadable listing forgets nothing."""
    got = repo.restic("snapshots", "--json", "--host", "plx-box", "--tag", "complete")
    try:
        if got.returncode != 0:
            raise ValueError(f"exit {got.returncode}: {got.stderr.decode(errors='replace')[-200:]}")
        gone = forget_plan(json.loads(got.stdout), cfg.keep, _tested_snapshot(cfg))
    except ValueError as exc:
        return [f"restic_retention_unread:{str(exc)[:200]}"]
    if not gone:
        return []
    pruned = repo.restic("forget", "--prune", "--max-unused", "unlimited", *gone)
    if pruned.returncode != 0:   # restic's own words: the cause, not only its code
        return [f"restic_prune_failed:{pruned.returncode}:"
                f"{pruned.stderr.decode(errors='replace')[-300:]}"]
    print(f"offbox_restic: forgot {len(gone)} snapshot(s) beyond the newest {cfg.keep}: "
          + " ".join(g[:8] for g in gone), file=sys.stderr, flush=True)
    return []


def _write_progress(cfg: Settings, rec: dict[str, Any]) -> None:
    try:
        oc._write_json(cfg.state / "progress.json", rec)
    except OSError as exc:   # the copy goes on; the alarm says the progress is not current
        print(f"offbox_restic: progress not recorded: {exc}", file=sys.stderr, flush=True)


def _write_held(cfg: Settings, rec: dict[str, Any]) -> None:
    """The newest set published complete off-box: what the alarm says the Spark holds."""
    oc._write_json(cfg.state / "held.json", rec)


def _newest_complete(repo: "Repo") -> tuple[str | None, str | None]:
    """Pin both restore reads to the exact complete snapshot sampled for this run."""
    got = repo.restic("snapshots", "--json", "--host", "plx-box", "--tag", "complete")
    try:
        snaps = json.loads(got.stdout) if got.returncode == 0 else []
        if not isinstance(snaps, list) or not snaps:
            return None, None
        times = [dt.datetime.fromisoformat(s["time"]) for s in snaps]
        if any(t.tzinfo is None for t in times):
            return None, None
        # A tied time, bad ID or conflicting state must not silently select an older copy.
        latest = max(times)
        if times.count(latest) != 1:
            return None, None
        newest = snaps[times.index(latest)]
        sid, tags = newest["id"], newest["tags"]
        if (newest["hostname"] != "plx-box" or not re.fullmatch("[a-f0-9]{64}", sid)
                or not isinstance(tags, list) or not all(isinstance(t, str) for t in tags)
                or tags.count("complete") != 1 or {"incomplete", "pending"}.intersection(tags)):
            return None, None
        stamp, = [t[3:] for t in tags if t.startswith("pg-")]
        if not re.fullmatch("[0-9]{8}T[0-9]{6}Z", stamp):
            return None, None
        dt.datetime.strptime(stamp, "%Y%m%dT%H%M%SZ")
        return stamp, sid
    except (ValueError, KeyError, TypeError, OverflowError):
        return None, None


def _literal(path: str) -> bool:
    """Restic interprets --include as a pattern. Only canonical literal paths here."""
    return (path.startswith("/") and not path.startswith("//") and path == str(Path(path))
            and ".." not in Path(path).parts and not any(c in path for c in "*?[]{}\\\r\n\x00"))


def _restored_file(root: Path, path: str) -> Path | None:
    """No symlink, including in intermediate directories, in a restored sample."""
    here = root
    try:
        for part in Path(path).parts[1:]:
            here /= part
            if stat.S_ISLNK(here.lstat().st_mode):
                return None
        return here if stat.S_ISREG(here.lstat().st_mode) else None
    except OSError:
        return None


def _sample_fits(directory: Path, lengths: list[int]) -> bool:
    """The sample is restored locally. The remote upload floor belongs to another disk.

    This standalone script runs without the release. Mirror operating.disk_floor's
    mount defaults and overrides, and refuse an unreadable limit or measurement.
    """
    try:
        mount = directory.resolve(strict=True)
        while mount.parent != mount and not os.path.ismount(mount):
            mount = mount.parent
        name = str(mount).strip("/").replace("/", "_").upper() or "ROOT"
        floor = float(oc._env(f"PLX_DISK_FLOOR_GB_{name}", "60" if str(mount) == "/data" else "10"))
        if not math.isfinite(floor) or floor < 0:
            return False
        block = os.statvfs(directory).f_frsize
        if block <= 0:
            return False
        need = sum((size + block - 1) // block * block for size in lengths)
        return shutil.disk_usage(directory).free >= need + math.ceil(floor * 1024**3)
    except (OSError, ValueError, OverflowError, RuntimeError):
        return False


def _held_digests(repo: "Repo", snap: str, cfg: Settings, held: str
                  ) -> tuple[dict[str, tuple[str, int]], str | None]:
    """The (sha256, bytes) claims in the exact snapshot's two manifests."""
    pg_dir = cfg.backup_dir
    cap = cfg.capture_dir / "manifest.json"
    if not re.fullmatch(r"\d{8}T\d{6}Z", held):
        return {}, "held_manifest_unknown"
    pg_manifest = pg_dir / f"manifest-{held}.json"
    if not all(_literal(str(p)) for p in (pg_manifest, cap)):
        return {}, "held_manifest_path_invalid"
    with tempfile.TemporaryDirectory(prefix="plx-offbox-held-") as tmp:
        args = ["restore", snap, "--target", tmp, "--include", str(pg_manifest), "--include", str(cap)]
        got = repo.restic(*args)
        if got.returncode != 0:
            return {}, f"held_manifest_restore_failed:{got.stderr.decode(errors='replace')[-200:]}"
        root = Path(tmp)
        pg_file = _restored_file(root, str(pg_manifest))
        cap_file = _restored_file(root, str(cap))
        if pg_file is None or cap_file is None:
            return {}, "held_manifest_unreadable"
        try:
            manifest = json.loads(pg_file.read_bytes())
            raw = cap_file.read_bytes()
            capture = json.loads(raw)
        except (OSError, ValueError, RecursionError):
            return {}, "held_manifest_unreadable"
        if not oc._pg_complete(manifest):
            return {}, "held_pg_set_partial"
        if not oc.pg_artifacts_valid(manifest, held):
            return {}, "held_pg_digests_missing"
        want = {str(pg_dir / name): (info["sha256"], info["bytes"])
                for name, info in manifest["files"].items()}
        if str(cap) in want or str(pg_manifest) in want or not all(map(_literal, want)):
            return {}, "held_manifest_path_invalid"
        # The historical unversioned capture receipt may have no pieces field.
        # Never let a declared piece disappear from the random sample population.
        if (not isinstance(capture, dict) or capture.get("complete") is not True
                or capture.get("skipped")):
            return {}, "held_capture_backup_incomplete"
        pieces = capture.get("pieces", {})
        if not isinstance(pieces, dict) or ("format" in capture and (
                capture["format"] != "plx-capture-backup/v1" or not pieces)):
            return {}, "held_capture_pieces_invalid"
        want[str(cap)] = hashlib.sha256(raw).hexdigest(), len(raw)
        for key, info in pieces.items():
            path = f"{cfg.capture_dir}/{key}"
            if (not _literal(path) or path in want or path == str(pg_manifest)
                    or (key != "files.tar.zst" and not re.fullmatch(r"(?:db|blobs)/[^/]+\.zst", key))):
                return {}, "held_manifest_path_invalid"
            if (not isinstance(info, dict) or type(info.get("bytes")) is not int
                    or info["bytes"] <= 0 or not isinstance(info.get("sha256"), str)
                    or not re.fullmatch("[0-9a-f]{64}", info["sha256"])):
                return {}, "held_capture_pieces_invalid"
            want[path] = info["sha256"], info["bytes"]
    return want, None


def restore_test(cfg: Settings) -> tuple[int, dict[str, Any]]:
    """The escrowed password equals ours; ``restic check`` reads a share of the packs;
    the newest complete snapshot's manifests and file sample are restored here.
    Check both length and digest, including any declared nested encrypted archive."""
    with maintenance(cfg):
        return _restore_test(cfg)


def _restore_test(cfg: Settings) -> tuple[int, dict[str, Any]]:
    pw = load_password(cfg.password)
    # the S3 repository when one is set (where copies now go), else the host the last copy
    # wrote to; a state.json naming an S3 repository that is no longer set falls to the host
    host = cfg.repo_url or next(
        (h for h in [(oc._read_json(cfg.state / "state.json", {}) or {}).get("host")]
         if h and not str(h).startswith("s3:")), cfg.hosts[0])
    repo = Repo(cfg, host)
    problems = escrow(cfg, pw)
    # 12-13: a copy stopped at its time limit died holding its lock and this test, started
    # seconds later, failed on it. ``unlock`` removes only stale locks (restic's own test:
    # a dead process on this host, or not refreshed for 30 min); a live copy's lock stays.
    unlocked = repo.restic("unlock")
    if unlocked.returncode != 0:
        problems.append(f"restic_unlock_failed:{unlocked.returncode}:"
                        f"{unlocked.stderr.decode(errors='replace')[-300:]}")
    # --no-lock: a copy may be uploading for most of a day, and the check must not wait for
    # it or fail on its live lock. An upload only adds files (a pack it has not indexed yet
    # is reported as non-critical); what deletes files (publish, forget/prune) waits on the
    # maintenance lock this test holds.
    chk = repo.restic("--no-lock", "check", "--read-data-subset", "2%")
    if chk.returncode != 0:
        problems.append(f"restic_check_failed:{chk.stderr.decode(errors='replace')[-300:]}")
    stamp, items, _ = oc._healthy_set(cfg.backup_dir)
    held, snap = _newest_complete(repo)
    behind = held is not None and stamp is not None and held != stamp
    want = {}
    if not held or not snap:
        problems.append("complete_snapshot_unavailable")
    else:
        # Capture rolls independently of the dated PG set. Use the exact snapshot's
        # manifests even when a new capture has arrived under the same PG stamp.
        want, why = _held_digests(repo, snap, cfg, held)
        if why:
            problems.append(why)
        elif held == stamp:
            if any(it["path"] not in want or want[it["path"]][0] != it["sha256"]
                   or ("bytes" in it and want[it["path"]][1] != it["bytes"])
                   for it in items if it.get("sha256")):
                problems.append("held_pg_manifest_mismatch")
    # The nested archive is separately encrypted. Always check its ciphertext digest
    # when declared, in addition to the ordinary random sample. No opening key is read.
    nested = str(cfg.backup_dir / f"secrets-{held}.tar.gpg")
    picks = [p for p in want if p.endswith("manifest.json") or p == nested]
    rest = sorted(p for p in want if p not in picks)
    picks += random.sample(rest, min(cfg.sample, len(rest)))
    checked, sizes = 0, 0
    # An unfiltered restic restore would extract the entire repository snapshot.
    if snap and picks and not _sample_fits(cfg.state, [want[p][1] for p in picks]):
        problems.append("restore_sample_space_unavailable")
    elif snap and picks:
        with tempfile.TemporaryDirectory(prefix="plx-offbox-restic-", dir=cfg.state) as tmp:
            args = ["restore", snap, "--target", tmp]
            for p in picks:
                args += ["--include", p]
            got = repo.restic(*args)
            if got.returncode != 0:
                problems.append(f"restic_restore_failed:{got.stderr.decode(errors='replace')[-300:]}")
            for p in picks:
                f = _restored_file(Path(tmp), p)
                digest, size = want[p]
                if f is None:
                    problems.append(f"not_restored:{p}")
                    continue
                try:
                    valid = f.stat().st_size == size and oc._sha256(f) == digest
                except OSError:
                    problems.append("restored_file_unreadable")
                    continue
                if not valid:
                    problems.append(f"restored_digest_mismatch:{p}")
                    continue
                checked += 1
                sizes += size
    out = {"format": "restic", "host": host, "checked": checked, "checked_bytes": sizes,
           "problems": problems, "status": "green" if not problems and checked else "failed",
           "holds": held, "newest": stamp, "behind": behind,
           "finished_at": oc._now().isoformat()}
    # A PG stamp can have several attempts and capture generations. Keep the exact
    # successful sample in private state only. A failed run supersedes stale proof.
    proof = {"snapshot_id": snap} if out["status"] == "green" else {}
    oc._write_json(cfg.state / "restore-status.json", out | proof)
    return (0 if out["status"] == "green" else 1), out


def _copy_running(state: Path) -> bool:
    """Whether a copy holds its run lock now (a probe: taken and given back at once)."""
    fd = os.open(state / "run.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0] not in ("copy", "restore-test", "init-key"):
        print("usage: offbox_restic.py copy|restore-test|init-key", file=sys.stderr)
        return 2
    os.umask(0o077)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    try:
        cfg = Settings()
        if args[0] == "init-key":
            print(json.dumps({"key": init_key(cfg.password), "path": str(cfg.password)}))
            return 0
        # one copy at a time, and one restore test at a time. A restore test never runs
        # beside a copy: the copy's unit starts the test when it ends well (OnSuccess=), so a
        # test its timer starts while a copy runs leaves the last result as it is (its age is
        # the alarm's to judge) and ends. 12-16: a test beside an 8 h+ copy shared the link,
        # read 2% of the repository too slowly and was stopped at its 3 h limit (exit 143).
        if args[0] == "restore-test" and _copy_running(oc.private_dir(cfg.state)):
            print(json.dumps({"status": "deferred", "why": "a copy is running; its unit "
                              "starts the restore test when it completes"}, sort_keys=True))
            print("offbox_restic: a copy is running: the restore test runs when it completes "
                  "(the last result stands)", file=sys.stderr)
            return 0
        name = "run.lock" if args[0] == "copy" else "restore.lock"
        lock = os.open(oc.private_dir(cfg.state) / name, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Fail("another_run_active") from None
        code, out = copy(cfg) if args[0] == "copy" else restore_test(cfg)
    except SystemExit as stop:
        # stopped (the unit's time limit, a stop: SIGTERM -> exit 143): said in the status,
        # so the last green result never stands for a run that did not finish
        try:
            oc._write_json(oc.private_dir(Settings().state) / ("status.json" if args[0] == "copy"
                           else "restore-status.json"),
                           {"status": "failed", "error": f"stopped (exit {stop.code})",
                            "finished_at": oc._now().isoformat()})
        except (Fail, OSError):
            pass
        raise
    except (Fail, subprocess.TimeoutExpired) as exc:
        out, code = {"status": "failed", "error": str(exc)}, 1
        try:
            oc._write_json(oc.private_dir(Settings().state) / ("status.json" if args[0] == "copy"
                           else "restore-status.json"), out | {"finished_at": oc._now().isoformat()})
        except (Fail, OSError):
            pass
    print(json.dumps(out, sort_keys=True, default=str))
    return code


if __name__ == "__main__":
    sys.exit(main())
