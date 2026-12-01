-- 0090_perf_indexes: eliminate full table scans on ontology.applied_owned (10.2M rows,
-- queried by layer on every delta/traverse step) and biz.measure_values (1.68M rows,
-- queried for top-level monthly series on Home KPI cards and Insights measure tiles).
--
-- On a large live database, create them first with CREATE INDEX CONCURRENTLY so writers
-- are never blocked; this migration is then a fast no-op.
DO $$
BEGIN
    IF to_regclass('ontology.applied_owned') IS NOT NULL THEN
        CREATE INDEX IF NOT EXISTS applied_owned_layer_idx
            ON ontology.applied_owned (layer);
    END IF;
    IF to_regclass('biz.measure_values') IS NOT NULL THEN
        CREATE INDEX IF NOT EXISTS measure_values_top_idx
            ON biz.measure_values (measure, version, period)
            WHERE (dims - '_per' - '_part') = '{}'::jsonb;
    END IF;
END
$$;
