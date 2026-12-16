"""Freshness and failures of the business views, one row per view (contract C6,
``biz.view_state``, migration 0060; speed specs P2 + P6), and the refresh's per-view
isolation.

The refresh (``business_views.refresh``) builds each stale view on its own: a view that
fails keeps its old table (its rows keep serving, with their age), is recorded here with
its reason, class and signature, and never stops the other views. The same signature twice
in a row holds the view (``quarantined_until``): code, data and memory failures for
``HOLD`` (2 h); a disk failure until the disk budget (``operating.disk_budget``) can grant
the view's estimate (no timed retry); a lock is never held, it is retried next cycle. A new
release (the view's code print differs from ``version``) clears the hold. Every hold ends
(``PAUSES EXPIRE``) and is an ops alarm while it lasts (``alarm_checks``).

``last_ok_at`` is when the view was last known to hold every change of its inputs: built
(from a read that started then), or checked and nothing it reads had moved. It is the "as of"
of what is shown from the view. ``newest_source_at`` is the newest change-feed cycle of a
type the view reads.

Classes (``classify``), from the exception type and its SQLSTATE, not from words where a code
exists: ``disk`` (the disk budget's refusal; before P3 the build's floor message, matched in
this one function), ``lock`` (55P03, 40P01), ``memory`` (MemoryError, 53200, a worker killed),
``data`` (SQLSTATE classes 22 and 23), ``code`` (any other error inside a view's builder),
``dependency`` (a view it reads is failing: not detected yet, no view reads another today).
Signature = class + exception type + the first 80 characters with digits as ``#``.

The run is watched (``Heartbeat``): every 30 s it pings systemd's watchdog only when the
refresh moved (one of its database sessions started or finished a statement or used CPU on a
statement, one of its processes computed, or a view finished: ``RunProgress``); a run with no
progress for ``WatchdogSec`` is stopped by systemd instead of holding the advisory lock for
hours.

``python3 -m operating.pg.view_state status`` prints every row; ``release <view>`` ends a
hold now.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import threading
from typing import Any, Callable, Iterable, Mapping, Sequence

TABLE = "view_state"
HOLD = dt.timedelta(hours=2)          # code / data / memory, after the same failure twice
HELD_CLASSES = ("code", "data", "memory", "dependency")
CLASSES = ("disk", "lock", "memory", "code", "data", "dependency")
BEHIND_MINUTES = 60                  # PB1: a view this far behind its inputs is an alarm
BEAT_SECONDS = 30
# peak disk of a rebuild, as a multiple of the live table (build_pause.py's measured note:
# a whole comms build ~5x; the others ~3x: table + stage + WAL)
PEAK_FACTOR = {"comms": 5.0, "plain": 3.0}
_FLOOR_TEXT = "disk below"            # business_comms._disk_guard's message (until train B)


class ViewsFailed(RuntimeError):
    """Views not built, without ``biz.view_state`` to record them in (before migration
    0060): ``failed`` maps each to ``"<Type>: <message>"``."""

    def __init__(self, failed: Mapping[str, str]):
        self.failed = dict(failed)
        super().__init__("views not built (old tables kept): " + "; ".join(
            f"{n}: {r}" for n, r in self.failed.items()))


def classify(type_name: str, message: str) -> tuple[str, str]:
    """(class, signature) of a failure ``<type_name>: <message>`` (module doc). The SQLSTATE
    comes from psycopg's own class of that name."""
    sqlstate = ""
    try:
        import psycopg.errors as pe
        cls = getattr(pe, type_name, None)
        sqlstate = getattr(cls, "sqlstate", None) or ""
    except ImportError:
        pass
    if type_name == "Refused" or _FLOOR_TEXT in message:
        klass = "disk"
    elif sqlstate in ("55P03", "40P01"):
        klass = "lock"
    elif type_name in ("MemoryError", "BrokenProcessPool") or sqlstate == "53200":
        klass = "memory"
    elif sqlstate[:2] in ("22", "23"):
        klass = "data"
    else:
        klass = "code"
    # guard-ok: the signature is defined on a message's first 80 characters (speed specs P2)
    sig = f"{klass}:{type_name}:" + re.sub(r"\d", "#", message[:80])
    return klass, sig


