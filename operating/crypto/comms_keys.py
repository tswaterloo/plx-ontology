"""The comms keys and the Python side of comms-content sealing (operating.crypto.comms has the
switch, the columns and the SQL; this module is imported only when the switch is not off).

Data keys (DEKs) of class comms per (scope, period): scope an opaque id per audience (a
mailbox, a team chat, a site: ``crypto.comms_scopes`` maps the row's audience key to a random
id, so no name or address reaches a KMS key context or CloudTrail), period the month of the item
('YYYY-MM'). Each DEK is stored KMS-wrapped (``wrapped``) and wrapped under the database-open key
(``db_wrapped``): the DOK is itself a comms DEK (scope ``db-open``), held unwrapped only in the
API's memory and in the sessions it loads it into (``comms.attach``), so the database opens any
comms value for a loaded session without one KMS call per key, and nothing else opens it.
"""
from __future__ import annotations

import base64
import datetime as dt
import logging
import os
import struct
import threading
import time
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from operating.crypto.classes import DataClass
from operating.crypto.comms import (KEK_ENV, REGION_ENV, SWITCH, TEXT_MARK, Column,
                                    CommsConfigError, mode)
from operating.crypto.envelope import Envelope, Field, Unreadable, parse_header
from operating.crypto.errors import (CryptoError, DecryptError, FormatError, KeyNotFound,
                                     KeyStateError)
from operating.crypto.keys import (DEK_BYTES, DEK_ID_BYTES, DataKey, DekCache, KeyRecord,
                                   KeyRing)

LOG = logging.getLogger("operating.crypto.comms_keys")

DOK_SCOPE, DOK_PERIOD = "db-open", "v1"
DOK_LABEL = b"plx-dok-v1\x00"
_WRAP_NONCE = 12


def _dok_aad(dek_id: bytes, scope: str, period: str) -> bytes:
    parts = [DOK_LABEL, dek_id]
    for text in (scope, period):
        raw = text.encode("utf-8")
        parts += [struct.pack(">I", len(raw)), raw]
    return b"".join(parts)


def wrap_for_db(dok: bytes, dek_id: bytes, scope: str, period: str, dek: bytes) -> bytes:
    """A DEK wrapped under the database-open key (what ``plx_aead`` unwraps in a session)."""
    nonce = os.urandom(_WRAP_NONCE)
    return nonce + AESGCM(dok).encrypt(nonce, dek, _dok_aad(dek_id, scope, period))


def unwrap_from_db(dok: bytes, dek_id: bytes, scope: str, period: str, blob: bytes) -> bytes:
    try:
        return AESGCM(dok).decrypt(blob[:_WRAP_NONCE], blob[_WRAP_NONCE:],
                                   _dok_aad(dek_id, scope, period))
    except InvalidTag as error:
        raise DecryptError("db-wrapped data key does not open (tampered or moved)") from error


_KEY_COLS = "dek_id, data_class, scope, period, kek_id, wrapped, state, created_at"


