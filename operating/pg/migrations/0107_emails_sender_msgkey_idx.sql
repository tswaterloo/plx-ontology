-- pg_migrate: autocommit
-- pg_migrate: require-relation biz.emails
-- 0107_emails_sender_msgkey_idx: index biz.emails on lower(sender) and
-- coalesce(message_id, handle) so assist.readings joins and case-insensitive
-- sender lookups avoid full sequential scans (18.1s / 11.8s mean -> <50ms).
-- Built with CREATE INDEX CONCURRENTLY IF NOT EXISTS (outside a transaction block)
-- so live writers and readers on biz.emails are never blocked.
-- Fresh databases without biz.emails skip safely here; business_comms builds
-- the same indexes from operating/pg/comms_indexes.py when creating biz.emails.
CREATE INDEX CONCURRENTLY IF NOT EXISTS emails_lower_sender_idx
    ON biz.emails (lower(sender));

CREATE INDEX CONCURRENTLY IF NOT EXISTS emails_message_key_idx
    ON biz.emails ((coalesce(message_id, handle)));
