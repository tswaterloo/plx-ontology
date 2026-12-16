-- 0141_made_store: the one store of everything people and Ask make (OWNER-ASKS 28/29; decision
-- devloop/DECISIONS/one-store-1215.md). Until 12-15 made things lived in four places under the
-- state dir (instruct/files, shared-items/shared.sqlite, ask_docs, assist-docs), none backed up
-- or encrypted. Here, in Postgres (backed up nightly, restore-tested, replicated to the
-- standby), with the code in operating/made_store.py:
--
-- * made.items: one row per made thing (a doc, a sheet, a page, a file), its owner and every id
--   of the owner, where it came from (origin), the Ask answer and chat it was made in, the link
--   access, the co-editing log's counters, the access epoch (moves on every grant/revoke) and
--   its working state (``state``: a living doc with its comments, sealed as content is).
-- * made.versions: every version of an item, its content in ``body`` (bytea: measured 12-15,
--   the 98 Ask files average 37 KB, the largest 168 KB; the 457 Assist documents at most 11 KB),
--   sealed for the record door when PLX_RECORD_SEAL is on (``sealed`` = 1), else as made. A
--   file version keeps the content digest it is served by (``file_id``, /api/instruct/files/<id>)
--   and its file kind, name and media type: what it is served as (one source of truth).
-- * made.access: who an item is shared with and as what (view < comment < edit).
-- * made.updates / segments / heads / marks / figures: the co-editing log of a shared doc or
--   sheet (Yjs updates in order, merged segments and head, named versions, data-bearing figures
--   decided per viewer), as operator_api/shared_items.py kept it in SQLite.
-- * made.comments / notices: comments with @-mentions and the in-app notices they send.
-- * made.upload_events: the upload desk's journal (made files prepared, SharePoint uploads
--   approved and their outcomes), as instruct/uploads.jsonl kept it.
-- * made.migration_runs / migrated: what ``python3 -m operating.made_store migrate`` copied from
--   the old directories, source by source, so a run is verified by count and undone exactly.
--
-- Times are epoch seconds (double precision), as the stores they replace kept them. Additive:
-- a new schema; plx_api reads and writes it, the Assist jobs' plx_jobs_writer keeps the files
-- they make (items, versions, the desk's journal), plx_eval reads it.
-- Undo: DROP SCHEMA made CASCADE (the old directories are kept until the owner confirms).
CREATE SCHEMA IF NOT EXISTS made;

CREATE TABLE IF NOT EXISTS made.items (
    item_id text PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('doc', 'sheet', 'page', 'file')),
    title text NOT NULL,
    owner_key text NOT NULL,
    owner_name text NOT NULL DEFAULT '',
    owner_ids text NOT NULL DEFAULT '[]',
    origin text NOT NULL,
    answer_id text,
    thread text,
    link_access text NOT NULL DEFAULT 'off'
        CHECK (link_access IN ('off', 'view', 'comment', 'edit')),
    seq bigint NOT NULL DEFAULT 0,
    bytes bigint NOT NULL DEFAULT 0,
    access_epoch bigint NOT NULL DEFAULT 0,
    current_version integer NOT NULL DEFAULT 0,
    meta text NOT NULL DEFAULT '{}',
    state bytea,
    state_sealed smallint NOT NULL DEFAULT 0,
    created_at double precision NOT NULL,
    updated_at double precision NOT NULL,
    deleted_at double precision);
CREATE INDEX IF NOT EXISTS items_owner ON made.items (owner_key, updated_at);

CREATE TABLE IF NOT EXISTS made.versions (
    item_id text NOT NULL REFERENCES made.items ON DELETE CASCADE,
    n integer NOT NULL,
    file_id text,
    name text NOT NULL,
    kind text NOT NULL DEFAULT '',
    media text NOT NULL DEFAULT '',
    size bigint NOT NULL,
    sha256 text NOT NULL,
    body bytea NOT NULL,
    sealed smallint NOT NULL DEFAULT 0,
    made_by text NOT NULL,
    made_by_name text NOT NULL DEFAULT '',
    source text NOT NULL,
    label text,
    at double precision NOT NULL,
    PRIMARY KEY (item_id, n));
CREATE INDEX IF NOT EXISTS versions_file ON made.versions (file_id) WHERE file_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS made.access (
    item_id text NOT NULL REFERENCES made.items ON DELETE CASCADE,
    person_key text NOT NULL,
    email text,
    name text,
    oid text,
    role text NOT NULL CHECK (role IN ('view', 'comment', 'edit')),
    granted_by text NOT NULL,
    granted_at double precision NOT NULL,
    revoked_at double precision,
    PRIMARY KEY (item_id, person_key));
CREATE INDEX IF NOT EXISTS access_person ON made.access (person_key);
CREATE INDEX IF NOT EXISTS access_email ON made.access (email);

