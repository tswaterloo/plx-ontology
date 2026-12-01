-- 0089_search_chunks_kind_occurred_at: index-friendly per-kind newest chunk lookup
-- (operating/search/coverage.py). Without it, coverage() scans all 56 GB of search.chunks
-- (~58 s on live data).
--
-- On a large live table, create it first with:
--   CREATE INDEX CONCURRENTLY IF NOT EXISTS chunks_kind_occurred_at
--       ON search.chunks (kind, occurred_at DESC) WHERE occurred_at IS NOT NULL;
-- so the loader is never blocked; this migration is then a no-op. A database holding only
-- the ontology (no search schema) has nothing to index.
DO $$
BEGIN
    IF to_regclass('search.chunks') IS NOT NULL THEN
        CREATE INDEX IF NOT EXISTS chunks_kind_occurred_at
            ON search.chunks (kind, occurred_at DESC) WHERE occurred_at IS NOT NULL;
    END IF;
END
$$;
