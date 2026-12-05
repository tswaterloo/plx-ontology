"""Which copy of a message (a meeting) outranks which: kept with the rows, read by the Ask's
one-row-per-message views (``comms_identity``).

An identity view shows, of the copies of one message a reader may read, the representative:
the copy no other readable copy outranks (``comms_identity._outranks``). Deciding that per
statement meant looking every copy's fellow copies up (12-05 live: a 12-month count 3.4 s
-> 13.7 s), though the answer hardly depends on the reader: a copy that no other copy
outranks at all is the representative for every reader who may read it, and one whose
outranking copies all sit in mailboxes (units) a reader does not hold is that reader's
representative too. So the stored tables carry, beside them and written in the same
transactions as their rows (``business_comms``: a build's stage and swap, a refresh in
place), one row per copy that other copies outrank:

    <biz>.<SIDE[view]> (key, handle, outranked int4multirange)

``outranked``: the units of every copy outranking it (any copy with a handle, whatever the
door later says of it). The identity view then decides a copy with no row at once, and one
whose ``outranked`` holds no unit the reader holds at once; only a copy outranked inside the
reader's own units looks its fellow copies up through the door's own conditions (a copy
there may still be one the reader may not read: the people set, hidden ids). A row's unit,
key and rank change only when the row is written (a build or a refresh, where this follows),
so ``outranked`` is exact; a unit it holds that the row no longer has would only cost a
lookup. The person schema reads per copy and never this."""
from __future__ import annotations

from typing import Any

from operating.pg import business_views as bv

# table -> its outranked copies' table (same schema)
SIDE: dict[str, str] = {"emails": "email_outranked", "meetings": "meeting_outranked"}
NOTED = "cr_keys"   # pg_temp: the keys a refresh's rows had or have (``note``, ``follow``)
# decided whole at every refresh: a refresh also moves rows it did not read (``mail_calendar``:
# an invitation's move or cancellation updates the calendar's own copy), and the table is
# small (live 12-05: 36k copies, 13k outranked, 0.6 s)
WHOLE = frozenset({"meetings"})


def key(view: str, a: str) -> str:
    """The identity of row ``a`` as one text (NULL: a copy that is a thing of its own), as
    ``comms_identity._key`` decides who shares it."""
    if view == "emails":
        return f"nullif({a}.message_id, '')"
    return (f"CASE WHEN nullif({a}.ical_uid, '') IS NOT NULL AND {a}.start_at IS NOT NULL "
            f"THEN {a}.ical_uid || '|' || extract(epoch FROM {a}.start_at)::text END")


def _in_keys(view: str, a: str) -> str:
    # the rows of the noted keys, by the key's own index for mail (message_id)
    if view == "emails":
        return f"{a}.message_id IN (SELECT k FROM pg_temp.{NOTED})"
    return f"{key(view, a)} IN (SELECT k FROM pg_temp.{NOTED})"


def fill_sql(view: str, table: str, into: str, scope: str = "true") -> str:
    """Rows of ``into`` for the copies of ``table`` matching ``scope`` (over alias ``t``;
    whole identities: a scope names every copy of each key it touches)."""
    from operating.pg.comms_identity import RANK
    k = key(view, "t")
    return (f"INSERT INTO {into} (key, handle, outranked) SELECT k, handle, outranked FROM ("
            f"SELECT {k} AS k, t.handle, range_agg(int4range(t.unit, t.unit, '[]')) OVER ("
            f"PARTITION BY {k} ORDER BY {RANK[view]('t')} ROWS BETWEEN UNBOUNDED PRECEDING "
            f"AND 1 PRECEDING) AS outranked FROM {table} t WHERE {k} IS NOT NULL AND "
            f"t.handle IS NOT NULL AND ({scope})) x WHERE outranked IS NOT NULL")


def _create(write: Any, name: str) -> None:
    # the identity view reads ``outranked`` by handle from the index alone
    write.execute(f"CREATE TABLE {name} (key text NOT NULL, handle text NOT NULL, "
                  "outranked int4multirange NOT NULL, PRIMARY KEY (handle) INCLUDE (outranked))")


