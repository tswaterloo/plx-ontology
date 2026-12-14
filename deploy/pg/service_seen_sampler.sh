#!/bin/bash
# services off the agent account, 12-10: every 2 s, the statement class (first word) and target object of every
# running statement, per application_name and login, counted in plx_admin.stmt_seen. Names only:
# the regex keeps the command word and one relation name, never literals. Sampling: statements
# shorter than 2 s may be missed (the DDL event trigger catches every DDL). Ends after 24 h
# (RuntimeMaxSec) and then drops the DDL trigger (ExecStopPost).
q="INSERT INTO plx_admin.stmt_seen AS s (app, login, cmd, object)
SELECT coalesce(nullif(application_name,''),'?'), usename,
       upper(coalesce(substring(query from '^\s*(\w+)'), '?')),
       coalesce(lower(substring(query from '(?i)(?:insert\s+into|update|delete\s+from|copy|truncate(?:\s+table)?|from|alter\s+table|create\s+(?:unlogged\s+)?table(?:\s+if\s+not\s+exists)?)\s+\"?([a-z_][a-z0-9_]*\.[a-z_\"][a-z0-9_\"]*)')), '-')
FROM pg_stat_activity
WHERE state = 'active' AND pid <> pg_backend_pid() AND backend_type = 'client backend' AND datname = 'plx'
GROUP BY 1,2,3,4
ON CONFLICT (app, login, cmd, object) DO UPDATE SET n = s.n + 1, last_at = now();"
printf '%s\n\\watch 2\n' "$q" | exec runuser -u postgres -- psql -XAtq -d plx >/dev/null 2>>/var/lib/plx-svc-move/pg/seen-sampler.err
