-- 0108_link_marks_deterministic_counter:
-- Replace fragile async pgstat-based ontology.link_marks_counter() (which lagged up to
-- PGSTAT_IDLE_INTERVAL = 10 s and caused a death spiral where layer_start() saw an
-- unflushed counter, un-vouched the 6.57 GB link_marks table, and forced fallback scans)
-- with a deterministic, MVCC-transactional 64-slot sharded statement-trigger counter
-- (ontology.link_marks_write_slots) combined with leaf OID + relfilenode + trigger-presence
-- verification.
--
-- Design guarantees:
--   * 64-row sharded counter table (slot smallint PK 0..63, write_seq bigint, fillfactor=50)
--     eliminates single-row update contention across concurrent link_rows writers and avoids
--     taking any lock on ontology.link_marks_state during DML (no AB-BA deadlock).
--   * Statement-level AFTER INSERT/UPDATE/DELETE/TRUNCATE triggers have zero per-row
--     overhead (fire once per statement, including COPY) and are installed on both the
--     partitioned parent ontology.link_rows and every leaf partition so direct writes to
--     any partition are captured immediately.
--   * MVCC-consistent: concurrent API readers see consistent (link_marks_state.counter,
--     sum(write_seq)) snapshots even while a delta layer is mid-transaction, and rolled-back
--     transactions never un-vouch link_marks.
--   * Fail-closed: if ontology.link_marks_write_slots is missing or has count(*) <> 64, or
--     if ontology.link_rows or any leaf partition lacks an enabled link_marks_bump trigger
--     (e.g. a newly attached or recreated partition), link_marks_counter() returns NULL and
--     link_marks_vouched() returns false until link_marks_ensure_triggers() + refresh().
--   * Safe live rollout: acquires WRITERS_LOCK (hashtext('ontology_delta')) with a bounded
--     30 s lock_timeout before installing triggers and checking pre-0108 vouching so no
--     concurrent delta writer can race the handoff.
--
-- Note on duplicate biz.*_ship_written_xid_idx indexes (live-verified 0 scans, exact
-- duplicates of *_ship_written_xid): NEVER drop them inside this transactional migration
-- (non-concurrent DROP INDEX would take ACCESS EXCLUSIVE locks on live biz.* tables). Drop
-- them online outside a transaction via operating.pg.maintenance:drop_indexes or:
--   DROP INDEX CONCURRENTLY IF EXISTS biz.emails_ship_written_xid_idx;
--   DROP INDEX CONCURRENTLY IF EXISTS biz.attachments_ship_written_xid_idx;
--   DROP INDEX CONCURRENTLY IF EXISTS biz.teams_messages_ship_written_xid_idx;
--   DROP INDEX CONCURRENTLY IF EXISTS biz.sharepoint_files_ship_written_xid_idx;
--   DROP INDEX CONCURRENTLY IF EXISTS biz.meetings_ship_written_xid_idx;
--   DROP INDEX CONCURRENTLY IF EXISTS biz.meeting_transcripts_ship_written_xid_idx;

-- 1a. 64-row sharded counter table (in-page HOT updates via fillfactor = 50).
CREATE TABLE IF NOT EXISTS ontology.link_marks_write_slots (
    slot smallint PRIMARY KEY CHECK (slot BETWEEN 0 AND 63),
    write_seq bigint NOT NULL DEFAULT 0
) WITH (fillfactor = 50);

INSERT INTO ontology.link_marks_write_slots (slot, write_seq)
SELECT g::smallint, 0 FROM generate_series(0, 63) AS g
ON CONFLICT (slot) DO NOTHING;

DO $grants$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_api') THEN
        GRANT SELECT ON ontology.link_marks_write_slots TO plx_api;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_eval') THEN
        GRANT SELECT ON ontology.link_marks_write_slots TO plx_eval;
    END IF;
END
$grants$;

-- 1b. Statement-level trigger function: increments this backend's slot once per statement.
CREATE OR REPLACE FUNCTION ontology.link_marks_bump() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, ontology AS $f$
BEGIN
    UPDATE ontology.link_marks_write_slots
       SET write_seq = write_seq + 1
     WHERE slot = (pg_backend_pid() & 63)::smallint;
    RETURN NULL;
END
$f$;

-- 1c. Idempotently install link_marks_bump on ontology.link_rows and every leaf partition
--     missing an enabled trigger (acquires SHARE ROW EXCLUSIVE only on targets lacking one,
--     in deterministic oid order; zero-lock no-op once installed).
CREATE OR REPLACE FUNCTION ontology.link_marks_ensure_triggers() RETURNS integer
LANGUAGE plpgsql VOLATILE AS $f$
DECLARE
    rel oid;
    installed integer := 0;
