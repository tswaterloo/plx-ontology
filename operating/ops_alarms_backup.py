"""Backups no night may silently miss (``operating.ops_alarms``, every 5 minutes).

The nightly set's age and the restore test are ``ops_alarms.backup_checks``. These add what
the 11-17/18 nights showed missing: the capture backup skipped the mail store for 27 h, the
nightly set exited 7 on a new unreadable /etc/plx file (and a reset-failed unit forgot it),
and no check read the off-box copy at all. Each is critical (the ``backup`` key prefix) and
never paused (``ops_alarms_pauses.UNPAUSABLE``), so a rebuild window that stops the timers
still pages:

* ``backup_set_partial``: the newest nightly set's manifest lists restore-needed files it
  left out (``config.restore_files_missing``), a dump or a state problem; named.
* ``backup_capture``: the capture backup (``deploy/backup/capture_backup.py``): its last run
  (``last-run.json``) did not exit 0 (refused, skipped pieces, an error: the reason named),
  its manifest lists skipped pieces, or a piece is not confirmed current within
  ``backup_store_hours`` (26: every store backed up in the last 26 h).
* ``backup_offbox``: the off-box copy (``deploy/backup/offbox_copy.py``, ``status.json``) is
  not green or older than ``backup_store_hours``.
* ``backup_physical``: the physical backup (``deploy/backup/physical_backup.py``,
  ``status.json``): its hourly guard has not reported within ``backup_store_hours`` or
  reports a problem (no verified base, a gap or a second timeline in the WAL kept, a prune
  refused, the backup disk over its bound after the policy), the WAL receiver is not active,
  the newest archived WAL is older than ``backup_store_hours``, the newest verified base is
  older than ``physical_base_days`` plus ``backup_store_hours``, or the last cycle failed.
* ``backup_physical_restore``: the last restore test of a base failed, had no room, or
  errored, or the newest verified base has no passed restore test ``backup_store_hours``
  after it was taken.
* ``disk_used:<host>:<mount>`` (critical, never paused): any local filesystem of the box or
  a Spark over ``host_disk_used_pct`` (85) used; a host whose reading is older than
  ``host_disk_reading_hours`` pages as unread. Read from the physical guard's status.

Each reads only the backups' own small JSON files (never content). A missing or unreadable
file is a breach (the copy it describes is not known to exist), except the off-box status on
a host where the off-box copy was never set up (no state directory): unknown.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from typing import Any, Mapping, Optional

from .ops_health import Check, _check
from .prose_style import some_of

CAPTURE_DIR_ENV = "PLX_CAPTURE_BACKUP_DIR"
CAPTURE_DIR = "/var/backups/plx-capture"
OFFBOX_STATE_ENV = "PLX_OFFBOX_STATE"
OFFBOX_STATE = "~/.local/state/plx-offbox"
PHYS_STATE_ENV = "PLX_PHYSBACKUP_STATE"
PHYS_STATE = "~/.local/state/plx-physbackup"
DISK_PREFIX = "disk_used:"
LABELS = {"backup_set_partial": "Nightly backup left files out",
          "backup_capture": "Capture stores backup",
          "backup_offbox": "Off-box backup copy",
          "backup_physical": "Physical backup (base + WAL archive)",
          "backup_physical_restore": "Physical backup restore test"}
_MANIFEST = re.compile(r"^manifest-(\d{8}T\d{6}Z)\.json$")


def _parse(stamp: Any) -> Optional[datetime]:
    try:
        when = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _age(now: datetime, then: Optional[datetime]) -> Optional[float]:
    return None if then is None else round(max(0.0, (now - then).total_seconds()) / 3600, 1)


def _read(path: Path) -> Any:
    return json.loads(path.read_text())


def _short(items: Any, n: int = 4) -> str:
    return some_of(list(items), n)


def set_partial_check(root: Optional[Path]) -> list[Check]:
    if root is None or not root.is_dir():
        return []
    found = []
    for sub in ("daily", "weekly"):
        try:
            found += [(m.group(1), root / sub / n) for n in os.listdir(root / sub)
                      if (m := _MANIFEST.match(n))]
        except OSError:
            continue
    if not found:
        return []   # ops_alarms.backup_checks pages a missing set
    stamp, path = max(found)
    try:
        manifest = _read(path)
        missing = list((manifest.get("config") or {}).get("restore_files_missing") or [])
        problems = ([f"dump: {manifest['pg_problem']}"] if manifest.get("pg_problem") else []) \
            + [f"state: {p}" for p in manifest.get("state_problems") or []]
    except (OSError, ValueError, AttributeError, TypeError):
        return [_check("backup_set_partial", None, 0, True, "files",
                       f"the newest set's manifest ({stamp}) is unreadable")]
    if not missing and not problems:
        return [_check("backup_set_partial", 0, 0, False, "files", "")]
    detail = (f"set {stamp}: " + ("; ".join(problems) + "; " if problems else "")
              + (f"left out (unreadable, not staged): {_short(missing)}" if missing else ""))
    return [_check("backup_set_partial", len(missing) + len(problems), 0, True, "files",
                   detail.rstrip("; "))]


def capture_check(now: datetime, bound: float, environ: Mapping[str, str]) -> list[Check]:
    root = Path(environ.get(CAPTURE_DIR_ENV) or CAPTURE_DIR)
    try:
        manifest = _read(root / "manifest.json")
        pieces = manifest["pieces"]
        skipped = dict(manifest.get("skipped") or {})
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return [_check("backup_capture", None, bound, True, "h",
                       f"no readable capture backup manifest in {root}")]
    try:
        last = _read(root / "last-run.json")
    except (OSError, ValueError):
        last = None   # a run of a release before last-run.json: the manifest says the rest
    completed = _parse(manifest.get("completed_at"))
    # when each piece was last confirmed as its source: a run confirms every piece it did
    # not skip (written, or a shard kept with the same listing)
    ages = {}
    for key, piece in pieces.items():
        piece = piece if isinstance(piece, Mapping) else {}
        when = _parse(piece.get("current_at")) or (
            _parse(piece.get("written_at")) if key in skipped else completed)
        ages[key] = _age(now, when)
    stale = sorted((k for k, a in ages.items() if a is None or a > bound),
                   key=lambda k: -(ages[k] or 1e9))
    worst = max((a for a in ages.values() if a is not None), default=None)
    reasons = []
    if isinstance(last, Mapping) and last.get("code") not in (0, None):
        why = last.get("refused") or last.get("error") or ""
        reasons.append(f"last run exited {last.get('code')}"
                       + (f" ({why})" if why else "")
                       + f" at {last.get('finished_at')}")
    if skipped:
        reasons.append("skipped " + _short(f"{k} ({v})" for k, v in sorted(skipped.items())))
    if stale:
        reasons.append(f"not backed up within {bound:g} h: "
                       + _short(f"{k} ({ages[k]:g} h)" if ages[k] is not None else k
                                for k in stale))
    if not pieces:
        reasons.append("the manifest lists no pieces")
    return [_check("backup_capture", worst, bound, bool(reasons), "h", "; ".join(reasons))]


def offbox_check(now: datetime, bound: float, environ: Mapping[str, str]) -> list[Check]:
    state = Path(os.path.expanduser(environ.get(OFFBOX_STATE_ENV) or OFFBOX_STATE))
    if not state.is_dir():
        return [_check("backup_offbox", None, bound, None, "h", "off-box copy not set up")]
    try:
        status = _read(state / "status.json")
    except (OSError, ValueError):
        return [_check("backup_offbox", None, bound, True, "h", "no off-box copy recorded")]
    age = _age(now, _parse(status.get("finished_at")))
    if status.get("status") != "green":
        problems = status.get("problems") or status.get("error") or status.get("status")
        return [_check("backup_offbox", age, bound, True, "h",
                       f"last off-box copy not green: {_short(problems) if isinstance(problems, list) else problems}")]
    if age is None or age > bound:
        return [_check("backup_offbox", age, bound, True, "h",
                       f"newest off-box copy is {age if age is not None else '?'} h old"
                       f" (to {status.get('host')})")]
    return [_check("backup_offbox", age, bound, False, "h", "")]


def backup_store_checks(now: datetime, t: Mapping[str, float], root: Optional[Path],
                        environ: Mapping[str, str] = os.environ) -> list[Check]:
    bound = float(t.get("backup_store_hours", 26))
    return (set_partial_check(root) + capture_check(now, bound, environ)
            + offbox_check(now, bound, environ))


def physical_checks(now: datetime, t: Mapping[str, float],
                    environ: Mapping[str, str] = os.environ) -> list[Check]:
    """``backup_physical``, ``backup_physical_restore`` and ``disk_used:*`` from the
    physical guard's status (``deploy/backup/physical_backup.py``)."""
    state = Path(os.path.expanduser(environ.get(PHYS_STATE_ENV) or PHYS_STATE))
    bound = float(t.get("backup_store_hours", 26))
    if not state.is_dir():
        return [_check("backup_physical", None, bound, None, "h",
                       "physical backup guard not set up")]
    try:
        status = _read(state / "status.json")
        if not isinstance(status, Mapping):
            raise ValueError("not an object")
    except (OSError, ValueError):
        return [_check("backup_physical", None, bound, True, "h",
                       "no physical backup status recorded")]
    return (_physical(status, now, t, bound) + _physical_restore(status, now, bound)
            + _disks(status, now, t))


