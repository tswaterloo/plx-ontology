-- 0109_link_marks_dirty: the link types a write changed, kept by Postgres itself, so a
-- refresh of the kept link slice (operating/pg/link_marks.py) recomputes only those types
-- instead of reading all of ontology.link_rows.
--
-- Why: after the Portal step B1 train of 2026-12-05 (458,508 link rows copied, all of 17 new
-- link types in the DEFAULT partition) the full rebuild took 1,713.6 s, 81% of the 35-minute
-- window, though the 484 other link types had not changed. Every further train paid the same.
--
-- How (one definition: the database records what it wrote, no caller declares anything):
--   * ontology.link_marks_dirty: an append-only log, one row per (statement, link type) that
--     inserted, updated or deleted link rows (``link_type``), or one row with link_type NULL
--     for a write the log cannot attribute to types (a TRUNCATE, a write straight to a
--     partition). Append-only: no two writers ever wait on one row.
--   * statement-level triggers with transition tables on ontology.link_rows (one per event:
--     Postgres allows a transition table on a one-event trigger only). A statement on the
--     parent fires these and no partition's statement trigger; its transition tables hold
--     the rows of every partition it touched. A statement with no rows logs nothing.
--   * a statement trigger on every partition: fires only for a statement that names the
--     partition itself, which logs NULL (every type), so such a write is never missed.
--   * a delta layer whose links the kept slice already carried (``link_marks.fold_layer``:
--     folded in, or counted into a running build's catch-up) takes its own rows off the log
--     (``link_marks_carried``), in its own transaction.
--   * a build that keeps the slice takes off the rows it started from (``seq`` up to the one
--     it read at its start); one that failed after counting layers in logs NULL.
-- A refresh rebuilds only the logged types when nothing else moved (link_marks.py,
-- ``_incremental_plan``: its marks code and SQL functions, its gated schemes, the set of
-- partitions and files, every trigger present, no NULL row); otherwise in full.
--
-- Cost: a statement on link_rows keeps its rows in a transition table (memory, then a temp
-- file) and reads their link types once; a statement on a partition or a TRUNCATE adds one
-- row. Installed under the delta layers' lock (hashtext('ontology_delta')) with a bounded
-- lock_timeout, as 0108 is. The NULL row logged here makes the first refresh a full one.
--
-- Undo: python3 -m operating.pg.link_marks undo (link_marks.UNDO_SQL drops all of this).

CREATE TABLE IF NOT EXISTS ontology.link_marks_dirty (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    link_type text,                       -- NULL: every link type
    xid xid8 NOT NULL DEFAULT pg_current_xact_id(),
    noted_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS link_marks_dirty_xid ON ontology.link_marks_dirty (xid);

ALTER TABLE ontology.link_marks_state ADD COLUMN IF NOT EXISTS basis text;
ALTER TABLE ontology.link_marks_state ADD COLUMN IF NOT EXISTS leaves text;
ALTER TABLE ontology.link_marks_build ADD COLUMN IF NOT EXISTS mode text;
ALTER TABLE ontology.link_marks_build ADD COLUMN IF NOT EXISTS touched integer;
ALTER TABLE ontology.link_marks_build ADD COLUMN IF NOT EXISTS full_why text;
ALTER TABLE ontology.link_marks_build ADD COLUMN IF NOT EXISTS dirty_upto bigint;

CREATE OR REPLACE FUNCTION ontology.link_marks_note_types() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, ontology AS $f$
BEGIN
    IF TG_OP = 'INSERT' THEN
        INSERT INTO ontology.link_marks_dirty (link_type)
        SELECT DISTINCT link_type FROM lm_new;
    ELSIF TG_OP = 'DELETE' THEN
        INSERT INTO ontology.link_marks_dirty (link_type)
        SELECT DISTINCT link_type FROM lm_old;
    ELSE
        INSERT INTO ontology.link_marks_dirty (link_type)
        SELECT link_type FROM lm_old UNION SELECT link_type FROM lm_new;
    END IF;
    RETURN NULL;
END
$f$;

CREATE OR REPLACE FUNCTION ontology.link_marks_note_all() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, ontology AS $f$
BEGIN
    INSERT INTO ontology.link_marks_dirty (link_type) VALUES (NULL);
    RETURN NULL;
END
$f$;

-- Every type unattributed (link_marks._drop_work: a build that counted delta layers into its
-- catch-up and then failed; those layers took their own rows off the log).
CREATE OR REPLACE FUNCTION ontology.link_marks_note_unattributed() RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, ontology AS $f$
    INSERT INTO ontology.link_marks_dirty (link_type) VALUES (NULL)
$f$;

-- A delta layer's links carried by the kept slice (link_marks.fold_layer): its own typed log
-- rows taken off, in its own transaction (SECURITY DEFINER: the layer's role needs no grant).
CREATE OR REPLACE FUNCTION ontology.link_marks_carried() RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, ontology AS $f$
DECLARE
    n bigint;
BEGIN
    -- typed rows only: a NULL row this transaction logged (a dead build's catch-up lost,
    -- link_marks._drop_work from the layer's own layer_start) stays
    DELETE FROM ontology.link_marks_dirty
     WHERE xid = pg_current_xact_id_if_assigned() AND link_type IS NOT NULL;
    GET DIAGNOSTICS n = ROW_COUNT;
    RETURN n;
END
$f$;

-- The triggers on ontology.link_rows and every partition missing one (none: no lock taken);
-- how many it installed. A partitioned parent gets the typed triggers, each partition the
-- catch-all; a plain table the typed triggers and the TRUNCATE one.
CREATE OR REPLACE FUNCTION ontology.link_marks_ensure_dirty_triggers() RETURNS integer
LANGUAGE plpgsql VOLATILE AS $f$
DECLARE
    parent oid;
    rel oid;
    spec record;
    installed integer := 0;
BEGIN
    IF to_regclass('ontology.link_rows') IS NULL
       OR to_regclass('ontology.link_marks_dirty') IS NULL THEN
        RETURN 0;
    END IF;
    parent := 'ontology.link_rows'::regclass;
    FOR spec IN
        SELECT * FROM (VALUES
            ('link_marks_dirty_ins', 'AFTER INSERT', 'REFERENCING NEW TABLE AS lm_new',
             'link_marks_note_types'),
            ('link_marks_dirty_upd', 'AFTER UPDATE',
             'REFERENCING OLD TABLE AS lm_old NEW TABLE AS lm_new', 'link_marks_note_types'),
            ('link_marks_dirty_del', 'AFTER DELETE', 'REFERENCING OLD TABLE AS lm_old',
             'link_marks_note_types'),
            ('link_marks_dirty_trunc', 'AFTER TRUNCATE', '', 'link_marks_note_all')
        ) v(name, event, referencing, fn)
    LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_trigger t WHERE t.tgrelid = parent
                       AND t.tgname = spec.name AND NOT t.tgisinternal
                       AND t.tgenabled IN ('O', 'A')) THEN
            EXECUTE format('CREATE OR REPLACE TRIGGER %I %s ON ontology.link_rows %s '
                           'FOR EACH STATEMENT EXECUTE FUNCTION ontology.%I()',
                           spec.name, spec.event, spec.referencing, spec.fn);
            installed := installed + 1;
        END IF;
    END LOOP;
    FOR rel IN
        SELECT l FROM ontology.link_marks_leaf_set() l
        WHERE l <> parent
          AND NOT EXISTS (SELECT 1 FROM pg_trigger t WHERE t.tgrelid = l
                          AND t.tgname = 'link_marks_dirty_leaf' AND NOT t.tgisinternal
                          AND t.tgenabled IN ('O', 'A'))
        ORDER BY l
    LOOP
        EXECUTE format('CREATE OR REPLACE TRIGGER link_marks_dirty_leaf '
                       'AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON %s '
                       'FOR EACH STATEMENT EXECUTE FUNCTION ontology.link_marks_note_all()',
                       rel::regclass);
        installed := installed + 1;
    END LOOP;
    RETURN installed;
END
$f$;

DO $install$
BEGIN
    IF to_regclass('ontology.link_rows') IS NULL THEN
        RETURN;
    END IF;
    SET LOCAL lock_timeout = '30s';
    PERFORM pg_advisory_xact_lock(hashtext('ontology_delta'));
    PERFORM ontology.link_marks_ensure_dirty_triggers();
    -- what link_rows held before the log began is not in it: the first refresh is full
    INSERT INTO ontology.link_marks_dirty (link_type) VALUES (NULL);
END
$install$;

DO $grants$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_api') THEN
        GRANT SELECT ON ontology.link_marks_dirty TO plx_api;
    END IF;
END
$grants$;
