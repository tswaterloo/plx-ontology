-- 0104_assist_work_types: what each read message is about, in the company's workflow vocabulary
-- (operating/workflows.json), as a model read it from the message's own reading (assist.readings:
-- the summary of the whole text and the act it asks for). One row per reading (source, message_key),
-- written by operating/work_types.py; it replaces the keyword families workflows.json held. Read by
-- the routine miner (operating/assist_routines.py) and the replay/roster's per-role workflow scoring.
-- No text is stored here: a key, a work type id, the model and when. Additive; plx_api SELECT so a
-- served routine can name the kind of work it is about.
CREATE TABLE IF NOT EXISTS assist.work_types (source text NOT NULL, message_key text NOT NULL, work_type text NOT NULL, model text NOT NULL, ver smallint NOT NULL, read_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (source, message_key));
REVOKE ALL ON assist.work_types FROM PUBLIC;
DO $api$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_api') THEN GRANT SELECT ON assist.work_types TO plx_api; END IF; END $api$;
