"""A small thread-safe psycopg connection pool (stdlib + psycopg only).

Why not ``psycopg_pool``: the Workbench is stdlib-first and the needs here are small
(bounded size, borrow timeout, discard broken connections, per-connection session
defaults). Every new connection gets the search session defaults (``search_defaults``):
pgvector 0.8 iterative index scans, so a permission filter applied inside SQL does not
starve an HNSW scan of rows.

A connection is handed back clean: an open transaction is rolled back on return, and a
broken or closed connection is discarded rather than reused. An idle connection whose
server went away (Postgres restarted, the backend terminated) is found before it is lent
(``alive``) and replaced, so a restart costs no failed request.
"""
from __future__ import annotations

from contextlib import contextmanager
import logging
import os
import select
import threading
import time
from typing import Any, Callable, Iterator

import psycopg

from operating.pg import config

DEFAULT_EF_SEARCH = 100
# relaxed_order: the HNSW scan keeps going until enough rows pass the filter; results can
# come slightly out of order, so a dense query re-sorts its candidates (pgvector 0.8).
ITERATIVE_SCAN = "relaxed_order"
DEFAULT_MAX_SCAN_TUPLES = 20000
# A session that opened a transaction and then sat idle holds its locks and its snapshot
# (vacuum cannot clean past it); the server ends it after this long. 15 minutes: far past
# any request, short of a lock held overnight. ``None`` on a Pool keeps the server's own.
DEFAULT_IDLE_IN_TRANSACTION_MS = 15 * 60 * 1000
# Readable-socket rounds ``alive`` reads before it calls an idle connection live.
ALIVE_ROUNDS = 4

log = logging.getLogger(__name__)

# A pooled connection idle this long is closed (``PLX_PG_IDLE_KEEP_SECONDS``; 0 or less:
# kept for ever, as before). Every Ask session is a host process with its own pools, and
# the API keeps up to ~20 of them warm or spare; each kept the connections of its last
# question (6-8) for as long as it lived, so idle hosts filled max_connections and the
# live API was refused connections (11-18, 3:46-4:12 PM ET). A new connection on the
# local socket costs milliseconds; an idle one costs a server slot. 15 s, not 60: at 60
# the API's idle logins alone (~50 at rest, up to 100 in a warm-up) filled the role's 100
# and a deploy found no room for a second API (11-21 9:14 AM ET, cold restart).
IDLE_KEEP_ENV = "PLX_PG_IDLE_KEEP_SECONDS"
IDLE_KEEP_SECONDS = 15.0
# And at most this many idle per pool (``PLX_PG_IDLE_KEPT_MAX``; one returned past it is
# closed): ~20 hosts x 3 pools, so idle hosts hold a bounded handful (cap 1-2 per host).
IDLE_KEPT_MAX_ENV = "PLX_PG_IDLE_KEPT_MAX"
IDLE_KEPT_MAX = 2
REAP_EVERY_SECONDS = 5.0    # so none is kept idle past ~IDLE_KEEP_SECONDS + 5
_REAP_LOCK = threading.Lock()
_REAPERS: list[Any] = []          # weak references to each pool's ``reap(now)``
_REAP_THREAD: list[threading.Thread] = []


def idle_keep_seconds(environ: Any = None) -> float | None:
    """Seconds a pooled connection may stay idle (``IDLE_KEEP_ENV``); None: for ever."""
    import os
    raw = str((os.environ if environ is None else environ).get(IDLE_KEEP_ENV, "")).strip()
    if not raw:
        return IDLE_KEEP_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return IDLE_KEEP_SECONDS
    return None if value <= 0 else value


def idle_kept_max(environ: Any = None) -> int:
    """How many idle connections one pool keeps (``IDLE_KEPT_MAX_ENV``, at least 0)."""
    import os
    raw = str((os.environ if environ is None else environ).get(IDLE_KEPT_MAX_ENV, "")).strip()
    try:
        return max(0, int(raw)) if raw else IDLE_KEPT_MAX
    except ValueError:
        return IDLE_KEPT_MAX


