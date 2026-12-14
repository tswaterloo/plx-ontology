-- 0133_assist_eval_reads: plx_eval reads every assist table, the later ones included.
-- 0062 granted plx_eval SELECT on ALL TABLES IN SCHEMA assist, which covers only the tables
-- that existed then; three made since were never granted (assist.work_types 0104,
-- assist.matter_closed, assist.person_closed). Spark runs read the standby as plx_eval, so the
-- weekly work graph (deploy/spark/work_graph.sh) read every message as unlabelled on 12-14
-- ("work types: the labels could not be read (InsufficientPrivilege ...)"). The read is the
-- one 0062 and 0063 intend (agents and the nightly score read everything, owner 11-23); write
-- privileges are untouched and plx_eval's transactions stay read-only (deploy/pg/plx_eval_role.sql).
-- Tables the migrating role makes in assist from now on are readable by plx_eval too
-- (default privileges), so the next new table does not repeat this.
-- Undo: REVOKE SELECT ON assist.work_types, assist.matter_closed, assist.person_closed FROM
-- plx_eval; ALTER DEFAULT PRIVILEGES IN SCHEMA assist REVOKE SELECT ON TABLES FROM plx_eval.
DO $migration$
BEGIN
    IF to_regnamespace('assist') IS NULL
            OR NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_eval') THEN
        RETURN;
    END IF;
    GRANT USAGE ON SCHEMA assist TO plx_eval;
    GRANT SELECT ON ALL TABLES IN SCHEMA assist TO plx_eval;
    ALTER DEFAULT PRIVILEGES IN SCHEMA assist GRANT SELECT ON TABLES TO plx_eval;
END
$migration$;
