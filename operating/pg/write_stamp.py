"""The write stamp: which transaction last wrote a row, so a sealed index built in one snapshot
can tell the rows it saw from the rows written after it (design review M5).

``written_xid xid8`` is set by a row trigger to ``pg_current_xact_id()`` on every insert and
update, whatever the writer (a build's insert, a refresh, ``teams_text.apply_fields``, a
delta's rewrite of a body, a ship's COPY). A row's stamp is never carried from another
database: a train's copy has its own transaction ids, so a shipped row is stamped by the
box's own COPY (``ship_swap``), never by the copy's value.

The tables that carry it (``TABLES``): the comms tables whose text the sealed candidate index
covers (their build makes the trigger, ``business_comms.fill``) and ``search.chunks`` (made by
the train step, ``operating.pg.dp_train``, with ``GONE``: a log of the chunk ids a statement
deleted, so a delta segment can drop them from an older index). Light module: no numpy, so a
build imports it without the search code.
"""
from __future__ import annotations

from typing import Any

WRITE_STAMP = "written_xid"
STAMP_TYPE = "xid8"
# search.chunks' deletion log: (chunk_id, written_xid) per deleted row, read by the sealed
# index's delta (rows past the cut-off) and trimmed by the nightly merge
GONE = "search.chunks_gone"
SEARCH_CHUNKS = "search.chunks"


# value_cells' log of every sealed cell a statement inserted, rewrote or deleted (the sealed
# value words' delta, ``operating.sealed_search.delta``): (src, field, stamp) per such cell
CELLS_LOG = "ontology.value_cells_log"
CELLS = "ontology.value_cells"


def stamp_index_name(table: str) -> str:
    return f"{table.split('.')[-1]}_{WRITE_STAMP}"


def stamp_index_sql(table: str, *, partial: bool = False, concurrently: bool = False) -> str:
    """The index the sealed search's follower reads the rows past its cut-off by (``written_xid
    >= xmin``): every row of a comms table is stamped (its build), so a plain btree; on
    ``search.chunks`` only rows written since the stamp exist with one (``partial``), so the
    index holds those alone."""
    return (f"CREATE INDEX {'CONCURRENTLY ' if concurrently else ''}IF NOT EXISTS "
            f"{stamp_index_name(table)} ON {table} ({WRITE_STAMP})"
            + (f" WHERE {WRITE_STAMP} IS NOT NULL" if partial else ""))


def write_stamp_sql(table: str) -> list[str]:
    """The stamp column, its trigger and its index for one table (idempotent: the column is
    added only where missing, metadata only, no rewrite; the function and trigger are
    replaced). ``search.chunks``' index is partial and made apart (``stamp_index_sql``,
    concurrently: the table is 100 GB)."""
    schema = table.split(".")[0]
    index = [] if table == SEARCH_CHUNKS else [stamp_index_sql(table)]
    return [f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {WRITE_STAMP} {STAMP_TYPE}",
            f"CREATE OR REPLACE FUNCTION {schema}.stamp_written() RETURNS trigger "
            f"LANGUAGE plpgsql AS $$ BEGIN NEW.{WRITE_STAMP} := pg_current_xact_id(); "
            "RETURN NEW; END $$",
            f"CREATE OR REPLACE TRIGGER stamp_written BEFORE INSERT OR UPDATE ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION {schema}.stamp_written()", *index]


