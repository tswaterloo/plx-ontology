\set ON_ERROR_STOP 1
-- services off the agent account, 12-10: tier roles (NOLOGIN) and one login per service OS user (peer auth,
-- existing `local all all peer` line). Additive only: nothing revoked from anyone.
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='plx_svc_reader') THEN
    CREATE ROLE plx_svc_reader NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS; END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='plx_jobs_writer') THEN
    CREATE ROLE plx_jobs_writer NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS; END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='plx_jobq_rw') THEN
    CREATE ROLE plx_jobq_rw NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS; END IF;
END $$;
GRANT plx_sql_reader, pg_monitor TO plx_svc_reader;
GRANT plx_svc_reader TO plx_jobs_writer;
DO $$ DECLARE u text; BEGIN
  FOREACH u IN ARRAY ARRAY['plx-ops','plx-jobs','plx-ingest','plx-spark-ops','plx-backup'] LOOP
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname=u) THEN
      EXECUTE format('CREATE ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS INHERIT CONNECTION LIMIT 64', u);
    END IF;
  END LOOP; END $$;
GRANT plx_svc_reader TO "plx-ops";
GRANT plx_svc_reader TO "plx-jobs";
