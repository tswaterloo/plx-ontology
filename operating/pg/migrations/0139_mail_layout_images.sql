-- 0139_mail_layout_images: which captured mail pictures are part of how a mail looks (signature
-- logos, icons), made once here so the job that fills them (operating/mail_layout.py, a step of
-- plx-mail-links, role plx_jobs_writer) never runs DDL. One row per candidate content digest
-- (an inline picture whose bytes recur in more than one message): its facts, the reading model's
-- verdict (layout | content | unsure; NULL: not judged yet), its why, and the calls tried. Only
-- "layout" is ever left out, and only for inline copies: biz.mail_layout_attached lists the copies
-- of a candidate's bytes someone attached deliberately (not inline), which stay files. The mark
-- table holds the capture row the job read last. Additive (three new tables); readers SELECT, the
-- job role SELECT/INSERT/UPDATE. Undo: DROP TABLE biz.mail_layout_images,
-- biz.mail_layout_attached, biz.mail_layout_state.
CREATE TABLE IF NOT EXISTS biz.mail_layout_images (
    sha256 text PRIMARY KEY,
    content_type text,
    bytes bigint,
    width integer,
    height integer,
    inline_copies integer NOT NULL,
    messages integer NOT NULL,
    conversations integer NOT NULL,
    mailboxes integer NOT NULL,
    senders integer NOT NULL,
    first_at timestamptz,
    last_at timestamptz,
    found_at timestamptz NOT NULL DEFAULT now(),
    verdict text CHECK (verdict IN ('layout', 'content', 'unsure')),
    why text,
    model text,
    judged_at timestamptz,
    attempts integer NOT NULL DEFAULT 0,
    unjudged boolean NOT NULL DEFAULT false);
CREATE INDEX IF NOT EXISTS mail_layout_images_pending ON biz.mail_layout_images (inline_copies DESC)
    WHERE verdict IS NULL AND NOT unjudged;
CREATE TABLE IF NOT EXISTS biz.mail_layout_attached (
    sha256 text NOT NULL,
    attachment_id text NOT NULL,
    PRIMARY KEY (sha256, attachment_id));
CREATE TABLE IF NOT EXISTS biz.mail_layout_state (
    store text PRIMARY KEY,
    last_rowid bigint NOT NULL,
    ran_at timestamptz NOT NULL DEFAULT now(),
    note jsonb NOT NULL DEFAULT '{}'::jsonb);
DO $own$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'postgres') THEN
  ALTER TABLE biz.mail_layout_images OWNER TO postgres;
  ALTER TABLE biz.mail_layout_attached OWNER TO postgres;
  ALTER TABLE biz.mail_layout_state OWNER TO postgres; END IF; END $own$;
REVOKE ALL ON biz.mail_layout_images, biz.mail_layout_attached, biz.mail_layout_state FROM PUBLIC;
DO $grant$ DECLARE r text; BEGIN
  FOREACH r IN ARRAY ARRAY['plx_api', 'plx_ask_full', 'plx_eval', 'plx_svc_reader'] LOOP
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
      EXECUTE format('GRANT SELECT ON biz.mail_layout_images, biz.mail_layout_attached, biz.mail_layout_state TO %I', r);
    END IF; END LOOP;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_jobs_writer') THEN
    GRANT USAGE ON SCHEMA biz TO plx_jobs_writer;
    GRANT SELECT, INSERT, UPDATE ON biz.mail_layout_images, biz.mail_layout_attached, biz.mail_layout_state TO plx_jobs_writer;
  END IF; END $grant$;
