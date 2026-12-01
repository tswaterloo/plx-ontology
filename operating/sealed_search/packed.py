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
