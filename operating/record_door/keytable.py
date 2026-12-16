"""The key table on the box: the wrapped data keys of what the Workbench sealed for the record
door (SQLite, 0600, ``<state>/record-door/keys.sqlite``). It holds no key in the clear: each row
is a data key wrapped by KMS (or, until KMS exists, wrapped to the door's interim X25519 key),
under the context {class, month, purpose}; only the door unwraps it. Deleting a month's rows
shreds that month (backups keep them until their own retention ends).

Implements ``operating.crypto.keys.KeyStore`` so the library's rotation (``rotation.
rewrap_deks``: interim-wrapped keys moved under KMS, no value re-encrypted) runs on it as is.
"""
from __future__ import annotations

from pathlib import Path
import sqlite3
import threading
from typing import Iterator, Optional

from operating.crypto.classes import DataClass
from operating.crypto.keys import KeyRecord


class KeyTable:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fresh = not self.path.exists()
        self._conn = sqlite3.connect(str(self.path), timeout=30, check_same_thread=False,
                                     isolation_level=None)
        self._lock = threading.Lock()
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS data_keys (dek_id BLOB PRIMARY KEY, data_class TEXT NOT "
            "NULL, scope TEXT NOT NULL, period TEXT NOT NULL, kek_id TEXT NOT NULL, wrapped BLOB "
            "NOT NULL, state TEXT NOT NULL CHECK (state IN ('active','decrypt_only','destroyed')),"
            " created_at REAL NOT NULL)")
        self._conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS data_keys_active ON data_keys "
                           "(data_class, scope, period) WHERE state = 'active'")
        if fresh:
            self.path.chmod(0o600)

    @staticmethod
    def _record(row: tuple) -> KeyRecord:
        return KeyRecord(bytes(row[0]), DataClass(row[1]), row[2], row[3], row[4], bytes(row[5]),
                         row[6], row[7])

    _COLS = "dek_id, data_class, scope, period, kek_id, wrapped, state, created_at"

    def get(self, dek_id: bytes) -> Optional[KeyRecord]:
        with self._lock:
            row = self._conn.execute(f"SELECT {self._COLS} FROM data_keys WHERE dek_id = ?",
                                     (dek_id,)).fetchone()
        return self._record(row) if row else None

    def many(self, dek_ids: list) -> dict[bytes, KeyRecord]:
        out: dict[bytes, KeyRecord] = {}
        ids = list(dict.fromkeys(dek_ids))
        with self._lock:
            for at in range(0, len(ids), 500):
                part = ids[at:at + 500]
                rows = self._conn.execute(
                    f"SELECT {self._COLS} FROM data_keys WHERE dek_id IN "
                    f"({','.join('?' * len(part))})", part).fetchall()
                for row in rows:
                    rec = self._record(row)
                    out[rec.dek_id] = rec
        return out

    def active(self, data_class: DataClass, scope: str, period: str) -> Optional[KeyRecord]:
        with self._lock:
            row = self._conn.execute(
                f"SELECT {self._COLS} FROM data_keys WHERE data_class = ? AND scope = ? AND "
                f"period = ? AND state = 'active'", (data_class.value, scope, period)).fetchone()
        return self._record(row) if row else None

    def insert_active(self, record: KeyRecord) -> KeyRecord:
        with self._lock:
            try:
                self._conn.execute(
                    f"INSERT INTO data_keys ({self._COLS}) VALUES (?, ?, ?, ?, ?, ?, 'active', ?)",
                    (record.dek_id, record.data_class.value, record.scope, record.period,
                     record.kek_id, record.wrapped, record.created_at))
                return record
            except sqlite3.IntegrityError:
                pass
        got = self.active(record.data_class, record.scope, record.period)
        if got is None:
            raise sqlite3.IntegrityError("key id collision")
        return got

    def set_state(self, dek_id: bytes, state: str) -> None:
        with self._lock:
            self._conn.execute("UPDATE data_keys SET state = ? WHERE dek_id = ?", (state, dek_id))

    def swap_wrapped(self, dek_id: bytes, old_wrapped: bytes, new_wrapped: bytes,
                     new_kek_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE data_keys SET wrapped = ?, kek_id = ? WHERE dek_id = ? AND wrapped = ?",
                (new_wrapped, new_kek_id, dek_id, old_wrapped))
            return cur.rowcount == 1

    def records(self, data_class: Optional[DataClass] = None) -> Iterator[KeyRecord]:
        with self._lock:
            if data_class is None:
                rows = self._conn.execute(f"SELECT {self._COLS} FROM data_keys").fetchall()
            else:
                rows = self._conn.execute(f"SELECT {self._COLS} FROM data_keys WHERE "
                                          f"data_class = ?", (data_class.value,)).fetchall()
        for row in rows:
            yield self._record(row)
