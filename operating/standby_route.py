"""Where the Ask's reads run: the hot standby when it answers as a current replica, else the
primary.

A heavy read is protected against by where it runs, never by a
limit, and the model explores all the data without loading the live box. ``plx.sql``,
``plx.search`` and ``plx.open`` read through this module's choice
(``operating.ontology_tools_sql._lent``). Nothing here refuses or cuts a read: the standby is
used whenever it is a reachable replica no more than ``max_lag_seconds`` behind the primary
(``ASK_MAX_LAG_ENV``, default ``MAX_LAG_SECONDS``: the WAL ships in ~2-minute batches, so a
standby further behind than that has stopped receiving it), and each result says whether it
came from the standby, as of when (the replay time of the very connection that read it) and
how far behind it was when last probed (``lag_of``); when the standby cannot be used the primary
is read and the result says so and why (unreachable, promoted, behind by how much).

``PLX_ASK_STANDBY_DSN`` (``ASK_DSN_ENV``) names the Ask's own standby: the API's drop-in sets
it (``deploy/systemd/host/plx-api.service.d/zz-ask-standby.conf``, reached through
``plx-ask-standby-tunnel.service``); the warm-up process drops it (``operator_api.warm_process``:
its read-ahead sent 6.3 TB of query parameters to a standby on 12-04). ``PLX_WARM_STANDBY_DSN``
(``DSN_ENV``) is the warm-up's (``operator_api.standby_reads`` imports it from here); the Ask
reads it too when its own is unset, as before."""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Mapping, Optional

LOG = logging.getLogger("operating.standby_route")
DSN_ENV = "PLX_WARM_STANDBY_DSN"
ASK_DSN_ENV = "PLX_ASK_STANDBY_DSN"
ASK_MAX_LAG_ENV = "PLX_ASK_STANDBY_MAX_LAG_SECONDS"
# a standby whose newest replayed commit is older than this while the primary has written past
# it is read as stalled: the primary is read instead, and the result says by how much
MAX_LAG_SECONDS = 300.0
# how long a probe's answer is trusted (a failed one backs off up to FAIL_PROBE_SECONDS
# so an unreachable standby never stalls concurrent readers every 10 s)
PROBE_SECONDS = 10.0
FAIL_PROBE_SECONDS = 60.0
_LOCK = threading.Lock()
_PROBED: dict[str, tuple[float, Optional[str], int]] = {}   # dsn -> (at, reason, fail_streak)
_PROBING: set[str] = set()
_LAG: dict[str, dict[str, Any]] = {}   # standby dsn -> its last measured lag (``lag_of``)


