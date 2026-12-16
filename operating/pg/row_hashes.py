"""Each served business-view row's build hash, so a rebuild writes only the rows that moved
(migration 0138, ``<schema>.row_hashes``; used by ``business_views_access.build_view``).

A rebuild staged every row of a view (1.27M for stock_history) into an unlogged ``_next``
table, indexed it, then compared it whole with the served table and its lineage (12-15:
about half of each heavy view's time on the box). Here each made row is hashed as it is
written (``row_hash``: its served values, its two classes, ``ai_ok`` and its lineage row,
the exact Python values handed to COPY) and compared with the hash kept for its handle.
Only a row whose hash differs, or that is new, is staged; a served row no build made any
more is deleted. The rows staged are then applied exactly as before (a staged row equal as
text to the served one writes nothing), so the served table always ends equal to a whole
rebuild.

A kept hash is believed only while the served row and its lineage row are the very tuples
written with it: each hash is kept beside both rows' ``xmin`` and ``ctid`` as they were when
it was recorded. A row any other writer changed since (the people exclusion's
``door.exclude``, a hand fix, a restore) is another tuple: another ``xmin``, or (changed in
the recording transaction itself, as the swap's ``door.follow``) another ``ctid``, since an
UPDATE never reuses its old tuple's slot before its transaction ends. Its hash is not
believed and the row is staged and compared again. Rows a build skipped are checked once more inside the transaction that
applies the build (``moved``): one changed while the view was building fails the build (its
old table kept, the view stays stale and is rebuilt next run), never a silent skip.

Fail closed, by construction: a value of a type whose ``repr`` is not its whole value (any
type outside ``_PLAIN``) gives no hash: that row is staged and compared every build. A
table without ``row_hashes`` (migration not applied) builds as before, whole."""
from __future__ import annotations

import datetime as dt
import hashlib
from decimal import Decimal
from typing import Any, Iterable, Mapping

TABLE = "row_hashes"
# the serialization behind ``row_hash``: a different one never matches a kept hash (every
# row is staged and compared once, then hashed anew)
VERSION = b"bv-row-hash-1\x1f"
# types whose repr states the whole value (no address, no hidden state): exact types only
# (a subclass may carry more than its repr says)
_PLAIN = frozenset({str, int, float, bool, Decimal, dt.date, dt.datetime, dt.time,
                    type(None), bytes})
_SEQ = frozenset({list, tuple})
_FLAT = _PLAIN - {dt.datetime, dt.time}
DDL = (f"CREATE TABLE IF NOT EXISTS {{schema}}.{TABLE} ("
       "view text NOT NULL, handle text NOT NULL, row_hash bytea NOT NULL, "
       "row_xmin bigint NOT NULL, row_ctid tid NOT NULL, lineage_xmin bigint NOT NULL, "
       "lineage_ctid tid NOT NULL, PRIMARY KEY (view, handle))")
# kept beside a handle while the build runs (``Known``)
SKIPPED, STAGED = object(), object()


def _plain(values: Any) -> bool:
    """Whether every value in ``values`` (an iterable; tuples, lists and str-keyed dicts
    inside walked) is of a type whose repr states it whole."""
    if set(map(type, values)) <= _FLAT:   # the common row: one pass in C
        return True
    for v in values:
        t = type(v)
        if t in _FLAT:
            continue
        if t in _SEQ:
            if not _plain(v):
                return False
        elif t is dict:
            if not (all(type(k) is str for k in v) and _plain(v.values())):
                return False
        elif t is dt.datetime or t is dt.time:
            # a zone's repr may not state its rules: only a fixed offset (or none) is plain
            if v.tzinfo is not None and type(v.tzinfo) is not dt.timezone:
                return False
        else:
            return False
    return True


def row_hash(values: tuple, access_class: int, col_class: int, ai_ok: Any,
             lineage: tuple) -> bytes | None:
    """The hash of one row as written: its column values (in the table's column order),
    its access and column class ids, ``ai_ok`` and its lineage row. None when a value is
    of a type whose repr may not state it whole (the row is then always compared)."""
    whole = (values, access_class, col_class, ai_ok, lineage)
    if not (_plain(values) and _plain(lineage) and _plain(whole[1:4])):
        return None
    return hashlib.blake2b(VERSION + repr(whole).encode("utf-8", "surrogatepass"),
                           digest_size=16).digest()


def present(write: Any, schema: str) -> bool:
    return write.execute("SELECT to_regclass(%s)", (f"{schema}.{TABLE}",)
                         ).fetchone()[0] is not None


def ensure(write: Any, schema: str) -> None:
    """A scratch schema's table (the served one is made by migration 0138)."""
    write.execute(DDL.format(schema=schema))


def _xmin(alias: str) -> str:
    return f"{alias}.xmin::text::bigint"


def _same(h: str, t: str, lin: str) -> str:
    """The kept hash ``h`` was written with the tuples ``t`` (the row) and ``lin`` (its
    lineage) as they are now."""
    return (f"{h}.row_xmin = {_xmin(t)} AND {h}.row_ctid = {t}.ctid AND "
            f"{h}.lineage_xmin = {_xmin(lin)} AND {h}.lineage_ctid = {lin}.ctid")


