"""Access classes, the build and swap of one view, of the curated business views (split out
of ``business_views`` for size; re-exported there). Constants are read from the parent
module at call time, so a patched ``business_views.SCHEMA`` applies here too.

The canonical classes contract (migration 0041; every builder of a ``biz``-shaped schema
writes it, every reader reads it):

* ``access_classes(id int4, audience_keys text[], rec_marks text[], doc_marks text[],
  blocked bool)``: one row per pattern, unique on all four, ids append-only (a reader's held
  list stays right across rebuilds). A reader holds a class when it is not ``blocked`` and
  the reader holds every audience key, every marking set and (``doc_marks``) every document
  marking token of it. This builder writes ``doc_marks`` ``{UNREADABLE}`` for a row read
  from a document type (``search.document_marks.DOCUMENT_TYPES``) and resolves documents by
  id at read time (``lineage``); ``blocked`` for a row read from a record whose audience key
  is unknown or empty.
* ``col_classes(id int4, marks jsonb, needs jsonb)``: one row per column pattern, unique on
  both, ids append-only, id 0 = nothing marked. ``marks``: ``{column: marking set}`` (the
  cell's own markings); ``needs``: ``{column: {audience_keys, rec_marks, doc_marks,
  blocked}}``: what a reader must also hold to use that column (a value read from a record
  the row is not: the supplier's mailed promise). A reader lacking either does not read the
  column: plx.business withholds a row whose USED column it may not read, a guarded view
  masks the cell.
* ``lineage(view, handle, object_ids, read_ids, col_objects, cites, systems, copies)``:
  ``object_ids`` the row's own records, ``read_ids`` every other record a row value was
  read from, ``col_objects`` ``{column: [ids]}`` the records only that column was read
  from. A reader may not open one of them (a withheld document): the row (column) is out.
* ``class_counts(view, access_class, col_class, rows)``: rows per class pair, written
  with the view's swap (withheld counts without a scan)."""
from __future__ import annotations

import json
import time
import datetime as dt
from collections import Counter
from typing import Any, Iterable, Mapping, Sequence

from operating.pg import lineage_apply
from operating.pg import swap_lock

UNREADABLE = "*search-store-unreadable*"   # operating/pg/door.py's token: documents unresolved
CHUNK = 20000   # rows resolved at a time (bounded memory over the largest view)


def _code() -> Any:
    from operating.pg import business_views_code
    return business_views_code


def _bv() -> Any:
    from operating.pg import business_views
    return business_views


Pattern = tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], bool]


def access_pattern(row: Any) -> Pattern:
    """(audience keys, marking sets, document marks, blocked) of the row as made (before
    its other records are resolved): an empty or unknown key blocks it."""
    keys = tuple(sorted({a for a in row.audience if isinstance(a, str) and a}))
    blocked = any(not (isinstance(a, str) and a) for a in row.audience)
    return keys, tuple(sorted(row.marks | {"[]"})), (), blocked


def _key(pat: Pattern) -> Pattern:
    return tuple(tuple(sorted(set(p))) for p in pat[:3]) + (bool(pat[3]),)  # type: ignore


def excluded_objects(write: Any, ids: Iterable[str]) -> set[str]:
    """Which of ``ids`` are an excluded person's own data (``_bv().EXCLUDED_TABLE``, migration
    0040); no such table: the build stops (fail closed, never built unfiltered)."""
    if write.execute("SELECT to_regclass(%s)", (_bv().EXCLUDED_TABLE,)).fetchone()[0] is None:
        raise RuntimeError(f"{_bv().EXCLUDED_TABLE} is missing (migration 0040): the people "
                           "exclusion cannot be applied, nothing built")
    ids = sorted(set(ids))
    out: set[str] = set()
    for i in range(0, len(ids), 5000):
        out |= {r[0] for r in write.execute(
            f"SELECT DISTINCT object_id FROM {_bv().EXCLUDED_TABLE} WHERE object_id = ANY(%s)",
            (ids[i:i + 5000],))}
    return out


def access_ids(write: Any, patterns: Iterable[Pattern]) -> dict[Pattern, int]:
    """The ``access_classes`` id of each pattern, a new pattern appended under the next id
    (ids never change once given). Inside the caller's transaction, the table locked
    against a concurrent build's allocation."""
    table = f"{_bv().SCHEMA}.access_classes"
    write.execute(f"LOCK TABLE {table} IN SHARE ROW EXCLUSIVE MODE")
    known = {_key((a, m, d, b)): i for i, a, m, d, b in write.execute(
        f"SELECT id, audience_keys, rec_marks, doc_marks, blocked FROM {table}")}
    nxt = max(known.values(), default=0) + 1
    out = {}
    for pat in sorted({_key(p) for p in patterns}):
        if pat not in known:
            if nxt > _bv().CLASS_MAX:
                raise RuntimeError(f"{table}: more than {_bv().CLASS_MAX} access patterns")
            write.execute(f"INSERT INTO {table} (id, audience_keys, rec_marks, doc_marks, "
                          "blocked) VALUES (%s, %s, %s, %s, %s)",
                          (nxt, list(pat[0]), list(pat[1]), list(pat[2]), pat[3]))
            known[pat] = nxt
            nxt += 1
        out[pat] = known[pat]
    return out


def _canon(text: Any) -> str:
    return json.dumps(json.loads(text) if isinstance(text, str) else text, sort_keys=True)


def col_class_ids(write: Any, patterns: Iterable[tuple[str, str]]) -> dict[tuple[str, str], int]:
    """The ``col_classes`` id of each (marks, needs) pattern (canonical JSON), appended as
    ``access_ids`` does; id 0 is nothing marked."""
    table = f"{_bv().SCHEMA}.col_classes"
    write.execute(f"LOCK TABLE {table} IN SHARE ROW EXCLUSIVE MODE")
    known = {(_canon(m), _canon(n)): i for i, m, n in write.execute(
        f"SELECT id, marks::text, needs::text FROM {table}")}
    if ("{}", "{}") not in known:   # id 0, nothing marked (the migration seeds it)
        write.execute(f"INSERT INTO {table} (id, marks, needs) VALUES (0, '{{}}', '{{}}')")
        known[("{}", "{}")] = 0
    nxt = max(known.values(), default=0) + 1
    out = {}
    for pat in sorted(set(patterns)):
        if pat not in known:
            if nxt > _bv().CLASS_MAX:
                raise RuntimeError(f"{table}: more than {_bv().CLASS_MAX} column patterns")
            write.execute(f"INSERT INTO {table} (id, marks, needs) VALUES (%s, %s, %s)",
                          (nxt, pat[0], pat[1]))
            known[pat] = nxt
            nxt += 1
        out[pat] = known[pat]
    return out