def split(text: str) -> tuple[str, str]:
    """(type name, message) of ``"<Type>: <message>"``."""
    head, sep, rest = text.partition(": ")
    if not sep or not re.fullmatch(r"[A-Za-z_][\w.]*", head):
        return "Exception", text
    return head.rsplit(".", 1)[-1], rest


def ready(conn: Any, schema: str) -> bool:
    """Whether migration 0060 made ``<schema>.view_state``."""
    return conn.execute("SELECT to_regclass(%s)", (f"{schema}.{TABLE}",)).fetchone()[0] \
        is not None


_COLS = ("view", "watermark", "newest_source_at", "last_ok_at", "failing_since", "reason",
         "version", "fail_class", "fail_sig", "fail_count", "quarantined_until",
         "last_seconds", "heartbeat_at", "phase")


def _rows(conn: Any, schema: str) -> dict[str, dict[str, Any]]:
    got = conn.execute(f"SELECT {', '.join(_COLS)} FROM {schema}.{TABLE}").fetchall()
    return {r[0]: dict(zip(_COLS, r)) for r in got}


def _ensure(conn: Any, schema: str, names: Iterable[str]) -> None:
    conn.execute(f"INSERT INTO {schema}.{TABLE} (view) SELECT unnest(%s::text[]) "
                 "ON CONFLICT (view) DO NOTHING", (sorted(set(names)),))


def ok(conn: Any, schema: str, views: Iterable[str], *, watermark: Any, at: dt.datetime,
       versions: Mapping[str, str] | None = None,
       seconds: Mapping[str, Any] | None = None,
       trains: Iterable[str] = ()) -> None:
    """``views`` hold every change up to ``watermark`` as of ``at``: the failure and any
    hold end. A view of ``trains`` (its table built by other code, :func:`needs_train`) is
    current but still waits for its train: its ``needs_train`` mark, ``failing_since`` and
    the print it was built by stay, so the alarm counts from the first mark and never
    reopens at every refresh (12-14: sharepoint_files' mark was cleared and set again on
    every refresh, ``failing since`` reset each time, and the train never ran)."""
    views = list(views)
    if not views:
        return
    _ensure(conn, schema, views)
    mark = watermark if isinstance(watermark, int) and not isinstance(watermark, bool) else None
    waiting = set(trains)
    for v in views:
        took = (seconds or {}).get(v)
        if v in waiting:
            conn.execute(
                f"UPDATE {schema}.{TABLE} SET watermark = coalesce(%s, watermark), "
                "last_ok_at = %s, last_seconds = coalesce(%s, last_seconds), phase = 'ok' "
                "WHERE view = %s", (mark, at, took, v))
            continue
        conn.execute(
            f"UPDATE {schema}.{TABLE} SET watermark = coalesce(%s, watermark), last_ok_at = %s, "
            "failing_since = NULL, reason = NULL, fail_class = NULL, fail_sig = NULL, "
            "fail_count = 0, quarantined_until = NULL, version = coalesce(%s, version), "
            "last_seconds = coalesce(%s, last_seconds), phase = 'ok' WHERE view = %s",
            (mark, at, (versions or {}).get(v), took, v))


def failed(conn: Any, schema: str, view: str, text: str, *, version: str | None = None,
           now: dt.datetime | None = None) -> dict[str, Any]:
    """Record one failure (``"<Type>: <message>"``); returns ``{class, count, until}``."""
    now = now or dt.datetime.now(dt.timezone.utc)
    klass, sig = classify(*split(text))
    _ensure(conn, schema, [view])
    row = _rows(conn, schema)[view]
    count = (row["fail_count"] or 0) + 1 if row["fail_sig"] == sig else 1
    until = None
    if count >= 2 and klass in HELD_CLASSES:
        until = now + HOLD
    elif count >= 2 and klass == "disk":
        until = dt.datetime.max.replace(tzinfo=dt.timezone.utc)   # until the budget grants
    conn.execute(
        f"UPDATE {schema}.{TABLE} SET failing_since = coalesce(failing_since, %s), reason = %s, "
        "fail_class = %s, fail_sig = %s, fail_count = %s, quarantined_until = %s, "
        "version = coalesce(version, %s), phase = 'failed' WHERE view = %s",
        (now, text, klass, sig, count, until, version, view))
    return {"class": klass, "count": count, "until": until}


