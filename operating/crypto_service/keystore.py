"""The service's key table (``crypto_svc.data_keys``: every class, wrapped keys only) and the
encrypt-only key ring that capture and the conversion runner write with.

The table holds no secret: a wrapped key opens only through the provider (KMS or the interim
KEK) under its context. ``EncryptOnlyKeyRing`` never unwraps: each (class, scope, month) it
writes gets a fresh key from an encrypt-only provider (``providers.CaptureWrapProvider`` or KMS
GenerateDataKey without Decrypt), an older active key of the same slot is set ``decrypt_only``
first, so a restarted writer never needs to read a key back.
"""
from __future__ import annotations

import datetime as dt
import os
import threading
import time
from typing import Any, Callable, Iterator, Optional

from operating.crypto.classes import DataClass
from operating.crypto.errors import KeyNotFound, KeyStateError
from operating.crypto.keys import (DEK_ID_BYTES, DataKey, DekCache, KEY_STATES, KeyRecord,
                                   KeyRing, wrap_context)

DDL = """
CREATE SCHEMA IF NOT EXISTS crypto_svc;
CREATE TABLE IF NOT EXISTS crypto_svc.data_keys (
  dek_id     bytea PRIMARY KEY CHECK (length(dek_id) = 16),
  data_class text  NOT NULL CHECK (data_class IN ('comms', 'identity', 'search', 'restricted', 'backup')),
  scope      text  NOT NULL CHECK (scope <> ''),
  period     text  NOT NULL CHECK (period <> ''),
  kek_id     text  NOT NULL,
  wrapped    bytea NOT NULL,
  state      text  NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'decrypt_only', 'destroyed')),
  created_at timestamptz NOT NULL DEFAULT now(),
  rewrapped_at timestamptz);
CREATE UNIQUE INDEX IF NOT EXISTS data_keys_one_active
  ON crypto_svc.data_keys (data_class, scope, period) WHERE state = 'active';
"""
_COLS = "dek_id, data_class, scope, period, kek_id, wrapped, state, created_at"


class PgKeyTable:
    """``KeyStore`` over ``crypto_svc.data_keys``; one connection, serialised."""

    def __init__(self, connect: Callable[[], Any]):
        self._connect, self._conn, self._lock = connect, None, threading.Lock()

    def _run(self, sql: str, args: tuple = ()) -> list[tuple]:
        with self._lock:
            if self._conn is None or self._conn.closed:
                self._conn = self._connect()
                self._conn.autocommit = True
            cur = self._conn.execute(sql, args)
            return cur.fetchall() if cur.description else []

    def install(self) -> None:
        self._run(DDL)

    @staticmethod
    def _record(row: tuple) -> KeyRecord:
        dek_id, cls, scope, period, kek, wrapped, state, created = row
        return KeyRecord(bytes(dek_id), DataClass(cls), scope, period, kek, bytes(wrapped), state,
                         created.timestamp() if isinstance(created, dt.datetime) else 0.0)

    def get(self, dek_id: bytes) -> Optional[KeyRecord]:
        rows = self._run(f"SELECT {_COLS} FROM crypto_svc.data_keys WHERE dek_id = %s", (dek_id,))
        return self._record(rows[0]) if rows else None

    def active(self, data_class: DataClass, scope: str, period: str) -> Optional[KeyRecord]:
        rows = self._run(f"SELECT {_COLS} FROM crypto_svc.data_keys WHERE data_class = %s AND "
                         "scope = %s AND period = %s AND state = 'active'",
                         (data_class.value, scope, period))
        return self._record(rows[0]) if rows else None

    def insert_active(self, record: KeyRecord) -> KeyRecord:
        self._run("INSERT INTO crypto_svc.data_keys (dek_id, data_class, scope, period, kek_id, "
                  "wrapped, state) VALUES (%s, %s, %s, %s, %s, %s, 'active') ON CONFLICT DO NOTHING",
                  (record.dek_id, record.data_class.value, record.scope, record.period,
                   record.kek_id, record.wrapped))
        winner = self.active(record.data_class, record.scope, record.period)
        if winner is None:
            raise KeyStateError("no active data key after insert")
        return record if winner.dek_id == record.dek_id else winner

    def set_state(self, dek_id: bytes, state: str) -> None:
        if state not in KEY_STATES:
            raise KeyStateError(f"unknown key state {state!r}")
        if not self._run("UPDATE crypto_svc.data_keys SET state = %s WHERE dek_id = %s "
                         "RETURNING 1", (state, dek_id)):
            raise KeyNotFound(dek_id.hex())

    def swap_wrapped(self, dek_id: bytes, old_wrapped: bytes, new_wrapped: bytes,
                     new_kek_id: str) -> bool:
        return bool(self._run(
            "UPDATE crypto_svc.data_keys SET wrapped = %s, kek_id = %s, rewrapped_at = now() "
            "WHERE dek_id = %s AND wrapped = %s RETURNING 1",
            (new_wrapped, new_kek_id, dek_id, old_wrapped)))

    def records(self, data_class: Optional[DataClass] = None) -> Iterator[KeyRecord]:
        if data_class is None:
            rows = self._run(f"SELECT {_COLS} FROM crypto_svc.data_keys")
        else:
            rows = self._run(f"SELECT {_COLS} FROM crypto_svc.data_keys WHERE data_class = %s",
                             (data_class.value,))
        return iter([self._record(r) for r in rows])


class EncryptOnlyKeyRing(KeyRing):
    """A ``KeyRing`` whose ``write_key`` only ever generates (never unwraps) and whose reads
    refuse. Keys it made stay in its cache for the writer's run (``cache`` TTL)."""

    def write_key(self, data_class: DataClass, scope: str, period: str) -> DataKey:
        slot = ("active", data_class, scope, period)
        with _SLOT_LOCK:
            key = self.cache.get(slot)
            if key is not None:
                return key
            old = self.store.active(data_class, scope, period)
            if old is not None:
                self.store.set_state(old.dek_id, "decrypt_only")
            dek_id = os.urandom(DEK_ID_BYTES)
            kek = self.kek_for(data_class)
            plaintext, wrapped = self.provider.generate_data_key(
                kek, wrap_context(data_class, scope, period, dek_id))
            record = KeyRecord(dek_id, data_class, scope, period, kek, wrapped, "active",
                               time.time())
            if self.store.insert_active(record) is not record:
                raise KeyStateError("another writer made this slot's key at the same moment")
            key = DataKey(record, plaintext, self.budget)
            self.cache.put(slot, key)
            return key

    def read_key(self, dek_id: bytes) -> DataKey:
        raise KeyStateError("an encrypt-only writer opens nothing")

    def read_keys(self, dek_ids: Any) -> dict:
        raise KeyStateError("an encrypt-only writer opens nothing")


_SLOT_LOCK = threading.Lock()


def writer_cache() -> DekCache:
    """A writer's run keeps its keys for a week at most (no unwrap is possible to refill)."""
    return DekCache(ttl_seconds=7 * 24 * 3600.0, max_entries=100_000)
