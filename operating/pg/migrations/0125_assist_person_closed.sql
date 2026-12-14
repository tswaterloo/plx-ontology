-- 0125_assist_person_closed: assist.person_closed counts each person's done matters per day
-- (America/New_York), kind and recorded done_reason: counts only, no title, quote, sender or
-- handle (the reader decides which reasons are the team's own closes). The Team
-- page's closed counts read it (operator_api/team_view.enrich_from_pg): the API role reads
-- assist.matter_items (open matters only), so its closed counts were 0 once the old proactive
-- inbox's counts were retired (12-10). Additive (a new view); undo: DROP VIEW assist.person_closed.
DO $view$ BEGIN IF to_regclass('assist.matters') IS NOT NULL THEN EXECUTE $q$CREATE OR REPLACE VIEW assist.person_closed AS SELECT m.owner_person, (m.done_at AT TIME ZONE 'America/New_York')::date AS done_on, m.kind, coalesce(m.done_reason, '') AS done_reason, count(*)::bigint AS n FROM assist.matters m WHERE m.state = 'done' AND m.done_at IS NOT NULL GROUP BY 1, 2, 3, 4$q$; END IF; END $view$;
DO $grant$ BEGIN IF to_regclass('assist.person_closed') IS NOT NULL THEN REVOKE ALL ON assist.person_closed FROM PUBLIC; IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_api') THEN GRANT SELECT ON assist.person_closed TO plx_api; END IF; END IF; END $grant$;
