-- 0144_po_value_snapshots_object_key: a PO's value history is keyed by the PO's record (its
-- object id), never by the versioned handle of the day (a new version of the record moved
-- po_handle; 12-14/15 live: 15,521 "tracked" handles for 5,969 orders, each new version read
-- as a new PO, and the permission propagation onto history rows joined by po_handle, so the
-- older rows of a re-versioned order no longer followed its access class).
--
-- po_object_id: the PO's record (the stable key); po_version_handle: the versioned handle the
-- snapshot read; po_handle: the order's CURRENT purchase_orders handle (kept current on every
-- history row by each run). Additive only: a table holding rows is re-keyed by
-- ``python3 -m operating.pg.po_value_snapshots rekey --apply`` (backup + verified counts, and
-- its ``--undo``); until then the snapshot run says it waits for it. An empty table (a new
-- database) takes the new key here.
ALTER TABLE biz.po_value_snapshots ADD COLUMN IF NOT EXISTS po_object_id text;
ALTER TABLE biz.po_value_snapshots ADD COLUMN IF NOT EXISTS po_version_handle text;

CREATE INDEX IF NOT EXISTS po_value_snapshots_object_date
    ON biz.po_value_snapshots (po_object_id, snapshot_date DESC);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM biz.po_value_snapshots) AND EXISTS (
        SELECT 1 FROM pg_constraint c JOIN pg_attribute a ON a.attrelid = c.conrelid
         AND a.attnum = ANY (c.conkey)
        WHERE c.conrelid = 'biz.po_value_snapshots'::regclass AND c.contype = 'p'
          AND a.attname = 'po_handle') THEN
        ALTER TABLE biz.po_value_snapshots DROP CONSTRAINT po_value_snapshots_pkey;
        ALTER TABLE biz.po_value_snapshots ALTER COLUMN po_object_id SET NOT NULL;
        ALTER TABLE biz.po_value_snapshots ADD CONSTRAINT po_value_snapshots_pkey
            PRIMARY KEY (snapshot_date, po_object_id);
    END IF;
END $$;
