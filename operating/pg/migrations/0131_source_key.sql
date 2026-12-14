-- 0131_source_key: a source row's record key, so the Ask can find a source row's mail,
-- attachments and files. The Ask reads each system's own rows (``portal.*``, ``filemaker.*``,
-- ``sage.*``, ``bc.*``, ``mission_control.*``: migration 0128, ``operating.pg.raw_sources``),
-- each with its ``_key``, and the captures (emails, attachments, sharepoint_files, Teams,
-- meetings) name the source rows they are linked to in ``records`` as record handles
-- (``api://public.app_purchase_order/<percent-encoded key JSON>@<version>``,
-- ``bc://<environment>/<company>/<entity set>/<id>@<version>``). Nothing joined the two: a
-- source row had no handle, and a handle no source table name or ``_key`` (live 12-13: five
-- open purchase orders whose required dates are printed only on their PO PDFs, each PDF
-- linked to its order in attachments.records, were never read).
-- ``plx_ops.source_key('<schema>.<table>', _key)`` is the row's version-free record key
-- (``operating.record_handles.record_key`` of its handle), so the keys of the rows asked
-- about, written out as literals in
--   record_keys(records) && ARRAY['<key>', ...]
-- are read by the 0112 GIN indexes over ``plx_ops.record_keys(records)`` (live 12-13: 130
-- open orders' files in 87 ms; the same keys from a subquery: a 40 s scan of 2.26M
-- attachments, the planner having no selectivity for an array it cannot see). The rule, as
-- ``integrations.source_mirror.make_citation`` and the capture stores mint the handles:
-- * a mirror relation (``raw_sources.SYSTEMS``: portal <- public, filemaker <- silver,
--   sage <- sage): ``api://<mirror schema>.<table>/`` and the key JSON percent-encoded as
--   Python's ``quote(key, safe='')`` (every byte but A-Z a-z 0-9 _ . - ~ as %XX);
-- * a capture store's group (``raw_sources.CAPTURES``): its scheme (bc, mc) and ``_key``,
--   which is the handle's path.
-- Any other schema, or a name without a table, is NULL (it names no record); a NULL _key
-- (its key columns withheld from the reader) is NULL. plx.sql refuses a call whose
-- schema is not a source system's before it runs (``ontology_tools_sql_check``).
-- No objects, value or link row changes: no digest moves.
-- It is never applied to a guarded view's own columns, so it needs no LEAKPROOF.
-- Undo: DROP FUNCTION plx_ops.source_key(text, text).

CREATE SCHEMA IF NOT EXISTS plx_ops;
GRANT USAGE ON SCHEMA plx_ops TO PUBLIC;

-- plpgsql: never inlined, one call a row; IMMUTABLE: the rule never reads a table or setting
CREATE OR REPLACE FUNCTION plx_ops.source_key(relation text, key text) RETURNS text
    LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE AS $fn$
DECLARE
    sys text := split_part(relation, '.', 1);
    tab text := substr(relation, length(split_part(relation, '.', 1)) + 2);
    mirror text := CASE split_part(relation, '.', 1)
                       WHEN 'portal' THEN 'public' WHEN 'filemaker' THEN 'silver'
                       WHEN 'sage' THEN 'sage' END;
    raw bytea;
    b int;
    quoted text := '';
BEGIN
    IF tab = '' OR position('.' IN relation) = 0 THEN
        RETURN NULL;
    ELSIF sys = 'bc' THEN
        RETURN 'bc://' || key;
    ELSIF sys = 'mission_control' THEN
        RETURN 'mc://' || key;
    ELSIF mirror IS NULL THEN
        RETURN NULL;
    END IF;
    raw := convert_to(key, 'UTF8');
    FOR i IN 0 .. length(raw) - 1 LOOP
        b := get_byte(raw, i);
        IF b BETWEEN 48 AND 57 OR b BETWEEN 65 AND 90 OR b BETWEEN 97 AND 122
                OR b IN (45, 46, 95, 126) THEN
            quoted := quoted || chr(b);
        ELSE
            quoted := quoted || '%' || upper(lpad(to_hex(b), 2, '0'));
        END IF;
    END LOOP;
    RETURN 'api://' || mirror || '.' || tab || '/' || quoted;
END
$fn$;
GRANT EXECUTE ON FUNCTION plx_ops.source_key(text, text) TO PUBLIC;
