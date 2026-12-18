-- 0155_company_picture: the company picture (owner Option C, 2026-12-17;
-- devloop/DECISIONS/company-picture-1217.md; operating/company_picture.py folds it,
-- operating/pg/picture_views.py serves it). A side schema of its own: no comms view, no
-- business table and no fingerprint moves.
-- picture.claims: one dated piece of evidence per source item the fold has taken in (a
--   message's reading, a meeting item, a change of a record a topic already names), keyed by
--   its source (provenance: ``source`` names the door that guards it, ``handles`` the rows of
--   that door, ``source_key`` the reading / item / change), with the staff ids and record ids
--   it names, the topic the model placed it in and, once a later claim ended it, ``ended_by``.
--   The claim's words are its source's own stored reading (read through the source's door,
--   opened as the readings are), never a copy: ``text`` is filled only for a record change (the
--   record's own open fields, plumbing-made) and stays NULL for a restricted source (hr, pii,
--   legal: linked by id only).
-- picture.topics: what the model decided belongs together. Times, ``merged_into`` and
--   ``faded_at`` are plumbing; ``title`` and ``state`` are the model's own words (no kind, no
--   status enum), sealed (operating/crypto/app_seal.py) and shown only to a reader who may read
--   every claim of ``basis`` (the claims they were written from).
-- picture.links: topic to topic, person (staff id) or record (record id; a task is a record),
--   each with the claims it cites and the model's own words for how (``relation``, ``reason``:
--   sealed, written from everything its call saw, so shown to full readers only).
-- picture.ops: every model decision (attach, new, state, end, merge, split, fade, link, leave),
--   append-only, with run, model and why it was refused when the checker refused it.
-- picture.runs: every fold, review and backfill run (status, counts, cost, tokens).
-- picture.marks: each input stream's position (plumbing).
-- Every reader role's grant is revoked: people read the picture only through the guarded views
-- <biz>_sql.picture_* (made by the fold, operating/pg/picture_views.py), whose rows follow the
-- reader's own door over each claim's source; plx_eval (agents and the nightly scoring) may
-- select.
-- Undo: DROP SCHEMA picture CASCADE; DROP FUNCTION IF EXISTS biz_sql.picture_sees(text, text[]);
-- DROP VIEW IF EXISTS biz_sql.picture_claims, biz_sql.picture_topics, biz_sql.picture_links.
CREATE SCHEMA IF NOT EXISTS picture;
CREATE TABLE IF NOT EXISTS picture.claims (claim_id text PRIMARY KEY, source text NOT NULL CHECK (source IN ('emails', 'teams_messages', 'meeting', 'record')), source_key text NOT NULL, handles text[] NOT NULL CHECK (cardinality(handles) > 0), said_at timestamptz NOT NULL, text text, people text[] NOT NULL DEFAULT '{}', records text[] NOT NULL DEFAULT '{}', thread_key text, markings text[] NOT NULL DEFAULT '{}', restricted boolean NOT NULL DEFAULT false, topic_id text, placed_at timestamptz, tries smallint NOT NULL DEFAULT 0, ended_by text, ended_at timestamptz, run_id text NOT NULL, taken_at timestamptz NOT NULL DEFAULT now(), UNIQUE (source, source_key));
CREATE INDEX IF NOT EXISTS claims_topic ON picture.claims (topic_id, said_at);
CREATE INDEX IF NOT EXISTS claims_thread ON picture.claims (thread_key);
CREATE INDEX IF NOT EXISTS claims_records ON picture.claims USING gin (records);
CREATE INDEX IF NOT EXISTS claims_people ON picture.claims USING gin (people);
CREATE INDEX IF NOT EXISTS claims_unplaced ON picture.claims (said_at) WHERE placed_at IS NULL;
CREATE TABLE IF NOT EXISTS picture.topics (topic_id text PRIMARY KEY, opened_at timestamptz NOT NULL, last_evidence_at timestamptz NOT NULL, title text, state text, basis text[] NOT NULL DEFAULT '{}', state_at timestamptz, merged_into text, faded_at timestamptz, reviewed_at timestamptz, run_id text NOT NULL);
CREATE INDEX IF NOT EXISTS topics_live ON picture.topics (last_evidence_at DESC) WHERE merged_into IS NULL AND faded_at IS NULL;
CREATE TABLE IF NOT EXISTS picture.links (link_id text PRIMARY KEY, topic_id text NOT NULL, target_kind text NOT NULL CHECK (target_kind IN ('topic', 'person', 'record')), target text NOT NULL, relation text, reason text, claims text[] NOT NULL DEFAULT '{}', made_at timestamptz NOT NULL DEFAULT now(), ended_at timestamptz, run_id text NOT NULL);
CREATE INDEX IF NOT EXISTS links_topic ON picture.links (topic_id);
CREATE INDEX IF NOT EXISTS links_target ON picture.links (target_kind, target);
CREATE TABLE IF NOT EXISTS picture.ops (op_id text PRIMARY KEY, run_id text NOT NULL, at timestamptz NOT NULL DEFAULT now(), op text NOT NULL, topic_id text, claims text[] NOT NULL DEFAULT '{}', target text, reason text, refused text, model text NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS ops_run ON picture.ops (run_id);
CREATE INDEX IF NOT EXISTS ops_topic ON picture.ops (topic_id, at);
CREATE TABLE IF NOT EXISTS picture.runs (run_id text PRIMARY KEY, kind text NOT NULL CHECK (kind IN ('fold', 'review', 'backfill')), started_at timestamptz NOT NULL, ended_at timestamptz, business_day date NOT NULL, status text NOT NULL, reason text NOT NULL DEFAULT '', model text NOT NULL DEFAULT '', calls integer NOT NULL DEFAULT 0, tokens_in bigint NOT NULL DEFAULT 0, tokens_out bigint NOT NULL DEFAULT 0, cost_usd numeric(12, 6) NOT NULL DEFAULT 0, counts jsonb NOT NULL DEFAULT '{}');
CREATE INDEX IF NOT EXISTS runs_day ON picture.runs (business_day, kind);
CREATE TABLE IF NOT EXISTS picture.marks (stream text PRIMARY KEY, mark text NOT NULL, moved_at timestamptz NOT NULL DEFAULT now());
-- the ops log is append-only (a decision is never edited after the fact)
CREATE OR REPLACE FUNCTION picture.append_only() RETURNS trigger LANGUAGE plpgsql AS $t$
BEGIN
    RAISE EXCEPTION 'picture.ops is append-only';
END
$t$;
DROP TRIGGER IF EXISTS ops_append_only ON picture.ops;
CREATE TRIGGER ops_append_only BEFORE UPDATE OR DELETE ON picture.ops FOR EACH ROW EXECUTE FUNCTION picture.append_only();
REVOKE ALL ON ALL TABLES IN SCHEMA picture FROM PUBLIC;
REVOKE ALL ON SCHEMA picture FROM PUBLIC;
DO $migration$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_api') THEN
        REVOKE ALL ON ALL TABLES IN SCHEMA picture FROM plx_api;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_sql_reader') THEN
        REVOKE ALL ON ALL TABLES IN SCHEMA picture FROM plx_sql_reader;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_eval') THEN
        GRANT USAGE ON SCHEMA picture TO plx_eval;
        GRANT SELECT ON ALL TABLES IN SCHEMA picture TO plx_eval;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_jobs_writer') THEN
        GRANT USAGE ON SCHEMA picture TO plx_jobs_writer;
        GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA picture TO plx_jobs_writer;
    END IF;
END
$migration$;
