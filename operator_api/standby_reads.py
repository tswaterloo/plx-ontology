"""Standby PG routing for both warm-up and lag-guarded read-only API queries
(``PLX_WARM_STANDBY_DSN``).

The box runs the live API, Postgres and capture; its warm-up processes (``warm_process``: the
API's read-ahead, and the deploy's standby API's) and read-only page/search queries can offload
to the physical hot standby on a Spark (``/run/plx-standby-pg`` / ``/run/plx-standby2-pg``),
whenever it answers as a healthy replica within lag bounds. Writes and key-bearing primary
reads stay on the primary.

A page the warm-up keeps carries the stamps read in its own snapshot (the load state, the
door stamp, the exclusion stamp, the generation): read on a standby that is behind, they are
the standby's, older than the primary's, so the API refuses or re-reads that page exactly as
one read before a load; nothing is served that a read on the primary would not show. The
standby is a physical replica: the same roles, views and door state.

``choose`` (at the warm-up's start) picks the standby whenever it answers as a replica at
most ``STALE_BYTES`` behind (a write burst's minute behind is no reason to put a warm-up
process's whole life on the primary: 11-22, every deploy starts beside a landing's writes);
anything unreadable, promoted or that far behind keeps the primary (today's behaviour).
``wait_current`` (before each read-ahead after the first pass) holds a read-ahead while the
standby is more than ``MAX_BEHIND_BYTES`` behind, at most ``WAIT_SECONDS`` (read-ahead is
optional work; a read behind is still correct).

``read_dsn`` (live API read-only paths: ``operating.page_reads``, ``served.read``,
``served.history``, ``WorkspaceBackend.pg_read``) routes to the standby only when
``PLX_API_STANDBY_READS`` is enabled (default on when a standby DSN is set), WAL replay lag is
within ``LIVE_MAX_LAG_BYTES``, no comms key requires the primary, and (when ``min_door_stamp``
is supplied) the standby has replayed at least that door stamp. Any failure or excess lag falls
back immediately to the primary and backs off for ``LIVE_FAIL_BACKOFF_SECONDS``."""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Callable, Mapping, Optional

LOG = logging.getLogger("operator_api.warm")
from operating.standby_route import DSN_ENV, keys_on_primary, standby_dsn  # noqa: F401  (one definition)
# how far behind the primary's WAL the standby may be for a read on it (bytes): replay
# keeps up within a second between write bursts; a burst puts it 0.3-1.1 GB behind for a
# minute (live 11-22)
MAX_BEHIND_BYTES = 16 * 1024 * 1024
# behind this far, the standby's replay is stuck or its link down: the warm-up reads the primary
STALE_BYTES = 4 * 1024 * 1024 * 1024
WAIT_SECONDS = 60.0       # the longest one read-ahead waits for the standby to catch up
POLL_SECONDS = 2.0        # how often "behind" is read again (one tiny query on each side)
LIVE_READS_ENV = "PLX_API_STANDBY_READS"
LIVE_MAX_LAG_BYTES = MAX_BEHIND_BYTES
LIVE_FAIL_BACKOFF_SECONDS = 30.0
LIVE_DOOR_POLL_SECONDS = 2.0