def expired(idle: list[tuple[Any, float]], now: float) -> tuple[list[tuple[Any, float]],
                                                                  list[Any]]:
    """``idle`` (connection, idle since) split into those kept and those past
    ``idle_keep_seconds`` at ``now`` (to close)."""
    keep = idle_keep_seconds()
    if keep is None:
        return idle, []
    kept = [(conn, since) for conn, since in idle if now - since <= keep]
    return kept, [conn for conn, since in idle if now - since > keep]


def close_quietly(conns: list[Any]) -> None:
    for conn in conns:
        try:
            conn.close()
        except Exception:  # noqa: BLE001 - a connection already gone closes as it can
            pass


def reap_idle(reap: Callable[[float], None]) -> None:
    """Have ``reap(now)`` (a pool's: close its connections idle too long) called every
    ``REAP_EVERY_SECONDS`` by this process's one daemon thread, for as long as its owner
    lives (a bound method is held weakly). Started on the first registration."""
    import weakref
    ref: Any = weakref.WeakMethod(reap) if hasattr(reap, "__self__") else (lambda: reap)
    with _REAP_LOCK:
        _REAPERS.append(ref)
        if _REAP_THREAD and _REAP_THREAD[0].is_alive():
            return
        thread = threading.Thread(target=_reap_loop, name="plx-pg-idle-reaper", daemon=True)
        _REAP_THREAD[:] = [thread]
        thread.start()


def reap_now(now: float | None = None) -> None:
    """One round of every registered pool's reap (the thread's; tests call it)."""
    now = time.monotonic() if now is None else now
    with _REAP_LOCK:
        live = [(ref, ref()) for ref in _REAPERS]
        _REAPERS[:] = [ref for ref, fn in live if fn is not None]
    for _ref, fn in live:
        if fn is None:
            continue
        try:
            fn(now)
        except Exception:  # noqa: BLE001 - one pool's failure never stops the others
            log.warning("postgres pool: idle reap failed", exc_info=True)


def _reap_loop() -> None:
    while True:
        time.sleep(REAP_EVERY_SECONDS)
        reap_now()


def _forget_inherited() -> None:
    """A forked child reaps none of its parent's pools: closing an inherited connection
    sends the server a Terminate on the PARENT's session (its socket is shared), and the
    parent's own thread is gone in the child, so the child's first pool would start a
    reaper over every inherited registration. Its session budget is its own too (a new
    lock: the parent's may be held by a thread the child does not have)."""
    global _REAP_LOCK, _BUDGET_LOCK
    _REAP_LOCK = threading.Lock()
    _BUDGET_LOCK = threading.Lock()
    _BUDGET[:] = [None, None]
    _REAPERS.clear()
    _REAP_THREAD.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_forget_inherited)


def app_name(default: str) -> str:
    """A connection's ``application_name``: the process's ``PGAPPNAME`` (a unit's own name),
    else ``default`` (the kind of pool), so the connection alarm can name who holds them."""
    return (os.environ.get("PGAPPNAME") or default)[:63]


def alive(conn: Any) -> bool:
    """Whether an idle connection can still run a statement, told without a round trip:
    not closed or broken, and nothing on its socket says the server ended the session.
    An idle connection has nothing to read unless the server sent something unasked (a
    notice, a parameter, or the FATAL message and end-of-stream of a terminated
    backend); that input is read (never blocking: libpq's socket is non-blocking), and a
    server that went away marks the connection bad; one that spoke unasked but did not
    close the stream yet is asked once with an empty query. A stand-in without ``pgconn`` is
    judged by its ``closed`` / ``broken`` flags alone."""
    if getattr(conn, "closed", False) or getattr(conn, "broken", False):
        return False
    pgconn = getattr(conn, "pgconn", None)
    if pgconn is None:
        return True
    try:
        unasked = False
        for _ in range(ALIVE_ROUNDS):
            if not select.select([pgconn.socket], [], [], 0)[0]:
                break
            unasked = True
            pgconn.consume_input()
        if pgconn.status != psycopg.pq.ConnStatus.OK:
            return False
        if unasked:
            # the server spoke unasked and the stream is still open: its FATAL message
            # can come before its end-of-stream, so ask once (an empty query, no
            # statement and no transaction change)
            result = pgconn.exec_(b"")
            return (pgconn.status == psycopg.pq.ConnStatus.OK
                    and result.status == psycopg.pq.ExecStatus.EMPTY_QUERY)
        return True
    except (psycopg.Error, OSError, ValueError):
        return False


