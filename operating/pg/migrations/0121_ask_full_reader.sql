-- 0121_ask_full_reader: the owner's Ask reads every business schema the operator's own tools read
-- (owner 12-08: "Ask gets exactly the operator's environment, the same data, with
-- permissions as the only difference"), read-only, through plx.sql and the Ask workspace's
-- psql / python (operating/ontology_tools_sql.py, ``sql_views.FULL_ROLE``).
-- * role plx_ask_full: NOLOGIN, INHERIT, SELECT-only: USAGE and SELECT on every table and view
--   of ontology, search, assist, biz, biz_sql, insights, memory, templates and plx_meta, and the
--   same on every table a build makes there later (default privileges of each role that owns
--   relations there now and that the migrating role may act for); a member of plx_sql_reader,
--   so the guarded views read through the door exactly as the AI's reader's do. No write, no
--   function, no other schema (biz_page and biz_person are the same rows as biz_sql for a
--   person's pages; delta_stage, etl_copies_undo, repack, ontology_bare*, ontology_seen and
--   public are build plumbing).
-- * plx.sql sets it (SET LOCAL ROLE in its READ ONLY transaction, on the Ask's standby) only for
--   THE owner (ReadPolicy.owner: the one reader the people rule withholds nothing from) and
--   only for a statement naming one of those schemas; every other reader and statement reads
--   as plx_sql_reader through the door, unchanged.
-- * the API's and evaluation's roles may SET it, never inherit it (as 0116's internal roles).
-- No objects, value or link row changes: no digest moves.
-- Undo: REVOKE plx_ask_full FROM plx_api, plx_eval; REASSIGN/DROP OWNED BY plx_ask_full;
-- DROP ROLE plx_ask_full.
DO $$
DECLARE
    s text;
    owner_role text;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_ask_full') THEN
        CREATE ROLE plx_ask_full NOLOGIN NOSUPERUSER INHERIT NOCREATEDB NOCREATEROLE
            NOREPLICATION NOBYPASSRLS;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_sql_reader') THEN
        GRANT plx_sql_reader TO plx_ask_full;
    END IF;
    FOREACH s IN ARRAY ARRAY['ontology', 'search', 'assist', 'biz', 'biz_sql', 'insights',
                             'memory', 'templates', 'plx_meta'] LOOP
        IF to_regnamespace(s) IS NULL THEN
            CONTINUE;
        END IF;
        EXECUTE format('GRANT USAGE ON SCHEMA %I TO plx_ask_full', s);
        EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA %I TO plx_ask_full', s);
        FOR owner_role IN
            SELECT DISTINCT pg_get_userbyid(c.relowner)
            FROM pg_class c
            WHERE c.relnamespace = to_regnamespace(s) AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
              AND pg_has_role(current_user, c.relowner, 'MEMBER')
        LOOP
            EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA %I '
                           'GRANT SELECT ON TABLES TO plx_ask_full', owner_role, s);
        END LOOP;
    END LOOP;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_api') THEN
        IF current_setting('server_version_num')::int >= 160000 THEN
            EXECUTE 'GRANT plx_ask_full TO plx_api WITH INHERIT FALSE, SET TRUE';
        ELSE
            GRANT plx_ask_full TO plx_api;
        END IF;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_eval') THEN
        IF current_setting('server_version_num')::int >= 160000 THEN
            EXECUTE 'GRANT plx_ask_full TO plx_eval WITH INHERIT FALSE, SET TRUE';
        ELSE
            GRANT plx_ask_full TO plx_eval;
        END IF;
    END IF;
END
$$;
