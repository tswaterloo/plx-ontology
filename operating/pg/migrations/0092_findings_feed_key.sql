-- 0092_findings_feed_key: assist.findings_feed gains message_key (appended: a view's columns may only
-- be added at the end). With source it is the reading's row key, which every sealed value of a reading
-- is bound to (operating/crypto/app_seal.py), so the feed's readers (the guarded comms_findings view
-- Ask reads, the Insights fast copy, meeting briefs) open sealed findings in their own statements.
-- A key, no text: no reader learns more than the handles it already reads. Grants unchanged (CREATE OR
-- REPLACE keeps them). Additive view in schema assist only; no biz.* or comms view change.
-- Undo: CREATE OR REPLACE cannot drop a column; DROP VIEW assist.findings_feed CASCADE and re-run 0063's
-- feed statements (the guarded view is re-created by the next business build).
CREATE OR REPLACE VIEW assist.findings_feed AS SELECT source, handles, said_at, from_side, findings, message_key FROM assist.readings WHERE findings <> '[]'::jsonb;