def _physical(status: Mapping[str, Any], now: datetime, t: Mapping[str, float],
              bound: float) -> list[Check]:
    reasons = []
    guard = status.get("guard") if isinstance(status.get("guard"), Mapping) else {}
    g_age = _age(now, _parse(guard.get("at")))
    if g_age is None or g_age > bound:
        reasons.append(f"the guard has not reported for {g_age if g_age is not None else '?'} h")
    reasons += [str(p) for p in guard.get("problems") or []]
    wal = status.get("wal") if isinstance(status.get("wal"), Mapping) else {}
    if wal.get("receiver") != "active":
        reasons.append(f"WAL receiver is {wal.get('receiver') or 'unknown'}")
    w_age = _age(now, _parse(wal.get("newest_at")))
    if w_age is None or w_age > bound:
        reasons.append(f"newest archived WAL is {w_age if w_age is not None else '?'} h old")
    if wal.get("gaps_after_kept"):
        reasons.append("WAL gaps after the oldest kept base: " + _short(wal["gaps_after_kept"]))
    base_bound = float(t.get("physical_base_days", 7)) * 24 + bound
    b_age = _age(now, _parse(status.get("newest_usable_at")))
    if b_age is None or b_age > base_bound:
        reasons.append(f"newest verified base is {b_age if b_age is not None else '?'} h old "
                       f"(bound {base_bound:g} h)")
    cyc = status.get("cycle") if isinstance(status.get("cycle"), Mapping) else {}
    if cyc.get("result") == "failed":
        reasons.append(f"last cycle failed at {cyc.get('at')}: {str(cyc.get('detail'))[:200]}")
    seen = []
    for r in reasons:   # the guard's own problems may repeat a reason
        if r not in seen:
            seen.append(r)
    return [_check("backup_physical", b_age, base_bound, bool(seen), "h", "; ".join(seen))]


