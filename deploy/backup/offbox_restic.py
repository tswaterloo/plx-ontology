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
Retention: ``forget --keep-last PLX_OFFBOX_KEEP`` and ``prune --max-unused unlimited`` (a pack
is only deleted once unused, never repacked: repacking would upload again).

``sent_bytes`` in the status is the repository's growth on the host (``du -sb`` there, before
and after), what actually crossed AWS. status.json and restore-status.json keep
offbox_copy.py's fields (``status``, ``finished_at``, ``host``, ``problems``), read by
``operating.ops_alarms_backup``.
"""
from __future__ import annotations

import base64
import datetime as dt
import fcntl
import hashlib
import json
import os
import random
import re
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import offbox_copy as oc  # noqa: E402  (its sources, settings and state helpers)

Fail = oc.Fail


class Settings(oc.Settings):
    def __init__(self) -> None:
        super().__init__()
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
    """restic on one host's repository folder, over the tailnet ssh config."""

    def __init__(self, cfg: Settings, host: str):
        self.cfg, self.host = cfg, host
        self.url = f"sftp:{host}:{cfg.repo_dir}"
        self.sftp = f"ssh -F {shlex.quote(cfg.ssh_config)} -o BatchMode=yes {host} -s sftp"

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
        return subprocess.run([self.cfg.restic, "-r", self.url, "-o", f"sftp.command={self.sftp}",
                               "--quiet", *args],
                              input=stdin, capture_output=True, timeout=timeout, env=env)

    def size(self) -> int:
        out = self.ssh(f"du -sb {shlex.quote(self.cfg.repo_dir)} 2>/dev/null | cut -f1 || echo 0")
        return int((out.strip() or "0").split()[0])

    def refuse_password_here(self) -> None:
        """The data host never holds the password (ciphertext and key on one machine)."""
        p = f'"$HOME/{self.cfg.escrow_password}"'
        if "HELD" in self.ssh(f"if [ -e {p} ] || [ -L {p} ]; then echo HELD; fi; echo CLEAR"):
            raise Fail(f"restic_password_on_data_host:{self.host}")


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


def copy(cfg: Settings) -> tuple[int, dict[str, Any]]:
    started = time.monotonic()
    pw = load_password(cfg.password)
    oc.private_dir(cfg.state)
    host = cfg.hosts[0]
    repo = Repo(cfg, host)
    repo.refuse_password_here()
    problems = escrow(cfg, pw)
    stamp, meta, items, src_problems = _sources(cfg)
    problems += src_problems
    paths = []
    for it in items:   # every file as its manifest says, or the run is not green
        p = Path(it["path"])
        if not p.is_file():
            problems.append(f"missing:{it['rel']}")
            continue
        if it.get("sha256") and oc._sha256(p) != it["sha256"]:
            problems.append(f"digest_mismatch:{it['rel']}")
            continue
        paths.append(str(p))
    if repo.restic("cat", "config", timeout=600).returncode != 0:
        init = repo.restic("init", timeout=600)
        if init.returncode != 0:
            raise Fail(f"restic_init_failed:{init.stderr.decode(errors='replace')[-300:]}")
    before = repo.size()
    with tempfile.NamedTemporaryFile("w", dir=cfg.state, delete=False) as fh:
        fh.write("\n".join(paths) + "\n")
        listing = fh.name
    try:
        # a night with a missing or damaged file still keeps what it could read, tagged
        # incomplete: never counted toward keep-last, so bad nights cannot age out good ones
        # no own time limit: the unit's TimeoutStartSec bounds it (a first seed of ~83 GB at
        # ~2 MB/s outran a 6 h limit; what it uploaded stays indexed and the next run resumes)
        done = repo.restic("backup", "--json", "--files-from-verbatim", listing,
                           "--host", "plx-box", "--tag", f"pg-{stamp or 'none'}",
                           "--tag", "incomplete" if problems else "complete", timeout=None)
    finally:
        os.unlink(listing)
    summary = {}
    for line in done.stdout.decode(errors="replace").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("message_type") == "summary":
            summary = rec
    if done.returncode != 0 or not summary.get("snapshot_id"):
        problems.append(f"restic_backup_failed:{done.returncode}:{done.stderr.decode(errors='replace')[-300:]}")
    after = repo.size()
    if not problems:   # only after a complete snapshot, and only complete ones are counted
        pruned = repo.restic("forget", "--host", "plx-box", "--tag", "complete", "--keep-last",
                             str(cfg.keep), "--prune", "--max-unused", "unlimited")
        if pruned.returncode != 0:
            problems.append(f"restic_prune_failed:{pruned.returncode}")
    out = {"format": "restic", "host": host, "pg_set": stamp, "capture": meta,
           "files": len(items), "files_copied": len(paths),
           "snapshot": summary.get("snapshot_id"), "data_added": summary.get("data_added"),
           "sent_bytes": max(0, after - before), "repo_bytes": repo.size(),
           "seconds": round(time.monotonic() - started), "problems": problems,
           "status": "green" if not problems else "failed",
           "finished_at": oc._now().isoformat()}
    oc._write_json(cfg.state / "status.json", out)
    oc._write_json(cfg.state / "state.json", {"host": host, "format": "restic"})
    return (0 if out["status"] == "green" else 1), out


def restore_test(cfg: Settings) -> tuple[int, dict[str, Any]]:
    """The escrowed password equals ours; ``restic check`` reads a share of the packs;
    a sample of the newest snapshot's files (the newest Postgres set's manifest and the
    capture manifest always, then random pieces) is restored here and each matches the
    digest its manifest names."""
    pw = load_password(cfg.password)
    host = (oc._read_json(cfg.state / "state.json", {}) or {}).get("host") or cfg.hosts[0]
    repo = Repo(cfg, host)
    problems = escrow(cfg, pw)
    chk = repo.restic("check", "--read-data-subset", "2%")
    if chk.returncode != 0:
        problems.append(f"restic_check_failed:{chk.stderr.decode(errors='replace')[-300:]}")
    stamp, meta, items, _ = _sources(cfg)
    want = {it["path"]: it["sha256"] for it in items if it.get("sha256")}
    picks = [p for p in want if p.endswith("manifest.json")]
    rest = sorted(p for p in want if p not in picks)
    picks += random.sample(rest, min(cfg.sample, len(rest)))
    checked, sizes = 0, 0
    with tempfile.TemporaryDirectory(prefix="plx-offbox-restic-", dir=cfg.state) as tmp:
        args = ["restore", "latest", "--host", "plx-box", "--target", tmp]
        for p in picks:
            args += ["--include", p]
        got = repo.restic(*args)
        if got.returncode != 0:
            problems.append(f"restic_restore_failed:{got.stderr.decode(errors='replace')[-300:]}")
        for p in picks:
            f = Path(tmp) / p.lstrip("/")
            if not f.is_file():
                problems.append(f"not_restored:{p}")
            elif oc._sha256(f) != want[p]:
                problems.append(f"restored_digest_mismatch:{p}")
            else:
                checked += 1
                sizes += f.stat().st_size
    out = {"format": "restic", "host": host, "checked": checked, "checked_bytes": sizes,
           "problems": problems, "status": "green" if not problems and checked else "failed",
           "finished_at": oc._now().isoformat()}
    oc._write_json(cfg.state / "restore-status.json", out)
    return (0 if out["status"] == "green" else 1), out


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
        lock = os.open(oc.private_dir(cfg.state) / "run.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Fail("another_run_active") from None
        code, out = copy(cfg) if args[0] == "copy" else restore_test(cfg)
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