class Known:
    """A view's served handles, each with its kept hash when the hash is believed (the
    served row and its lineage row are still the tuples written with it), else None. A
    handle only the lineage holds (no served row) is listed too: a build that makes no
    row for it deletes its lineage."""

    def __init__(self, hashes: dict[str, Any]) -> None:
        self.hashes = hashes
        self.skipped = 0
        self.staged = 0
        self.unhashed = 0

    @classmethod
    def read(cls, write: Any, schema: str, view: str) -> "Known":
        hashes: dict[str, Any] = {}
        cur = write.execute(
            f"SELECT coalesce(t.handle, l.handle), CASE WHEN {_same('h', 't', 'l')} "
            "THEN h.row_hash END "
            f"FROM {schema}.{view} t FULL JOIN (SELECT handle, xmin, ctid FROM {schema}.lineage "
            "WHERE view = %(v)s) l ON l.handle = t.handle "
            f"LEFT JOIN {schema}.{TABLE} h ON h.view = %(v)s AND "
            "h.handle = coalesce(t.handle, l.handle)", {"v": view})
        for handle, kept in cur:
            if handle is not None:
                hashes[handle] = bytes(kept) if kept is not None else None
        return cls(hashes)

    def unchanged(self, handle: str, made: bytes | None) -> bool:
        """Whether the row of ``handle`` made now (hash ``made``) is the served one: then it
        is not staged. A handle made twice raises (the old build's unique index did)."""
        kept = self.hashes.get(handle)
        if kept is SKIPPED or kept is STAGED:
            raise ValueError(f"duplicate handle in the build: {handle!r}")
        if made is None:
            self.unhashed += 1
        if made is not None and kept is not None and kept == made:
            self.hashes[handle] = SKIPPED
            self.skipped += 1
            return True
        self.hashes[handle] = STAGED
        self.staged += 1
        return False

    def gone(self) -> list[str]:
        """The served (or lineage-only) handles this build did not make: deleted."""
        return [h for h, v in self.hashes.items() if v is not SKIPPED and v is not STAGED]

    def moved(self, write: Any, schema: str, view: str) -> list[str]:
        """The skipped handles whose served row or lineage row is no longer the tuple the
        kept hash was written with (another writer changed it while the view built). A
        kept hash of a handle neither the served table nor the lineage held when the build
        began (both rows deleted by another writer) is let go here."""
        rows = write.execute(
            f"SELECT h.handle FROM {schema}.{TABLE} h LEFT JOIN {schema}.{view} t ON "
            f"t.handle = h.handle LEFT JOIN {schema}.lineage l ON l.view = h.view AND "
            f"l.handle = h.handle WHERE h.view = %s AND (t.handle IS NULL OR l.handle IS "
            f"NULL OR NOT ({_same('h', 't', 'l')}))",
            (view,)).fetchall()
        stray = [r[0] for r in rows if r[0] not in self.hashes]
        if stray:
            write.execute(f"DELETE FROM {schema}.{TABLE} WHERE view = %s AND "
                          "handle = ANY(%s)", (view, stray))
        return [r[0] for r in rows if self.hashes.get(r[0]) is SKIPPED]


def record(write: Any, schema: str, view: str, staged: str, *, table: str | None = None,
           only: str | None = None) -> int:
    """Keep the hashes of ``staged`` (a table of ``handle, row_hash``) beside the served row's
    (``table``: the table about to be renamed the served one, which keeps its tuples) and
    its lineage row's tuple as they are now; the view's hashes of the handles ``only``
    selects (a query; None: every one of the view) are replaced. Returns how many."""
    scope = f" AND handle IN ({only})" if only else ""
    write.execute(f"DELETE FROM {schema}.{TABLE} WHERE view = %s{scope}", (view,))
    return write.execute(
        f"INSERT INTO {schema}.{TABLE} (view, handle, row_hash, row_xmin, row_ctid, "
        "lineage_xmin, lineage_ctid) "
        f"SELECT %(v)s, s.handle, s.row_hash, {_xmin('t')}, t.ctid, {_xmin('l')}, l.ctid "
        f"FROM {staged} s JOIN {schema}.{table or view} t ON t.handle = s.handle "
        f"JOIN {schema}.lineage l ON "
        "l.view = %(v)s AND l.handle = s.handle WHERE s.row_hash IS NOT NULL",
        {"v": view}).rowcount


def forget(write: Any, schema: str, view: str, only: str | None = None) -> None:
    """Drop the view's kept hashes (of the handles ``only`` selects): those rows are staged
    and compared on the next build."""
    scope = f" AND handle IN ({only})" if only else ""
    write.execute(f"DELETE FROM {schema}.{TABLE} WHERE view = %s{scope}", (view,))


def counts(known: "Known | None") -> Mapping[str, int]:
    if known is None:
        return {}
    return {"rows_unchanged": known.skipped, "rows_staged": known.staged,
            "rows_unhashed": known.unhashed}


def handles_table(write: Any, name: str, handles: Iterable[str]) -> None:
    """A temp table ``name(handle)`` of ``handles`` (dropped at commit)."""
    write.execute(f"DROP TABLE IF EXISTS pg_temp.{name}")
    write.execute(f"CREATE TEMP TABLE {name} (handle text PRIMARY KEY) ON COMMIT DROP")
    with write.cursor().copy(f"COPY pg_temp.{name} (handle) FROM STDIN") as cp:
        for h in handles:
            cp.write_row((h,))