def _versions(reader: Any, ids: Sequence[str]) -> dict[str, tuple[Any, dict[str, str]]]:
    """object id -> (audience key, {current version handle: markings}) of ``ids``."""
    out: dict[str, tuple[Any, dict[str, str]]] = {}
    ids = sorted(set(ids))
    for i in range(0, len(ids), 5000):
        for r in reader.conn.execute(
                "SELECT o.object_id, o.audience_key, v.l1_handle, v.markings FROM objects o "
                "LEFT JOIN object_versions v ON v.object_id = o.object_id AND "
                "v.superseded_at IS NULL WHERE o.object_id IN (SELECT value FROM "
                "json_each(:ids))", {"ids": json.dumps(ids[i:i + 5000])}):
            got = out.setdefault(r["object_id"], (r["audience_key"], {}))
            if r["l1_handle"] is not None:
                got[1][r["l1_handle"]] = r["markings"] or "[]"
    return out


def _resolve(reads: Mapping[str, set[str]], held: Mapping[str, tuple[Any, dict[str, str]]],
             doc_types: frozenset[str]) -> tuple[set[Any], set[str], bool, bool]:
    """(audience keys, marking sets, read a document, blocked) of the records ``reads``:
    a handle its version's markings, ``*`` (or a handle no longer current) every current
    version's; an unknown record blocks."""
    keys: set[Any] = set()
    marks: set[str] = set()
    doc = blocked = False
    for oid, handles in reads.items():
        got = held.get(oid)
        if got is None:
            blocked = True
            continue
        keys.add(got[0])
        doc = doc or oid.split(":", 1)[0] in doc_types
        for h in handles:
            if h and h != "*" and h in got[1]:
                marks.add(got[1][h])
            elif h:
                marks |= set(got[1].values()) or {"[]"}
    return keys, marks, doc, blocked


def _resolved_rows(rows: Sequence[Any], v: Any, name: str, reader: Any, write: Any,
                   doc_types: frozenset[str], notes: Counter) -> list[tuple]:
    """Each row's classes with everything it was read from resolved: its other records'
    keys, markings and ids join the row's pattern, a column's own records its column
    needs; a row read from an excluded person's record is the owner's alone (its pattern
    holds ``access_classes.OWNER_KEY``, Never removed), a column
    only read from one is emptied."""
    from operating.pg.access_classes import OWNER_KEY
    ids = {o for r in rows for o in (*r.objects, *r.reads,
                                     *(i for c in r.col_reads.values() for i in c),
                                     *(i for c in r.col_names.values() for i in c))}
    held = _versions(reader, sorted(ids))
    gone = excluded_objects(write, ids)
    out = []
    for row in rows:
        owner_only = bool(gone.intersection(row.objects) or gone.intersection(row.reads))
        if owner_only:
            notes["owner_only_rows"] += 1
        keys, marks, doc, blocked = _resolve(row.reads, held, doc_types)
        aud, rec_marks, _d, blocked0 = access_pattern(row)
        doc = doc or any(o.split(":", 1)[0] in doc_types for o in row.objects)
        all_keys = set(aud) | keys | ({OWNER_KEY} if owner_only else set())
        pattern = (tuple(k for k in all_keys if isinstance(k, str) and k),
                   tuple(set(rec_marks) | marks), (UNREADABLE,) if doc else (),
                   blocked0 or blocked or any(not (isinstance(k, str) and k) for k in keys))
        needs, col_objects = {}, {}
        for col in sorted(set(row.col_reads) | set(row.col_link_marks)):
            reads = row.col_reads.get(col, {})
            if not reads and not row.col_link_marks.get(col):
                continue
            if gone.intersection(reads):
                notes["people_excluded_cells"] += 1
                row.values[col] = None
                row.cites.pop(col, None)
                continue
            ck, cm, cdoc, cblocked = _resolve(reads, held, doc_types)
            needs[col] = {"audience_keys": sorted(k for k in ck if isinstance(k, str) and k),
                          "rec_marks": sorted(cm | row.col_link_marks.get(col, set()) | {"[]"}),
                          "doc_marks": [UNREADABLE] if cdoc else [],
                          "blocked": cblocked or any(not (isinstance(k, str) and k)
                                                     for k in ck)}
            col_objects[col] = sorted(reads)
        for col, named in sorted(row.col_names.items()):
            # a cell naming a record no value was read from: only its exclusion matters
            if gone.intersection(named):
                notes["people_excluded_cells"] += 1
                row.values[col] = None
                row.cites.pop(col, None)
                col_objects.pop(col, None)
                continue
            col_objects[col] = sorted(set(col_objects.get(col, ())) | set(named))
        cols = (json.dumps(row.col_marks, sort_keys=True), json.dumps(needs, sort_keys=True))
        if v.fill is None:   # a curated view's systems: its copies' (never a comms table's)
            row.values.setdefault(_bv().SYSTEMS_COL, ",".join(row.systems) or None)
        out.append(((*[row.values.get(c.name) for c in v.cols], row.handle), _key(pattern),
                    cols, True,
                    (name, row.handle, row.objects, sorted(set(row.reads) - set(row.objects)),
                     json.dumps(col_objects, sort_keys=True),
                     json.dumps(row.cites, sort_keys=True), row.systems, row.copies)))
    return out


def count_copies(out: dict[str, Counter], row: Any) -> None:
    """One built row's ``value_copies`` into the view's plain counts per property: ``rows``
    listing two or more copies' statements of it, ``differ`` those whose copies state more
    than one value (``business_views.row_copies``). Counts only, no value, no class."""
    differ = set(getattr(row, "copies_differ", ()))
    for column in getattr(row, "copies_listed", ()):
        got = out.setdefault(column, Counter())
        got["rows"] += 1
        if column in differ:
            got["differ"] += 1


