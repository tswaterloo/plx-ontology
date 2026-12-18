-- pg_migrate: autocommit
-- pg_migrate: require-relation search.chunks
-- 0151_search_chunks_kind_audience: a reader's rows of one kind, found by index
-- (operating/search/retrievers.py, _kind_reads / _kind_exact). Without it the dense list
-- walked every kind partition's HNSW for a staff reader, including those they hold no row
-- of, and ran past its statement limit on every staff search (12-16 live: 95 of 95).
-- Built with CREATE INDEX CONCURRENTLY IF NOT EXISTS (outside a transaction block) so the
-- writers of search.chunks (51 GB) are never blocked; an INVALID leftover of an interrupted
-- build is dropped and built again, and the index must be valid before this is recorded
-- (operating.pg_migrate._run_concurrent_stmt). A database without search.chunks skips it.
CREATE INDEX CONCURRENTLY IF NOT EXISTS chunks_kind_audience
    ON search.chunks (kind, audience_key);