BEGIN
    IF to_regclass('ontology.link_rows') IS NULL
       OR to_regclass('ontology.link_marks_write_slots') IS NULL THEN
        RETURN 0;
    END IF;
    FOR rel IN
        SELECT relid FROM (
            SELECT 'ontology.link_rows'::regclass::oid AS relid
            UNION
            SELECT l AS relid FROM ontology.link_marks_leaf_set() l
        ) targets
        WHERE NOT EXISTS (
            SELECT 1 FROM pg_trigger t
            WHERE t.tgrelid = targets.relid
              AND t.tgname = 'link_marks_bump'
              AND NOT t.tgisinternal
              AND t.tgenabled IN ('O', 'A')
        )
        ORDER BY relid
    LOOP
        EXECUTE format(
            'CREATE OR REPLACE TRIGGER link_marks_bump '
            'AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON %s '
            'FOR EACH STATEMENT EXECUTE FUNCTION ontology.link_marks_bump()',
            rel::regclass
        );
        installed := installed + 1;
    END LOOP;
    RETURN installed;
END
$f$;

-- 1d. Serialize against delta writers (WRITERS_LOCK) with a bounded lock_timeout, install
--     triggers, and check whether link_marks was already vouched under the prior counter.
DO $handoff$
DECLARE
    st ontology.link_marks_state;
    old_counter text;
BEGIN
    IF to_regclass('ontology.link_rows') IS NULL
       OR to_regclass('ontology.link_marks_state') IS NULL THEN
        RETURN;
    END IF;
    SET LOCAL lock_timeout = '30s';
    PERFORM pg_advisory_xact_lock(hashtext('ontology_delta'));
    PERFORM ontology.link_marks_ensure_triggers();
    IF to_regprocedure('ontology.link_marks_counter()') IS NOT NULL THEN
        SELECT * INTO st FROM ontology.link_marks_state WHERE one;
        IF FOUND AND st.phase = 'kept'
           AND st.data_version IS NOT DISTINCT FROM ontology.sq_data_version()
           AND st.generation IS NOT DISTINCT FROM ontology.link_marks_generation() THEN
            old_counter := ontology.link_marks_counter();
            IF old_counter IS NOT NULL AND st.counter IS NOT NULL
               AND old_counter = st.counter THEN
                PERFORM set_config('plx.link_marks_0108_carry', '1', true);
            END IF;
        END IF;
    END IF;
END
$handoff$;

-- 1e. Deterministic counter: leaf OIDs + relfilenodes + sum of 64 transactional write slots,
--     fail-closed (NULL) if ontology.link_marks_write_slots lacks all 64 slots or if
--     ontology.link_rows or any leaf partition lacks an enabled link_marks_bump trigger.
--     Zero pgstat / track_counts dependency.
CREATE OR REPLACE FUNCTION ontology.link_marks_counter() RETURNS text
LANGUAGE plpgsql VOLATILE AS $f$
DECLARE
    leaves text;
    seq_val bigint;
    missing_trig boolean;
BEGIN
    IF to_regclass('ontology.link_rows') IS NULL
       OR to_regclass('ontology.link_marks_write_slots') IS NULL THEN
        RETURN NULL;
    END IF;
    SELECT EXISTS (
        SELECT 1
        FROM (
            SELECT 'ontology.link_rows'::regclass::oid AS relid
            UNION
            SELECT l AS relid FROM ontology.link_marks_leaf_set() l
        ) targets
        WHERE NOT EXISTS (
            SELECT 1 FROM pg_trigger t
            WHERE t.tgrelid = targets.relid
              AND t.tgname = 'link_marks_bump'
              AND NOT t.tgisinternal
              AND t.tgenabled IN ('O', 'A')
        )
    ) INTO missing_trig;
    IF missing_trig THEN
        RETURN NULL;
    END IF;

    SELECT string_agg(concat_ws(':', l, c.relfilenode), ',' ORDER BY l)
      INTO leaves
      FROM ontology.link_marks_leaf_set() l
      JOIN pg_class c ON c.oid = l;
    IF leaves IS NULL THEN
        RETURN NULL;
    END IF;

    SELECT CASE WHEN count(*) = 64 THEN sum(write_seq)::bigint ELSE NULL END
      INTO seq_val
      FROM ontology.link_marks_write_slots;
    IF seq_val IS NULL THEN
        RETURN NULL;
    END IF;

    RETURN 'det:' || leaves || '|' || seq_val::text;
END
$f$;

-- 1f. Carry forward an already-vouched live link_marks_state seamlessly so deploy does not
--     invalidate a healthy kept table.
DO $carry$
BEGIN
    IF current_setting('plx.link_marks_0108_carry', true) = '1' THEN
        UPDATE ontology.link_marks_state
           SET counter = ontology.link_marks_counter()
         WHERE one AND phase = 'kept';
    END IF;
END
$carry$;
