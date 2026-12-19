"""The physical backup's lifecycle: base backups of the standby, the WAL archive, retention.

What it keeps (owner, 1 Dec 2026: "maintainable ... automatically, can't just break"):
the backup Spark (sb4ec, ``~/plx-backup``) holds base backups of the box's Postgres, taken
from the hot standby on s7d3d, and the WAL archive the receiver (``plx-wal-archive``, slot
``plx_sb4ec_archive``) writes. A base plus every WAL segment after its start restores the
database to the newest segment.

  guard   (hourly, ``plx-physical-guard.timer``) reads both Sparks and this box, applies the
          retention policy below and writes ``status.json`` that ``operating.ops_alarms``
          pages from (``ops_alarms_backup.physical_checks``).
  cycle   (daily, ``plx-physical-backup.timer``; acts only when a base is due) verifies any
          unverified newer base, takes a new base when due, verifies it, prunes, then runs
          the restore test (``physical_restore_test.sh``) on that base when the disk has room.
  status  prints the status file.

Retention policy (``plan``, pure):
* A base counts (``usable``) once its transfer finished (``done``) and either its integrity
  check passed (``verified``: every file against the backup manifest's SHA256, the start WAL
  segment and every archived segment after it present and readable) or a restore test
  passed (``restore_ok``), and no later check failed.
* Keep the newest ``keep`` usable bases (``PLX_PHYS_KEEP``, 2). Remove the rest, every base
  whose integrity check failed, a base whose restore test failed once a newer base counts
  (kept and paged until then), unfinished bases older than ``PARTIAL_HOURS``, and finished bases never
  verified that are older than the newest usable one. A finished, unverified base newer than
  the newest usable one waits for its check. With no usable base nothing but failed and
  stale unfinished bases is removed.
* Remove every WAL segment older than the oldest kept base's start (``pg_archivecleanup``'s
  rule: log and segment compared, timeline ignored), only when every kept base's start is
  known and the archive holds one timeline.
* Disk: when the backup host's disk would stay above ``host_disk_used_pct`` (85, one
  definition: ``operating.ops_health``) after that, also counting room the next step needs
  (``reserve``), the oldest kept base goes (with its WAL) while more than one is kept. Still
  above: a new base is due early (it frees the WAL before it) once the newest is
  ``MIN_BASE_GAP_HOURS`` old; the disk alarm pages either way.
* A new base is due when none counts or the newest reaches ``physical_base_days`` (7) at
  this daily cycle (within half a cycle, ``CYCLE_HOURS``), so bases come every 7 days, not 8.

Every deletion is logged (path, bytes, why, Eastern time) to ``deletions.jsonl`` beside the
status. The Spark side re-checks the plan before deleting (``spark/phys_remote.py prune``).
Exit codes: 0 ok (also: not due, or deferred while the source is busy), 1 a step failed.
"""
from __future__ import annotations

import argparse
import base64
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time
from typing import Any, Callable, Optional, Sequence

HERE = Path(__file__).resolve().parent
if str(HERE.parent.parent) not in sys.path:   # run as a file from the release
    sys.path.insert(0, str(HERE.parent.parent))
from operating.ops_health import targets  # noqa: E402  (one definition of the bounds)

SCHEMA = "plx-physbackup/v1"
STATE_ENV = "PLX_PHYSBACKUP_STATE"
STATE_DIR = "~/.local/state/plx-physbackup"
PARTIAL_HOURS = 24          # an unfinished base older than this is dead (a run lasts ~2 h)
MIN_BASE_GAP_HOURS = 24     # never take bases back to back to chase the disk
# plx-physical-backup.timer runs the cycle once a day (11:30 PM ET, up to 10 min late). A base
# is due at the cycle nearest its ``base_days`` age, not the first one past it: a base taken
# at 04:35 UTC is 5 minutes short of 7 days at the 04:30 cycle a week later, so "past 7 days"
# meant every 8 days, and 8 days of WAL (577 GB on 12-18) on the backup disk.
CYCLE_HOURS = 24
RESTORE_FACTOR = 1.10       # restored data directory vs the box's database size
BASE_FACTOR = 1.25          # the next base vs the newest one (no base yet: DB size x 0.4)
REMOTE = HERE / "spark" / "phys_remote.py"
BASE_SCRIPT = HERE / "spark" / "standby_base.sh"
RESTORE_SCRIPT = HERE / "physical_restore_test.sh"


