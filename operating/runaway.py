"""The one safety ceiling of the Ask's reads (owner 12-08: no caps on anything except
permissions; only true protection of the system stays).

A read the model sends (a ``plx.sql`` statement, a ``plx.search`` leg, a pass beside it, a
wait for the meaning ranking) is never cut for speed or size. What stays is a ceiling far
above any healthy read, so a runaway statement or a hung socket cannot hold a connection
or a session forever: ``RUNAWAY_SECONDS`` for one statement or one wait, ``LEG_SECONDS`` for
a search leg (which runs a few statements in turn) and ``OUTER_SECONDS`` for a whole search.
Every Ask read bound in ``ontology_tools_sql_limits``, ``ontology_tools_search`` and
``search.plug`` is derived from here (one definition). A read stopped by it is said (a
``query_timeout`` gap), never shown as "nothing found".
"""
from __future__ import annotations

import os
import threading

# 30 minutes: the same bound the assistant and drafts treat as a hung process
# (``assist_plan.HUNG_SECONDS``); the slowest measured healthy Ask read was 339 s (A17).
RUNAWAY_SECONDS = 1800.0
RUNAWAY_MS = int(RUNAWAY_SECONDS * 1000)
# a search leg runs its word pass, widening and count in turn: room for more than one statement
LEG_SECONDS = 2 * RUNAWAY_SECONDS
# the whole search: every leg (they run side by side) and the merge after them
OUTER_SECONDS = LEG_SECONDS + 60.0

# A read that lands on the LIVE primary (the standby unreachable, behind or not set) protects
# the database everyone works on: 5 minutes a statement and one box-wide slot for a costly
# plan (the standby's reads keep RUNAWAY_SECONDS and every slot). Cut by it: said, with why.
PRIMARY_SECONDS = 300.0
PRIMARY_COSTLY_SLOTS = 1

PRIMARY_MS = int(PRIMARY_SECONDS * 1000)
_WHERE = threading.local()


def read_on(where: str, why: "str | None" = None) -> None:
    """Where this thread's reads now run ("standby" | "primary", with why the primary):
    set by ``ontology_tools_sql._lent`` as it lends a connection."""
    _WHERE.primary, _WHERE.why = where == "primary", why


def on_primary() -> "tuple[bool, str | None]":
    """(this thread's reads run on the live primary, why)."""
    return bool(getattr(_WHERE, "primary", False)), getattr(_WHERE, "why", None)


def cap_ms(ms: "int | float") -> int:
    """A statement limit in ms as it may run here: on the live primary at most PRIMARY_MS
    (0, none, becomes PRIMARY_MS); on the standby as given."""
    ms = int(ms)
    if on_primary()[0]:
        return PRIMARY_MS if ms <= 0 else min(ms, PRIMARY_MS)
    return ms


def costly_slots(standby_slots: int) -> int:
    """Box-wide slots for a costly plan here: PRIMARY_COSTLY_SLOTS on the live primary."""
    return min(standby_slots, PRIMARY_COSTLY_SLOTS) if on_primary()[0] else standby_slots


# One Ask session's wall clock (``PLX_ASK_RUNAWAY_SECONDS``, default 2 hours): it only stops a
# session that loops, protecting the box; a session stopped by it says so plainly.
SESSION_ENV = "PLX_ASK_RUNAWAY_SECONDS"
SESSION_DEFAULT_SECONDS = 2 * 3600.0


def session_seconds(environ: "os._Environ[str] | dict[str, str]" = os.environ) -> float:
    """The Ask session's runaway ceiling: ``SESSION_ENV`` when a positive number of seconds,
    else ``SESSION_DEFAULT_SECONDS`` (an unreadable value never removes the guard)."""
    try:
        got = float(str(environ.get(SESSION_ENV, "")).strip())
    except ValueError:
        return SESSION_DEFAULT_SECONDS
    return got if got > 0 and got == got and got != float("inf") else SESSION_DEFAULT_SECONDS