def needs_train(conn: Any, schema: str, view: str, *, version: str | None = None,
                now: dt.datetime | None = None) -> None:
    """``view`` (a comms table) was built by other code than the code now deployed: its rows
    keep serving and keep their in-place updates, never a whole rebuild on the box; said in
    ``reason`` (an alarm while it lasts, from its first mark: :func:`ok` keeps it), never
    held (speed specs P4). ``version``: the print the table was built by (the stored one),
    never the code's."""
    _ensure(conn, schema, [view])
    conn.execute(f"UPDATE {schema}.{TABLE} SET failing_since = coalesce(failing_since, %s), "
                 "reason = %s, fail_class = 'code', version = coalesce(%s, version) "
                 "WHERE view = %s",
                 (now or dt.datetime.now(dt.timezone.utc), NEEDS_TRAIN, version, view))


NEEDS_TRAIN = ("needs_train: the code's print differs from the built table's; a Spark train "
               "builds it (never on the box), the old rows keep serving")


def beat(conn: Any, schema: str, views: Sequence[str], phase: str) -> None:
    """The heartbeat of ``views``' current step (and nothing else)."""
    if views:
        _ensure(conn, schema, views)
        conn.execute(f"UPDATE {schema}.{TABLE} SET heartbeat_at = now(), phase = %s "
                     "WHERE view = ANY(%s)", (phase, list(views)))


def runnable(conn: Any, schema: str, views: Sequence[str], codes: Mapping[str, str],
             available_gb: Callable[[], float] | None = None,
             now: dt.datetime | None = None) -> tuple[list[str], dict[str, str]]:
    """(``views`` that may build now, the held ones with why). A hold ends when its time
    passed, when the view's code print differs from the one it failed with (a new release),
    or, for a disk hold, when the disk budget can grant the view's peak estimate."""
    now = now or dt.datetime.now(dt.timezone.utc)
    rows = _rows(conn, schema)
    go, held = [], {}
    for v in views:
        row = rows.get(v)
        until = row and row["quarantined_until"]
        if not until or until <= now:
            go.append(v)
            continue
        if v in codes and row["version"] not in (None, codes[v]):
            release(conn, schema, v)
            go.append(v)
            continue
        if row["fail_class"] == "disk":
            need = estimate_gb(conn, schema, v)
            have = available_gb() if available_gb else None
            if have is not None and have >= need:
                go.append(v)
                continue
            held[v] = (f"held: disk ({need:.1f} GB needed, "
                       f"{'unknown' if have is None else f'{have:.1f} GB'} available): "
                       f"{row['reason']}")
            continue
        held[v] = (f"held until {until.isoformat(timespec='minutes')} after the same "
                   f"{row['fail_class']} failure {row['fail_count']} times: {row['reason']}")
    return go, held


def estimate_gb(conn: Any, schema: str, view: str, comms: bool | None = None) -> float:
    """The peak disk of rebuilding ``view``: its live table's size x ``PEAK_FACTOR``."""
    size = conn.execute("SELECT coalesce(pg_total_relation_size(to_regclass(%s)), 0)",
                        (f"{schema}.{view}",)).fetchone()[0]
    if comms is None:
        comms = conn.execute("SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE "
                             "table_schema = %s AND table_name = %s AND column_name = 'unit')",
                             (schema, view)).fetchone()[0]
    return size / 1024 ** 3 * PEAK_FACTOR["comms" if comms else "plain"]


def release(conn: Any, schema: str, view: str) -> bool:
    got = conn.execute(f"UPDATE {schema}.{TABLE} SET quarantined_until = NULL, fail_count = 0 "
                       "WHERE view = %s RETURNING view", (view,)).fetchone()
    return got is not None