def _index(write: Any, name: str) -> None:
    write.execute(f"CREATE INDEX ON {name} (key)")
    write.execute(f"ANALYZE {name}")


def has(write: Any, view: str, schema: str | None = None) -> bool:
    s = schema or bv.SCHEMA
    return write.execute("SELECT to_regclass(%s) IS NOT NULL",
                         (f"{s}.{SIDE[view]}",)).fetchone()[0]


def stage(write: Any, view: str, table: str, schema: str | None = None) -> None:
    """``<side>_next`` from a build's staged table ``table`` (``swap`` puts it in place)."""
    if view not in SIDE:
        return
    s = schema or bv.SCHEMA
    nxt = f"{s}.{SIDE[view]}_next"
    with write.transaction():
        write.execute(f"DROP TABLE IF EXISTS {nxt}")
        _create(write, nxt)
        write.execute(fill_sql(view, f"{s}.{table}", nxt))
        _index(write, nxt)


def swap(write: Any, view: str, schema: str | None = None) -> None:
    """In a build's swap (the caller's transaction, after its table's rename and before its
    views are made again): the staged side table replaces the old one."""
    if view not in SIDE:
        return
    s, side = schema or bv.SCHEMA, SIDE[view]
    if write.execute("SELECT to_regclass(%s) IS NULL", (f"{s}.{side}_next",)).fetchone()[0]:
        # a build that staged none (fail closed: the identity view is then not made)
        write.execute(f"DROP TABLE IF EXISTS {s}.{side}")
        return
    write.execute(f"DROP TABLE IF EXISTS {s}.{side}")
    write.execute(f"ALTER TABLE {s}.{side}_next RENAME TO {side}")


def ensure(write: Any, view: str, schema: str | None = None) -> bool:
    """The side table of ``<schema>.<view>`` made from the table as it stands when missing
    (``sql_views``' install and follow, before an identity view over it is made); whether
    it was made now."""
    s = schema or bv.SCHEMA
    if view not in SIDE or has(write, view, s):
        return False
    with write.transaction():
        write.execute(f"LOCK TABLE {s}.{view} IN SHARE MODE")   # no refresh writes under it
        if has(write, view, s):
            return False
        _create(write, f"{s}.{SIDE[view]}")
        write.execute(fill_sql(view, f"{s}.{view}", f"{s}.{SIDE[view]}"))
        _index(write, f"{s}.{SIDE[view]}")
    return True


def note(write: Any, view: str, where: str, schema: str | None = None) -> None:
    """A refresh, before it writes: the keys of its rows matching ``where`` (alias ``t``)."""
    if view not in SIDE:
        return
    s = schema or bv.SCHEMA
    write.execute(f"CREATE TEMP TABLE IF NOT EXISTS {NOTED} (k text)")
    write.execute(f"INSERT INTO pg_temp.{NOTED} SELECT DISTINCT {key(view, 't')} FROM "
                  f"{s}.{view} t WHERE ({where}) AND {key(view, 't')} IS NOT NULL")


def follow(write: Any, view: str, where: str, schema: str | None = None) -> int:
    """A refresh, after it wrote (its transaction): every key it touched (``note``d before,
    and its rows matching ``where`` now) decided again; how many rows the side table holds
    for them now. Nothing where the side table is not made yet (``ensure`` makes it whole)."""
    if view not in SIDE:
        return 0
    s = schema or bv.SCHEMA
    note(write, view, where, s)
    try:
        if not has(write, view, s):
            return 0
        side = f"{s}.{SIDE[view]}"
        if view in WHOLE:
            write.execute(f"DELETE FROM {side}")
            return write.execute(fill_sql(view, f"{s}.{view}", side)).rowcount
        write.execute(f"DELETE FROM {side} WHERE key IN (SELECT k FROM pg_temp.{NOTED})")
        return write.execute(fill_sql(view, f"{s}.{view}", side, _in_keys(view, "t"))).rowcount
    finally:
        write.execute(f"DROP TABLE IF EXISTS pg_temp.{NOTED}")
