-- 0103_eval_read_grants: grant SELECT to the read-only full eval role (plx_eval) on the
-- party identity tables (biz.parties, biz.party_members) and the newer Assist tables
-- (assist.matter_places, assist.person_profiles, assist.person_work, assist.findings_feed,
-- assist.matter_items, assist.matters_heartbeat) that evals.watch.needs / operating.needs_rank
-- read on the standby. Matches 0078_page_items_read_grants.sql: plx_api gets NOTHING new here.
-- Additive: read grants to plx_eval only; no view, value or row changes.
-- Undo: REVOKE SELECT ON biz.parties, biz.party_members, assist.matter_places,
--   assist.person_profiles, assist.person_work, assist.findings_feed, assist.matter_items,
--   assist.matters_heartbeat FROM plx_eval.
DO $migration$
DECLARE
  rel text;
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_eval') THEN
    FOREACH rel IN ARRAY ARRAY[
      'biz.parties',
      'biz.party_members',
      'assist.matter_places',
      'assist.person_profiles',
      'assist.person_work',
      'assist.findings_feed',
      'assist.matter_items',
      'assist.matters_heartbeat'
    ] LOOP
      IF to_regclass(rel) IS NOT NULL THEN
        EXECUTE format('GRANT SELECT ON %s TO plx_eval', rel);
      END IF;
    END LOOP;
  END IF;
END
$migration$;
