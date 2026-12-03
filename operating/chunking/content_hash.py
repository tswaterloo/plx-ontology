"""Leaf content-hash helper for chunking and sealed search (``search.chunks.content_sha`` / ``body_sha``).

Kept inside ``operating.chunking`` with no import of ``operating.sealed_search`` so the
chunking layer stays cycle-free across ``integrations`` / ``ontology`` / ``operating``.
``operating.sealed_search.content_hash`` re-exports every symbol here.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import threading
from typing import Any, Optional

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

_SWITCH = "PLX_SEALED_SEARCH"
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
    if (os.environ.get(_SWITCH) or "").strip() != "1":
        return hashlib.sha256(data).hexdigest()
    with _LOCK:
        key = _KEY
    if key is None:
        raise KeyedHashUnavailable("sealed search is on and no content-hash key is configured")
    return hmac.new(key, data, hashlib.sha256).hexdigest()
