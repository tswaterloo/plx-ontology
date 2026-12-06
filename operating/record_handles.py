"""The one version-free rule for a record handle: a handle names a record AND the data
version it was read at (``api://public.app_purchase_order/{...}@5a1c29f59e06162d-21992``,
the capture store's grammar ``<scheme>://<path>@<generation>-<capture id>``,
``integrations.capture_store.make_handle``); a load that re-reads a source moves the version
on every record of it (the 12-05 Portal load: every Portal handle's version moved), so
anything that asks "the same record?" compares ``record_key``, never the handle as written.

Only that version tail is the version: a 16-hex generation, a dash and a capture number,
right before the end or the handle's first ``#`` (a fragment, kept: ``...@<v>#total`` names
the record's ``total``, never the record). Any other ``@`` is part of the name
(``graph-mail://people/person/bob@plx.com``, a mail changeKey ``...@CQAAAB...``): a handle
without the version tail is its own key. Stdlib only, so any layer imports it."""
from __future__ import annotations

import re
from typing import Any, Iterable

# the capture store's version tail (``capture_store._VERSION_TAIL``), before the first ``#``
_VERSION = re.compile(r"^([^#]*)@[0-9a-f]{16}-[1-9][0-9]*(#|\Z)")
# the same in Postgres (an ARE; the first match, as ``re.sub(count=1)``), spelled without
# braces: callers ``str.format`` SQL holding it (a ``{16}`` there is a replacement field)
_VERSION_SQL = "'^([^#]*)@" + "[0-9a-f]" * 16 + "-[1-9][0-9]*(#|$)'"


def record_key(handle: Any) -> str:
    """The record a handle names, without its version tail (``@<generation>-<n>``); its
    ``#fragment`` kept. A handle without the tail is its own key."""
    h = str(handle or "")
    return _VERSION.sub(r"\1\2", h, count=1)


def record_keys(handles: Iterable[Any]) -> list[str]:
    """``record_key`` of each handle, each key once, in the order first named."""
    return list(dict.fromkeys(record_key(h) for h in handles or () if h))


def record_key_sql(expr: str) -> str:
    """``record_key`` of the SQL text expression ``expr``."""
    return f"regexp_replace({expr}, {_VERSION_SQL}, '\\1\\2')"


def same_record_sql(col: str, key_expr: str) -> str:
    """SQL: the handle column ``col`` names the record of the key ``key_expr`` (a
    ``record_key``), at any version. Written so a btree index on ``col`` serves it, through a
    guarded (``security_barrier``) view too: the first conjunct holds only comparisons (the
    key itself, or the range of the key's versions: its part before any ``#``, then ``@``,
    C-ordered, ``'@' < 'A'``), the second confirms the row's own key."""
    head = f"split_part({key_expr}, '#', 1)"
    return (f"(({col} = {key_expr} OR ({col} >= {head} || '@' AND {col} < {head} || 'A')) "
            f"AND ({col} = {key_expr} OR {record_key_sql(col)} = {key_expr}))")


# Postgres: a link array's keys, by migration 0111's IMMUTABLE LEAKPROOF function, so the GIN
# expression indexes over it (0112, ``comms_indexes``) answer ``record_keys_sql(records) &&
# <keys>`` as the ``records`` GIN answers ``records && <handles>``, through a guarded view too
KEYS_FUNCTION = "plx_ops.record_keys"
KEYS_CHECK_SECONDS = 60.0   # how long a store's answer "is the function there" is kept
_KEYS_SEEN: dict[Any, tuple[float, bool]] = {}


def record_keys_sql(array_expr: str) -> str:
    """SQL: the ``record_key`` of each element of the text[] ``array_expr`` (0111's
    function: the expression the 0112 GIN indexes are over)."""
    return f"{KEYS_FUNCTION}({array_expr})"


def keys_function_ready(pg: Any, store: Any = None) -> bool:
    """Whether the store ``pg`` reads has migration 0111's function (kept for
    ``KEYS_CHECK_SECONDS`` per ``store``, a DSN or any key; None: asked every time). A store
    without it matches links by the handle as written (exact versions), and that is logged:
    never a silent loss of every link a reload moved."""
    import logging
    import time
    now = time.monotonic()
    hit = _KEYS_SEEN.get(store) if store is not None else None
    if hit is not None and now - hit[0] < KEYS_CHECK_SECONDS:
        return hit[1]
    try:
        row = pg.execute("SELECT to_regprocedure(%s) IS NOT NULL",
                         (f"{KEYS_FUNCTION}(text[])",)).fetchone()
    except Exception as exc:  # noqa: BLE001 - a store that cannot say: exact versions, logged
        logging.getLogger(__name__).warning("%s not checked (%s): exact versions",
                                            KEYS_FUNCTION, type(exc).__name__)
        return False
    ok = bool(row and row[0] is True)
    if not ok and (hit is None or hit[1]):
        logging.getLogger(__name__).warning(
            "%s is missing (migration 0111 not applied): links are matched by exact "
            "version, so links a data reload moved are not found", KEYS_FUNCTION)
    if store is not None:
        _KEYS_SEEN[store] = (now, ok)
    return ok


def links_name_sql(array_expr: str, keys_param: str, handles_param: str, ready: bool) -> str:
    """SQL: the link array ``array_expr`` names any of the records ``keys_param`` (their
    ``record_keys``) at any version when the store has 0111's function (``ready``), else
    any of the exact ``handles_param`` (the fallback ``keys_function_ready`` logs)."""
    if ready:
        return f"{record_keys_sql(array_expr)} && {keys_param}"
    return f"{array_expr} && {handles_param}"


__all__ = ["KEYS_FUNCTION", "keys_function_ready", "links_name_sql", "record_key",
           "record_key_sql", "record_keys", "record_keys_sql", "same_record_sql"]