def _load_remote():
    spec = importlib.util.spec_from_file_location("phys_remote", REMOTE)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["phys_remote"] = mod
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


phys_remote = _load_remote()


@dataclass
class Policy:
    keep: int = 2
    base_days: float = 7.0
    limit_pct: float = 85.0
    partial_hours: float = PARTIAL_HOURS
    min_base_gap_hours: float = MIN_BASE_GAP_HOURS


def policy_from_env(environ=os.environ, keep: Optional[int] = None) -> Policy:
    t = targets(environ)
    k = keep if keep is not None else int(environ.get("PLX_PHYS_KEEP") or 2)
    if k < 1:
        raise ValueError("keep must be at least 1")
    return Policy(keep=k, base_days=float(t["physical_base_days"]),
                  limit_pct=float(t["host_disk_used_pct"]))


def base_time(name: str) -> Optional[datetime]:
    try:
        return datetime.strptime(name, "base-%Y%m%dT%H%MZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


SKEW_HOURS = 1   # a base named further ahead than this is dated by its files (clock skew)


def when(b: dict[str, Any], now: datetime) -> datetime:
    """When a base was taken: its name, unless the name lies in the future (a skewed clock
    on the host that named it); then its newest file's time, never later than now."""
    t = base_time(b["name"])
    if t is not None and t <= now + timedelta(hours=SKEW_HOURS):
        return t
    m = b.get("mtime")
    t2 = datetime.fromtimestamp(m, timezone.utc) if m else now
    return min(t2, now)


def classify(b: dict[str, Any], now: datetime, p: Policy) -> str:
    """usable, failed, pending (finished, not yet checked), unverifiable (finished, its
    manifest not SHA256: kept like a pending base, never blocks a new one), partial (stale),
    writing."""
    if b.get("verify_failed") or b.get("restore_failed"):
        return "failed"
    if b.get("done") and (b.get("verified") or b.get("restore_ok")):
        return "usable"
    if b.get("done") and b.get("verify_unsupported"):
        return "unverifiable"   # an older manifest kind the integrity check cannot read
    if b.get("done"):
        return "pending"
    mtime = b.get("mtime")
    age_h = (now.timestamp() - mtime) / 3600 if mtime else None
    return "partial" if age_h is None or age_h > p.partial_hours else "writing"


def backup_disk(inv: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The disk holding the backup root (the longest mount prefix)."""
    root = inv.get("root") or ""
    best = None
    for d in inv.get("disks") or []:
        m = d["mount"].rstrip("/") + "/"
        if (root + "/").startswith(m) and (best is None or len(m) > len(best["mount"])):
            best = d
    return best


def plan(inv: dict[str, Any], now: datetime, p: Policy, reserve: int = 0) -> dict[str, Any]:
    """What to delete and keep, and whether a new base is due. Pure."""
    at = {b["name"]: when(b, now) for b in inv.get("bases") or []}
    bases = sorted(inv.get("bases") or [], key=lambda b: (at[b["name"]], b["name"]),
                   reverse=True)
    kinds = {b["name"]: classify(b, now, p) for b in bases}
    usable = [b for b in bases if kinds[b["name"]] == "usable"]
    newest_usable = usable[0]["name"] if usable else None

    def older_than_usable(n: str) -> bool:
        return newest_usable is not None and at[n] < at[newest_usable]
    problems: list[str] = []
    delete: list[dict[str, Any]] = []
    keep = [b["name"] for b in usable[:p.keep]]
    # with no base that counts, the newest finished one is never removed (quarantined and
    # paged): one failed check may be the check's fault (a receiver gap, a killed zstd)
    quarantine = None if usable else next((b["name"] for b in bases if b.get("done")), None)
    for b in bases:
        n = b["name"]
        k = kinds[n]
        if n == quarantine and k in ("failed", "pending", "unverifiable"):
            if k == "failed":
                problems.append(f"{n} quarantined (newest finished base, none counts): "
                                f"{b.get('verify_failed') or b.get('restore_failed')}"[:300])
        elif k == "failed" and b.get("restore_failed") and not b.get("verify_failed") \
                and not older_than_usable(n):
            # its files match the manifest but a restore failed: kept (and paged) until a
            # newer base counts; the failure may be the test's, not the backup's
            problems.append(f"{n}: {b['restore_failed']}"[:300])
        elif k == "failed":
            why = b.get("verify_failed") or b.get("restore_failed")
            delete.append({"name": n, "bytes": b["bytes"], "why": f"check failed: {why}"[:300]})
        elif k == "partial":
            delete.append({"name": n, "bytes": b["bytes"],
                           "why": f"unfinished, untouched over {p.partial_hours:g} h"})
        elif k == "usable" and n not in keep:
            delete.append({"name": n, "bytes": b["bytes"],
                           "why": f"older than the {len(keep)} newest verified bases {keep}"})
        elif k in ("pending", "unverifiable") and older_than_usable(n):
            delete.append({"name": n, "bytes": b["bytes"],
                           "why": f"never verified and older than the verified {newest_usable}"})
    if not usable:
        problems.append("no verified base backup")
    starts = {b["name"]: b.get("start_wal") for b in bases}
    wal = inv.get("wal") or {}
    timelines = sorted({t for w in wal.values() for t in w.get("timelines") or []})

    def wal_cut(kept: list[str]) -> tuple[Optional[str], int]:
        if not kept or any(not starts.get(n) for n in kept) or len(timelines) > 1:
            return None, 0
        cut = min((starts[n] for n in kept), key=phys_remote.seg_key)
        return cut, sum(int(((w.get("before") or {}).get(cut) or {}).get("bytes") or 0)
                        for w in wal.values())

    if keep and any(not starts.get(n) for n in keep):
        problems.append("a kept base's start WAL segment is unknown: WAL not pruned")
    if len(timelines) > 1:
        problems.append(f"the archive holds timelines {timelines}: WAL not pruned")
    disk = backup_disk(inv)
    freed = sum(d["bytes"] for d in delete)
    cut, cut_bytes = wal_cut(keep)
    over = False
    if disk is None:
        problems.append("the backup host's disk was not read")
    else:
        cap = disk["used"] + disk["avail"]

        def pct(extra_freed: int) -> float:
            return 100.0 * (disk["used"] - extra_freed + reserve) / cap
        while len(keep) > 1 and pct(freed + cut_bytes) > p.limit_pct:
            dropped = keep.pop()
            b = next(x for x in bases if x["name"] == dropped)
            delete.append({"name": dropped, "bytes": b["bytes"],
                           "why": f"disk over {p.limit_pct:g}% (incl. {reserve} B reserved): "
                                  "oldest verified base goes first"})
            freed += b["bytes"]
            cut, cut_bytes = wal_cut(keep)
        over = pct(freed + cut_bytes) > p.limit_pct
    wal_actions = []
    if cut and cut_bytes > 0:
        for rel, w in wal.items():
            got = (w.get("before") or {}).get(cut) or {}
            if got.get("count"):
                wal_actions.append({"dir": rel, "before": cut, "count": got["count"],
                                    "bytes": got["bytes"],
                                    "why": f"WAL older than the oldest kept base's start "
                                           f"({cut}, kept {keep})"})
    newest_any = next((b["name"] for b in bases if kinds[b["name"]] in ("usable", "pending",
                                                                          "writing")), None)
    due_reason = None
    t_usable = at[newest_usable] if newest_usable else None
    t_any = at[newest_any] if newest_any else None
    pending_newer = any(kinds[b["name"]] in ("pending", "writing") and
                        (newest_usable is None or at[b["name"]] > at[newest_usable])
                        for b in bases)
    if pending_newer:
        due_reason = None   # check or finish the newer base first
    elif t_usable is None:
        due_reason = "no verified base"
    elif now - t_usable >= timedelta(days=p.base_days) - timedelta(hours=CYCLE_HOURS / 2):
        due_reason = f"newest verified base reaches {p.base_days:g} days at this cycle"
    elif over and t_any and now - t_any >= timedelta(hours=p.min_base_gap_hours):
        due_reason = f"disk still over {p.limit_pct:g}% with one base: a new base frees its WAL"
    if over:
        # what the policy can free is the backup's own: say its share, so a disk filled by
        # other data is seen as that (12-18: backups 0.73 of 3.40 TB used on sb4ec)
        gone = {d["name"] for d in delete}
        own = sum(int(b.get("bytes") or 0) for b in bases if b["name"] not in gone) + sum(
            int(w.get("bytes") or 0) for w in wal.values()) - cut_bytes
        problems.append(f"the backup disk stays over {p.limit_pct:g}% after the policy "
                        f"(base backups and WAL {own / 1e9:,.0f} GB of "
                        f"{(disk['used'] - freed - cut_bytes) / 1e9:,.0f} GB used)")
    return {"keep": keep, "delete": delete, "wal": wal_actions, "due": due_reason,
            "kinds": kinds, "newest_usable": newest_usable, "problems": problems,
            "newest_usable_at": t_usable.isoformat() if t_usable else None,
            "quarantine": quarantine,
            "freed_bytes": freed + sum(a["bytes"] for a in wal_actions)}


# ---- running ----------------------------------------------------------------------------

def et(when: Optional[datetime] = None) -> str:
    from zoneinfo import ZoneInfo
    when = when or datetime.now(timezone.utc)
    return when.astimezone(ZoneInfo("America/New_York")).strftime("%Y-%m-%d %I:%M %p ET")


class Env:
    """Hosts, paths and the ssh runner (replaced in tests)."""

    def __init__(self, environ=os.environ):
        self.environ = environ
        self.ssh_config = environ.get("PLX_SSH_CONFIG") or "/data/plx-state/ts-petra/ssh_config"
        self.backup_host = environ.get("PLX_PHYS_BACKUP_HOST") or "sb4ec"
        self.source_host = environ.get("PLX_PHYS_SOURCE_HOST") or "s7d3d"
        self.root = environ.get("PLX_PHYS_ROOT") or "~/plx-backup"
        self.wal_dirs = (environ.get("PLX_PHYS_WAL_DIRS") or "plx-backup/wal-1122").split()
        self.receiver = environ.get("PLX_PHYS_RECEIVER") or "plx-wal-archive.service"
        self.source_lock = environ.get("PLX_PHYS_SOURCE_LOCK") or ""
        self.source_wait_min = float(environ.get("PLX_PHYS_SOURCE_WAIT_MIN") or 360)
        self.state = Path(os.path.expanduser(environ.get(STATE_ENV) or STATE_DIR))
        self.dsn = environ.get("PLX_PG_DSN") or "dbname=plx"

    def ssh(self, host: str, remote_cmd: str, stdin: bytes = b"", timeout: float = 600
            ) -> subprocess.CompletedProcess:
        return subprocess.run(["ssh", "-F", self.ssh_config, "-o", "BatchMode=yes",
                               "-o", "ConnectTimeout=20", host, remote_cmd],
                              input=stdin, capture_output=True, timeout=timeout)

    def remote(self, host: str, args: Sequence[str], timeout: float = 600,
               idle: bool = False) -> dict[str, Any]:
        cmd = ("nice -n 19 ionice -c 3 " if idle else "") + "python3 -I - " \
            + " ".join(shlex.quote(a) for a in args)
        r = self.ssh(host, cmd, REMOTE.read_bytes(), timeout)
        try:
            return json.loads(r.stdout.decode().strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise RuntimeError(f"{host} {args[0]}: exit {r.returncode}: "
                               f"{r.stderr.decode(errors='replace')[-300:]}")

    def wal_args(self) -> list[str]:
        return [x for d in self.wal_dirs for x in ("--wal", d)]

    def inventory(self) -> dict[str, Any]:
        return self.remote(self.backup_host, ["inventory", "--root", self.root,
                                              "--receiver", self.receiver, *self.wal_args()])

    def disks(self, host: str) -> list[dict[str, Any]]:
        return self.remote(host, ["inventory", "--root", "/nonexistent-plx"])["disks"]

    def db_bytes(self) -> int:
        r = subprocess.run(["psql", "-X", "-d", self.dsn, "-Atc",
                            "select sum(pg_database_size(datname))::bigint from pg_database"],
                           capture_output=True, text=True, timeout=120)
        if r.returncode != 0 or not r.stdout.strip().isdigit():
            raise RuntimeError(f"database size unread: {r.stderr.strip()[:200]}")
        return int(r.stdout.strip())


def _write_json(path: Path, value: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=1, default=str))
    os.replace(tmp, path)


def update_status(env: Env, **parts: Any) -> dict[str, Any]:
    env.state.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = env.state / "status.json"
    with open(env.state / "status.lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            cur = json.loads(path.read_text())
        except (OSError, ValueError):
            cur = {}
        cur.update(parts, schema=SCHEMA)
        _write_json(path, cur)
    return cur


def log_deletions(env: Env, host: str, done: list[dict[str, Any]]) -> None:
    env.state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(env.state / "deletions.jsonl", "a") as fh:
        for d in done:
            fh.write(json.dumps({"at": et(), "host": host, **d}) + "\n")
            print(f"deleted {host}:{d['path']} {d['bytes'] / 1e9:.1f} GB"
                  + (f" ({d['files']} files {d.get('from')}..{d.get('to')})" if "files" in d else "")
                  + f": {d['why']}")


def summary(inv: dict[str, Any], pl: dict[str, Any]) -> dict[str, Any]:
    wal = inv.get("wal") or {}
    newest = max((w.get("newest_mtime") or 0 for w in wal.values()), default=0)
    bases = [{"name": b["name"], "bytes": b["bytes"], "kind": pl["kinds"][b["name"]],
              "start_wal": b.get("start_wal"), "verified": b.get("verified"),
              "restore_ok": b.get("restore_ok"), "restore_failed": b.get("restore_failed")}
             for b in inv.get("bases") or []]
    gaps = []
    cut = min((b["start_wal"] for b in inv.get("bases") or [] if b["name"] in pl["keep"]
               and b.get("start_wal")), key=phys_remote.seg_key, default=None)
    for rel, w in wal.items():
        for g in w.get("gaps") or []:
            if cut is None or phys_remote.seg_key(g.split("..")[1]) > phys_remote.seg_key(cut):
                gaps.append(f"{rel}: {g}")
    return {"bases": bases, "kept": pl["keep"], "newest_usable": pl["newest_usable"],
            "newest_usable_at": pl["newest_usable_at"],
            "wal": {"bytes": sum(w.get("bytes") or 0 for w in wal.values()),
                    "newest_at": (datetime.fromtimestamp(newest, timezone.utc).isoformat()
                                  if newest else None),
                    "receiver": inv.get("receiver"), "gaps_after_kept": gaps,
                    "timelines": sorted({t for w in wal.values() for t in w.get("timelines") or []})},
            "base_due": pl["due"]}


def guard(env: Env, p: Policy, apply: bool, reserve: int = 0,
          now: Optional[datetime] = None) -> dict[str, Any]:
    """Read, prune by policy (``apply``), record. Returns the status parts it wrote."""
    now = now or datetime.now(timezone.utc)
    problems: list[str] = []
    disks: dict[str, Any] = {}
    for host in (env.source_host,):
        try:
            disks[host] = {"at": now.isoformat(), "mounts": env.disks(host)}
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            disks[host] = {"at": None, "error": str(exc)[:300]}
            problems.append(f"{host} disks unread: {str(exc)[:120]}")
    disks["box"] = {"at": now.isoformat(), "mounts": phys_remote.disks()}
    try:
        inv = env.inventory()
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        disks[env.backup_host] = {"at": None, "error": str(exc)[:300]}
        g = {"at": now.isoformat(), "ok": False, "problems": problems
             + [f"{env.backup_host} unread: {str(exc)[:200]}"], "deleted": []}
        update_status(env, guard=g, disks=disks)
        return g
    disks[env.backup_host] = {"at": now.isoformat(), "mounts": inv.get("disks") or []}
    pl = plan(inv, now, p, reserve)
    deleted: list[dict[str, Any]] = []
    if apply and (pl["delete"] or pl["wal"]):
        body = {"keep": pl["keep"], "bases": [{"name": d["name"], "why": d["why"]}
                                              for d in pl["delete"]],
                "wal": [{"dir": w["dir"], "before": w["before"], "why": w["why"]}
                        for w in pl["wal"]]}
        res = env.remote(env.backup_host, ["prune", "--root", env.root, *env.wal_args(),
                                           "--plan", base64.b64encode(
                                               json.dumps(body).encode()).decode()],
                         timeout=3600)
        deleted = res.get("done") or []
        log_deletions(env, env.backup_host, deleted)
        if not res.get("ok"):
            problems.append(f"prune refused on {env.backup_host}: {res.get('refused')}")
        inv = env.inventory()
        disks[env.backup_host]["mounts"] = inv.get("disks") or []
        pl = {**plan(inv, now, p, reserve), "applied": True}
    g = {"at": now.isoformat(), "ok": not (problems or pl["problems"]),
         "problems": problems + pl["problems"], "deleted": deleted,
         "would_delete": [] if apply else
         [{"name": d["name"], "bytes": d["bytes"], "why": d["why"]} for d in pl["delete"]]
         + [{"dir": w["dir"], "before": w["before"], "bytes": w["bytes"], "why": w["why"]}
            for w in pl["wal"]],
         "policy": {"keep": p.keep, "base_days": p.base_days, "limit_pct": p.limit_pct,
                    "reserve": reserve}}
    update_status(env, guard=g, disks=disks, **summary(inv, pl))
    return {**g, "plan": pl, "inventory": inv}


def _source_ready(env: Env) -> Optional[str]:
    """None when the source Spark may take a base now, else why not."""
    try:
        r = env.ssh(env.source_host, "cat /proc/loadavg; nproc", timeout=60)
        load5, cores = float(r.stdout.split()[1]), int(r.stdout.split()[-1])
    except (ValueError, IndexError, OSError, subprocess.SubprocessError) as exc:
        return f"{env.source_host} unreadable: {type(exc).__name__}"
    if load5 > cores:
        return f"{env.source_host} load {load5:g} over its {cores} cores"
    return None


def take_base(env: Env, name: str) -> tuple[bool, str]:
    """Done only with exit 0 AND the script's last line ``BASE_DONE <name>``: a script cut
    short (its tail read away from stdin) never counts."""
    r = env.ssh(env.source_host, f"bash -s -- {shlex.quote(name)}", BASE_SCRIPT.read_bytes(),
                timeout=8 * 3600)
    err = r.stderr.decode(errors="replace").strip()
    lines = r.stdout.decode(errors="replace").strip().splitlines()
    if r.returncode == 0 and lines and lines[-1].strip() == f"BASE_DONE {name}":
        return True, err[-600:]
    return False, (f"exit {r.returncode}, no BASE_DONE line; " + err)[-600:]


VERIFY_RETRY_SECONDS = 600


def verify_base(env: Env, name: str, sleep: Callable[[float], None] = time.sleep
                ) -> dict[str, Any]:
    """The integrity check at nice 19 / ionice idle on the backup host, tried twice (10 min
    apart): one failure may be the moment's (a receiver gap closing, a killed zstd)."""
    args = ["verify", "--root", env.root, "--base", name, *env.wal_args()]
    res = env.remote(env.backup_host, args, timeout=6 * 3600, idle=True)
    if not res.get("ok") and not res.get("unsupported"):
        print(f"verify {name}: failed once ({res.get('problems')}); again in "
              f"{VERIFY_RETRY_SECONDS} s")
        sleep(VERIFY_RETRY_SECONDS)
        res = env.remote(env.backup_host, args, timeout=6 * 3600, idle=True)
    return res


def restore_test(env: Env, name: str) -> dict[str, Any]:
    run_env = {**os.environ, "BASE": name, "WAL_DIR": env.wal_dirs[0],
               "PLX_SSH_CONFIG": env.ssh_config, "PLX_PG_DSN": env.dsn}
    r = subprocess.run(["bash", str(RESTORE_SCRIPT)], capture_output=True, text=True,
                       env=run_env, timeout=10 * 3600)
    try:
        out = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        out = {"restorable": False, "error": f"no result (exit {r.returncode}): "
                                             f"{r.stderr.strip()[-200:]}"}
    out["exit"] = r.returncode
    return out


def restore_newest(env: Env, p: Policy, name: str) -> dict[str, Any]:
    """Prune with room for the restore test, then restore ``name`` on the backup host; the
    result (ok, failed, error or no_room) is marked on the base when it ran and written to
    the status either way."""
    need = int(env.db_bytes() * RESTORE_FACTOR)
    g = guard(env, p, apply=True, reserve=need)
    disk = backup_disk(g.get("inventory") or {})
    rec: dict[str, Any] = {"at": datetime.now(timezone.utc).isoformat(), "base": name,
                           "need_bytes": need}
    if disk is None or disk["avail"] < need or \
            100.0 * (disk["used"] + need) / (disk["used"] + disk["avail"]) > p.limit_pct:
        rec.update(result="no_room", problems=[
            f"restore needs {need / 1e9:.0f} GB and must keep the disk under {p.limit_pct:g}%;"
            f" {(disk or {}).get('avail', 0) / 1e9:.0f} GB free"])
    else:
        out = restore_test(env, name)
        if out.get("restorable"):
            line = f"restore_ok {datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ} seconds={out.get('seconds')}"
            rec.update(result="ok", seconds=out.get("seconds"))
        elif out["exit"] == 1:
            probs = ",".join(out.get("problems") or []) or "unknown"
            line = f"restore_failed {datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ} {probs}"
            # where the restored server's log tail was kept (the copy itself is deleted)
            rec.update(result="failed", problems=out.get("problems"),
                       **({"log": out["log"]} if out.get("log") else {}))
        else:
            line = ""
            rec.update(result="error", problems=[out.get("error") or f"exit {out['exit']}"])
        if line:
            env.remote(env.backup_host, ["mark", "--root", env.root, "--base", name,
                                         "--line", line])
    update_status(env, restore=rec)
    return rec


def cycle(env: Env, p: Policy, force: bool = False,
          sleep: Callable[[float], None] = time.sleep) -> int:
    env.state.mkdir(parents=True, exist_ok=True, mode=0o700)
    lk = open(env.state / "cycle.lock", "w")
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("cycle: another cycle runs")
        return 0
    started = datetime.now(timezone.utc)

    def done(result: str, detail: str, code: int, base: Optional[str] = None) -> int:
        update_status(env, cycle={"at": datetime.now(timezone.utc).isoformat(),
                                  "started": started.isoformat(), "result": result,
                                  "detail": detail, "base": base})
        print(f"cycle: {result}: {detail}")
        return code

    try:
        inv = env.inventory()
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        return done("failed", f"{env.backup_host} unread: {exc}", 1)
    pl = plan(inv, started, p)
    # a finished base newer than the newest verified one: check it before anything else
    for b in sorted(inv["bases"], key=lambda b: b["name"], reverse=True):
        if pl["kinds"][b["name"]] == "pending" and (
                pl["newest_usable_at"] is None
                or when(b, started).isoformat() > pl["newest_usable_at"]):
            res = verify_base(env, b["name"], sleep)
            print(f"verify {b['name']}: {'ok' if res.get('ok') else res.get('problems')}")
    inv = env.inventory()
    pl = plan(inv, started, p)
    if not (force or pl["due"]):
        newest = next((b for b in inv["bases"] if b["name"] == pl["newest_usable"]), None)
        if newest is not None and not (newest.get("restore_ok") or newest.get("restore_failed")):
            # its restore test never ran (no room on the backup host, 12-08): tried on every
            # cycle until it has, not only when the next base is taken days later
            rec = restore_newest(env, p, newest["name"])
            guard(env, p, apply=True)
            if rec["result"] != "ok":
                return done("failed", f"base {newest['name']} verified; restore test "
                                      f"{rec['result']}: {rec.get('problems')}", 1, newest["name"])
            return done("ok", f"base {newest['name']} restore-tested (not due for a new base)",
                        0, newest["name"])
        guard(env, p, apply=True)
        return done("not_due", f"newest verified {pl['newest_usable']}", 0)
    # the source must be quiet: the shared heavy-work lock (when configured) and its load
    lock_fh = None
    notes: list[str] = []
    deadline = time.time() + env.source_wait_min * 60
    while True:
        why = None
        if env.source_lock and lock_fh is None:
            try:
                lock_fh = open(env.source_lock, "a")
            except OSError as exc:   # said in the cycle's detail, not waited on forever
                notes.append(f"lock {env.source_lock} unusable ({type(exc).__name__}), "
                             "went without it")
                env.source_lock = ""
        if lock_fh is not None:
            try:
                fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                why = f"{env.source_lock} held"
        why = why or _source_ready(env)
        if why is None:
            break
        if lock_fh is not None:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)
        if time.time() > deadline:
            guard(env, p, apply=True)
            return done("deferred", f"source busy for {env.source_wait_min:g} min: {why}", 0)
        sleep(300)
    try:
        # room on the backup disk for the new base: prune by policy counting it first
        newest = max((b for b in inv["bases"] if b["bytes"]), key=lambda b: b["name"],
                     default=None)
        est = int(newest["bytes"] * BASE_FACTOR) if newest else int(env.db_bytes() * 0.4)
        guard(env, p, apply=True, reserve=est)
        name = datetime.now(timezone.utc).strftime("base-%Y%m%dT%H%MZ")
        ok, err = take_base(env, name)
    finally:
        if lock_fh is not None:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)
            lock_fh.close()
    if not ok:
        try:   # a failed transfer leaves an empty or partial base that would block the next try
            env.remote(env.backup_host, ["discard", "--root", env.root, "--base", name])
        except Exception as exc:   # said in the failure, not hidden
            err += f" (discard of {name} failed: {exc})"
        guard(env, p, apply=True)
        return done("failed", f"base {name} not taken: {err}", 1, name)
    res = verify_base(env, name, sleep)
    if not res.get("ok"):
        guard(env, p, apply=True)
        return done("failed", f"base {name} failed its check: {res.get('problems')}", 1, name)
    rec = restore_newest(env, p, name)
    guard(env, p, apply=True)
    if rec["result"] != "ok":
        return done("failed", f"base {name} verified; restore test {rec['result']}: "
                              f"{rec.get('problems')}", 1, name)
    return done("ok", f"base {name} taken, verified and restore-tested"
                + (f" ({'; '.join(notes)})" if notes else ""), 0, name)


