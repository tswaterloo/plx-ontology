-- 0105_applied_owned_object_id_idx: index ontology.applied_owned (object_id) so
-- people_scope and object ownership queries never fall back to full sequential scans
-- on fresh databases or future rebuilds.
--
-- On a large live database, create it first with CREATE INDEX CONCURRENTLY so writers
-- are never blocked; this migration is then a fast no-op.
DO $$
BEGIN
    IF to_regclass('ontology.applied_owned') IS NOT NULL THEN
        CREATE INDEX IF NOT EXISTS applied_owned_object_id_idx
            ON ontology.applied_owned (object_id);
    END IF;
END
$$;
