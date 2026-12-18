-- 0154_made_assist_sealed_plans: the sealed Assist plans, for the one store's migration
-- (operating/made_migrate.py). 0143's made.assist_document_owners() reads plan->
-- 'prepared_documents' in SQL; with the app switch on (PLX_APP_CRYPTO, operating/crypto/
-- app_seal.py) a matter's plan is stored sealed, a jsonb string, so that read finds no document
-- and every Assist document of a sealed plan would be nobody's. This function returns exactly
-- those rows' (matter_id, owner_person, the stored plan text): ciphertext, which the migration
-- opens in its own process (app_seal.open_values, the matter's row key and scope) and refuses
-- when it cannot. Plain plans stay with 0143 (unchanged). Same grants as 0143: as the
-- migration's owner, EXECUTE for plx_api only (it has no SELECT on assist.matters). Created only
-- where assist.matters and the made schema exist.
-- Undo: DROP FUNCTION made.assist_sealed_plans().
DO $sealed$
BEGIN
    IF to_regclass('assist.matters') IS NULL OR to_regnamespace('made') IS NULL THEN
        RETURN;
    END IF;
    EXECUTE $fn$
        CREATE OR REPLACE FUNCTION made.assist_sealed_plans()
        RETURNS TABLE (matter_id text, owner_person text, plan text)
        LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp
        AS $body$
            SELECT m.matter_id, m.owner_person, m.plan #>> '{}'
            FROM assist.matters m
            WHERE jsonb_typeof(m.plan) = 'string'
        $body$
    $fn$;
    REVOKE ALL ON FUNCTION made.assist_sealed_plans() FROM PUBLIC;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_api') THEN
        GRANT EXECUTE ON FUNCTION made.assist_sealed_plans() TO plx_api;
    END IF;
END
$sealed$;