def build_view(name: str, reader: Any, write: Any, *, as_of: dt.date,
               digest: str | None = None) -> dict[str, Any]:
    """Build ``<schema>.<name>`` and put it in place, its classes, counts and lineage with
    it, in one transaction (``write``: a psycopg connection that may write the schema). A
    failed build leaves the live table as it was and no ``_next`` table behind.

    Three ways in, chosen before any row is made: the served table exists with this shape
    and ``row_hashes`` is there (``changed``): each made row is hashed and only the rows
    whose hash differs from the one kept for their handle, or that are new, are staged and
    applied, the served rows no longer made deleted (``row_hashes``); same shape without
    ``row_hashes``: every row staged and compared whole (``apply_changed``); a new or
    reshaped table: staged whole and swapped in, its hashes kept."""
    from operating.crypto import identity
    from operating.search.document_marks import DOCUMENT_TYPES
    from operating.pg import row_hashes
    bv = _bv()
    S = bv.SCHEMA
    v = bv.VIEWS[name]
    if v.fill is not None:   # a communications table: built and swapped by its own module
        from operating.pg import business_comms
        return business_comms.build_view(v, write, as_of=as_of, digest=digest)
    guarded = bv._guarded_views()
    leaning = bv.dependent_views(write, name)
    if leaning and guarded is None:
        # views over the live table (plx.sql's guarded views) would block the swap's DROP:
        # fail before the build's work, the served table and its views untouched
        raise RuntimeError(
            f"{S}.{name} has views over it ({', '.join(leaning)}): the swap re-creates "
            "them only through operating.pg.sql_views; build into a schema without them")
    started = time.monotonic()
    notes: Counter = Counter()
    nxt, old, lin, hsh = (f"{name}_next", f"{name}_old", f"lineage_{name}_next",
                          f"{name}_next_hash")
    cols = ", ".join(f'"{n}"' for n, _ in bv.columns(v))
    lcols = ", ".join(bv.LINEAGE_COLS)
    rows = 0
    known: Any = None   # the served handles and their kept hashes (``changed`` builds)
    hashed = False      # ``row_hashes`` is there: the made rows' hashes are staged
    from operating.pg import wal_budget
    budget = wal_budget.Budget.for_conn(write, job=f"views:{name}")
    longest = wal_budget.max_wait_seconds()

    def put(chunk: Sequence[Any]) -> None:
        """Resolve a chunk of made rows and append the ones to write to the ``_next``
        tables (its own transaction: what is held in memory is one chunk, never the whole
        view). Each chunk waits for the WAL budget first (``wal_budget``: between
        transactions, so a paused build holds no lock; still paused after
        ``PLX_WAL_MAX_WAIT_S``: the build fails, the served table kept)."""
        nonlocal rows
        made = _resolved_rows(chunk, v, name, reader, write, DOCUMENT_TYPES, notes)
        if not made:
            return
        if identity.state():   # people's identities as vault tokens (off: rows untouched)
            names = [c.name for c in v.cols] + ["handle"]
            vals = identity.tokenise_rows(f"biz.{name}", names, [m[0] for m in made])
            made = [(t, *m[1:]) for t, m in zip(vals, made)]
        budget.wait(max_seconds=longest)
        with write.transaction():
            # ids are append-only: one given for a build that then fails stays unused
            ids = access_ids(write, (m[1] for m in made))
            col_ids = col_class_ids(write, (m[2] for m in made))
            staged = []
            for vals, pat, cm, ai_ok, line in made:
                vals = tuple(vals)
                h = (row_hashes.row_hash(vals, ids[pat], col_ids[cm], ai_ok, tuple(line))
                     if hashed else None)
                if known is not None and known.unchanged(vals[-1], h):
                    continue   # the served row and its lineage are this row: nothing to write
                staged.append(((*vals, ids[pat], col_ids[cm], ai_ok), line, h))
            if staged:
                with write.cursor().copy(f"COPY {S}.{nxt} ({cols}) FROM STDIN") as cp:
                    for row, _l, _h in staged:
                        cp.write_row(row)
                with write.cursor().copy(f"COPY {S}.{lin} ({lcols}) FROM STDIN") as cp:
                    for _r, line, _h in staged:
                        cp.write_row(line)
                if hashed:
                    with write.cursor().copy(
                            f"COPY {S}.{hsh} (handle, row_hash) FROM STDIN") as cp:
                        for row, _l, h in staged:
                            cp.write_row((row[len(v.cols)], h))
        rows += len(made)

    try:
        with write.transaction():
            # staged UNLOGGED: no WAL for the build itself (12-05: whole rebuilds were
            # ~60% of the box's WAL, every byte of it streamed off AWS); only the rows that
            # differ reach the served tables, which stay logged for the standbys
            write.execute(f"DROP TABLE IF EXISTS {S}.{nxt}")
            write.execute(bv._ddl(v, nxt, unlogged=True))
            write.execute(f"DROP TABLE IF EXISTS {S}.{lin}")
            write.execute(f"CREATE UNLOGGED TABLE {S}.{lin} (LIKE {S}.lineage)")
            write.execute(f"DROP TABLE IF EXISTS {S}.{hsh}")
            hashed = row_hashes.present(write, S)
            if hashed:
                write.execute(f"CREATE UNLOGGED TABLE {S}.{hsh} (handle text NOT NULL, "
                              "row_hash bytea)")
            if hashed and same_shape(write, S, name, nxt):
                known = row_hashes.Known.read(write, S, name)
        chunk: list[Any] = []
        copies: dict[str, Counter] = {}
        for row in v.build(reader, as_of):
            count_copies(copies, row)
            chunk.append(row)
            if len(chunk) >= CHUNK:
                put(chunk)
                chunk = []
        put(chunk)
        chunk = []
        with write.transaction():
            if known is not None:   # the staged rows only: no other index is read
                write.execute(f"CREATE UNIQUE INDEX ON {S}.{nxt} (handle)")
            else:
                _indexes(write, v, nxt)
        seconds = round(time.monotonic() - started, 2)
        with write.transaction():
            # everything heavy first: none of it locks a table a reader has open
            decided, staged_gone = _decide_staged(write, S, name, nxt, lin, guarded)
            revoked = False
            if guarded is not None:
                from operating.pg import door
                if door.present(write, S):
                    door.ensure(write, S)
                    revoked = (bool(staged_gone)
                               or door.classes_changed(write, S, name, f"{S}.{nxt}"))
            if known is not None:
                if not same_shape(write, S, name, nxt):
                    raise RuntimeError(f"{S}.{name} changed shape while it built: rebuilt "
                                       "next run")
                moved = known.moved(write, S, name)
                if moved:
                    # their kept hash said "unchanged" and they were not staged; another
                    # writer changed them since: fail (old table kept, rebuilt next run)
                    raise RuntimeError(
                        f"{len(moved)} served rows of {S}.{name} changed while it built "
                        f"(first {moved[0]!r}): not applied, rebuilt next run")
                row_hashes.handles_table(write, "_bv_gone", known.gone())
                touched = (f"SELECT handle FROM {S}.{nxt} UNION ALL "
                           "SELECT handle FROM pg_temp._bv_gone")
                changed = apply_staged(write, S, name, nxt, cols, "pg_temp._bv_gone")
                lineage_apply.apply(write, S, name, f"{S}.{lin}", only=touched)
                kept = _kept_hashes(write, S, name, hsh, staged_gone, only=touched)
                table = name
            else:
                table = nxt
            from operating.pg import door as _door
            _door.recount(write, S, name, table)
            rows = int(write.execute(f"SELECT coalesce(sum(rows), 0) FROM {S}.class_counts "
                                     "WHERE view = %s", (name,)).fetchone()[0])
            if known is None:
                # only the rows that differ move (lineage_apply): a whole DELETE + INSERT
                # left the view's old lineage dead and wrote both copies to WAL every build
                lineage_apply.apply(write, S, name, f"{S}.{lin}")
            write.execute(f"DROP TABLE {S}.{lin}")
            # the notes are this build's; when its rows last changed (``CHANGED_AT_NOTE``)
            # stays the last change's until the build's caller says this one changed them
            # (``build``): a build that changed no row is no change to its readers (the
            # views built on it, the API's pages), where its build time used to stand for one
            write.execute(
                f"INSERT INTO {S}.state AS st (view, built_at, digest, rows, seconds, notes) "
                "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (view) DO UPDATE SET "
                "built_at = excluded.built_at, digest = excluded.digest, rows = excluded.rows, "
                "seconds = excluded.seconds, notes = excluded.notes || CASE WHEN "
                f"st.notes ? '{CHANGED_AT_NOTE}' THEN jsonb_build_object("
                f"'{CHANGED_AT_NOTE}', st.notes -> '{CHANGED_AT_NOTE}') "
                "ELSE '{}'::jsonb END",
                (name, dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), digest,
                 rows, seconds, json.dumps({"as_of": as_of.isoformat(),
                                                 "code": _code().fingerprint(v),
                                                 "owner_only_rows":
                                                     notes["owner_only_rows"],
                                                 "people_excluded_cells":
                                                     notes["people_excluded_cells"],
                                                 "copies": {c: dict(n) for c, n in
                                                            sorted(copies.items())}})))

            if known is not None or same_shape(write, S, name, nxt):
                # the served table stays; only its changed rows move, in this transaction
                # (a reader sees the old rows or the new ones, and never waits on a lock)
                if known is None:
                    changed = apply_changed(write, S, name, nxt, cols)
                    if hashed:
                        kept = _kept_hashes(write, S, name, hsh, staged_gone)
                applied = ("staged rows (row hashes)" if known is not None
                           else "changed rows")
                if guarded is not None:
                    # as the swap's ``create`` without its drop: the views are kept (they
                    # read the same table), the door follows the exclusion set when it moved
                    # after the staged decision, and every reader's door is decided again
                    # when a row changed (as after a swap)
                    from operating.pg import door
                    made = guarded.make(write, v, S, follow=not _still_decided(write, decided))
                    if made is not None and door.present(write, S):
                        if revoked:
                            door.bump_revoked(write, S)
                        if any(changed.values()):
                            door._bump(write, S)
                said = {"applied": applied, **changed, **row_hashes.counts(known)}
                if hashed:
                    said["row_hashes_kept"] = kept
                write.execute(f"UPDATE {S}.state SET notes = notes || %s::jsonb WHERE view = %s",
                              (json.dumps(said), name))
                write.execute(f"DROP TABLE {S}.{nxt}")
                if hashed:
                    write.execute(f"DROP TABLE {S}.{hsh}")
                return {"view": name, "rows": rows, "seconds": seconds, **changed,
                        **row_hashes.counts(known)}
            # a new or reshaped table (or a first build): swapped in whole, logged first
            write.execute(f"ALTER TABLE {S}.{nxt} SET LOGGED")
            if hashed:
                # kept against the staged table's tuples, which the rename keeps (before the
                # swap: nothing heavy runs while its locks are held)
                kept = _kept_hashes(write, S, name, hsh, staged_gone, table=nxt)
                write.execute(f"UPDATE {S}.state SET notes = notes || %s::jsonb WHERE view = %s",
                              (json.dumps({"row_hashes_kept": kept}), name))
                write.execute(f"DROP TABLE {S}.{hsh}")

            def swap() -> None:
                follow = not _still_decided(write, decided)
                if guarded is not None:   # plx.sql's guarded view reads the live table
                    guarded.drop(write, name, S)
                write.execute(f"DROP TABLE IF EXISTS {S}.{old}")
                write.execute(f"ALTER TABLE IF EXISTS {S}.{name} RENAME TO {old}")
                write.execute(f"ALTER TABLE {S}.{nxt} RENAME TO {name}")
                write.execute(f"DROP TABLE IF EXISTS {S}.{old}")
                if guarded is not None:
                    guarded.create(write, v, S, **({} if follow else {"follow": False}))
                    if revoked:
                        door.bump_revoked(write, S)
                write.execute("DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = "
                              "'plx_api') THEN EXECUTE 'GRANT SELECT ON " + S + "." + name +
                              " TO plx_api'; END IF; END $$")
            swap_lock.swap_in(write, swap)
    except BaseException:
        _drop_leftovers(write, S, (nxt, lin, hsh))
        raise
    return {"view": name, "rows": rows, "seconds": seconds}


