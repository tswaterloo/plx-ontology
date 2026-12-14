-- 0132_chunks_embedding_dropped: search.chunks keeps no vector of its own.
-- Since 12-04 the box runs vector_mode 'narrow': every reader and writer of a chunk vector
-- uses search.chunk_vectors (0052), and search.chunks.embedding / embed_model are a stale
-- second copy (12-13: 9.9 of 12.1M rows hold one, ~19 GB; new rows get none). On a database
-- in 'narrow' mode this migration removes what still names them:
--   * the reader_bits triggers on search.chunks and their functions (they read NEW.embedding
--     on every chunk write; the 1-bit table has been off since 11-22 and cannot be refilled
--     without the column, so its switch stays off);
--   * the chunks_embedding_has_model check and any chunks_embedding* vector index;
--   * the two columns (DROP COLUMN is a catalog change: the bytes stay until search.chunks
--     is rewritten, which returns them).
-- A database still in 'chunks' mode (a fresh test database) is left as it is: its readers and
-- writers use the columns. The code checks for the columns before naming them in 'narrow'
-- mode (store.ChunkWriter, card_purge, chunk_vectors.has_inline_vectors, schema_check).
-- The lock on search.chunks is taken with a 5 s lock_timeout: behind a long reader the
-- migration fails (the release keeps serving) and the next deploy tries again.
-- Undo: ALTER TABLE search.chunks ADD COLUMN embedding halfvec(<dim>), ADD COLUMN embed_model
-- text, the check, and the trigger functions and triggers as 0056 + 0057 define them (the
-- dropped values are gone; search.chunk_vectors holds every vector).
DO $migration$
DECLARE
    idx text;
BEGIN
    IF to_regclass('search.chunks') IS NULL OR to_regclass('search.vector_mode') IS NULL THEN
        RETURN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM search.vector_mode WHERE mode = 'narrow') THEN
        RETURN;
    END IF;
    PERFORM set_config('lock_timeout', '5s', true);
    DROP TRIGGER IF EXISTS reader_bits_sync ON search.chunks;
    DROP TRIGGER IF EXISTS reader_bits_drop ON search.chunks;
    DROP TRIGGER IF EXISTS reader_bits_truncate ON search.chunks;
    DROP FUNCTION IF EXISTS search.reader_bits_sync();
    DROP FUNCTION IF EXISTS search.reader_bits_truncate();
    IF to_regclass('search.reader_bits_state') IS NOT NULL THEN
        UPDATE search.reader_bits_state SET ready = false WHERE ready;
    END IF;
    FOR idx IN SELECT indexname FROM pg_indexes
                WHERE schemaname = 'search' AND tablename = 'chunks'
                  AND indexname LIKE 'chunks\_embedding%'
    LOOP
        EXECUTE format('DROP INDEX IF EXISTS search.%I', idx);
    END LOOP;
    ALTER TABLE search.chunks DROP CONSTRAINT IF EXISTS chunks_embedding_has_model;
    ALTER TABLE search.chunks DROP COLUMN IF EXISTS embedding, DROP COLUMN IF EXISTS embed_model;
END
$migration$;
