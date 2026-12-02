-- 0102_assist_person_work: each person's work by record type, as the matters cycle counted it
-- (operating/person_work.py: the distinct records they acted on in the last 13 weeks, per type),
-- for Home's starting cards (operator_api/home_fit.py). The cycle reads assist.actions with its own
-- access; the API (plx_api), which 0062/0063 keep off the actions, reads only these counts. No text:
-- a person id, a record type name and a count. Additive.
CREATE TABLE IF NOT EXISTS assist.person_work (person text NOT NULL, record_type text NOT NULL, records integer NOT NULL CHECK (records > 0), window_days integer NOT NULL, counted_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (person, record_type));
REVOKE ALL ON assist.person_work FROM PUBLIC;
DO $api$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_api') THEN GRANT SELECT ON assist.person_work TO plx_api; END IF; END $api$;
