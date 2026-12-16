"""A new generation loaded beside the served one and swapped in at once.

Readers on Postgres (``PLX_ONTOLOGY_PG``) keep reading ``ontology.*`` while a newly published
generation is loaded into a schema of its own (``ontology_next``, the same migrations);
``swap`` then moves its tables into ``ontology`` in one transaction (the old tables
dropped, the views made again over the new ones), so a reader sees the old generation or
the new one, never a half-loaded store. The delta layers applied to the old generation go
with it: the new one's layers apply after the swap (their base is the new generation).

The functions of ``ontology`` name their tables by name, so they read the moved tables;
the views are bound to tables and are made again from their own definitions.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

NEXT = "ontology_next"
MIGRATIONS = ("0006_ontology.sql", "0007_ontology_compact.sql", "0008_ontology_read.sql",
              "0010_ontology_words.sql", "0011_ontology_word_order.sql",
              "0013_link_rows_step_reads.sql", "0014_ontology_autovacuum.sql",
              "0148_drop_link_rows_lead_from.sql")
# Data and state tables a generation consists of (sequences move with them).
TABLES = ("objects", "object_removals", "object_versions", "value_fields", "value_kinds",
          "value_sources", "value_cells", "identifiers", "events", "event_objects",
          "link_texts", "link_skeletons", "link_rows", "text_fields", "text_chunks",
          "packed_sources", "chunk_words", "store_meta", "load_state", "load_ranges")
# in dependency order; the values' word index moves with value_cells (its function is
# ``ontology.sq_words``, never the next schema's)
VIEWS = ("object_values_typed", "object_values", "links", "value_field_order", "value_words",
         "object_values_numbered")


def prepare_next(dsn: str, digest: str | None = None) -> bool:
    """``ontology_next`` made by the ontology migrations (renamed), empty; kept as it is
    when it already holds (part of) the generation ``digest`` (a resumed load). True when
    it was made anew."""
    import psycopg
    folder = Path(__file__).resolve().parent / "migrations"
    with psycopg.connect(dsn, autocommit=True) as pg:
        if digest is not None and pg.execute(
                "SELECT 1 FROM pg_namespace WHERE nspname = %s", (NEXT,)).fetchone():
            held = pg.execute(f"SELECT value->>'content_digest' FROM {NEXT}.load_state "
                              "WHERE name = 'generation'").fetchone()
            if held and held[0] == digest:
                return False
        pg.execute(f"DROP SCHEMA IF EXISTS {NEXT} CASCADE")
        for name in MIGRATIONS:
            text = (folder / name).read_text(encoding="utf-8")
            pg.execute(text.replace("ontology.", f"{NEXT}.")
                       .replace("SCHEMA IF NOT EXISTS ontology;", f"SCHEMA IF NOT EXISTS {NEXT};")
                       .replace("SCHEMA IF NOT EXISTS ontology\n", f"SCHEMA IF NOT EXISTS {NEXT}\n"))
    return True


def dropped_columns(cur: Any) -> list[str]:
    """Served columns of the moving tables that the next generation's tables lack: columns a
    later step added in place (``value_cells.value_enc`` by the cells backfill, ``unit`` on
    the text tables by ``text_units``): the swap would drop them and the data they hold."""
    cur.execute("SELECT s.table_name || '.' || s.column_name FROM information_schema.columns "
                "s WHERE s.table_schema = 'ontology' AND s.table_name = ANY(%s) AND NOT EXISTS "
                "(SELECT 1 FROM information_schema.columns n WHERE n.table_schema = %s AND "
                "n.table_name = s.table_name AND n.column_name = s.column_name) ORDER BY 1",
                (list(TABLES), NEXT))
    return [r[0] for r in cur.fetchall()]


def swap(dsn: str, *, lock_timeout_ms: int = 60_000) -> dict[str, Any]:
    """Move ``ontology_next``'s tables into ``ontology`` in one transaction (module
    docstring); returns what moved."""
    import psycopg
    with psycopg.connect(dsn) as pg, pg.cursor() as cur:
        cur.execute(f"SET LOCAL lock_timeout = {int(lock_timeout_ms)}")
        lost = dropped_columns(cur)
        if lost:   # a sealed value, a text unit, a write stamp: never dropped by a swap
            raise RuntimeError(f"swap refused: the next generation lacks served columns "
                               f"{lost} (load them, or convert them, first)")
        views = {}
        for view in VIEWS:
            cur.execute("SELECT pg_get_viewdef(%s::regclass, true)", (f"ontology.{view}",))
            views[view] = cur.fetchone()[0]
        cur.execute("SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = "
                    "c.relnamespace WHERE n.nspname = %s AND c.relkind = 'S'", (NEXT,))
        sequences = [r[0] for r in cur.fetchall()]
        # index definitions a load keeps are qualified with its schema: none may move
        cur.execute(f"DELETE FROM {NEXT}.load_state WHERE name LIKE 'indexes:%%'")
        for table in TABLES:
            cur.execute(f"DROP TABLE IF EXISTS ontology.{table} CASCADE")
            # a partitioned table's partitions (``link_partitions``) move with it, else
            # dropping the next schema below would drop them
            cur.execute("SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = "
                        "i.inhrelid JOIN pg_namespace n ON n.oid = c.relnamespace WHERE "
                        "i.inhparent = %s::regclass AND n.nspname = %s",
                        (f"{NEXT}.{table}", NEXT))
            parts = [r[0] for r in cur.fetchall()]
            cur.execute(f"ALTER TABLE {NEXT}.{table} SET SCHEMA ontology")
            for part in parts:
                cur.execute(f"DROP TABLE IF EXISTS ontology.{part} CASCADE")
                cur.execute(f'ALTER TABLE {NEXT}."{part}" SET SCHEMA ontology')
        for sequence in sequences:
            cur.execute(f"DROP SEQUENCE IF EXISTS ontology.{sequence}")
            cur.execute(f"ALTER SEQUENCE {NEXT}.{sequence} SET SCHEMA ontology")
        for view in VIEWS:
            cur.execute(f"CREATE OR REPLACE VIEW ontology.{view} AS {views[view]}")
        cur.execute(f"DROP SCHEMA {NEXT} CASCADE")
    return {"tables": len(TABLES), "sequences": len(sequences), "views": len(VIEWS)}
