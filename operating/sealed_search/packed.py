"""Packed posting lists: sorted non-negative integer lists stored as uint16 gaps, a gap of 65535
or more written as 65535 with its true value in a uint32 exception array. Two bytes a posting
for every list whose rows are near each other (the large lists that hold most postings); a rare
list pays four more bytes per wide gap. Decoding one list is vectorised: the gaps, the
exceptions put back, a cumulative sum. Exact: ``decode(encode(x)) == x`` for every list.

Arrays (segment-local, so uint32 offsets): ``gaps`` uint16, ``starts`` uint32 (n_lists + 1, into
gaps), ``exc`` uint32 (the wide gaps in list order), ``exc_starts`` uint32 (n_lists + 1).
"""
from __future__ import annotations

import numpy as np

ESC = 0xFFFF


def encode(starts: np.ndarray, values: np.ndarray) -> dict[str, np.ndarray]:
    """``values[starts[k]:starts[k+1]]`` sorted ascending (list k) -> packed arrays."""
    starts = np.asarray(starts, dtype=np.int64)
    values = np.asarray(values, dtype=np.int64)
    if len(values) and (values.min() < 0 or values.max() >= 2 ** 32):
        raise ValueError("packed values are 0 .. 2**32-1")
    if len(values) >= 2 ** 32:
        raise ValueError("a packed table holds fewer than 2**32 postings")
    gaps = np.empty(len(values), dtype=np.int64)
    if len(values):
        gaps[0] = values[0]
        gaps[1:] = values[1:] - values[:-1]
        firsts = starts[:-1][starts[:-1] < starts[1:]]
        gaps[firsts] = values[firsts]          # each list starts from 0
    if len(values) and gaps.min() < 0:
        raise ValueError("a list is not sorted")
    wide = gaps >= ESC
    exc = gaps[wide].astype(np.uint32)
    owner = np.repeat(np.arange(len(starts) - 1), np.diff(starts))
    exc_counts = np.bincount(owner[wide], minlength=len(starts) - 1)
    exc_starts = np.zeros(len(starts), dtype=np.uint32)
    np.cumsum(exc_counts, out=exc_starts[1:])
    packed = np.where(wide, ESC, gaps).astype(np.uint16)
    return {"gaps": packed, "starts": starts.astype(np.uint32), "exc": exc,
            "exc_starts": exc_starts}


class Packed:
    def __init__(self, gaps: np.ndarray, starts: np.ndarray, exc: np.ndarray,
                 exc_starts: np.ndarray):
        self.gaps, self.starts, self.exc, self.exc_starts = gaps, starts, exc, exc_starts

    @classmethod
    def from_arrays(cls, arrays: dict, prefix: str) -> "Packed":
        return cls(arrays[prefix + "gaps"], arrays[prefix + "starts"], arrays[prefix + "exc"],
                   arrays[prefix + "exc_starts"])

    def nbytes(self) -> int:
        return self.gaps.nbytes + self.starts.nbytes + self.exc.nbytes + self.exc_starts.nbytes

    def __len__(self) -> int:
        return len(self.starts) - 1

    def size(self, k: int) -> int:
        return int(self.starts[k + 1]) - int(self.starts[k])

    def sizes(self) -> np.ndarray:
        return np.diff(self.starts.astype(np.int64))

    def get(self, k: int) -> np.ndarray:
        a, b = int(self.starts[k]), int(self.starts[k + 1])
        if a == b:
            return np.zeros(0, np.int64)
        d = self.gaps[a:b].astype(np.int64)
        ea, eb = int(self.exc_starts[k]), int(self.exc_starts[k + 1])
        if eb > ea:
            d[d == ESC] = self.exc[ea:eb]
        return np.cumsum(d)

    def all(self) -> np.ndarray:
        """Every list decoded, in list order (one pass, vectorised)."""
        d = self.gaps.astype(np.int64)
        if not len(d):
            return d
        if len(self.exc):
            d[d == ESC] = self.exc
        c = np.cumsum(d)
        starts = self.starts.astype(np.int64)
        sizes = np.diff(starts)
        before = np.where(starts[:-1] > 0, c[np.maximum(starts[:-1] - 1, 0)], 0)
        before[starts[:-1] == 0] = 0
        return c - np.repeat(before, sizes)

    def range(self, k0: int, k1: int) -> np.ndarray:
        """Lists k0 .. k1-1 decoded and concatenated (each sorted; together not)."""
        if k1 - k0 == 1:
            return self.get(k0)
        parts = [self.get(k) for k in range(k0, k1)]
        return np.concatenate(parts) if parts else np.zeros(0, np.int64)