def guard_command(env: Env, p: Policy) -> int:
    """The hourly guard: prunes only while it holds the cycle's lock; while a cycle runs
    (it prunes itself) it still reads and records, so the status and disks stay fresh."""
    env.state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(env.state / "cycle.lock", "w") as lk:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
            apply = True
        except OSError:
            apply = False
            print("guard: a cycle runs; reading only")
        g = guard(env, p, apply=apply)
    print(json.dumps({"ok": g["ok"], "problems": g["problems"], "deleted": len(g["deleted"]),
                      "applied": apply}))
    return 0 if g["ok"] else 1


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="physical_backup")
    ap.add_argument("command", choices=("guard", "cycle", "status", "plan"))
    ap.add_argument("--keep", type=int, default=None, help="override PLX_PHYS_KEEP")
    ap.add_argument("--force", action="store_true", help="cycle: take a base even if not due")
    a = ap.parse_args(argv)
    env = Env()
    if a.command == "status":
        print((env.state / "status.json").read_text())
        return 0
    p = policy_from_env(keep=a.keep)
    if a.command == "plan":
        g = guard(env, p, apply=False)
        print(json.dumps({k: g[k] for k in ("problems", "would_delete")}
                         | {"keep": g.get("plan", {}).get("keep"),
                            "due": g.get("plan", {}).get("due")}, indent=1))
        return 0
    if a.command == "guard":
        return guard_command(env, p)
    return cycle(env, p, force=a.force)


if __name__ == "__main__":
    sys.exit(main())
