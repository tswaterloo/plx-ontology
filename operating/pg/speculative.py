"""A read started beside another before it is known to be needed, stopped when it is not.

``plx.search``'s stem pass (``ontology_tools_sql._comms_search``) starts beside the word
pass on its own pooled connection, and its rows are used only when the word pass finds
fewer than ``WIDEN_BELOW`` rows. On 51 of 60 real searches of 12-02 the word pass found a
full page, yet the stem statement ran on to its end (up to 17 s for a common phrase),
holding one of the session's pooled connections and a pass worker and reading the primary
beside the searches that were needed. ``drop`` ends it: its statement is cancelled on its
own connection (Postgres's cancel; the connection's transaction rolls back and the pool
takes it back clean). A dropped read's answer is never used: nothing the search returns
changes, only the time and the primary's load.

The cancel reaches only the dropped read's own statements: the connection is known to
``drop`` only while ``running`` holds it, and the read cannot leave ``running`` (and its
connection go back to the pool) while ``drop`` is cancelling under the same lock. A
cancel that reaches the backend between two statements is ignored by Postgres (a backend
waiting for its next command drops a cancel request)."""
from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from typing import Any, Iterator

log = logging.getLogger(__name__)


class Dropped(Exception):
    """The read was dropped before it started (``running``)."""


class Speculative:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pg: Any = None
        self._dropped = False

    @contextmanager
    def running(self, pg: Any) -> Iterator[Any]:
        """The read's statements on ``pg``: ``Dropped`` when ``drop`` came first."""
        with self._lock:
            if self._dropped:
                raise Dropped()
            self._pg = pg
        try:
            yield pg
        finally:
            with self._lock:
                self._pg = None

    def drop(self) -> str:
        """Stop the read: ``"cancelled"`` (its running statement cancelled), ``"idle"`` (not
        started or already ended: it will not start) or ``"cancel_failed"`` (logged with the
        error's type: the statement then runs to its end, its answer unused)."""
        with self._lock:
            self._dropped = True
            if self._pg is None:
                return "idle"
            try:
                self._pg.cancel_safe()
            except Exception as exc:  # noqa: BLE001 - said: the read runs on, unused
                log.warning("speculative read not cancelled: %s", type(exc).__name__)
                return "cancel_failed"
            return "cancelled"
