-- 0115_assist_job_origin_guard: the API role may not choose a job's origin beyond "person".
-- 0082's guard let plx_api append a ``requested`` row with ANY origin, so a direct-DB caller could mark its own
-- job ``test`` and hide it. This only TIGHTENS that guard: a plx_api insert may carry origin NULL or 'person'.
-- Every 0082 rule is kept as it was: append-only (no UPDATE, no DELETE) and plx_api appends only
-- requested, stop, decided, prepared (so never an ``origin`` row). ``workflow`` and ``test`` come from the worker.
-- Idempotent. Undo: restore 0082's job_log_guard() body.
CREATE OR REPLACE FUNCTION assist.job_log_guard() RETURNS trigger LANGUAGE plpgsql AS $t$
BEGIN
  IF TG_OP <> 'INSERT' THEN RAISE EXCEPTION 'assist.job_log is append-only'; END IF;
  IF current_user = 'plx_api' AND NEW.what NOT IN ('requested','stop','decided','prepared') THEN
    RAISE EXCEPTION 'the API may only append what the person does (%)', NEW.what;
  END IF;
  IF current_user = 'plx_api' AND NEW.origin IS NOT NULL AND NEW.origin <> 'person' THEN
    RAISE EXCEPTION 'the API may only state a person as a job''s origin (%)', NEW.origin;
  END IF;
  RETURN NEW;
END $t$;
DROP TRIGGER IF EXISTS job_log_guard ON assist.job_log;
CREATE TRIGGER job_log_guard BEFORE INSERT OR UPDATE OR DELETE ON assist.job_log
  FOR EACH ROW EXECUTE FUNCTION assist.job_log_guard();
