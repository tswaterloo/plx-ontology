-- 0110_measure_stamps: when each measure's stored values (biz.measure_values, contract C3) were
-- last built, one row per measure and version. A build writes only the rows whose value moved
-- and stamps the measure here (operating/pg/measure_values.py ``write``); before it, every
-- build deleted and copied all of a measure's rows to move their as_of, ~1.75M rows about
-- 14 times a day, 370 B of WAL a row (12-05), all of it sent to the standbys. A reader's as_of
-- is the stamp (the page view biz_page.measure_values reads coalesce(stamp, row as_of)); a
-- row's own as_of is when its value was last written. Written by the builder only; no reader
-- role is granted it (the page view reads it as its owner). No view table, ontology row or
-- link changes: no print or digest moves. Undo: DROP TABLE biz.measure_stamps (the builder
-- then writes every row again, as before).
CREATE TABLE IF NOT EXISTS biz.measure_stamps (
    measure text NOT NULL,
    version text NOT NULL,
    as_of   timestamptz NOT NULL,
    PRIMARY KEY (measure, version));
INSERT INTO biz.measure_stamps (measure, version, as_of)
SELECT measure, version, max(as_of) FROM biz.measure_values GROUP BY 1, 2
ON CONFLICT (measure, version) DO NOTHING;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_api') THEN
        REVOKE ALL ON biz.measure_stamps FROM plx_api;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_eval') THEN
        REVOKE ALL ON biz.measure_stamps FROM plx_eval;
    END IF;
END $$;