class PgCommsKeyStore:
    """``KeyStore`` over ``crypto.data_keys`` in the business database (comms class only;
    DDL: operating.crypto.comms_setup), plus the database-open wrapping. One connection,
    serialised by a lock, opened on first use by ``connect``."""

    def __init__(self, connect: Callable[[], Any]):
        self._connect = connect
        self._conn: Any = None
        self._lock = threading.Lock()

    def _run(self, sql: str, args: Sequence[Any] = ()) -> list[tuple]:
        with self._lock:
            for attempt in (0, 1):
                if self._conn is None or self._conn.closed or self._conn.broken:
                    self._conn = self._connect()
                    self._conn.autocommit = True
                try:
                    cur = self._conn.execute(sql, args)
                    return cur.fetchall() if cur.description else []
                except Exception:
                    if attempt or not (self._conn.closed or self._conn.broken):
                        raise
            raise AssertionError("unreachable")

    @staticmethod
    def _record(row: Sequence[Any]) -> KeyRecord:
        created = row[7]
        return KeyRecord(bytes(row[0]), DataClass(row[1]), row[2], row[3], row[4], bytes(row[5]),
                         row[6], created.timestamp() if hasattr(created, "timestamp") else 0.0)

    def get(self, dek_id: bytes) -> Optional[KeyRecord]:
        rows = self._run(f"SELECT {_KEY_COLS} FROM crypto.data_keys WHERE dek_id = %s", (dek_id,))
        return self._record(rows[0]) if rows else None

    def active(self, data_class: DataClass, scope: str, period: str) -> Optional[KeyRecord]:
        rows = self._run(f"SELECT {_KEY_COLS} FROM crypto.data_keys WHERE data_class = %s AND "
                         "scope = %s AND period = %s AND state = 'active'",
                         (data_class.value, scope, period))
        return self._record(rows[0]) if rows else None

    def insert_active(self, record: KeyRecord) -> KeyRecord:
        self._run("INSERT INTO crypto.data_keys (dek_id, data_class, scope, period, kek_id, "
                  "wrapped, state, created_at) VALUES (%s, %s, %s, %s, %s, %s, 'active', %s) "
                  "ON CONFLICT DO NOTHING",
                  (record.dek_id, record.data_class.value, record.scope, record.period,
                   record.kek_id, record.wrapped,
                   dt.datetime.fromtimestamp(record.created_at or time.time(), dt.timezone.utc)))
        found = self.active(record.data_class, record.scope, record.period)
        if found is None:
            raise KeyStateError("no active comms key after insert")
        return found

    def set_state(self, dek_id: bytes, state: str) -> None:
        if not self._run("UPDATE crypto.data_keys SET state = %s WHERE dek_id = %s RETURNING 1",
                         (state, dek_id)):
            raise KeyNotFound(dek_id.hex())

    def swap_wrapped(self, dek_id: bytes, old_wrapped: bytes, new_wrapped: bytes,
                     new_kek_id: str) -> bool:
        return bool(self._run(
            "UPDATE crypto.data_keys SET wrapped = %s, kek_id = %s, rewrapped_at = now() "
            "WHERE dek_id = %s AND wrapped = %s RETURNING 1",
            (new_wrapped, new_kek_id, dek_id, old_wrapped)))

    def records(self, data_class: Optional[DataClass] = None):
        rows = self._run(f"SELECT {_KEY_COLS} FROM crypto.data_keys WHERE %s::text IS NULL OR "
                         "data_class = %s ORDER BY created_at, dek_id",
                         (data_class.value if data_class else None,
                          data_class.value if data_class else None))
        return iter([self._record(r) for r in rows])

    # the database-open wrapping
    def db_row(self, dek_id: bytes) -> Optional[tuple[KeyRecord, Optional[bytes], Optional[bytes]]]:
        rows = self._run(f"SELECT {_KEY_COLS}, dok_id, db_wrapped FROM crypto.data_keys "
                         "WHERE dek_id = %s", (dek_id,))
        if not rows:
            return None
        r = rows[0]
        return self._record(r), (bytes(r[8]) if r[8] is not None else None), \
            (bytes(r[9]) if r[9] is not None else None)

    def set_db_wrapped(self, dek_id: bytes, dok_id: bytes, blob: bytes) -> None:
        self._run("UPDATE crypto.data_keys SET dok_id = %s, db_wrapped = %s WHERE dek_id = %s "
                  "AND db_wrapped IS NULL", (dok_id, blob, dek_id))

    def known_scopes(self, sources: Sequence[str]) -> dict[str, str]:
        """The scope id of each audience source that has one (read only: a reader's sources
        without a scope have no sealed value yet, so no key)."""
        wanted = sorted({s for s in sources if s})
        if not wanted:
            return {}
        return {r[0]: r[1] for r in self._run(
            "SELECT source, scope FROM crypto.comms_scopes WHERE source = ANY(%s::text[])",
            (wanted,))}

    def scopes(self, sources: Sequence[str]) -> dict[str, str]:
        """The opaque scope id ('c' + 24 random hex) of each audience source, made on first
        use (a concurrent writer's id wins: ON CONFLICT DO NOTHING, then read back)."""
        wanted = sorted({s for s in sources if s is not None})
        if not wanted:
            return {}
        read = ("SELECT source, scope FROM crypto.comms_scopes WHERE source = "
                "ANY(%s::text[])")
        known = {r[0]: r[1] for r in self._run(read, (wanted,))}
        missing = [s for s in wanted if s not in known]
        if missing:
            self._run("INSERT INTO crypto.comms_scopes (source, scope) SELECT s, i FROM "
                      "unnest(%s::text[], %s::text[]) u(s, i) ON CONFLICT (source) DO NOTHING",
                      (missing, ["c" + os.urandom(12).hex() for _ in missing]))
            known.update({r[0]: r[1] for r in self._run(read, (missing,))})
        return known


