-- 0145_item_gate_without_recorded_audiences [migration]: the recorded item audiences
-- (0027: ontology.item_acl_state, ontology.item_audiences) were never written on live (0 rows
-- 12-15; their backfill was never run and only sharepoint-list was ever recordable), so every
-- staff reader's handle already went to the Python gate (``ontology.sq_call``). The two item
-- gates keep exactly their full-reader and owner branch (0054) and answer every other key as
-- ``sq_call`` / ``sq_call_s``, which is what they did with the tables empty: no answer moves.
-- The two tables are dropped. ``ontology.item_audience_rosters`` stays (empty) until every
-- process runs code that no longer reads it (a running plx-ingest of the previous release
-- still queries it when a staff gate is registered; it then finds no roster, as before);
-- devloop/DECISIONS/open-unwired-1215-ui-and-schema.md says when it goes.
--
-- 0063's assist.write_journal is dropped too: never written on live (0 rows; its one writer,
-- operating/assist_sheets.verify, had no caller). The journal of prepared and confirmed writes
-- is the desk's own (``operating.prepared_writes.JOURNAL``), which the nightly Assist score
-- now reads.
-- Undo: re-run 0054's two function bodies, 0027's two tables and 0063's write_journal DDL
-- (every one empty when dropped).

CREATE OR REPLACE FUNCTION ontology.sq_item_gate(fn text, arg text) RETURNS boolean
LANGUAGE plpgsql VOLATILE AS $$
DECLARE
    reader_keys text[];
    reader_rosters text[];
    covered bigint;
    bare text;
BEGIN
    IF arg IS NULL THEN
        RETURN false;   -- the tools' gates deny what is no handle
    END IF;
    SELECT g.keys, g.rosters INTO reader_keys, reader_rosters
      FROM pg_temp.sq_gates g WHERE g.fn = sq_item_gate.fn;
    IF FOUND AND cardinality(reader_keys) = 1
            AND (reader_keys[1] LIKE 'full:%' OR reader_keys[1] LIKE 'owner:%') THEN
        IF split_part(arg, '://', 1) = ANY (ARRAY['graph-mail', 'teams-chat', 'teams-channel',
                'calendar-event', 'planner-task', 'meeting-transcript'])
                AND arg ~ '^[^#]*(#attachment=[^#]*)?$'
                AND arg !~ '^graph-mail://[^/#]+/person/' THEN
            SELECT s.covered_ver INTO covered FROM ontology.people_excluded_state s
             WHERE reader_keys[1] IN ('full:' || s.exclusion, 'owner:' || s.exclusion);
            bare := regexp_replace(arg, '[#&]page=[0-9]+$', '');
            IF covered IS NOT NULL
                    AND EXISTS (SELECT 1 FROM ontology.object_versions v
                                 WHERE v.l1_handle IN (arg, bare) AND v.ver <= covered)
                    AND NOT EXISTS (SELECT 1 FROM ontology.object_versions v
                                     WHERE v.l1_handle IN (arg, bare, split_part(arg, '#', 1))
                                       AND v.ver > covered) THEN
                IF reader_keys[1] LIKE 'owner:%' THEN
                    RETURN true;   -- the owner: the set withholds nothing
                END IF;
                RETURN NOT EXISTS (SELECT 1 FROM ontology.people_excluded_objects e
                    WHERE e.l1_handle IN (arg, bare, split_part(arg, '#', 1)));
            END IF;
        END IF;
        RETURN ontology.sq_call(fn, arg);
    END IF;
    RETURN ontology.sq_call(fn, arg);
END
$$;

CREATE OR REPLACE FUNCTION ontology.sq_item_gate_s(fn text, arg text) RETURNS boolean
LANGUAGE plpgsql VOLATILE AS $$
DECLARE
    gate text;
    first_key text;
    covered bigint;
    bare text;
BEGIN
    IF arg IS NULL THEN
        RETURN false;   -- the tools' gates deny what is no handle
    END IF;
    gate := current_setting('plx_sq.g' || md5(fn), true);
    IF gate IS NULL OR left(gate, length(fn) + 1) IS DISTINCT FROM fn || chr(31) THEN
        RETURN ontology.sq_call_s(fn, arg);   -- none held (or cleared)
    END IF;
    first_key := substr(gate, length(fn) + 2);
    IF first_key LIKE 'full:%' OR first_key LIKE 'owner:%' THEN
        IF split_part(arg, '://', 1) = ANY (ARRAY['graph-mail', 'teams-chat', 'teams-channel',
                'calendar-event', 'planner-task', 'meeting-transcript'])
                AND arg ~ '^[^#]*(#attachment=[^#]*)?$'
                AND arg !~ '^graph-mail://[^/#]+/person/' THEN
            SELECT s.covered_ver INTO covered FROM ontology.people_excluded_state s
             WHERE first_key IN ('full:' || s.exclusion, 'owner:' || s.exclusion);
            bare := regexp_replace(arg, '[#&]page=[0-9]+$', '');
            IF covered IS NOT NULL
                    AND EXISTS (SELECT 1 FROM ontology.object_versions v
                                 WHERE v.l1_handle IN (arg, bare) AND v.ver <= covered)
                    AND NOT EXISTS (SELECT 1 FROM ontology.object_versions v
                                     WHERE v.l1_handle IN (arg, bare, split_part(arg, '#', 1))
                                       AND v.ver > covered) THEN
                IF first_key LIKE 'owner:%' THEN
                    RETURN true;   -- the owner: the set withholds nothing
                END IF;
                RETURN NOT EXISTS (SELECT 1 FROM ontology.people_excluded_objects e
                    WHERE e.l1_handle IN (arg, bare, split_part(arg, '#', 1)));
            END IF;
        END IF;
        RETURN ontology.sq_call_s(fn, arg);
    END IF;
    RETURN ontology.sq_call_s(fn, arg);
END
$$;

DROP TABLE IF EXISTS ontology.item_audiences;
DROP TABLE IF EXISTS ontology.item_acl_state;
DROP TABLE IF EXISTS assist.write_journal;
