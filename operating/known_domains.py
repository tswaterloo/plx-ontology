"""The domains the company really deals with, read from its own records (never a fixed list).

A domain is known when (a) the company has sent mail to it AND received mail from it in
captured mail (``biz.emails``: two-way history; a domain that only writes to us, such as a
spammer, is not known), or (b) it is the domain of a supplier or customer record's contact
address. Read once into a set and kept for ``TTL`` seconds (one pass over the captured
mail, never a scan per draft). Any read failure gives an empty set, so the extra confirm
stays on (fail closed)."""
from __future__ import annotations

import threading
import time
from typing import Any, Callable, Iterable

TTL = 3600.0

TIMEOUT_MS = 60000
_MAIL = ("SELECT lower(sender_domain) FROM biz.emails WHERE sender_domain IS NOT NULL "
         "AND NOT coalesce(excluded, false) AND NOT coalesce(is_bulk, false) "
         "AND NOT coalesce(bulk_sender, false) GROUP BY 1")
_SENT = ("SELECT DISTINCT lower(d) FROM biz.emails e, unnest(e.domains) d "
         "WHERE lower(e.sender_domain) = ANY(%s) AND NOT coalesce(e.excluded, false)")


def _record_domains(conn: Any) -> set[str]:
    out: set[str] = set()
    for rel in ("biz.suppliers", "biz.customers"):
        try:
            if conn.execute("SELECT to_regclass(%s) IS NULL", (rel,)).fetchone()[0]:
                continue
            if not conn.execute(
                    "SELECT 1 FROM information_schema.columns WHERE table_schema = 'biz' "
                    "AND table_name = %s AND column_name = 'email'",
                    (rel.split(".")[1],)).fetchone():
                continue
            for (addr,) in conn.execute(f"SELECT email FROM {rel} WHERE email LIKE '%%@%%'"):
                for one in str(addr).replace(";", ",").split(","):
                    if "@" in one:
                        out.add(one.rsplit("@", 1)[1].strip().strip(">").lower())
        except Exception:
            conn.rollback() if hasattr(conn, "rollback") else None
    return out


def load(connection: Callable[[], Any], internal: Iterable[str]) -> frozenset[str]:
    """The known external domains now; empty (nothing known) when the data cannot be read."""
    internal = sorted({d.lower() for d in internal if d})
    try:
        with connection() as conn:
            conn.execute(f"SET LOCAL statement_timeout = {TIMEOUT_MS}")
            received = {r[0] for r in conn.execute(_MAIL)}
            sent = {r[0] for r in conn.execute(_SENT, (internal,))} if internal else set()
            return frozenset((received & sent) | _record_domains(conn)) - {""}
    except Exception:
        return frozenset()


class Cache:
    """One shared copy of ``load``, stale-while-revalidate: ``get`` always answers at once
    from the last set (empty until the first read finishes: the extra confirm stays on) and
    starts a background refresh when the set is older than ``ttl`` (an empty result is
    retried within a minute). A refresh never runs on the caller's thread."""

    def __init__(self, connection: Callable[[], Any], internal: Callable[[], Iterable[str]],
                 ttl: float = TTL, clock: Callable[[], float] = time.monotonic,
                 spawn: Callable[[Callable[[], None]], Any] | None = None) -> None:
        self._connection, self._internal, self._ttl, self._clock = connection, internal, ttl, clock
        self._spawn = spawn or (lambda fn: threading.Thread(target=fn, daemon=True).start())
        self._lock = threading.Lock()
        self._at: float | None = None
        self._busy = False
        self._set: frozenset[str] = frozenset()

    def _run(self) -> None:
        try:
            try:
                found = load(self._connection, self._internal())
            except Exception:
                found = frozenset()
            with self._lock:
                self._set = found
        finally:
            with self._lock:
                self._at = self._clock()
                self._busy = False

    def refresh_async(self) -> None:
        with self._lock:
            if self._busy:
                return
            self._busy = True
        try:
            self._spawn(self._run)
        except Exception:
            with self._lock:
                self._busy = False

    def get(self, internal: Iterable[str] = ()) -> frozenset[str]:
        with self._lock:
            current, at = self._set, self._at
        limit = self._ttl if current else min(self._ttl, 60.0)
        if at is None or self._clock() - at >= limit:
            self.refresh_async()
        return current