PACK_SCOPE_BYTES = 25     # a scope id: 'c' + 24 hex (crypto.comms_scopes), plx_aead PACK_SCOPE


class CommsKeys:
    """The comms keys of this process: the database-open key (DOK) and the DEKs, through one
    ``KeyRing`` (KMS) and its ``PgCommsKeyStore``. Duck-types the keyring ``Envelope`` uses.

    KMS calls: one Decrypt of the DOK at start and every ``refresh`` seconds (a background
    thread re-reads it ahead, so no read waits on KMS after start), one GenerateDataKey per
    new (scope, month) a writer needs. Opening any DEK in Python or in a loaded session is a
    local AES unwrap from ``db_wrapped``: never one KMS call per key or per row."""

    def __init__(self, ring: KeyRing, store: PgCommsKeyStore, refresh: float = 150.0):
        self.ring, self.store, self.refresh = ring, store, refresh
        self.cache = DekCache(ttl_seconds=max(ring.cache.ttl, 1.0))
        self._pack: Optional[bytes] = None
        self._lock = threading.Lock()
        # reader packs by their audience sources: (made at, pack); kept ``comms.PACK_SECONDS``
        self._packs: "dict[tuple[str, ...], tuple[float, bytes]]" = {}
        self._thread: Optional[threading.Thread] = None

    # the database-open key
    def _load_dok(self) -> bytes:
        dok = self.ring.write_key(DataClass.COMMS, DOK_SCOPE, DOK_PERIOD)
        pack = self.ring.session_key_pack([dok.dek_id])
        self.ring.cache.drop(("dek", dok.dek_id))          # the next refresh unwraps again
        self.ring.cache.drop(("active", DataClass.COMMS, DOK_SCOPE, DOK_PERIOD))
        return pack

    def session_pack(self) -> bytes:
        """(DOK id || DOK): what ``attach`` loads into a session. Loaded once, then kept
        fresh by a background refresh (a failed refresh keeps the last one and logs)."""
        with self._lock:
            if self._pack is None:
                self._pack = self._load_dok()
                self._start_refresh()
            return self._pack

    def reader_pack(self, scopes: Optional[Iterable[str]] = None) -> bytes:
        """A reader's key pack for ``plx_crypto_set_keys``: (key id || key || scope) of every
        comms data key of ``scopes`` (the scopes, ``crypto.comms_scopes`` ids, whose messages
        the reader may read; None: every scope, a full reader such as the owner), unwrapped
        through KMS (``KeyRing.read_keys``: each key once, cached for the keyring's TTL). Never
        the database-open key: a session holding it opens nothing outside those scopes.
        Destroyed keys are left out."""
        wanted = set(scopes) if scopes is not None else None
        records = [r for r in self.store.records(DataClass.COMMS)
                   if r.state != "destroyed" and r.scope != DOK_SCOPE
                   and (wanted is None or r.scope in wanted)]
        keys = self.ring.read_keys([r.dek_id for r in records])
        out = []
        for r in records:
            scope = r.scope.encode("ascii")
            if len(scope) != PACK_SCOPE_BYTES:
                raise KeyStateError(f"comms scope of key {r.dek_id.hex()} is not a scope id")
            out.append(r.dek_id + keys[r.dek_id]._raw + scope)
        return b"".join(out)

    PACKS_KEPT = 64

    def pack_for_sources(self, sources: Sequence[str],
                         clock: Callable[[], float] = time.monotonic) -> bytes:
        """``reader_pack`` of the scopes of ``sources`` (a reader's audience keys, as the
        permission door decided them), kept ``comms.PACK_SECONDS`` per source list (a key made
        since by another process reaches the reader within that time; one made here drops
        every kept pack at once). b'' when none of them has a scope yet."""
        from operating.crypto.comms import PACK_SECONDS
        key = tuple(sorted(set(sources)))
        now = clock()
        with self._lock:
            hit = self._packs.get(key)
            if hit is not None and now - hit[0] < PACK_SECONDS:
                return hit[1]
        scopes = set(self.store.known_scopes(key).values())
        from operating.crypto import app_seal
        if app_seal.reading():   # the copy sets one of the reader's audiences is a member of
            scopes.update(app_seal.reader_scopes(self.store, key))
        scopes = sorted(scopes)
        pack = self.reader_pack(scopes) if scopes else b""
        with self._lock:
            self._packs[key] = (now, pack)
            while len(self._packs) > self.PACKS_KEPT:
                self._packs.pop(next(iter(self._packs)))
        return pack

    def _start_refresh(self) -> None:
        if self._thread is not None or self.refresh <= 0:
            return

        def loop() -> None:
            while True:
                time.sleep(self.refresh)
                try:
                    pack = self._load_dok()
                    with self._lock:
                        self._pack = pack
                except Exception:   # noqa: BLE001 - the last key stays; the failure is logged
                    LOG.exception("comms database-open key refresh failed; keeping the last one")

        self._thread = threading.Thread(target=loop, name="comms-dok-refresh", daemon=True)
        self._thread.start()

    def _dok(self) -> tuple[bytes, bytes]:
        pack = self.session_pack()
        return pack[:DEK_ID_BYTES], pack[DEK_ID_BYTES:DEK_ID_BYTES + DEK_BYTES]

    # the Envelope's keyring
    def write_key(self, data_class: DataClass, scope: str, period: str) -> DataKey:
        if data_class != DataClass.COMMS or scope == DOK_SCOPE:
            raise KeyStateError("comms keys seal comms values only")
        slot = ("active", scope, period)
        key = self.cache.get(slot)
        if key is not None:
            return key
        key = self.ring.write_key(data_class, scope, period)
        dok_id, dok = self._dok()
        raw = self.ring.session_key_pack([key.dek_id])[DEK_ID_BYTES:]
        self.store.set_db_wrapped(key.dek_id, dok_id,
                                  wrap_for_db(dok, key.dek_id, scope, period, raw))
        self.cache.put(slot, key)
        self.cache.put(("dek", key.dek_id), key)
        with self._lock:
            self._packs.clear()   # a new key: every reader pack kept here is made again
        return key

    def read_key(self, dek_id: bytes) -> DataKey:
        key = self.cache.get(("dek", dek_id))
        if key is not None:
            return key
        found = self.store.db_row(dek_id)
        if found is None:
            raise KeyNotFound(dek_id.hex())
        record, dok_id, blob = found
        if record.state == "destroyed":
            raise KeyStateError(f"data key {dek_id.hex()} is destroyed")
        my_id, dok = self._dok()
        if blob is not None and dok_id == my_id:
            key = DataKey(record, unwrap_from_db(dok, dek_id, record.scope, record.period, blob))
        else:
            key = self.ring.read_key(dek_id)    # wrapped under another DOK: through KMS
        self.cache.put(("dek", dek_id), key)
        return key

    def prepare(self, pairs: Iterable[tuple[Optional[str], str]]) -> dict[str, str]:
        """Before a set-based sealed write: the scope of each audience source and an active,
        database-open DEK for each (scope, period) the rows need. Returns source -> scope."""
        wanted = [(s, p) for s, p in pairs if s is not None]
        scopes = self.store.scopes([s for s, _ in wanted])
        for source, period in sorted(set(wanted)):
            self.write_key(DataClass.COMMS, scopes[source], period)
        return scopes