def newest_source(conn: Any, types_by_view: Mapping[str, Sequence[str]], *,
                  link_views: Iterable[str] | None = None
                  ) -> dict[str, dt.datetime | None]:
    """Per view, when the newest change of a type it reads was applied (the change feed's
    cycle time; a migration's change, ``kind = 'm'``, or one of no known type counts for
    every view, as in ``business_views_access.moved_since``). When ``link_views`` is given,
    views not in it ignore ``kind = 'l'`` rows (matching ``View.reads_links = False``).
    None without the feed."""
    if conn.execute("SELECT to_regclass('ontology.change_feed')").fetchone()[0] is None:
        return {n: None for n in types_by_view}
    got = conn.execute(
        "SELECT CASE WHEN f.kind = 'm' THEN NULL ELSE f.object_type END, "
        "max(c.applied_at), max(c.applied_at) FILTER (WHERE f.kind <> 'l') "
        "FROM ontology.change_feed f JOIN ontology.change_cycles c USING (cycle_id) "
        "GROUP BY 1").fetchall()
    by_type_all: dict[str | None, dt.datetime] = {t: at for t, at, _ in got if at is not None}
    by_type_val: dict[str | None, dt.datetime] = {t: at for t, _, at in got if at is not None}
    every = by_type_all.get(None)
    links_set = None if link_views is None else set(link_views)
    out: dict[str, dt.datetime | None] = {}
    for view, types in types_by_view.items():
        table = by_type_all if (links_set is None or view in links_set) else by_type_val
        times = [table[t] for t in types if t in table] + ([every] if every else [])
        out[view] = max(times) if times else None
    from operating.pg.business_views_access import PO_EVENTS_VIEWS, _po_events_newest
    if PO_EVENTS_VIEWS & set(types_by_view):
        po_ev_at = _po_events_newest(conn)
        if po_ev_at is not None:
            for view in PO_EVENTS_VIEWS & set(types_by_view):
                cur = out.get(view)
                if cur is None or po_ev_at > cur:
                    out[view] = po_ev_at
    return out


def seen(conn: Any, schema: str, newest: Mapping[str, dt.datetime | None]) -> None:
    _ensure(conn, schema, newest)
    for view, at in newest.items():
        conn.execute(f"UPDATE {schema}.{TABLE} SET newest_source_at = %s WHERE view = %s",
                     (at, view))


def read(conn: Any, schema: str, live: Mapping[str, dt.datetime | None] | None = None
         ) -> list[dict[str, Any]]:
    """Every row with ``behind_minutes``: the newest change of its inputs it does not hold,
    against the time it was last known current (0 when it holds all of them; None when never
    known current). ``live``: per view the newest change of its inputs read from the change
    feed now (:func:`live_newest`); the refresh writes ``newest_source_at`` only when it
    runs, so a refresh that is skipped or never starts would otherwise look current."""
    out = []
    for name, row in sorted(_rows(conn, schema).items()):
        ok_at, newest = row["last_ok_at"], row["newest_source_at"]
        now_newest = (live or {}).get(name)
        if now_newest is not None and (newest is None or now_newest > newest):
            newest = row["newest_source_at"] = now_newest
        if ok_at is None:
            behind = None
        elif newest is None or newest <= ok_at:
            behind = 0.0
        else:   # the newest change it lacks, against the newest it holds (speed specs P6)
            behind = round((newest - ok_at).total_seconds() / 60, 1)
        out.append({**row, "behind_minutes": behind})
    return out


def as_of(conn: Any, schema: str, views: Iterable[str]) -> dt.datetime | None:
    """The oldest ``last_ok_at`` of ``views`` (None when one was never known current)."""
    views = list(views)
    rows = _rows(conn, schema)
    times = [rows.get(v, {}).get("last_ok_at") for v in views]
    if not views or any(t is None for t in times):
        return None
    return min(times)


def live_newest(conn: Any) -> dict[str, dt.datetime | None]:
    """Per business view, the newest change of a type it reads, from the change feed now
    (``business_views.VIEWS``' reads; :func:`newest_source`)."""
    from operating.pg.business_views import VIEWS
    return newest_source(
        conn, {n: v.reads for n, v in VIEWS.items()},
        link_views={n for n, v in VIEWS.items() if getattr(v, "reads_links", True)})


