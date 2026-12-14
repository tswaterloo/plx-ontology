-- 0134_link_key: the lookup key of a declared link pair's cell, so a Rel* row's links are
-- found in the source systems' own rows (``operating.rel_rows``) instead of the Rel* mirror
-- rows of ``records`` / ``record_links`` / ``lineage`` (owner 12-14: those copies go).
-- ``plx_ops.link_key(cell)`` is a LOOSE key: upper case, ASCII letters and digits only, a trailing
-- ".0..." and leading zeros dropped. Every compare mode a link pair declares
-- (``ontology.project._compare_norm``: integer_id, text_id, identifier) only trims, cases,
-- removes separators or a whole-number fraction, so a cell and its normalized value share
-- this key: an index on it finds every candidate row. It never decides a link: the rows it
-- finds are read through the reader's door and compared by the projection's own rule.
-- The expression indexes over it on ``raw_store`` (``raw_sources.index_ddl`` /
-- ``python3 -m operating.rel_rows indexes``) serve a reader's filter on a guarded view once
-- 0135 makes it LEAKPROOF. plpgsql: never inlined (the index expression and the reader's
-- filter stay the same call).
-- No objects, values or link rows change: no digest moves.
-- Undo: DROP FUNCTION plx_ops.link_key(text) CASCADE (drops the indexes over it).

CREATE SCHEMA IF NOT EXISTS plx_ops;
GRANT USAGE ON SCHEMA plx_ops TO PUBLIC;

CREATE OR REPLACE FUNCTION plx_ops.link_key(cell text) RETURNS text
    LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE AS $fn$
BEGIN
    RETURN ltrim(upper(regexp_replace(regexp_replace(btrim(cell), '\.0*$', ''),
                                      '[^A-Za-z0-9]', '', 'g')), '0');
END
$fn$;
GRANT EXECUTE ON FUNCTION plx_ops.link_key(text) TO PUBLIC;