# ------------------------------------------------------------------------------ runtime

_RUNTIME: list[CommsKeys] = []
_RUNTIME_LOCK = threading.Lock()


def set_runtime(keys: Optional[CommsKeys]) -> None:
    """Install (tests, the comparison harness) or drop the process's comms keys."""
    with _RUNTIME_LOCK:
        _RUNTIME.clear()
        if keys is not None:
            _RUNTIME.append(keys)


def runtime(environ: Optional[Mapping[str, str]] = None) -> CommsKeys:
    """The process's comms keys: KMS (``PLX_KMS_REGION``, ``PLX_KMS_KEY_COMMS``, instance role
    credentials) over ``crypto.data_keys``. Missing configuration raises: fail closed."""
    with _RUNTIME_LOCK:
        if _RUNTIME:
            return _RUNTIME[0]
        env = environ if environ is not None else os.environ
        region, kek = env.get(REGION_ENV, "").strip(), env.get(KEK_ENV, "").strip()
        if not region or not kek:
            raise CommsConfigError(f"{SWITCH} is {mode(env)} but {REGION_ENV} and {KEK_ENV} "
                                   "are not both set")
        from operating.crypto.kms import AwsKmsProvider
        from operating.pg import pool
        store = PgCommsKeyStore(lambda: pool.connect(attach_keys=False))
        keys = CommsKeys(KeyRing(store, AwsKmsProvider(region), {DataClass.COMMS: kek}), store)
        _RUNTIME.append(keys)
        return keys


