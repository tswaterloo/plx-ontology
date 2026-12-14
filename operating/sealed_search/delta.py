"""Delta segments: the sealed search process kept current with the database it was built from
(docs/sealed-search.md 6, 6.3; the data-protection train's write stamps).

A build reads ``search.chunks``, the biz comms tables and the sealed value cells in ONE snapshot
and keeps it as its cut-off. What was written after it is found by the write stamps, never by
item time or a guessed order:

* ``search.chunks``: rows whose ``written_xid`` the cut-off's snapshot could not see (new or
  rewritten: a re-embed, a re-chunk), read by the stamp's partial index; and the chunk ids
  ``search.chunks_gone`` logged since (deleted). Every older doc of such an id stops being
  alive; the rows read become one delta segment (``build.SegmentWriter`` in memory, the build's
  own reader and checks), appended (``SealedIndex.extend``).
* the sealed value cells' words: the keys the cells log (``write_stamp.CELLS_LOG``: every
  insert, rewrite and delete of a sealed cell, whatever wrote it) names since, dropped from
  older parts and read again with their words cut by ``sq_words`` over the opened value
  (``cell_words.LiveCellWords.apply``), in a session holding the reader key pack.
* the ILIKE candidates: the comms rows written since (``written_xid``), their grams as a new
  part (``candidates.LiveColumn``); a deleted row's handle may stay a candidate (a superset).

All three are read in one REPEATABLE READ snapshot, which becomes the new cut-off. A catch-up
runs every ``interval`` seconds (``start``) and before a request that needs it:

* ``dense`` / ``bm25`` / ``fuzzy``: no reader rechecks chunks past the cut-off, so every such
  request is answered after a catch-up that STARTED after the request arrived (``ensure``;
  requests that arrive while one runs share the next): a chunk committed before the request is
  never missed. Measured cost in docs/sealed-search.md 6.4.
* ``value_words``: the reader sends the data version it reads; a catch-up runs only when the
  process holds another one (the reader's statement is exact either way: ``cell_words``).
* ``candidates``: the caller rechecks every row past the answer's cut-off (contract), so only
  the periodic catch-up (it keeps that recheck small).

A catch-up that fails is logged and kept in ``status`` (``failing_since``, ``reason``); a
chunk answer given while the process is behind says so (``behind``: the client counts it and
the search notes ``sealed_search_behind``), never silently. The nightly merge is a fresh build
(``build``); the logs are trimmed below the oldest cut-off still served (``trim_sql``).
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Optional, Sequence

import numpy as np

from operating.pg import chunk_vectors, write_stamp
from operating.sealed_search import build as build_mod
from operating.sealed_search import candidates as cand_mod
from operating.sealed_search import cell_words as cw

LOG = logging.getLogger("plx.sealed_search.delta")
INTERVAL_S = 60.0

_PAST = ("{col} >= pg_snapshot_xmin(%(snap)s::pg_snapshot) AND NOT "
         "pg_visible_in_snapshot({col}, %(snap)s::pg_snapshot)")
GONE_SQL = (f"SELECT DISTINCT g.chunk_id FROM {write_stamp.GONE} g WHERE "
            + _PAST.format(col="g.written_xid"))
CELLS_CHANGED_SQL = (f"SELECT DISTINCT g.src, g.field FROM {write_stamp.CELLS_LOG} g WHERE "
                     + _PAST.format(col="g.written_xid"))


class DeltaError(RuntimeError):
    """A catch-up that cannot follow (another table, a marking outside the vocabulary, a
    cut-off without its snapshot): a fresh build is needed; said in ``status``."""


def _snapshot_of(cutoff: Any) -> str:
    snap = cutoff.get("snapshot") if isinstance(cutoff, dict) else None
    if not isinstance(snap, str) or not cw.SNAPSHOT_RE.fullmatch(snap):
        raise DeltaError(f"a cut-off without its snapshot cannot be followed: {cutoff!r}")
    return snap


def chunk_delta(conn: Any, index: Any, snap_new: str) -> dict[str, Any]:
    """The chunks written and deleted past ``index``'s cut-off (in ``conn``'s snapshot), as one
    segment (``SealedIndex.extend``); the cut-off moves to ``snap_new``."""
    old = _snapshot_of(index.cutoff)
    gone = [r[0] for r in conn.execute(GONE_SQL, {"snap": old}).fetchall()]
    # A full build can also be loaded as a words-only process. Use the loaded
    # index's mode, not the manifest, to avoid reading vectors and headers there.
    sql = build_mod.rows_sql(words_only=index.words_only,
                             narrow=not index.words_only and chunk_vectors.read_mode(conn) == "narrow")
    rows = conn.cursor(binary=True).execute(sql + " WHERE " + _PAST.format(col="c.written_xid"), {
        "model": index.embed_model, "snap": old}).fetchall()
    cutoff = cand_mod.cutoff(snap_new)
    if not gone and not rows:
        with index.rw.write():
            index.cutoff = cutoff
            index.manifest = {**index.manifest, "cutoff": cutoff}
        return {"chunks": 0, "gone": 0}
    units = list(index.manifest["units"])
    kinds = list(index.manifest["kinds"])
    seen_u, seen_k = set(units), set(kinds)
    for r in rows:
        if r[1] not in seen_u:
            units.append(r[1])
            seen_u.add(r[1])
        if r[3] not in seen_k:
            kinds.append(r[3])
            seen_k.add(r[3])
    if len(units) > 65535 or len(kinds) > 255:
        raise DeltaError("units or kinds past the index's integer widths: rebuild")
    cat = {"units": units, "kinds": kinds, "markings": list(index.manifest["markings"]),
           "dim": index.dim}
    writer = build_mod.SegmentWriter(None, None, len(index.segments), cat)
    dim = index.dim
    try:
        for chunk_id, key, markings, kind, item, emb, lx, tf, header in rows:
            vec = None
            if emb is not None:
                raw = bytes(emb)
                if int.from_bytes(raw[:2], "big") != dim or len(raw) != 4 + 2 * dim:
                    raise DeltaError("an embedding of another dimension")
                vec = np.frombuffer(raw, dtype=">f2", offset=4).astype("<f2")
            writer.add(chunk_id, key, markings, kind, item, vec, lx, tf, header or "")
    except build_mod.BuildError as exc:
        raise DeltaError(f"a delta row outside the index's catalog: {exc}") from exc
    arrays = writer.arrays()
    with index.rw.write():
        got = index.extend(arrays, writer.vectors(), gone=gone, units=units, kinds=kinds,
                           cutoff=cutoff)
    return {"chunks": len(rows), "gone": len(gone), **got}


def cells_delta(conn: Any, words: Any) -> dict[str, Any]:
    """The sealed cells the log names past ``words``' cut-off, read again with their words (a
    session holding the reader key pack); the cut-off moves to this snapshot."""
    old = words.as_of
    snap = old.get("snapshot")
    if snap is None:
        raise DeltaError("the cell words were built without the cells log's snapshot: rebuild "
                         "them with the log in place")
    as_of = cw.as_of_from(conn.execute(cw.CUTOFF_SQL).fetchone())
    if "snapshot" not in as_of:
        raise DeltaError(f"{write_stamp.CELLS_LOG} is gone: the cell words cannot follow")
    if as_of["table"] != old["table"]:
        raise DeltaError("value_cells was swapped or compacted since the build: rebuild")
    changed = conn.execute(CELLS_CHANGED_SQL, {"snap": snap}).fetchall()
    rows: list = []
    if changed:
        rows = conn.execute(
            cw.build_sql() + " AND (c.src, c.field) IN (SELECT * FROM unnest(%s::bigint[], "
            "%s::int[]))", ([int(s) for s, _f in changed], [int(f) for _s, f in changed])
        ).fetchall()
    got = words.apply(rows, [(int(s), int(f)) for s, f in changed], as_of)
    return {"cells_changed": len(changed), **got}


def candidates_delta(conn: Any, index: Any) -> dict[str, Any]:
    """Each candidate table's rows written past its cut-off, a new part per column."""
    out: dict[str, int] = {}
    snap = conn.execute("SELECT pg_current_snapshot()::text").fetchone()[0]
    by_table: dict[str, list[str]] = {}
    for name in sorted(index.columns):
        schema, table, column = name.split(".")
        by_table.setdefault(f"{schema}.{table}", []).append(name)
    for qual, names in by_table.items():
        lives = []
        for name in names:
            col = index.columns[name]
            if not isinstance(col, cand_mod.LiveColumn):
                col = index.columns[name] = cand_mod.LiveColumn(col)
            lives.append(col)
        old = _snapshot_of(lives[0].watermark)
        cols = [n.split(".")[2] for n in names]
        sel = ", ".join(f'"{c}"' for c in cols)
        rows = conn.execute(f"SELECT handle, {sel} FROM {qual} c WHERE handle IS NOT NULL AND "
                            + _PAST.format(col="c.written_xid"), {"snap": old}).fetchall()
        as_of = cand_mod.cutoff(snap)
        handles = cand_mod.Handles([r[0] for r in rows])
        for i, live in enumerate(lives):
            live.add(cand_mod.ColumnIndex.build(live.name, [(r[0], r[1 + i]) for r in rows],
                                                as_of, handles))
        out[qual] = len(rows)
    return out