def search_default_statements(*, ef_search: int = DEFAULT_EF_SEARCH,
                              max_scan_tuples: int = DEFAULT_MAX_SCAN_TUPLES,
                              local: bool = False) -> list[str]:
    """``search_defaults``' statements, in order (validated the same way)."""
    for name, value in (("ef_search", ef_search), ("max_scan_tuples", max_scan_tuples)):
        if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 10**7:
            raise ValueError(f"hnsw_{name}_invalid:{value!r}")
    scope = "LOCAL " if local else ""
    # The vector library registers the hnsw.* settings; using its type loads it (no
    # superuser LOAD needed), so the SETs after it are validated now, not kept as
    # placeholders (in one simple-query string each statement runs before the next).
    return ["SELECT '[0]'::vector", f"SET {scope}hnsw.iterative_scan = {ITERATIVE_SCAN}",
            f"SET {scope}hnsw.ef_search = {int(ef_search)}",
            f"SET {scope}hnsw.max_scan_tuples = {int(max_scan_tuples)}"]


def search_defaults(conn: psycopg.Connection, *, ef_search: int = DEFAULT_EF_SEARCH,
                    max_scan_tuples: int = DEFAULT_MAX_SCAN_TUPLES,
                    local: bool = False) -> None:
    """Set the pgvector session defaults on ``conn``: ``hnsw.iterative_scan =
    relaxed_order``, ``hnsw.ef_search`` and ``hnsw.max_scan_tuples``. ``local`` scopes them
    to the current transaction (``SET LOCAL``)."""
    statements = search_default_statements(ef_search=ef_search,
                                           max_scan_tuples=max_scan_tuples, local=local)
    with conn.cursor() as cur:
        for statement in statements:
            cur.execute(statement)


# A new connection refused because the server or the role is at its connection limit
# ("too many connections", SQLSTATE 53300) is tried again for up to this long
# (``PLX_PG_FULL_WAIT_SECONDS``; 0: refused at once, as before). Every other request's
# connections free in seconds (each Ask's host returns its own after each call), so a
# burst of Asks waits a moment for a slot instead of failing every tool call in 0.1 s
# and answering "try again later" (11-19: 57 of 187 hard-set calls failed so).
FULL_WAIT_ENV = "PLX_PG_FULL_WAIT_SECONDS"
FULL_WAIT_SECONDS = 20.0
_FULL_WORDS = ("too many connections", "remaining connection slots are reserved",
               "sorry, too many clients")


def full_wait_seconds(environ: Any = None) -> float:
    """Seconds a connection refused at the limit is tried again (``FULL_WAIT_ENV``)."""
    raw = str((os.environ if environ is None else environ).get(FULL_WAIT_ENV, "")).strip()
    try:
        return max(0.0, float(raw)) if raw else FULL_WAIT_SECONDS
    except ValueError:
        return FULL_WAIT_SECONDS


def at_limit(exc: BaseException) -> bool:
    """Whether ``exc`` is a connection refused because the server or the role holds as
    many connections as it may (SQLSTATE 53300; libpq's connect errors carry the
    server's message, not always its code)."""
    if getattr(exc, "sqlstate", None) == "53300":
        return True
    text = str(exc).lower()
    return isinstance(exc, psycopg.OperationalError) and any(w in text for w in _FULL_WORDS)


