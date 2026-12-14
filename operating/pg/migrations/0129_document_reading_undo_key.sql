-- 0129_document_reading_undo_key: ontology.document_reading_undo (0126) gets a primary key.
-- migrate_chunks' undo log (install_undo_log) logs every table of the ontology schema row by
-- row and refuses a table without a primary key (undo_needs_primary_key), so since 0126 every
-- in-place chunked migration was refused before it began. ``seq`` is an identity column, filled
-- for the rows already there; operating/document_readings.py names its columns (run_id, what,
-- row_data) on every insert and reads by run_id, so nothing it does changes. Additive: no row
-- or value changes, no digest moves. Undo: ALTER TABLE ontology.document_reading_undo
-- DROP COLUMN seq.
DO $migration$
BEGIN
    IF to_regclass('ontology.document_reading_undo') IS NULL THEN
        RETURN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_index i WHERE i.indrelid =
                   'ontology.document_reading_undo'::regclass AND i.indisprimary) THEN
        ALTER TABLE ontology.document_reading_undo
            ADD COLUMN IF NOT EXISTS seq bigint GENERATED ALWAYS AS IDENTITY;
        ALTER TABLE ontology.document_reading_undo ADD PRIMARY KEY (seq);
    END IF;
END
$migration$;