# ------------------------------------------------------------------------------ Python side

def _envelope(keys: CommsKeys) -> Envelope:
    return Envelope(keys)   # type: ignore[arg-type] - CommsKeys is the keyring it uses


def seal_text(keys: CommsKeys, col: Column, row_key: str, scope: str, period: str,
              text: Optional[str]) -> Optional[str]:
    if text is None:
        return None
    if text.startswith(TEXT_MARK):
        raise FormatError("value is sealed already")
    blob = _envelope(keys).seal(Field(DataClass.COMMS, col.table, col.column, scope), row_key,
                                text, period)
    return TEXT_MARK + base64.b64encode(blob).decode("ascii")


def seal_body(keys: CommsKeys, row_key: str, scope: str, period: str, body: bytes) -> bytes:
    body = bytes(body)
    if body[:1] == b"\x01":
        raise FormatError("body is sealed already")
    return _envelope(keys).seal(Field(DataClass.COMMS, "ontology.text_chunks", "body", scope),
                                row_key, body, period)


def _open_one(keys: CommsKeys, col: Column, row_key: str, blob: bytes) -> bytes:
    header = parse_header(blob)
    scope = keys.read_key(header.dek_id).scope
    return _envelope(keys).open(Field(DataClass.COMMS, col.table, col.column, scope), row_key,
                                blob)


def is_sealed(col: Column, value: Any) -> bool:
    if value is None:
        return False
    if col.shape == "body":
        return bytes(value[:1]) == b"\x01"
    return isinstance(value, str) and value.startswith(TEXT_MARK)


def open_value(keys: CommsKeys, col: Column, row_key: str, value: Any) -> Any:
    """The plaintext of one stored value (a value not sealed is returned as stored): a text
    column's str, a body's zlib bytes. Raises on a sealed value that does not open."""
    if not is_sealed(col, value):
        return value
    if col.shape == "body":
        return _open_one(keys, col, row_key, bytes(value))
    try:
        blob = base64.b64decode(value[len(TEXT_MARK):], validate=True)
    except ValueError as error:
        raise FormatError("marked text is not base64") from error
    return _open_one(keys, col, row_key, blob).decode("utf-8")


def open_values(keys: CommsKeys, col: Column, items: Iterable[tuple[str, Any]]
                ) -> list[Any]:
    """``open_value`` over a batch, each distinct key read once (``read_key`` caches); a value
    that does not open is an ``Unreadable`` in its place, every other row is returned."""
    out: list[Any] = []
    for row_key, value in items:
        try:
            out.append(open_value(keys, col, row_key, value))
        except CryptoError as error:
            out.append(Unreadable(row_key, error))
    return out
