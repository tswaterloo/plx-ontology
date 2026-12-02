-- 0101_assist_matter_places: where each open Assist matter sits on its owner's Needs you, as the
-- matters cycle placed it (operating/needs_rank.py: group, learned weight, step, reasons in words,
-- who asked), and each person's learned acting profile (horizon, shares). The cycle computes them
-- with its own access; the API (plx_api), which 0062/0063 keep off the readings, actions, matters
-- and parties, reads only these results. No sealed text is stored here (no summary, quote or plan
-- words): reasons are counts, dates and names. Additive.
CREATE TABLE IF NOT EXISTS assist.matter_places (matter_id text PRIMARY KEY, owner_person text NOT NULL, grp text NOT NULL CHECK (grp IN ('now', 'waiting', 'later', 'older', 'recurring')), score double precision NOT NULL DEFAULT 0, step text NOT NULL DEFAULT '', reasons jsonb NOT NULL DEFAULT '[]', asker_name text NOT NULL DEFAULT '', placed_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS matter_places_owner ON assist.matter_places (owner_person);
CREATE TABLE IF NOT EXISTS assist.person_profiles (person text PRIMARY KEY, horizon_s double precision, horizon_basis text NOT NULL DEFAULT '', asks integer NOT NULL DEFAULT 0, acted integer NOT NULL DEFAULT 0, manager text, by_asker jsonb NOT NULL DEFAULT '{}', by_class jsonb NOT NULL DEFAULT '{}', at timestamptz NOT NULL DEFAULT now());
DO $api$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_api') THEN GRANT SELECT ON assist.matter_places, assist.person_profiles TO plx_api; END IF; END $api$;
