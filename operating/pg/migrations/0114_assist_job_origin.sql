-- 0114_assist_job_origin: where an Assist job came from is a stored fact, not a guess from its words.
-- A job's ``requested`` row now carries ``origin``: person (a person in the app, including a staged
-- upload), workflow (a schedule, an event or run-on-demand), test (a test or smoke run). NULL is unknown
-- and is shown as unknown; no row is guessed. Replaces a regex over job text that hid "test" jobs.
-- The log stays strictly append-only (0082's guard is untouched: no UPDATE, no DELETE). A job logged before
-- origins were kept gets ONE appended ``origin`` row; the fold reads the request row's origin, else the
-- newest ``origin`` row's.
-- Backfill, safe to rerun (a job that already has an origin row, or an origin on its request, gets none):
--   * the two smoke jobs known to be tests, by id (data, said by the owner);
--   * a request that names a workflow_id was made by the workflow code that writes that key: workflow;
--   * a request with from_item was made through the app's job request (the only writer of that key): person.
-- Every other existing job stays NULL (unknown).
-- Undo: DELETE the origin rows (as owner, with the trigger off), ALTER TABLE assist.job_log DROP COLUMN origin,
-- and restore 0082's what CHECK.
ALTER TABLE assist.job_log ADD COLUMN IF NOT EXISTS origin text
  CHECK (origin IS NULL OR origin IN ('person','workflow','test'));
ALTER TABLE assist.job_log DROP CONSTRAINT IF EXISTS job_log_what_check;
ALTER TABLE assist.job_log ADD CONSTRAINT job_log_what_check
  CHECK (what IN ('requested','started','step','planned','piece','prepared','decided','stop','stopped',
                  'finished','failed','origin'));

INSERT INTO assist.job_log (job_id, person, what, origin)
SELECT r.job_id, r.person, 'origin',
       CASE WHEN r.job_id IN ('1975a47fde43440fadc3b39d', 'cc3c777dda13442f90c1dadd') THEN 'test'
            WHEN r.detail ? 'workflow_id' THEN 'workflow'
            ELSE 'person' END
  FROM assist.job_log r
 WHERE r.what = 'requested' AND r.origin IS NULL
   AND (r.job_id IN ('1975a47fde43440fadc3b39d', 'cc3c777dda13442f90c1dadd')
        OR r.detail ? 'workflow_id' OR r.detail ? 'from_item')
   AND NOT EXISTS (SELECT 1 FROM assist.job_log o WHERE o.job_id = r.job_id AND o.what = 'origin');