def standby_dsn(environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """The warm-up's standby (``DSN_ENV``)."""
    value = str((os.environ if environ is None else environ).get(DSN_ENV, "")).strip()
    return value or None


def ask_standby_dsn(environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """The standby the Ask's reads use: its own (``ASK_DSN_ENV``), else the warm-up's."""
    env = os.environ if environ is None else environ
    return str(env.get(ASK_DSN_ENV, "")).strip() or standby_dsn(env)


def max_lag_seconds(environ: Optional[Mapping[str, str]] = None) -> float:
    """``ASK_MAX_LAG_ENV`` (seconds, > 0), else ``MAX_LAG_SECONDS``; a value that is not a
    positive number is logged and the default used (never a silent zero)."""
    raw = str((os.environ if environ is None else environ).get(ASK_MAX_LAG_ENV, "")).strip()
    if not raw:
        return MAX_LAG_SECONDS
    try:
        value = float(raw)
    except ValueError:
        value = -1.0
    if value > 0:
        return value
    LOG.warning("%s=%r is not a positive number of seconds; using %s", ASK_MAX_LAG_ENV, raw,
                MAX_LAG_SECONDS)
    return MAX_LAG_SECONDS


def lag_of(standby: Optional[str]) -> Optional[dict[str, Any]]:
    """The standby's lag at its last probe: ``{"seconds", "bytes", "checked_at"}`` (seconds:
    how old its newest replayed commit was while the primary had written past it, 0 when it
    held everything; bytes: WAL not yet replayed), or None when never measured."""
    if not standby:
        return None
    with _LOCK:
        got = _LAG.get(standby)
        return dict(got) if got else None


def measure_lag(standby: Any, primary: Any) -> dict[str, Any]:
    """The lag of the replica on connection ``standby`` behind the primary on ``primary``
    (both open connections): replayed LSN and commit time read on the standby, compared on the
    primary (its WAL position and its clock: the replay time is the primary's commit time)."""
    recovering, replay_lsn, replayed = standby.execute(
        "SELECT pg_is_in_recovery(), pg_last_wal_replay_lsn()::text, "
        "pg_last_xact_replay_timestamp()").fetchone()
    if not recovering:
        return {"recovering": False}
    behind, age = primary.execute(
        "SELECT pg_wal_lsn_diff(pg_current_wal_lsn(), %s::pg_lsn), "
        "extract(epoch FROM now() - %s::timestamptz)", (replay_lsn, replayed)).fetchone()
    behind = max(0, int(behind or 0))
    seconds = 0.0 if behind == 0 else (float(age) if age is not None else float("inf"))
    return {"recovering": True, "bytes": behind, "seconds": round(max(0.0, seconds), 1)}


def keys_on_primary(environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Why a read that may open sealed message text cannot run on the standby, or None: comms
    keys are loaded only on the primary (``plx_aead`` refuses them on a server in recovery), so
    while any comms column takes part (``comms.keys_needed``) these reads stay there."""
    from operating.crypto import comms
    if comms.keys_needed(environ):
        return ("sealed message text opens only on the primary (keys are never loaded on a "
                "standby)")
    return None


def _probe(dsn: str, primary: Optional[str] = None,
           environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """None when ``dsn`` answers as a replica no more than ``max_lag_seconds`` behind
    ``primary`` (its lag kept for ``lag_of``), else why not (said in the result)."""
    import psycopg
    timeout = 1 if "host=/" in dsn else 3
    try:
        with psycopg.connect(dsn, autocommit=True, connect_timeout=timeout) as conn:
            if primary:
                with psycopg.connect(primary, autocommit=True, connect_timeout=5) as main:
                    lag = measure_lag(conn, main)
            else:
                (recovering,) = conn.execute("SELECT pg_is_in_recovery()").fetchone()
                lag = {"recovering": bool(recovering)}
    except Exception as exc:  # noqa: BLE001 - said in the result, logged by type
        LOG.warning("standby unreachable: %s", type(exc).__name__)
        return f"the standby could not be reached ({type(exc).__name__})"
    return judge(dsn, lag, environ)


def judge(dsn: str, lag: Mapping[str, Any],
          environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Why the standby ``dsn`` with measured ``lag`` (``measure_lag``) is not read, or None;
    the lag is kept for ``lag_of`` either way."""
    if not lag.get("recovering"):
        return "the standby is not in recovery (promoted)"
    if "seconds" in lag:
        with _LOCK:
            _LAG[dsn] = {"seconds": lag["seconds"], "bytes": lag.get("bytes"),
                         "checked_at": time.time()}
        most = max_lag_seconds(environ)
        if lag["seconds"] > most:
            LOG.warning("standby %.0f s behind (over %.0f s): the primary is read",
                        lag["seconds"], most)
            return (f"the standby was {lag['seconds']:.0f} s behind the primary (more than "
                    f"{most:.0f} s: WAL shipping has stalled)")
    return None


def route(primary: str, environ: Optional[Mapping[str, str]] = None,
          probe: Any = None, clock: Any = time.monotonic) -> tuple[str, Optional[str]]:
    """(the DSN to read, why it is the primary): the standby with None when it answers as a
    replica within ``max_lag_seconds``; else ``primary`` with the reason (no standby set,
    unreachable, promoted, behind by how much)."""
    standby = ask_standby_dsn(environ)
    if not standby or standby == primary:
        return primary, "no standby is set for the Ask's reads"
    why_keys = keys_on_primary(environ)
    if why_keys:
        return primary, why_keys
    now = clock()
    with _LOCK:
        held = _PROBED.get(standby)
        ttl = PROBE_SECONDS
        if held is not None and held[1] is not None and probe is None:
            # Back off repeated failures on live probes: 10s -> 30s -> 60s
            ttl = min(FAIL_PROBE_SECONDS, PROBE_SECONDS * (3 ** min(held[2], 2)))
        stale = held is None or now - held[0] > ttl
        if stale and standby not in _PROBING:
            _PROBING.add(standby)
            do_probe = True
        else:
            do_probe = False
    if do_probe:
        # When a live probe already knows this standby is unreachable, refresh it asynchronously
        # so live user requests never stall for 1-3 s every backoff window waiting on a dead socket.
        if probe is None and held is not None and held[1] is not None:
            def _bg_probe(prev_streak: int) -> None:
                try:
                    why_bg = _probe(standby, primary, environ)
                    streak_bg = 0 if why_bg is None else (prev_streak + 1)
                    with _LOCK:
                        _PROBED[standby] = (clock(), why_bg, streak_bg)
                finally:
                    with _LOCK:
                        _PROBING.discard(standby)
            threading.Thread(target=_bg_probe, args=(held[2],), name="standby-probe", daemon=True).start()
            return primary, held[1]
        try:
            why = probe(standby) if probe is not None else _probe(standby, primary, environ)
            streak = 0 if why is None else ((held[2] + 1) if held is not None else 1)
            held = (clock(), why, streak)
            with _LOCK:
                _PROBED[standby] = held
        finally:
            with _LOCK:
                _PROBING.discard(standby)
    elif held is None:
        # Another thread is doing the very first probe; fall back to primary immediately
        return primary, "the standby is being checked"
    return (standby, None) if held[1] is None else (primary, held[1])


def failed(standby: str, why: str, clock: Any = time.monotonic) -> None:
    """A read on the standby could not even start (its connection failed): the primary is
    used until the next probe."""
    with _LOCK:
        prev = _PROBED.get(standby)
        streak = (prev[2] + 1) if prev is not None else 1
        _PROBED[standby] = (clock(), f"the standby could not be reached ({why})", streak)


def reset() -> None:
    with _LOCK:
        _PROBED.clear()
        _PROBING.clear()
        _LAG.clear()


# ------------------------------------------------------------------ reads that survive replay
# A hot standby fed by archive shipping (max_standby_archive_delay 30 s, hot_standby_feedback
# off) cancels a read that holds back WAL replay for 30 s: SQLSTATE 40001, "conflict with
# recovery" (12-15: link_judge's export on the Ask's standby was cancelled three times running).
# The delay stays (replay freshness depends on it); a long read is made of short statements
# instead: ``keyed_pages`` reads a whole relation in keyset pages, each its own autocommit
# statement well under the delay, and ``survive`` repeats one statement the replay cancelled.
# Nothing is cut: every page is read, and a statement still cancelled after ``CONFLICT_TRIES``
# raises (the job fails and says so), never returns a partial answer.
CONFLICT_TRIES = 6
CONFLICT_BACKOFF_S = 2.0     # doubled per try: 2, 4, 8, 16, 32 s (the replay moves on meanwhile)
PAGE_ROWS = 5000             # 12-16 on the Ask standby: a 5,000-row page of biz.emails, 22 ms


def recovery_conflict(exc: BaseException) -> bool:
    """A read the standby cancelled (or whose session it ended) to replay WAL: Postgres's
    "conflict with recovery" with SQLSTATE 40001, or with no SQLSTATE where the client could
    not read one (a login refused while its first statement was cancelled, ``psql``'s text);
    also when ``exc`` was raised from one (``raise ... from``, or while handling one: the
    compat layer's ``sqlite3.OperationalError``, a cursor's cleanup on the ended session).
    One definition: every standby reader, ``survive`` and ``keyed_pages`` use it."""
    seen: set[int] = set()
    cur: Optional[BaseException] = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        state = getattr(cur, "sqlstate", None) or getattr(getattr(cur, "diag", None),
                                                           "sqlstate", None)
        if state in ("40001", None) and "conflict with recovery" in str(cur):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def survive(read: Any, *, what: str = "a standby read", tries: int = CONFLICT_TRIES,
            backoff_s: float = CONFLICT_BACKOFF_S, sleep: Any = None) -> Any:
    """``read()``, repeated when the standby cancelled it for replay (logged each time); any
    other error, and the last cancel after ``tries``, is raised. ``read`` must be one short
    statement on an autocommit connection (a transaction the cancel aborted is not reusable)."""
    for attempt in range(1, tries + 1):
        try:
            return read()
        except Exception as exc:   # noqa: BLE001 - only a recovery conflict is repeated
            if not recovery_conflict(exc) or attempt == tries:
                if recovery_conflict(exc):
                    LOG.error("%s: cancelled by the standby's replay %d times in a row; giving up",
                              what, attempt)
                raise
            wait = backoff_s * (2 ** (attempt - 1))
            LOG.warning("%s: cancelled by the standby's replay (try %d of %d); again in %.0f s",
                        what, attempt, tries, wait)
            (sleep or time.sleep)(wait)
    raise AssertionError("unreachable")


def keyed_pages(conn: Any, select: str, key: str, *, params: Optional[Mapping[str, Any]] = None,
                page_rows: int = PAGE_ROWS, what: str = "a keyed standby read",
                sleep: Any = None):
    """Every row of ``select`` (a SELECT whose FIRST column is named ``key``, e.g.
    ``t.object_ids[1] AS k``: an indexed expression, never NULL, unique per row; parameters by
    name only), in ``key`` order, read in
    pages of ``page_rows`` (``key > last`` ``LIMIT n``), each page its own statement under
    ``survive``. ``conn`` must be in autocommit (each page its own snapshot, so no statement or
    transaction holds the replay back). The planner folds ``select`` into the page statement,
    so ``key``'s index serves it. Yields row tuples (the key included)."""
    if not getattr(conn, "autocommit", True):
        raise ValueError(f"{what}: keyed_pages needs an autocommit connection")
    if page_rows < 1:
        raise ValueError(f"{what}: page_rows must be positive, not {page_rows}")
    base = dict(params or {})
    first = (f"SELECT * FROM ({select}) page ORDER BY 1 LIMIT {int(page_rows)}")
    after = (f"SELECT * FROM ({select}) page WHERE {key} > %(plx_after)s "
             f"ORDER BY 1 LIMIT {int(page_rows)}")
    last: Any = None
    started = True
    while True:
        sql, args = (first, base) if started else (after, {**base, "plx_after": last})
        rows = survive(lambda: conn.execute(sql, args).fetchall(), what=what, sleep=sleep)
        started = False
        if not rows:
            return
        yield from rows
        if len(rows) < page_rows:
            return
        last = rows[-1][0]


def key_ranges(conn: Any, select: str, key: str, *, params: Optional[Mapping[str, Any]] = None,
               page_rows: int = PAGE_ROWS * 10, what: str = "a keyed standby read",
               sleep: Any = None):
    """The key ranges ``(after, upto)`` that cover every row of ``select`` (its first column
    named ``key``, as ``keyed_pages``) in ``page_rows`` rows each: ``after`` None for the first,
    a range holds ``key > after AND key <= upto``. For a read that aggregates on the standby
    (only the result crosses the wire): run it per range, each its own short statement (under
    ``survive``). Each bound is one index read of keys only."""
    if not getattr(conn, "autocommit", True):
        raise ValueError(f"{what}: key_ranges needs an autocommit connection")
    if page_rows < 1:
        raise ValueError(f"{what}: page_rows must be positive, not {page_rows}")
    base = dict(params or {})
    after: Any = None
    while True:
        where = "" if after is None else f"WHERE {key} > %(plx_after)s "
        sql = (f"SELECT max({key}), count(*) FROM (SELECT {key} FROM ({select}) page {where}"
               f"ORDER BY 1 LIMIT {int(page_rows)}) bound")
        args = base if after is None else {**base, "plx_after": after}
        upto, n = survive(lambda: conn.execute(sql, args).fetchone(), what=what, sleep=sleep)
        if not n:
            return
        yield after, upto
        if n < page_rows:
            return
        after = upto