class Follower:
    """Keeps ``index`` (a ``SealedIndex`` with, when loaded, ``cell_words`` and
    ``candidate_index``) current: module doc. ``connect()`` gives a new connection to the
    database the index was built from; ``pack`` the reader key pack (the cells' words)."""

    def __init__(self, index: Any, connect: Callable[[], Any], *,
                 pack: Optional[Callable[[], bytes]] = None,
                 interval: float = INTERVAL_S, clock: Callable[[], float] = time.monotonic):
        """``pack``: gives the reader key pack of every scope (``CommsKeys.reader_pack``),
        asked again whenever cells changed (a new scope's keys reach the follower)."""
        self.index, self._connect, self.pack = index, connect, pack
        self.interval, self.clock = interval, clock
        words = getattr(index, "cell_words", None)
        if words is not None and not isinstance(words, cw.LiveCellWords):
            index.cell_words = cw.LiveCellWords(words)
        self._conn: Any = None
        self._tag: Optional[str] = None
        self._loaded_at = 0.0
        self._cv = threading.Condition()
        self._running = False
        self._last_start: Optional[float] = None
        self._last_error: Optional[BaseException] = None
        self.status: dict[str, Any] = {"catch_ups": 0, "last_ok_at": None,
                                       "failing_since": None, "reason": None, "last": None}
        self._stop = threading.Event()

    # -- one catch-up ------------------------------------------------------------------------
    def _connection(self) -> Any:
        if self._conn is None or getattr(self._conn, "closed", False):
            conn = self._connect()
            conn.autocommit = True
            self._conn = conn
            self._tag = None   # a new session holds no pack
        return self._conn

    def catch_up(self, parts: Sequence[str] = ("chunks", "cells", "candidates")) -> dict:
        """One snapshot: every part's rows past its cut-off; the cut-offs move to it. A cell
        of a scope the loaded pack does not hold yet: the pack loaded afresh and the catch-up
        made once more (a scope new since the last load)."""
        import psycopg
        try:
            return self._catch_up(parts)
        except psycopg.errors.InsufficientPrivilege:
            if self.pack is None:
                raise
            self._tag = None
            return self._catch_up(parts)

    def _catch_up(self, parts: Sequence[str]) -> dict:
        conn = self._connection()
        words = getattr(self.index, "cell_words", None)
        if "cells" in parts and words is not None:
            if self.pack is None:
                raise DeltaError("the cell words follow only with the reader key pack")
            from operating.crypto.comms import PACK_SECONDS   # one definition
            if self._tag is None or self.clock() - self._loaded_at > PACK_SECONDS:
                self._tag = cw.load_pack(conn, self.pack())   # autocommit: the session keeps it
                self._loaded_at = self.clock()
        report: dict[str, Any] = {}
        started = time.perf_counter()
        conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        try:
            cw.name_reader(conn, self._tag)
            snap = conn.execute("SELECT pg_current_snapshot()::text").fetchone()[0]
            if "chunks" in parts and getattr(self.index, "segments", None) is not None:
                report["chunks"] = chunk_delta(conn, self.index, snap)
            if "cells" in parts and words is not None:
                report["cells"] = cells_delta(conn, words)
            cands = getattr(self.index, "candidate_index", None)
            if "candidates" in parts and cands is not None:
                report["candidates"] = candidates_delta(conn, cands)
        finally:
            conn.execute("ROLLBACK")
        report["ms"] = round((time.perf_counter() - started) * 1000, 2)
        return report

    # -- shared, ordered ---------------------------------------------------------------------
    def ensure(self, arrived: Optional[float] = None,
               parts: Sequence[str] = ("chunks", "cells", "candidates")) -> None:
        """Return once a catch-up that started at or after ``arrived`` (now when None) has
        ended; one runs at a time, and the requests that arrive meanwhile share the next.
        A failed one raises its error (the caller answers ``behind``)."""
        arrived = self.clock() if arrived is None else arrived
        with self._cv:
            while True:
                if self._last_start is not None and self._last_start >= arrived \
                        and not self._running:
                    if self._last_error is not None:
                        raise self._last_error
                    return
                if not self._running:
                    self._running = True
                    break
                self._cv.wait()
        start = self.clock()
        error: Optional[BaseException] = None
        try:
            got = self.catch_up(parts)
        except Exception as exc:  # noqa: BLE001 - kept in status, raised to the request
            error = exc
            try:
                if self._conn is not None:
                    self._conn.close()
            finally:
                self._conn = None
        with self._cv:
            self._running = False
            self._last_start = start
            self._last_error = error
            st = self.status
            if error is None:
                st.update(catch_ups=st["catch_ups"] + 1, last_ok_at=time.time(),
                          failing_since=None, reason=None, last=got)
            else:
                st.update(failing_since=st["failing_since"] or time.time(),
                          reason=f"{type(error).__name__}: {str(error)[:200]}")
                LOG.error("sealed search delta failed: %s", st["reason"])
            self._cv.notify_all()
        if error is not None:
            raise error

    def behind(self) -> Optional[dict[str, Any]]:
        """The note a chunk answer carries while the last catch-up failed (None when not)."""
        st = self.status
        if st["failing_since"] is None:
            return None
        return {"since": st["failing_since"], "reason": st["reason"],
                "cutoff": dict(getattr(self.index, "cutoff", None) or {})}

    def start(self) -> threading.Thread:
        def loop() -> None:
            while not self._stop.wait(self.interval):
                try:
                    self.ensure()
                except Exception:  # noqa: BLE001 - said in ensure (log + status)
                    pass
        th = threading.Thread(target=loop, name="sealed-search-delta", daemon=True)
        th.start()
        return th

    def stop(self) -> None:
        self._stop.set()


def trim_sql(oldest_cutoff: dict[str, Any]) -> list[str]:
    """The log rows no served index needs: stamped below the oldest served cut-off's xmin
    (each index reads only rows its snapshot could not see, all at or above its xmin)."""
    snap = _snapshot_of(oldest_cutoff)
    return [f"DELETE FROM {t} WHERE written_xid < pg_snapshot_xmin('{snap}'::pg_snapshot)"
            for t in (write_stamp.GONE, write_stamp.CELLS_LOG)]
