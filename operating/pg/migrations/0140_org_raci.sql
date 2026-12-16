-- 0140_org_raci: who does what, as the company's own RACI matrix states it (Luis's matrix,
-- 12-15), kept as one versioned store the Ask, Assist, Needs you, shared work and the Team
-- page read (operating/org_raci.py: the one definition of the current matrix).
--   org.raci_versions: one row per loaded file (its name, kind, digest, as-of date, who loaded
--     it and what the load said); a file whose digest is already loaded is not loaded again.
--   org.raci_rows: the file's rows as written (area, screen, action, R, A, C, I, status,
--     source, notes), per version; row_key is stable across versions (area, screen, action).
--   org.raci_people: who holds each role cell of a version, as the reading model matched the
--     cell to the org chart and the directory (basis 'model', with its why), or nobody (no
--     person_key, the why said); never guessed for an Open row or a cell the matrix marks "?".
--   org.raci_edits: a person's change (author, source, before, after): a row's cell or status,
--     or who holds a role cell. The newest edit of a target decides; the file's later version
--     wins over an edit made before it changed that cell.
-- Append-only: nothing is updated or deleted (a trigger refuses it). The loader runs as the
-- migration's owner (python3 -m operating.org_raci load); the API (plx_api) reads all and
-- appends edits; the eval role reads.
-- Undo: DROP SCHEMA org CASCADE.
CREATE SCHEMA IF NOT EXISTS org;
CREATE TABLE IF NOT EXISTS org.raci_versions (
  version     bigserial PRIMARY KEY,
  name        text NOT NULL,
  kind        text NOT NULL CHECK (kind IN ('csv', 'xlsx')),
  source_ref  text NOT NULL,
  sha256      text NOT NULL UNIQUE,
  as_of       date NOT NULL,
  loaded_by   text NOT NULL,
  said        jsonb NOT NULL DEFAULT '{}'::jsonb,
  loaded_at   timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS org.raci_rows (
  version  bigint NOT NULL REFERENCES org.raci_versions (version),
  row_no   integer NOT NULL,
  row_key  text NOT NULL,
  area     text NOT NULL,
  screen   text NOT NULL,
  action   text NOT NULL,
  r        text NOT NULL,
  a        text NOT NULL,
  c        text NOT NULL,
  i        text NOT NULL,
  status   text NOT NULL,
  source   text NOT NULL,
  notes    text NOT NULL,
  PRIMARY KEY (version, row_no),
  UNIQUE (version, row_key)
);
CREATE TABLE IF NOT EXISTS org.raci_people (
  id           bigserial PRIMARY KEY,
  version      bigint NOT NULL REFERENCES org.raci_versions (version),
  cell         text NOT NULL,
  person_key   text,
  person_name  text,
  basis        text NOT NULL CHECK (basis IN ('model', 'carried', 'none')),
  why          text NOT NULL,
  model        text,
  decided_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS raci_people_version ON org.raci_people (version, cell);
CREATE TABLE IF NOT EXISTS org.raci_edits (
  id           bigserial PRIMARY KEY,
  target       text NOT NULL CHECK (target IN ('row', 'people')),
  row_key      text,
  field        text CHECK (field IN ('r', 'a', 'c', 'i', 'status', 'notes')),
  cell         text,
  before       text,
  after        jsonb NOT NULL,
  author       text NOT NULL,
  author_name  text,
  source       text NOT NULL CHECK (length(btrim(source)) > 0),
  at           timestamptz NOT NULL DEFAULT now(),
  CHECK ((target = 'row' AND row_key IS NOT NULL AND field IS NOT NULL)
         OR (target = 'people' AND cell IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS raci_edits_target ON org.raci_edits (target, row_key, cell, id DESC);
CREATE OR REPLACE FUNCTION org.append_only() RETURNS trigger LANGUAGE plpgsql AS $t$
BEGIN RAISE EXCEPTION '% is append-only', TG_TABLE_NAME; END $t$;
DO $trg$ DECLARE t text; BEGIN
  FOREACH t IN ARRAY ARRAY['raci_versions', 'raci_rows', 'raci_people', 'raci_edits'] LOOP
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON org.%I', t || '_append_only', t);
    EXECUTE format('CREATE TRIGGER %I BEFORE UPDATE OR DELETE ON org.%I FOR EACH ROW '
                   'EXECUTE FUNCTION org.append_only()', t || '_append_only', t);
    EXECUTE format('REVOKE ALL ON org.%I FROM PUBLIC', t);
  END LOOP; END $trg$;
DO $api$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_api') THEN
  GRANT USAGE ON SCHEMA org TO plx_api;
  GRANT SELECT ON org.raci_versions, org.raci_rows, org.raci_people, org.raci_edits TO plx_api;
  GRANT INSERT ON org.raci_edits TO plx_api;
  GRANT USAGE ON SEQUENCE org.raci_edits_id_seq TO plx_api;
END IF; END $api$;
DO $ev$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_eval') THEN
  GRANT USAGE ON SCHEMA org TO plx_eval;
  GRANT SELECT ON org.raci_versions, org.raci_rows, org.raci_people, org.raci_edits TO plx_eval;
END IF; END $ev$;