def alarm_checks(dsn: str | None, schema: str = "biz") -> list[dict[str, Any]]:
    """``view_behind:<view>`` per view: breach when failing, held, or behind its inputs
    longer than ``BEHIND_MINUTES``, its inputs' newest change read from the change feed now
    (:func:`live_newest`: a refresh that stops running, skipped under load or failing to
    start, shows as views falling behind, 12-01); unknown when never known current or
    without migration 0060 (said)."""
    import psycopg
    from operating.ops_health import _check
    with psycopg.connect(dsn or "postgresql:///plx", connect_timeout=5) as conn:
        if not ready(conn, schema):
            return [_check("view_behind", None, 0, None, "views",
                           "biz.view_state missing (migration 0060 not applied)")]
        out = []
        now = dt.datetime.now(dt.timezone.utc)
        for row in read(conn, schema, live_newest(conn)):
            behind = row["behind_minutes"]
            # held only until its time (as ``runnable`` decides); an expired hold whose view
            # has not built since is failing, not held (12-10: "held" 1 day after it ended)
            if row["quarantined_until"] is not None and row["quarantined_until"] > now:
                breach, detail = True, f"held ({row['fail_class']}): {row['reason']}"
            elif row["failing_since"] is not None:
                breach, detail = True, (f"failing since {row['failing_since']:%Y-%m-%d %H:%M} "
                                        f"UTC ({row['fail_class']}): {row['reason']}")
            elif behind is None:
                breach, detail = None, "never known current"
            else:
                breach, detail = behind > BEHIND_MINUTES, f"{behind:.0f} min behind its inputs"
            check = _check(f"view_behind:{row['view']}", behind, BEHIND_MINUTES, breach,
                           "min", _said(detail or ""))
            if breach and row["fail_class"] == "code":
                # waits for a person to run its train (nothing runs one by itself): it pages
                # like a stopped capture, not as a warning
                check["level"] = "high"
            out.append(check)
        from operating.pg import column_health, named_views   # named views; link shares
        return (out + named_views.alarm_checks(conn, schema)
                + column_health.alarm_checks(conn, schema))


DETAIL_CHARS = 300   # an ops check's detail line (the banner); the whole reason is in the row


def _said(text: str) -> str:
    from operating.limits import cut
    got = cut(text, DETAIL_CHARS, say="ops banner line; the whole reason: view_state status")
    return got.text + (f" [{got.note}]" if got.cut else "")


# ---- the watchdog ----------------------------------------------------------------------------

_SD_NOTIFY_LOCK = threading.Lock()
_SD_NOTIFY_UNSET = object()
_SD_NOTIFY_FN: Any = _SD_NOTIFY_UNSET


def _load_sd_notify() -> Any:
    """Lazily load ``libsystemd.so.0``'s ``sd_notify(int, const char *) -> int`` once."""
    global _SD_NOTIFY_FN
    if _SD_NOTIFY_FN is not _SD_NOTIFY_UNSET:
        return _SD_NOTIFY_FN
    with _SD_NOTIFY_LOCK:
        if _SD_NOTIFY_FN is not _SD_NOTIFY_UNSET:
            return _SD_NOTIFY_FN
        import ctypes
        try:
            lib = ctypes.CDLL("libsystemd.so.0")
            fn = lib.sd_notify
            fn.argtypes = [ctypes.c_int, ctypes.c_char_p]
            fn.restype = ctypes.c_int
            _SD_NOTIFY_FN = fn
        except (OSError, AttributeError):
            _SD_NOTIFY_FN = None
        return _SD_NOTIFY_FN


def notify(message: str, environ: Mapping[str, str] = os.environ) -> bool:
    """One sd_notify datagram directly via ``libsystemd.so.0`` ``sd_notify`` (zero-fork,
    no ``socket`` import, handles both filesystem and Linux ``@`` abstract ``NOTIFY_SOCKET``);
    False when not under a notify unit or when the message could not be sent (said on stderr:
    a run that cannot ping is stopped by systemd)."""
    addr = environ.get("NOTIFY_SOCKET")
    if not addr:
        return False
    fn = _load_sd_notify()
    if fn is None:
        print(json.dumps({"sd_notify_failed": f"{message}: libsystemd_unavailable"}),
              file=sys.stderr, flush=True)
        return False
    payload = message.encode("utf-8")
    try:
        if environ is os.environ:
            rc = int(fn(0, payload))
        else:
            with _SD_NOTIFY_LOCK:
                prev = os.environ.get("NOTIFY_SOCKET")
                os.environ["NOTIFY_SOCKET"] = addr
                try:
                    rc = int(fn(0, payload))
                finally:
                    if prev is None:
                        os.environ.pop("NOTIFY_SOCKET", None)
                    else:
                        os.environ["NOTIFY_SOCKET"] = prev
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"sd_notify_failed": f"{message}: {type(exc).__name__}"}),
              file=sys.stderr, flush=True)
        return False
    if rc > 0:
        return True
    if rc < 0:
        print(json.dumps({"sd_notify_failed": f"{message}: errno={-rc}"}),
              file=sys.stderr, flush=True)
    return False


