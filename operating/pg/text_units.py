"""A ``unit`` column on the text tables, so row-level security can read them by the row's own
value (``rls.unit_rule``) instead of a join to the message or object per matched row (review
M6; so those tables stayed out of RLS).

A unit is an id of ``biz.comms_units`` (audience key, marks): the same table, the same ids and
the same held-units rule (``rls.units_held_sql``) as the comms tables. A text field's unit is
(its object's audience key, ``ARRAY[its markings]``): held exactly when the object's audience
key and the field's marking set are the reader's, the join rule ``rls.text_fields_rule`` read
on the row. A chunk and its words carry their field's unit; a ``biz.comm_text`` row its
message's (``comm_text_rule``'s parent). No audience (NULL or ''): NULL, which no rule admits
(the join rule admitted none either).

Kept current by triggers, whatever writes the rows (the delta's copy and diff, a migration's
copy, ``text_remark``'s marking change, an object whose audience key changes, the comms text
refresh): ``triggers_sql``. A whole rebuild (``rebuild``) fills the column set-based, in
parallel ranges of the primary key, into a new table beside the served one, then swaps it in
under the delta's lock (``ontology_delta``'s advisory lock; ``comm_text``'s for the sidecar)
held for the whole step, so no write lands in the old table after its rows were read.

    python3 -m operating.pg.text_units status
    python3 -m operating.pg.text_units rebuild --table ontology.text_fields [--workers 8]
        [--tablespace NAME] [--keep-old]
    python3 -m operating.pg.text_units finish --table ...   (drop the kept old table)
    python3 -m operating.pg.text_units rollback --table ... (no unit column again, no row lost)

Nothing here runs at deploy (no migration): the train runbook (docs/data-protection-train.md)
runs it, on a copy first. Exit 1 on any failure; a failed rebuild drops its new table and the
served one is untouched.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import sys
import time
from typing import Any, Callable, Sequence

UNIT = "unit"
BIZ = "biz"
FIELDS, CHUNKS, WORDS = "ontology.text_fields", "ontology.text_chunks", "ontology.chunk_words"
COMM_TEXT = f"{BIZ}.comm_text"
# rebuild order: a chunk's unit is read from the rebuilt fields, a word row's from the chunks
TABLES = (FIELDS, CHUNKS, WORDS, COMM_TEXT)
# each table: (its primary key column for ranges, the row's unit over alias t)
_PK = {FIELDS: "field_id", CHUNKS: "chunk_id", WORDS: "chunk_id", COMM_TEXT: None}
NEW, OLD = "_units_new", "_units_old"
DELTA_LOCK = "hashtext('ontology_delta')"      # ontology_delta / ontology_migrate / text_remark
COMM_TEXT_LOCK = "hashtext('comm_text')"       # comm_text's writers (``comm_text.hold``)
RANGE_ROWS = 2_000_000


class TextUnitsError(RuntimeError):
    pass


def _q(name: str) -> str:
    return ".".join(f'"{p}"' for p in name.split("."))


# --------------------------------------------------------------------------- definitions

def field_unit_sql(obj: str = "o", field: str = "f") -> str:
    """The unit of the text field ``field`` whose object row is ``obj`` (NULL: no unit)."""
    return (f"(SELECT u.unit FROM {BIZ}.comms_units u WHERE u.audience_key = "
            f"{obj}.audience_key AND u.marks = ARRAY[{field}.markings])")


def ensure_field_units_sql() -> str:
    """Number every (audience key, marking) a text field has, before a set-based fill."""
    return (f"INSERT INTO {BIZ}.comms_units (audience_key, marks) SELECT DISTINCT "
            "o.audience_key, ARRAY[f.markings] FROM ontology.text_fields f JOIN "
            "ontology.objects o ON o.object_id = f.object_id WHERE o.audience_key <> '' "
            "ON CONFLICT DO NOTHING")


def triggers_sql(present: frozenset[str] | set[str]) -> list[str]:
    """The functions and triggers that keep ``unit`` current on the tables in ``present``
    (those with the column; idempotent). A cascade is made only when the table it writes has
    the column too (a chunk's unit moves its words only once the words carry one). The
    functions are SECURITY DEFINER (made by the superuser who runs the train): a delta's role
    need not be granted ``biz.comms_units``."""
    sp = "SET search_path = pg_catalog"
    f_unit = (
        "CREATE OR REPLACE FUNCTION ontology.text_unit(oid_ text, markings_ text) RETURNS "
        f"integer LANGUAGE plpgsql SECURITY DEFINER {sp} AS $$ DECLARE k text; u integer; "
        "BEGIN SELECT o.audience_key INTO k FROM ontology.objects o WHERE o.object_id = oid_; "
        "IF k IS NULL OR k = '' OR markings_ IS NULL THEN RETURN NULL; END IF; "
        f"SELECT c.unit INTO u FROM {BIZ}.comms_units c WHERE c.audience_key = k AND c.marks = "
        "ARRAY[markings_]; IF u IS NULL THEN "
        f"INSERT INTO {BIZ}.comms_units (audience_key, marks) VALUES (k, ARRAY[markings_]) "
        "ON CONFLICT DO NOTHING RETURNING unit INTO u; IF u IS NULL THEN SELECT c.unit INTO u "
        f"FROM {BIZ}.comms_units c WHERE c.audience_key = k AND c.marks = ARRAY[markings_]; "
        "END IF; END IF; RETURN u; END $$")
    fields_row = (
        "CREATE OR REPLACE FUNCTION ontology.text_fields_unit() RETURNS trigger LANGUAGE "
        f"plpgsql SECURITY DEFINER {sp} AS $$ BEGIN NEW.unit := ontology.text_unit("
        "NEW.object_id, NEW.markings); RETURN NEW; END $$")
    chunks_row = (
        "CREATE OR REPLACE FUNCTION ontology.text_chunks_unit() RETURNS trigger LANGUAGE "
        f"plpgsql SECURITY DEFINER {sp} AS $$ BEGIN NEW.unit := (SELECT f.unit FROM "
        "ontology.text_fields f WHERE f.field_id = NEW.field_id); RETURN NEW; END $$")
    words_row = (
        "CREATE OR REPLACE FUNCTION ontology.chunk_words_unit() RETURNS trigger LANGUAGE "
        f"plpgsql SECURITY DEFINER {sp} AS $$ BEGIN NEW.unit := (SELECT c.unit FROM "
        "ontology.text_chunks c WHERE c.chunk_id = NEW.chunk_id); RETURN NEW; END $$")
    # The cascades read the statement's rows as an array driving the target's index
    # (``= ANY(ARRAY(..))``): a join to the transition table (no statistics) was planned as a
    # hash over the whole target, so every objects insert statement of a delta read all of
    # text_fields (rehearsal 12-01: 381 objects/s against 117,524 without the trigger).
    # a field whose unit moved: its chunks, then (their trigger) their words
    fields_moved = (
        "CREATE OR REPLACE FUNCTION ontology.text_fields_moved() RETURNS trigger LANGUAGE "
        f"plpgsql SECURITY DEFINER {sp} AS $$ BEGIN UPDATE ontology.text_chunks c SET unit = "
        "f.unit FROM ontology.text_fields f WHERE c.field_id = ANY(ARRAY(SELECT n.field_id "
        "FROM new_rows n)) AND f.field_id = c.field_id AND c.unit IS DISTINCT FROM f.unit; "
        "RETURN NULL; END $$")
    chunks_moved = (
        "CREATE OR REPLACE FUNCTION ontology.text_chunks_moved() RETURNS trigger LANGUAGE "
        f"plpgsql SECURITY DEFINER {sp} AS $$ BEGIN UPDATE ontology.chunk_words w SET unit = "
        "c.unit FROM ontology.text_chunks c WHERE w.chunk_id = ANY(ARRAY(SELECT n.chunk_id "
        "FROM new_rows n)) AND c.chunk_id = w.chunk_id AND w.unit IS DISTINCT FROM c.unit; "
        "RETURN NULL; END $$")
    # an object whose audience key is new or moved: its fields' units again
    objects_moved = (
        "CREATE OR REPLACE FUNCTION ontology.objects_text_units() RETURNS trigger LANGUAGE "
        f"plpgsql SECURITY DEFINER {sp} AS $$ BEGIN UPDATE ontology.text_fields f SET unit = "
        "ontology.text_unit(f.object_id, f.markings) WHERE f.object_id = ANY(ARRAY(SELECT "
        "n.object_id FROM new_rows n)) AND f.unit IS DISTINCT FROM "
        "ontology.text_unit(f.object_id, f.markings); RETURN NULL; END $$")
    comm_row = (
        f"CREATE OR REPLACE FUNCTION {BIZ}.comm_text_unit() RETURNS trigger LANGUAGE plpgsql "
        f"SECURITY DEFINER {sp} AS $$ BEGIN NEW.unit := CASE NEW.view "
        + " ".join(f"WHEN '{v}' THEN (SELECT b.unit FROM {BIZ}.{v} b WHERE b.handle = "
                   "NEW.handle LIMIT 1)" for v in _comm_views())
        + " END; RETURN NEW; END $$")
    trig = "CREATE OR REPLACE TRIGGER"
    out = [f_unit, fields_row, chunks_row, words_row, fields_moved, chunks_moved,
           objects_moved, comm_row]
    if FIELDS in present:
        out += [f"{trig} text_unit BEFORE INSERT OR UPDATE OF object_id, markings ON {FIELDS} "
                "FOR EACH ROW EXECUTE FUNCTION ontology.text_fields_unit()",
                f"{trig} text_units_new AFTER INSERT ON ontology.objects REFERENCING NEW TABLE "
                "AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION ontology.objects_text_units()",
                f"{trig} text_units_moved AFTER UPDATE ON ontology.objects REFERENCING NEW "
                "TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION "
                "ontology.objects_text_units()"]
    if CHUNKS in present:
        out.append(f"{trig} text_unit BEFORE INSERT OR UPDATE OF field_id ON {CHUNKS} FOR EACH "
                   "ROW EXECUTE FUNCTION ontology.text_chunks_unit()")
        if FIELDS in present:
            out.append(f"{trig} text_unit_moved AFTER UPDATE ON {FIELDS} REFERENCING NEW TABLE "
                       "AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION "
                       "ontology.text_fields_moved()")
    if WORDS in present:
        out.append(f"{trig} text_unit BEFORE INSERT OR UPDATE OF chunk_id ON {WORDS} FOR EACH "
                   "ROW EXECUTE FUNCTION ontology.chunk_words_unit()")
        if CHUNKS in present:
            out.append(f"{trig} text_unit_moved AFTER UPDATE ON {CHUNKS} REFERENCING NEW TABLE "
                       "AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION "
                       "ontology.text_chunks_moved()")
    if COMM_TEXT in present:
        out.append(f"{trig} comm_text_unit BEFORE INSERT OR UPDATE OF handle, view ON "
                   f"{COMM_TEXT} FOR EACH ROW EXECUTE FUNCTION {BIZ}.comm_text_unit()")
    return out


# Writes after a swap (``rollback``): one row per table a statement wrote since its swap,
# made by a statement trigger the swap installs (one tiny upsert per writing statement).
WRITTEN = "ontology.text_units_written"


def written_sql(table: str) -> list[str]:
    """The marker table, its SECURITY DEFINER statement function and ``table``'s trigger;
    ``table``'s row cleared (a fresh swap: nothing written since)."""
    sp = "SET search_path = pg_catalog"
    return [f"CREATE TABLE IF NOT EXISTS {WRITTEN} (tbl text PRIMARY KEY, first_xid xid8 NOT "
            "NULL DEFAULT pg_current_xact_id(), first_at timestamptz NOT NULL DEFAULT now())",
            "CREATE OR REPLACE FUNCTION ontology.text_units_note() RETURNS trigger LANGUAGE "
            f"plpgsql SECURITY DEFINER {sp} AS $$ BEGIN INSERT INTO {WRITTEN} (tbl) VALUES "
            "(TG_TABLE_SCHEMA || '.' || TG_TABLE_NAME) ON CONFLICT DO NOTHING; RETURN NULL; "
            "END $$",
            f"DELETE FROM {WRITTEN} WHERE tbl = '{table}'",
            f"CREATE OR REPLACE TRIGGER text_units_written AFTER INSERT OR UPDATE OR DELETE OR "
            f"TRUNCATE ON {table} FOR EACH STATEMENT EXECUTE FUNCTION ontology.text_units_note()"]


def written_since_swap(read: Any, table: str) -> bool:
    """Whether a statement wrote ``table`` since its swap (no marker table: unknown, so True:
    never assume nothing was written)."""
    if read.execute("SELECT to_regclass(%s)", (WRITTEN,)).fetchone()[0] is None:
        return True
    return bool(read.execute(f"SELECT 1 FROM {WRITTEN} WHERE tbl = %s", (table,)).fetchone())


def own_trigger_sql(table: str) -> list[str]:
    """The table's own row trigger that writes its unit (a column-drop rollback removes it
    with the column)."""
    name = "comm_text_unit" if table == COMM_TEXT else "text_unit"
    return [f"DROP TRIGGER IF EXISTS {name} ON {table}",
            f"DROP TRIGGER IF EXISTS text_units_written ON {table}"]


def drop_triggers_sql(table: str) -> list[str]:
    """What a rollback of ``table`` removes: the triggers that write its unit or cascade
    into it (the functions stay, unused)."""
    return {FIELDS: ["DROP TRIGGER IF EXISTS text_units_new ON ontology.objects",
                     "DROP TRIGGER IF EXISTS text_units_moved ON ontology.objects"],
            CHUNKS: [f"DROP TRIGGER IF EXISTS text_unit_moved ON {FIELDS}"],
            WORDS: [f"DROP TRIGGER IF EXISTS text_unit_moved ON {CHUNKS}"],
            COMM_TEXT: []}[table]


def present(read: Any) -> set[str]:
    return {t for t in TABLES if read.execute("SELECT to_regclass(%s)", (t,)).fetchone()[0]
            is not None and has_unit(read, t)}


def _comm_views() -> tuple[str, ...]:
    from operating.pg import comm_text
    return tuple(comm_text.VIEWS)


def comm_text_follow_sql(view: str, where: str) -> str:
    """A comms refresh's rows whose unit it decided again (``where`` over the comms table,
    alias ``b``): their sidecar rows take the new unit (the trigger sets it only on a write
    of the sidecar row itself)."""
    return (f"UPDATE {COMM_TEXT} c SET unit = b.unit FROM {BIZ}.{view} b WHERE b.handle = "
            f"c.handle AND c.view = '{view}' AND ({where}) AND c.unit IS DISTINCT FROM b.unit")


def has_unit(read: Any, table: str) -> bool:
    schema, name = table.split(".", 1)
    return bool(read.execute(
        "SELECT 1 FROM information_schema.columns WHERE table_schema = %s AND table_name = %s "
        "AND column_name = %s", (schema, name, UNIT)).fetchone())


def _fill_sql(table: str, new: str) -> str:
    """One range's insert into the new table: every column of the served row, then its unit
    (a chunk's from the NEW fields table, already swapped in; a word row's likewise)."""
    if table == FIELDS:
        return (f"INSERT INTO {new} SELECT f.*, {field_unit_sql('o', 'f')} FROM {FIELDS} f "
                "LEFT JOIN ontology.objects o ON o.object_id = f.object_id "
                "WHERE f.field_id > %(lo)s AND f.field_id <= %(hi)s")
    if table == CHUNKS:
        return (f"INSERT INTO {new} SELECT c.*, f.unit FROM {CHUNKS} c LEFT JOIN {FIELDS} f ON "
                "f.field_id = c.field_id WHERE c.chunk_id > %(lo)s AND c.chunk_id <= %(hi)s")
    if table == WORDS:
        # the chunks side bounded by the same range (the same key): a join of a range to the
        # whole chunks table spilled past the server's temp_file_limit (4 GB, rehearsal 12-01)
        return (f"INSERT INTO {new} SELECT w.*, c.unit FROM {WORDS} w LEFT JOIN {CHUNKS} c ON "
                "c.chunk_id = w.chunk_id AND c.chunk_id > %(lo)s AND c.chunk_id <= %(hi)s "
                "WHERE w.chunk_id > %(lo)s AND w.chunk_id <= %(hi)s")
    arms = " ".join(f"WHEN '{v}' THEN (SELECT b.unit FROM {BIZ}.{v} b WHERE b.handle = "
                    "t.handle LIMIT 1)" for v in _comm_views())
    return f"INSERT INTO {new} SELECT t.*, CASE t.view {arms} END FROM {COMM_TEXT} t"


def _upstream(table: str) -> str | None:
    return {CHUNKS: FIELDS, WORDS: CHUNKS}.get(table)


# --------------------------------------------------------------------------- rebuild

def status(read: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for t in TABLES:
        if read.execute("SELECT to_regclass(%s)", (t,)).fetchone()[0] is None:
            out[t] = {"exists": False}
            continue
        trig = read.execute("SELECT count(*) FROM pg_trigger WHERE tgrelid = %s::regclass AND "
                            "tgname IN ('text_unit', 'text_unit_moved', 'comm_text_unit')",
                            (t,)).fetchone()[0]
        out[t] = {"unit": has_unit(read, t), "triggers": int(trig),
                  "old_kept": read.execute("SELECT to_regclass(%s) IS NOT NULL",
                                           (t + OLD,)).fetchone()[0],
                  "new_left": read.execute("SELECT to_regclass(%s) IS NOT NULL",
                                           (t + NEW,)).fetchone()[0],
                  "bytes": read.execute("SELECT pg_total_relation_size(%s::regclass)",
                                        (t,)).fetchone()[0]}
    return out


def _indexes(read: Any, table: str) -> list[tuple[str, str]]:
    schema, name = table.split(".", 1)
    return [(r[0], r[1]) for r in read.execute(
        "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = %s AND tablename = %s "
        "ORDER BY indexname", (schema, name)).fetchall()]


def rebuild(dsn: str, table: str, *, workers: int = 8, tablespace: str | None = None,
            keep_old: bool = True, log: Callable[..., None] = print,
            connect: Callable[[str], Any] | None = None) -> dict[str, Any]:
    """Rebuild ``table`` with its ``unit`` column (see the module doc). ``keep_old``: the
    served table is kept as ``<table>_units_old`` until ``finish`` (``rollback`` puts it
    back); the disk then holds both."""
    import psycopg
    if table not in TABLES:
        raise TextUnitsError(f"not a text table: {table}")
    up = _upstream(table)
    connect = connect or (lambda d: psycopg.connect(d, autocommit=True))
    started = time.monotonic()
    new, old = table + NEW, table + OLD
    report: dict[str, Any] = {"table": table}
    hold = connect(dsn)
    try:
        hold.execute("SET statement_timeout = 0")
        hold.execute("SET idle_in_transaction_session_timeout = 0")
        if has_unit(hold, table):
            raise TextUnitsError(f"{table} has its unit column already (nothing to do)")
        if up and not has_unit(hold, up):
            raise TextUnitsError(f"{table}: rebuild {up} first (its unit is read from there)")
        if hold.execute("SELECT to_regclass(%s)", (old,)).fetchone()[0] is not None:
            raise TextUnitsError(f"{old} is kept from a run before: finish or roll it back")
        # every writer of the table waits from here until the swap is done
        hold.execute(f"SELECT pg_advisory_lock({COMM_TEXT_LOCK if table == COMM_TEXT else DELTA_LOCK})")
        report["lock_wait_s"] = round(time.monotonic() - started, 1)
        size = int(hold.execute("SELECT pg_total_relation_size(%s::regclass)",
                                (table,)).fetchone()[0])
        report["bytes_before"] = size
        _disk_check(hold, size, tablespace)
        from operating.pg import business_comms as bc
        bc._ensure_units(hold)
        if table == FIELDS:
            t = time.monotonic()
            hold.execute(ensure_field_units_sql())
            report["units_s"] = round(time.monotonic() - t, 1)
        hold.execute(f"DROP TABLE IF EXISTS {new}")
        ts = f" TABLESPACE {_q(tablespace)}" if tablespace else ""
        hold.execute(f"CREATE TABLE {new} (LIKE {table} INCLUDING DEFAULTS INCLUDING "
                     f"STORAGE INCLUDING COMPRESSION){ts}")
        hold.execute(f"ALTER TABLE {new} ADD COLUMN {UNIT} integer")
        # no autovacuum on the new table while it is filled and swapped: its lock is not
        # given up to a swap whose lock timeout is under deadlock_timeout (rehearsal 12-01:
        # the swap of text_fields waited 460 s behind an insert-triggered autovacuum); the
        # step vacuums it itself before the swap and the setting is reset in the swap
        hold.execute(f"ALTER TABLE {new} SET (autovacuum_enabled = false)")
        t = time.monotonic()
        report["rows"] = _fill(dsn, hold, table, new, workers, connect, log)
        report["fill_s"] = round(time.monotonic() - t, 1)
        t = time.monotonic()
        idx = _indexes(hold, table)
        _build_indexes(dsn, new, idx, workers, tablespace, connect)
        report["index_s"] = round(time.monotonic() - t, 1)
        t = time.monotonic()
        hold.execute(f"VACUUM (ANALYZE) {new}")   # the visibility map set, nothing left to do
        report["vacuum_s"] = round(time.monotonic() - t, 1)
        n_old, n_new, n_unit = hold.execute(
            f"SELECT (SELECT count(*) FROM {table}), (SELECT count(*) FROM {new}), "
            f"(SELECT count(*) FROM {new} WHERE {UNIT} IS NOT NULL)").fetchone()
        if n_old != n_new:
            raise TextUnitsError(f"{table}: {n_new} rows rebuilt of {n_old}")
        report.update(rows_with_unit=int(n_unit), rows_without_unit=int(n_new - n_unit))
        t = time.monotonic()
        report["swap_tries"] = _swap(hold, table, new, old, idx)
        report["swap_s"] = round(time.monotonic() - t, 2)
        if not keep_old:
            hold.execute(f"DROP TABLE {old}")
        report["bytes_after"] = int(hold.execute("SELECT pg_total_relation_size(%s::regclass)",
                                                 (table,)).fetchone()[0])
    except BaseException:
        try:
            hold.execute(f"DROP TABLE IF EXISTS {new}")
        finally:
            hold.close()
        raise
    hold.close()   # the advisory lock with it
    report["seconds"] = round(time.monotonic() - started, 1)
    log(json.dumps(report), flush=True)
    return report


def _disk_check(conn: Any, size: int, tablespace: str | None) -> None:
    """The new table and its indexes (about the served size) must fit above the one disk
    floor (``operating.disk_floor`` via ``business_comms._disk_guard``) where it is written."""
    from operating.pg import business_comms as bc
    if tablespace:
        path = conn.execute("SELECT pg_tablespace_location(oid) FROM pg_tablespace WHERE "
                            "spcname = %s", (tablespace,)).fetchone()
        if not path or not path[0]:
            raise TextUnitsError(f"no tablespace {tablespace} with a location")
        where = path[0]
    else:
        where = bc.disk_path(conn)
    bc._disk_guard(conn, where, "the text units rebuild", need=int(size * 1.1))


def _ranges(conn: Any, table: str) -> list[tuple[int, int]]:
    pk = _PK[table]
    if pk is None:
        return [(0, 0)]
    lo, hi = conn.execute(f"SELECT coalesce(min({pk}), 0) - 1, coalesce(max({pk}), 0) FROM "
                          f"{table}").fetchone()
    n = conn.execute("SELECT greatest(reltuples, 1)::bigint FROM pg_class WHERE oid = "
                     "%s::regclass", (table,)).fetchone()[0]
    parts = max(1, int(n) // RANGE_ROWS)
    step = max(1, (int(hi) - int(lo)) // parts + 1)
    return [(a, min(a + step, int(hi))) for a in range(int(lo), int(hi), step)]


def _fill(dsn: str, hold: Any, table: str, new: str, workers: int,
          connect: Callable[[str], Any], log: Callable[..., None]) -> int:
    """Every range by one of ``workers`` connections, each its own committed statement (the
    new table is no one's yet); the WAL budget is waited on between ranges (never inside one)."""
    from operating.pg import wal_budget
    sql = _fill_sql(table, new)
    ranges = _ranges(hold, table)
    budget = wal_budget.Budget.for_dsn(dsn, job=f"text_units:{table}")
    done = [0]

    def one(r: tuple[int, int]) -> int:
        budget.wait()
        c = connect(dsn)
        try:
            c.execute("SET statement_timeout = 0")
            c.execute("SET synchronous_commit = off")
            n = c.execute(sql, {"lo": r[0], "hi": r[1]} if _PK[table] else None).rowcount
        finally:
            c.close()
        done[0] += 1
        log(f"{table}: range {done[0]} of {len(ranges)}: {n} rows", flush=True)
        return int(n)

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        return sum(pool.map(one, ranges))


def _build_indexes(dsn: str, new: str, idx: Sequence[tuple[str, str]], workers: int,
                   tablespace: str | None, connect: Callable[[str], Any]) -> None:
    """The served table's indexes on the new one, side by side (each its own connection), under
    temporary names (``<name>_units_new``; the swap gives them the served names)."""
    def one(item: tuple[str, str]) -> None:
        name, d = item
        on = d.split(" ON ", 1)[1]
        rest = on.split(" ", 1)[1]
        unique = "UNIQUE " if d.startswith("CREATE UNIQUE") else ""
        where = ""
        if " WHERE " in rest:   # a partial index: the tablespace goes before its condition
            rest, cond = rest.split(" WHERE ", 1)
            where = f" WHERE {cond}"
        ts = f" TABLESPACE {_q(tablespace)}" if tablespace else ""
        c = connect(dsn)
        try:
            c.execute("SET statement_timeout = 0")
            c.execute("SET maintenance_work_mem = '2GB'")
            c.execute(f"CREATE {unique}INDEX {name}{NEW} ON {new} {rest}{ts}{where}")
        finally:
            c.close()

    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(idx)))) as pool:
        list(pool.map(one, idx))


def _swap(hold: Any, table: str, new: str, old: str, idx: Sequence[tuple[str, str]]) -> int:
    """The served table renamed to ``old``, the new one to the served name, the indexes'
    names, a primary key from its unique index, owner and grants as the served table had
    them, and the unit triggers: one short transaction under ``swap_lock`` (readers wait at
    most its lock timeout per try)."""
    from operating.pg import swap_lock
    schema, name = table.split(".", 1)
    owner = hold.execute("SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid = "
                         "%s::regclass", (table,)).fetchone()[0]
    pk = hold.execute("SELECT conname FROM pg_constraint WHERE conrelid = %s::regclass AND "
                      "contype = 'p'", (table,)).fetchone()
    grants = hold.execute(
        "SELECT CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE quote_ident(pg_get_userbyid("
        "a.grantee)) END, a.privilege_type FROM pg_class c, aclexplode(c.relacl) a WHERE "
        "c.oid = %s::regclass AND a.grantee <> c.relowner", (table,)).fetchall()

    def steps() -> None:
        hold.execute(f"ALTER TABLE {table} RENAME TO {name}{OLD}")
        for ix, _ in idx:
            hold.execute(f"ALTER INDEX {schema}.{ix} RENAME TO {ix}{OLD}")
        hold.execute(f"ALTER TABLE {new} RENAME TO {name}")
        for ix, _ in idx:
            hold.execute(f"ALTER INDEX {schema}.{ix}{NEW} RENAME TO {ix}")
        if pk:
            hold.execute(f"ALTER TABLE {table} ADD CONSTRAINT {pk[0]} PRIMARY KEY USING INDEX "
                         f"{pk[0]}")
        hold.execute(f"ALTER TABLE {table} RESET (autovacuum_enabled)")
        hold.execute(f"ALTER TABLE {table} OWNER TO {owner}")
        for grantee, priv in grants:
            hold.execute(f"GRANT {priv} ON {table} TO {grantee}")
        for sql in triggers_sql(present(hold)):
            hold.execute(sql)
        for sql in written_sql(table):   # what writes the served table from now on
            hold.execute(sql)

    hold.execute("BEGIN")
    try:
        tries = swap_lock.swap_in(hold, steps)
        hold.execute("COMMIT")
    except BaseException:
        hold.execute("ROLLBACK")
        raise
    return tries


def finish(dsn: str, table: str) -> dict[str, Any]:
    """Drop the kept old table (after the checks; no rollback to it after this) and the
    swap's write marker of ``table``."""
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as c:
        if not has_unit(c, table) and c.execute("SELECT to_regclass(%s)",
                                                (table + OLD,)).fetchone()[0] is None:
            raise TextUnitsError(f"{table} has no unit column and no kept table: nothing to "
                                 "finish")
        c.execute(f"DROP TABLE IF EXISTS {table}{OLD}")
        c.execute(f"DROP TRIGGER IF EXISTS text_units_written ON {table}")
        if c.execute("SELECT to_regclass(%s)", (WRITTEN,)).fetchone()[0] is not None:
            c.execute(f"DELETE FROM {WRITTEN} WHERE tbl = %s", (table,))
    return {"table": table, "finished": True}


def rollback(dsn: str, table: str) -> dict[str, Any]:
    """``table`` without its unit column again, losing no row written since the swap (review
    of 4900fc5fde: the delta writes the served table from the swap on). Under the writers'
    lock (nothing writes during it):

    * nothing written since the swap (``written_since_swap``): the kept served table back,
      the rebuilt one dropped (its tablespace too);
    * else: the unit column dropped from the served table in place (metadata only, every
      row it holds kept) with its unit triggers; the kept old table stays for ``finish``.
      The served table then stays where the rebuild put it (``tablespace`` in the report;
      moving it back is ``ALTER TABLE .. SET TABLESPACE``, its own approved step).

    Later steps first: a chunk's rollback with its words still rebuilt is refused (their
    triggers read the chunks' unit)."""
    import psycopg
    from operating.pg import swap_lock
    schema, name = table.split(".", 1)
    later = {FIELDS: (CHUNKS, WORDS), CHUNKS: (WORDS,)}.get(table, ())
    with psycopg.connect(dsn, autocommit=True) as c:
        for t in later:
            if has_unit(c, t):
                raise TextUnitsError(f"roll back {t} first")
        if not has_unit(c, table):
            raise TextUnitsError(f"{table} has no unit column: nothing to roll back")
        kept = c.execute("SELECT to_regclass(%s)", (table + OLD,)).fetchone()[0] is not None
        c.execute(f"SELECT pg_advisory_lock({COMM_TEXT_LOCK if table == COMM_TEXT else DELTA_LOCK})")
        try:
            # read under the lock: no writer can start a statement on the table meanwhile
            wrote = written_since_swap(c, table)
            mode = "kept_table_back" if kept and not wrote else "column_dropped"
            idx = [n for n, _ in _indexes(c, table)]

            def back() -> None:
                c.execute(f"DROP TABLE {table}")
                c.execute(f"ALTER TABLE {table}{OLD} RENAME TO {name}")
                for ix in idx:
                    if c.execute("SELECT to_regclass(%s)",
                                 (f"{schema}.{ix}{OLD}",)).fetchone()[0]:
                        c.execute(f"ALTER INDEX {schema}.{ix}{OLD} RENAME TO {ix}")
                for sql in drop_triggers_sql(table):   # nothing may write the column that is gone
                    c.execute(sql)

            def drop_column() -> None:
                for sql in [*own_trigger_sql(table), *drop_triggers_sql(table)]:
                    c.execute(sql)
                c.execute(f"ALTER TABLE {table} DROP COLUMN {UNIT}")

            c.execute("BEGIN")
            try:
                swap_lock.swap_in(c, back if mode == "kept_table_back" else drop_column)
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                raise
            if c.execute("SELECT to_regclass(%s)", (WRITTEN,)).fetchone()[0] is not None:
                c.execute(f"DELETE FROM {WRITTEN} WHERE tbl = %s", (table,))
            space = c.execute("SELECT coalesce(t.spcname, 'pg_default') FROM pg_class r LEFT "
                              "JOIN pg_tablespace t ON t.oid = r.reltablespace WHERE r.oid = "
                              "%s::regclass", (table,)).fetchone()[0]
        finally:
            c.execute(f"SELECT pg_advisory_unlock("
                      f"{COMM_TEXT_LOCK if table == COMM_TEXT else DELTA_LOCK})")
    return {"table": table, "rolled_back": True, "mode": mode, "written_since_swap": wrote,
            "tablespace": space, "old_kept": mode == "column_dropped" and kept}


def main(argv: Sequence[str] | None = None) -> int:
    import os
    ap = argparse.ArgumentParser(prog="operating.pg.text_units")
    ap.add_argument("command", choices=("status", "rebuild", "finish", "rollback"))
    ap.add_argument("--table", choices=TABLES)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--tablespace")
    ap.add_argument("--drop-old", action="store_true",
                    help="drop the served table at the swap (no rollback; the disk is freed)")
    ap.add_argument("--dsn", default=os.environ.get("PLX_PG_DSN", "dbname=plx"))
    a = ap.parse_args(argv)
    try:
        if a.command == "status":
            import psycopg
            with psycopg.connect(a.dsn, autocommit=True) as c:
                print(json.dumps(status(c), indent=1, default=str))
            return 0
        if not a.table:
            raise TextUnitsError("--table is required")
        if a.command == "rebuild":
            rebuild(a.dsn, a.table, workers=a.workers, tablespace=a.tablespace,
                    keep_old=not a.drop_old)
        elif a.command == "finish":
            print(json.dumps(finish(a.dsn, a.table)))
        else:
            print(json.dumps(rollback(a.dsn, a.table)))
        return 0
    except Exception as exc:  # noqa: BLE001 - one line, exit 1, never a silent skip
        print(json.dumps({"error": type(exc).__name__, "detail": str(exc)}),
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
