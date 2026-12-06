-- 0111_record_keys: links matched by record, at any data version.
-- A record handle names a record AND the data version it was read at
-- (``api://public.app_purchase_order/{...}@5a1c29f59e06162d-21992``); a load that re-reads
-- a source moves the version of every record of it (12-05 Portal load: -21992 -> -157421),
-- and the communications tables' ``records`` keep the version they were linked at until
-- their next build (live 12-06: 91,458 of 91,589 Portal PO links in biz.emails at an old
-- version; PO pages lost their linked files). ``plx_ops.record_keys(records)`` is each
-- link's record key (``operating.record_handles.record_key``: the capture store's version
-- tail ``@<16 hex>-<n>`` before the first ``#`` dropped, anything else kept), and a GIN
-- index over it answers ``plx_ops.record_keys(records) && <keys>`` as the ``records`` GIN
-- answers ``records && <handles>``.
-- Marked LEAKPROOF by 0113 (a superuser's), so a reader's filter on a guarded view reads
-- the index too; made here by any role, so every store (and every test database) has it.
-- The indexes over it: 0112 (concurrently); the table build (``business_comms``) and
-- ``generic_records.ensure_indexes`` make the same from ``operating/pg/comms_indexes.py``.
-- Undo: 0112's undo first, then DROP FUNCTION plx_ops.record_keys(text[]).

CREATE SCHEMA IF NOT EXISTS plx_ops;
GRANT USAGE ON SCHEMA plx_ops TO PUBLIC;

-- plpgsql: never inlined, so the index expression and a reader's filter stay this one call
CREATE OR REPLACE FUNCTION plx_ops.record_keys(handles text[]) RETURNS text[]
    LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE AS $fn$
BEGIN
    RETURN ARRAY(SELECT regexp_replace(h, '^([^#]*)@[0-9a-f]{16}-[1-9][0-9]*(#|$)', '\1\2')
                 FROM unnest(handles) WITH ORDINALITY AS u(h, i) ORDER BY i);
END
$fn$;
GRANT EXECUTE ON FUNCTION plx_ops.record_keys(text[]) TO PUBLIC;
