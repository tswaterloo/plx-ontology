"""The crypto service process: the only holder of unwrapped data keys.

    python3 -m operating.crypto_service.server --config /etc/plx/crypto-service.json

Protocol: one request per connection over a Unix socket, 4-byte big-endian length + JSON both
ways (``operating.sealed_search.server`` framing). The peer's uid (``SO_PEERCRED``) decides who
may ask what before the request is read: the API's uid for person reads, a background
identity's uid for its bulk paths (the published scope table). Answers are typed: ``{"ok":
true, ...}`` or ``{"ok": false, "error": <code>, "message": ...}``, never an empty list in place
of a refusal.

Ops
* ``open`` (API uid): ``token`` (an Entra access token for this service, on-behalf-of the
  person), ``column`` (a sealed column id of the config), ``keys``, ``purpose``, ``why``. The
  service reads the rows itself (ciphertext, ``access_class``, ``handle``: the caller cannot
  claim a row's permissions), keeps those the person's door allows, opens them. Restricted
  columns refuse here.
* ``open_restricted``: as ``open`` plus ``grant``; only Restricted columns; the data keys are
  unwrapped for this request under the grant's role and not cached.
* ``bulk_open`` (a background identity's uid): ``path`` (one of its named paths), ``column``,
  ``keys``, ``why``; classes and the rows/day budget of the scope table.
* ``find_equal`` (API uid): ``token``, ``column``, ``value``: the beacon buckets of the value
  (``beacons``), the rows of those buckets from the database, decrypted, exact matches the
  person may see.
* ``issue_grant`` / ``revoke_grant`` (API uid): ``token`` of a named issuer.
* ``scan`` (any allowed uid): ``text``: the canary tripwire for a tool output or an outbound
  request. ``status``: hardening, cache and counters (no values). Every value a read returns
  is scanned for canary tokens just after the answer (an alarm, off the read's path).

The ``builder`` identity (owner, 12-10): the owner's agents read every class through
``bulk_open`` under the ``builder`` identity, each read logged (who, what, why), while the
handover file (``handover_file``, default ``/etc/plx/handover.json``, root-owned, read on every
call through an mtime cache) says ``{"builder_data_identity": "on"}``. A missing, unreadable or
other file refuses the identity (fail closed). The handover switch (a person edits that file)
sets it
to ``"removed"``: the identity is then refused entirely, whatever the scope table says.
"""
from __future__ import annotations

import argparse
import base64
import json
import logging
import os
from pathlib import Path
import socket
import socketserver
import struct
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional, Protocol, Sequence

from operating.crypto.classes import DataClass
from operating.crypto.envelope import AccessLabel, Field, open_rows, parse_header
from operating.crypto.errors import AccessDenied, CryptoError
from operating.crypto.keys import DekCache, KeyRing, MemoryKeyStore
from operating.crypto_service import providers
from operating.crypto_service.audit import Alarms, AuditLog
from operating.crypto_service.canary import Canaries
from operating.crypto_service.door import PermissionSource
from operating.crypto_service.grants import GrantBook
from operating.crypto_service.tokens import TokenRefused, Validator

LOG = logging.getLogger("plx.crypto_service")
MAX_REQUEST = 64 << 20
BUILDER = "builder"
HANDOVER_FILE = "/etc/plx/handover.json"


class Handover:
    """Whether the builder data identity is on, from the handover file, re-read when its
    mtime or size changes (a stat per call)."""

    def __init__(self, path: str):
        self.path = path
        self._seen: Optional[tuple] = None
        self._on = False

    def builder_on(self) -> bool:
        try:
            st = os.stat(self.path)
        except OSError:
            self._seen, self._on = None, False
            return False
        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        if sig != self._seen:
            try:
                with open(self.path, encoding="utf-8") as handle:
                    data = json.load(handle)
                on = isinstance(data, dict) and data.get("builder_data_identity") == "on"
            except (OSError, ValueError):
                on = False
            self._seen, self._on = sig, on
        return self._on


