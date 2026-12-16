-- 0147_history_requests_eval_read: plx_eval reads biz.page_requests (the queue of pages asked for
-- and not yet built). The resident History builder (operator_api/history_resident.py) runs on a
-- Spark through spark_run.sh, which reads the Spark's hot standby as plx_eval; its first read
-- each loop is the History tabs people asked for (``requested_sql``: biz.page_requests). 0064
-- revoked every privilege on page_requests from plx_eval, so every shard failed with
-- "InsufficientPrivilege: permission denied for table page_requests" in a loop, wrote no file
-- and no sweep marker, plx-history-pull failed every 10 minutes, and no History tab was
-- rebuilt since the 11-24 fill (output_late:record_history, record_history_stale: 49 stale
-- since 11-24). plx_eval already reads biz.page_items (the stored histories) on the standby;
-- page_requests holds only (page_kind, page_key, requested_at), no business value. Read only:
-- plx_eval's transactions stay read-only (deploy/pg/plx_eval_role.sql) and the standby takes
-- no write; the builders' delete of a served request stays the box's (record_history pull).
-- No business view, value or link row changes: no print moves.
-- Undo: REVOKE SELECT ON biz.page_requests FROM plx_eval.
DO $migration$
BEGIN
    IF to_regclass('biz.page_requests') IS NULL
            OR NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_eval') THEN
        RETURN;
    END IF;
    GRANT USAGE ON SCHEMA biz TO plx_eval;
    GRANT SELECT ON biz.page_requests TO plx_eval;
END
$migration$;
