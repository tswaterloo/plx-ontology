-- 0118_model_reads_all: the AI's reader (plx_sql_reader: plx.sql, a measure, a saved insight or
-- answer) reads the generic records, their links, the type catalog and the build stamps of its
-- guarded schema again (owner 12-08: the model reasons over all the data at question time, never
-- over curated views only). This reverses 0116_internal_readers for plx_sql_reader only.
-- Permissions are unchanged: biz_sql.records and biz_sql.record_links are DOOR v2 views
-- (operating/pg/generic_views.py over door.view_ddl: the reader's access-class ranges, ai_ok,
-- a field marked beyond its record withholds the record from a reader lacking the mark,
-- ``fields`` masked to ``fields_open``; people-excluded and removed records are not in the
-- tables), record_types is the catalog (no counts, no Freightcom type) and view_state the build
-- stamps (no business value). Any reader setting unset still reads no row (fail closed).
-- Unchanged: plx_page_reader still reads none of the four (a person's saved page statements);
-- plx_sql_internal and plx_page_internal stay (members of their readers).
-- No objects, value or link row changes: no digest moves.
-- Undo: REVOKE ALL ON biz_sql.{records,record_links,record_types,view_state} FROM plx_sql_reader
-- (0116's state).
DO $$
DECLARE
    rel text;
BEGIN
    IF to_regnamespace('biz_sql') IS NULL
       OR NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_sql_reader') THEN
        RETURN;
    END IF;
    FOREACH rel IN ARRAY ARRAY['records', 'record_links', 'record_types', 'view_state'] LOOP
        IF to_regclass('biz_sql.' || rel) IS NOT NULL THEN
            EXECUTE format('GRANT SELECT ON biz_sql.%I TO plx_sql_reader', rel);
        END IF;
    END LOOP;
END
$$;
