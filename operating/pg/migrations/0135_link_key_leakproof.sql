-- 0135_link_key_leakproof: 0134's plx_ops.link_key LEAKPROOF (as 0113's record_keys), so a
-- reader's filter ``link_key(<column>) = ANY(...)`` on a guarded (``security_barrier``) source
-- view runs before the guard and reads the expression index over the stored column
-- (``operating.rel_rows``: a Rel* row's links found from the raw rows) instead of every row the
-- guard admits. It raises no error that depends on a cell: constant patterns, NULL in, NULL
-- out, no cast or lookup.
-- Needs a superuser: anyone else fails loudly rather than recording it as applied (the test
-- databases of a non-superuser role skip it, as 0113; the filters are then slower, same rows).
-- Undo: ALTER FUNCTION plx_ops.link_key(text) NOT LEAKPROOF.

DO $$
BEGIN
    IF NOT (SELECT rolsuper FROM pg_catalog.pg_roles WHERE rolname = current_user) THEN
        RAISE EXCEPTION '0135_link_key_leakproof needs a superuser (LEAKPROOF)';
    END IF;
END
$$;

ALTER FUNCTION plx_ops.link_key(text) LEAKPROOF;
