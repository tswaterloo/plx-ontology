-- 0138_row_hashes: each served business-view row's build hash (operating/pg/row_hashes.py).
--
-- A rebuild staged every row of a view (stock_history: 1.27M) and compared the whole table
-- with the served one: about half of each heavy view's time on the box (12-15). With a
-- hash per served row a rebuild stages only the rows whose hash differs or that are new,
-- and deletes the served rows no build makes any more. A hash is believed only while the
-- served row and its lineage row are the tuples it was written with (their xmin and ctid,
-- kept here): a row any other writer changed is staged and compared again.
-- No reader needs it (it holds hashes and tuple ids, no value; the schema's default grants apply). Undo: DROP TABLE biz.row_hashes (every view is then
-- staged and compared whole on its next build, as before).

CREATE TABLE IF NOT EXISTS biz.row_hashes (
    view         text   NOT NULL,
    handle       text   NOT NULL,
    row_hash     bytea  NOT NULL,
    row_xmin     bigint NOT NULL,
    row_ctid     tid    NOT NULL,
    lineage_xmin bigint NOT NULL,
    lineage_ctid tid    NOT NULL,
    PRIMARY KEY (view, handle));
