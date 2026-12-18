-- 0157_search_chunk_bits: each audience unit's own copy of the 1-bit vectors of its texts,
-- so a reader who may see a small part of a kind is ranked over their part only.
--
-- Why (12-17 live, EXPLAIN ANALYZE of the staff walk on the narrow table): the walk takes the
-- bit HNSW of a kind partition in distance order and checks each candidate against the
-- reader's permission predicate only after fetching its vector row; a staff reader holds
-- ~1-5% of mail and attachments, so one walk visited 23,521 (mail) and 23,574 (attachment)
-- candidates, ~104,000 cold random page reads (19.5 s on the vector partitions, 7.2 s on the
-- covering permission index of 0156): 28.3 s and 21.5 s, past the list's 8 s limit in 35 of
-- 46 staff questions. The cost is the candidates the reader may not read, 1 / their share.
--
-- Here one row per (kind, audience unit, text hash, model) holds the text's sign bits; the
-- primary key is the reader's slice in index order (kind, audience_key, ...) with the bits in
-- the index, so a reader's rows of a kind are read from the index alone, ranked by Hamming
-- distance, and the best are checked again with the full vector and the reader's predicate
-- on the chunk row (operating/search/retrievers.py, _kind_slice). A row here only proposes a
-- candidate: a stale or missing row can cost recall, never show a row the reader may not read.
--
-- Kept current by triggers (SECURITY DEFINER, fixed search_path: every writer keeps it current
-- without a grant of its own): a chunk inserted or moved to another unit, kind or text gets
-- the row of its new (kind, unit, hash) when the hash has a vector; the old row goes when no
-- chunk of that (kind, unit, hash) is left; a vector appended gets one row per unit holding
-- its hash; a truncate of either table empties this one and marks every kind unfilled.
-- search.chunk_bits_kinds says per kind whether the fill finished for the partition attached
-- now (its oid): a kind is read from here only then (python3 -m operating.pg.chunk_bits fill).
-- Same readers as search.chunks (plx_api, plx_eval: SELECT), no wider.
-- A database without search.chunks or search.chunk_vectors is left alone.
-- Undo: python3 -m operating.pg.chunk_bits switch off; DROP TRIGGER chunk_bits_chunk_write,
-- chunk_bits_chunk_move, chunk_bits_chunk_drop, chunk_bits_chunk_truncate ON search.chunks; DROP TRIGGER
-- chunk_bits_vector_write, chunk_bits_vector_truncate ON search.chunk_vectors; DROP FUNCTION
-- search.chunk_bits_from_chunk(), search.chunk_bits_from_vector(), search.chunk_bits_empty();
-- DROP TABLE search.chunk_bits, search.chunk_bits_kinds.
DO $migration$
DECLARE
    dim integer;
