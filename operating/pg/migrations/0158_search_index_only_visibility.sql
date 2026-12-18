-- 0158_search_index_only_visibility: autovacuum after every 10,000 rows inserted into
-- search.chunks and search.chunk_bits, so the pages a reader's index-only reads land on
-- stay marked all-visible.
--
-- Why (12-18 live, EXPLAIN (ANALYZE, BUFFERS)): a staff reader's dense list reads each kind
-- through two index-only scans: the count of their rows (search.chunks_kind_audience, 0151)
-- and their slice (search.chunk_bits_slice, 0157). An index-only scan reads the table row
-- itself for each row on a page the visibility map does not mark all-visible. Neither table
-- was vacuumed after its inserts: autovacuum's insert trigger is 20% of the table by default
-- (2.3M rows of chunk_bits, 2.5M of chunks). The mail slice of one reader fetched 989,434
-- table rows for 989,434 index rows (every row the fill had written after the last vacuum);
-- the attachment count of another fetched 91,254 rows from 52,937 pages read cold, 4.2 s of
-- its 4.7 s. Those reads past the 8 s limit cancelled 13 of 53 staff searches' dense lists.
--
-- A vacuum after an insert-only run reads only the pages not yet marked (the visibility map
-- is skipped) and leaves the indexes alone while few rows are dead, so a run every 10,000
-- rows is cheap; chunks' existing dead-row settings (maintenance.AUTOVACUUM_RELOPTIONS) stay.
-- ALTER TABLE ... SET only stores options (no rewrite); it waits at most 10 s for its lock.
-- Undo: ALTER TABLE search.chunks RESET (autovacuum_vacuum_insert_scale_factor,
-- autovacuum_vacuum_insert_threshold); the same for search.chunk_bits.
DO $migration$
BEGIN
    PERFORM set_config('lock_timeout', '10s', true);
    IF to_regclass('search.chunks') IS NOT NULL THEN
        ALTER TABLE search.chunks SET (autovacuum_vacuum_insert_scale_factor = 0,
                                       autovacuum_vacuum_insert_threshold = 10000);
    END IF;
    IF to_regclass('search.chunk_bits') IS NOT NULL THEN
        ALTER TABLE search.chunk_bits SET (autovacuum_vacuum_insert_scale_factor = 0,
                                           autovacuum_vacuum_insert_threshold = 10000);
    END IF;
END
$migration$;
