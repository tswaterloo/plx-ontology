\set ON_ERROR_STOP 1
-- services off the agent account, 12-10, 24 h: which service (application_name) runs which statement class on
-- which object. Names only: command tag + object identity, never statement text or values.
CREATE TABLE IF NOT EXISTS plx_admin.ddl_seen (at timestamptz NOT NULL DEFAULT now(),
  app text, login text, run_as text, tag text, object_type text, object text);
CREATE TABLE IF NOT EXISTS plx_admin.stmt_seen (app text, login text, cmd text, object text,
  n bigint NOT NULL DEFAULT 1, first_at timestamptz DEFAULT now(), last_at timestamptz DEFAULT now(),
  PRIMARY KEY (app, login, cmd, object));
CREATE OR REPLACE FUNCTION plx_admin.ddl_seen_note() RETURNS event_trigger
  LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $f$
DECLARE o record;
BEGIN
  FOR o IN SELECT * FROM pg_event_trigger_ddl_commands() LOOP
    INSERT INTO plx_admin.ddl_seen (app, login, run_as, tag, object_type, object)
    VALUES (current_setting('application_name', true), session_user, current_user,
            o.command_tag, o.object_type,
            CASE WHEN o.schema_name LIKE 'pg\_temp%' THEN 'pg_temp.*' ELSE o.object_identity END);
  END LOOP;
EXCEPTION WHEN OTHERS THEN
  RAISE WARNING 'plx_admin.ddl_seen_note: not recorded (%)', SQLERRM;
END $f$;
REVOKE ALL ON FUNCTION plx_admin.ddl_seen_note() FROM PUBLIC;
DROP EVENT TRIGGER IF EXISTS plx_svc_ddl_seen;
CREATE EVENT TRIGGER plx_svc_ddl_seen ON ddl_command_end EXECUTE FUNCTION plx_admin.ddl_seen_note();