CREATE TABLE IF NOT EXISTS made.updates (
    item_id text NOT NULL REFERENCES made.items ON DELETE CASCADE,
    seq bigint NOT NULL,
    at double precision NOT NULL,
    author_key text NOT NULL,
    author_name text NOT NULL,
    data bytea NOT NULL,
    sealed smallint NOT NULL DEFAULT 0,
    PRIMARY KEY (item_id, seq));

CREATE TABLE IF NOT EXISTS made.segments (
    item_id text NOT NULL REFERENCES made.items ON DELETE CASCADE,
    seq_from bigint NOT NULL,
    seq_to bigint NOT NULL,
    at_to double precision NOT NULL,
    authors text NOT NULL,
    updates integer NOT NULL,
    data bytea NOT NULL,
    sealed smallint NOT NULL DEFAULT 0,
    PRIMARY KEY (item_id, seq_to));

CREATE TABLE IF NOT EXISTS made.heads (
    item_id text PRIMARY KEY REFERENCES made.items ON DELETE CASCADE,
    seq bigint NOT NULL,
    data bytea NOT NULL,
    sealed smallint NOT NULL DEFAULT 0);

CREATE TABLE IF NOT EXISTS made.marks (
    item_id text NOT NULL REFERENCES made.items ON DELETE CASCADE,
    seq bigint NOT NULL,
    label text NOT NULL,
    author_key text NOT NULL,
    author_name text NOT NULL,
    at double precision NOT NULL,
    PRIMARY KEY (item_id, seq, label));

CREATE TABLE IF NOT EXISTS made.figures (
    item_id text NOT NULL REFERENCES made.items ON DELETE CASCADE,
    figure_id text NOT NULL,
    answer_id text NOT NULL,
    answer_owner text NOT NULL,
    part text NOT NULL,
    payload text NOT NULL,
    added_by text NOT NULL,
    added_at double precision NOT NULL,
    PRIMARY KEY (item_id, figure_id));

CREATE TABLE IF NOT EXISTS made.comments (
    id text PRIMARY KEY,
    item_id text NOT NULL REFERENCES made.items ON DELETE CASCADE,
    parent_id text,
    anchor text,
    author_key text NOT NULL,
    author_name text NOT NULL,
    body text NOT NULL,
    mentions text NOT NULL DEFAULT '[]',
    created_at double precision NOT NULL,
    edited_at double precision,
    resolved_at double precision,
    deleted_at double precision);
CREATE INDEX IF NOT EXISTS comments_item ON made.comments (item_id, created_at);

CREATE TABLE IF NOT EXISTS made.notices (
    id text PRIMARY KEY,
    recipient_key text NOT NULL,
    recipient_email text,
    item_id text NOT NULL REFERENCES made.items ON DELETE CASCADE,
    comment_id text,
    kind text NOT NULL,
    actor_name text NOT NULL,
    snippet text NOT NULL,
    created_at double precision NOT NULL,
    read_at double precision);
CREATE INDEX IF NOT EXISTS notices_recipient ON made.notices (recipient_key, created_at);

-- the upload desk's journal (operating.instruct_files.UploadDesk: a made file prepared for a
-- reader, an upload to SharePoint approved, its outcome), one row per event in order, as
-- instruct/uploads.jsonl kept it
CREATE TABLE IF NOT EXISTS made.upload_events (
    seq bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    event text NOT NULL,
    upload_id text,
    reader text,
    file_id text,
    item_id text,
    row text NOT NULL);
CREATE INDEX IF NOT EXISTS upload_events_reader ON made.upload_events (reader, event, seq);
CREATE INDEX IF NOT EXISTS upload_events_upload ON made.upload_events (upload_id);

CREATE TABLE IF NOT EXISTS made.migration_runs (
    run_id text PRIMARY KEY,
    started_at double precision NOT NULL,
    finished_at double precision,
    state_dir text NOT NULL,
    counts text NOT NULL DEFAULT '{}',
    undone_at double precision);

CREATE TABLE IF NOT EXISTS made.migrated (
    run_id text NOT NULL REFERENCES made.migration_runs ON DELETE CASCADE,
    source text NOT NULL,
    source_key text NOT NULL,
    item_id text NOT NULL,
    PRIMARY KEY (source, source_key));

DO $grants$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_api') THEN
        GRANT USAGE ON SCHEMA made TO plx_api;
        GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA made TO plx_api;
    END IF;
    -- the Assist jobs keep the documents they prepare and the files they make for a person
    -- (operating.assist_doc_prep, operating.assist_job: plx-assist-*.service's role)
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_jobs_writer') THEN
        GRANT USAGE ON SCHEMA made TO plx_jobs_writer;
        GRANT SELECT, INSERT, UPDATE ON made.items, made.versions, made.upload_events
            TO plx_jobs_writer;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_eval') THEN
        GRANT USAGE ON SCHEMA made TO plx_eval;
        GRANT SELECT ON ALL TABLES IN SCHEMA made TO plx_eval;
    END IF;
END
$grants$;
