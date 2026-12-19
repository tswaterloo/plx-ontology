-- 0160_chunked_checkpoints: the chunked runner's checkpoints (operating/pg/chunked.py:
-- ``chunked:<job>:<key>`` and ``chunked-blocked:<key>``) get their own table,
-- ontology.chunked_checkpoints, out of ontology.load_state.
--
-- Why (12-18 live): ontology.load_state is the store's record of what changed its DATA (a
-- generation load, each delta layer): ontology.sq_data_version() is the newest updated_at
-- in it, and the traverse facts' fold (ontology_tools_traverse.catch_up_pg_facts) refuses to
-- fold when any row other than a delta layer was written since its kept version
-- ("load_or_migration_since"). Every slice of a data-neutral maintenance run (the weekly
-- pg-upkeep reindex/vacuum/repack, one-off index moves) wrote its checkpoint there, so each
-- one moved the data version and made plx-ontology-pg-follow re-read every link fact off
-- ontology.link_rows in one 37-46 min snapshot (19:42 and 20:38 UTC, again 23:31 UTC
-- 12-18), which also held back every REINDEX/CREATE INDEX CONCURRENTLY and loaded the pool.
-- A checkpoint of maintenance is not a change of data; it now lives apart.
--
-- The rows already written move here; the newest row of ontology.load_state is never
-- deleted, so the data version never steps back (a fold kept for it stays valid).
-- Additive table; no reader role is granted (the runner and the alarms read it as the
-- owner, as they read load_state). Undo: move the rows back
-- (INSERT INTO ontology.load_state SELECT * FROM ontology.chunked_checkpoints ON CONFLICT
-- DO NOTHING) and DROP TABLE ontology.chunked_checkpoints.
SET LOCAL lock_timeout = '10s';

CREATE TABLE IF NOT EXISTS ontology.chunked_checkpoints (
    name text PRIMARY KEY,
    value jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now());

INSERT INTO ontology.chunked_checkpoints (name, value, updated_at)
SELECT name, value, updated_at FROM ontology.load_state
 WHERE name LIKE 'chunked:%' OR name LIKE 'chunked-blocked:%'
ON CONFLICT (name) DO NOTHING;

DELETE FROM ontology.load_state
 WHERE (name LIKE 'chunked:%' OR name LIKE 'chunked-blocked:%')
   AND updated_at < (SELECT max(updated_at) FROM ontology.load_state);
