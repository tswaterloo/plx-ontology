"""Alarms on what runs on a schedule and on what failed anywhere (12-01, alarm delivery):
the box and both Sparks, read the same way.

One probe (``PROBE_SHELL``, run locally on the box and over ssh on each Spark by
``operating.spark_worker health``) lists every timer, the service each starts and every
failed unit, system and user, with the systemd properties below. From it:

* ``timer_late:<host>:<scope>:<timer>`` (high): no real success within the timer's
  ``late_h`` in ``deploy/ops/expected-intervals.json``. A real success is a run that ended
  with exit status 0 and ``Result=success``: a run its start condition skipped
  (``Result=exec-condition``, ``ConditionResult=no``) or one that ended with an exit status
  its unit counts as success but is not 0 (``SuccessExitStatus=75``: the job's own "not
  started") is a skip, not a success. The line says why (skipped since when and how often,
  failed, or never seen succeeding since the alarms started watching it).
* ``timer_skipped:<host>:<scope>:<timer>`` (warning): every run seen since the last success
  was skipped, for longer than the row's ``skip_h`` (left out once ``timer_late`` fires:
  that line carries the skips).
* ``timer_unlisted:<host>:<scope>:<timer>`` (warning): a timer with no row: it gets one
  (an expected interval, or ``"watch": false`` with why) before it is trusted.
* ``unit_failed:<host>:<scope>:<unit>`` (high): a failed unit the plx unit check does not
  already report (the box's ``plx-*`` units are ``unit:``), so every failed unit on the
  Sparks and the box's others (an ``ops-unit-alarm@`` handler that timed out). Instances of
  one template are one incident. Transient units (``systemd-run`` test scopes, gone on
  their own) and the table's ``failed_not_watched`` are left out.
* ``spark_unreachable:<host>`` (high): the Spark probe could not reach the host;
  ``units_unread:<host>`` (warning): it reached it but its units could not be read.
* ``standby:<slot>`` (``standby_checks``): each physical replication slot on the box's
  Postgres: lost or within a quarter of ``max_slot_wal_keep_size`` (critical: the standby
  must be re-seeded once the slot is lost), holding back more WAL than the WAL budget's
  pause line (high), or not connected (warning, high past the pause line); a slot named in
  ``PLX_WAL_STANDBY_SLOTS`` that is gone (critical). The lines are
  ``operating.pg.wal_budget``'s, never a second number.

Run history (``timer_runs`` in the alarm state): per timer, the last real success, the
first skip since it, how many skips were seen, the newest run end read. Read every 5
minutes, so a timer running every 15 s is sampled (its newest run), never replayed.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Callable, Mapping, Optional, Sequence

from . import ops_notify
from .ops_health import Check, _check

TABLE_ENV = "PLX_OPS_INTERVALS"
TABLE_PATH = Path(__file__).resolve().parents[1] / "deploy" / "ops" / "expected-intervals.json"
TABLE_SCHEMA = "plx-expected-intervals/v1"
BOX = "box"
SCOPES = ("system", "user")
RUNNING = ("active", "activating", "deactivating", "reloading")
PROPS = ("Id", "Type", "LoadState", "ActiveState", "SubState", "Result", "UnitFileState",
         "Unit", "ExecMainStatus", "ExecMainExitTimestamp", "InactiveEnterTimestamp",
         "ConditionResult", "ConditionTimestamp", "Transient", "NRestarts")
PROBE_SECONDS = 30
LABELS = (("timer_late:", "Scheduled job late"), ("timer_skipped:", "Scheduled job skipped"),
          ("timer_unlisted:", "Scheduled job without an expected interval"),
          ("timer_table", "Expected-interval table"),
          ("unit_failed:", "Failed unit"), ("spark_unreachable:", "Spark unreachable"),
          ("units_unread:", "Units unreadable"), ("standby:", "Standby"),
          ("standby_missing:", "Standby slot gone"))

# Every timer, the service it starts and every failed unit, per scope; ``systemctl show``
# blocks after a ``@scope`` line. Read-only; the same text on the box and on a Spark.
PROBE_SHELL = (
    "for s in system user; do f=; [ \"$s\" = user ] && f=--user; echo \"@scope $s\"; "
    "t=$(systemctl $f list-units --all --type=timer --plain --no-legend 2>/dev/null "
    "| awk '{print $1}'); "
    "x=$(systemctl $f list-units --all --state=failed --plain --no-legend 2>/dev/null "
    "| awk '{print $1}'); "
    "v=; [ -n \"$t\" ] && v=$(systemctl $f show -p Unit --value $t 2>/dev/null); "
    "[ -n \"$t$x\" ] && systemctl $f --no-pager show --timestamp=unix -p "
    + ",".join(PROPS) + " $t $v $x 2>/dev/null; echo; done; echo @end")


# ---- the probe ---------------------------------------------------------------------------

def local_snapshot() -> str:
    """``PROBE_SHELL`` on this host (the user manager through ``XDG_RUNTIME_DIR``)."""
    env = {k: v for k, v in os.environ.items()
           if k in ("PATH", "HOME", "LANG", "USER", "LOGNAME", "XDG_RUNTIME_DIR")}
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    done = subprocess.run(["bash", "-c", PROBE_SHELL], capture_output=True, text=True,
                          timeout=PROBE_SECONDS, env=env)
    if done.returncode != 0:
        raise OSError(f"unit probe exit {done.returncode}")
    return done.stdout


def parse_snapshot(text: str) -> dict[str, list[dict[str, str]]]:
    """``{scope: [unit properties]}``; raises ValueError on text that is not a whole probe
    (no ``@end``: cut off), never a partial reading taken for a whole one."""
    if "@end" not in text.split():
        raise ValueError("unit probe output cut off")
    out: dict[str, list[dict[str, str]]] = {s: [] for s in SCOPES}
    scope: Optional[str] = None
    current: dict[str, str] = {}
    for raw in text.splitlines() + [""]:
        row = raw.strip()
        if row.startswith("@"):
            if current.get("Id") and scope:
                out[scope].append(current)
            current = {}
            scope = row[7:].strip() if row.startswith("@scope ") else None
            if scope is not None and scope not in out:
                raise ValueError(f"unknown scope {scope!r}")
            continue
        if not row:
            if current.get("Id") and scope:
                out[scope].append(current)
            current = {}
        elif "=" in row:
            key, _, value = row.partition("=")
            current[key] = value
    for scope_ in out:   # a unit named twice (a failed timer's service) once
        seen: dict[str, dict[str, str]] = {}
        for u in out[scope_]:
            seen.setdefault(u["Id"], u)
        out[scope_] = list(seen.values())
    return out


# ---- the table ---------------------------------------------------------------------------

def load_table(environ: Mapping[str, str] = os.environ) -> dict[str, Any]:
    """The expected-interval table, checked: raises ValueError naming the first bad row."""
    path = Path(environ.get(TABLE_ENV) or TABLE_PATH)
    table = json.loads(path.read_text())
    if not isinstance(table, dict) or table.get("schema") != TABLE_SCHEMA:
        raise ValueError("not a plx-expected-intervals/v1 table")
    for host, scopes in (table.get("timers") or {}).items():
        for scope, rows in (scopes or {}).items():
            if scope not in SCOPES:
                raise ValueError(f"{host}: unknown scope {scope!r}")
            for timer, row in rows.items():
                if not isinstance(row, dict) or not timer.endswith(".timer"):
                    raise ValueError(f"{host}:{scope}:{timer}: not a timer row")
                if row.get("watch") is False:
                    if not str(row.get("why") or "").strip():
                        raise ValueError(f"{host}:{scope}:{timer}: not watched without why")
                    continue
                for field in ("late_h", "skip_h"):
                    value = row.get(field, row.get("late_h"))
                    if isinstance(value, bool) or not isinstance(value, (int, float)) \
                            or value <= 0:
                        raise ValueError(f"{host}:{scope}:{timer}: {field} must be > 0 h")
    for host, scopes in (table.get("failed_not_watched") or {}).items():
        for scope, rows in (scopes or {}).items():
            for unit, why in rows.items():
                if not str(why or "").strip():
                    raise ValueError(f"failed_not_watched {host}:{scope}:{unit}: no why")
    return table


def _row(table: Mapping[str, Any], host: str, scope: str, timer: str
         ) -> Optional[Mapping[str, Any]]:
    for name in (host, "*"):
        row = (((table.get("timers") or {}).get(name) or {}).get(scope) or {}).get(timer)
        if row is not None:
            return row
    return None


def _not_watched_failed(table: Mapping[str, Any], host: str, scope: str, unit: str) -> bool:
    return any(unit in (((table.get("failed_not_watched") or {}).get(name) or {})
                        .get(scope) or {}) for name in (host, "*"))


# ---- reading one run ---------------------------------------------------------------------

def _unix(stamp: Any) -> Optional[datetime]:
    if not isinstance(stamp, str) or not stamp.startswith("@"):
        return None
    try:
        value = int(stamp[1:])
    except ValueError:
        return None
    return datetime.fromtimestamp(value, timezone.utc) if value > 0 else None


def _iso(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(stamp: Any) -> Optional[datetime]:
    if not isinstance(stamp, str) or not stamp:
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None


def last_run(service: Mapping[str, str]) -> Optional[tuple[str, datetime, str]]:
    """(outcome, when, why) of the newest finished run: ``success``, ``skipped`` or
    ``failed``; None while it runs or before any run."""
    if service.get("ActiveState") in RUNNING:
        return None
    result = service.get("Result", "")
    ended = _unix(service.get("ExecMainExitTimestamp"))
    left = _unix(service.get("InactiveEnterTimestamp"))
    checked = _unix(service.get("ConditionTimestamp"))
    if result == "exec-condition" or service.get("ConditionResult") == "no":
        when = max((t for t in (checked, left) if t is not None), default=None)
        kind = "ExecCondition (load or disk)" if result == "exec-condition" \
            else "start condition"
        return ("skipped", when, f"skipped by its {kind}") if when else None
    if result == "success" and ended is not None and (left is None or ended >= left
                                                      - timedelta(seconds=5)):
        status = service.get("ExecMainStatus", "")
        if status == "0":
            return "success", ended, ""
        return "skipped", ended, (f"ended with exit {status}, which its unit counts as "
                                  "success: its own did-not-run")
    if result and result != "success":
        when = left or ended
        return ("failed", when, f"last run failed ({result})") if when else None
    return None


# ---- checks ------------------------------------------------------------------------------

def _span(hours: float) -> str:
    return f"{round(hours * 60)} min" if hours < 2 else (
        f"{hours:.1f} h" if hours < 48 else f"{hours / 24:.1f} days")


UNIT_OK_DIR = "unit-ok"
_SAFE_UNIT = re.compile(r"^[A-Za-z0-9@._-]{1,128}$")


def record_unit_ok(state_dir: Path | str | None, unit: str,
                   now: Optional[datetime] = None) -> None:
    """Record a verified clean completion (exit 0) for ``unit`` under
    ``<state_dir>/ops-alarms/unit-ok/<unit>``.

    Systemd clears ``ExecMainExitTimestamp`` and sets ``Result=exec-condition`` as soon as a
    timer's next tick is skipped by ``ExecCondition`` (which can happen 1 s after a long run
    finishes), wiping ``Result=success`` before the 5-minute alarm poll runs. Calling this
    immediately before a clean exit 0 lets ``timer_checks`` observe real completions without
    missing them between polls; crashed, failed, or skipped runs never reach this call."""
    if not state_dir or not _SAFE_UNIT.match(unit or ""):
        return
    when = now or datetime.now(timezone.utc)
    try:
        folder = Path(state_dir) / "ops-alarms" / UNIT_OK_DIR
        folder.mkdir(parents=True, exist_ok=True)
        dest = folder / unit
        tmp = folder / f".{unit}.{os.getpid()}.tmp"
        tmp.write_text(_iso(when) + "\n", encoding="utf-8")
        os.replace(tmp, dest)
    except OSError:
        pass


def load_unit_ok(state_dir: Optional[Path]) -> dict[str, datetime]:
    """Read verified clean-completion timestamps written by ``record_unit_ok``."""
    if state_dir is None:
        return {}
    folder = Path(state_dir) / "ops-alarms" / UNIT_OK_DIR
    if not folder.is_dir():
        return {}
    out: dict[str, datetime] = {}
    try:
        entries = list(folder.iterdir())
    except OSError:
        return {}
    for entry in entries:
        if entry.name.startswith(".") or not _SAFE_UNIT.match(entry.name):
            continue
        try:
            ts = _parse(entry.read_text(encoding="utf-8").strip())
        except OSError:
            continue
        if ts is not None:
            out[entry.name] = ts
    return out


def timer_checks(host: str, units: Mapping[str, Sequence[Mapping[str, str]]],
                 table: Mapping[str, Any], runs: dict[str, Any], now: datetime,
                 *, unit_ok: Optional[Mapping[str, datetime]] = None
                 ) -> list[Check]:
    """The timer checks of one host's reading; ``runs`` (the alarm state's
    ``timer_runs``) is updated in place."""
    out: list[Check] = []
    for scope in SCOPES:
        by_id = {u["Id"]: u for u in units.get(scope) or ()}
        for timer in sorted(i for i in by_id if i.endswith(".timer")):
            t = by_id[timer]
            if t.get("LoadState") != "loaded" or t.get("ActiveState") != "active":
                continue   # not scheduled (stopped or disabled): nothing to expect
            name = f"{host}:{scope}:{timer}"
            row = _row(table, host, scope, timer)
            if row is None:
                out.append(_check(f"timer_unlisted:{name}", None, 0, True, "",
                                  f"{timer} on {host} ({scope}) has no expected interval "
                                  "in deploy/ops/expected-intervals.json: add a row"))
                continue
            if row.get("watch") is False:
                continue
            service_id = t.get("Unit", "")
            service = by_id.get(service_id, {})
            seen = runs.setdefault(name, {"seen_at": _iso(now)})
            seen["checked_at"] = _iso(now)
            run = last_run(service) if service else None
            # Verified clean completion recorded directly by the unit before exit 0:
            # advances ok_at even when a later ExecCondition skip cleared systemd's
            # Result=success before this 5-minute poll, unless the unit failed at/after it.
            ok_stamp = (unit_ok or {}).get(service_id) if scope == "system" else None
            if ok_stamp is not None and ok_stamp <= now + timedelta(minutes=5):
                failed_after = (
                    service.get("ActiveState") == "failed"
                    or (run is not None and run[0] == "failed" and run[1] >= ok_stamp)
                )
                prev_ok = _parse(seen.get("ok_at"))
                if not failed_after and (prev_ok is None or ok_stamp > prev_ok):
                    seen["ok_at"] = _iso(ok_stamp)
                    seen["failed"] = None
                    prev_skip = _parse(seen.get("skip_since"))
                    if prev_skip is None or prev_skip <= ok_stamp:
                        seen.update(skips=0, skip_since=None, skip_why=None)
            if run is not None:
                kind, when, why = run
                newer = _parse(seen.get("last_end"))
                if newer is None or when > newer:
                    seen["last_end"] = _iso(when)
                    cur_ok = _parse(seen.get("ok_at"))
                    if kind == "success":
                        seen.update(ok_at=_iso(when), skips=0, skip_since=None,
                                    skip_why=None, failed=None)
                    elif kind == "skipped":
                        if cur_ok is None or when > cur_ok:
                            seen["skips"] = int(seen.get("skips") or 0) + 1
                            seen["skip_since"] = seen.get("skip_since") or _iso(when)
                            seen["skip_why"] = why
                    else:
                        seen["failed"] = why
            ok_at = _parse(seen.get("ok_at"))
            since = ok_at or _parse(seen.get("seen_at")) or now
            age = (now - since).total_seconds() / 3600
            late_h = float(row["late_h"])
            skip_h = float(row.get("skip_h") or late_h)
            reason = []
            skip_since = _parse(seen.get("skip_since"))
            if skip_since is not None:
                reason.append(f"{seen.get('skip_why')}: {seen.get('skips')} skips seen since "
                              f"{ops_notify.et(skip_since)}")
            if seen.get("failed"):
                reason.append(str(seen["failed"]))
            if service.get("ActiveState") in RUNNING:
                reason.append("running now")
            head = (f"{timer} on {host} ({scope}): no successful run for {_span(age)}"
                    if ok_at else
                    f"{timer} on {host} ({scope}): no successful run seen since the alarms "
                    f"started watching it {_span(age)} ago")
            late = age > late_h
            out.append(_check(f"timer_late:{name}", round(age, 2), late_h, late, "h",
                              f"{head} (expected within {_span(late_h)})"
                              + (f"; {'; '.join(reason)}" if reason else "")))
            out[-1]["level"] = "high"
            skipped_h = (now - skip_since).total_seconds() / 3600 if skip_since else 0.0
            out.append(_check(f"timer_skipped:{name}", round(skipped_h, 2), skip_h,
                              bool(skip_since) and skipped_h > skip_h and not late, "h",
                              f"{timer} on {host} ({scope}): {seen.get('skip_why')} on every "
                              f"run since {ops_notify.et(skip_since)} ({seen.get('skips')} "
                              f"skips seen, over {_span(skip_h)})" if skip_since else ""))
            out[-1]["level"] = "warning"
    return out


def failed_unit_checks(host: str, units: Mapping[str, Sequence[Mapping[str, str]]],
                       table: Mapping[str, Any], reported: Callable[[str, str], bool]
                       ) -> list[Check]:
    """One check per template (or plain unit) with failed units; ``reported(scope, id)``
    leaves out what another check already names (the box's plx units)."""
    groups: dict[str, list[str]] = {}
    for scope in SCOPES:
        for u in units.get(scope) or ():
            uid = u["Id"]
            if u.get("ActiveState") != "failed" or u.get("Transient") == "yes" \
                    or reported(scope, uid) or _not_watched_failed(table, host, scope, uid):
                continue
            key = ops_notify.unit_key(uid, scope).split(":")[-1]
            groups.setdefault(f"unit_failed:{host}:{scope}:{key}", []).append(
                f"{uid} ({u.get('Result') or 'no reason given'})")
    out = []
    for name, members in sorted(groups.items()):
        out.append(_check(name, len(members), 0, True, "units",
                          f"on {host}: " + ", ".join(sorted(members))))
        out[-1]["level"] = "high"
    return out


def spark_checks(health: Optional[Mapping[str, Any]], table: Mapping[str, Any],
                 runs: dict[str, Any], now: datetime) -> list[Check]:
    """The Sparks' checks from ``spark_worker``'s health file (None: too old or absent:
    nothing read, so nothing opens and nothing closes)."""
    if health is None:
        return [_check("units_seen:sparks", None, 0, None, "",
                       "the Spark health file is missing or older than 30 min")]
    out: list[Check] = []
    for host, found in sorted((health.get("hosts") or {}).items()):
        if not isinstance(found, Mapping):
            continue
        reachable = found.get("reachable") is True
        out.append(_check(f"spark_unreachable:{host}", None, 0, not reachable, "",
                          f"{host} did not answer the health probe "
                          f"({', '.join(found.get('problems') or []) or 'no reason'})"
                          if not reachable else ""))
        out[-1]["level"] = "high"
        units = found.get("units")
        if not reachable:
            out.append(_check(f"units_seen:{host}", None, 0, None, "", "unreachable"))
            continue
        if not isinstance(units, Mapping):
            why = str(found.get("units_error") or "no unit reading")
            out.append(_check(f"units_unread:{host}", None, 0, True, "",
                              f"{host}: its units could not be read ({why})"))
            out[-1]["level"] = "warning"
            out.append(_check(f"units_seen:{host}", None, 0, None, "", why))
            continue
        out.append(_check(f"units_unread:{host}", None, 0, False, "", ""))
        out.append(_check(f"units_seen:{host}", None, 0, False, "", ""))
        out += timer_checks(host, units, table, runs, now)
        out += failed_unit_checks(host, units, table, lambda s, u: False)
    return out


def box_checks(snapshot: Callable[[], str], table: Mapping[str, Any], runs: dict[str, Any],
               now: datetime, *, unit_ok: Optional[Mapping[str, datetime]] = None
               ) -> list[Check]:
    """The box's timers and its failed units other than ``plx-*`` (``unit:`` has those)."""
    try:
        units = parse_snapshot(snapshot())
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return [_check(f"units_seen:{BOX}", None, 0, None, "",
                       f"unit probe unreadable ({type(exc).__name__})")]
    out = [_check(f"units_seen:{BOX}", None, 0, False, "", "")]
    out += timer_checks(BOX, units, table, runs, now, unit_ok=unit_ok)
    out += failed_unit_checks(BOX, units, table, lambda s, u: u.startswith("plx-"))
    return out


def all_checks(state: Path, now: datetime, environ: Mapping[str, str],
               snapshot: Callable[[], str], held: Optional[dict[str, Any]],
               health: Callable[[Path, datetime], Optional[Mapping[str, Any]]]
               ) -> list[Check]:
    try:
        table = load_table(environ)
    except (OSError, ValueError) as exc:
        detail = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        return [_check("timer_table", None, 0, True, "",
                       f"deploy/ops/expected-intervals.json unreadable: {detail}"[:300]),
                _check(f"units_seen:{BOX}", None, 0, None, "", "no table")]
    runs = (held if held is not None else {}).setdefault("timer_runs", {})
    out = [_check("timer_table", None, 0, False, "", "")]
    out += box_checks(snapshot, table, runs, now, unit_ok=load_unit_ok(state))
    out += spark_checks(health(state, now), table, runs, now)
    keep = now - timedelta(days=14)   # timers gone for two weeks: forgotten
    for name in [n for n, r in runs.items()
                 if (_parse(r.get("checked_at")) or now) < keep]:
        runs.pop(name)
    return out


def covered(key: str, by_name: Mapping[str, Check]) -> Optional[bool]:
    """For ``ops_alarms._covered``: a key of this module absent this pass recovers only when
    its host's units were read; None for a key that is not this module's."""
    if key.startswith(("timer_late:", "timer_skipped:", "timer_unlisted:", "unit_failed:",
                       "units_unread:")):
        host = key.split(":")[1]
        seen = by_name.get(f"units_seen:{host}") or by_name.get("units_seen:sparks")
        return bool(seen) and seen.get("state") == "ok"
    if key.startswith("spark_unreachable:"):
        return "units_seen:sparks" not in by_name
    if key.startswith(("standby:", "standby_missing:")):
        return (by_name.get("standby") or {}).get("state") == "ok"
    return None


# ---- standby slots -----------------------------------------------------------------------

SLOTS_SQL = ("SELECT slot_name, active, wal_status, "
             "pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn)::bigint "
             "FROM pg_replication_slots WHERE slot_type = 'physical' ORDER BY slot_name")


def standby_read(dsn: str) -> dict[str, Any]:
    """The box's physical slots, the WAL budget's pause line and the slot cap."""
    import psycopg  # optional
    from operating.pg import wal_budget
    with psycopg.connect(dsn, connect_timeout=5, autocommit=True) as conn:
        if conn.execute("SELECT pg_is_in_recovery()").fetchone()[0]:
            return {"recovery": True, "slots": [], "missing": []}
        slots = [{"slot": str(n), "active": bool(a), "wal_status": w,
                  "behind": None if b is None else int(b)}
                 for n, a, w, b in conn.execute(SLOTS_SQL).fetchall()]
        missing = wal_budget.missing_slots(conn, wal_budget.expected_slots())
        cap = wal_budget.slot_cap_bytes(conn)
    return {"recovery": False, "slots": slots, "missing": missing, "cap": cap,
            "pause": wal_budget.thresholds()[0]}


def standby_checks(found: Mapping[str, Any]) -> list[Check]:
    gb = 1024 ** 3
    out = [_check("standby", len(found.get("slots") or ()), 0, False, "slots", "")]
    pause, cap = int(found.get("pause") or 8 * gb), found.get("cap")
    for slot in found.get("slots") or ():
        behind, status = slot.get("behind"), slot.get("wal_status")
        held = "" if behind is None else f"{behind / gb:.1f} GB of WAL held back"
        level, why = None, ""
        if status == "lost":
            level, why = "critical", ("lost: its standby must be re-seeded from a new base "
                                      "backup")
        elif behind is None:
            level, why = "warning", "never used: no standby or archive has connected to it"
        elif cap and behind >= cap * 3 / 4:
            level, why = "critical", (f"{held}, near the {cap / gb:.0f} GB slot cap: past "
                                      "it the slot is lost and the standby must be re-seeded")
        elif behind >= pause:
            level, why = "high", (f"{held}, past the WAL budget's {pause / gb:.0f} GB pause "
                                  "line" + ("" if slot.get("active") else "; not connected"))
        elif not slot.get("active"):
            level, why = "warning", f"not connected ({held})"
        out.append(_check(f"standby:{slot['slot']}", None if behind is None
                          else round(behind / gb, 2), pause / gb, level is not None, "GB",
                          f"slot {slot['slot']}: {why}" if why else ""))
        if level:
            out[-1]["level"] = level
    for slot in found.get("missing") or ():
        out.append(_check(f"standby_missing:{slot}", None, 0, True, "",
                          f"slot {slot} (PLX_WAL_STANDBY_SLOTS) is gone: its standby or "
                          "archive no longer receives WAL"))
        out[-1]["level"] = "critical"
    return out


def _cli(argv: Optional[Sequence[str]] = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python3 -m operating.ops_alarms_timers")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("record-ok")
    r.add_argument("--state-dir", required=True)
    r.add_argument("--unit", required=True)
    args = ap.parse_args(argv)
    if args.cmd == "record-ok":
        record_unit_ok(args.state_dir, args.unit)
    return 0


if __name__ == "__main__":
    sys.exit(_cli())