# At most this many Postgres sessions open at once in one process (``PLX_PG_SESSIONS_MAX``;
# unset or 0: no bound, as before). Set for the warm-up process (``warm_process``): its
# read workers, check workers and their stores each kept logins of their own, and a
# warm-up pass held the API's whole share of the role (100 of 100, 11-21 9:14 AM ET), so
# the deploy found no room for a second API and its live requests were refused logins.
# Bounded, a read-ahead waits for a slot (the process's idle logins closed first) instead.
SESSIONS_MAX_ENV = "PLX_PG_SESSIONS_MAX"


class SessionsFull(psycopg.OperationalError):
    """No session free in this process's budget within the wait (``SessionBudget``)."""


class SessionBudget:
    """This process's open Postgres sessions, at most ``most`` at once. A session counts
    from the moment its login starts until its connection is closed (or collected); taking
    one when all are in use closes this process's idle logins (``reap_now`` as if each
    were idle past ``idle_keep_seconds``: kept in a pool, returned to it a moment ago, a
    held store connection between statements) and then waits, with a growing pause, for a
    lent one to come back (closed so) or close."""

    def __init__(self, most: int) -> None:
        import weakref
        self.most = most
        self._ref = weakref.ref
        self._lock = threading.Lock()
        self._held: list[Any] = []      # weak references to open connections
        self._starting = 0              # logins under way

    def _open_now(self) -> int:
        self._held = [ref for ref in self._held
                      if (conn := ref()) is not None and not getattr(conn, "closed", True)]
        return len(self._held) + self._starting

    def in_use(self) -> int:
        with self._lock:
            return self._open_now()

    def take(self, open_: Callable[[], Any], wait: float) -> Any:
        """``open_()`` once a session is free within ``wait`` seconds, else ``SessionsFull``."""
        deadline = time.monotonic() + max(0.0, wait)
        pause, reaped = 0.02, False
        while True:
            with self._lock:
                if self._open_now() < self.most:
                    self._starting += 1
                    break
            if not reaped:   # the idle logins of this process make room first
                reaped = True
                keep = idle_keep_seconds()
                reap_now(time.monotonic() + (keep if keep is not None else 0.0) + 1.0)
                continue
            reaped = False   # each round: a lent one handed back since is idle now
            left = deadline - time.monotonic()
            if left <= 0:
                raise SessionsFull(f"too many connections in this process ({self.most}, "
                                   f"{SESSIONS_MAX_ENV})")
            time.sleep(min(pause, left))
            pause = min(pause * 2, 0.1)   # a slot frees in ms: poll it often
        try:
            conn = open_()
        except BaseException:
            with self._lock:
                self._starting -= 1
            raise
        with self._lock:
            self._starting -= 1
            self._held.append(self._ref(conn))
        return conn


_BUDGET: list[Any] = [None, None]   # (the setting it was made for, the budget)
_BUDGET_LOCK = threading.Lock()


def session_budget(environ: Any = None) -> SessionBudget | None:
    """This process's ``SessionBudget`` (``SESSIONS_MAX_ENV``), None when unbounded."""
    raw = str((os.environ if environ is None else environ).get(SESSIONS_MAX_ENV, "")).strip()
    try:
        most = int(raw) if raw else 0
    except ValueError:
        most = 0
    if most <= 0:
        return None
    with _BUDGET_LOCK:   # one per process and setting, even when first asked at once
        if _BUDGET[0] != (os.getpid(), most):
            _BUDGET[:] = [(os.getpid(), most), SessionBudget(most)]   # a forked child: its own
        return _BUDGET[1]


def when_free(open_: Callable[[], Any], seconds: float | None = None) -> Any:
    """``open_()`` (it makes one connection), tried again with a growing pause while it is
    refused at the connection limit (``at_limit``), for at most ``seconds``
    (``full_wait_seconds``); any other error, or the limit still hit then, is raised.
    Within this process's session budget (``session_budget``), waited for as long."""
    sessions = session_budget()
    if sessions is not None:
        return sessions.take(lambda: _when_free(open_, seconds),
                             full_wait_seconds() if seconds is None else float(seconds))
    return _when_free(open_, seconds)