def _kept_hashes(write: Any, schema: str, name: str, hsh: str, staged_gone: int, *,
                 table: str | None = None, only: str | None = None) -> int:
    """The staged rows' hashes kept (``row_hashes.record``; ``only``: of those handles,
    else the view's whole set replaced). When the staged exclusion changed a staged row
    (``staged_gone``) the row written is not the one hashed: those handles' hashes are
    dropped instead (staged and compared again next build). How many were kept."""
    from operating.pg import row_hashes
    if staged_gone:
        row_hashes.forget(write, schema, name, only=only)
        return 0
    return row_hashes.record(write, schema, name, f"{schema}.{hsh}", table=table, only=only)


def same_shape(write: Any, schema: str, name: str, nxt: str) -> bool:
    """Whether the served ``<schema>.<name>`` exists, is logged and has exactly the staged
    table's columns (names, types, order): then only the changed rows are applied to it;
    else (a first build, a column change) the staged table is swapped in whole."""
    def shape(table: str) -> Any:
        return write.execute(
            "SELECT c.relpersistence, array_agg(a.attname || ' ' || format_type(a.atttypid, "
            "a.atttypmod) ORDER BY a.attnum) FROM pg_class c JOIN pg_namespace n ON n.oid = "
            "c.relnamespace JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT "
            "a.attisdropped WHERE n.nspname = %s AND c.relname = %s GROUP BY 1",
            (schema, table)).fetchone()
    live, staged = shape(name), shape(nxt)
    return live is not None and staged is not None and live[0] == "p" and live[1] == staged[1]


