"""Sealed files: index arrays and per-row records written only as AES-256-GCM envelopes
(``operating.crypto.envelope``), opened only in process memory.

Two layouts, both after a plaintext preamble that says nothing about the content (magic, layout,
counts, the key reference):

* ``blocks``: an array cut into blocks of at most ``BLOCK_BYTES``, each its own envelope.
  Opened whole at load (the in-memory index).
* ``records``: fixed-size rows, each its own envelope at a fixed stride, so one row opens
  without reading its neighbours (a full-precision vector read only for a candidate).

Every envelope's associated data names the index, the file and the row/block number
(``Field`` table/column/scope + row key), so a block moved to another place, another file or
another index fails authentication; a tampered byte fails; a different data key fails. The data
key is one ``comms``-class DEK per index build, kept only KMS-wrapped in ``keys.json`` beside the
files (``DirKeyStore``); nothing readable is ever written: no plaintext temp file, no plaintext
fallback (an unreadable block raises, it is never returned empty).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import struct
import threading
from typing import Iterator, Optional, Sequence

import numpy as np

from operating.crypto.classes import DataClass
from operating.crypto import batch
from operating.crypto.envelope import OVERHEAD_BYTES, Envelope, Field, open_rows, parse_header
from operating.crypto.errors import CryptoError, FormatError, KeyStateError
from operating.crypto.keys import KeyRecord, KeyRing

MAGIC = b"PLXSEAL1"
BLOCK_BYTES = 32 << 20
DATA_CLASS = DataClass.COMMS     # derived from message and document content: the content key
TABLE = "sealed_search"
SCOPE = "sealed-search"          # opaque scope id of the index DEK (never a name)
_PRE = struct.Struct(">8sBQQ")   # magic, layout (1 blocks, 2 records), count, record bytes
LAYOUT_BLOCKS, LAYOUT_RECORDS = 1, 2


class DirKeyStore:
    """``KeyStore`` over ``<dir>/keys.json``: the index's DEK records, wrapped only (a wrapped
    DEK is useless without the KMS key and its encryption context)."""

    def __init__(self, directory: Path):
        self.path = Path(directory) / "keys.json"
        self._lock = threading.Lock()

    def _load(self) -> list[KeyRecord]:
        if not self.path.exists():
            return []
        rows = json.loads(self.path.read_text("utf-8"))
        return [KeyRecord(bytes.fromhex(r["dek_id"]), DataClass(r["class"]), r["scope"],
                          r["period"], r["kek_id"], bytes.fromhex(r["wrapped"]), r["state"],
                          float(r["created_at"])) for r in rows]

    def _save(self, rows: Sequence[KeyRecord]) -> None:
        body = json.dumps([{"dek_id": r.dek_id.hex(), "class": r.data_class.value,
                            "scope": r.scope, "period": r.period, "kek_id": r.kek_id,
                            "wrapped": r.wrapped.hex(), "state": r.state,
                            "created_at": r.created_at} for r in rows], indent=1)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(body, "utf-8")
        os.replace(tmp, self.path)

    def get(self, dek_id: bytes) -> Optional[KeyRecord]:
        return next((r for r in self._load() if r.dek_id == dek_id), None)

    def active(self, data_class: DataClass, scope: str, period: str) -> Optional[KeyRecord]:
        return next((r for r in self._load() if r.state == "active" and r.data_class == data_class
                     and r.scope == scope and r.period == period), None)

    def insert_active(self, record: KeyRecord) -> KeyRecord:
        with self._lock:
            rows = self._load()
            for row in rows:
                if (row.state == "active" and row.data_class == record.data_class
                        and row.scope == record.scope and row.period == record.period):
                    return row
            self._save([*rows, record])
            return record

    def set_state(self, dek_id: bytes, state: str) -> None:
        with self._lock:
            rows = self._load()
            if not any(r.dek_id == dek_id for r in rows):
                raise KeyStateError("no such data key")
            self._save([KeyRecord(r.dek_id, r.data_class, r.scope, r.period, r.kek_id,
                                  r.wrapped, state if r.dek_id == dek_id else r.state,
                                  r.created_at) for r in rows])

    def swap_wrapped(self, dek_id: bytes, old_wrapped: bytes, new_wrapped: bytes,
                     new_kek_id: str) -> None:
        raise KeyStateError("a sealed index is rebuilt, not rewrapped in place")

    def records(self, data_class: Optional[DataClass] = None) -> Iterator[KeyRecord]:
        return iter([r for r in self._load() if data_class is None or r.data_class == data_class])


class Sealer:
    """Seals and opens the files of one index build (``index_id``: an opaque build id, the DEK's
    period)."""

    def __init__(self, keyring: KeyRing, index_id: str):
        if not index_id or "/" in index_id:
            raise FormatError("an index id is a non-empty opaque token")
        self.envelope = Envelope(keyring)
        self.keyring = keyring
        self.index_id = index_id

    def field(self, name: str) -> Field:
        return Field(DATA_CLASS, TABLE, name, SCOPE)

    def row_prefix(self, name: str) -> str:
        return f"{self.index_id}/{name}/"

    def _row(self, name: str, i: int) -> str:
        return f"{self.row_prefix(name)}{i}"

    # ------------------------------------------------------------------ blocks (whole arrays)
    def write_bytes(self, path: Path, name: str, data: bytes) -> None:
        view = memoryview(data)
        n = max(1, -(-len(view) // BLOCK_BYTES))
        with open(path, "wb") as out:
            out.write(_PRE.pack(MAGIC, LAYOUT_BLOCKS, n, len(view)))
            for i in range(n):
                blob = self.envelope.seal(self.field(name), self._row(name, i),
                                          bytes(view[i * BLOCK_BYTES:(i + 1) * BLOCK_BYTES]),
                                          self.index_id)
                out.write(struct.pack(">I", len(blob)))
                out.write(blob)

    def read_bytes(self, path: Path, name: str, threads: int = 8) -> bytearray:
        with open(path, "rb") as handle:
            magic, layout, n, total = _PRE.unpack(handle.read(_PRE.size))
            if magic != MAGIC or layout != LAYOUT_BLOCKS:
                raise FormatError(f"{path.name}: not a sealed block file")
            blobs = []
            for _ in range(n):
                (size,) = struct.unpack(">I", handle.read(4))
                blob = handle.read(size)
                if len(blob) != size:
                    raise FormatError(f"{path.name}: truncated")
                blobs.append(blob)
            if handle.read(1):
                raise FormatError(f"{path.name}: trailing bytes")
        out = bytearray(total)
        field = self.field(name)

        def one(i: int) -> None:
            plain = self.envelope.open(field, self._row(name, i), blobs[i])
            start = i * BLOCK_BYTES
            if len(plain) != min(BLOCK_BYTES, total - start):
                raise FormatError(f"{path.name}: block {i} has the wrong length")
            out[start:start + len(plain)] = plain

        with ThreadPoolExecutor(max_workers=max(1, threads)) as pool:
            list(pool.map(one, range(n)))   # the first failure raises: no partial index
        return out

    def write_array(self, path: Path, name: str, array: np.ndarray) -> dict:
        array = np.ascontiguousarray(array)
        self.write_bytes(path, name, array.tobytes())
        return {"file": path.name, "name": name, "dtype": array.dtype.str,
                "shape": list(array.shape)}

    def read_array(self, directory: Path, meta: dict, threads: int = 8) -> np.ndarray:
        raw = self.read_bytes(Path(directory) / meta["file"], meta["name"], threads)
        return np.frombuffer(raw, dtype=np.dtype(meta["dtype"])).reshape(meta["shape"])

    def write_json(self, path: Path, name: str, value: object) -> None:
        self.write_bytes(path, name, json.dumps(value, separators=(",", ":")).encode("utf-8"))

    def read_json(self, path: Path, name: str) -> object:
        return json.loads(bytes(self.read_bytes(path, name)).decode("utf-8"))


class RecordWriter:
    """Fixed-size rows appended one envelope each (``records`` layout); ``start`` is the number
    of the first row this writer seals, so several workers may each write a slice file."""

    def __init__(self, sealer: Sealer, path: Path, name: str, record_bytes: int, start: int = 0):
        self.sealer, self.name, self.record_bytes = sealer, name, record_bytes
        self.field = sealer.field(name)
        self.path = Path(path)
        self.next = start
        self.start = start
        self._out = open(self.path, "wb")
        self._out.write(_PRE.pack(MAGIC, LAYOUT_RECORDS, start, record_bytes))

    def add(self, data: bytes) -> int:
        if len(data) != self.record_bytes:
            raise FormatError("record of the wrong size")
        blob = self.sealer.envelope.seal(self.field, self.sealer._row(self.name, self.next), data,
                                         self.sealer.index_id)
        self._out.write(blob)
        self.next += 1
        return self.next - 1

    def close(self) -> dict:
        self._out.close()
        return {"file": self.path.name, "name": self.name, "start": self.start,
                "count": self.next - self.start, "record_bytes": self.record_bytes}


class RecordReader:
    """Opens single rows of one or more ``records`` slice files by their global row number."""

    def __init__(self, sealer: Sealer, directory: Path, slices: Sequence[dict]):
        self.sealer = sealer
        self.slices = sorted(slices, key=lambda s: s["start"])
        self.starts = np.array([s["start"] for s in self.slices], dtype=np.int64)
        self.fds = []
        for s in self.slices:
            fd = os.open(Path(directory) / s["file"], os.O_RDONLY)
            magic, layout, start, size = _PRE.unpack(os.pread(fd, _PRE.size, 0))
            if magic != MAGIC or layout != LAYOUT_RECORDS or start != s["start"] \
                    or size != s["record_bytes"]:
                raise FormatError(f"{s['file']}: not the sealed record slice the manifest names")
            self.fds.append(fd)
        if self.slices and len({s["name"] for s in self.slices}) != 1:
            raise FormatError("record slices of different files")
        self.name = self.slices[0]["name"] if self.slices else ""
        self.stride = (self.slices[0]["record_bytes"] + OVERHEAD_BYTES) if self.slices else 0
        self.field = sealer.field(self.name)
        # one slice (a segment's vector file): rows read by offsets computed in one step. Not
        # mapped: the search process locks all its memory (mlockall MCL_FUTURE), which would
        # read and pin every mapped ciphertext page (19.8 GB of vectors) at load.
        self._one = len(self.slices) == 1
        if self._one:
            want = _PRE.size + self.slices[0]["count"] * self.stride
            if os.fstat(self.fds[0]).st_size < want:
                raise FormatError(f"{self.slices[0]['file']}: shorter than its rows")

    def prefetch(self, rows: Sequence[int]) -> None:
        """Ask the kernel to start reading these rows' pages (``POSIX_FADV_WILLNEED``: it
        reads them in parallel while the caller opens rows one by one; a hint only, the
        read itself is ``read``). Rows outside every slice are left to ``read`` to refuse."""
        advise = getattr(os, "posix_fadvise", None)
        if advise is None:
            return
        if len(self.slices) == 1:
            start, count = self.slices[0]["start"], self.slices[0]["count"]
            idx = np.asarray(rows, dtype=np.int64) - start
            idx = idx[(idx >= 0) & (idx < count)]
            fd, stride, will = self.fds[0], self.stride, os.POSIX_FADV_WILLNEED
            for off in (_PRE.size + idx * stride).tolist():
                advise(fd, off, stride, will)
            return
        for row in rows:
            k = int(np.searchsorted(self.starts, row, side="right")) - 1
            if 0 <= k and row - self.slices[k]["start"] < self.slices[k]["count"]:
                advise(self.fds[k], _PRE.size + (row - self.slices[k]["start"]) * self.stride,
                       self.stride, os.POSIX_FADV_WILLNEED)

    def read_array(self, rows: Sequence[int]) -> np.ndarray:
        """``read`` as one (n, record bytes) uint8 array: for a one-slice file through the
        native batch opener (operating.crypto.batch; the GIL released, so files open side by
        side), else, or when any row does not open there, through ``read`` (the library's own
        errors)."""
        idx = np.asarray(rows, dtype=np.int64)
        if self._one and len(idx):
            start, count = self.slices[0]["start"], self.slices[0]["count"]
            if int(idx.min()) >= start and int(idx.max()) - start < count:
                offs = _PRE.size + (idx - start) * self.stride
                first = os.pread(self.fds[0], self.stride, int(offs[0]))
                key = self.sealer.keyring.read_key(parse_header(first).dek_id)
                got, _bad = batch.open_file_rows(key, self.field, self.fds[0], offs, idx,
                                                 self.stride, self.sealer.row_prefix(self.name))
                if got is not None:
                    return got
        vals = self.read(idx.tolist())
        if not vals:
            return np.zeros((0, max(self.stride - OVERHEAD_BYTES, 0)), dtype=np.uint8)
        return np.frombuffer(b"".join(vals), dtype=np.uint8).reshape(len(vals), -1)

    def read(self, rows: Sequence[int]) -> list[bytes]:
        """Each row opened (strict: a row that fails authentication raises CryptoError); the
        rows' data key is looked up once (``envelope.open_rows``), not once per row."""
        if self._one:
            start, count = self.slices[0]["start"], self.slices[0]["count"]
            idx = np.asarray(rows, dtype=np.int64)
            if len(idx) and (int(idx.min()) < start or int(idx.max()) - start >= count):
                bad = idx[(idx < start) | (idx - start >= count)][0]
                raise FormatError(f"row {int(bad)} is in no slice")
            fd, stride, pread = self.fds[0], self.stride, os.pread
            blobs = [pread(fd, stride, o) for o in (_PRE.size + (idx - start) * stride).tolist()]
            if any(len(b) != stride for b in blobs):
                raise FormatError("a row is truncated")
            head = self.sealer.row_prefix(self.name)
            return open_rows(self.sealer.keyring, self.field,
                             [head + str(r) for r in idx.tolist()], blobs)
        items = []
        for row in rows:
            k = int(np.searchsorted(self.starts, row, side="right")) - 1
            if k < 0 or row - self.slices[k]["start"] >= self.slices[k]["count"]:
                raise FormatError(f"row {row} is in no slice")
            blob = os.pread(self.fds[k], self.stride,
                            _PRE.size + (row - self.slices[k]["start"]) * self.stride)
            if len(blob) != self.stride:
                raise FormatError(f"row {row}: truncated")
            items.append((self.sealer._row(self.name, row), blob))
        return self.sealer.envelope.open_many(self.field, items, strict=True)

    def close(self) -> None:
        for fd in self.fds:
            os.close(fd)
        self.fds = []


__all__ = ["BLOCK_BYTES", "CryptoError", "DirKeyStore", "RecordReader", "RecordWriter", "Sealer"]
