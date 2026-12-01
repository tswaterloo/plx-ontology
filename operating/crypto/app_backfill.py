"""Old rows of the app-sealed tables (``operating.crypto.app_seal``) sealed, or opened back for a
rollback, by copy-and-swap: never an in-place UPDATE (review M3: an UPDATE leaves every old
plaintext row version in the table's files until a vacuum reuses the page).

One transaction per table:

1. ``LOCK TABLE ... IN EXCLUSIVE MODE``: writers wait, readers go on.
2. ``CREATE TEMP TABLE`` with every row, each sealed column sealed in the statement
   (``app_seal.sealed_sql(if_plain=True)``: a value already sealed is kept as it is), the keys
   made before (``app_seal.prepare``), under each row's scope: a reading's copy set
   (``copy_source_sql`` over its message copies' audiences, members recorded), a matter's
   owner, a precedent's or an act's person, a table's one scope.
3. ``TRUNCATE`` the table (a new file: the old one, with every plaintext row version, is
   unlinked at commit) and insert the rows back; the table keeps its OID, so its views, grants,
   indexes and the readers' statements stay as they are. Readers wait only for this step.
4. Before commit: the row count is the same and the coverage check's own predicate finds no
   untreated value in a sealed column (``open``: no sealed value left); else it rolls back.

``direction="open"`` is the rollback's step (on -> read -> open -> off): the same copy with
every sealed column opened (``app_seal.opened_sql``). Prints nothing of a row; returns counts.
The switch must be ``on`` (sealing) or ``read`` (opening) and the session must hold the keys
(``comms.attach``). Evidence label of its tests: isolated-fixture (scratch Postgres, plx_aead).
"""
from __future__ import annotations

import time
from typing import Any, Mapping, Optional

from operating.crypto import app_seal, coverage

# tables the backfill knows: their sealed columns are app_seal.COLUMNS'
TABLES = ("assist.readings", "assist.matters", "assist.actions", "assist.precedents",
          "assist.write_journal", "assist.po_closures")

# a reading's scope: its message copies' audiences (one definition of the scope in SQL:
# app_seal.copy_source_sql; the Python writer's is app_seal.copy_source)
_READING_AUDIENCES = (
    "(SELECT array_agg(a) FROM (SELECT e.audience_keys[1] AS a FROM biz.emails e WHERE "
    "{t}.source = 'emails' AND e.handle = ANY({t}.handles) UNION ALL SELECT m.audience_keys[1] "
    "FROM biz.teams_messages m WHERE {t}.source = 'teams_messages' AND "
    "m.handle = ANY({t}.handles)) z)")


class BackfillError(Exception):
    """The copy did not check out (a count or an untreated value): rolled back, nothing swapped."""


def _cols(pg: Any, table: str) -> list[tuple[str, str]]:
    return [(r[0], r[1]) for r in pg.execute(
        "SELECT attname, format_type(atttypid, atttypmod) FROM pg_attribute WHERE attrelid = "
        "%s::regclass AND attnum > 0 AND NOT attisdropped ORDER BY attnum", (table,)).fetchall()]


def _source_sql(table: str, alias: str) -> str:
    if table == "assist.readings":
        aud = _READING_AUDIENCES.format(t=alias)
        return f"coalesce({app_seal.copy_source_sql(aud)}, {app_seal._lit(app_seal.UNSCOPED)})"
    return app_seal.source_sql(table, alias)


def _record_copy_sets(pg: Any, table: str) -> int:
    """The members of every copy set the readings take (``crypto.comms_scope_members``)."""
    if table != "assist.readings":
        return 0
    aud = _READING_AUDIENCES.format(t="r")
    src = app_seal.copy_source_sql(aud)
    got = pg.execute(
        f"INSERT INTO crypto.comms_scope_members (source, member) SELECT DISTINCT s.src, m "
        f"FROM (SELECT {src} AS src, {aud} AS auds FROM assist.readings r) s, unnest(s.auds) m "
        f"WHERE s.src LIKE {app_seal._lit(app_seal.COPY_SET_PREFIX + '%')} AND m <> '' "
        "ON CONFLICT DO NOTHING")
    return got.rowcount