def apply_changed(write: Any, schema: str, name: str, nxt: str, cols: str) -> dict[str, int]:
    """Make the served table hold exactly the staged rows, touching only rows that differ
    (by ``handle``, the whole row compared as text): a row gone or changed is deleted, a row
    new or changed is inserted. Unchanged rows write nothing to WAL. Returns the counts."""
    gone = write.execute(
        f"DELETE FROM {schema}.{name} l WHERE NOT EXISTS (SELECT 1 FROM {schema}.{nxt} n "
        "WHERE n.handle = l.handle AND n::text = l::text)").rowcount
    added = write.execute(
        f"INSERT INTO {schema}.{name} ({cols}) SELECT {cols} FROM {schema}.{nxt} n "
        f"WHERE NOT EXISTS (SELECT 1 FROM {schema}.{name} l WHERE l.handle = n.handle)").rowcount
    return {"rows_deleted": gone, "rows_inserted": added}


def apply_staged(write: Any, schema: str, name: str, nxt: str, cols: str, gone: str
                 ) -> dict[str, int]:
    """``apply_changed`` for a build that staged only the rows it found changed or new
    (``row_hashes``): the served rows of the handles ``gone`` (a table of handles no build
    makes any more) are deleted, a served row a staged row differs from (the whole row
    compared as text) is deleted, and each staged row whose handle is then free is
    inserted. Rows outside the staged and gone handles are not read."""
    removed = write.execute(f"DELETE FROM {schema}.{name} l WHERE l.handle IN "
                            f"(SELECT handle FROM {gone})").rowcount
    removed += write.execute(
        f"DELETE FROM {schema}.{name} l USING {schema}.{nxt} n WHERE n.handle = l.handle "
        "AND n::text <> l::text").rowcount
    added = write.execute(
        f"INSERT INTO {schema}.{name} ({cols}) SELECT {cols} FROM {schema}.{nxt} n "
        f"WHERE NOT EXISTS (SELECT 1 FROM {schema}.{name} l WHERE l.handle = n.handle)").rowcount
    return {"rows_deleted": removed, "rows_inserted": added}


def _decide_staged(write: Any, schema: str, name: str, nxt: str, lin: str,
                   guarded: Any) -> tuple[str | None, int]:
    """Decide the staged table's rows against the people exclusion now, before the swap
    takes its locks (``door.exclude(staged=)``: the lineage scan it costs no longer runs
    while readers are locked out). Returns (the exclusion stamp it decided against, rows
    or cells excluded), or (None, 0) where the swap's own ``door.follow`` must decide it
    (no door, an old-shape table, a schema whose stamp was never recorded: that one
    decides the whole schema)."""
    if guarded is None:
        return None, 0
    from operating.pg import door
    try:
        stamp = door.exclusion_stamp(write)
    except LookupError:
        return None, 0
    if write.execute("SELECT to_regclass(%s)", (f"{schema}.{door.STATE}",)).fetchone()[0] is None:
        return None, 0   # a schema with no door yet: the swap's follow makes it and decides it
    if (write.execute(f"SELECT excluded_at FROM {schema}.{door.STATE}").fetchone() or
            (None,))[0] is None or not door.is_v2(write, schema, nxt):
        return None, 0
    gone = door.exclude(write, schema, only=name, record=False,
                        staged=(f"{schema}.{nxt}", f"{schema}.{lin}"))
    return stamp, gone


def _still_decided(write: Any, stamp: str | None) -> bool:
    """Whether the set is still the one the staged table was decided against. Asked with
    the swap's locks held: a set that grows after this waits for the swap's commit, then
    decides the table's rows itself; one that grew before this is a slow path (the swap's
    own ``door.follow``)."""
    if stamp is None:
        return False
    from operating.pg import door
    try:
        return door.exclusion_stamp(write) == stamp
    except LookupError:
        return False


def sweep_leftovers(write: Any) -> list[str]:
    """Drop every ``_next`` table a stopped build left in the schema (a build killed
    between its chunk commits and its swap: the time limit's SIGKILL, a lost connection),
    a communications build's stage (``<view>_next_stage``, ``_next_stage_text``: its
    readers commit them) and a build's staged row hashes (``<view>_next_hash``). Only under the one-build lock (``REFRESH_LOCK``): no other build
    owns them."""
    S = _bv().SCHEMA
    got = [r[0] for r in write.execute(
        "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = %s AND c.relkind = 'r' AND c.relname ~ "
        "'_next(_stage(_text)?|_hash)?$' ORDER BY 1", (S,))]
    for t in got:
        write.execute(f'DROP TABLE IF EXISTS {S}."{t}"')
    return got


def _drop_leftovers(write: Any, schema: str, tables: Sequence[str]) -> None:
    """A failed build's ``_next`` tables (committed by its first transaction) go."""
    try:
        with write.transaction():
            for t in tables:
                write.execute(f"DROP TABLE IF EXISTS {schema}.{t}")
    except Exception:  # noqa: BLE001 - the original failure is what is reported
        pass


def _indexes(write: Any, v: Any, table: str) -> None:
    write.execute(f"CREATE UNIQUE INDEX ON {_bv().SCHEMA}.{table} (handle)")
    write.execute(f"CREATE INDEX ON {_bv().SCHEMA}.{table} (access_class)")
    trgm = write.execute("SELECT 1 FROM pg_opclass WHERE opcname = 'gin_trgm_ops'"
                         ).fetchone() is not None
    for c in v.cols:
        if c.name.endswith("_handle") or c.name in _bv().STATUS_COLS or (
                c.kind == "date" and c.name != "as_of"):
            write.execute(f'CREATE INDEX ON {_bv().SCHEMA}.{table} ("{c.name}")')
        elif c.name in _bv().NAME_COLS and c.kind == "text" and trgm:
            write.execute(f'CREATE INDEX ON {_bv().SCHEMA}.{table} USING gin ("{c.name}" '
                          "gin_trgm_ops)")
        if c.name in _bv().NUMBER_COLS and c.kind == "text":
            write.execute(f'CREATE INDEX ON {_bv().SCHEMA}.{table} ("{c.name}" text_pattern_ops)')


