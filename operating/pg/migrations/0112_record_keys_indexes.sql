-- pg_migrate: autocommit
-- pg_migrate: require-relation biz.emails
-- 0112_record_keys_indexes: the GIN indexes over 0111's plx_ops.record_keys(records) on the
-- communications tables, so a record's mail, attachments, files, chats and meetings are found
-- by the record at any data version (``records`` keep the version they were linked at).
-- CONCURRENTLY (reads and the refresh's writes go on). Sizes as the ``records`` GIN indexes
-- (one key per link). Fresh databases without biz.emails skip here; business_comms and
-- generic_records.ensure_indexes make the same from operating/pg/comms_indexes.py.
-- Undo: DROP INDEX CONCURRENTLY biz.<table>_record_keys_idx (each).
CREATE INDEX CONCURRENTLY IF NOT EXISTS emails_record_keys_idx
    ON biz.emails USING gin (plx_ops.record_keys(records));
CREATE INDEX CONCURRENTLY IF NOT EXISTS attachments_record_keys_idx
    ON biz.attachments USING gin (plx_ops.record_keys(records));
CREATE INDEX CONCURRENTLY IF NOT EXISTS sharepoint_files_record_keys_idx
    ON biz.sharepoint_files USING gin (plx_ops.record_keys(records));
CREATE INDEX CONCURRENTLY IF NOT EXISTS teams_messages_record_keys_idx
    ON biz.teams_messages USING gin (plx_ops.record_keys(records));
CREATE INDEX CONCURRENTLY IF NOT EXISTS meetings_record_keys_idx
    ON biz.meetings USING gin (plx_ops.record_keys(records));
CREATE INDEX CONCURRENTLY IF NOT EXISTS meeting_transcripts_record_keys_idx
    ON biz.meeting_transcripts USING gin (plx_ops.record_keys(records));
