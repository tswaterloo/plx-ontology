-- 0136_link_candidates: the raw copy rows a Rel* link lookup may name, found by the link-key
-- indexes on the stored columns (``operating.rel_rows``: a hop's lookups). A guarded source
-- view reads a column withheld from some rows through its withholding expression, which no
-- index serves (37 link-key column sets on 12-14: a hop on sage.ar_pjh read every row, p99
-- 2.4 s). ``plx_ops.link_candidates(table, columns, keys...)`` reads the copy's table itself
-- (SECURITY DEFINER, by the ``plx_ops.link_key`` expression indexes) and returns only row
-- keys (``_key``); the caller then reads those rows THROUGH THE READER'S VIEW by ``_key`` and
-- compares their cells as the reader reads them, so a row or cell withheld from the reader
-- names no link (the masking is the view's, unchanged). The keys never reach a reader: it is
-- executable by the repository's own internal read roles only (``plx_sql_internal``,
-- ``plx_page_internal``: the chain's fixed statements), never by the model's or a person's
-- role. ``table`` must be a copy the catalog holds (``raw_store.relations.store_table``);
-- columns are quoted identifiers; up to 4 columns, each matched against its own key array.
-- No objects, values or link rows change: no digest moves.
-- Undo: DROP FUNCTION plx_ops.link_candidates(text, text[], text[], text[], text[], text[]).

CREATE SCHEMA IF NOT EXISTS plx_ops;

CREATE OR REPLACE FUNCTION plx_ops.link_candidates(tbl text, cols text[], k1 text[],
                                                   k2 text[] DEFAULT NULL,
                                                   k3 text[] DEFAULT NULL,
                                                   k4 text[] DEFAULT NULL)
    RETURNS SETOF text LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE
    n int := coalesce(array_length(cols, 1), 0);
    pred text := '';
BEGIN
    IF n < 1 OR n > 4 THEN
        RAISE EXCEPTION 'link_candidates: 1 to 4 columns, not %', n;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM raw_store.relations r WHERE r.store_table = tbl) THEN
        RAISE EXCEPTION 'link_candidates: % is no raw copy', tbl;
    END IF;
    FOR i IN 1 .. n LOOP
        pred := pred || CASE WHEN i > 1 THEN ' AND ' ELSE '' END
                || format('plx_ops.link_key(%I) = ANY($%s)', cols[i], i);
    END LOOP;
    RETURN QUERY EXECUTE format('SELECT DISTINCT _key FROM raw_store.%I WHERE %s', tbl, pred)
        USING k1, k2, k3, k4;
END
$fn$;
REVOKE ALL ON FUNCTION plx_ops.link_candidates(text, text[], text[], text[], text[], text[])
    FROM PUBLIC;
DO $$
DECLARE r text;
BEGIN
    FOREACH r IN ARRAY ARRAY['plx_sql_internal', 'plx_page_internal'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
            EXECUTE format('GRANT EXECUTE ON FUNCTION plx_ops.link_candidates(text, text[], '
                           'text[], text[], text[], text[]) TO %I', r);
        END IF;
    END LOOP;
END
$$;
