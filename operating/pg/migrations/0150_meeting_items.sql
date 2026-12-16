-- 0150_meeting_items: what recorded meetings settled (owner decision 2026-12-16; operating/
-- meeting_followup.py reads each Teams transcript once with a model, operating/pg/meeting_notes.py
-- publishes it). assist.meeting_items: one row per summary sentence, decision, action item, open
-- question and risk of a meeting, each with its exact quote, its citation (the transcript line), the
-- action's owner (and how it is known: speaker, named, unassigned), due date and linked records, and
-- the capture handle of the transcript it came from (handle: its provenance) and the meeting's
-- markings. A side table keyed by meeting and item: no comms view changes, no fingerprint moves.
-- Every reader role's grant is revoked (an item quotes its meeting): people read the items only
-- through <guarded>.meeting_notes, which shows an item only with the transcript row of its handle
-- that the reader's own guarded meeting_transcripts view shows (made by the follow-up cycle and by
-- the transcripts view's swap, operating/pg/sql_views.py); plx_eval (agents and the nightly
-- scoring) selects assist.meeting_items_eval only: no hr- or pii-marked meeting's item.
-- embedding: the item's words (text, quote, meeting title) embedded by the
-- search's own embedder (operating.search.models.default_embedder, embed_model its name), so a
-- question in other words finds the item by meaning through the same view.
-- Undo: DROP VIEW IF EXISTS biz_sql.meeting_notes; DROP VIEW assist.meeting_items_eval; DROP TABLE
-- assist.meeting_items.
CREATE EXTENSION IF NOT EXISTS vector;
CREATE SCHEMA IF NOT EXISTS assist;
CREATE TABLE IF NOT EXISTS assist.meeting_items (meeting_id text NOT NULL, item_id text NOT NULL, handle text NOT NULL CHECK (handle LIKE 'meeting-transcript://%'), kind text NOT NULL CHECK (kind IN ('summary', 'decision', 'action', 'question', 'risk')), text text NOT NULL CHECK (text <> ''), quote text, cite text NOT NULL, said_by text, owner_name text, owner_address text, owner_basis text CHECK (owner_basis IN ('speaker', 'named', 'unassigned')), due date, records text[] NOT NULL DEFAULT '{}', status text, meeting_title text, meeting_start timestamptz, markings text[] NOT NULL DEFAULT '{meeting}', model text NOT NULL DEFAULT '', digest text NOT NULL DEFAULT '', rows_digest text NOT NULL, embed_model text, embedding halfvec, read_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (meeting_id, item_id));
CREATE INDEX IF NOT EXISTS meeting_items_handle ON assist.meeting_items (handle);
CREATE INDEX IF NOT EXISTS meeting_items_words ON assist.meeting_items USING gin (to_tsvector('english', coalesce(text, '') || ' ' || coalesce(quote, '') || ' ' || coalesce(meeting_title, '')));
REVOKE ALL ON assist.meeting_items FROM PUBLIC;
-- what agents and the nightly scoring (plx_eval) read: every item but an hr- or pii-marked
-- meeting's (pay, HR and personal matters are read by full readers only, through the door)
CREATE OR REPLACE VIEW assist.meeting_items_eval AS SELECT meeting_id, item_id, handle, kind, text, quote, cite, said_by, owner_name, owner_address, owner_basis, due, records, status, meeting_title, meeting_start, markings, model, read_at FROM assist.meeting_items WHERE NOT (markings && ARRAY['hr', 'pii']);
REVOKE ALL ON assist.meeting_items_eval FROM PUBLIC;
DO $migration$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_api') THEN
        REVOKE ALL ON assist.meeting_items FROM plx_api;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_sql_reader') THEN
        REVOKE ALL ON assist.meeting_items FROM plx_sql_reader;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_eval') THEN
        REVOKE ALL ON assist.meeting_items FROM plx_eval;
        GRANT USAGE ON SCHEMA assist TO plx_eval;
        GRANT SELECT ON assist.meeting_items_eval TO plx_eval;
    END IF;
END
$migration$;
