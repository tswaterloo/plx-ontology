"""Sealed search (prototype, switch OFF): ``search.chunks``' word and meaning retrievers
answered from an index that exists in readable form only in the search process's memory.

Design and measurements: docs/sealed-search.md. In short:

* Built on a Spark from the database copy (``build``): per chunk its unit, markings, kind, item
  and word count; per (chunk, lexeme) its term frequency; per embedded chunk its 1024 sign bits;
  the full-precision vectors as one sealed row each. Every file is AES-256-GCM sealed under one
  ``comms``-class data key per build (``sealed``), the key itself only KMS-wrapped.
* Loaded at start into memory (``index.SealedIndex.load``), decrypted there and nowhere else.
* Answers ``retrievers.dense`` and ``retrievers.bm25`` with the SQL retrievers' contract: the
  reader's predicate on every row before any rank or cut, ``PER_ITEM``/``DEEP`` shaping, ties
  by chunk id; exact df/N/avgdl and an exhaustive sign-bit scan instead of estimates and walks.

Switch: ``PLX_SEALED_SEARCH=1`` (default off) routes those two retrievers here;
``PLX_SEALED_SEARCH_DIR`` is the index directory; keys from KMS (``PLX_KMS_COMMS_KEY``,
``PLX_KMS_REGION``). On but not loadable is an error the search reports as a failed list
(``dense_failed:SealedSearchUnavailable``), never a silent fall back to the database.
"""
from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any, Optional

SWITCH = "PLX_SEALED_SEARCH"
DIR = "PLX_SEALED_SEARCH_DIR"
SOCKETS = "PLX_SEALED_SEARCH_SOCKETS"      # comma-separated: the process, then its standby
FALLBACK = "PLX_SEALED_SEARCH_FALLBACK"    # "sql": only while the database still holds today's indexes


class SealedSearchUnavailable(RuntimeError):
    pass


# What must land before the switch may route live reads here (review fb6fd1f5d5): until then
# a static build would miss chunks written after it. Only a Spark-copy rehearsal
# (PLX_SEALED_SEARCH_REHEARSAL=1) may route reads while this is not empty.
# Since the data-protection train: the write stamps and logs are the
# train's (``operating.pg.dp_train stamp-search``, the comms builds), and the process follows
# its database by them (``delta``; the server refuses to start without ``--follow-dsn``
# outside a static copy, and its first catch-up fails when a stamp or log is missing).
PENDING: tuple[str, ...] = (
    "content hash conversion of stored rows before keyed hashing goes live",
)
REHEARSAL = "PLX_SEALED_SEARCH_REHEARSAL"


def enabled() -> bool:
    return (os.environ.get(SWITCH) or "").strip() == "1"


# The word list alone from the process (bm25-exact-1210): ``PLX_SEARCH_WORDS_PROCESS=1`` routes
# ``retrievers.bm25`` to the process on ``PLX_SEALED_SEARCH_SOCKETS`` (exact BM25 over every
# readable row, the reader's scope applied in the process before anything is ranked). Separate
# from ``PLX_SEALED_SEARCH``: that switch also keys the stored content hashes (``content_hash``),
# which waits on their conversion (``PENDING``); reading the word list from the process changes
# nothing stored. A process that does not answer falls back to the database's list, logged and
# said in the search's notes (``note_fallback``), never silently.
WORDS = "PLX_SEARCH_WORDS_PROCESS"
_WORDS_CLIENT: Optional[Any] = None


def words_routed() -> bool:
    return (os.environ.get(WORDS) or "").strip() == "1"


def words_service() -> Any:
    """The process's client for the word list (``PLX_SEALED_SEARCH_SOCKETS``); none named
    is ``SealedSearchUnavailable``."""
    global _WORDS_CLIENT
    sockets = [p.strip() for p in (os.environ.get(SOCKETS) or "").split(",") if p.strip()]
    if not sockets:
        raise SealedSearchUnavailable(f"{WORDS}=1 but {SOCKETS} names no socket")
    with _LOCK:
        if _WORDS_CLIENT is None or _WORDS_CLIENT.paths != sockets:
            from operating.sealed_search.client import SocketClient
            _WORDS_CLIENT = SocketClient(sockets)
        return _WORDS_CLIENT


_LOCK = threading.Lock()
_SERVICE: Optional[Any] = None


def service() -> Any:
    """The search process's client (``PLX_SEALED_SEARCH_SOCKETS``), or, without sockets (a
    developer's run), the index loaded in this process (KMS unwraps its one data key)."""
    global _SERVICE
    if PENDING and (os.environ.get(REHEARSAL) or "").strip() != "1":
        raise SealedSearchUnavailable(f"{SWITCH}=1 refused: pending " + "; ".join(PENDING))
    if _SERVICE is not None:
        return _SERVICE
    sockets = [p.strip() for p in (os.environ.get(SOCKETS) or "").split(",") if p.strip()]
    if sockets:
        from operating.sealed_search.client import SocketClient
        return SocketClient(sockets)
    with _LOCK:
        if _SERVICE is not None:
            return _SERVICE
        directory = (os.environ.get(DIR) or "").strip()
        if not directory or not (Path(directory) / "index.json").is_file():
            raise SealedSearchUnavailable(f"{SWITCH}=1 but {DIR} names no sealed index")
        from operating.sealed_search.build import keyring_for
        from operating.sealed_search.index import SealedIndex
        try:
            _SERVICE = SealedIndex.load(Path(directory), keyring_for(Path(directory), None))
        except Exception as exc:  # noqa: BLE001 - surfaced as the list's typed failure
            raise SealedSearchUnavailable(f"sealed index did not load: {type(exc).__name__}: "
                                          f"{exc}") from exc
        return _SERVICE


def reset() -> None:
    global _SERVICE
    with _LOCK:
        _SERVICE = None


_FALLBACKS = 0


def sql_fallback() -> bool:
    return (os.environ.get(FALLBACK) or "").strip() == "sql"


def note_fallback(retriever: str, error: Exception) -> None:
    """A retriever ran on the database because no sealed process answered: logged and counted,
    and the search that saw the count move says ``sealed_search_fallback:sql``."""
    global _FALLBACKS
    import logging
    logging.getLogger("plx.sealed_search").warning(
        "sealed_search_fallback:sql retriever=%s reason=%s", retriever, error)
    with _LOCK:
        _FALLBACKS += 1


def fallback_count() -> int:
    with _LOCK:
        return _FALLBACKS


_BEHIND = 0


def note_behind(op: Any, behind: Any) -> None:
    """A chunk answer the process gave while it could not catch up with the database (its
    delta segments: rows written since may be missing): logged and counted, and the search
    that saw the count move says ``sealed_search_behind``."""
    global _BEHIND
    import logging
    logging.getLogger("plx.sealed_search").warning("sealed_search_behind op=%s %s", op, behind)
    with _LOCK:
        _BEHIND += 1


def behind_count() -> int:
    with _LOCK:
        return _BEHIND