def prefixed(prefix: str, packed: dict[str, np.ndarray]) -> dict[str, np.ndarray]:
    return {prefix + k: v for k, v in packed.items()}


# ------------------------------------------------------------------------------ compact form
# The word index's compact form: each list's gaps as LEB128 variable-byte integers (a gap under
# 128 is one byte: the large lists, which hold most postings, are mostly that), and the term
# frequencies as 4-bit nibbles (tf - 1 under 15; 15 marks an exception kept apart, by posting
# number). About 1.8 bytes a posting against 3 (uint16 gaps + one tf byte). Exact:
# ``decode(encode(x)) == x`` for every list and every frequency.

_CHUNK = 1 << 22


def _varint(values: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """LEB128 bytes of non-negative ``values`` (< 2**35) and each value's byte count, in slices
    of ``_CHUNK`` values (a segment's 75M postings would need ~4 GB of temporaries at once)."""
    values = np.asarray(values)
    if len(values) > _CHUNK:
        outs, ns = zip(*(_varint_one(values[a:a + _CHUNK])
                         for a in range(0, len(values), _CHUNK)))
        return np.concatenate(outs), np.concatenate(ns)
    return _varint_one(values)


def _varint_one(values: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    v = np.asarray(values, dtype=np.uint64)
    n = np.ones(len(v), dtype=np.int8)
    for k in range(1, 5):
        n += (v >= np.uint64(1) << np.uint64(7 * k)).astype(np.int8)
    if len(v) and int(v.max()) >= 1 << 35:
        raise ValueError("a gap past 2**35")
    ends = np.cumsum(n, dtype=np.int64)
    out = np.empty(int(ends[-1]) if len(v) else 0, dtype=np.uint8)
    first = ends - n
    for k in range(5):
        has = n > k
        byte = ((v[has] >> np.uint64(7 * k)) & np.uint64(0x7F)).astype(np.uint8)
        more = (n[has] > k + 1).astype(np.uint8) << 7
        out[first[has] + k] = byte | more
    return out, n


def encode_var(starts: np.ndarray, values: np.ndarray) -> dict[str, np.ndarray]:
    """``values[starts[k]:starts[k+1]]`` sorted ascending (list k) -> compact arrays:
    ``vbytes`` uint8, ``vstarts`` uint32 (posting offsets, n_lists + 1), ``bstarts`` uint32
    (byte offsets, n_lists + 1)."""
    starts = np.asarray(starts, dtype=np.int64)
    values = np.asarray(values, dtype=np.int64)
    if len(values) and values.min() < 0:
        raise ValueError("packed values are non-negative")
    gaps = np.empty(len(values), dtype=np.int64)
    if len(values):
        gaps[0] = values[0]
        gaps[1:] = values[1:] - values[:-1]
        firsts = starts[:-1][starts[:-1] < starts[1:]]
        gaps[firsts] = values[firsts]
    if len(values) and gaps.min() < 0:
        raise ValueError("a list is not sorted")
    vbytes, n = _varint(gaps)
    del gaps
    # byte offset of each list's first posting: the byte counts summed up to it
    cum = np.zeros(len(values) + 1, dtype=np.int64)
    np.cumsum(n, out=cum[1:], dtype=np.int64)
    bstarts = cum[starts]
    del cum
    if len(vbytes) >= 2 ** 32 or len(values) >= 2 ** 32:
        raise ValueError("a compact table holds fewer than 2**32 bytes and postings")
    return {"vbytes": vbytes, "vstarts": starts.astype(np.uint32),
            "bstarts": bstarts.astype(np.uint32)}


def decode_varint(b: np.ndarray) -> np.ndarray:
    """The integers of LEB128 bytes ``b`` (whole values only)."""
    if not len(b):
        return np.zeros(0, np.int64)
    ends = np.flatnonzero(b < 0x80)
    begins = np.empty(len(ends), dtype=np.int64)
    begins[0] = 0
    begins[1:] = ends[:-1] + 1
    if len(ends) == len(b):              # every value one byte (most of a large list)
        return b.astype(np.int64)
    pos = np.arange(len(b), dtype=np.int64) - np.repeat(begins, ends - begins + 1)
    parts = (b & 0x7F).astype(np.int64) << (7 * pos)
    return np.add.reduceat(parts, begins)


class VarPacked:
    """``Packed``'s interface over the variable-byte form."""

    def __init__(self, vbytes: np.ndarray, vstarts: np.ndarray, bstarts: np.ndarray):
        self.vbytes, self.starts, self.bstarts = vbytes, vstarts, bstarts

    @classmethod
    def from_arrays(cls, arrays: dict, prefix: str) -> "VarPacked":
        return cls(arrays[prefix + "vbytes"], arrays[prefix + "vstarts"],
                   arrays[prefix + "bstarts"])

    def nbytes(self) -> int:
        return self.vbytes.nbytes + self.starts.nbytes + self.bstarts.nbytes

    def __len__(self) -> int:
        return len(self.starts) - 1

    def size(self, k: int) -> int:
        return int(self.starts[k + 1]) - int(self.starts[k])

    def sizes(self) -> np.ndarray:
        return np.diff(self.starts.astype(np.int64))

    def get(self, k: int) -> np.ndarray:
        a, b = int(self.bstarts[k]), int(self.bstarts[k + 1])
        if a == b:
            return np.zeros(0, np.int64)
        return np.cumsum(decode_varint(self.vbytes[a:b]))

    def all(self) -> np.ndarray:
        return np.concatenate([self.get(k) for k in range(len(self))]) if len(self) else \
            np.zeros(0, np.int64)

    def range(self, k0: int, k1: int) -> np.ndarray:
        parts = [self.get(k) for k in range(k0, k1)]
        return np.concatenate(parts) if parts else np.zeros(0, np.int64)


TF_ESC = 15


def encode_tf(tf_minus_one: np.ndarray) -> dict[str, np.ndarray]:
    """Term frequencies (minus one, 0..255) as nibbles: ``tfn`` uint8 (two a byte, the first in
    the low half), ``tfx_at`` uint32 (posting numbers of the exceptions, ascending) and
    ``tfx`` uint8 (their values)."""
    t = np.asarray(tf_minus_one, dtype=np.int64)
    if len(t) and (t.min() < 0 or t.max() > 255):
        raise ValueError("tf - 1 outside 0..255")
    wide = t >= TF_ESC
    nib = np.where(wide, TF_ESC, t).astype(np.uint8)
    if len(nib) % 2:
        nib = np.append(nib, np.uint8(0))
    tfn = (nib[0::2] | (nib[1::2] << 4)).astype(np.uint8)
    return {"tfn": tfn, "tfx_at": np.flatnonzero(wide).astype(np.uint32),
            "tfx": t[wide].astype(np.uint8)}


class TfNibbles:
    def __init__(self, tfn: np.ndarray, tfx_at: np.ndarray, tfx: np.ndarray):
        self.tfn, self.tfx_at, self.tfx = tfn, tfx_at, tfx

    @classmethod
    def from_arrays(cls, arrays: dict) -> "TfNibbles":
        return cls(arrays["tfn"], arrays["tfx_at"], arrays["tfx"])

    @property
    def nbytes(self) -> int:
        return self.tfn.nbytes + self.tfx_at.nbytes + self.tfx.nbytes

    def __len__(self) -> int:
        return 2 * len(self.tfn)

    def __getitem__(self, s: slice) -> np.ndarray:
        """tf - 1 of postings ``s.start .. s.stop`` (uint8, as the one-byte form held)."""
        a, b = int(s.start), int(s.stop)
        if b <= a:
            return np.zeros(0, np.uint8)
        raw = self.tfn[a // 2:(b + 1) // 2]
        both = np.empty(2 * len(raw), dtype=np.uint8)
        both[0::2] = raw & 0x0F
        both[1::2] = raw >> 4
        out = both[a % 2:a % 2 + (b - a)]
        lo, hi = np.searchsorted(self.tfx_at, [a, b])
        if hi > lo:
            out[self.tfx_at[lo:hi].astype(np.int64) - a] = self.tfx[lo:hi]
        return out