def _physical_restore(status: Mapping[str, Any], now: datetime, bound: float) -> list[Check]:
    rec = status.get("restore") if isinstance(status.get("restore"), Mapping) else {}
    newest = status.get("newest_usable")
    base = next((b for b in status.get("bases") or []
                 if isinstance(b, Mapping) and b.get("name") == newest), {})
    base_ok = _parse(base.get("restore_ok")) if base and not base.get("restore_failed") else None
    rec_at = _parse(rec.get("at")) if rec else None
    superseded = (
        base_ok is not None
        and rec_at is not None
        and base_ok > rec_at
        and bool(newest)
        and (not rec.get("base") or str(rec.get("base")) <= str(newest))
    )
    if rec and rec.get("result") != "ok" and not superseded:
        return [_check("backup_physical_restore", None, bound, True, "h",
                       f"restore test of {rec.get('base')} {rec.get('result')} at {rec.get('at')}: "
                       f"{_short(rec.get('problems') or [])}")]
    b_age = _age(now, _parse(status.get("newest_usable_at")))
    if newest and not base.get("restore_ok") and (b_age is None or b_age > bound):
        return [_check("backup_physical_restore", b_age, bound, True, "h",
                       f"newest verified base {newest} has no passed restore test")]
    return [_check("backup_physical_restore", b_age, bound, False, "h", "")]


def _disks(status: Mapping[str, Any], now: datetime, t: Mapping[str, float]) -> list[Check]:
    limit = float(t.get("host_disk_used_pct", 85))
    warn = float(t.get("host_disk_warn_pct", 75))
    fresh = float(t.get("host_disk_reading_hours", 3))
    found = []
    disks = status.get("disks") if isinstance(status.get("disks"), Mapping) else {}
    for host, reading in sorted(disks.items()):
        reading = reading if isinstance(reading, Mapping) else {}
        age = _age(now, _parse(reading.get("at")))
        if age is None or age > fresh:
            c = _check(f"{DISK_PREFIX}{host}", age, fresh, True, "h",
                       f"{host} disks not read for {age if age is not None else '?'} h"
                       + (f": {reading.get('error')}" if reading.get("error") else ""))
            c["level"] = "critical"
            found.append(c)
            continue
        # Early 75% warning tier applies to the primary box; backup Sparks intentionally
        # fill up to the 85% retention pruning line (physical_backup.py).
        apply_warn = host == "box"
        for m in reading.get("mounts") or []:
            pct = m.get("used_pct")
            mount = m.get("mount")
            avail_gb = (m.get("avail") or 0) / 1e9
            if pct is None:
                c = _check(f"{DISK_PREFIX}{host}:{mount}", None, limit, None, "%", "")
                c["tier"] = "unknown"
            elif pct >= limit:
                c = _check(f"{DISK_PREFIX}{host}:{mount}", pct, limit, True, "%",
                           f"{host} {mount} {pct}% used, {avail_gb:.0f} GB free")
                c["level"] = "critical"
                c["tier"] = "critical"
            elif apply_warn and pct >= warn:
                c = _check(f"{DISK_PREFIX}{host}:{mount}", pct, warn, True, "%",
                           f"{host} {mount} {pct}% used (warning >= {warn:g}%), {avail_gb:.0f} GB free")
                c["level"] = "warning"
                c["tier"] = "warn"
            else:
                c = _check(f"{DISK_PREFIX}{host}:{mount}", pct, limit, False, "%", "")
                c["tier"] = "ok"
            found.append(c)
    return found
