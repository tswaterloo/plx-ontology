-- 0137_change_feed_links: the link types behind each ``l`` row of the change feed
-- (operating/pg/change_feed.py).
--
-- An ``l`` row says only that a link at a record changed; a consumer that reads some link
-- types and not others (a business view: ``business_views_access.moved_since``) could not
-- tell whether the change was one it read, and rebuilt whole for any link at any record of
-- a type it reads (12-15: stock_history, 1.27M rows, 651 s, for one Product link). Each
-- writer that knows the changed links (a layer's staged apply, a link apply) writes, in the
-- same transaction as the feed row, one row per (cycle, record, link type). A cycle whose
-- ``l`` row has none here (a writer that names records only, a cycle before this table)
-- is read as "any link type" by every consumer: never as no change.
-- Pruned with the feed's cycles (``change_feed.prune``).

CREATE TABLE IF NOT EXISTS ontology.change_feed_links (
    cycle_id  bigint NOT NULL,
    object_id text NOT NULL,
    link_type text NOT NULL,
    PRIMARY KEY (cycle_id, object_id, link_type));
