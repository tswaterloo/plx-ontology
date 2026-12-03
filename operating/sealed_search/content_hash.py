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

from operating.chunking.content_hash import (
    KeyedHashUnavailable,
    _KEY,
    _LABEL,
    _LOCK,
    clear,
    configure,
    digest,
)

__all__ = ["KeyedHashUnavailable", "clear", "configure", "digest"]
