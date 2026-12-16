-- 0146_drop_needs_rank_places [migration]: assist.matter_places and assist.person_profiles
-- (0101) were written by the needs-rank cycle (operating.needs_rank.store), which stopped on
-- 2026-12-09 (live 12-15: 3,424 and 78 rows, every one placed 2026-12-09 14:29 UTC). Nothing
-- reads them any more: the API never called needs_rank.read_places, and the surface-truth
-- audit (evals/watch/surface_truth.py) now samples every open matter instead of trusting the
-- stale groups (an older copy of it checks the table exists first and takes the same path).
-- The writer and reader code are removed with this migration. Derived data only: placement is
-- computed from assist.matters and the person's own acts (needs_rank.place) when it is wanted.
-- Undo: re-run 0101 (the tables come back empty) and 0103's grants on them.

DROP TABLE IF EXISTS assist.matter_places;
DROP TABLE IF EXISTS assist.person_profiles;