FEED = "ontology.change_feed"
FEED_LINKS = "ontology.change_feed_links"
# a view's state note: the link types its last build read (``business_views_reads``), "*"
# for every one; a view without it is judged as reading every link type
READ_LINKS_NOTE = "read_links"
# the other business views a view's last build read (``business_views_reads``: any of its
# statements naming one) and when that build began: it is stale once one of them changed
# after that (``CHANGED_AT_NOTE``), whatever the feed says (a view of views, e.g. the
# certificates' mail parties read from ``emails``)
READ_VIEWS_NOTE, READ_AT_NOTE = "read_views", "read_at"
# of those, the ones its build read only through probes (``business_views_reads``: each
# statement naming one kept with the digest of the rows it gave): a change of one of them
# after the build began moves the view only when a probe now gives other rows
READ_PROBED_NOTE = "read_probed"
# the keys of those probes (``business_views_reads.keys_digest``): the rows held must be them
PROBE_KEYS_NOTE = "probe_keys"
# every link type the schema held when a view's read set was measured: a link type outside
# it (added to the schema since, e.g. a new identity link type) is read as one it read
READ_LINKS_UNIVERSE_NOTE = "link_types_known"
# when a build or an in-place update last changed a view's rows (a swap counts)
CHANGED_AT_NOTE = "changed_at"


def changed(got: Any) -> bool:
    """Whether a build's (``build_view``) or an in-place update's report changed rows: a
    count of written, deleted or re-read rows above zero, or no counts (a table swapped in
    whole)."""
    if not isinstance(got, dict) or got.get("paused"):
        return False
    counts = [got.get(k) for k in ("rows_inserted", "rows_deleted", "rows_updated",
                                   "dropped", "read") if k in got]
    return not counts or any(int(c or 0) > 0 for c in counts)


def feed_head(conn: Any) -> int | None:
    """The change feed's newest seq (migration 0026; None without it): what a view built
    now has seen."""
    if conn.execute("SELECT to_regclass(%s)", (FEED,)).fetchone()[0] is None:
        return None
    pruned, head = conn.execute(
        "SELECT coalesce((SELECT position FROM ontology.change_cursors WHERE consumer = "
        f"'_pruned'), 0), coalesce((SELECT max(seq) FROM {FEED}), 0)").fetchone()
    return max(int(pruned), int(head))


