"""``capture_newest:<source>``: every captured source, judged against its own measured history.

12-11..12-15 SharePoint capture stored ~10,000 new file versions a day, then 28, and nothing
paged for four days: the old check compared the newest *stored* row with a hand-set bound
per source (4-24 h), and a trickle of re-walked old files kept that row fresh. Here each
source is read the same way, from its capture store (never a file's mtime, which moves when
nothing new is captured):

* **stored**: new records the capture stored per hour (a version row is written only when an
  item is new or changed; the Portal mirror's captures count their new and changed keys);
* **own**: the same records by the item's own time (mail's received time, a file's or list
  item's last modified time, a chat message's, a calendar event's, a Mission Control
  event's), where the source gives one (:data:`SOURCES`); a re-walk storing old items moves
  ``stored`` but never ``own``.

Each pass reads only the rows stored since the last pass (an id cursor per store, kept in
``<alarm dir>/freshness.json``; a row still being written, as a Portal mirror capture until
it ends, is counted once it is done) and keeps :data:`WINDOW_DAYS` of hourly counts. A
first read starts at the window's start and goes on over several passes
(:data:`READ_SECONDS` each; ``python3 -m operating.ops_alarms_freshness show --state-dir S
--seconds 0`` reads it in one go); meanwhile each source is judged provisionally from its
store as a whole (the last 24 h stored against the same 24 h a week ago: a breach under
half, else unknown, never ok). Nothing is judged by a fixed per-source bound. From the
source's own weeks:

* **silent** (its own items, then anything stored): the hours since the newest item. Each
  hour of the week has the share of past weeks that hour held an item (``p``, smoothed
  toward the source's share of all hours, never certain); a run of empty hours as
  unlikely as :data:`ALPHA` under those shares is a breach. Busy weekday hours count, a
  quiet weekend or night barely does. Own items are judged up to the newest stored row
  (what the capture has looked at), stored rows up to now.
* **dipped**: the last 24 hours stored fewer new records than the same 24 hours of every
  past week (at least :data:`WEEKDAY_WEEKS`), by more than counting noise, for
  :data:`DIP_HOURS` running.
* **collapsed**: the last 24 hours brought fewer new records than the source's quiet
  days (the quietest twentieth of every earlier 24 h window), scaled down again by how far
  those sit under a typical one (``quiet * quiet / median``, at least half the quiet day);
  never when a quiet day held nothing.

A dip or collapse keeps the levels it was judged by until the source is back at them. A
source whose lower volume is its new normal gets an **accepted baseline**
(``python3 -m operating.ops_alarms_freshness accept --state-dir S --source X --by WHO
--why WHY``, one line appended to :data:`ACCEPT_FILE`, named in every line of its check):
its volume is judged only from then on, against half the accepted day until those weeks
are long enough. A pause stops a check for a while; an accepted baseline changes what it
compares with.

``target`` is the derived bound: the hours from the newest item until silence would page.
A source with under :data:`MIN_WEEKS` weeks of history or a store that cannot be read is
``unknown`` with the reason. Holidays are not known to it: a quiet holiday can page (pause
it: ``ops_alarms pause``).
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import time
from typing import Any, Callable, Mapping, Optional, Sequence

NAME = "capture_newest"
STATE_FILE = "freshness.json"
SCHEMA = "plx-freshness/v1"
WINDOW_DAYS = 42          # hourly counts kept: six weeks of each hour of the week
MIN_WEEKS = 2             # past weeks a judgement needs
ALPHA = 1e-4              # how unlikely a silence must be under the source's own weeks
QUIET_SHARE = 20          # the quiet day of a source's history: its quietest twentieth
DIP_HOURS = 6             # a day under every same weekday of its weeks this long is a dip
WEEKDAY_WEEKS = 3         # past same weekdays a dip needs
ACCEPT_FILE = "freshness-accepted.jsonl"   # each source's accepted baselines, appended
READ_SECONDS = 10.0       # reading per store per pass (a first read goes on next pass)
CHUNK = 20000             # ids per read statement
HOUR = 3600

_OWN_TEAMS = ("coalesce(json_extract(payload, '$.row.last_modified'), "
              "json_extract(payload, '$.row.last_activity_at'), "
              "json_extract(payload, '$.row.created_at'))")


@dataclass(frozen=True)
class Scan:
    """One capture store read by id: ``fields`` are SQL over its table (``own`` time or
    NULL, a ``key`` the classifier reads, ``weight``); ``classify(key, ctx)`` names the
    source a row belongs to (None: no source of ours)."""
    name: str
    path: Callable[[Path], Path]
    table: str
    id_col: str
    stored: str
    own: str
    key: str
    weight: str
    classify: Callable[[Any, Mapping[str, Any]], Optional[str]]
    where: str = ""
    # ids of rows still being written (counted once they are done, never before)
    unsettled: str = ""


def _sharepoint_class(drive: Any, ctx: Mapping[str, Any]) -> str:
    return "onedrive" if drive in ctx.get("personal", ()) else "sharepoint"


def _meetings_class(kind: Any, _ctx: Mapping[str, Any]) -> Optional[str]:
    return {"calendar_event": "calendar", "planner_task": "planner",
            "meeting_transcript": "transcripts"}.get(kind)


def _mirror_class(relation: Any, ctx: Mapping[str, Any]) -> str:
    from .ops_health import CARRIED_LINEAGE
    lineage = ctx["lineage"](relation)
    return next((name for name, wanted in CARRIED_LINEAGE.items() if lineage == wanted),
                "portal")


def _store(*parts: str) -> Callable[[Path], Path]:
    return lambda state: state.joinpath(*parts)


def _host_store(family: str) -> Callable[[Path], Path]:
    def path(state: Path) -> Path:
        from .host import state_capture_paths
        return Path(state_capture_paths(state)[family])
    return path


def _mirror(state: Path) -> Path:
    from .ops_health import MIRROR_PATH
    return state / MIRROR_PATH


def _one(name: str) -> Callable[[Any, Mapping[str, Any]], str]:
    return lambda _key, _ctx: name


SCANS: tuple[Scan, ...] = (
    Scan("mail", _host_store("graph_mail"), "messages", "version_id", "recorded_at",
         "json_extract(record, '$.received_at')", "NULL", "1", _one("mail")),
    Scan("teams", _host_store("teams"), "versions", "capture_id", "recorded_at", _OWN_TEAMS,
         "NULL", "1", _one("teams")),
    # planner tasks carry no change time (created_at only): judged by what was stored
    Scan("meetings", _host_store("meetings"), "versions", "capture_id", "recorded_at",
         "CASE kind WHEN 'calendar_event' THEN json_extract(payload, '$.row.last_modified') "
         "WHEN 'meeting_transcript' THEN json_extract(payload, '$.row.created_at') END",
         "kind", "1", _meetings_class),
    Scan("sharepoint", _host_store("sharepoint"), "items", "version_id", "recorded_at",
         "json_extract(record, '$.last_modified')", "drive_id", "1", _sharepoint_class),
    Scan("sharepoint_lists", _store("sharepoint-list-capture", "capture.db"), "versions",
         "capture_id", "recorded_at", "json_extract(payload, '$.row.lastModifiedDateTime')",
         "NULL", "1", _one("sharepoint_lists")),
    # Business Central rows carry no change time of their own: judged by what was stored
    Scan("bc", _host_store("bc"), "versions", "capture_id", "recorded_at", "NULL", "NULL", "1",
         _one("bc")),
    Scan("mc", _host_store("mission_control"), "versions", "capture_id", "recorded_at",
         "coalesce(json_extract(payload, '$.row.ts'), json_extract(payload, '$.row.decidedAt'), "
         "json_extract(payload, '$.row.requestedAt'))", "NULL", "1", _one("mc")),
    Scan("org", _store("org-capture", "capture.db"), "versions", "capture_id", "recorded_at",
         "NULL", "NULL", "1", _one("org")),
    # the Portal mirror: a capture that brought new or changed keys, by its relation's lineage;
    Scan("mirror", _mirror, "capture", "capture_id", "finished_at", "NULL", "relation",
         "keys_new + keys_changed", _mirror_class, "keys_new + keys_changed > 0",
         # a capture row is written when it starts and finished (time, keys) when it ends
         "SELECT capture_id FROM capture_state WHERE state = 'in_progress'"),
)
# source -> (its store's scan, the host ledger source that must be configured for it, or
# None: judged wherever its store exists)
SOURCES: dict[str, tuple[str, Optional[str]]] = {
    "mail": ("mail", "mail"), "teams": ("teams", "teams"),
    "calendar": ("meetings", "meetings"), "planner": ("meetings", "meetings"),
    "transcripts": ("meetings", "meetings"),
    "sharepoint": ("sharepoint", "sharepoint"), "onedrive": ("sharepoint", "sharepoint"),
    "sharepoint_lists": ("sharepoint_lists", "sharepoint_lists"),
    "bc": ("bc", "bc"), "mc": ("mc", "mc"), "org": ("org", None),
    "portal": ("mirror", "portal"), "sage": ("mirror", "portal"),
    "filemaker": ("mirror", "portal"),
}
WORDS = {"mail": "newest mail received", "teams": "newest message",
         "calendar": "newest calendar change", "transcripts": "newest transcript",
         "sharepoint": "newest file change", "onedrive": "newest OneDrive file change",
         "sharepoint_lists": "newest list item change", "mc": "newest Mission Control event"}


def _parse(stamp: Any) -> Optional[datetime]:
    if not isinstance(stamp, str) or len(stamp) < 10:
        return None
    try:
        got = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return got if got.tzinfo else got.replace(tzinfo=timezone.utc)


def _hour(when: datetime) -> int:
    return int(when.timestamp() // HOUR)


def _iso(hour_or_time: Any) -> Optional[str]:
    if hour_or_time is None:
        return None
    when = (datetime.fromtimestamp(hour_or_time * HOUR, timezone.utc)
            if isinstance(hour_or_time, int) else hour_or_time)
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------------ reading

def _connect(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)


def _first_id_at(conn: sqlite3.Connection, scan: Scan, since: datetime) -> int:
    """The first id stored at or after ``since`` (ids grow with stored time)."""
    lo, hi = conn.execute(f"SELECT min({scan.id_col}), max({scan.id_col}) "
                          f"FROM {scan.table}").fetchone()
    if lo is None:
        return 0
    want = since.strftime("%Y-%m-%dT%H:%M:%S")
    while lo < hi:
        mid = (lo + hi) // 2
        row = conn.execute(f"SELECT {scan.id_col}, {scan.stored} FROM {scan.table} "
                           f"WHERE {scan.id_col} >= ? ORDER BY {scan.id_col} LIMIT 1",
                           (mid,)).fetchone()
        if row is None or str(row[1]) >= want:
            hi = mid
        else:
            lo = row[0] + 1
    return lo


def _context(scan: Scan, conn: sqlite3.Connection) -> dict[str, Any]:
    if scan.name == "sharepoint":
        try:
            return {"personal": {r[0] for r in conn.execute(
                "SELECT drive_id FROM planned_libraries WHERE personal = 1")}}
        except sqlite3.Error:
            return {"personal": set()}
    if scan.name == "mirror":
        from integrations.source_mirror import load_ingest_config
        from .ops_health import _relation_lineage
        rules = list(load_ingest_config().get("lineage_rules") or [])
        seen: dict[str, Optional[str]] = {}

        def lineage(relation: str) -> Optional[str]:
            if relation not in seen:
                seen[relation] = _relation_lineage(relation, rules)
            return seen[relation]
        return {"lineage": lineage}
    return {}


def _add(series: dict[str, int], hour: int, n: int) -> None:
    key = str(hour)
    series[key] = series.get(key, 0) + n


def read_scan(state: Path, scan: Scan, held: dict[str, Any], sources: dict[str, Any],
              now: datetime, seconds: float) -> None:
    """Read ``scan``'s rows past its cursor into ``sources`` (hourly counts per source),
    for at most ``seconds`` (0: to the end). Sets ``held["error"]`` on an unreadable store
    and ``held["behind"]`` (ids left) while it has not reached the end."""
    path = scan.path(state)
    held.pop("error", None)
    if not path.is_file():
        held["error"] = "no capture store"
        return
    start = time.monotonic()
    floor = _hour(now - timedelta(days=WINDOW_DAYS))
    try:
        conn = _connect(path)
        try:
            top = conn.execute(f"SELECT max({scan.id_col}) FROM {scan.table}").fetchone()[0] or 0
            # a store rebuilt under the same name is read again from the window's start: a
            # cursor past its end reads nothing for ever, and renumbered ids put another row
            # at the cursor's own id. Only that row is compared: stored times are not in id
            # order everywhere (a mirror capture's id is its start, its time its finish), and
            # comparing the newest row under the cursor re-read the whole mirror window on
            # most passes (12-15: a 35-41 s pass)
            if "cursor" in held:
                mark = held.get("cursor_mark")
                same = conn.execute(f"SELECT {scan.stored} FROM {scan.table} WHERE "
                                    f"{scan.id_col} = ?", (mark[0],)).fetchone() if mark else None
                if top < int(held["cursor"]) or (same is not None and str(same[0]) != mark[1]):
                    held.clear()
                    for name in [n for n, (sc, _) in SOURCES.items() if sc == scan.name]:
                        sources.pop(name, None)
            if "cursor" not in held or held.get("window_days") != WINDOW_DAYS:
                held["cursor"] = _first_id_at(conn, scan, now - timedelta(days=WINDOW_DAYS)) - 1
                held["window_days"] = WINDOW_DAYS
            ctx = _context(scan, conn)
            where = f" AND ({scan.where})" if scan.where else ""
            cursor = int(held["cursor"])
            busy = ({r[0] for r in conn.execute(scan.unsettled)} if scan.unsettled
                    else set())
            pending = [i for i in held.get("pending", []) if i not in busy]
            fields = f"{scan.stored}, {scan.own}, {scan.key}, {scan.weight}"
            done_rows = conn.execute(
                f"SELECT {fields} FROM {scan.table} WHERE {scan.id_col} IN "
                f"({', '.join('?' * len(pending))}){where}", pending).fetchall() \
                if pending else []
            held["pending"] = [i for i in held.get("pending", []) if i in busy]
            first_chunk = True
            while cursor < top or first_chunk:
                upto = min(top, cursor + CHUNK)
                # the whole chunk first: a read that fails part way adds nothing, and the
                # cursor stays before it
                rows = conn.execute(
                    f"SELECT {fields}, {scan.id_col} FROM {scan.table} WHERE "
                    f"{scan.id_col} > ? AND {scan.id_col} <= ?{where}",
                    (cursor, upto)).fetchall() if cursor < top else []
                held["pending"] += sorted(i for i in busy if cursor < i <= upto)
                rows = [r[:4] for r in rows if r[4] not in busy]
                if first_chunk:
                    rows, first_chunk = done_rows + rows, False
                for stored, own, key, weight in rows:
                    source = scan.classify(key, ctx)
                    at = _parse(stored)
                    if source is None or at is None or not weight:
                        continue
                    got = sources.setdefault(source, {"stored": {}, "own": {}})
                    h = _hour(at)
                    if h >= floor:
                        _add(got["stored"], h, int(weight))
                        got["first_hour"] = min(got.get("first_hour", h), h)
                    got["newest_stored"] = max(got.get("newest_stored") or "", _iso(at))
                    when = _parse(own)
                    if when is not None and when <= now + timedelta(hours=1):
                        oh = _hour(when)
                        if oh >= floor:
                            _add(got["own"], oh, int(weight))
                        got["newest_own"] = max(got.get("newest_own") or "", _iso(when))
                cursor = upto
                held["cursor"] = cursor
                # the newest settled row at or under the cursor marks it (a row still
                # being written changes)
                last = next((r for r in conn.execute(
                    f"SELECT {scan.id_col}, {scan.stored} FROM {scan.table} WHERE "
                    f"{scan.id_col} <= ? ORDER BY {scan.id_col} DESC LIMIT ?",
                    (cursor, len(busy) + 1)) if r[0] not in busy), None)
                if last is not None:
                    held["cursor_mark"] = [last[0], str(last[1])]
                if seconds and time.monotonic() - start > seconds:
                    break   # the rest next pass (one chunk at least each time)
            held["cursor"] = cursor
            held["behind"] = top - cursor
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError, ImportError) as exc:
        held["error"] = f"store unreadable ({type(exc).__name__}: {str(exc)[:80]})"


def update(state: Path, cache: Path, now: datetime, scans: Sequence[str],
           seconds: float = READ_SECONDS) -> dict[str, Any]:
    """The cache with every named scan read past its cursor and hours older than the
    window dropped (:func:`save` keeps it)."""
    try:
        held = json.loads(cache.read_text())
        if held.get("schema") != SCHEMA:
            held = {}
    except (OSError, ValueError):
        held = {}
    held.setdefault("schema", SCHEMA)
    reads, sources = held.setdefault("scans", {}), held.setdefault("sources", {})
    for scan in SCANS:
        if scan.name in scans:
            read_scan(state, scan, reads.setdefault(scan.name, {}), sources, now, seconds)
    floor = _hour(now - timedelta(days=WINDOW_DAYS))
    for got in sources.values():
        for series in ("stored", "own"):
            got[series] = {k: v for k, v in (got.get(series) or {}).items()
                           if int(k) >= floor}
        if "first_hour" in got:
            got["first_hour"] = max(int(got["first_hour"]), floor)
    held["updated_at"] = _iso(now)
    return held


def save(cache: Path, held: Mapping[str, Any]) -> None:
    cache.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache.with_name(cache.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(held, handle, sort_keys=True)
    os.replace(tmp, cache)


# ------------------------------------------------------------------ judging

def _occupancy(series: Mapping[str, int], hour: int, start: int, base: float
               ) -> Optional[float]:
    """The share of past weeks whose same hour held an item, smoothed toward ``base`` (the
    share of all the source's history hours that held one: a source busy every hour
    leans busy, a source that wrote four hours in six weeks leans quiet); None under
    :data:`MIN_WEEKS` weeks of history."""
    weeks = [hour - 168 * j for j in range(1, WINDOW_DAYS // 7 + 1) if hour - 168 * j >= start]
    if len(weeks) < MIN_WEEKS:
        return None
    seen = sum(1 for h in weeks if series.get(str(h), 0) > 0)
    # two made-up weeks: one at the source's base rate, one empty, so no hour is ever
    # certain (a source busy every hour of six weeks still waits several empty hours)
    return (seen + base) / (len(weeks) + 2)


def base_rate(series: Mapping[str, int], start: int, end: int) -> float:
    """The share of the hours ``start`` .. ``end`` (exclusive) that held an item."""
    hours = max(1, end - start)
    return sum(1 for h, n in series.items() if n > 0 and start <= int(h) < end) / hours


def silence(series: Mapping[str, int], start: int, newest: datetime, until: datetime
            ) -> tuple[float, Optional[float]]:
    """(how likely the whole empty hours between ``newest`` and ``until`` are under the
    source's own weeks, the hours from ``newest`` after which a silence is less likely
    than :data:`ALPHA`; None when no silence within the window would be)."""
    first, last = _hour(newest) + 1, _hour(until)   # the hour ``until`` is in is not over
    base = base_rate(series, start, first)
    empty = lambda h: 1.0 - (_occupancy(series, h, start, base) or 0.0)  # noqa: E731
    chance = math.prod(empty(h) for h in range(first, last))
    running, bound = 1.0, None
    for h in range(first, first + 24 * WINDOW_DAYS):
        running *= empty(h)
        if running < ALPHA:
            bound = round(((h + 1) * HOUR - newest.timestamp()) / HOUR, 1)
            break
    return chance, bound


def recent(series: Mapping[str, int], start: int, now: datetime
           ) -> tuple[int, Optional[float], int, Optional[float]]:
    """(records in the last 24 h, the collapse line, the quiet and the median count of
    every earlier 24 h window of the history, one per hour). The quiet count is the
    window at the 1/:data:`QUIET_SHARE` mark from the bottom; the line is that scaled down
    again by its own distance from the median (``quiet * quiet / median``), and at least
    halved: a day as far under the source's quiet days as those sit under a typical one.
    None under
    :data:`MIN_WEEKS` weeks of history or when the quiet count is 0."""
    end = _hour(now)
    if end - 24 - start < MIN_WEEKS * 168:
        return sum(series.get(str(h), 0) for h in range(end - 24, end)), None, 0, None
    sums = [0]
    for h in range(start, end):
        sums.append(sums[-1] + series.get(str(h), 0))
    windows = sorted(sums[i + 24] - sums[i] for i in range(0, end - 24 - start - 24 + 1))
    n24 = sums[-1] - sums[-25]
    # the quietest twentieth, not the very lowest: a past outage (calendar stored nothing
    # 11-21..11-25) must not make the next one look normal
    low, mid = windows[len(windows) // QUIET_SHARE], windows[len(windows) // 2]
    if low <= 0 or mid <= 0:
        return n24, None, low, mid
    # at least halved whatever the spread: a history without one (the same count every
    # day) would otherwise page one record short
    return n24, min(low * low / mid, low / 2), low, mid


def _span(hours: float) -> str:
    if hours < 1:
        return f"{max(0, round(hours * 60))} min"
    return f"{hours:.1f} h" if hours < 48 else f"{hours / 24:.1f} d"


def weekday_low(series: Mapping[str, int], start: int, now: datetime
                ) -> Optional[tuple[int, float, int]]:
    """(the lowest, the median, how many) of the same 24 h in each past week of the window
    (Friday 4 PM back to Thursday 4 PM against every earlier Friday 4 PM); None under
    :data:`WEEKDAY_WEEKS` of them or when the lowest held nothing."""
    end = _hour(now)
    past = sorted(sum(series.get(str(h), 0) for h in range(e - 24, e))
                  for e in (end - 168 * j for j in range(1, WINDOW_DAYS // 7 + 1))
                  if e - 24 >= start)
    if len(past) < WEEKDAY_WEEKS or past[0] <= 0:
        return None
    mid = len(past) // 2
    return past[0], (past[mid] if len(past) % 2 else (past[mid - 1] + past[mid]) / 2), len(past)


def collapse(got: dict[str, Any], stored: Mapping[str, int], start: int, now: datetime
             ) -> tuple[bool, int, Optional[float], int, Optional[float]]:
    """(collapsed, records in the last 24 h, line, quiet, typical) at ``now``, by either of:

    * a dip: the last 24 h under the same 24 h of every past week (at least
      :data:`WEEKDAY_WEEKS`), by more than counting noise, for :data:`DIP_HOURS` running
      (12-11 SharePoint: ~2,000 a day against Fridays of 2,620 and more);
    * a collapse: under the source's quiet days scaled again by their own dip
      (:func:`recent`), at once.

    Either keeps the levels it was judged by (``got["hold"]``) until the source is back
    at them: a stall must not become the history it is compared with (OneDrive stored
    ~2,000 a day, then 14 from 12-04; by 12-15 its quiet day was the stall's own 11)."""
    n24, line, low, mid = recent(stored, start, now)
    hold = got.get("hold")
    if hold:
        if n24 >= hold["quiet"]:
            got.pop("hold")
            return False, n24, line, low, mid
        return True, n24, hold["line"], hold["quiet"], hold["typical"]
    if line is not None and n24 < line:
        got.pop("dip_since", None)
        got["hold"] = {"since": _iso(now), "line": line, "quiet": low, "typical": mid,
                       "rule": "collapse"}
        return True, n24, line, low, mid
    week = weekday_low(stored, start, now)
    # under the lowest by more than counting noise (three standard deviations of a count
    # that size): BC writes the same ~6,800 re-aged rows each night, 6,801 is not a dip
    # under 6,803
    if week is not None and n24 < week[0] - 3 * math.sqrt(week[0]):
        since = got.setdefault("dip_since", _iso(now))
        if (now - _parse(since)).total_seconds() >= DIP_HOURS * HOUR:
            got.pop("dip_since")
            got["hold"] = {"since": since, "line": week[0], "quiet": week[0],
                           "typical": week[1], "rule": "dip", "weeks": week[2]}
            return True, n24, week[0], week[0], week[1]
    else:
        got.pop("dip_since", None)
    return False, n24, line, low, mid


def judge(source: str, got: dict[str, Any], now: datetime,
          quiet: Optional[str] = None, accepted: Optional[Mapping[str, Any]] = None
          ) -> dict[str, Any]:
    """The check for one source from its hourly counts. ``quiet``: the source itself was
    read back and has nothing newer (BC: ``ops_alarms.bc_confirmed_quiet``), said in the
    detail; silence is then not a breach. ``accepted``: the source's newest accepted
    baseline (:func:`accept`): its volume is judged only from then on, and against half
    the accepted day until that history is long enough."""
    from .ops_health import _check, _et
    stored, own = got.get("stored") or {}, got.get("own") or {}
    start = int(got.get("first_hour", _hour(now)))
    newest_stored, newest_own = _parse(got.get("newest_stored")), _parse(got.get("newest_own"))
    has_own = newest_own is not None
    newest = newest_own if has_own else newest_stored
    name = f"{NAME}:{source}"
    what = WORDS.get(source, "newest record stored") if has_own else "newest record stored"
    if newest is None:
        found = _check(name, None, None, None, "h", f"{source}: no record captured "
                       f"in {WINDOW_DAYS} days")
        return found | {"level": "high", "source": source}
    age = max(0.0, (now - newest).total_seconds() / 3600)
    weeks = (_hour(now) - start) / 168
    head = f"{source}: {what} {_et(newest, now)} ({_span(age)} ago)"
    if weeks < MIN_WEEKS:
        # unknown by design until the history is long enough: ``judged_from`` says when, so
        # the long-unknown clock (``ops_alarms_unknown``) counts from then, never from a new
        # source's first day (12-17: transcripts, first captured 12-16, "could not judge for
        # 38.9 h" against a 24 h bound while it needed two weeks)
        judged_from = _iso(start + int(MIN_WEEKS * 168))
        found = _check(name, round(age, 1), None, None, "h", head + f"; {weeks:.1f} weeks "
                       f"of history, {MIN_WEEKS} needed to judge (judged from "
                       f"{_et(_parse(judged_from), now)})")
        return found | {"level": "high", "source": source, "newest_at": _iso(newest),
                        "judged_from": judged_from}
    series = own if has_own else stored
    horizon = newest_stored if has_own and newest_stored is not None else now
    chance, bound = silence(series, start, newest, min(horizon, now))
    stored_chance, _ = (silence(stored, start, newest_stored, now) if has_own
                        and newest_stored is not None else (1.0, None))
    vstart, note = start, ""
    if accepted:
        at = _parse(accepted.get("at"))
        vstart = max(start, _hour(at) + 1) if at is not None else start
        for key in ("hold", "dip_since"):   # a stall from before the acceptance is over
            if got.get(key) and _parse(got[key]["since"] if key == "hold" else got[key]) \
                    < at:
                got.pop(key)
        note = (f"; baseline accepted {_et(at, now)} by {accepted.get('by')} "
                f"({accepted.get('why')}), volume judged from then on")
    if "seeded" not in got:   # a first judgement: the window's hours, oldest first
        for at_h in range(vstart + MIN_WEEKS * 168 + 48, _hour(now)):
            collapse(got, stored, vstart, datetime.fromtimestamp(at_h * HOUR, timezone.utc))
        got["seeded"] = True
    collapsed, n24, line, low, mid = collapse(got, stored, vstart, now)
    reasons = []
    level = (accepted or {}).get("level")
    if accepted and line is None and isinstance(level, (int, float)) and level > 0 \
            and n24 < level / 2:
        reasons.append(f"{n24:,} new in 24 h, under half the accepted day ({level:,})")
    if chance < ALPHA:
        reasons.append("silent past its own weeks" + (
            f" (nothing newer though stored until {_et(horizon, now)})" if has_own else ""))
    if stored_chance < ALPHA:
        reasons.append(f"nothing stored since {_et(newest_stored, now)}")
    if collapsed:
        hold = got["hold"]
        since = _et(_parse(hold["since"]), now)
        reasons.append(
            f"{n24:,} new in 24 h, under every same weekday of its last {hold.get('weeks')} "
            f"weeks (lowest {hold['quiet']:,.0f}, typical {hold['typical']:,.0f}) since {since}"
            if hold.get("rule") == "dip" else
            f"{n24:,} new in 24 h, a collapse since {since} (a quiet 24 h of its weeks held "
            f"{low:,.0f}, a typical one {mid:,.0f})")
    if quiet is not None and reasons:   # the source itself has nothing newer: not stale
        reasons, head = [], head + "; " + quiet
    detail = (head + note + (f"; pages after {_span(bound)} of silence" if bound is not None
                      else "; its weeks are too quiet to page on silence")
              + f"; {n24:,} new in 24 h (typical {mid or 0:,.0f}, quiet {low:,.0f}"
              + (f", pages under {line:,.0f})" if line is not None else ")")
              + ("; " + "; ".join(reasons) if reasons else ""))
    found = _check(name, round(age, 1), bound, bool(reasons), "h", detail)
    return found | {"level": "high", "source": source, "newest_at": _iso(newest),
                    "new_24h": n24, "history_weeks": round(weeks, 1)}


def accepted_baselines(path: Path) -> tuple[dict[str, dict[str, Any]], int]:
    """(the newest accepted baseline per source, lines that could not be read)."""
    out: dict[str, dict[str, Any]] = {}
    bad = 0
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        return out, 0
    for line in lines:
        try:
            row = json.loads(line)
            out[str(row["source"])] = row
        except (ValueError, KeyError, TypeError):
            bad += 1
    return out, bad


def accept(alarm_dir: Path, source: str, by: str, why: str, now: datetime) -> dict[str, Any]:
    """Accept ``source``'s volume now as its normal (a capture deliberately reduced): one
    line appended to :data:`ACCEPT_FILE` with who, why and the day's volume. A pause stops
    a check for a while; this changes what it compares with, for good, and says so in
    every line of the check."""
    if source not in SOURCES:
        raise ValueError(f"unknown source {source!r} (one of {', '.join(SOURCES)})")
    if not by.strip() or not why.strip():
        raise ValueError("an accepted baseline needs who (--by) and why (--why)")
    try:
        got = json.loads((alarm_dir / STATE_FILE).read_text())["sources"][source]
        level: Optional[int] = recent(got.get("stored") or {}, int(got["first_hour"]), now)[0]
    except (OSError, ValueError, KeyError, TypeError):
        level = None   # no history read yet: judged from its own new weeks only
    row = {"source": source, "at": _iso(now), "by": by.strip(), "why": why.strip(),
           "level": level}
    alarm_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(alarm_dir / ACCEPT_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o640)
    with os.fdopen(fd, "a") as handle:
        handle.write(json.dumps(row, sort_keys=True) + "\n")
    return row


def provisional(state: Path, scan: Scan, now: datetime) -> Optional[dict[str, Any]]:
    """While a store's history is still being read: records it stored in the last 24 h
    and in the same 24 h a week ago (id ranges, so every source in the store together)
    and its newest stored row. None when the store cannot be read."""
    try:
        conn = _connect(scan.path(state))
        try:
            top, = conn.execute(f"SELECT max({scan.id_col}) FROM {scan.table}").fetchone()
            row = conn.execute(f"SELECT {scan.stored} FROM {scan.table} WHERE "
                               f"{scan.id_col} = ?", (top,)).fetchone()
            day = _first_id_at(conn, scan, now - timedelta(hours=24))
            week = [_first_id_at(conn, scan, now - timedelta(hours=h)) for h in (192, 168)]
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return None
    if top is None:
        return {"day": 0, "week_ago": 0, "newest": None}
    stored_day = str(row[0]) >= (now - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S")
    return {"day": top - day + 1 if stored_day else 0, "week_ago": week[1] - week[0],
            "newest": _parse(row[0])}


def wanted(configured: Sequence[str], state: Path) -> list[str]:
    """The sources judged here: those whose carrier is configured, and the org directory
    wherever its store exists."""
    out = []
    for source, (scan, carrier) in SOURCES.items():
        if carrier is None:
            path = next(s for s in SCANS if s.name == scan).path(state)
            if path.is_file():
                out.append(source)
        elif carrier in configured:
            out.append(source)
    return out


def first_read(state: Path, source: str, read: Mapping[str, Any], now: datetime
               ) -> dict[str, Any]:
    """A source whose history is still being read, judged provisionally from its store as
    a whole (:func:`provisional`): a breach when the last 24 h stored under half the same
    24 h a week ago, or nothing in 24 h after something then; else unknown. Never ok."""
    from .ops_health import _check, _et
    scan = next(s for s in SCANS if s.name == SOURCES[source][0])
    left = f"reading its {WINDOW_DAYS}-day history ({read['behind']:,} records left)"
    quick = provisional(state, scan, now)
    if quick is None:
        found = _check(f"{NAME}:{source}", None, None, None, "h", f"{source}: {left}; "
                       "its store could not be read for a provisional look")
        return found | {"level": "high", "source": source}
    newest = quick["newest"]
    age = None if newest is None else round((now - newest).total_seconds() / 3600, 1)
    low = quick["week_ago"] > 0 and quick["day"] < quick["week_ago"] / 2
    shared = sum(1 for sc, _ in SOURCES.values() if sc == scan.name) > 1
    detail = (f"{source}: {left}; provisional, from the whole {scan.name} store"
              + (" (every source in it)" if shared else "")
              + f": {quick['day']:,} stored in 24 h, {quick['week_ago']:,} in the same 24 h "
              f"a week ago; newest stored {_et(newest, now) if newest else 'none'}"
              + ("; under half of a week ago" if low else ""))
    found = _check(f"{NAME}:{source}", age, None, True if low else None, "h", detail)
    return found | {"level": "high", "source": source, "provisional": True}


def checks(state: Path, cache: Path, now: datetime, configured: Sequence[str],
           quiet: Optional[Callable[[str], Optional[str]]] = None,
           seconds: float = READ_SECONDS) -> list[dict[str, Any]]:
    """One ``capture_newest:<source>`` check per source judged here."""
    from .ops_health import _check
    names = wanted(configured, state)
    scans = sorted({SOURCES[s][0] for s in names})
    held = update(state, cache, now, scans, seconds)
    accepted, unreadable = accepted_baselines(cache.parent / ACCEPT_FILE)
    out = []
    for source in names:
        read = held["scans"].get(SOURCES[source][0], {})
        if read.get("error"):
            out.append(_check(f"{NAME}:{source}", None, None, None, "h",
                              f"{source}: {read['error']}") | {"level": "high",
                                                               "source": source})
            continue
        if read.get("behind"):
            out.append(first_read(state, source, read, now))
            continue
        found = judge(source, held["sources"].setdefault(source, {}), now,
                      quiet(source) if quiet else None, accepted.get(source))
        if unreadable:
            found["detail"] += (f"; {unreadable} line(s) of {ACCEPT_FILE} unreadable "
                                "(not applied)")
        out.append(found)
    try:
        save(cache, held)
    except OSError as exc:   # judged from this pass's read; the next pass reads it again
        for found in out:
            if found["state"] != "unknown":
                found["detail"] += (f"; its history could not be saved "
                                    f"({type(exc).__name__}): read again next pass")
    return out


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    for cmd in ("show",):
        c = sub.add_parser(cmd, help="read past each cursor, judge every source, save")
        c.add_argument("--state-dir", required=True, type=Path)
        c.add_argument("--cache", type=Path, help="default <state>/ops-alarms/freshness.json")
        c.add_argument("--seconds", type=float, default=READ_SECONDS,
                       help="reading per store (0: to the end)")
        c.add_argument("--sources", help="comma separated; default every configured one")
    c = sub.add_parser("accept", help="accept a source's volume now as its normal (logged)")
    c.add_argument("--state-dir", required=True, type=Path)
    c.add_argument("--source", required=True, choices=sorted(SOURCES))
    c.add_argument("--by", required=True, help="who accepts it")
    c.add_argument("--why", required=True, help="why this volume is the new normal")
    args = p.parse_args(argv)
    from .ops_alarms import ALARM_DIR, configured_sources
    if args.cmd == "accept":
        print(json.dumps(accept(args.state_dir / ALARM_DIR, args.source, args.by, args.why,
                                datetime.now(timezone.utc))))
        return 0
    cache = args.cache or args.state_dir / ALARM_DIR / STATE_FILE
    configured = args.sources.split(",") if args.sources else configured_sources(args.state_dir)
    now = datetime.now(timezone.utc)
    for found in checks(args.state_dir, cache, now, configured, seconds=args.seconds):
        print(json.dumps({k: found.get(k) for k in ("name", "state", "value", "target",
                                                    "detail")}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
