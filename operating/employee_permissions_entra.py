"""Entra directory provider for the per-employee resolver, with an expiring cache.

``EmployeePermissionResolver(..., directory=EntraDirectoryProvider(reader))``
makes the Entra directory a hard precondition of every employee entitlement
(``operating.employee_permissions``): the user must be this enabled object and
its transitive membership must have been read completely (or, while the
membership read is refused for consent, derived from the user's joined Teams),
through the GET-only ``integrations.graph_directory`` reader. The resolver runs
on every case read (``EmployeeActorGate``), so the reads are cached per employee:

* Only a complete ``read`` is cached, for ``ttl_seconds`` from when it was
  read. At expiry the next resolve reads the directory again, so a revoked
  membership, a disabled account or a deleted user takes effect then, never
  later. Before that, from ``REFRESH_AHEAD`` of the entry's life, a resolve is
  answered from the (still valid) entry while ONE read of the directory runs in
  the background (off the request path: a Graph read on the request held page
  reads every 5 minutes, live 12-10): its complete read replaces the entry; a
  refusal it reads (``ENTRA_REFUSAL_REASONS``: disabled, deleted, another
  object) drops the entry at once, so the next resolve reads and denies; a
  failed read is logged and changes nothing (the entry still expires on time).
  A clock that runs backwards also expires the entry. A consent granted
  meanwhile is used the same way: the next complete read is transitive.
* A failed read is never cached: it denies now and is retried on the next
  resolve (a failure cannot be remembered as a grant, and an outage does not
  pin a denial). A read whose groups could be neither read nor derived
  (``group_basis`` ``none``) is not cached either.
* The cache is bounded (oldest entry evicted) and lives in memory only.

Evidence: injected-transport tests; live-unverified
(live check ``graph.directory_entitlements``).
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable

from integrations.graph_directory import GraphDirectoryReader

from .employee_permissions import (ENTRA_REFUSAL_REASONS, GROUP_BASIS_NONE, EmployeePrincipal,
                                   EntraDirectoryRead)

DEFAULT_TTL_SECONDS = 300
MAX_TTL_SECONDS = 3600
LOG = logging.getLogger("operating.employee_permissions_entra")
REFRESH_AHEAD = 0.8   # share of an entry's life after which it is read again, off the request


def _background(job: Callable[[], None]) -> None:
    threading.Thread(target=job, name="entra-directory-refresh", daemon=True).start()


class EntraDirectoryProvider:
    """``DirectoryProvider``: ``EmployeePrincipal -> EntraDirectoryRead``, cached until expiry."""

    def __init__(self, reader: GraphDirectoryReader, *, ttl_seconds: int = DEFAULT_TTL_SECONDS,
                 max_entries: int = 1024, clock: Callable[[], float] = time.monotonic,
                 spawn: Callable[[Callable[[], None]], None] = _background) -> None:
        if not isinstance(reader, GraphDirectoryReader):
            raise TypeError("GraphDirectoryReader required")
        if type(ttl_seconds) is not int or not 0 < ttl_seconds <= MAX_TTL_SECONDS:
            raise ValueError(f"ttl_seconds must be 1..{MAX_TTL_SECONDS}")
        if type(max_entries) is not int or max_entries < 1:
            raise ValueError("max_entries must be a positive integer")
        self._reader = reader
        self.ttl_seconds = ttl_seconds
        self._max_entries = max_entries
        self._clock = clock
        self._lock = threading.Lock()
        # key -> (when read, the read, the ticket of the read that made it)
        self._cache: dict[tuple[str, str], tuple[float, EntraDirectoryRead, int]] = {}
        # Each directory read takes a ticket when it starts (``_ticket``); a read is kept
        # only when it started after the entry's own read and after the last read that
        # dropped or denied this employee (``_denied``): a background read that straddled a
        # revocation never puts its older grant back over the denial.
        self._tickets = 0
        self._denied: dict[tuple[str, str], int] = {}
        self._spawn = spawn
        self._refreshing: set[tuple[str, str]] = set()

    def __call__(self, principal: EmployeePrincipal) -> EntraDirectoryRead:
        if not isinstance(principal, EmployeePrincipal) or principal.kind != "employee":
            raise TypeError("employee principal required")
        key = (principal.tenant_id, principal.object_id)
        now = self._clock()
        refresh = False
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None:
                read_at, read, _ticket = cached
                age = now - read_at
                if 0 <= age < self.ttl_seconds * REFRESH_AHEAD:
                    return read
                if 0 <= age < self.ttl_seconds:   # still valid: read again off the request
                    refresh = key not in self._refreshing
                    self._refreshing.add(key)
                else:   # expired (or a clock run backwards): read on the request, as before
                    del self._cache[key]
        if refresh:
            self._spawn(lambda: self._refresh(key, principal))
        if cached is not None:
            with self._lock:
                current = self._cache.get(key)
            if current is not None and 0 <= self._clock() - current[0] < self.ttl_seconds:
                return current[1]   # still valid: the directory is read off the request
        ticket = self._ticket()
        read = self._reader.read(principal.object_id)
        self._keep(key, principal, now, read, ticket)
        return read

    def _ticket(self) -> int:
        with self._lock:
            self._tickets += 1
            return self._tickets

    def _complete(self, principal: EmployeePrincipal, read: EntraDirectoryRead) -> bool:
        return (read.status == "read" and read.object_id == principal.object_id
                and read.group_basis != GROUP_BASIS_NONE)

    def _keep(self, key: tuple[str, str], principal: EmployeePrincipal, read_at: float,
              read: EntraDirectoryRead, ticket: int) -> None:
        """A complete read kept unless a read started after it already holds the entry or
        dropped / denied it; a read that is not complete drops the entry and stands as the
        latest denial (nothing that started before it is kept after it)."""
        with self._lock:
            if not self._complete(principal, read):
                self._cache.pop(key, None)
                self._denied[key] = max(self._denied.get(key, 0), ticket)
                return
            held = self._cache.get(key)
            if ticket < self._denied.get(key, 0) or (held is not None and ticket < held[2]):
                return   # an older read finished last: never over the newer answer
            self._cache[key] = (read_at, read, ticket)
            while len(self._cache) > self._max_entries:
                del self._cache[next(iter(self._cache))]

    def _refresh(self, key: tuple[str, str], principal: EmployeePrincipal) -> None:
        """One background read of the directory for ``principal``: a complete read replaces
        the entry; a refusal (or a read of another object) drops it, so the next resolve
        reads and denies; any other failure is logged and changes nothing."""
        try:
            read_at, ticket = self._clock(), self._ticket()
            try:
                read = self._reader.read(principal.object_id)
            except Exception as error:  # noqa: BLE001 - an outage: the entry expires on time
                LOG.warning("entra directory refresh failed (%s): the entry expires on "
                            "time", type(error).__name__)
                return
            if self._complete(principal, read):
                self._keep(key, principal, read_at, read, ticket)
            elif read.status != "read" and read.reason not in ENTRA_REFUSAL_REASONS:
                LOG.warning("entra directory refresh unavailable (%s): the entry expires "
                            "on time", read.reason)
            elif (read.status == "read" and read.object_id != principal.object_id) or (
                    read.status != "read" and read.reason in ENTRA_REFUSAL_REASONS):
                self._keep(key, principal, read_at, read, ticket)   # drops it, as a denial
        finally:
            with self._lock:
                self._refreshing.discard(key)


__all__ = ["DEFAULT_TTL_SECONDS", "EntraDirectoryProvider", "MAX_TTL_SECONDS"]
