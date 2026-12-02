-- 0095_purchase_orders_pilot: biz.purchase_orders.pilot and biz.purchase_order_lines.pilot
-- exist before a release that reads them is switched in. Deploys apply migrations but never
-- rebuild the views (plx-business-views does, load-gated, up to ~80 min later), and the late
-- lists, alerts, supplier page and PO measures read pilot: without this they error until then.
-- The column is added nullable and backfilled with the earlier rule (held only in BC:
-- source_systems = 'bc'); the next views build fills it with the view's own rule
-- (business_views_supply.pilot_po) and recreates the door views with it in place.
-- The door's guarded views (biz_sql, biz_page) list their columns, so each one over these
-- tables is replaced with pilot appended (CREATE OR REPLACE VIEW may only add columns at the
-- end; the view's options are kept). A view of another shape is left as it is and named in
-- a WARNING (readers read pilot through to_jsonb of the row, NULL = not pilot).
DO $$
DECLARE
    tbl text;
    v record;
    def text;
    opts text;
BEGIN
    PERFORM set_config('lock_timeout', '30s', true);
    IF to_regclass('biz.purchase_orders') IS NOT NULL THEN
        ALTER TABLE biz.purchase_orders ADD COLUMN IF NOT EXISTS pilot boolean;
        UPDATE biz.purchase_orders SET pilot = (coalesce(source_systems, '') = 'bc')
            WHERE pilot IS NULL;
    END IF;
    IF to_regclass('biz.purchase_order_lines') IS NOT NULL THEN
        ALTER TABLE biz.purchase_order_lines ADD COLUMN IF NOT EXISTS pilot boolean;
        IF to_regclass('biz.purchase_orders') IS NOT NULL THEN
            UPDATE biz.purchase_order_lines l SET pilot = p.pilot
                FROM biz.purchase_orders p WHERE p.handle = l.po_handle AND l.pilot IS NULL;
        END IF;
    END IF;
    FOREACH tbl IN ARRAY ARRAY['purchase_orders', 'purchase_order_lines'] LOOP
        IF to_regclass('biz.' || tbl) IS NULL THEN
            CONTINUE;
        END IF;
        FOR v IN
            SELECT DISTINCT dc.oid, dn.nspname, dc.relname, dc.reloptions
            FROM pg_depend d
            JOIN pg_rewrite r ON r.oid = d.objid
            JOIN pg_class dc ON dc.oid = r.ev_class
            JOIN pg_namespace dn ON dn.oid = dc.relnamespace
            WHERE d.refobjid = ('biz.' || tbl)::regclass AND dc.relkind = 'v'
              AND dc.oid <> d.refobjid
        LOOP
            IF EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = v.oid
                       AND attname = 'pilot' AND NOT attisdropped) THEN
                CONTINUE;
            END IF;
            def := pg_get_viewdef(v.oid);
            IF position(E'\n   FROM biz.' || tbl || ' t' IN def) = 0
               OR position(' AS withheld' IN def) = 0 OR position('GROUP BY' IN def) > 0 THEN
                RAISE WARNING '0095: view %.% not of the door shape; pilot not added', v.nspname, v.relname;
                CONTINUE;
            END IF;
            def := regexp_replace(rtrim(def, E'; \n'), E'\n   FROM biz\\.' || tbl || ' t',
                                  E',\n    t.pilot\n   FROM biz.' || tbl || ' t');
            opts := coalesce(array_to_string(v.reloptions, ', '), '');
            EXECUTE format('CREATE OR REPLACE VIEW %I.%I %s AS %s', v.nspname, v.relname,
                           CASE WHEN opts = '' THEN '' ELSE 'WITH (' || opts || ')' END, def);
        END LOOP;
    END LOOP;
END
$$;
