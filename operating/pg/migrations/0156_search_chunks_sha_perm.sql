-- pg_migrate: autocommit
-- pg_migrate: require-relation search.chunks
-- 0156_search_chunks_sha_perm: the dense walk's permission check answered from an index.
-- The walk (operating/search/retrievers.py, _narrow_inner) takes each nearest vector of the
-- narrow table and joins the chunks holding its text, then applies the reader's predicate
-- (audience_key, markings). Through chunks_content_sha that join read each candidate's
-- 51 GB heap row; a reader who may see a small slice of a kind (a staff member's own mail
-- and attachments) checks tens of thousands of candidates per walk, and those heap reads
-- ran past the walk's statement limit (12-17 replay: 30 of 46 staff questions cancelled,
-- 0 of 10 for a full reader). With the join's columns and the predicate's columns in one
-- index, an all-visible page answers the check from the index alone.
-- Built with CREATE INDEX CONCURRENTLY IF NOT EXISTS (outside a transaction block) so the
-- writers of search.chunks are never blocked; an INVALID leftover of an interrupted build is
-- dropped and built again, and the index must be valid before this is recorded
-- (operating.pg_migrate._run_concurrent_stmt). A database without search.chunks skips it.
CREATE INDEX CONCURRENTLY IF NOT EXISTS chunks_sha_perm
    ON search.chunks (content_sha, kind) INCLUDE (audience_key, markings, chunk_id);
