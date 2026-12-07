-- 0116_internal_readers: the raw relations of the guarded schemas leave the model's and the
-- page reader's grants (contract census C9). ``records``, ``record_links``, ``record_types``
-- (operating/pg/generic_views.py: every captured row, copies uncollapsed, raw source values, no
-- record class) and ``view_state`` (the build stamps) are no curated business view, and every
-- statement a model or a person writes or saves (plx.sql, a measure, a custom or saved insight,
-- a saved answer, a report page) reads as plx_sql_reader or plx_page_reader. So:
-- * role plx_sql_internal: NOLOGIN, INHERIT, a member of plx_sql_reader (it reads what the AI's
--   reader reads, by inheritance) and granted SELECT on the raw relations of biz_sql. Only this
--   repository's fixed statements set it (``scoped_read(..., raw=True)``: the records search
--   leg, plx.chain, plx.dict, the packages' links, the quote evidence, project sources); never
--   a statement a model or a person wrote.
-- * role plx_page_internal: the same for a person's pages (biz_page, a member of
--   plx_page_reader): the pages' own fixed statements that read a record's label, links or the
--   build stamps.
-- * SELECT on the raw relations is revoked from plx_sql_reader and plx_page_reader (the views
--   are made again by ``sql_views.install``, which grants them to the internal roles only:
--   ``sql_views.grant_select``, the one place).
-- The API's role (plx_api) may SET ROLE to both, the evaluation role (plx_eval) to the AI's.
-- Neither internal role is a member of the other side's roles, nor any reader of them.
-- No objects, value or link row changes: no digest moves.
-- Undo: GRANT SELECT ON the four relations TO plx_sql_reader / plx_page_reader; DROP ROLE
-- plx_sql_internal, plx_page_internal (after revoking memberships and grants).
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_sql_internal') THEN
        CREATE ROLE plx_sql_internal NOLOGIN NOSUPERUSER INHERIT NOCREATEDB NOCREATEROLE
            NOREPLICATION NOBYPASSRLS;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_page_internal') THEN
        CREATE ROLE plx_page_internal NOLOGIN NOSUPERUSER INHERIT NOCREATEDB NOCREATEROLE
            NOREPLICATION NOBYPASSRLS;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_sql_reader') THEN
        GRANT plx_sql_reader TO plx_sql_internal;
        REVOKE plx_sql_internal FROM plx_sql_reader;
        REVOKE plx_page_internal FROM plx_sql_reader;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_page_reader') THEN
        GRANT plx_page_reader TO plx_page_internal;
        REVOKE plx_page_internal FROM plx_page_reader;
        REVOKE plx_sql_internal FROM plx_page_reader;
        REVOKE plx_page_reader FROM plx_sql_internal;
    END IF;
    REVOKE plx_page_internal FROM plx_sql_internal;
    REVOKE plx_sql_internal FROM plx_page_internal;
    -- set, never inherited: the API's and evaluation's own sessions read no raw relation
    -- (both roles are NOINHERIT; PostgreSQL 16+ also says so on the membership itself)
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_api') THEN
        IF current_setting('server_version_num')::int >= 160000 THEN
            EXECUTE 'GRANT plx_sql_internal TO plx_api WITH INHERIT FALSE, SET TRUE';
            EXECUTE 'GRANT plx_page_internal TO plx_api WITH INHERIT FALSE, SET TRUE';
        ELSE
            GRANT plx_sql_internal TO plx_api;
            GRANT plx_page_internal TO plx_api;
        END IF;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_eval') THEN
        IF current_setting('server_version_num')::int >= 160000 THEN
            EXECUTE 'GRANT plx_sql_internal TO plx_eval WITH INHERIT FALSE, SET TRUE';
        ELSE
            GRANT plx_sql_internal TO plx_eval;
        END IF;
    END IF;
END
$$;
DO $$
DECLARE
    rel text;
BEGIN
    IF to_regnamespace('biz_sql') IS NOT NULL THEN
        GRANT USAGE ON SCHEMA biz_sql TO plx_sql_internal;
    END IF;
    IF to_regnamespace('biz_page') IS NOT NULL THEN
        GRANT USAGE ON SCHEMA biz_page TO plx_page_internal;
    END IF;
    FOREACH rel IN ARRAY ARRAY['records', 'record_links', 'record_types', 'view_state'] LOOP
        IF to_regclass('biz_sql.' || rel) IS NOT NULL THEN
            EXECUTE format('REVOKE ALL ON biz_sql.%I FROM plx_sql_reader', rel);
            EXECUTE format('GRANT SELECT ON biz_sql.%I TO plx_sql_internal', rel);
        END IF;
        IF to_regclass('biz_page.' || rel) IS NOT NULL THEN
            EXECUTE format('REVOKE ALL ON biz_page.%I FROM plx_page_reader', rel);
            EXECUTE format('GRANT SELECT ON biz_page.%I TO plx_page_internal', rel);
        END IF;
    END LOOP;
END
$$;