BEGIN
    IF to_regclass('search.chunks') IS NULL OR to_regclass('search.chunk_vectors') IS NULL THEN
        RETURN;
    END IF;
    SELECT a.atttypmod INTO dim FROM pg_attribute a
     WHERE a.attrelid = 'search.chunk_vectors'::regclass AND a.attname = 'embedding'
       AND NOT a.attisdropped;
    IF dim IS NULL OR dim < 1 THEN
        RAISE EXCEPTION '0157_search_chunk_bits: search.chunk_vectors.embedding has no dimension';
    END IF;
    -- the triggers take a short lock on search.chunks: never wait behind a long writer
    PERFORM set_config('lock_timeout', '10s', true);
    EXECUTE format('CREATE TABLE IF NOT EXISTS search.chunk_bits (
        kind         text NOT NULL,
        audience_key text NOT NULL,
        content_sha  text NOT NULL,
        embed_model  text NOT NULL,
        bits         bit(%s) NOT NULL,
        CONSTRAINT chunk_bits_slice PRIMARY KEY (kind, audience_key, content_sha, embed_model)
            INCLUDE (bits)
    )', dim);
    CREATE TABLE IF NOT EXISTS search.chunk_bits_kinds (
        kind       text PRIMARY KEY,
        part_oid   bigint,
        ready      boolean NOT NULL DEFAULT false,
        fill_after text,
        filled_at  timestamptz,
        changed_at timestamptz NOT NULL DEFAULT now()
    );

    CREATE OR REPLACE FUNCTION search.chunk_bits_from_chunk() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_catalog AS $body$
    BEGIN
        IF TG_OP IN ('UPDATE', 'DELETE') THEN
            DELETE FROM search.chunk_bits b
             WHERE b.kind = OLD.kind AND b.audience_key = OLD.audience_key
               AND b.content_sha = OLD.content_sha
               AND NOT EXISTS (SELECT 1 FROM search.chunks c
                                WHERE c.content_sha = OLD.content_sha AND c.kind = OLD.kind
                                  AND c.audience_key = OLD.audience_key);
        END IF;
        IF TG_OP IN ('INSERT', 'UPDATE') THEN
            INSERT INTO search.chunk_bits (kind, audience_key, content_sha, embed_model, bits)
            SELECT NEW.kind, NEW.audience_key, NEW.content_sha, v.embed_model,
                   binary_quantize(v.embedding)
              FROM search.chunk_vectors v
             WHERE v.kind = NEW.kind AND v.content_sha = NEW.content_sha
            ON CONFLICT DO NOTHING;
        END IF;
        RETURN NULL;
    END
    $body$;

    CREATE OR REPLACE FUNCTION search.chunk_bits_from_vector() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_catalog AS $body$
    BEGIN
        INSERT INTO search.chunk_bits (kind, audience_key, content_sha, embed_model, bits)
        SELECT NEW.kind, c.audience_key, NEW.content_sha, NEW.embed_model,
               binary_quantize(NEW.embedding)
          FROM (SELECT DISTINCT c.audience_key FROM search.chunks c
                 WHERE c.content_sha = NEW.content_sha AND c.kind = NEW.kind) c
        ON CONFLICT DO NOTHING;
        RETURN NULL;
    END
    $body$;

    CREATE OR REPLACE FUNCTION search.chunk_bits_empty() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_catalog AS $body$
    BEGIN
        TRUNCATE search.chunk_bits;
        UPDATE search.chunk_bits_kinds SET ready = false, filled_at = NULL, fill_after = NULL,
               changed_at = now();
        RETURN NULL;
    END
    $body$;

    DROP TRIGGER IF EXISTS chunk_bits_chunk_write ON search.chunks;
    CREATE TRIGGER chunk_bits_chunk_write AFTER INSERT ON search.chunks
        FOR EACH ROW EXECUTE FUNCTION search.chunk_bits_from_chunk();
    -- an update that keeps the kind, unit and hash (text search, dates, links) does nothing
    DROP TRIGGER IF EXISTS chunk_bits_chunk_move ON search.chunks;
    CREATE TRIGGER chunk_bits_chunk_move AFTER UPDATE ON search.chunks
        FOR EACH ROW
        WHEN (OLD.kind IS DISTINCT FROM NEW.kind
              OR OLD.audience_key IS DISTINCT FROM NEW.audience_key
              OR OLD.content_sha IS DISTINCT FROM NEW.content_sha)
        EXECUTE FUNCTION search.chunk_bits_from_chunk();
    DROP TRIGGER IF EXISTS chunk_bits_chunk_drop ON search.chunks;
    CREATE TRIGGER chunk_bits_chunk_drop AFTER DELETE ON search.chunks
        FOR EACH ROW EXECUTE FUNCTION search.chunk_bits_from_chunk();
    DROP TRIGGER IF EXISTS chunk_bits_chunk_truncate ON search.chunks;
    CREATE TRIGGER chunk_bits_chunk_truncate AFTER TRUNCATE ON search.chunks
        FOR EACH STATEMENT EXECUTE FUNCTION search.chunk_bits_empty();
    DROP TRIGGER IF EXISTS chunk_bits_vector_write ON search.chunk_vectors;
    CREATE TRIGGER chunk_bits_vector_write AFTER INSERT ON search.chunk_vectors
        FOR EACH ROW EXECUTE FUNCTION search.chunk_bits_from_vector();
    DROP TRIGGER IF EXISTS chunk_bits_vector_truncate ON search.chunk_vectors;
    CREATE TRIGGER chunk_bits_vector_truncate AFTER TRUNCATE ON search.chunk_vectors
        FOR EACH STATEMENT EXECUTE FUNCTION search.chunk_bits_empty();

    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_api') THEN
        GRANT SELECT ON search.chunk_bits, search.chunk_bits_kinds TO plx_api;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_eval') THEN
        GRANT SELECT ON search.chunk_bits, search.chunk_bits_kinds TO plx_eval;
    END IF;
END
$migration$;
