\set ON_ERROR_STOP 1
SET lock_timeout = '3s';
-- services off the agent account, 12-10 (coordinator decision): service logins read biz (read only).
GRANT USAGE ON SCHEMA biz TO plx_svc_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA biz TO plx_svc_reader;
-- tables the builds create later (as the agent role today, as postgres for ones moved)
-- run with: psql -v agent_role=<handover.json agent_role> -f this file
ALTER DEFAULT PRIVILEGES FOR ROLE :"agent_role" IN SCHEMA biz GRANT SELECT ON TABLES TO plx_svc_reader;
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA biz GRANT SELECT ON TABLES TO plx_svc_reader;
-- numbers-check reads biz.measure_values on the standby as plx_eval (operating/numbers_check.py DEFAULT_DSN)
GRANT SELECT ON biz.measure_values TO plx_eval, plx_svc_reader;