def _when_free(open_: Callable[[], Any], seconds: float | None = None) -> Any:
    budget = full_wait_seconds() if seconds is None else max(0.0, float(seconds))
    deadline = time.monotonic() + budget
    pause = 0.05
    while True:
        try:
            return open_()
        except psycopg.OperationalError as exc:
            left = deadline - time.monotonic()
            if not at_limit(exc) or left <= 0:
                raise
            time.sleep(min(pause, left))
            pause = min(pause * 2, 1.0)


def connect(dsn: str | None = None, *, attach_keys: bool = True,
            **kwargs: Any) -> psycopg.Connection:
    """A new connection (``application_name``: ``app_name``), waiting for a slot while
    the server or the role is at its connection limit (``when_free``). In a writer process
    (``operating.crypto.comms.key_role``: builds, delta, capture writers) with comms keys
    needed, the session gets the database-open key that opens and seals message text in the
    database (``attach``; ``attach_keys`` False: the key table's own connection). A reader
    process's connections (the API's pools) get no key here: the permission door loads the
    reader's own pack when it reads (``comms.attach_door``)."""
    conn = when_free(lambda: psycopg.connect(
        dsn or config.dsn(), application_name=app_name("plx-workbench"), **kwargs))
    if attach_keys:
        from operating.crypto import comms
        try:
            if comms.keys_needed() and comms.key_role() == "writer":
                comms.attach(conn)
        except BaseException:
            conn.close()
            raise
    return conn


class PoolTimeout(RuntimeError):
    pass


