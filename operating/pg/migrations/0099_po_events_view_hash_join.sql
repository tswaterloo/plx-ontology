-- 0099_po_events_view_hash_join: /api/po/mine, /lifecycle and /pipeline took 15 s (503) with the 0097 view.
-- Cause: `e.handle = ANY(f.handles)` is not a hashable join; the planner (estimating 1 row) ran a
-- nested loop of every reading against every pushed-down email (3,566 x 8,220 = 29M compares, 11 s on
-- the live 12-02 data). The handles are now unnested (distinct per reading) and joined by equality,
-- which hashes (same 594 rows, 0.16 s). Same rows, same reader gating: the inner emails view is read
-- with the reader's settings exactly as before. No index is needed or built; this only replaces a view.
-- Undo: re-run 0097_po_events_view_index.sql.
DO $migration$
BEGIN
    IF to_regclass('biz_sql.emails') IS NOT NULL AND to_regclass('assist.po_events') IS NOT NULL THEN
        EXECUTE 'CREATE OR REPLACE VIEW biz_sql.po_events WITH (security_barrier) AS SELECT f.message_key, ev.n, ev.item->>''po'' AS po_handle, ev.item->>''kind'' AS kind, (ev.item->>''date'')::date AS event_date, coalesce(ev.item->>''eta_means'', '''') AS eta_means, coalesce(ev.item->>''supplier_ref'', '''') AS supplier_ref, coalesce(ev.item->>''carrier'', '''') AS carrier, coalesce(ev.item->>''tracking'', '''') AS tracking, coalesce(ev.item->>''bol'', '''') AS bol, coalesce(ev.item->>''invoice_number'', '''') AS invoice_number, ev.item->>''amount'' AS amount, coalesce(ev.item->>''currency'', '''') AS currency, ev.item->>''quote'' AS quote, coalesce(ev.item->>''where'', ''message'') AS cited_in, coalesce(ev.item->>''attachment'', '''') AS attachment, coalesce(ev.item->>''attachment_handle'', '''') AS attachment_handle, coalesce(ev.item->>''confidence'', '''') AS confidence, f.said_at, e.handle, e.mailbox, e.sender, e.subject, ''{}''::text[] AS withheld FROM assist.po_events f CROSS JOIN LATERAL jsonb_array_elements(f.events) WITH ORDINALITY ev(item, n) CROSS JOIN LATERAL (SELECT DISTINCT u AS handle FROM unnest(f.handles) u) h JOIN biz_sql.emails e ON e.handle = h.handle AND e.handle = ANY(ARRAY(SELECT DISTINCT unnest(handles) FROM assist.po_events WHERE status = ''ok'')) WHERE f.status = ''ok''';
        REVOKE ALL ON biz_sql.po_events FROM PUBLIC;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_sql_reader') THEN
            GRANT SELECT ON biz_sql.po_events TO plx_sql_reader;
        END IF;
    END IF;
END
$migration$;