class Lag:
    """How far the standby is behind the primary, read at most every ``POLL_SECONDS``:
    the primary's WAL position (``pg_current_wal_lsn``) less the standby's replayed one
    (``pg_last_wal_replay_lsn``). None: either side unreadable, or the standby is not in
    recovery (a promoted copy is not the primary's replica)."""

    def __init__(self, primary: str, standby: str,
                 connect: Optional[Callable[[str], Any]] = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.primary, self.standby = primary, standby
        self._connect = connect or _connect
        self._clock = clock
        self._conns: dict[str, Any] = {}
        self._held: Optional[tuple[float, Optional[int]]] = None
        self._lock = threading.Lock()

    def _ask(self, which: str, sql: str) -> Any:
        dsn = self.primary if which == "primary" else self.standby
        conn = self._conns.get(which)
        if conn is None:
            conn = self._conns[which] = self._connect(dsn)
        try:
            return conn.execute(sql).fetchone()
        except Exception:
            self._conns.pop(which, None)
            try:
                conn.close()
            except Exception:  # noqa: BLE001 - already gone
                pass
            raise

    def behind(self) -> Optional[int]:
        with self._lock:
            now = self._clock()
            if self._held is not None and now - self._held[0] < POLL_SECONDS:
                return self._held[1]
            try:
                # standby first: the primary's position read after it is never older
                recovering, replayed = self._ask(
                    "standby", "SELECT pg_is_in_recovery(), pg_last_wal_replay_lsn()::text")
                (gap,) = self._ask("primary", "SELECT pg_wal_lsn_diff(pg_current_wal_lsn(), "
                                   f"'{_lsn(replayed)}'::pg_lsn)") if recovering else (None,)
                got = None if gap is None else max(0, int(gap))
            except Exception:  # noqa: BLE001 - unreadable: not current
                got = None
            self._held = (now, got)
            return got

    def current(self) -> bool:
        gap = self.behind()
        return gap is not None and gap <= MAX_BEHIND_BYTES


def _lsn(value: Any) -> str:
    """A WAL position as text (``X/Y``, hex), else ValueError: never pasted unchecked."""
    text = str(value or "")
    hi, sep, lo = text.partition("/")
    if not sep or not hi or not lo or len(text) > 17 \
            or any(c not in "0123456789ABCDEFabcdef" for c in hi + lo):
        raise ValueError("not a WAL position")
    return text


def _connect(dsn: str) -> Any:
    import psycopg
    return psycopg.connect(dsn, autocommit=True, connect_timeout=5,
                           application_name=(os.environ.get("PGAPPNAME") or "plx")[:50]
                           + "-lag")


def choose(primary: Optional[str], environ: Any = None,
           lag: Optional[Lag] = None) -> tuple[Optional[str], Optional[Lag]]:
    """(the DSN the warm-up reads, the standby's ``Lag`` when that is the standby, else
    None). The standby only when ``DSN_ENV`` names one, the primary is known and the
    standby is current now; anything else: the primary, as before."""
    standby = standby_dsn(environ)
    if not standby or not primary or standby == primary:
        return primary, None
    why_keys = keys_on_primary(environ)
    if why_keys:
        LOG.info("warm-up reads the primary: %s", why_keys)
        return primary, None
    lag = lag or Lag(primary, standby)
    gap = lag.behind()
    if gap is None or gap > STALE_BYTES:
        LOG.info("warm-up reads the primary: the standby is %s",
                 "unreadable" if gap is None else f"{gap // (1024 * 1024)} MB behind")
        return primary, None
    LOG.info("warm-up reads the standby (%d KB behind)", gap // 1024)
    return standby, lag


def wait_current(lag: Optional[Lag], stop: Optional[threading.Event] = None,
                 seconds: float = WAIT_SECONDS, sleep: Callable[[float], Any] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> bool:
    """Hold until the standby is current (at most ``seconds``); True when it is (or no
    standby is read), False when the wait ran out (the read-ahead goes on: it is still
    correct, only likelier to be read again by the API)."""
    if lag is None:
        return True
    end = clock() + seconds
    while not lag.current():
        if clock() >= end or (stop is not None and stop.is_set()):
            return False
        sleep(POLL_SECONDS)
    return True


def live_reads_enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    """Whether live read-only API queries may offload to ``PLX_WARM_STANDBY_DSN``."""
    env = os.environ if environ is None else environ
    raw = str(env.get(LIVE_READS_ENV, "1")).strip().lower()
    return raw not in ("0", "off", "false", "no")


def _default_door_stamp(dsn: str) -> Optional[int]:
    try:
        from operating.page_reads import door_stamp
        return door_stamp(dsn)
    except Exception:  # noqa: BLE001 - unreadable: fall back to primary
        return None


class LiveStandbyRouter:
    """Non-blocking, lag-guarded standby selector for read-only API queries.

    Once initialized, lag and door-stamp refreshes happen asynchronously in background
    threads so live request paths never stall waiting on a standby probe. Any probe error,
    excess replay lag, stale door stamp, or query failure falls back to primary and backs
    off for ``backoff_seconds``."""

    def __init__(self, *, max_lag_bytes: int = LIVE_MAX_LAG_BYTES,
                 backoff_seconds: float = LIVE_FAIL_BACKOFF_SECONDS,
                 poll_seconds: float = POLL_SECONDS,
                 clock: Callable[[], float] = time.monotonic,
                 lag_factory: Optional[Callable[[str, str], Lag]] = None,
                 stamp_reader: Optional[Callable[[str], Optional[int]]] = None) -> None:
        self.max_lag_bytes = max_lag_bytes
        self.backoff_seconds = backoff_seconds
        self.poll_seconds = poll_seconds
        self._clock = clock
        self._lag_factory = lag_factory or (lambda p, s: Lag(p, s, clock=clock))
        self._stamp_reader = stamp_reader or _default_door_stamp
        self._lock = threading.Lock()
        self._lags: dict[tuple[str, str], Lag] = {}
        self._state: dict[tuple[str, str], tuple[float, Optional[int]]] = {}
        self._probing: set[tuple[str, str]] = set()
        self._failed_until: dict[str, float] = {}
        self._stamps: dict[str, tuple[float, Optional[int]]] = {}

    def _lag_for(self, primary: str, standby: str) -> Lag:
        key = (primary, standby)
        with self._lock:
            lag = self._lags.get(key)
            if lag is None:
                lag = self._lags[key] = self._lag_factory(primary, standby)
            return lag

    def _probe_now(self, primary: str, standby: str) -> Optional[int]:
        key = (primary, standby)
        lag = self._lag_for(primary, standby)
        try:
            gap = lag.behind()
        except Exception:  # noqa: BLE001
            gap = None
        now = self._clock()
        with self._lock:
            self._state[key] = (now, gap)
            if gap is None:
                self._failed_until[standby] = now + self.backoff_seconds
            self._probing.discard(key)
        return gap

    def _gap(self, primary: str, standby: str, *, sync: bool = False) -> Optional[int]:
        key = (primary, standby)
        now = self._clock()
        with self._lock:
            if now < self._failed_until.get(standby, 0.0):
                return None
            held = self._state.get(key)
            if held is not None and now - held[0] < self.poll_seconds:
                return held[1]
            if sync or held is None:
                if key in self._probing:
                    return held[1] if held is not None else None
                self._probing.add(key)
                do_sync = True
            else:
                if key not in self._probing:
                    self._probing.add(key)
                    threading.Thread(target=self._probe_now, args=(primary, standby),
                                     name="standby-live-probe", daemon=True).start()
                return held[1]
        if do_sync:
            return self._probe_now(primary, standby)
        return None

    def _standby_door_stamp(self, standby: str) -> Optional[int]:
        now = self._clock()
        with self._lock:
            held = self._stamps.get(standby)
            if held is not None and now - held[0] < LIVE_DOOR_POLL_SECONDS:
                return held[1]
        got = self._stamp_reader(standby)
        with self._lock:
            self._stamps[standby] = (self._clock(), got)
        return got

    def read_dsn(self, primary: Optional[str], environ: Optional[Mapping[str, str]] = None,
                 *, min_door_stamp: Optional[int] = None,
                 sync: bool = False) -> Optional[str]:
        """Return the standby DSN when safe and within lag bounds, else ``primary``."""
        if not primary or not live_reads_enabled(environ):
            return primary
        standby = standby_dsn(environ)
        if not standby or standby == primary:
            return primary
        if keys_on_primary(environ):
            return primary
        gap = self._gap(primary, standby, sync=sync)
        if gap is None or gap > self.max_lag_bytes:
            return primary
        if min_door_stamp is not None:
            stamp = self._standby_door_stamp(standby)
            if stamp is None or stamp < min_door_stamp:
                return primary
        return standby

    def mark_failed(self, standby: Optional[str]) -> None:
        if not standby:
            return
        with self._lock:
            self._failed_until[standby] = self._clock() + self.backoff_seconds
            self._stamps.pop(standby, None)
        LOG.warning("standby live read failed: falling back to primary for %.0f s",
                    self.backoff_seconds)

    def reset(self) -> None:
        with self._lock:
            self._lags.clear()
            self._state.clear()
            self._probing.clear()
            self._failed_until.clear()
            self._stamps.clear()


_LIVE = LiveStandbyRouter()


def read_dsn(primary: Optional[str], environ: Optional[Mapping[str, str]] = None, *,
             min_door_stamp: Optional[int] = None) -> Optional[str]:
    """Select the standby DSN for a read-only API query when healthy and current, else ``primary``."""
    return _LIVE.read_dsn(primary, environ, min_door_stamp=min_door_stamp)


def mark_failed(standby: Optional[str]) -> None:
    """Record a standby read failure so live API queries fall back to primary cleanly."""
    _LIVE.mark_failed(standby)


def reset_live() -> None:
    """Reset cached live standby router state (tests)."""
    _LIVE.reset()



def _register_page_reads_router() -> None:
    from operating import page_reads
    page_reads.set_standby_router(
        lambda primary, min_door_stamp=None: read_dsn(primary, min_door_stamp=min_door_stamp),
        lambda standby: mark_failed(standby),
    )


_register_page_reads_router()
