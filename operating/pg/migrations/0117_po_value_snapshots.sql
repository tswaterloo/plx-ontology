-- 0117_po_value_snapshots: change-tracked PO value snapshots going forward from
-- biz.purchase_orders. Sage clears a PO's outstanding amount when closed, so closed Sage POs
-- that predate this table hold NULL total (history before the earliest snapshot_date is not
-- stated). Going forward, every PO with a stated total is captured when first seen and whenever
-- its total, currency, basis, status, record class or access class changes.
--
-- Permissions: each snapshot row carries an append-only access_class (biz.access_classes)
-- strictly folding the source purchase_orders row's access_class AND every col_class marking
-- or need on the snapshotted columns, plus ai_ok. Guarded views biz_sql.po_value_snapshots
-- (plx_sql_reader, ai_only=true) and biz_page.po_value_snapshots (plx_page_reader,
-- ai_only=false) are built via door.view_ddl. Reader roles have all direct grants revoked.
CREATE TABLE IF NOT EXISTS biz.po_value_snapshots (
    snapshot_date  date    NOT NULL,
    po_handle      text    NOT NULL,
    po_number      text,
    supplier       text,
    vendor_number  text,
    status         text,
    total          numeric NOT NULL,
    total_currency text    NOT NULL,
    total_basis    text,
    source_systems text,
    record_class   text    NOT NULL,
    access_class   integer NOT NULL,
    col_class      integer NOT NULL DEFAULT 0,
    ai_ok          boolean NOT NULL DEFAULT true,
    handle         text    NOT NULL,
    PRIMARY KEY (snapshot_date, po_handle)
);

CREATE INDEX IF NOT EXISTS po_value_snapshots_po_date
    ON biz.po_value_snapshots (po_handle, snapshot_date DESC);

CREATE INDEX IF NOT EXISTS po_value_snapshots_date
    ON biz.po_value_snapshots (snapshot_date);

REVOKE ALL ON biz.po_value_snapshots FROM PUBLIC;

DO $$
DECLARE
    r text;
BEGIN
    FOREACH r IN ARRAY ARRAY[
        'plx_api', 'plx_eval', 'plx_sql_reader', 'plx_page_reader',
        'plx_sql_internal', 'plx_page_internal', 'plx_rls_reader'
    ] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
            EXECUTE format('REVOKE ALL ON biz.po_value_snapshots FROM %I', r);
        END IF;
    END LOOP;
END $$;