def _untreated(pg: Any, rel: str, table: str, sealed: list[str], types: Mapping[str, str],
               direction: str) -> dict[str, int]:
    """{column: values not in the wanted form}: sealing, the coverage check's own predicate
    (a value held and not sealed); opening, a value still holding a sealed text anywhere."""
    m = coverage.load()
    out = {}
    for c in sealed:
        if direction == "seal":
            e = m.decision(table, c)
            where = (f"{coverage.filled_sql(f's.{chr(34)}{c}{chr(34)}', types[c])} AND "
                     f"{coverage.plain_predicate(e, c, types[c])}")
        else:
            where = f"strpos(s.\"{c}\"::text, U&'\\FDD0') > 0"
        out[c] = int(pg.execute(f"SELECT count(*) FROM {rel} s WHERE {where}").fetchone()[0])
    return out


def backfill(pg: Any, table: str, *, direction: str = "seal",
             environ: Optional[Mapping[str, str]] = None) -> dict[str, Any]:
    """Copy-and-swap ``table``'s rows with its sealed columns sealed (``direction="seal"``, the
    switch on) or opened (``"open"``, the switch read or on). ``pg``: a connection whose
    session holds the keys, not in a transaction. Returns counts; raises ``BackfillError``
    (rolled back) when the copy does not check out."""
    if table not in TABLES:
        raise BackfillError(f"{table}: not an app-sealed table")
    if direction not in ("seal", "open"):
        raise BackfillError(f"unknown direction {direction!r}")
    mode = app_seal.mode(environ)
    if direction == "seal" and mode != "on":
        raise BackfillError(f"sealing needs {app_seal.SWITCH}=on (it is {mode})")
    if direction == "open" and mode == "off":
        raise BackfillError(f"opening needs {app_seal.SWITCH}=read or on")
    cols = _cols(pg, table)
    types = dict(cols)
    sealed = [c.column for c in app_seal.COLUMNS if c.table == table and app_seal.ready(c)
              and c.column in types]
    if not sealed:
        return {"table": table, "direction": direction, "rows": 0, "sealed_columns": 0}
    t0 = time.monotonic()
    if direction == "seal":   # the scopes' keys before the copy (outside its lock)
        sources = [r[0] for r in pg.execute(
            f"SELECT DISTINCT {_source_sql(table, 't')} FROM {table} t").fetchall()]
        app_seal.prepare(table, sources, environ)
    items = []
    for name, _typ in cols:
        if name not in sealed:
            items.append(f't."{name}"')
        elif direction == "seal":
            items.append(app_seal.sealed_sql(f't."{name}"', table, name, "t", environ,
                                             if_plain=True, source=_source_sql(table, "t"))
                         + f' AS "{name}"')
        else:
            items.append(app_seal.opened_sql(f't."{name}"', table, name, "t", alias=f'"{name}"',
                                             environ=environ))
    with pg.transaction():
        members = _record_copy_sets(pg, table) if direction == "seal" else 0
        pg.execute(f"LOCK TABLE {table} IN EXCLUSIVE MODE")
        n = int(pg.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
        pg.execute(f"CREATE TEMP TABLE app_backfill_copy ON COMMIT DROP AS SELECT "
                   f"{', '.join(items)} FROM {table} t")
        copied = int(pg.execute("SELECT count(*) FROM app_backfill_copy").fetchone()[0])
        left = _untreated(pg, "app_backfill_copy", table, sealed, types, direction)
        if copied != n or any(left.values()):
            raise BackfillError(f"{table}: copy of {copied} of {n} rows, untreated {left}")
        t1 = time.monotonic()
        pg.execute(f"TRUNCATE {table}")
        names = ", ".join(f'"{c}"' for c, _ in cols)
        pg.execute(f"INSERT INTO {table} ({names}) SELECT {names} FROM app_backfill_copy")
        back = int(pg.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
        if back != n:
            raise BackfillError(f"{table}: {back} rows back of {n}")
        pg.execute("DROP TABLE app_backfill_copy")   # now, also inside an outer transaction
        swap_s = time.monotonic() - t1
    pg.execute(f"ANALYZE {table}")
    return {"table": table, "direction": direction, "rows": n, "sealed_columns": len(sealed),
            "untreated_after": 0, "copy_set_members": members,
            "readers_waited_s": round(swap_s, 2), "seconds": round(time.monotonic() - t0, 2)}


__all__ = ["BackfillError", "TABLES", "backfill"]
