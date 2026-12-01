"""``trgm_kernel.c`` loaded with ctypes (compiled once per source version with the host's C
compiler into a private cache directory), or, where it cannot be built, the same algorithm in
Python, logged as a fallback (slower, same values)."""
from __future__ import annotations

import ctypes
import hashlib
import logging
import os
from pathlib import Path
import subprocess
import threading
from typing import Optional

import numpy as np

_SRC = Path(__file__).with_name("trgm_kernel.c")
_LOCK = threading.Lock()
_LIB: Optional[ctypes.CDLL] = None
_TRIED = False
LOG = logging.getLogger("plx.sealed_search")


def _cache_dir() -> Path:
    base = os.environ.get("PLX_SEALED_SEARCH_CACHE") or os.path.join(
        os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "plx-sealed-search")
    return Path(base)


def _build(src_path: Path, flags: list[list[str]]) -> ctypes.CDLL:
    """The shared object of this C source, compiled once per source version into the cache
    (the first flag set the compiler accepts)."""
    src = src_path.read_bytes()
    out = _cache_dir() / f"{src_path.stem}-{hashlib.sha256(src).hexdigest()[:16]}.so"
    if not out.exists():
        out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = out.with_suffix(f".{os.getpid()}.tmp")
        error: Exception = OSError("no compiler flags")
        for extra in flags:
            try:
                subprocess.run(["cc", *extra, "-shared", "-fPIC", "-o", str(tmp), str(src_path)],
                               check=True, capture_output=True, timeout=120)
                break
            except (OSError, subprocess.SubprocessError) as exc:
                error = exc
        else:
            raise error
        os.replace(tmp, out)
    return ctypes.CDLL(str(out))


def lib() -> Optional[ctypes.CDLL]:
    global _LIB, _TRIED
    with _LOCK:
        if _TRIED:
            return _LIB
        _TRIED = True
        try:
            so = _build(_SRC, [["-O2"]])
            so.word_similarity_many.restype = None
            so.word_similarity_many.argtypes = [
                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int64,
                ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p]
            _LIB = so
        except (OSError, subprocess.SubprocessError) as exc:
            LOG.warning("sealed_search_kernel_fallback:python reason=%s", exc)
            _LIB = None
        return _LIB


_HSRC = Path(__file__).with_name("hamming_kernel.c")
_HLIB: Optional[ctypes.CDLL] = None
_HTRIED = False


