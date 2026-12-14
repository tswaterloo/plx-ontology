-- 0128_raw_sources: every source system's own rows in Postgres, read by every Ask reader
-- through the same door as plx.source (owner 12-10: "Ask works exactly like the operator's own tools:
-- it answers from the raw source rows of every system"; operating/pg/raw_sources.py).
-- * raw_store: the copies of the source mirror's relations (one table per relation, every
--   column text exactly as the Portal reporting API served it, kept by
--   ``python3 -m operating.pg.raw_sources sync``), the catalog (``relations``) and the
--   withheld-column sets each row was marked with (``hide_sets``). No reader role holds
--   SELECT on any of its tables; plx_sql_reader holds USAGE for the door functions only.
-- * portal, filemaker, sage (the source mirror), bc and mission_control (the Business Central
--   and Mission Control capture stores' current versions): one security_barrier view per relation over its copy (made by
--   the sync, owned by the store's role), granted to plx_sql_reader (plx_ask_full is a
--   member): a view keeps a row only for a reader whose call set the relation readable
--   (``plx.raw_read``, decided by operating.source_rows.Door, the one definition), reads a
--   cell NULL where the row's withheld set for the reader's markings names it, and keeps the
--   people rule (ontology.people_excluded_objects) for every reader but the owner.
-- * the door functions below read only the transaction-local settings plx.sql sets with the
--   reader role in one statement and checks after the read (ontology_tools_sql.scoped_read).
-- No existing object, value or link row changes: no digest moves.
-- Undo: DROP SCHEMA portal, filemaker, sage, bc, mission_control, raw_store CASCADE.
CREATE SCHEMA IF NOT EXISTS raw_store;
CREATE SCHEMA IF NOT EXISTS portal;
CREATE SCHEMA IF NOT EXISTS filemaker;
CREATE SCHEMA IF NOT EXISTS sage;
CREATE SCHEMA IF NOT EXISTS bc;
CREATE SCHEMA IF NOT EXISTS mission_control;

CREATE TABLE IF NOT EXISTS raw_store.relations (
    relation text PRIMARY KEY,            -- the mirror's name (sage.ar_obl, public.app_x, silver.x)
    pg_schema text NOT NULL,              -- portal | filemaker | sage
    pg_name text NOT NULL,                -- the view's name in pg_schema
    store_table text NOT NULL,            -- raw_store.<store_table>
    columns text[] NOT NULL,              -- the source's columns, in its order
    key_columns text[] NOT NULL,
    universe text[] NOT NULL,             -- the markings that decide anything of its rows
    marks_digest text NOT NULL,           -- the markings the rows were marked with
    masked text[] NOT NULL,               -- columns some row withholds from some reader
    rows bigint NOT NULL,
    synced_change bigint,                 -- the mirror's relation_change counter synced
    source_refreshed_at text,             -- the mirror's last refresh of the relation
    synced_at timestamptz NOT NULL,
    nul_cells bigint NOT NULL DEFAULT 0,  -- cells holding NUL, stored as \u0000 (said)
    UNIQUE (pg_schema, pg_name)
);
-- a capture store group's units (a BC entity set's companies, a Mission Control collection)
ALTER TABLE raw_store.relations ADD COLUMN IF NOT EXISTS units text[] NOT NULL DEFAULT '{}';

CREATE TABLE IF NOT EXISTS raw_store.hide_sets (
    relation text NOT NULL,
    set_id bigint NOT NULL,
    variant text NOT NULL,                -- the reader's held markings within the universe
    row_hidden boolean NOT NULL,
    cols text[] NOT NULL,
    PRIMARY KEY (relation, set_id, variant)
);

-- the relations this reader's call may read (JSON array of mirror names; unset: none)
CREATE OR REPLACE FUNCTION raw_store.reads(rel text) RETURNS boolean
LANGUAGE sql STABLE PARALLEL SAFE AS $$
    SELECT coalesce(nullif(current_setting('plx.raw_read', true), ''), '[]')::jsonb ? rel
$$;
-- a reader holding every marking (a full reader): no cell or row is withheld by marking
CREATE OR REPLACE FUNCTION raw_store.whole() RETURNS boolean
LANGUAGE sql STABLE PARALLEL SAFE AS $$
    SELECT coalesce(current_setting('plx.raw_whole', true), '') = 'on'
$$;
-- THE owner: the people rule withholds nothing from them
CREATE OR REPLACE FUNCTION raw_store.owner() RETURNS boolean
LANGUAGE sql STABLE PARALLEL SAFE AS $$
    SELECT coalesce(current_setting('plx.raw_owner', true), '') = 'on'
$$;
-- the reader's held markings within ``universe``, sorted, comma-joined (a hide set's variant)
CREATE OR REPLACE FUNCTION raw_store.variant(universe text[]) RETURNS text
LANGUAGE sql STABLE PARALLEL SAFE AS $$
    SELECT coalesce(string_agg(m, ',' ORDER BY m), '')
    FROM unnest(universe) AS m
    WHERE coalesce(nullif(current_setting('plx.raw_held', true), ''), '[]')::jsonb ? m
$$;
-- the capture store units this reader's call may read (JSON array; unset: none)
CREATE OR REPLACE FUNCTION raw_store.units() RETURNS text[]
LANGUAGE sql STABLE PARALLEL SAFE AS $$
    SELECT coalesce(array_agg(u), '{}') FROM jsonb_array_elements_text(
        coalesce(nullif(current_setting('plx.raw_units', true), ''), '[]')::jsonb) AS u
$$;
-- a citation's key (``api://<relation>/<percent-encoded key JSON>@<capture>``) as key JSON
CREATE OR REPLACE FUNCTION raw_store.citation_key(handle text, prefix text) RETURNS text
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT convert_from(coalesce(string_agg(
        CASE WHEN p[1] IS NOT NULL THEN decode(substr(p[1], 2), 'hex')
             ELSE convert_to(p[2], 'UTF8') END, ''::bytea ORDER BY n), ''::bytea), 'UTF8')
    FROM regexp_matches(split_part(substr(handle, length(prefix) + 1), '@', 1),
                        '(%[0-9A-Fa-f]{2})|([^%]+)', 'g') WITH ORDINALITY AS r(p, n)
$$;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_sql_reader') THEN
        GRANT USAGE ON SCHEMA raw_store, portal, filemaker, sage, bc, mission_control
            TO plx_sql_reader;
        GRANT EXECUTE ON FUNCTION raw_store.reads(text), raw_store.whole(),
            raw_store.owner(), raw_store.variant(text[]), raw_store.units(),
            raw_store.citation_key(text, text) TO plx_sql_reader;
    END IF;
END
$$;
REVOKE ALL ON raw_store.relations, raw_store.hide_sets FROM PUBLIC;
-- the catalog (names, columns, row counts, which columns some row withholds: no value) is
-- read by plx.sql as the store's own role, which is plx_api in the API and plx_eval in an
-- evaluation; the copies themselves stay unreadable to every role but their owner
DO $$
DECLARE
    r text;
BEGIN
    FOREACH r IN ARRAY ARRAY['plx_api', 'plx_eval', 'plx_sql_reader'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
            EXECUTE format('GRANT USAGE ON SCHEMA raw_store TO %I', r);
            EXECUTE format('GRANT SELECT ON raw_store.relations TO %I', r);
        END IF;
    END LOOP;
END
$$;
