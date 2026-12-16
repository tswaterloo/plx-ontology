-- 0143_made_assist_owners: who each Assist prepared document belongs to, for the one store's
-- migration (operating/made_migrate.py: the person of the Assist matter whose plan lists the
-- document). The migration runs as the API's login (plx_api), which has no SELECT on
-- assist.matters (12-15 cutover dry run: "permission denied for table matters"), and needs
-- nothing else of it: this function returns only (artifact_id, owner_person) pairs, as the
-- migration's owner, and only plx_api may run it. Created only where assist.matters exists.
-- Undo: DROP FUNCTION made.assist_document_owners().
DO $owners$
BEGIN
    IF to_regclass('assist.matters') IS NULL OR to_regnamespace('made') IS NULL THEN
        RETURN;
    END IF;
    EXECUTE $fn$
        CREATE OR REPLACE FUNCTION made.assist_document_owners()
        RETURNS TABLE (artifact_id text, owner_person text)
        LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp
        AS $body$
            SELECT DISTINCT d->>'artifact_id', m.owner_person
            FROM assist.matters m,
                 jsonb_array_elements(CASE WHEN jsonb_typeof(m.plan->'prepared_documents')
                                               = 'array'
                                           THEN m.plan->'prepared_documents'
                                           ELSE '[]'::jsonb END) d
            WHERE d->>'artifact_id' IS NOT NULL
        $body$
    $fn$;
    REVOKE ALL ON FUNCTION made.assist_document_owners() FROM PUBLIC;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_api') THEN
        GRANT EXECUTE ON FUNCTION made.assist_document_owners() TO plx_api;
    END IF;
END
$owners$;
