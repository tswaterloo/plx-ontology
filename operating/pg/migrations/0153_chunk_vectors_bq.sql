-- 0153_chunk_vectors_bq: the bit index of search.chunk_vectors (every kind partition): one bit
-- per dimension (the sign), Hamming distance, as 0034 gave search.chunks. With PLX_SEARCH_BQ=1
-- operating/search/retrievers.py (_narrow_inner) and operating/pg/dense.py (_narrow_knn) walk
-- it for narrow_bq_candidates (6x the rows kept, at most 1,000) visible chunks and order them by
-- the stored halfvec's exact cosine. Measured 12-17 on sb4ec (1,417,230 real vectors of every
-- kind, the app's walk, 160 kept): this index 615 MB against 3,870 MB, recall@10 0.995 and
-- recall@160 0.946 at p50 75 / p90 88 ms; the halfvec index 0.968 / 0.948 at 470 / 1,330 ms.
-- The ORDER BY expression must stay this exact expression for the planner.
--
-- On the served database each partition's index is built CONCURRENTLY by hand first
-- (devloop/DECISIONS/open-storage-bq-1216.md), so this only makes the parent index, which
-- adopts them; a fresh or test database builds them here. The halfvec index stays until the
-- switch is on and verified; its drop is a step of its own.
DO $$
DECLARE
    dim integer;
BEGIN
    SELECT a.atttypmod INTO dim FROM pg_attribute a
     WHERE a.attrelid = to_regclass('search.chunk_vectors') AND a.attname = 'embedding'
       AND NOT a.attisdropped;
    IF dim IS NOT NULL AND dim > 0 AND to_regclass('search.chunk_vectors_bq') IS NULL THEN
        EXECUTE format('CREATE INDEX chunk_vectors_bq ON search.chunk_vectors '
                       'USING hnsw ((binary_quantize(embedding)::bit(%s)) bit_hamming_ops) '
                       'WITH (m = 16, ef_construction = 64)', dim);
    END IF;
END
$$;