# The run moved (``RunProgress``): a statement of its sessions started or ended, a session's
# server process used CPU while running a statement, or the main thread of one of the run's own
# processes (the refresh and the view workers it spawned) used CPU. Work that computes moves it
# whether it is SQL or Python; a statement waiting on a lock, a client or a sleep, a worker
# blocked on a socket and a session idle in a transaction use no CPU and do not.
# 12-05: the records refresh's one-statement inserts of ~215k rows ran past 600 s on a loaded
# box; the watchdog stopped them and the rollback's ~0.8 GB of WAL was shipped for nothing (a
# working statement uses CPU: it moves). 12-09/10: the view workers spent 10+ min in Python
# between statements (product clusters, line derivation) and the watchdog stopped nine runs in
# a row, each losing its views in progress (computing Python uses CPU: it moves). The earlier
# rule (the clock while any statement was active and not on a lock) also kept a statement that
# waited forever on its client (COPY FROM STDIN, ClientRead) alive. RuntimeMaxSec and each
# build's statement_timeout still bound work that computes without end.
PROGRESS_SQL = ("SELECT coalesce(max(greatest(state_change, query_start)), 'epoch'), "
                "coalesce(array_agg(pid ORDER BY pid) FILTER (WHERE state = 'active'), "
                "'{}'), inet_server_addr() IS NULL "
                "FROM pg_stat_activity WHERE application_name = %s AND pid <> pg_backend_pid()")
# a server that is not this host's (its pids are not ours to read): the earlier rule, said once
FALLBACK_SQL = ("SELECT bool_or(state = 'active' AND wait_event_type IS DISTINCT FROM 'Lock') "
                "FROM pg_stat_activity WHERE application_name = %s AND pid <> pg_backend_pid()")
_PROC = "/proc"


def cpu_ticks(pid: int, tid: int | None = None, proc: str = _PROC) -> int | None:
    """utime + stime (clock ticks) of a process, or of one of its threads; None when it is
    gone or unreadable."""
    path = f"{proc}/{pid}/stat" if tid is None else f"{proc}/{pid}/task/{tid}/stat"
    try:
        with open(path, "rb") as f:
            raw = f.read().decode("ascii", "replace")
    except OSError:
        return None
    fields = raw[raw.rfind(")") + 2:].split()   # after "pid (comm) ": state is field 3
    try:
        return int(fields[11]) + int(fields[12])
    except (IndexError, ValueError):
        return None


def descendants(pid: int, proc: str = _PROC) -> list[int]:
    """Every process below ``pid`` (``/proc/<pid>/task/<tid>/children``, recursively)."""
    out: list[int] = []
    todo = [pid]
    while todo:
        p = todo.pop()
        try:
            tids = os.listdir(f"{proc}/{p}/task")
        except OSError:
            continue
        for tid in tids:
            try:
                with open(f"{proc}/{p}/task/{tid}/children") as f:
                    kids = [int(k) for k in f.read().split()]
            except (OSError, ValueError):
                continue
            out.extend(kids)
            todo.extend(kids)
    return out


