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
* ``backup_offbox``: the off-box copy (``deploy/backup/offbox_restic.py``): the newest set it
  holds complete (``held.json``) is older than ``HELD_SET_MAX_HOURS`` or unknown, the running
  copy stopped reporting progress, the last run failed, or the off-box restore test failed;
  the line names the held set and its age, the newest local set, and the running copy.
* ``backup_physical``: the physical backup (``deploy/backup/physical_backup.py``,
  ``status.json``): its hourly guard has not reported within ``backup_store_hours`` or
  reports a problem (no verified base, a gap or a second timeline in the WAL kept, a prune
  refused, the backup disk over its bound after the policy), the WAL receiver is not active,
  the newest archived WAL is older than ``backup_store_hours``, the newest verified base is
  older than ``physical_base_days`` plus ``backup_store_hours``, or the last cycle failed.
* ``backup_physical_restore``: the last restore test of a base failed, had no room, or
  errored, or the newest verified base has no passed restore test ``backup_store_hours``
  after it was taken.
* ``disk_used:<host>:<mount>`` (never paused): a box filesystem by the box's one disk rule
  (``ops_health.box_disk_check``: critical at its floor; above it the percentage is said,
  never alarmed: the box's disk alarm is the days left, ``disk_forecast:*``), a Spark's
  over ``host_disk_used_pct`` (85) used (critical); a host whose reading is older than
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

from .ops_health import Check, _check, box_disk_check, mount_floor_bytes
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


# The off-box restore test (plx-offbox-restore-test.timer, daily 12:30 PM ET, and started by the
# copy's unit when a copy ends well; TimeoutStartSec 3 h) writes restore-status.json every run,
# failed or green (a timer start while a copy runs leaves it as it is): 24 h + 3 h run + 1 h
# slack = 28 h without a new result is a missing test, never a pass.
RESTORE_STATUS_MAX_HOURS = 28.0
# How old the set the copy HOLDS may be (judged at the restore test's own finish time for its
# verdict, and at now for the copy's line). One copy run carries one set to completion
# (deploy/backup/offbox_restic.py): sets are made 3:15 AM ET, the copy starts 6:45 AM ET
# (+3.5 h) and sends what the repository lacks at its egress-budget rate (the day's 38.9 GB
# within 6 h: 1,759 KiB/s = 6.5 GB/h since 12-16; 439 KiB/s = 1.62 GB/h before). The bound was
# sized at the old rate for the heaviest measured day, the 12-13 set, ~30 GB new, ~18.5 h then
# (~4.7 h now): complete ~22 h after it was made and the next one ~24 h later, so 46 h -> 48 h.
# It is kept, not narrowed: a copy that stopped carrying sets holds an older one every day
# (72 h, 96 h ...): an alarm.
HELD_SET_MAX_HOURS = 48.0
# The running copy records its progress every 10 minutes (PROGRESS_EVERY); three missed
# records means it stopped reporting. Once uploaded it records "finishing" and publishes and
# prunes, which may wait for a restore test (its unit's 3 h limit) first: 3.5 h.
PROGRESS_MAX_HOURS = 0.5
FINISHING_MAX_HOURS = 3.5
_SET_STAMP = "%Y%m%dT%H%M%SZ"


def _set_time(stamp: Any) -> Optional[datetime]:
    try:
        return datetime.strptime(str(stamp), _SET_STAMP).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def restore_verdict(now: datetime, state: Path) -> tuple[Optional[bool], str]:
    """(breach, words) of the off-box restore test (``restore-status.json``): a failed test,
    no result, a result older than ``RESTORE_STATUS_MAX_HOURS`` and a copy whose held set was
    older than ``HELD_SET_MAX_HOURS`` when tested are breaches; a copy one set behind that
    restores, inside that bound, is "waiting for the next copy" (no breach)."""
    try:
        rt = _read(state / "restore-status.json")
    except (OSError, ValueError):
        return True, "no off-box restore test recorded"
    if not isinstance(rt, dict):
        return True, "the off-box restore test's status is unreadable"
    age = _age(now, _parse(rt.get("finished_at")))
    if rt.get("status") != "green":
        problems = rt.get("problems") or rt.get("error") or rt.get("status")
        return True, ("restore test FAILED: "
                      + (_short(problems) if isinstance(problems, list) else str(problems)))
    if age is None or age > RESTORE_STATUS_MAX_HOURS:
        return True, (f"no off-box restore test for {age if age is not None else '?'} h "
                      f"(bound {RESTORE_STATUS_MAX_HOURS:g} h)")
    if rt.get("behind"):
        tested = _parse(rt.get("finished_at"))
        held = _set_time(rt.get("holds"))
        lag = None if tested is None or held is None else _age(tested, held)
        if lag is None or lag > HELD_SET_MAX_HOURS:
            return True, (f"the off-box copy holds set {rt.get('holds')}, "
                          f"{lag if lag is not None else '?'} h old when tested (bound "
                          f"{HELD_SET_MAX_HOURS:g} h): the newest set {rt.get('newest')} "
                          "is not being copied")
        return False, (f"restore test: the off-box copy restores (it holds set {rt.get('holds')}); "
                       f"the newest set {rt.get('newest')} is waiting for the next copy")
    return False, f"restore test: the off-box copy of set {rt.get('holds')} restores"


def offbox_check(now: datetime, bound: float, environ: Mapping[str, str],
                 root: Optional[Path] = None) -> list[Check]:
    """``backup_offbox``: what the Spark holds and what is behind, said exactly (the newest
    complete set off-box and its age, the newest local set, the copy now running and how far
    it is, the last run's failure) plus the off-box restore test's verdict
    (``restore_verdict``): either one failing is a breach, and the line says both."""
    out = _offbox_copy(now, bound, environ, root)
    state = Path(os.path.expanduser(environ.get(OFFBOX_STATE_ENV) or OFFBOX_STATE))
    if not state.is_dir():
        return out
    breach, said = restore_verdict(now, state)
    merged = []
    for check in out:
        detail = "; ".join(x for x in (check.get("detail") or "", said) if x)
        was = {"breach": True, "ok": False}.get(check.get("state"))
        merged.append(_check("backup_offbox", check.get("value"), check.get("target", bound),
                             True if (was or breach) else (False if was is False else None),
                             "h", detail))
    return merged


def _et(when: Optional[datetime]) -> str:
    """A time as the owner reads it (US Eastern), e.g. "12-13 6:51 AM ET"."""
    if when is None:
        return "?"
    try:
        from zoneinfo import ZoneInfo
        local = when.astimezone(ZoneInfo("America/New_York"))
    except (ImportError, KeyError, ValueError):   # no tz database: say UTC, never a wrong local time
        return when.astimezone(timezone.utc).strftime("%m-%d %H:%M UTC")
    return local.strftime("%m-%d ") + local.strftime("%I:%M %p").lstrip("0") + " ET"


def _newest_local_set(root: Optional[Path]) -> Optional[str]:
    if root is None:
        return None
    try:
        return max((m.group(1) for n in os.listdir(root / "daily")
                    if (m := _MANIFEST.match(n))), default=None)
    except OSError:
        return None


def _gb(n: Any) -> str:
    return f"{n / 1e9:.1f} GB" if type(n) is int else "? GB"


def _offbox_copy(now: datetime, bound: float, environ: Mapping[str, str],
                 root: Optional[Path] = None) -> list[Check]:
    state = Path(os.path.expanduser(environ.get(OFFBOX_STATE_ENV) or OFFBOX_STATE))
    if not state.is_dir():
        return [_check("backup_offbox", None, bound, None, "h", "off-box copy not set up")]

    def rec(name: str) -> Optional[dict]:
        try:
            got = _read(state / name)
        except (OSError, ValueError):
            return None
        return got if isinstance(got, dict) else None
    status, progress, held, tested = (rec("status.json"), rec("progress.json"),
                                      rec("held.json"), rec("restore-status.json"))
    if status is None and progress is None:
        return [_check("backup_offbox", None, HELD_SET_MAX_HOURS, True, "h",
                       "no off-box copy recorded")]
    # What the Spark holds: the newest set the copy published complete (held.json), else (a
    # copy from before held.json was written) the set of a green last run, else the set the
    # restore test found there.
    held_set = ((held or {}).get("pg_set")
                or ((status or {}).get("pg_set") if (status or {}).get("status") == "green" else None)
                or (tested or {}).get("holds"))
    held_at = _set_time(held_set)
    held_age = _age(now, held_at)
    newest = _newest_local_set(root) or (progress or {}).get("pg_set") or (status or {}).get("pg_set")
    reasons, breach = [], False
    if held_set is None:
        breach = True
        reasons.append("no complete set is known to be off-box")
    elif held_age is None or held_age > HELD_SET_MAX_HOURS:
        breach = True
        reasons.append(f"BEHIND: the newest complete set off-box is {held_set} (made "
                       f"{_et(held_at)}, {held_age if held_age is not None else '?'} h old, "
                       f"bound {HELD_SET_MAX_HOURS:g} h)"
                       + (f", copied complete {_et(_parse(held.get('completed_at')))}"
                          if held and held.get("completed_at") else ""))
    else:
        reasons.append(f"off-box holds set {held_set} ({held_age} h old)")
    if newest and held_set and newest > held_set:
        reasons.append(f"newest local set {newest} (made {_et(_set_time(newest))}) is not "
                       "off-box yet")
    finished = _parse((status or {}).get("finished_at"))
    started = _parse((progress or {}).get("started_at"))
    if progress and progress.get("status") in ("running", "finishing") and started and (
            finished is None or started > finished):
        updated = _parse(progress.get("updated_at"))
        quiet = _age(now, updated)
        done, total = progress.get("bytes_processed"), progress.get("source_bytes")
        share = (f" ({100 * done / total:.0f}%)" if type(done) is int and type(total) is int
                 and total > 0 else "")
        finishing = progress.get("status") == "finishing"
        reasons.append(f"copying set {progress.get('pg_set')} since {_et(started)}: "
                       f"{_gb(done) if done is not None else '0.0 GB'} of {_gb(total)} read{share}"
                       + (", uploaded, publishing" if finishing else ""))
        if quiet is None or quiet > (FINISHING_MAX_HOURS if finishing else PROGRESS_MAX_HOURS):
            breach = True
            reasons.append(f"the copy stopped reporting progress {quiet if quiet is not None else '?'}"
                           f" h ago (last {_et(updated)})")
    elif status is not None and status.get("status") not in ("green", "seeding"):
        breach = True
        problems = status.get("problems") or status.get("error") or status.get("status")
        reasons.append(f"last off-box copy of set {status.get('pg_set')} FAILED at "
                       f"{_et(finished)}: "
                       + (_short(problems) if isinstance(problems, list) else str(problems)))
    elif status is not None and status.get("status") == "seeding":
        reasons.append(f"last run stopped at its time limit {_et(finished)} with set "
                       f"{status.get('pg_set')} part-sent ({_gb(status.get('bytes_processed'))} "
                       f"of {_gb(status.get('source_bytes'))} read); the next run resumes")
    return [_check("backup_offbox", held_age, HELD_SET_MAX_HOURS, breach, "h",
                   "; ".join(reasons))]


def backup_store_checks(now: datetime, t: Mapping[str, float], root: Optional[Path],
                        environ: Mapping[str, str] = os.environ) -> list[Check]:
    bound = float(t.get("backup_store_hours", 26))
    return (set_partial_check(root) + capture_check(now, bound, environ)
            + offbox_check(now, bound, environ, root))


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
        # The box: its one disk rule against each mount's floor (ops_health.box_disk_check).
        # Backup Sparks intentionally fill up to the 85% retention pruning line
        # (physical_backup.py), so there the percentage is the line.
        on_box = host == "box"
        for m in reading.get("mounts") or []:
            pct = m.get("used_pct")
            mount = m.get("mount")
            avail_gb = (m.get("avail") or 0) / 1e9
            if pct is None:
                c = _check(f"{DISK_PREFIX}{host}:{mount}", None, limit, None, "%", "")
                c["tier"] = "unknown"
            elif on_box and m.get("avail") is not None and isinstance(m.get("size"), int) \
                    and m["size"] > 0 and mount_floor_bytes(str(mount)) >= m["size"]:
                # a floor at or above the disk's whole size is no line any job stops at: the
                # mount has no floor of its own (12-13: /boot, 881 MiB, read against the root
                # disk's 10 GiB paged critical at 25% used). Said as that, never as full.
                c = _check(f"{DISK_PREFIX}{host}:{mount}", float(pct), limit, True, "%",
                           f"{host} {mount} {pct:g}% used, {avail_gb:.1f} GB free: no disk floor "
                           f"fits it (the {mount_floor_bytes(str(mount)) / 1024 ** 3:g} GiB it "
                           f"inherits is above its {m['size'] / 1e9:.1f} GB size); give it its "
                           f"own line in operating/disk_floor.py")
                c["level"] = "warning"
                c["tier"] = "warn"
            elif on_box and m.get("avail") is not None:
                c = box_disk_check(f"{DISK_PREFIX}{host}:{mount}", str(mount), float(pct),
                                   int(m["avail"]), t)
                c["detail"] = f"{host} {c['detail']}"
            elif on_box:
                # the box's rule needs its free bytes (its floor; the days-left alarm is
                # disk_forecast): a reading without them is not judged by its percentage
                c = _check(f"{DISK_PREFIX}{host}:{mount}", float(pct), limit, None, "%",
                           f"{host} {mount} {pct:g}% used: free space not in the reading")
                c["tier"] = "unknown"
            elif pct >= limit:
                c = _check(f"{DISK_PREFIX}{host}:{mount}", pct, limit, True, "%",
                           f"{host} {mount} {pct}% used, {avail_gb:.0f} GB free")
                c["level"] = "critical"
                c["tier"] = "critical"
            else:
                c = _check(f"{DISK_PREFIX}{host}:{mount}", pct, limit, False, "%", "")
                c["tier"] = "ok"
            found.append(c)
    return found