def cells_log_sql() -> list[str]:
    """``value_cells``' log of the sealed cells each statement inserted, rewrote (sealed before
    or after) or deleted: statement triggers with transition tables, one insert per statement
    of only the sealed rows. Every writer is covered whatever it is (a delta's copy and its
    deletes of replaced versions, ``ontology_migrate``'s deletes of a parser's cells, a rezone,
    a cell sealed in place); the sealed value words' follower drops the logged keys from its
    older parts and reads them again, so neither the order of source numbers nor which writer
    ran matters. Needs ``value_enc`` (the cells sealing column)."""
    fn = ("CREATE OR REPLACE FUNCTION ontology.log_cells_{name}() RETURNS trigger LANGUAGE "
          f"plpgsql AS $$ BEGIN INSERT INTO {CELLS_LOG} (src, field) {{select}}; RETURN NULL; "
          "END $$")
    sealed = "SELECT src, field FROM {t} WHERE value_enc IS NOT NULL"
    return [f"CREATE TABLE IF NOT EXISTS {CELLS_LOG} (src bigint NOT NULL, field integer NOT "
            f"NULL, {WRITE_STAMP} {STAMP_TYPE} NOT NULL DEFAULT pg_current_xact_id())",
            f"CREATE INDEX IF NOT EXISTS value_cells_log_stamp ON {CELLS_LOG} ({WRITE_STAMP})",
            fn.format(name="new", select=sealed.format(t="new_rows")),
            fn.format(name="old", select=sealed.format(t="old_rows")),
            fn.format(name="both", select=sealed.format(t="old_rows") + " UNION "
                      + sealed.format(t="new_rows")),
            f"CREATE OR REPLACE TRIGGER log_cells_inserted AFTER INSERT ON {CELLS} REFERENCING "
            "NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION ontology.log_cells_new()",
            f"CREATE OR REPLACE TRIGGER log_cells_deleted AFTER DELETE ON {CELLS} REFERENCING "
            "OLD TABLE AS old_rows FOR EACH STATEMENT EXECUTE FUNCTION ontology.log_cells_old()",
            f"CREATE OR REPLACE TRIGGER log_cells_rewritten AFTER UPDATE ON {CELLS} REFERENCING "
            "OLD TABLE AS old_rows NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION "
            "ontology.log_cells_both()"]


def undo_cells_log_sql() -> list[str]:
    return [*(f"DROP TRIGGER IF EXISTS log_cells_{t} ON {CELLS}"
              for t in ("inserted", "deleted", "rewritten")),
            f"DROP TABLE IF EXISTS {CELLS_LOG}"]


def gone_sql() -> list[str]:
    """``search.chunks``' deletion log and its statement trigger (one insert per deleting
    statement, from the transition table: a delete of 50,000 chunks is one statement)."""
    return [f"CREATE TABLE IF NOT EXISTS {GONE} (chunk_id text NOT NULL, {WRITE_STAMP} "
            f"{STAMP_TYPE} NOT NULL DEFAULT pg_current_xact_id())",
            f"CREATE INDEX IF NOT EXISTS chunks_gone_stamp ON {GONE} ({WRITE_STAMP})",
            "CREATE OR REPLACE FUNCTION search.log_gone() RETURNS trigger LANGUAGE plpgsql AS "
            f"$$ BEGIN INSERT INTO {GONE} (chunk_id) SELECT chunk_id FROM gone_rows; "
            "RETURN NULL; END $$",
            f"CREATE OR REPLACE TRIGGER log_gone AFTER DELETE ON {SEARCH_CHUNKS} REFERENCING "
            "OLD TABLE AS gone_rows FOR EACH STATEMENT EXECUTE FUNCTION search.log_gone()"]


def undo_sql(table: str) -> list[str]:
    """Remove the trigger and the column (a rollback: metadata only)."""
    return [f"DROP TRIGGER IF EXISTS stamp_written ON {table}",
            f"ALTER TABLE {table} DROP COLUMN IF EXISTS {WRITE_STAMP}"]


def undo_gone_sql() -> list[str]:
    return [f"DROP TRIGGER IF EXISTS log_gone ON {SEARCH_CHUNKS}", f"DROP TABLE IF EXISTS {GONE}"]


def stamped(conn: Any, table: str) -> bool:
    """The table has the column and its trigger (both: a column without the trigger would keep
    a stale stamp and say "seen" for a row rewritten later)."""
    schema, name = table.split(".", 1)
    return bool(conn.execute(
        "SELECT 1 FROM information_schema.columns c JOIN pg_trigger t ON t.tgrelid = "
        "to_regclass(%s) AND t.tgname = 'stamp_written' AND NOT t.tgisinternal AND "
        "t.tgenabled <> 'D' WHERE c.table_schema = %s AND c.table_name = %s AND "
        "c.column_name = %s", (table, schema, name, WRITE_STAMP)).fetchone())