class RunProgress:
    """``Heartbeat``'s ``progress`` for a run whose sessions carry ``app``: a tuple that
    changes only when the run moved (the rule above ``PROGRESS_SQL``). ``query(sql, params)``
    returns one row from the heartbeat's own connection."""

    def __init__(self, query: Callable[[str, Sequence[Any]], Any], app: str, *,
                 pid: int | None = None, main_tid: int | None = None, proc: str = _PROC):
        self._query, self._app, self._proc = query, app, proc
        self._pid = os.getpid() if pid is None else pid
        self._main_tid = threading.main_thread().native_id if main_tid is None else main_tid
        self._said: set[str] = set()

    def _say(self, key: str, text: str) -> None:
        if key not in self._said:
            self._said.add(key)
            print(json.dumps({key: text}), file=sys.stderr, flush=True)

    def processes(self) -> dict[int, int | None]:
        """CPU ticks of the main thread of this process and of each process below it (a
        worker's own idle threads, the parent watch and the pool reaper, are not counted)."""
        out = {self._pid: cpu_ticks(self._pid, self._main_tid, self._proc)}
        for p in descendants(self._pid, self._proc):
            out[p] = cpu_ticks(p, p, self._proc)
        return out

    def __call__(self) -> tuple[Any, ...]:
        newest, active, local = self._query(PROGRESS_SQL, (self._app,))
        if local:
            backends = tuple((p, cpu_ticks(p, proc=self._proc)) for p in active or ())
        else:
            self._say("heartbeat_fallback", "server not on this host: a statement active and "
                      "not waiting on a lock counts as moving (its CPU is not readable)")
            moving = self._query(FALLBACK_SQL, (self._app,))[0]
            backends = (("clock", dt.datetime.now(dt.timezone.utc)),) if moving else ()
        return newest, backends, tuple(sorted(self.processes().items()))


class Heartbeat:
    """Every ``BEAT_SECONDS`` while the refresh runs: when it moved (``progress()`` returned
    something new, or ``moved()`` was called), ``WATCHDOG=1`` and ``beat`` of the current
    step's views; when it did not, nothing (systemd's ``WatchdogSec`` then stops a stuck
    run). ``progress``: ``RunProgress`` (the run's statements and the CPU its sessions' server
    processes and its own processes' main threads used)."""

    def __init__(self, progress: Callable[[], Any], on_beat: Callable[[Sequence[str], str], None],
                 environ: Mapping[str, str] = os.environ, every: float = BEAT_SECONDS):
        self._progress, self._on_beat, self._env, self.every = progress, on_beat, environ, every
        self.views: Sequence[str] = ()
        self.phase = "start"
        self._last: Any = None
        self._moved = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.beats = 0

    def ready(self) -> bool:
        """Send ``READY=1`` to systemd without starting the background watchdog thread
        (used on early-skip exits so ``Type=notify`` units exit ``0/SUCCESS``)."""
        return notify("READY=1", self._env)

    def start(self) -> "Heartbeat":
        self.ready()
        self._thread = threading.Thread(target=self._run, name="heartbeat", daemon=True)
        self._thread.start()
        return self

    def step(self, phase: str, views: Sequence[str]) -> None:
        self.phase, self.views = phase, tuple(views)
        self._moved.set()

    def moved(self) -> None:
        self._moved.set()

    def tick(self) -> bool:
        """One check: True (and a beat) when the run moved since the last check."""
        try:
            now = self._progress()
        except Exception as exc:  # noqa: BLE001 - said; no beat (systemd decides)
            print(json.dumps({"heartbeat_read_failed": f"{type(exc).__name__}: {exc}"}),
                  file=sys.stderr, flush=True)
            now = self._last
        moved = self._moved.is_set() or now != self._last
        self._moved.clear()
        self._last = now
        if not moved:
            return False
        self.beats += 1
        notify("WATCHDOG=1", self._env)
        try:
            self._on_beat(self.views, self.phase)
        except Exception as exc:  # noqa: BLE001 - the beat row is bookkeeping; said
            print(json.dumps({"heartbeat_write_failed": f"{type(exc).__name__}: {exc}"}),
                  file=sys.stderr, flush=True)
        return True

    def _run(self) -> None:
        while not self._stop.wait(self.every):
            self.tick()

    def stop(self) -> None:
        self._stop.set()
        notify("STOPPING=1", self._env)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="view_state")
    ap.add_argument("command", choices=("status", "release"))
    ap.add_argument("view", nargs="?")
    ap.add_argument("--dsn")
    args = ap.parse_args(argv)
    import psycopg
    from operating.pg import config
    from operating.pg.business_views import SCHEMA
    with psycopg.connect(args.dsn or config.dsn(), autocommit=True) as conn:
        if not ready(conn, SCHEMA):
            print(json.dumps({"error": f"{SCHEMA}.view_state missing: apply migration 0060"}))
            return 2
        if args.command == "release":
            if not args.view:
                ap.error("release needs a view")
            print(json.dumps({"released": release(conn, SCHEMA, args.view)}))
            return 0
        for row in read(conn, SCHEMA):
            print(json.dumps(row, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
