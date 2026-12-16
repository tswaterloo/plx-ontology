-- 0142_org_raci_bounds: the RACI store's own bounds (operating/org_raci.py STATUSES and CAPS
-- are these; operating/tests/test_org_raci.py checks the two agree). A row's status is one of
-- the matrix's four words (Stated, Confirmed, Proposed, Open) and every free-text column has a
-- length cap, so an edit or a file can never put an unbounded text into every Ask prompt.
-- Additive constraints: added NOT VALID, then validated (the rows of 0140 hold them).
-- Undo: ALTER TABLE ... DROP CONSTRAINT <name> for each constraint below.
DO $bounds$
DECLARE c record;
BEGIN
  FOR c IN SELECT * FROM (VALUES
    ('raci_rows', 'raci_rows_status', $$status IN ('Stated', 'Confirmed', 'Proposed', 'Open')$$),
    ('raci_rows', 'raci_rows_area_len', 'length(area) <= 200'),
    ('raci_rows', 'raci_rows_screen_len', 'length(screen) <= 200'),
    ('raci_rows', 'raci_rows_action_len', 'length(action) <= 500'),
    ('raci_rows', 'raci_rows_r_len', 'length(r) <= 500'),
    ('raci_rows', 'raci_rows_a_len', 'length(a) <= 500'),
    ('raci_rows', 'raci_rows_c_len', 'length(c) <= 500'),
    ('raci_rows', 'raci_rows_i_len', 'length(i) <= 500'),
    ('raci_rows', 'raci_rows_source_len', 'length(source) <= 1000'),
    ('raci_rows', 'raci_rows_notes_len', 'length(notes) <= 2000'),
    ('raci_versions', 'raci_versions_name_len', 'length(name) <= 300'),
    ('raci_versions', 'raci_versions_source_ref_len', 'length(source_ref) <= 1000'),
    ('raci_versions', 'raci_versions_loaded_by_len', 'length(loaded_by) <= 200'),
    ('raci_people', 'raci_people_cell_len', 'length(cell) <= 500'),
    ('raci_people', 'raci_people_person_name_len', 'length(person_name) <= 200'),
    ('raci_people', 'raci_people_why_len', 'length(why) <= 2000'),
    ('raci_edits', 'raci_edits_cell_len', 'length(cell) <= 500'),
    ('raci_edits', 'raci_edits_before_len', 'length(before) <= 2000'),
    ('raci_edits', 'raci_edits_after_len', 'length(after::text) <= 4000'),
    ('raci_edits', 'raci_edits_author_name_len', 'length(author_name) <= 200'),
    ('raci_edits', 'raci_edits_source_len', 'length(source) <= 500')) AS t(tbl, name, expr)
  LOOP
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = c.name) THEN
      EXECUTE format('ALTER TABLE org.%I ADD CONSTRAINT %I CHECK (%s) NOT VALID',
                     c.tbl, c.name, c.expr);
      EXECUTE format('ALTER TABLE org.%I VALIDATE CONSTRAINT %I', c.tbl, c.name);
    END IF;
  END LOOP;
END $bounds$;
