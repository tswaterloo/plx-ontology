-- 0096_po_events: a purchase order's lifecycle steps read from its mail (operating/purchasing_events.py).
-- assist.po_events: one model reading per mail message that links to a purchase order (the linker's
-- record links on the mail or an attachment, or a PO number its reading found): the steps it states
-- (sent, acknowledged, eta, shipped, delivered, invoiced), each with its PO row's handle, date, the
-- exact words it was read from and where (the message or an attachment), the events dropped by the
-- checks (why), and a typed status (ok / screened with why / failed with why and attempts).
-- assist.po_event_runs: per run its counts. A side table keyed by message: no comms view changes, no
-- fingerprint moves. Every reader role's grant is revoked (an event quotes its message): readers see
-- the events only through biz_sql.po_events, which shows an event only with a copy of its message
-- the reader's own guarded mail view shows (made here when biz_sql.emails exists, and again by
-- every comms views build and run: operating/purchasing_events.create_view).
-- Undo: DROP VIEW IF EXISTS biz_sql.po_events; DROP TABLE assist.po_events, assist.po_event_runs.
CREATE SCHEMA IF NOT EXISTS assist;
CREATE TABLE IF NOT EXISTS assist.po_events (source text NOT NULL CHECK (source = 'emails'), message_key text NOT NULL, handles text[] NOT NULL CHECK (cardinality(handles) > 0), said_at timestamptz NOT NULL, mailboxes text[] NOT NULL DEFAULT '{}', candidates text[] NOT NULL DEFAULT '{}', events jsonb NOT NULL DEFAULT '[]', dropped jsonb NOT NULL DEFAULT '[]', text_basis text NOT NULL DEFAULT '', read_ver smallint NOT NULL, model text NOT NULL DEFAULT '', status text NOT NULL CHECK (status IN ('ok', 'screened', 'failed')), reason text NOT NULL DEFAULT '', attempts smallint NOT NULL DEFAULT 1, read_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (source, message_key));
CREATE INDEX IF NOT EXISTS po_events_candidates ON assist.po_events USING gin (candidates);
CREATE INDEX IF NOT EXISTS po_events_handles ON assist.po_events USING gin (handles);
CREATE TABLE IF NOT EXISTS assist.po_event_runs (run_at timestamptz PRIMARY KEY, status text NOT NULL, reason text NOT NULL DEFAULT '', counts jsonb NOT NULL DEFAULT '{}', seconds double precision);
REVOKE ALL ON assist.po_events FROM PUBLIC;
REVOKE ALL ON assist.po_event_runs FROM PUBLIC;
DO $migration$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_api') THEN
        REVOKE ALL ON assist.po_events, assist.po_event_runs FROM plx_api;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_sql_reader') THEN
        REVOKE ALL ON assist.po_events, assist.po_event_runs FROM plx_sql_reader;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_eval') THEN
        GRANT SELECT ON assist.po_events, assist.po_event_runs TO plx_eval;
    END IF;
    IF to_regclass('biz_sql.emails') IS NOT NULL THEN
        EXECUTE 'CREATE OR REPLACE VIEW biz_sql.po_events WITH (security_barrier) AS SELECT f.message_key, ev.n, ev.item->>''po'' AS po_handle, ev.item->>''kind'' AS kind, (ev.item->>''date'')::date AS event_date, coalesce(ev.item->>''eta_means'', '''') AS eta_means, coalesce(ev.item->>''supplier_ref'', '''') AS supplier_ref, coalesce(ev.item->>''carrier'', '''') AS carrier, coalesce(ev.item->>''tracking'', '''') AS tracking, coalesce(ev.item->>''bol'', '''') AS bol, coalesce(ev.item->>''invoice_number'', '''') AS invoice_number, ev.item->>''amount'' AS amount, coalesce(ev.item->>''currency'', '''') AS currency, ev.item->>''quote'' AS quote, coalesce(ev.item->>''where'', ''message'') AS cited_in, coalesce(ev.item->>''attachment'', '''') AS attachment, coalesce(ev.item->>''attachment_handle'', '''') AS attachment_handle, coalesce(ev.item->>''confidence'', '''') AS confidence, f.said_at, e.handle, e.mailbox, e.sender, e.subject, ''{}''::text[] AS withheld FROM assist.po_events f CROSS JOIN LATERAL jsonb_array_elements(f.events) WITH ORDINALITY ev(item, n) JOIN biz_sql.emails e ON e.handle = ANY(f.handles) WHERE f.status = ''ok''';
        REVOKE ALL ON biz_sql.po_events FROM PUBLIC;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_sql_reader') THEN
            GRANT SELECT ON biz_sql.po_events TO plx_sql_reader;
        END IF;
    END IF;
END
$migration$;
