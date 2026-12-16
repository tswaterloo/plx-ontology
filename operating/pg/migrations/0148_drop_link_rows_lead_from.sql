-- 0148_drop_link_rows_lead_from [migration] (storage-arch-1215, S4): drop the partial index
-- ``ontology.link_rows_lead_from`` (0013, 0017: an object's current lead links in link id
-- order) and its 13 partition indexes, 2.66 GB on /data. Measured 12-11..12-16: 0 scans of
-- every partition's index on the primary and 0 on the s7d3d standby, where the other reads
-- run. Its reader was the build steps' per-object lead read; the in-place steps read a link
-- type's leads in one batch by ``link_rows_by_type`` (ontology/pg_step_inplace.py), and a
-- per-object read is still served by ``link_rows_from`` (from_object, link_type).
-- Lock: ACCESS EXCLUSIVE on ontology.link_rows and its partitions for the catalog change
-- only (milliseconds, no scan, no WAL of note); lock_timeout makes a busy table fail this
-- migration instead of queueing every link reader behind it: run it again in a quiet minute.
-- Undo: CREATE INDEX link_rows_lead_from ON ontology.link_rows (from_object, link_id COLLATE
-- "C") WHERE tier = 'lead' AND superseded_at IS NULL (~80 s a build, SHARE lock: writes wait).
SET LOCAL lock_timeout = '3s';
DROP INDEX IF EXISTS ontology.link_rows_lead_from;
