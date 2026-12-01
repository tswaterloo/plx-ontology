"""The stored hash of a chunk's text (``search.chunks.content_sha``, the duplicate key
``body_sha``): one definition. A plain SHA-256 of text lets anyone holding the database confirm a
guessed text and find its row (a known plaintext for every other leak), so with the sealed
search switch on it is HMAC-SHA256 under a key of the ``search`` class (the search-tokens KMS
key), derived from the key ring's index root with its own label; the output keeps the column's
shape (64 lower-case hex). With the switch on and no key configured the hash is refused
(``KeyedHashUnavailable``), never computed plain. Switch off: the plain SHA-256 of today.

Turning it on changes every stored value: the conversion recomputes them from the opened text
(the sealed build or the comms-enc rewrite), never mixes plain and keyed values in one column.
"""
from __future__ import annotations

import hashlib
import hmac
import threading
from typing import Any, Optional

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

_LABEL = b"plx-content-hash-v1"
_LOCK = threading.Lock()
_KEY: Optional[bytes] = None


class KeyedHashUnavailable(RuntimeError):
    pass


def configure(keyring: Any, name: str = "index-root", period: str = "v1") -> None:
    """Derive the content-hash key from the key ring's search-class root (KMS-unwrapped once)."""
    global _KEY
    root = keyring.index_root(name, period)
    key = HKDF(hashes.SHA256(), 32, _LABEL, b"content-hash").derive(root)
    with _LOCK:
        _KEY = key


def clear() -> None:
    global _KEY
    with _LOCK:
        _KEY = None


def digest(data: bytes) -> str:
    from operating import sealed_search
    if not sealed_search.enabled():
        return hashlib.sha256(data).hexdigest()
    with _LOCK:
        key = _KEY
    if key is None:
        raise KeyedHashUnavailable("sealed search is on and no content-hash key is configured")
    return hmac.new(key, data, hashlib.sha256).hexdigest()