class Refusal(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


@dataclass(frozen=True)
class SealedColumn:
    id: str
    table: str          # the relation the service reads
    column: str         # the sealed (bytea) column
    aad_table: str      # the table name the envelopes' AAD names (the converter's spec table)
    data_class: DataClass
    key: str
    key_type: str = "text"
    access_class: str = "access_class"
    handle: Optional[str] = "handle"
    beacon: Optional[Mapping[str, Any]] = None   # {"column", "bits", "partitions", "kind"}


class RowSource(Protocol):
    def fetch(self, col: SealedColumn, keys: Sequence[str]) -> list[tuple]:
        """[(key, blob, access_class, handle)] of the keys that exist."""

    def bucket_rows(self, col: SealedColumn, buckets: Sequence[int]) -> list[tuple]:
        """The same rows for every row whose beacon is one of ``buckets``."""


class PgRows:
    """The sealed rows, read with the service's own (read-only) role. Connections are kept in
    a pool shared by the request threads (each request is a new thread: a connection per
    thread cost ~3 ms a read, measured 12-10)."""

    def __init__(self, connect: Callable[[], Any]):
        import queue
        self._connect = connect
        self._idle: "queue.LifoQueue[Any]" = queue.LifoQueue()

    def _run(self, sql: str, args: tuple) -> list[tuple]:
        import queue
        try:
            conn = self._idle.get_nowait()
        except queue.Empty:
            conn = None
        if conn is None or conn.closed:
            conn = self._connect()
            conn.autocommit = True
        try:
            got = conn.execute(sql, args, binary=True).fetchall()   # bytea as bytes, no hex
        except Exception:
            conn.close()
            raise
        self._idle.put(conn)
        return got

    def _select(self, col: SealedColumn) -> str:
        handle = col.handle or "NULL::text"
        return (f"SELECT {col.key}::text, {col.column}, {col.access_class}, {handle} "
                f"FROM {col.table}")

    def fetch(self, col: SealedColumn, keys: Sequence[str]) -> list[tuple]:
        return self._run(self._select(col) + f" WHERE {col.key} = ANY(%s::{col.key_type}[])",
                         (list(keys),))

    def fetch_columns(self, cols: Sequence[SealedColumn], keys: Sequence[str]
                      ) -> list[tuple]:
        """[(key, access_class, handle, [blob per column])]: one statement for a row's
        sealed columns of one table."""
        c = cols[0]
        handle = c.handle or "NULL::text"
        got = self._run(
            f"SELECT {c.key}::text, {c.access_class}, {handle}, "
            + ", ".join(x.column for x in cols)
            + f" FROM {c.table} WHERE {c.key} = ANY(%s::{c.key_type}[])", (list(keys),))
        return [(r[0], r[1], r[2], list(r[3:])) for r in got]

    def bucket_rows(self, col: SealedColumn, buckets: Sequence[int]) -> list[tuple]:
        beacon = (col.beacon or {}).get("column")
        if not beacon:
            raise Refusal("no_beacon", "this column has no beacon")
        return self._run(self._select(col) + f" WHERE {beacon} = ANY(%s::bigint[])",
                         (list(buckets),))


class Rates:
    """Values opened per principal in a sliding window."""

    def __init__(self, window: float, clock: Callable[[], float] = time.monotonic):
        self.window, self.clock = window, clock
        self._seen: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def add(self, who: str, n: int) -> int:
        now = self.clock()
        with self._lock:
            q = self._seen[who]
            q.append((now, n))
            while q and q[0][0] < now - self.window:
                q.popleft()
            return sum(x for _, x in q)


class CryptoService:
    def __init__(self, *, keyring: KeyRing, columns: Mapping[str, SealedColumn], rows: RowSource,
                 validator: Optional[Validator], doors: Optional[PermissionSource],
                 audit: AuditLog, alarms: Alarms, canaries: Canaries,
                 identities: Mapping[str, Mapping[str, Any]], handover: Handover,
                 grants: Optional[GrantBook] = None,
                 restricted_ring: Optional[Callable[[Any], KeyRing]] = None,
                 beacons: Any = None, full_reader_alert: Optional[Mapping[str, Any]] = None,
                 interactive_uids: Sequence[int] = (), session_identity: bool = False,
                 clock: Callable[[], float] = time.time):
        self.keyring, self.columns, self.rows = keyring, dict(columns), rows
        self.validator, self.doors, self.audit, self.alarms = validator, doors, audit, alarms
        self.canaries, self.identities, self.handover = canaries, dict(identities), handover
        self.grants, self.restricted_ring, self.beacons = grants, restricted_ring, beacons
        alert = dict(full_reader_alert or {"values": 20000, "window_seconds": 600})
        self.alert_values = int(alert["values"])
        self.rates = Rates(float(alert["window_seconds"]))
        self.interactive_uids = set(interactive_uids)
        self.session_identity = bool(session_identity)
        self.day_counts: dict[tuple[str, str], int] = defaultdict(int)
        self.clock = clock
        self.hardening: dict[str, Any] = {}
        from concurrent.futures import ThreadPoolExecutor
        self._scans = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tripwire")
        self.counts = defaultdict(int)
        self._lock = threading.Lock()

    # -- who ------------------------------------------------------------------------------
    def _person_of(self, req: Mapping[str, Any]) -> Any:
        """The person a read is for: an Entra token for this service (on-behalf-of), or, only
        while ``session_identity`` is on (TEMPORARY), the API's
        verified session identity ``{"oid", "name"}``, trusted because the socket's peer is
        the API's own uid (``_interactive`` ran first). Anything else: refused."""
        if req.get("token") is not None or not self.session_identity:
            return self._person(req.get("token"))
        session = req.get("session")
        oid = session.get("oid") if isinstance(session, Mapping) else None
        if not isinstance(oid, str) or not oid.strip():
            self.audit.refused(who="?", kind="interactive", reason="session:no_oid")
            raise Refusal("token_refused", "no token and no session identity")
        from operating.crypto_service.tokens import Person
        return Person(oid, "session", str(session.get("name") or ""), frozenset(),
                      self.clock() + 60)

    def _person(self, token: Any) -> Any:
        if self.validator is None:
            raise Refusal("not_configured", "no Entra configuration: person reads are off")
        try:
            return self.validator.validate(token)
        except TokenRefused as error:
            self.audit.refused(who="?", kind="interactive", reason=f"token:{error.reason}")
            raise Refusal("token_refused", error.reason) from None

    def _identity(self, uid: Optional[int]) -> tuple[str, Mapping[str, Any]]:
        for name, ident in self.identities.items():
            if uid is not None and uid in (ident.get("uids") or ()):
                if name == BUILDER and not self.handover.builder_on():
                    raise Refusal("removed", "the builder identity is removed (handover)")
                if ident.get("encrypt_only"):
                    raise Refusal("encrypt_only", f"{name} writes only; it opens nothing")
                return name, ident
        raise Refusal("not_allowed", "this process is not a named identity")

    @staticmethod
    def _keys(req: Mapping[str, Any]) -> list[str]:
        keys = req.get("keys")
        if not isinstance(keys, list) or not all(isinstance(k, (str, int)) for k in keys):
            raise Refusal("bad_request", "keys must be a list of row keys")
        return [str(k) for k in keys]

    def _column(self, column_id: Any) -> SealedColumn:
        col = self.columns.get(str(column_id))
        if col is None:
            raise Refusal("unknown_column", "not a sealed column of this service")
        return col

    # -- opening --------------------------------------------------------------------------
    def _open(self, col: SealedColumn, rows: Sequence[tuple], ring: KeyRing
              ) -> tuple[dict[str, bytes], dict[str, str]]:
        """{key: plaintext}, {key: reason} for ``rows`` (already permitted). Every value opens
        bound to the access label the door just decided on (``AccessLabel(access_class,
        handle)`` as read from the row): a relabelled row, or an unbound (v1) value, does not
        open (``LabelError``/``DecryptError`` in ``failed``)."""
        opened: dict[str, bytes] = {}
        failed: dict[str, str] = {}
        groups: dict[bytes, list[tuple[str, bytes, AccessLabel]]] = defaultdict(list)
        for key, blob, ac, handle in rows:
            if blob is None:   # a NULL cell: nothing sealed, nothing to open (not a failure)
                continue
            blob = bytes(blob)
            try:
                header = parse_header(blob)
            except CryptoError as error:
                failed[key] = type(error).__name__
                continue
            if header.data_class != col.data_class:
                failed[key] = "class_mismatch"
                continue
            groups[header.dek_id].append((key, blob, AccessLabel(ac, handle)))
        try:
            keys = ring.read_keys(list(groups))
        except CryptoError:
            keys = {}
            for dek_id in groups:
                try:
                    keys[dek_id] = ring.read_key(dek_id)
                except CryptoError as error:
                    for key, _, _ in groups[dek_id]:
                        failed[key] = type(error).__name__
        for dek_id, items in groups.items():
            dk = keys.get(dek_id)
            if dk is None:
                continue
            field = Field(col.data_class, col.aad_table, col.column, dk.scope)
            try:
                vals = open_rows(ring, field, [k for k, _, _ in items], [b for _, b, _ in items],
                                 [lb for _, _, lb in items])
                opened.update(zip((k for k, _, _ in items), vals))
            except CryptoError:
                for key, blob, label in items:
                    try:
                        opened[key] = open_rows(ring, field, [key], [blob], [label])[0]
                    except CryptoError as error:
                        failed[key] = type(error).__name__
        return opened, failed

    def _answer(self, opened: Mapping[str, bytes], failed: Mapping[str, str],
                withheld: Sequence[str], who: str) -> dict[str, Any]:
        if self.canaries.digests:
            self._tripwire(list(opened.values()), who)
        return {"ok": True, "values": dict(opened), "unreadable": dict(failed),
                "withheld": list(withheld)}

    def _tripwire(self, values: list[bytes], who: str) -> None:
        """The response-side tripwire, off the read's path (a scan of 50 bodies costs ~0.7 ms):
        a canary token in a value that left alarms (FINAL-PLAN L2 (b): an alarm, not a cut)."""
        def scan() -> None:
            hits = sum(self.canaries.hits(v.decode("utf-8", "replace")) for v in values)
            if hits:
                self.alarms.raise_("canary_in_response", who=who, hits=hits)
        self._scans.submit(scan)

    def drain(self) -> None:
        """Wait until every queued tripwire scan has run (tests, shutdown)."""
        self._scans.submit(lambda: None).result()

    def _scope(self, person: Any) -> Any:
        if self.doors is None:
            raise Refusal("not_configured", "no permission door configured")
        try:
            return self.doors.scope_for(person.oid)
        except AccessDenied as error:
            raise Refusal("no_door", str(error)) from None

    def _person_rows(self, person: Any, col: SealedColumn, rows: Sequence[tuple],
                     scope: Any = None) -> tuple[list[tuple], list[str]]:
        scope = scope if scope is not None else self._scope(person)
        allowed, withheld = [], []
        for row in rows:
            (allowed if scope.may_open(row[2], row[3]) else withheld).append(row)
        canary = {r[0] for r in allowed if self.canaries.is_row(col.table, r[0])}
        if canary:
            self.alarms.raise_("canary_decrypt_outside_bulk_path", who=person.oid,
                               table=col.table, rows=len(canary))
            withheld += [r for r in allowed if r[0] in canary]
            allowed = [r for r in allowed if r[0] not in canary]
        if scope.full:
            total = self.rates.add(person.oid, len(allowed))
            if total > self.alert_values >= total - len(allowed):   # once per crossing
                self.alarms.raise_("full_reader_bulk_read", who=person.oid, values=total,
                                   window_seconds=self.rates.window)
        return allowed, [r[0] for r in withheld]

    def _fetch_columns(self, cols: Sequence[SealedColumn], keys: Sequence[str]) -> list[tuple]:
        many = getattr(self.rows, "fetch_columns", None)
        if many is not None:
            return many(cols, keys)
        merged: dict[str, tuple] = {}
        for i, col in enumerate(cols):
            for key, blob, ac, handle in self.rows.fetch(col, keys):
                row = merged.setdefault(key, (key, ac, handle, [None] * len(cols)))
                row[3][i] = blob
        return list(merged.values())

    def open_batch(self, req: Mapping[str, Any], uid: Optional[int]) -> dict[str, Any]:
        """Every sealed field of one page or Ask read in one round trip: ``groups`` = [{
        "columns": [...], "keys": [...]}] (one table each), one token check, one door read for
        the whole batch. ``values`` = {column id: {key: value}}, ``withheld`` = {column id:
        [keys]}."""
        self._interactive(uid)
        person = self._person_of(req)
        groups = req.get("groups")
        if not isinstance(groups, list) or not groups:
            raise Refusal("bad_request", "groups must be a non-empty list")
        scope = self._scope(person)
        out: dict[str, Any] = {"ok": True, "values": {}, "unreadable": {}, "withheld": {}}
        for group in groups:   # every asked column is in the answer, an empty one too
            for cid in (group.get("columns") or []) if isinstance(group, Mapping) else ():
                for part in ("values", "unreadable"):
                    out[part].setdefault(str(cid), {})
                out["withheld"].setdefault(str(cid), [])
        for group in groups:
            if not isinstance(group, Mapping):
                raise Refusal("bad_request", "a group is an object")
            got = self._open_columns({**group, "purpose": req.get("purpose"),
                                      "why": req.get("why")}, person, scope)
            for cid in got["values"]:
                out["values"].setdefault(cid, {}).update(got["values"][cid])
                out["unreadable"].setdefault(cid, {}).update(got["unreadable"][cid])
                out["withheld"].setdefault(cid, []).extend(got["withheld"])
        return out

    def _open_columns(self, req: Mapping[str, Any], person: Any,
                      scope: Any = None) -> dict[str, Any]:
        """Several sealed columns of one table for the same rows: one read, one door check
        per row, one audit line per column."""
        ids = req.get("columns")
        if not isinstance(ids, list) or not ids:
            raise Refusal("bad_request", "columns must be a non-empty list")
        cols = [self._column(c) for c in ids]
        if len({(c.table, c.key, c.access_class, c.handle) for c in cols}) != 1:
            raise Refusal("bad_request", "columns of one table only")
        if any(c.data_class == DataClass.RESTRICTED for c in cols):
            raise Refusal("restricted", "Restricted values open only with a grant")
        got = self._fetch_columns(cols, self._keys(req))
        allowed, withheld = self._person_rows(person, cols[0], [(r[0], None, r[1], r[2])
                                                                 for r in got], scope)
        ok = {r[0] for r in allowed}
        out: dict[str, Any] = {"ok": True, "values": {}, "unreadable": {}, "withheld": withheld}
        for i, col in enumerate(cols):
            rows = [(r[0], r[3][i], r[1], r[2]) for r in got if r[0] in ok]
            opened, failed = self._open(col, rows, self.keyring)
            self.audit.decrypt(who=person.oid, name=person.name, kind="interactive",
                               data_class=col.data_class.value, table=col.table,
                               column=col.column, opened=len(opened), withheld=len(withheld),
                               purpose=str(req.get("purpose") or ""), why=req.get("why"))
            one = self._answer(opened, failed, withheld, person.oid)
            out["values"][col.id] = one["values"]
            out["unreadable"][col.id] = one["unreadable"]
        return out

    def open(self, req: Mapping[str, Any], uid: Optional[int]) -> dict[str, Any]:
        self._interactive(uid)
        person = self._person_of(req)
        if "columns" in req:
            return self._open_columns(req, person)
        col = self._column(req.get("column"))
        if col.data_class == DataClass.RESTRICTED:
            raise Refusal("restricted", "Restricted values open only with a grant")
        rows = self.rows.fetch(col, self._keys(req))
        allowed, withheld = self._person_rows(person, col, rows)
        opened, failed = self._open(col, allowed, self.keyring)
        self.audit.decrypt(who=person.oid, name=person.name, kind="interactive",
                           data_class=col.data_class.value, table=col.table, column=col.column,
                           opened=len(opened), withheld=len(withheld),
                           purpose=str(req.get("purpose") or ""), why=req.get("why"))
        return self._answer(opened, failed, withheld, person.oid)

    def open_restricted(self, req: Mapping[str, Any], uid: Optional[int]) -> dict[str, Any]:
        self._interactive(uid)
        person = self._person_of(req)
        col = self._column(req.get("column"))
        if col.data_class != DataClass.RESTRICTED:
            raise Refusal("not_restricted", "use open for this column")
        if self.grants is None or self.restricted_ring is None:
            raise Refusal("not_configured", "Restricted reads are not configured")
        try:
            grant = self.grants.check(req.get("grant"), person.oid, DataClass.RESTRICTED)
        except AccessDenied as error:
            self.audit.refused(who=person.oid, kind="restricted", reason=str(error))
            raise Refusal("no_grant", str(error)) from None
        rows = self.rows.fetch(col, self._keys(req))
        allowed, withheld = self._person_rows(person, col, rows)
        opened, failed = self._open(col, allowed, self.restricted_ring(grant))
        self.audit.decrypt(who=person.oid, name=person.name, kind="restricted",
                           data_class=col.data_class.value, table=col.table, column=col.column,
                           opened=len(opened), withheld=len(withheld),
                           purpose=str(req.get("purpose") or ""), why=req.get("why"),
                           grant=grant.grant_id)
        return self._answer(opened, failed, withheld, person.oid)

    def bulk_open(self, req: Mapping[str, Any], uid: Optional[int]) -> dict[str, Any]:
        name, ident = self._identity(uid)
        path = str(req.get("path") or "")
        if path not in (ident.get("paths") or ()):
            self.alarms.raise_("decrypt_outside_named_path", who=name, path=path)
            raise Refusal("unnamed_path", f"{path!r} is not a named path of {name}")
        col = self._column(req.get("column"))
        if col.data_class.value not in (ident.get("classes") or ()):
            raise Refusal("class_not_in_scope", f"{name} may not open {col.data_class.value}")
        rows = self.rows.fetch(col, self._keys(req))
        canary = sum(1 for r in rows if self.canaries.is_row(col.table, r[0]))
        opened, failed = self._open(col, rows, self.keyring)
        day = time.strftime("%Y-%m-%d", time.gmtime(self.clock()))
        with self._lock:
            self.day_counts[(name, day)] += len(opened)
            today = self.day_counts[(name, day)]
        budget = ident.get("rows_per_day")
        ratio = float(ident.get("alarm_ratio", 2.0))
        if budget and today > ratio * float(budget) and today - len(opened) <= ratio * float(budget):
            self.alarms.raise_("identity_over_budget", who=name, rows_today=today,
                               budget=budget, ratio=ratio)
        self.audit.decrypt(who=name, name=str(req.get("agent") or ""), kind="background",
                           data_class=col.data_class.value, table=col.table, column=col.column,
                           opened=len(opened), withheld=0, purpose=path, why=req.get("why"))
        out = {"ok": True, "values": dict(opened),
               "unreadable": failed, "withheld": [], "canary_rows": canary}
        return out

    def find_equal(self, req: Mapping[str, Any], uid: Optional[int]) -> dict[str, Any]:
        self._interactive(uid)
        person = self._person_of(req)
        col = self._column(req.get("column"))
        if col.data_class == DataClass.RESTRICTED:
            raise Refusal("restricted", "Restricted values open only with a grant")
        if not col.beacon or self.beacons is None:
            raise Refusal("no_beacon", "this column has no beacon")
        from operating.crypto_service.beacons import Plan
        b = col.beacon
        plan = Plan(col.table, col.column, str(b.get("kind") or ""), None, None, None,
                    int(b["bits"]), None, None, int(b.get("partitions") or 1), "sized")
        value = str(req.get("value") or "")
        rows = self.rows.bucket_rows(col, self.beacons.lookup(plan, value))
        expected = float(b.get("expected_rows_per_bucket") or 0) * (plan.partitions or 1)
        if expected and len(rows) > 4 * expected:
            self.alarms.raise_("beacon_bucket_flooded", column=col.id, rows=len(rows),
                               expected=expected)
        allowed, withheld = self._person_rows(person, col, rows)
        opened, failed = self._open(col, allowed, self.keyring)
        match = {k: v for k, v in opened.items() if v.decode("utf-8", "replace") == value}
        self.audit.decrypt(who=person.oid, name=person.name, kind="interactive",
                           data_class=col.data_class.value, table=col.table, column=col.column,
                           opened=len(opened), withheld=len(withheld), purpose="find_equal",
                           why=req.get("why"))
        return self._answer(match, failed, [], person.oid)

    def issue_grant(self, req: Mapping[str, Any], uid: Optional[int]) -> dict[str, Any]:
        self._interactive(uid)
        issuer = self._person(req.get("token"))
        if self.grants is None:
            raise Refusal("not_configured", "Restricted grants are not configured")
        try:
            g = self.grants.issue(issuer.oid, str(req.get("grantee") or ""),
                                  float(req.get("hours") or 0), str(req.get("reason") or ""))
        except AccessDenied as error:
            raise Refusal("grant_refused", str(error)) from None
        return {"ok": True, "grant": g.grant_id, "expires": g.expires}

    def scan(self, req: Mapping[str, Any], uid: Optional[int]) -> dict[str, Any]:
        hits = self.canaries.hits(str(req.get("text") or ""))
        if hits:
            self.alarms.raise_("canary_in_outbound", where=str(req.get("where") or ""), hits=hits)
        return {"ok": True, "canary_hits": hits}

    def status(self, req: Mapping[str, Any], uid: Optional[int]) -> dict[str, Any]:
        stats = self.keyring.cache.stats
        return {"ok": True, "hardening": self.hardening,
                "builder": "on" if self.handover.builder_on() else "removed",
                "cache": {"keys": len(self.keyring.cache), "hits": stats.hits,
                          "misses": stats.misses, "unwraps": stats.unwraps},
                "counts": dict(self.counts)}

    def _interactive(self, uid: Optional[int]) -> None:
        if uid is None or uid not in self.interactive_uids:   # none listed: nobody
            raise Refusal("not_allowed", "person reads come only from the API's user")

    OPS = ("open", "open_batch", "open_restricted", "bulk_open", "find_equal", "issue_grant",
           "scan", "status")

    def handle(self, req: Mapping[str, Any], uid: Optional[int]) -> dict[str, Any]:
        """The JSON form of an answer: values base64."""
        got = self.answer(req, uid)
        if "values" in got:
            got["values"] = _b64_values(got["values"])
        return got

    def answer(self, req: Mapping[str, Any], uid: Optional[int]) -> dict[str, Any]:
        """An op's answer with the values as bytes."""
        op = req.get("op") if isinstance(req, Mapping) else None
        if op not in self.OPS:
            return {"ok": False, "error": "unknown_op", "message": "not an op of this service"}
        try:
            with self._lock:
                self.counts[op] += 1
            return getattr(self, op)(req, uid)
        except Refusal as error:
            return {"ok": False, "error": error.code, "message": error.message}
        except CryptoError as error:
            LOG.warning("crypto service %s failed: %s", op, type(error).__name__)
            return {"ok": False, "error": type(error).__name__, "message": str(error)}


def _b64_values(values: Mapping[str, Any]) -> dict[str, Any]:
    return {k: (_b64_values(v) if isinstance(v, Mapping) else base64.b64encode(v).decode())
            for k, v in values.items()}


def pack_values(got: dict[str, Any]) -> tuple[dict[str, Any], bytes]:
    """The binary form: the header lists (column, key, length) in payload order; the payload is
    the values back to back (no base64, no JSON escaping of message text)."""
    values = got.pop("values", {})
    layout, parts = [], []
    flat = values and not isinstance(next(iter(values.values())), Mapping)
    for cid, col in ({"": values} if flat else values).items():
        for key, raw in col.items():
            layout.append([cid, key, len(raw)])
            parts.append(raw)
    got["layout"] = layout
    if not flat:
        got["columns"] = list(values)
    return got, b"".join(parts)


def unpack_values(header: Mapping[str, Any], payload: bytes) -> dict[str, Any]:
    out: dict[str, Any] = {cid: {} for cid in header.get("columns") or ()}
    at = 0
    for cid, key, n in header.get("layout") or ():
        out.setdefault(cid, {})[key] = payload[at:at + n]
        at += n
    if at != len(payload):
        raise ValueError("payload does not match its layout")
    return out.get("", {}) if set(out) == {""} else out


# -- transport ---------------------------------------------------------------------------
def send_frame(sock: Any, obj: Mapping[str, Any], payload: Optional[bytes] = None) -> None:
    body = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    if payload is None:
        sock.sendall(struct.pack(">I", len(body)) + body)
    else:
        sock.sendall(struct.pack(">I", len(body)) + body + struct.pack(">I", len(payload))
                     + payload)


def read_frame(sock: Any) -> bytes:
    head = _exact(sock, 4)
    (n,) = struct.unpack(">I", head)
    if n > MAX_REQUEST:
        raise ValueError("frame too large")
    return _exact(sock, n)


def _exact(sock: Any, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("peer closed")
        buf += chunk
    return bytes(buf)


def peer_uid(sock: Any) -> Optional[int]:
    raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", raw)[1]


def serve(service: CryptoService, path: str, allowed_uids: Sequence[int]) -> socketserver.BaseServer:
    allowed = set(allowed_uids)

    class Handler(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            uid = peer_uid(self.request)
            if uid not in allowed:   # an empty list allows nobody
                send_frame(self.request, {"ok": False, "error": "not_allowed",
                                          "message": "this user may not use the service"})
                return
            while True:   # a connection carries many requests (the caller's pool keeps it)
                try:
                    req = json.loads(read_frame(self.request))
                except (ValueError, ConnectionError, OSError):
                    return
                if isinstance(req, dict) and req.get("binary"):
                    got = service.answer(req, uid)
                    if got.get("ok") and "values" in got:
                        header, payload = pack_values(got)
                        send_frame(self.request, header, payload)
                    else:
                        send_frame(self.request, got)
                else:
                    send_frame(self.request, service.handle(req, uid))

    if os.path.exists(path):
        os.unlink(path)
    class Server(socketserver.ThreadingUnixStreamServer):
        # the listen backlog: the default 5 refused connections (EAGAIN) under 8 callers
        request_queue_size = 1024

    server = Server(path, Handler)
    server.daemon_threads = True
    os.chmod(path, 0o660)
    return server


# -- assembly ----------------------------------------------------------------------------
def columns_from(cfg: Mapping[str, Any]) -> dict[str, SealedColumn]:
    out = {}
    for cid, c in (cfg.get("columns") or {}).items():
        out[cid] = SealedColumn(cid, c["table"], c["column"], c.get("aad_table", c["table"]),
                                DataClass(c["class"]), c["key"], c.get("key_type", "text"),
                                c.get("access_class", "access_class"), c.get("handle", "handle"),
                                c.get("beacon"))
    return out


def build(cfg: Mapping[str, Any], *, rows: Optional[RowSource] = None, store: Any = None,
          doors: Optional[PermissionSource] = None, credentials: Any = None,
          interim_dir: Optional[Path] = None, jwks: Any = None,
          restricted_credentials: Optional[Callable[[Any], Any]] = None) -> CryptoService:
    """The service from its config. ``rows``/``store``/``doors``/``jwks`` replace the config's
    sources (tests, the benchmark)."""
    from operating.crypto_service import door as door_mod, tokens
    provider, keks = providers.build(cfg["provider"], credentials=credentials,
                                     interim_dir=interim_dir)
    if store is None:
        ks = cfg.get("keystore") or {"kind": "memory"}
        if ks["kind"] == "pg":
            import psycopg
            from operating.crypto_service.keystore import PgKeyTable
            store = PgKeyTable(lambda: psycopg.connect(ks["dsn"]))
        else:
            store = MemoryKeyStore()
    ttl = float(cfg.get("dek_ttl_seconds", 300))
    ring = KeyRing(store, provider, keks, DekCache(ttl_seconds=ttl))
    if rows is None:
        import psycopg
        dsn = cfg["rows"]["dsn"]
        rows = PgRows(lambda: psycopg.connect(dsn))
    state = Path(cfg["state_dir"])
    policy = tokens.policy_from(cfg)
    validator = None
    if policy is not None:
        source = jwks or tokens.JwksFile(Path(cfg["jwks_file"]))
        validator = tokens.Validator(policy, (lambda: source) if not callable(source) else source)
    if doors is None and cfg.get("doors_file"):
        doors = door_mod.StaticDoors.from_file(Path(cfg["doors_file"]))
    canary_path = state / "canaries.json"
    canaries = Canaries.load(canary_path) if canary_path.exists() else Canaries.empty()
    ident_cfg = cfg.get("identities") or {}
    identities = ident_cfg if isinstance(ident_cfg, Mapping) else json.loads(
        Path(ident_cfg).read_text("utf-8"))["identities"]
    restricted = cfg.get("restricted") or {}
    grants = GrantBook(state / "grants.jsonl", restricted.get("issuers") or {},
                       float(restricted.get("max_hours", 8))) if restricted else None
    restricted_ring = None
    if restricted:
        restricted_ring = _restricted_ring_factory(cfg, store, keks, restricted,
                                                   credentials, interim_dir,
                                                   restricted_credentials)
    beacons = None
    if any(c.beacon for c in columns_from(cfg).values()):
        from operating.crypto_service.beacons import Beacons
        beacons = Beacons(ring.index_root())
    return CryptoService(keyring=ring, columns=columns_from(cfg), rows=rows,
                         validator=validator, doors=doors, audit=AuditLog(state / "audit.jsonl"),
                         alarms=Alarms(state / "alarms.jsonl"), canaries=canaries,
                         identities=identities,
                         handover=Handover(str(cfg.get("handover_file") or HANDOVER_FILE)),
                         grants=grants, restricted_ring=restricted_ring, beacons=beacons,
                         full_reader_alert=cfg.get("full_reader_alert"),
                         interactive_uids=cfg.get("interactive_uids") or (),
                         session_identity=cfg.get("session_identity") is True)


def _restricted_ring_factory(cfg: Mapping[str, Any], store: Any, keks: Mapping[DataClass, str],
                             restricted: Mapping[str, Any], credentials: Any,
                             interim_dir: Optional[Path],
                             restricted_credentials: Optional[Callable[[Any], Any]]
                             ) -> Callable[[Any], KeyRing]:
    """A key ring per request: with KMS, signed as the grant's Restricted-role session (the
    K2 key policy's boundary); with the interim KEK, the service's own provider. No cache
    lives past the request (TTL of a millisecond, a fresh cache each time)."""
    kind = cfg["provider"]["provider"]

    def ring_for(grant: Any) -> KeyRing:
        if kind == "interim":
            provider, _ = providers.build(cfg["provider"], interim_dir=interim_dir)
        else:
            from operating.crypto_service.grants import GrantCredentials, RestrictedRole
            if restricted_credentials is not None:
                creds = restricted_credentials(grant)
            else:
                role = RestrictedRole(credentials or providers.StaticCredentials(
                    Path(cfg["provider"]["credentials_file"])) if kind == "kms-emulator"
                    else credentials, restricted["role_arn"], restricted["sts_endpoint"],
                    cfg["provider"].get("region", "us-east-1"))
                creds = GrantCredentials(role, grant)
            provider = providers.ClassMonthContext(providers.RoutingProvider(
                None, providers.kms_provider(cfg["provider"], creds)))
        return KeyRing(store, provider, keks, DekCache(ttl_seconds=0.001))
    return ring_for


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    cfg = providers.load_config(Path(args.config))
    from operating.crypto_service.harden import Egress, harden
    prov = cfg["provider"]
    hosts = []
    if prov["provider"] == "aws-kms":
        hosts = [f"kms.{prov['region']}.amazonaws.com", f"sts.{prov['region']}.amazonaws.com"]
    hardening = harden(Egress(hosts, prov["provider"] == "kms-emulator"),
                       require_locked=bool(cfg.get("require_mlock", True)))
    service = build(cfg)
    service.hardening = hardening
    warmed = sum(service.keyring.warm(c) for c in DataClass if c != DataClass.RESTRICTED
                 and c in service.keyring.keks)
    LOG.info("crypto service ready: %d data keys warm, hardening %s", warmed, hardening)
    uids = set(cfg.get("interactive_uids") or ())
    for ident in service.identities.values():
        uids |= set(ident.get("uids") or ())
    server = serve(service, cfg["socket"], sorted(uids))
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
