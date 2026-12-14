-- 0124_alerts_rules_retired: the fixed-threshold alert rules (operating.pg.alerts' Rule
-- declarations: late, due, undated, price, margin, demand, reply-owed ... with their day
-- counts, shares and word patterns) are retired (owner 12-08/12-09: no hardcoded definitions;
-- what deserves an alert is the model's judgement, operating.alert_judge, rule model_alert).
-- Their rows were never re-checked again once their runner stopped, so an "open" one would
-- read as current: they go, with their runs. The person's guarded view of shared rule alerts
-- (biz_page.alerts, its run view and alert_held) had no reader left (the model's alerts are
-- private to their person and read through operating.pg.alerts.read): dropped.
-- The judge's own rows (rule model_alert) are untouched.
-- Undo: the rule code is in git history before this migration; re-running it refills the rows.
DELETE FROM biz.alerts WHERE rule <> 'model_alert';
DELETE FROM biz.alert_runs WHERE rule <> 'model_alert';
DROP VIEW IF EXISTS biz_page.alerts;
DROP VIEW IF EXISTS biz_page.alert_runs;
DROP FUNCTION IF EXISTS biz_page.alert_held(text, text, text[], text, text[], text[]);