class Pool:
    def __init__(self, dsn: str | None = None, *, max_size: int = 8, timeout: float | None = 10.0,
                 configure: Callable[[psycopg.Connection], None] | None = None,
                 connect_timeout: int | None = None,
                 statement_timeout_ms: int | None = None,
                 idle_in_transaction_ms: int | None = DEFAULT_IDLE_IN_TRANSACTION_MS) -> None:
        """``idle_in_transaction_ms``: how long a lent connection may sit idle inside a
        transaction before the server ends it (None: the server's; 0: never);
        ``connect_timeout``: seconds a new connection may take (None: libpq's, which
        waits as long as the network does); ``statement_timeout_ms``: the longest any
        statement on a lent connection runs (None: the server's)."""
        if max_size < 1:
            raise ValueError("pool_max_size_invalid")
        self.connect_timeout, self.statement_timeout_ms = connect_timeout, statement_timeout_ms
        if idle_in_transaction_ms is not None and (
                not isinstance(idle_in_transaction_ms, int)
                or isinstance(idle_in_transaction_ms, bool) or idle_in_transaction_ms < 0):
            raise ValueError("pool_idle_in_transaction_invalid")
        self.idle_in_transaction_ms = idle_in_transaction_ms
        self.dsn = dsn or config.dsn()
        self.max_size = max_size
        self.timeout = timeout
        self._configure = configure if configure is not None else self._default_configure
        # the default configure's settings ride in the hand-back's one round trip
        self._defaults_in_reset = configure is None
        self._idle: list[tuple[psycopg.Connection, float]] = []   # (connection, idle since)
        self._open = 0
        self._closed = False
        self._cond = threading.Condition()
        reap_idle(self._reap)

    @staticmethod
    def _default_configure(conn: psycopg.Connection) -> None:
        search_defaults(conn)
        conn.commit()

    def _new(self) -> psycopg.Connection:
        conn = connect(self.dsn, **({"connect_timeout": max(1, int(self.connect_timeout))}
                                    if self.connect_timeout is not None else {}))
        try:
            self._limits(conn)
            conn.commit()
            self._configure(conn)
        except BaseException:
            conn.close()
            raise
        return conn

    def _limits(self, conn: psycopg.Connection) -> None:
        """The pool's statement time limit and idle-in-transaction limit, set on a new connection and set again after
        every ``RESET ALL`` (which would otherwise put the server's limit back, so the
        cap held on a connection's first borrow only)."""
        with conn.cursor() as cur:
            for statement in self._limit_statements():
                cur.execute(statement)

    def _limit_statements(self) -> list[str]:
        out = []
        if self.statement_timeout_ms is not None:
            out.append(f"SET statement_timeout = {int(self.statement_timeout_ms)}")
        if self.idle_in_transaction_ms is not None:
            out.append("SET idle_in_transaction_session_timeout = "
                       f"{int(self.idle_in_transaction_ms)}")
        return out

    def _take(self) -> psycopg.Connection | None:
        """An idle connection, or None after reserving a slot for a new one."""
        deadline = None if self.timeout is None else time.monotonic() + self.timeout
        with self._cond:
            while True:
                if self._closed:
                    raise RuntimeError("pool_closed")
                while self._idle:
                    conn, _since = self._idle.pop()
                    if alive(conn):
                        return conn
                    self._open -= 1
                    log.warning("postgres pool: dropped a lost idle connection; a new "
                                "one replaces it")
                    try:
                        conn.close()
                    except Exception:  # noqa: BLE001 - already gone
                        pass
                if self._open < self.max_size:
                    self._open += 1
                    return None
                if deadline is None:
                    self._cond.wait()    # a pool made with timeout=None queues without end
                    continue
                left = deadline - time.monotonic()
                if left <= 0:
                    raise PoolTimeout("pool_timeout")
                self._cond.wait(left)

    def _release(self, conn: psycopg.Connection | None, *, keep: bool) -> None:
        with self._cond:
            if keep and conn is not None and not self._closed \
                    and len(self._idle) < idle_kept_max():
                self._idle.append((conn, time.monotonic()))
            else:
                self._open -= 1
                if conn is not None:
                    conn.close()
            self._cond.notify()

    @contextmanager
    def connection(self) -> Iterator[psycopg.Connection]:
        from operating.call_phases import phase
        with phase("pool.wait"):   # a tool call's wait for a free connection (its _meta)
            conn = self._take()
        if conn is None:
            try:
                conn = self._new()
            except BaseException:
                self._release(None, keep=False)
                raise
        try:
            yield conn
        finally:
            self._release(conn, keep=self._reset(conn))

    def _reset(self, conn: psycopg.Connection) -> bool:
        """Hand-back after every borrow, ok or failed: roll back an open transaction,
        restore the connection attributes, ``RESET ALL`` session settings a borrower
        changed and re-apply the statement time limits and the defaults. Any failure: the
        connection is discarded.

        The reset and the limits go in ONE round trip (one simple-query string run outside
        a transaction), and so do the default search settings: the old sequence (BEGIN,
        RESET ALL, each SET, COMMIT, the vector probe, three SETs, COMMIT) was ten round
        trips per borrow, and on a busy API each one waits for the interpreter lock again
        (11-21: a third of an Insights tile's time was hand-backs)."""
        if conn.closed or conn.broken:
            return False
        try:
            if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                conn.rollback()
            conn.autocommit = True   # the reset string is its own statements, no BEGIN
            conn.read_only = None
            conn.isolation_level = None
            conn.execute(self._reset_sql())
            conn.autocommit = False
            if not self._defaults_in_reset:
                self._configure(conn)
            if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                conn.commit()
        except psycopg.Error:
            return False
        return not conn.closed and not conn.broken

    def _reset_sql(self) -> str:
        """``RESET ALL``, then the pool's limits (``_limits``) and, for a pool on the
        default configure, the search defaults (``search_defaults``), as one string."""
        parts = ["RESET ALL", *self._limit_statements()]
        if self._defaults_in_reset:
            parts += search_default_statements()
        return "; ".join(parts)

    def _reap(self, now: float) -> None:
        """Close the connections idle past ``idle_keep_seconds`` (their slots free)."""
        with self._cond:
            self._idle, gone = expired(self._idle, now)
            self._open -= len(gone)
            if gone:
                self._cond.notify_all()
        close_quietly(gone)

    def close(self) -> None:
        with self._cond:
            self._closed = True
            idle, self._idle = self._idle, []
            self._open -= len(idle)
            self._cond.notify_all()
        for conn, _since in idle:
            conn.close()
