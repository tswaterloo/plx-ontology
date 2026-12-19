-- 0159_view_probes: what each business view's last build read of the other business views
-- (operating/pg/business_views_reads.py, "Probes"). Written by the refresh only, read by its
-- staleness rule (business_views_access.inputs_moved): a view whose read view changed after
-- its build began is rebuilt only when one of these statements, replayed read-only, gives
-- other rows than the digest kept. One row per (view, statement + parameters + binding):
-- views = the business views it names, sql/params/client = the statement as the build ran it,
-- digest/rows = the order-free digest and count of the rows it gave the build.
-- No view table, ontology row or link changes: no fingerprint or digest moves. Readers never
-- read it (its parameters name records, e.g. mail handles, outside any door): every reader
-- role's grant is revoked. Undo: DROP TABLE biz.view_probes.
CREATE TABLE IF NOT EXISTS biz.view_probes (
    view    text NOT NULL,
    key     text NOT NULL,
    views   text[] NOT NULL,
    client  boolean NOT NULL,
    sql     text NOT NULL,
    params  jsonb,
    digest  text NOT NULL,
    rows    bigint NOT NULL,
    PRIMARY KEY (view, key));
REVOKE ALL ON biz.view_probes FROM PUBLIC;
DO $$
DECLARE r text;
BEGIN
    FOREACH r IN ARRAY ARRAY['plx_api', 'plx_svc_reader', 'plx_rls_reader', 'plx_ask_full',
                             'plx_sql_reader', 'plx_eval'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
            EXECUTE format('REVOKE ALL ON biz.view_probes FROM %I', r);
        END IF;
    END LOOP;
END $$;
