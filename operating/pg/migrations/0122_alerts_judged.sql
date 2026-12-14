-- 0122_alerts_judged: the alert judge's own judgement beside its reason (operating.alert_judge,
-- read by operating.needs_judgement for Home's Needs you): {"when": now|today|soon|later,
-- "title": ..., "evidence": [exact words of the changes it cites]}. Additive; NULL on every
-- rule alert and on model alerts written before it.
ALTER TABLE biz.alerts ADD COLUMN IF NOT EXISTS judged jsonb;
