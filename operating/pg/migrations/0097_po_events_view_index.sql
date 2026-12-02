-- 0097_po_events_view_index: push po_events email handle lookup through the security_barrier
-- view onto emails_ship_handle_idx1 via a constant InitPlan handle array (cuts /api/po/mine and
-- /api/po/pipeline from >15s seq-scan timeouts to <200ms index scans with identical reader gating).
-- Undo: re-run 0096_po_events.sql view DDL.
DO $migration$
BEGIN
    IF to_regclass('biz_sql.emails') IS NOT NULL THEN
        EXECUTE 'CREATE OR REPLACE VIEW biz_sql.po_events WITH (security_barrier) AS SELECT f.message_key, ev.n, ev.item->>''po'' AS po_handle, ev.item->>''kind'' AS kind, (ev.item->>''date'')::date AS event_date, coalesce(ev.item->>''eta_means'', '''') AS eta_means, coalesce(ev.item->>''supplier_ref'', '''') AS supplier_ref, coalesce(ev.item->>''carrier'', '''') AS carrier, coalesce(ev.item->>''tracking'', '''') AS tracking, coalesce(ev.item->>''bol'', '''') AS bol, coalesce(ev.item->>''invoice_number'', '''') AS invoice_number, ev.item->>''amount'' AS amount, coalesce(ev.item->>''currency'', '''') AS currency, ev.item->>''quote'' AS quote, coalesce(ev.item->>''where'', ''message'') AS cited_in, coalesce(ev.item->>''attachment'', '''') AS attachment, coalesce(ev.item->>''attachment_handle'', '''') AS attachment_handle, coalesce(ev.item->>''confidence'', '''') AS confidence, f.said_at, e.handle, e.mailbox, e.sender, e.subject, ''{}''::text[] AS withheld FROM assist.po_events f CROSS JOIN LATERAL jsonb_array_elements(f.events) WITH ORDINALITY ev(item, n) JOIN biz_sql.emails e ON e.handle = ANY(f.handles) AND e.handle = ANY(ARRAY(SELECT DISTINCT unnest(handles) FROM assist.po_events WHERE status = ''ok'')) WHERE f.status = ''ok''';
        REVOKE ALL ON biz_sql.po_events FROM PUBLIC;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_sql_reader') THEN
            GRANT SELECT ON biz_sql.po_events TO plx_sql_reader;
        END IF;
    END IF;
END
$migration$;