def hamming_lib() -> Optional[ctypes.CDLL]:
    """``hamming_kernel.c`` (``-march=native`` where the compiler takes it: the host's popcount
    instruction), or None where it cannot be built: the caller then runs the numpy path and
    the fallback is logged here once."""
    global _HLIB, _HTRIED
    with _LOCK:
        if _HTRIED:
            return _HLIB
        _HTRIED = True
        try:
            so = _build(_HSRC, [["-O3", "-march=native"], ["-O3", "-mcpu=native"], ["-O3"]])
            so.hamming_hist.restype = None
            so.hamming_hist.argtypes = [
                ctypes.c_void_p, ctypes.c_int64, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p,
                ctypes.c_uint16, ctypes.c_void_p, ctypes.c_void_p]
            so.select_le.restype = ctypes.c_int64
            so.select_le.argtypes = [ctypes.c_void_p, ctypes.c_int64, ctypes.c_uint16,
                                     ctypes.c_int64, ctypes.c_void_p]
            so.dot_norm_f16.restype = None
            so.dot_norm_f16.argtypes = [ctypes.c_void_p, ctypes.c_int64, ctypes.c_int,
                                        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
            _HLIB = so
        except (OSError, subprocess.SubprocessError) as exc:
            LOG.warning("sealed_search_hamming_fallback:numpy reason=%s", exc)
            _HLIB = None
        return _HLIB


def _one_py(seq: np.ndarray, found: np.ndarray, ulen1: int, strict: bool) -> float:
    from operating.sealed_search.trigram import _sml
    lastpos: dict[int, int] = {}
    ulen2 = count = 0
    upper, lower = -1, (0 if strict else -1)
    best = 0.0
    codes = [int(c) for c in seq]
    for i, c in enumerate(codes):
        idx, bnd = c >> 2, c & 3
        if lower >= 0 or found[idx]:
            if lastpos.get(idx, -1) < 0:
                ulen2 += 1
                if found[idx]:
                    count += 1
            lastpos[idx] = i
        if (bnd & 2) if strict else found[idx]:
            upper = i
            if lower == -1:
                lower, ulen2 = i, 1
            cur = _sml(count, ulen1, ulen2)
            tc, tu, prev = count, ulen2, lower
            for tl in range(lower, upper + 1):
                if not strict or (codes[tl] & 1):
                    t = _sml(tc, ulen1, tu)
                    if t > cur:
                        cur, ulen2, lower, count = t, tu, tl, tc
                ti = codes[tl] >> 2
                if lastpos.get(ti, -1) == tl:
                    tu -= 1
                    if found[ti]:
                        tc -= 1
            best = max(best, cur)
            for tl in range(prev, lower):
                ti = codes[tl] >> 2
                if lastpos.get(ti, -1) == tl:
                    lastpos[ti] = -1
    return best


def word_similarity_many(seq: np.ndarray, offs: np.ndarray, texts: np.ndarray,
                         found: np.ndarray, ulen1: int, strict: bool = False) -> np.ndarray:
    """Word similarity of one query word (``found`` over trigram ids, ``ulen1`` its unique
    trigrams) against each text ``texts[k]`` of a sequence table (``seq``, ``offs``)."""
    texts = np.ascontiguousarray(texts, dtype=np.int64)
    out = np.empty(len(texts), dtype=np.float32)
    if not len(texts) or ulen1 <= 0:
        out[:] = 0
        return out
    so = lib()
    if so is None:
        for k, t in enumerate(texts):
            out[k] = _one_py(seq[offs[t]:offs[t + 1]], found, ulen1, strict)
        return out
    seq = np.ascontiguousarray(seq, dtype=np.int32)
    offs = np.ascontiguousarray(offs, dtype=np.int64)
    found = np.ascontiguousarray(found, dtype=np.uint8)
    lastpos = np.full(len(found), -1, dtype=np.int32)
    so.word_similarity_many(seq.ctypes.data, offs.ctypes.data, texts.ctypes.data, len(texts),
                            found.ctypes.data, int(ulen1), int(bool(strict)),
                            lastpos.ctypes.data, out.ctypes.data)
    return out


def encode(text: str, ids: dict[str, int], add: bool) -> list[int]:
    """A text's codes: (trigram id << 2) | bounds; with ``add`` new trigrams get ids, without
    them a trigram outside ``ids`` is left out (it cannot be one of the query word's)."""
    from operating.sealed_search.trigram import _ordered_with_bounds
    grams, bounds = _ordered_with_bounds(text)
    out = []
    for g, b in zip(grams, bounds):
        k = ids.get(g)
        if k is None:
            if not add:
                k = -1
            else:
                k = ids[g] = len(ids)
        out.append((k << 2) | b if k >= 0 else -1)
    return out


# ---------------------------------------------------------------------------- batch encoding
_LOWER = np.arange(256, dtype=np.uint8)
_LOWER[ord("A"):ord("Z") + 1] += 32
_ALNUM = np.zeros(256, dtype=bool)
for _c in b"abcdefghijklmnopqrstuvwxyz0123456789":
    _ALNUM[_c] = True
_WIDE = 1 << 24          # codes of trigrams with a non-ASCII character start here


def _py_codes(text: str, wide: dict[str, int]) -> list[int]:
    """(trigram code << 2) | bounds, a trigram's code its three ASCII bytes or a dict id."""
    from operating.sealed_search.trigram import _ordered_with_bounds
    grams, bounds = _ordered_with_bounds(text)
    out = []
    for g, b in zip(grams, bounds):
        if g.isascii():
            c = (ord(g[0]) << 16) | (ord(g[1]) << 8) | ord(g[2])
        else:
            c = wide.setdefault(g, _WIDE + len(wide))
        out.append((c << 2) | b)
    return out


def _ascii_codes(raw: bytes) -> np.ndarray:
    """The same codes for an ASCII text, vectorised (pg_trgm: lower case, words of letters and
    digits, two spaces before a word and one after, every window of three)."""
    a = _LOWER[np.frombuffer(raw, dtype=np.uint8)]
    m = _ALNUM[a]
    if not m.any():
        return np.zeros(0, np.int64)
    edges = np.diff(np.concatenate(([0], m.astype(np.int8), [0])))
    starts, ends = np.flatnonzero(edges == 1), np.flatnonzero(edges == -1)
    lens = ends - starts
    # padded words: "  " + word + " "; trigram j of a word of length L: j = 0 .. L
    n_tr = lens + 1
    word_of = np.repeat(np.arange(len(lens)), n_tr)
    j = np.arange(n_tr.sum()) - np.repeat(np.cumsum(n_tr) - n_tr, n_tr)
    pos = starts[word_of] + j - 2                      # text index of the padded char 0

    def ch(k):
        p = pos + k
        inside = (p >= starts[word_of]) & (p < ends[word_of])
        return np.where(inside, a[np.clip(p, 0, len(a) - 1)], 32).astype(np.int64)
    codes = (ch(0) << 16) | (ch(1) << 8) | ch(2)
    bounds = np.where(j == 0, 1, 0) | np.where(j == lens[word_of], 2, 0)
    return (codes << 2) | bounds


def encode_many(texts: list[str]) -> tuple[np.ndarray, np.ndarray, dict[str, int]]:
    """Codes of many texts (int64 ``code << 2 | bounds``), offsets, and the dict of non-ASCII
    trigram codes (shared, so the same trigram has one code across texts and the query)."""
    wide: dict[str, int] = {}
    parts, offs = [], np.zeros(len(texts) + 1, dtype=np.int64)
    for k, t in enumerate(texts):
        raw = t.encode("utf-8")
        c = _ascii_codes(raw) if t.isascii() else np.array(_py_codes(t, wide), dtype=np.int64)
        parts.append(c)
        offs[k + 1] = offs[k] + len(c)
    seq = np.concatenate(parts) if parts else np.zeros(0, np.int64)
    return seq, offs, wide


def gram_code(g: str, wide: dict[str, int]) -> int:
    if g.isascii():
        return (ord(g[0]) << 16) | (ord(g[1]) << 8) | ord(g[2])
    return wide.get(g, -1)