def build_many(dsn: str, names: Sequence[str] | None = None, *, schema: Any = None,
               as_of: dt.date | None = None, digest: str | None = None,
               link_folder: str | None = None, seen: int | None = None
               ) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Build ``names`` in order on one shared ``Reader`` (so co-located views share
    ``Reader._memo`` and its link rows, and evict what no later view needs), isolating
    per-view errors: returns ``(built, failed)`` where ``failed`` maps each failed view to
    ``"<Type>: <message>"`` (its old table kept). One view's failure never drops the
    views after it; if a failure breaks the read or write connection, fresh connections
    are opened for the remaining views.

    ``link_folder``: the refresh's shared link rows (``link_share``), read by any of its
    processes; then ``seen`` (the change feed's head the refresh took before the folder
    was made, before any read of the run) is every view's feed mark: a link row this
    process takes may have been read before it started."""
    import psycopg
    from operating.pg.build_pause import BuildPaused
    from operating.pg.sqlite_compat import PgCompatConnection
    bv = _bv()
    if schema is None:
        from ontology.schema import load_schema
        schema = load_schema()
    unknown = sorted(set(names or ()) - set(bv.VIEWS))
    if unknown:
        raise ValueError(f"unknown views: {', '.join(unknown)}")
    todo = list(names) if names is not None else list(bv.VIEWS)
    if not todo:
        return [], {}

    from operating.pg import link_share
    if link_folder is not None and seen is None:
        raise ValueError("a shared link folder needs the refresh's feed mark (seen)")

    def open_read() -> tuple[Any, Any]:
        c = PgCompatConnection(dsn, statement_timeout_ms=bv.BUILD_STATEMENT_MS)
        rd = bv.Reader(c, schema)
        rd.share = link_share.open_share(link_folder)
        return c, rd

    def open_write() -> Any:
        w = psycopg.connect(dsn, autocommit=True)
        w.execute(f"SET statement_timeout = {bv.BUILD_STATEMENT_MS}")
        return w

    conn, reader = open_read()
    write = open_write()
    try:
        if digest is None:
            digest = bv.stamp(conn)
        if bv.SCHEMA != bv.SERVED_SCHEMA:
            bv.ensure_scratch_schema(write)
        if write.execute(f"SELECT to_regclass('{bv.SCHEMA}.state')").fetchone()[0] is None:
            raise RuntimeError("schema biz is missing: apply migration "
                               "0041_business_views first (python3 -m operating.pg.migrate)")
        out: list[dict[str, Any]] = []
        failed: dict[str, str] = {}
        given = seen
        if given is None:
            seen = feed_head(write)   # before the reads: a change during the build rebuilds
        # the link types each later view's last build read (``READ_LINKS_NOTE``): the
        # Reader keeps only those between views (None: one unknown, it keeps them all)
        later_links = _later_links(write, todo)
        seen_po_events = _po_events_newest(write) if (PO_EVENTS_VIEWS & set(todo)) else None
        when = as_of or bv.today()
        from operating.pg import business_views_parallel as parallel
        from operating.pg import business_views_reads as reads
        reads.hook()   # every statement of this process seen while a view builds
        for i, n in enumerate(todo):
            parallel.reset_peak()   # this view's own peak (memos it shares included)
            try:   # one view failing (old table kept) never stops the views after it
                began = dt.datetime.now(dt.timezone.utc).isoformat()
                with reads.measure() as read:
                    out.append(bv.build_view(n, reader, write, as_of=when, digest=digest))
                # the link types its build read (``moved_since``: a link change of no
                # other type leaves its rows as they are)
                stamp_note: dict[str, Any] = {"feed": seen,
                                              parallel.PEAK_NOTE: parallel.peak_mb(),
                                              READ_LINKS_NOTE: read.note(),
                                              READ_VIEWS_NOTE: read.views(bv.VIEWS, n),
                                              READ_AT_NOTE: began,
                                              READ_LINKS_UNIVERSE_NOTE: sorted(
                                                  getattr(schema, "link_types", {}) or {})}
                if changed(out[-1]):
                    stamp_note[CHANGED_AT_NOTE] = dt.datetime.now(dt.timezone.utc).isoformat()
                # where its Rel* records' cells came from: "raw", else why they were read
                # from value_cells (``raw_cells``)
                rel = {t: reader.raw.said(t) for t in bv.VIEWS[n].reads
                       if t in reader.raw.why}
                if rel:
                    stamp_note["rel_reads"] = rel
                if n in PO_EVENTS_VIEWS and seen_po_events is not None:
                    stamp_note["po_events"] = seen_po_events.isoformat()
                with write.transaction():   # the notes never name probes not kept
                    stamp_note[READ_PROBED_NOTE], stamp_note[PROBE_KEYS_NOTE] = reads.keep(
                        write, bv.SCHEMA, n, read, bv.VIEWS)
                    write.execute(f"UPDATE {bv.SCHEMA}.state SET notes = notes || %s::jsonb "
                                  "WHERE view = %s", (json.dumps(stamp_note), n))
            except Exception as exc:  # noqa: BLE001 - reported per view to the caller
                if isinstance(exc, BuildPaused):
                    out.append({"view": n, "paused": str(exc)[:200]})
                else:
                    failed[n] = f"{type(exc).__name__}: {str(exc)[:800]}"
                if i + 1 < len(todo):
                    if getattr(write, "closed", False):
                        write = open_write()
                    if getattr(getattr(conn, "_conn", None), "closed", False):
                        try:
                            conn.close()
                        except Exception:  # noqa: BLE001
                            pass
                        conn, reader = open_read()
                        if given is None:   # a fresh reader reads everything again
                            seen = feed_head(write)
                        if PO_EVENTS_VIEWS & set(todo[i + 1:]):
                            seen_po_events = _po_events_newest(write)
            # what no later view shares is let go (bounded memory over a whole build)
            later = {k for m in todo[i + 1:] for k in bv.VIEWS[m].memos}
            for key in [k for k in reader._memo if k not in later]:
                del reader._memo[key]
            # shared: let go of every link type (a later view loads it from the folder)
            reader.keep_links(set() if reader.share is not None else later_links[i])
        return out, failed
    finally:
        try:
            write.close()
        finally:
            conn.close()


def _later_links(write: Any, todo: Sequence[str]) -> list[Any]:
    """For each position of ``todo``: the link types the views after it read at their last
    build (``READ_LINKS_NOTE``), or None when one of them is not known (never measured,
    or ``*``: every type)."""
    bv = _bv()
    notes = {v: n for v, n in write.execute(
        f"SELECT view, notes->'{READ_LINKS_NOTE}' FROM {bv.SCHEMA}.state "
        "WHERE view = ANY(%s)", (list(todo),))}
    out: list[Any] = []
    for i in range(len(todo)):
        need: Any = set()
        for m in todo[i + 1:]:
            got = notes.get(m)
            if not isinstance(got, list) or not all(isinstance(t, str) for t in got):
                need = None
                break
            need |= set(got)
        out.append(need)
    return out


def moved_since(conn: Any, seq: Any, types: Sequence[str], *, links: bool = True,
                read_links: Any = None, known: Any = None) -> bool:
    """Whether a record of ``types`` (or of no known type, or a migration's scope) changed
    after feed seq ``seq``; True when that cannot be told (no feed, no seq, rows past it
    pruned): the view is rebuilt. ``links=False`` (a view that reads no links, e.g.
    ``staff``) ignores ``kind = 'l'`` rows for ``types``.

    ``read_links``: the link types the view's last build read (``READ_LINKS_NOTE``; None or
    ``"*"``: every one). With them an ``l`` row (only a link at the record changed) moves
    the view only when a link type the feed names behind it (``FEED_LINKS``, migration
    0137) is one it read, or when the feed names none (a writer that knew no types, a row
    before the table): its rows are made from those links' rows alone, so no other link's
    change can move them. Every other row moves it as before. ``known``: every link type the
    schema held when the read set was measured; a link type outside it moves the view (a
    type added since may be one it reads now); without it the read set is not used."""
    if not isinstance(seq, int) or isinstance(seq, bool) or feed_head(conn) is None:
        return True
    pruned = conn.execute("SELECT coalesce((SELECT position FROM ontology.change_cursors "
                          "WHERE consumer = '_pruned'), 0)").fetchone()[0]
    if seq < int(pruned):
        return True
    typed = (links and isinstance(read_links, (list, tuple))
             and all(isinstance(t, str) for t in read_links)
             and isinstance(known, (list, tuple)) and bool(known)
             and conn.execute(f"SELECT to_regclass('{FEED_LINKS}') IS NOT NULL"
                              ).fetchone()[0])
    if not typed:
        match = ("object_type = ANY(%s)" if links
                 else "(object_type = ANY(%s) AND kind <> 'l')")
        return conn.execute(
            f"SELECT EXISTS (SELECT 1 FROM {FEED} WHERE seq > %s AND ({match} OR "
            "object_type IS NULL OR kind = 'm'))", (seq, sorted(set(types)))).fetchone()[0]
    # an ``l`` row of a read type (or of no known type): only through the links it names
    return conn.execute(
        f"SELECT EXISTS (SELECT 1 FROM {FEED} f WHERE f.seq > %s AND (f.kind = 'm' OR "
        "(f.kind <> 'l' AND (f.object_type = ANY(%s) OR f.object_type IS NULL)) OR "
        "(f.kind = 'l' AND (f.object_type = ANY(%s) OR f.object_type IS NULL) AND ("
        f"NOT EXISTS (SELECT 1 FROM {FEED_LINKS} k WHERE k.cycle_id = f.cycle_id AND "
        "k.object_id = f.object_id) OR "
        f"EXISTS (SELECT 1 FROM {FEED_LINKS} k WHERE k.cycle_id = f.cycle_id AND "
        "k.object_id = f.object_id AND (k.link_type = ANY(%s) OR NOT "
        "k.link_type = ANY(%s)))))))",
        (seq, sorted(set(types)), sorted(set(types)), sorted(set(read_links)),
         sorted(set(known)))
    ).fetchone()[0]


def inputs_moved(notes: Mapping[str, Any], changed_at: Mapping[str, Any],
                 same: Any = None) -> bool:
    """Whether a view its last build read (``READ_VIEWS_NOTE``) changed after that build
    began (``READ_AT_NOTE``); a view whose change time is unknown counts as changed. A view
    built before these notes: False here (its feed rule stands, as before).

    ``same(views)``: whether the probes of those changed views give the rows the build read
    (``business_views_reads.probes_same``); asked only when every changed view was read
    through probes alone (``READ_PROBED_NOTE``), else the change time decides."""
    began = _parse_ts(notes.get(READ_AT_NOTE))
    read = notes.get(READ_VIEWS_NOTE)
    if began is None or not isinstance(read, list):
        return False
    moved = [v for v in read if changed_at.get(v) is None or changed_at[v] > began]
    if not moved:
        return False
    probed = notes.get(READ_PROBED_NOTE)
    if same is None or not isinstance(probed, list) or not set(moved) <= set(probed):
        return True
    return not same(moved)


PO_EVENTS_VIEWS = frozenset({"purchase_orders", "purchase_order_lines"})


def _parse_ts(raw: Any) -> dt.datetime | None:
    if isinstance(raw, dt.datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=dt.timezone.utc)
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = dt.datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def _po_events_newest(conn: Any) -> dt.datetime | None:
    """Newest ``assist.po_events`` row carrying a PO delivery/ETA event (``status = 'ok'``
    and non-empty ``events``), or None when ``assist.po_events`` is not on this server."""
    if conn.execute("SELECT to_regclass('assist.po_events')").fetchone()[0] is None:
        return None
    row = conn.execute(
        "SELECT max(read_at) FROM assist.po_events "
        "WHERE status = 'ok' AND events <> '[]'::jsonb"
    ).fetchone()
    return _parse_ts(row[0]) if row and row[0] is not None else None


def stale_views(meta: Any, views: Mapping[str, Any], now: str, when: dt.date,
                force: bool = False, said: dict[str, Any] | None = None) -> list[str]:
    """The views to rebuild: missing, built on another day (aging and lateness are by
    day), or (with the change feed) a record of a type the view reads changed since its
    build; without the feed, any view whose store stamp moved. ``purchase_orders`` and
    ``purchase_order_lines`` also rebuild whenever ``assist.po_events`` records a newer
    ``ok`` delivery/ETA event than the view's build.
    Order: missing views first, then those of another day, then those whose inputs moved
    (a communications table after the business views of its rank, whose rows it names), so
    a run stopped part way (its time limit) never spends the next run rebuilding the views
    it finished while a missing one waits. A view whose own code changed since its build
    (``business_views_code``) is rebuilt with the moved ones.

    ``said``: filled with each view whose read views changed but whose probes give the same
    rows (``inputs_same``: kept) or other rows (``inputs_moved``: rebuilt), with why."""
    built = {r[0]: (r[1], r[2], r[3]) for r in meta.execute(
        f"SELECT view, digest, notes, built_at FROM {_bv().SCHEMA}.state")}
    changed_at = {}   # when each view's rows last changed (its build time before that note)
    for view, (_d, notes, built_at) in built.items():
        notes = notes if isinstance(notes, dict) else json.loads(notes or "{}")
        changed_at[view] = _parse_ts(notes.get(CHANGED_AT_NOTE)) or _parse_ts(built_at)
    feed = feed_head(meta) is not None
    code = set(_code().code_changed(meta, _bv().SCHEMA, views))
    po_ev_at = _po_events_newest(meta) if (PO_EVENTS_VIEWS & set(views)) else None
    from operating.pg import business_views_reads as reads
    said = {} if said is None else said

    def probed_same(name: str, notes: Mapping[str, Any]) -> Any:
        def same(moved: list[str]) -> bool:
            try:
                ok, why = reads.probes_same(meta, _bv().SCHEMA, name, moved,
                                            notes.get(PROBE_KEYS_NOTE),
                                            _bv().BUILD_STATEMENT_MS)
            except Exception as exc:  # noqa: BLE001 - not judged: rebuilt, said
                ok, why = False, f"probe check failed: {type(exc).__name__}: {exc}"[:300]
            said.setdefault("inputs_same" if ok else "inputs_moved", {})[name] = {
                "views": moved, "why": why}
            return ok
        return same
    out = []
    for at, (name, v) in enumerate(views.items()):
        comms = getattr(v, "fill", None) is not None
        if force or name not in built:
            out.append((0, comms, at, name))
            continue
        digest, notes, built_at = built[name]
        notes = notes if isinstance(notes, dict) else json.loads(notes or "{}")
        if notes.get("as_of") != when.isoformat():
            out.append((1, comms, at, name))
        elif name in code:   # the view's own code changed since its build
            out.append((2, comms, at, name))
        elif name in PO_EVENTS_VIEWS and po_ev_at is not None and (
            (seen_ev := _parse_ts(notes.get("po_events")) or _parse_ts(built_at)) is None
            or po_ev_at > seen_ev
        ):
            out.append((2, comms, at, name))
        elif not comms and notes.get(READ_AT_NOTE) is None:
            # built before its reads were measured (the views it reads, the link types):
            # rebuilt once so they are, never judged current without them
            out.append((2, comms, at, name))
        elif not comms and inputs_moved(notes, changed_at, probed_same(name, notes)):
            # a view it read changed after its build began (a communications table moves in
            # place by its own marks, which name no other view: not this rule; said in
            # ``business_comms``' gap, never half applied)
            out.append((2, comms, at, name))
        elif digest != now and (not feed or feed_moved(meta, v, notes)):
            out.append((2, comms, at, name))
    return [name for *_k, name in sorted(out)]


def feed_moved(meta: Any, v: Any, notes: Mapping[str, Any]) -> bool:
    """Whether a record ``v`` reads changed in the change feed after the feed mark its build
    recorded (``notes``: its ``state`` notes): the one feed test of ``stale_views`` and of a
    refresh's link settle (``business_views_skew``)."""
    return moved_since(meta, notes.get("feed"), v.reads, links=getattr(v, "reads_links", True),
                       read_links=notes.get(READ_LINKS_NOTE),
                       known=notes.get(READ_LINKS_UNIVERSE_NOTE))
