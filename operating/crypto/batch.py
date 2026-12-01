"""Open many sealed records of one file in one native call (``gcm_rows.c``): the same envelope
format and associated data as ``envelope`` (tested equal, value for value, and refusing the
same moved, tampered and foreign rows), with the per-row work out of Python and the GIL released
so several files open side by side. Where the helper cannot be built (no C compiler, no
libcrypto 3) it is not used, logged once, and callers open rows through ``envelope``."""
from __future__ import annotations

import ctypes
import glob
import hashlib
import logging
import os
from pathlib import Path
import subprocess
import threading
from typing import Optional

import numpy as np

from operating.crypto.envelope import ENVELOPE_V1, OVERHEAD_BYTES, Field, _lp
from operating.crypto.errors import DecryptError
from operating.crypto.keys import DataKey

LOG = logging.getLogger("plx.crypto")
_SRC = Path(__file__).with_name("gcm_rows.c")
_LOCK = threading.Lock()
_LIB: Optional[ctypes.CDLL] = None
_TRIED = False


def _libcrypto() -> Optional[str]:
    for pattern in ("/usr/lib/*-linux-gnu/libcrypto.so.3", "/usr/lib64/libcrypto.so.3",
                    "/usr/lib/libcrypto.so.3"):
        found = sorted(glob.glob(pattern))
        if found:
            return found[0]
    return None


def lib() -> Optional[ctypes.CDLL]:
    global _LIB, _TRIED
    with _LOCK:
        if _TRIED:
            return _LIB
        _TRIED = True
        try:
            crypto = _libcrypto()
            if crypto is None:
                raise OSError("no libcrypto.so.3")
            src = _SRC.read_bytes()
            base = os.environ.get("PLX_CRYPTO_CACHE") or os.path.join(
                os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "plx-crypto")
            out = Path(base) / f"gcm_rows-{hashlib.sha256(src + crypto.encode()).hexdigest()[:16]}.so"
            if not out.exists():
                out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                tmp = out.with_suffix(f".{os.getpid()}.tmp")
                subprocess.run(["cc", "-O2", "-shared", "-fPIC", "-o", str(tmp), str(_SRC), crypto],
                               check=True, capture_output=True, timeout=120)
                os.replace(tmp, out)
            so = ctypes.CDLL(str(out))
            so.open_rows_gcm.restype = ctypes.c_int64
            so.open_rows_gcm.argtypes = [
                ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int64,
                ctypes.c_int64, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int64, ctypes.c_char_p,
                ctypes.c_int64, ctypes.c_char_p, ctypes.c_int64, ctypes.c_void_p]
            _LIB = so
        except (OSError, subprocess.SubprocessError) as exc:
            LOG.warning("crypto_batch_fallback:python reason=%s", exc)
            _LIB = None
        return _LIB


def open_file_rows(key: DataKey, field: Field, fd: int, offsets: np.ndarray, rows: np.ndarray,
                   stride: int, row_prefix: str) -> tuple[Optional[np.ndarray], int]:
    """The plaintexts of the envelopes at ``offsets`` of ``fd`` (``stride`` bytes each, row key
    ``row_prefix + str(row)``), one row of the returned (n, stride - 46) uint8 array each, all
    under ``key``. Returns (array, -1); (None, i) when row i did not open here (another key,
    short read, failed authentication: the caller opens the rows through ``envelope`` and gets
    the library's own error); (None, -2) when the helper is not available."""
    if key.data_class != field.data_class or key.scope != field.scope:
        raise DecryptError("envelope does not belong to this field's class and scope")
    so = lib()
    if so is None:
        return None, -2
    offsets = np.ascontiguousarray(offsets, dtype=np.int64)
    rows = np.ascontiguousarray(rows, dtype=np.int64)
    n = len(rows)
    if len(offsets) != n:
        raise ValueError("as many offsets as rows")
    out = np.empty((n, stride - OVERHEAD_BYTES), dtype=np.uint8)
    if n == 0:
        return out, -1
    expect = bytes([ENVELOPE_V1, field.data_class.code]) + key.dek_id
    mid = _lp(field.table) + _lp(field.column)
    tail = _lp(field.scope)
    prefix = row_prefix.encode("utf-8")
    bad = so.open_rows_gcm(key._raw, fd, offsets.ctypes.data, rows.ctypes.data, n, stride,
                           expect, mid, len(mid), prefix, len(prefix), tail, len(tail),
                           out.ctypes.data)
    if bad != -1:
        out.fill(0)
        return None, int(bad)
    return out, -1
