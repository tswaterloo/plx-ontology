"""Per-call time limits on the agent's tools, enforced inside the MCP host.

The host serves one call at a time and keeps the session's evidence (the handles the
answer gate binds claims to), so a call cannot be abandoned from outside: a slow call
would hold the host and the answer gate behind it until the session is killed (measured:
``plx.investigate`` 109 s and 181 s, ``plx.object`` 110 s, ``plx.around`` 105 s against a
150 s session). Here each call runs under its tool's limit:

* ``plx.investigate`` gets its own ``time_budget_ms`` just under the limit, so it stops
  between primitives and returns its partial chain (what it read, with a
  ``time_budget`` gap): a bounded result, never an error;
* any other call is interrupted at its limit (a real-time interval timer on the host's
  main thread raises ``ToolTimedOut``, a ``BaseException`` so a tool's own broad
  ``except Exception`` cannot swallow it) and answered ``tool_timed_out`` with the limit
  and what to do instead; the host's own state unwinds through its ``with`` blocks and
  the next call is served;
* a store statement still running at the limit is interrupted (``interruptible``: the
  store connection's progress handler), so the timer's interrupt is not held up behind
  one long SQLite statement;
* the answer gate (``plx.case_get``) is never limited.

Limits (``LIMITS``) are set from the measured per-tool times of 3,700 sessions' calls
(p95 and p99, deep-a/c, deep-messy-*): a little above each tool's p99,
so they cut only the outliers. Every limit is also cut to the session's submit deadline
(``DEADLINE_ENV``, set by the agent's tool gate): no call runs into the time the agent
needs to submit, so a slow call can never push the session past its cap.

Switched on per host process by ``LIMITS_ENV`` (the agent's budgeted session sets it,
``agent_session.ClaudeCodeAgent``); off, nothing changes. Stdlib only.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
import signal
import threading
import time
from typing import Any, Callable, Iterator, Mapping

LIMITS_ENV = "PLX_TOOL_CALL_LIMITS"        # "on": the default limits
DEADLINE_ENV = "PLX_TOOL_CALL_DEADLINE"    # wall-clock second every call must end by
# A host started before its session (``agent_session.HostSpares``) reads that second from
# this file instead, written when a session takes the host; unwritten: no deadline yet.
DEADLINE_FILE_ENV = "PLX_TOOL_CALL_DEADLINE_FILE"

# Seconds per tool (measured p95 / p99 / max over 3,700 sessions' calls):
# read 3.4/5.2/13.8, documents 23.6/32.3/38.9, find 19.0/28.0/35.4, object 6.1/38.5/110,
# around 26.1/105/105, timeline 25.7, schema 12.0/18.6, investigate (all plans)
# 40/85/181 (chain and late_po plans are the slow tail), process 7.2, agenda 4.6.
LIMITS = {
    "plx.read": 20.0,
    "plx.documents": 40.0,
    "plx.find": 40.0,
    "plx.object": 30.0,
    "plx.around": 30.0,
    "plx.timeline": 30.0,
    "plx.schema": 25.0,
    "plx.investigate": 45.0,
    "plx.process": 30.0,
    "plx.compare": 30.0,
    "plx.identity": 30.0,
    "plx.aggregate": 45.0,
    "plx.agenda": 30.0,
    "plx.query": 60.0,
    "plx.table": 25.0,
    "plx.business": 25.0,
}
# a tool not listed in LIMITS has none (owner 11-23: the Ask's tools - plx.sql, plx.search, plx.open,
# plx.read_document, plx.legs, plx.insight, the write tools - never had a listed limit and a
# default of 45 s stopped them; the limits stay only for the older agents' tools above)
# never limited: the answer gate, and the Ask's evidence reads (no cut-offs: a read the Ask sends runs to its end and returns what it found). plx.open and
# plx.search call plx.read / plx.documents in process and the host's internal comms and
# records reads under them: those internal names are exempt too (plx.read, plx.documents and
# plx.find, which other agents call themselves, keep their limits).
EXEMPT = frozenset({"plx.case_get", "plx.sql", "plx.search", "plx.open",
                    "plx.purchase_order_package", "plx.party_relationship_brief",
                    "plx.shipment_cost_package", "plx.pricing_catalog_brief",
                    "plx.sql_comms_search", "plx.sql_comms_open", "plx.sql_records_search"})
# plx.investigate's own budget stops between primitives: room left for its last one.
INVESTIGATE_MARGIN = 8.0
# Below this many seconds a call is not started (it could not finish usefully).
MIN_SECONDS = 2.0


class ToolTimedOut(BaseException):
    """A tool call passed its limit (``bounded``). A ``BaseException``: tool code's broad
    ``except Exception`` handlers do not swallow it."""


def enabled(environ: Mapping[str, str] | None = None) -> bool:
    return (environ if environ is not None else os.environ).get(LIMITS_ENV) == "on"


def listed_limit(name: Any) -> float | None:
    """The seconds ``LIMITS`` lists for ``name``; None for a tool with no listed limit and
    for an exempt one (the Ask's tools, the answer gate): nothing stops those calls. The one
    definition ``limit_for`` and the pool's watch thread share."""
    if name in EXEMPT:
        return None
    return LIMITS.get(str(name))


def limit_for(name: Any, environ: Mapping[str, str] | None = None,
              now: float | None = None) -> float | None:
    """Seconds ``name`` may run now: its ``LIMITS`` entry cut to the session's submit
    deadline; 0 when the deadline has passed; None when limits are off or the tool is
    exempt. An unreadable deadline is ignored (the per-tool limit still holds)."""
    environ = environ if environ is not None else os.environ
    if not enabled(environ) or name in EXEMPT:
        return None
    limit = listed_limit(name)
    if limit is None:
        return None
    given = environ.get(DEADLINE_ENV)
    if not given and environ.get(DEADLINE_FILE_ENV):
        try:
            with open(environ[DEADLINE_FILE_ENV], encoding="utf-8") as handle:
                given = handle.read(64)
        except OSError:
            given = None
    try:
        deadline = float(given or "")
    except ValueError:
        deadline = None
    if deadline is not None:
        left = deadline - (time.time() if now is None else now)
        limit = min(limit, max(0.0, left))
    return limit


def clamp_arguments(name: Any, arguments: Mapping[str, Any], limit: float | None
                    ) -> dict[str, Any]:
    """``plx.investigate``'s arguments with ``time_budget_ms`` no larger than the limit
    leaves room for (its own budget returns a partial chain before the timer fires);
    any other call's arguments unchanged."""
    out = dict(arguments)
    if name != "plx.investigate" or limit is None:
        return out
    room = int(max(1.0, limit - INVESTIGATE_MARGIN) * 1000)
    asked = out.get("time_budget_ms")
    if not isinstance(asked, int) or isinstance(asked, bool) or asked > room:
        out["time_budget_ms"] = room
    return out


# One SQLite statement is C code: the limit's signal handler runs only once it returns,
# and one full-text or substring statement on the full store ran for minutes (measured:
# a prose plx.documents query 330 s against a 40 s limit). The store connection checks
# the thread's SQL deadline every ``PROGRESS_STEPS`` VM steps (``interruptible``) and
# interrupts the statement past it (``sqlite3.OperationalError: interrupted``).
PROGRESS_STEPS = 20_000
# The SQL deadline trails the call's timer by this much, so the timer's ``ToolTimedOut``
# is pending when an interrupted statement returns: a tool that swallows the interrupt
# never returns a result read in part.
SQL_GRACE = 0.05
_SQL_DEADLINE: ContextVar[float | None] = ContextVar("plx_sql_deadline", default=None)


def _past_deadline() -> int:
    deadline = _SQL_DEADLINE.get()
    return int(cancelled() or (deadline is not None and time.monotonic() >= deadline))


def seconds_left() -> float | None:
    """Seconds before this thread's SQL deadline (``sql_deadline``: a bounded call's
    limit); None when no deadline is set; 0 once the work's ``Cancel`` is set (nobody
    waits for it any more), whatever the deadline."""
    if cancelled():
        return 0.0
    deadline = _SQL_DEADLINE.get()
    return None if deadline is None else deadline - time.monotonic()


# ---- request-scoped cancellation ---------------------------------------------------
# A read a person's request waits for (the app's server: ``operator_api.serving.Worker.run``)
# carries that request's ``Cancel``; the request's connection closing (the browser left or
# reloaded) sets it. From then on the work's thread has no time left (``seconds_left`` 0,
# a SQLite statement interrupted at its next progress check) and a Postgres statement under
# way is cancelled on the server (``on_cancel``: ``PgCompatConnection.execute``), so the
# worker is free for the next reader instead of finishing a read nobody will see. Work no
# request owns (a shared read others join, the warm-up, a kept page's refresh) has none.


class Cancel:
    """Set once nobody waits for the work any more. ``set`` is idempotent and calls each
    canceller registered then (``on_cancel``) once, on its own thread (a Postgres cancel
    is a network round trip, never run on the server's event loop). A canceller under way
    is waited for by its statement's ``on_cancel`` before the statement's connection is
    let go (``settled``), so a late cancel never lands on the next statement there."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._calls: dict[int, Callable[[], Any]] = {}
        self._fired: dict[int, threading.Event] = {}
        self._next = 0

    def is_set(self) -> bool:
        return self._event.is_set()

    def set(self) -> None:
        with self._lock:
            if self._event.is_set():
                return
            self._event.set()
            calls = [(call, self._fired.setdefault(token, threading.Event()))
                     for token, call in self._calls.items()]
            self._calls.clear()
        if calls:
            threading.Thread(target=_call_all, args=(calls,), name="request-cancel",
                             daemon=True).start()

    def add(self, call: Callable[[], Any]) -> int | None:
        """Register ``call``; None (not registered) when already set."""
        with self._lock:
            if self._event.is_set():
                return None
            self._next += 1
            self._calls[self._next] = call
            return self._next

    def remove(self, token: int | None) -> "threading.Event | None":
        """Unregister ``token``; the event its canceller sets once made, when ``set``
        already started it (None: never fired, nothing to wait for)."""
        if token is None:
            return None
        with self._lock:
            self._calls.pop(token, None)
            return self._fired.pop(token, None)


# how long a statement's end waits for its own cancel under way to be made (a Postgres
# cancel's own connect timeout is 5 s); past it the connection is not reused (``settle``)
CANCEL_SETTLE_SECONDS = 6.0


def _call_all(calls: list) -> None:
    for call, done in calls:
        try:
            call()
        except Exception:  # noqa: BLE001 - a cancel that fails leaves the statement's own limit
            pass
        finally:
            done.set()


_CANCEL: ContextVar["Cancel | None"] = ContextVar("plx_cancel", default=None)


def current_cancel() -> "Cancel | None":
    return _CANCEL.get()


def cancelled() -> bool:
    """The work this thread runs was cancelled (``Cancel``)."""
    cancel = _CANCEL.get()
    return cancel is not None and cancel.is_set()


@contextmanager
def cancel_scope(cancel: "Cancel | None") -> Iterator[None]:
    """Run the block as work owned by ``cancel``; None: owned by no request (a read
    others share, kept for the next request, is never cut by the one that started it)."""
    token = _CANCEL.set(cancel)
    try:
        yield
    finally:
        _CANCEL.reset(token)


@contextmanager
def on_cancel(call: Callable[[], Any],
              settle: Callable[[bool], Any] | None = None) -> Iterator[None]:
    """Run the block (one store statement) with ``call`` (its server-side cancel) made
    when this thread's work is cancelled meanwhile; already cancelled: the statement is
    not started (``sqlite3.OperationalError("interrupted")``, as a deadline's).

    A cancel made for the block is waited for before the block's end returns (the cancel
    is sent from another thread and reaches the server a moment later: let go at once,
    the connection's next statement, another reader's, was cancelled in its place; review
    of a4577dca1e, 51 in 300), then ``settle(made)`` runs, still holding the connection:
    it absorbs a cancel that arrived after the statement ended (``made`` False: the cancel
    did not finish in ``CANCEL_SETTLE_SECONDS``; the connection must not be reused)."""
    cancel = _CANCEL.get()
    if cancel is None:
        yield
        return
    token = cancel.add(call)
    if token is None:
        import sqlite3
        raise sqlite3.OperationalError("interrupted")
    try:
        yield
    finally:
        fired = cancel.remove(token)
        if fired is not None:
            made = fired.wait(CANCEL_SETTLE_SECONDS)
            if settle is not None:
                settle(made)


def interruptible(conn: Any) -> None:
    """Have ``conn`` (a ``sqlite3.Connection``) interrupt a statement running past the
    SQL deadline of the thread running it (``sql_deadline``); none set: never."""
    conn.set_progress_handler(_past_deadline, PROGRESS_STEPS)


@contextmanager
def sql_deadline(at: float | None) -> Iterator[None]:
    """Statements on an ``interruptible`` connection in this thread end by the monotonic
    second ``at`` (an earlier deadline already set stays); None: no new deadline. A
    statement interrupted at it raises ``sqlite3.OperationalError``: the caller must
    treat anything returned after ``at`` as unread."""
    current = _SQL_DEADLINE.get()
    token = _SQL_DEADLINE.set(at if current is None or (at is not None and at < current)
                              else current)
    try:
        yield
    finally:
        _SQL_DEADLINE.reset(token)


# A whole-table fact read on Postgres (``TraverseTools._store_cached``) is not cut at the
# SQL deadline by default: a page's read that outran its request goes on, and the facts
# it reads serve the background read that keeps the page. Inside ``facts_cut`` it is cut
# there (``PgCompatConnection.deadline_bounded``): for a step that would rather report
# "not checked" than wait out a whole-table read (a briefing's involvement checks, 4 s,
# held 4 minutes by one cold link-slice read while the facts were not kept).
_FACTS_CUT: ContextVar[bool] = ContextVar("plx_facts_cut", default=False)


def facts_cut_now() -> bool:
    """True inside ``facts_cut``: a Postgres fact read ends at the SQL deadline."""
    return _FACTS_CUT.get()


@contextmanager
def facts_cut(at: float) -> Iterator[None]:
    """``sql_deadline(at)``, with the whole-table fact reads on Postgres cut at it too
    (``facts_cut_now``): a cut read raises ``sqlite3.OperationalError("interrupted")``
    and keeps nothing; the caller must count what it could not read."""
    token = _FACTS_CUT.set(True)
    try:
        with sql_deadline(at):
            yield
    finally:
        _FACTS_CUT.reset(token)


@contextmanager
def bounded(limit: float | None) -> Iterator[None]:
    """Run the block under ``limit`` seconds: ``ToolTimedOut`` at the limit (at once when
    less than ``MIN_SECONDS`` is left). None, or a host not on its main thread (a signal
    timer serves only that thread), runs it unbounded."""
    if limit is None:
        yield
        return
    if limit < MIN_SECONDS:
        raise ToolTimedOut()
    if threading.current_thread() is not threading.main_thread() \
            or not hasattr(signal, "setitimer"):
        yield
        return
    armed = [True]
    fired = [False]

    def fire(_signum: int, _frame: Any) -> None:
        if armed[0]:
            armed[0] = False
            fired[0] = True
            raise ToolTimedOut()

    previous = signal.signal(signal.SIGALRM, fire)
    outer_left, _outer_every = signal.setitimer(signal.ITIMER_REAL, float(limit))
    started = time.monotonic()
    try:
        try:
            with sql_deadline(time.monotonic() + float(limit) + SQL_GRACE):
                yield
        except ToolTimedOut:
            raise
        except Exception:
            # The timer fired inside a store statement's progress callback, where its
            # ToolTimedOut became the statement's ``interrupted`` error: still a timeout
            if fired[0]:
                raise ToolTimedOut() from None
            raise
        if fired[0]:
            raise ToolTimedOut()   # a tool that swallowed the interrupt read in part
    finally:
        armed[0] = False
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        if outer_left > 0:   # an outer timer was running: it keeps its remaining time
            signal.setitimer(signal.ITIMER_REAL,
                             max(outer_left - (time.monotonic() - started), 0.001))


TIMED_OUT = "tool_timed_out"


def timed_out_text(name: Any, limit: float | None) -> str:
    """The bounded answer to a call stopped at its limit (the tool error's text)."""
    return json.dumps({
        "ok": False, "error": TIMED_OUT, "tool": str(name),
        "limit_seconds": round(float(limit or 0), 1),
        "message": ("This call stopped at its time limit and returned nothing; what you "
                    "read before it stands. Narrow it (one record, fewer hops, a more "
                    "specific query, a page of the document) or go on with what you have "
                    "and say this part was not checked.")})


def repeated_timeout_text(name: Any, limit: Any) -> str:
    """The answer to an exact repeat of a call that stopped at its limit earlier in the
    session (``agent_session.serve_gate``'s read cache): not run again, since the same
    call on the same store would stop again."""
    try:
        seconds = round(float(limit or 0), 1)
    except (TypeError, ValueError):
        seconds = 0.0
    return json.dumps({
        "ok": False, "error": TIMED_OUT, "tool": str(name or ""), "repeated": True,
        "limit_seconds": seconds,
        "message": ("This exact call already stopped at its time limit earlier in this "
                    "session and was not run again. Narrow it (one record, fewer hops, a "
                    "filter on the hop, a shorter period) or go on with what you have and "
                    "say this part was not checked.")})
