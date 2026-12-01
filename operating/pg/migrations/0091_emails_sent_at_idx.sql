-- 0091_emails_sent_at_idx: index biz.emails(sent_at DESC) so mail_sent monthly measure
-- and sent_at range queries avoid full table scans over biz.emails (~5.9s -> <50ms).
-- On a large live database, create it first with CREATE INDEX CONCURRENTLY so writers
-- are never blocked; this migration is then a fast no-op.
DO $$
BEGIN
    IF to_regclass('biz.emails') IS NOT NULL THEN
        CREATE INDEX IF NOT EXISTS emails_sent_at_idx
            ON biz.emails (sent_at DESC)
            WHERE sent_at IS NOT NULL;
    END IF;
END
$$;
