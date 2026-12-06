-- 0113_record_keys_leakproof: 0111's plx_ops.record_keys LEAKPROOF (as 0051's text[]
-- operators), so a reader's filter ``record_keys(records) && <keys>`` on a guarded
-- (``security_barrier``) view runs before the guard and reads 0112's GIN index instead of
-- every row the guard admits (live 12-06: the same filter without an index read 2.26M
-- attachments in 22 s). It returns the record keys of its argument and raises no error that
-- depends on a row's values: one constant pattern, NULL in, NULL out, no cast or lookup.
-- Needs a superuser: anyone else fails loudly rather than recording it as applied (the test
-- databases of a non-superuser role skip it, as 0051; the filters are then slower, same rows).
-- Undo: ALTER FUNCTION plx_ops.record_keys(text[]) NOT LEAKPROOF.

DO $$
BEGIN
    IF NOT (SELECT rolsuper FROM pg_catalog.pg_roles WHERE rolname = current_user) THEN
        RAISE EXCEPTION '0113_record_keys_leakproof needs a superuser (LEAKPROOF)';
    END IF;
END
$$;

ALTER FUNCTION plx_ops.record_keys(text[]) LEAKPROOF;
