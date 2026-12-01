"""The data-protection train's in-database steps on a throwaway database of the test cluster
(isolated-fixture): the text tables' unit column admits exactly the rows the join rule did
and follows every writer; a shipped comms table takes this database's unit ids and its own
write stamp; ``search.chunks``' stamp and delete log; the cells writers refuse a plaintext
write of a declared field while the switch is not off; a generation swap never drops a
column a later step added.
"""
from __future__ import annotations

import json
import os
import unittest
from unittest import mock

from operating.tests import pg_testdb

A, B, C = "mail:a@x.test", "mail:b@x.test", "teams:chat-c"

SCHEMA = f"""
CREATE SCHEMA biz; CREATE SCHEMA ontology; CREATE SCHEMA search;
CREATE TABLE biz.comms_units (unit serial PRIMARY KEY, audience_key text NOT NULL,
  marks text[] NOT NULL, UNIQUE (audience_key, marks));
INSERT INTO biz.comms_units (audience_key, marks) VALUES ('{A}', '{{"[]"}}'), ('{B}', '{{"[]"}}');
CREATE TABLE biz.emails (handle text, unit int, audience_keys text[], rec_marks text[]);
INSERT INTO biz.emails VALUES ('e1', 1, ARRAY['{A}'], '{{"[]"}}'), ('e2', 2, ARRAY['{B}'], '{{"[]"}}');
CREATE TABLE biz.teams_messages (handle text, unit int, audience_keys text[], rec_marks text[]);
CREATE TABLE biz.comm_text (handle text, view text, at timestamptz, field_id bigint,
  part int NOT NULL DEFAULT 0, whole boolean, tsv tsvector);
CREATE UNIQUE INDEX comm_text_key ON biz.comm_text (handle, (coalesce(field_id, 0)), part);
CREATE INDEX comm_text_split ON biz.comm_text (field_id) WHERE (NOT whole);
INSERT INTO biz.comm_text VALUES ('e1', 'emails', now(), 1, 0, true, 'one'),
  ('e2', 'emails', now(), 2, 0, true, 'two'), ('gone', 'emails', now(), NULL, 0, true, '');
CREATE TABLE ontology.objects (object_id text PRIMARY KEY, audience_key text);
CREATE TABLE ontology.text_fields (field_id bigint PRIMARY KEY, object_id text NOT NULL,
  markings text NOT NULL);
CREATE INDEX text_fields_by_object ON ontology.text_fields (object_id);
CREATE TABLE ontology.text_chunks (chunk_id bigint PRIMARY KEY, field_id bigint NOT NULL,
  start int NOT NULL, body bytea NOT NULL);
CREATE INDEX text_chunks_by_field ON ontology.text_chunks (field_id, start);
CREATE TABLE ontology.chunk_words (chunk_id bigint PRIMARY KEY, words tsvector NOT NULL);
CREATE INDEX chunk_words_words ON ontology.chunk_words USING gin (words);
"""


def _objects_sql(n: int) -> str:
    """``n`` objects over 3 audiences and no audience, two fields each (plain and finance),
    two chunks per field, a word row per chunk."""
    return f"""
INSERT INTO ontology.objects SELECT 'o' || i, CASE i % 4 WHEN 0 THEN '{A}' WHEN 1 THEN '{B}'
  WHEN 2 THEN '{C}' ELSE NULL END FROM generate_series(1, {n}) i;
INSERT INTO ontology.text_fields SELECT 2 * i + k, 'o' || i, CASE k WHEN 0 THEN '[]'
  ELSE '["finance"]' END FROM generate_series(1, {n}) i, generate_series(0, 1) k;
INSERT INTO ontology.text_chunks SELECT 2 * f.field_id + j, f.field_id, j * 100, 'x'
  FROM ontology.text_fields f, generate_series(0, 1) j;
INSERT INTO ontology.chunk_words SELECT chunk_id, to_tsvector('simple', 'w' || chunk_id)
  FROM ontology.text_chunks;
"""


@unittest.skipIf(pg_testdb.psycopg is None, "psycopg missing")
class TextUnitsTests(unittest.TestCase):
    def setUp(self) -> None:
        from operating.pg import scratch_db, text_units
        self.tu = text_units
        self.db, dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, self.db)
        self.dsn = scratch_db.superuser_dsn(dsn)
        self.pg = pg_testdb.psycopg.connect(self.dsn, autocommit=True)
        self.addCleanup(self.pg.close)
        if not self.pg.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user"
                               ).fetchone()[0]:
            self.skipTest("no superuser login on the test cluster")
        self.pg.execute(SCHEMA)
        # small ranges: several per table, run side by side
        patch = mock.patch.object(text_units, "RANGE_ROWS", 7)
        patch.start()
        self.addCleanup(patch.stop)
        from operating.pg import wal_budget   # no standby here: never paused

        class _Free:
            def wait(self, **_kw):
                return None
        patch = mock.patch.object(wal_budget.Budget, "for_dsn", lambda *a, **k: _Free())
        patch.start()
        self.addCleanup(patch.stop)
        from operating.pg import business_comms
        patch = mock.patch.object(business_comms, "_disk_guard", lambda *a, **k: None)
        patch.start()
        self.addCleanup(patch.stop)

    def rebuild_all(self) -> None:
        for t in self.tu.TABLES:
            self.tu.rebuild(self.dsn, t, workers=3, log=lambda *a, **k: None)

    def admitted(self, table: str, keys: list[str], marks: list[str], unit: bool) -> set:
        """The ids the reader's rule admits: the unit rule over the held units, or the join
        rule as RLS had it (``rls.text_fields_rule`` / chunks / words / comm_text)."""
        from operating.pg import rls
        key = {"ontology.text_fields": "field_id", "biz.comm_text": "handle"}.get(
            table, "chunk_id")
        name = table.split(".", 1)[1]
        with self.pg.transaction():
            self.pg.execute("SELECT set_config(%s, %s, true)", (rls.AUDIENCE, json.dumps(keys)))
            self.pg.execute("SELECT set_config(%s, %s, true)", (rls.MARKS, json.dumps(marks)))
            if unit:
                held = self.pg.execute(rls.units_held_sql("biz"), {
                    "aud": json.dumps(keys), "marks": json.dumps(marks)}).fetchone()[0]
                self.pg.execute("SELECT set_config(%s, %s, true)", (rls.UNITS_SETTING, held))
                rule = f"{name}.unit <@ current_setting('{rls.UNITS_SETTING}')::int4multirange"
            else:
                # a chunk's and a word row's join rules read their parent under the
                # parent's own policy (RLS on the parent): spelled out here, no RLS
                fields = rls.text_fields_rule()
                chunks = ("EXISTS (SELECT 1 FROM ontology.text_fields text_fields WHERE "
                          f"text_fields.field_id = text_chunks.field_id AND {fields})")
                rule = {"text_fields": fields, "text_chunks": chunks,
                        "chunk_words": "EXISTS (SELECT 1 FROM ontology.text_chunks text_chunks "
                                       "WHERE text_chunks.chunk_id = chunk_words.chunk_id AND "
                                       f"{chunks})",
                        # the sidecar's join rule reads its message under the message's own
                        # policy (``rls.comm_text_rule``): here that policy spelled out
                        "comm_text": "comm_text.view = 'emails' AND EXISTS (SELECT 1 FROM "
                                     "biz.emails p JOIN biz.comms_units u ON u.unit = p.unit "
                                     "WHERE p.handle = comm_text.handle AND u.audience_key IN "
                                     f"({rls._listed(rls.AUDIENCE)}) AND u.marks <@ ARRAY("
                                     f"{rls._listed(rls.MARKS)}))"}[name]
            return {r[0] for r in self.pg.execute(f"SELECT {key} FROM {table} WHERE {rule}")}

    def test_the_unit_admits_exactly_the_join_rules_rows_at_1_10_and_60_objects(self):
        """Cardinality probe and equivalence: after the rebuild, every reader (one audience,
        two, none; with and without the finance mark) reads by unit exactly the rows the join
        rule gave it, on every text table; no row lost or duplicated by the rebuild."""
        readers = [([A], ["[]"]), ([A, C], ["[]", '["finance"]']), ([B], ['["finance"]']),
                   ([], ["[]"])]
        for n in (1, 10, 60):
            with self.subTest(objects=n):
                for t in ("biz.comm_text", "ontology.chunk_words", "ontology.text_chunks",
                          "ontology.text_fields"):
                    if self.tu.has_unit(self.pg, t):
                        self.tu.rollback(self.dsn, t)
                self.pg.execute("TRUNCATE ontology.objects, ontology.text_fields, "
                                "ontology.text_chunks, ontology.chunk_words")
                self.pg.execute(_objects_sql(n))
                before = {t: self.pg.execute(f"SELECT count(*), count(DISTINCT t) FROM {t} t"
                                             ).fetchone() for t in self.tu.TABLES}
                want = {(t, i): self.admitted(t, *rd, unit=False)
                        for t in self.tu.TABLES for i, rd in enumerate(readers)}
                self.rebuild_all()
                for t in self.tu.TABLES:
                    self.assertTrue(self.tu.has_unit(self.pg, t))
                    self.assertEqual(self.pg.execute(   # no row lost or duplicated
                        f"SELECT count(*), count(DISTINCT t) FROM {t} t").fetchone()[:2],
                        before[t])
                    for i, rd in enumerate(readers):
                        self.assertEqual(self.admitted(t, *rd, unit=True), want[(t, i)],
                                         (t, rd))
                self.assertEqual(self.admitted("ontology.text_fields", [A], ["[]"], True),
                                 {2 * i for i in range(1, n + 1) if i % 4 == 0})

    def test_every_writer_keeps_the_unit_current(self):
        """A delta's new object, field, chunk and words; an object's audience moving; a
        marking set later (text_remark); a comms refresh moving a message's unit; the
        sidecar written later: each row's unit is the one a fresh rebuild would give."""
        self.pg.execute(_objects_sql(8))
        self.rebuild_all()
        p = self.pg
        # a delta: the fields before their object (the copy's order may be either)
        p.execute("INSERT INTO ontology.text_fields VALUES (900, 'new', '[]')")
        p.execute("INSERT INTO ontology.objects VALUES ('new', %s)", (C,))
        p.execute("INSERT INTO ontology.text_chunks VALUES (9000, 900, 0, 'y')")
        p.execute("INSERT INTO ontology.chunk_words VALUES (9000, 'y')")
        # an audience moving (B -> A) and a marking set later
        p.execute(f"UPDATE ontology.objects SET audience_key = '{A}' WHERE object_id = 'o1'")
        p.execute("UPDATE ontology.text_fields SET markings = '[\"finance\"]' WHERE field_id = 4")
        # an upsert with nothing moved keeps its unit
        p.execute("INSERT INTO ontology.objects VALUES ('o4', %s) ON CONFLICT (object_id) DO "
                  "UPDATE SET audience_key = EXCLUDED.audience_key", (A,))
        # a comms refresh moved e2 to A's unit; the sidecar row follows (business_comms)
        p.execute("UPDATE biz.emails SET unit = 1 WHERE handle = 'e2'")
        p.execute(self.tu.comm_text_follow_sql("emails", "b.handle = 'e2'"))
        p.execute("INSERT INTO biz.comm_text VALUES ('e1', 'emails', now(), 77, 0, true, 'x')")

        def unit(aud, marks):
            return p.execute("SELECT unit FROM biz.comms_units WHERE audience_key = %s AND "
                             "marks = %s", (aud, [marks])).fetchone()[0]
        got = dict(p.execute("SELECT field_id, unit FROM ontology.text_fields").fetchall())
        self.assertEqual(got[900], unit(C, "[]"))
        self.assertEqual(got[2], unit(A, "[]"))                 # o1 moved to A
        self.assertEqual(got[4], unit(C, '["finance"]'))        # o2 (C): marked later
        for t, k in (("ontology.text_chunks", "field_id"),):
            bad = p.execute(f"SELECT count(*) FROM {t} c JOIN ontology.text_fields f ON "
                            f"f.field_id = c.{k} WHERE c.unit IS DISTINCT FROM f.unit"
                            ).fetchone()[0]
            self.assertEqual(bad, 0)
        bad = p.execute("SELECT count(*) FROM ontology.chunk_words w JOIN ontology.text_chunks c "
                        "ON c.chunk_id = w.chunk_id WHERE w.unit IS DISTINCT FROM c.unit"
                        ).fetchone()[0]
        self.assertEqual(bad, 0)
        side = dict(p.execute("SELECT handle || ':' || coalesce(field_id, 0), unit FROM "
                              "biz.comm_text").fetchall())
        self.assertEqual(side, {"e1:1": 1, "e2:2": 1, "gone:0": None, "e1:77": 1})

    def test_a_failed_rebuild_leaves_the_served_table_and_rollback_puts_it_back(self):
        self.pg.execute(_objects_sql(5))
        with self.assertRaises(self.tu.TextUnitsError):   # chunks before fields: refused
            self.tu.rebuild(self.dsn, "ontology.text_chunks", log=lambda *a, **k: None)
        with mock.patch.object(self.tu, "_swap", side_effect=RuntimeError("boom")), \
                self.assertRaises(RuntimeError):
            self.tu.rebuild(self.dsn, "ontology.text_fields", log=lambda *a, **k: None)
        self.assertFalse(self.tu.has_unit(self.pg, "ontology.text_fields"))
        self.assertIsNone(self.pg.execute("SELECT to_regclass('ontology.text_fields_units_new')"
                                          ).fetchone()[0])
        self.rebuild_all()
        with self.assertRaises(self.tu.TextUnitsError):   # later steps first
            self.tu.rollback(self.dsn, "ontology.text_fields")
        for t in reversed(self.tu.TABLES):
            self.tu.rollback(self.dsn, t)
            self.assertFalse(self.tu.has_unit(self.pg, t))
        # the served tables as they were, writable by a delta with no unit trigger left
        self.pg.execute("INSERT INTO ontology.objects VALUES ('z', %s)", (A,))
        self.pg.execute("INSERT INTO ontology.text_fields VALUES (999, 'z', '[]')")
        self.assertEqual(self.pg.execute("SELECT count(*) FROM ontology.text_fields").fetchone()[0],
                         11)

    def test_rollback_loses_no_row_written_after_the_swap(self):
        """The delta writes the served (rebuilt) table from the swap on.
        A rollback with no write since the swap puts the kept table back; with writes (here a
        writer taking the delta's lock again and again while the rollbacks run) it drops the
        unit column in place: every row written before or during the rollbacks is there, and
        the tables take a delta's writes with no unit trigger left."""
        import threading
        self.pg.execute(_objects_sql(6))
        self.rebuild_all()
        got = self.tu.rollback(self.dsn, "biz.comm_text")   # nothing wrote it since the swap
        self.assertEqual((got["mode"], got["written_since_swap"]), ("kept_table_back", False))
        written: list[int] = []
        stop = threading.Event()
        failures: list[BaseException] = []

        def delta() -> None:
            w = pg_testdb.psycopg.connect(self.dsn, autocommit=True)
            try:
                n = 0
                while not stop.is_set() or n < 3:
                    fid = 5000 + n
                    with w.transaction():
                        w.execute(f"SELECT pg_advisory_xact_lock({self.tu.DELTA_LOCK})")
                        w.execute("INSERT INTO ontology.text_fields VALUES (%s, 'o1', '[]')",
                                  (fid,))
                        w.execute("INSERT INTO ontology.text_chunks VALUES (%s, %s, 0, 'q')",
                                  (fid, fid))
                        w.execute("INSERT INTO ontology.chunk_words VALUES (%s, 'q')", (fid,))
                    written.append(fid)
                    n += 1
            except BaseException as exc:   # noqa: BLE001 - surfaced by the assertion below
                failures.append(exc)
            finally:
                w.close()
        th = threading.Thread(target=delta)
        th.start()
        try:
            while len(written) < 2:
                th.join(0.01)
            modes = [self.tu.rollback(self.dsn, t)["mode"] for t in
                     ("ontology.chunk_words", "ontology.text_chunks", "ontology.text_fields")]
        finally:
            stop.set()
            th.join()
        self.assertEqual(failures, [])
        self.assertEqual(modes, ["column_dropped"] * 3)
        for t, key in (("ontology.text_fields", "field_id"), ("ontology.text_chunks", "chunk_id"),
                       ("ontology.chunk_words", "chunk_id")):
            self.assertFalse(self.tu.has_unit(self.pg, t))
            have = {r[0] for r in self.pg.execute(f"SELECT {key} FROM {t} WHERE {key} >= 5000")}
            self.assertEqual(have, set(written), t)   # none lost, none twice
            self.assertEqual(self.pg.execute(f"SELECT count(*) FROM {t} WHERE {key} >= 5000"
                                             ).fetchone()[0], len(written), t)
        self.pg.execute("INSERT INTO ontology.text_fields VALUES (7000, 'o2', '[]')")
        for t in ("ontology.chunk_words", "ontology.text_chunks", "ontology.text_fields"):
            self.assertTrue(self.tu.finish(self.dsn, t)["finished"])
            self.assertIsNone(self.pg.execute("SELECT to_regclass(%s)",
                                              (t + self.tu.OLD,)).fetchone()[0])


class WatermarkViewTests(unittest.TestCase):
    def test_the_guarded_views_show_the_stamp_only_where_the_table_has_it(self):
        """comms.WATERMARK is the write stamp; plx_aead rechecks ``written_xid > value`` on the
        door view, so the view must show it (both layers when the comms text is opened), and
        a view over a table without it is made as today (it would not be valid)."""
        from operating.crypto import comms
        from operating.pg import business_comms, business_views as bv, write_stamp
        self.assertEqual(comms.WATERMARK, write_stamp.WRITE_STAMP)
        v = bv.VIEWS["emails"]
        today = business_comms.view_ddl(v, "biz", "biz_sql")
        self.assertNotIn(write_stamp.WRITE_STAMP, today)
        shown = business_comms.view_ddl(v, "biz", "biz_sql", stamp=True)
        self.assertIn(f"t.{write_stamp.WRITE_STAMP} FROM biz.emails t", shown)
        with mock.patch.dict(os.environ, {comms.SWITCH: "read", comms.REHEARSAL_ENV: "1"}):
            layered = business_comms.view_ddl(v, "biz", "biz_sql", stamp=True)
        self.assertIn(f"r.{write_stamp.WRITE_STAMP} FROM biz_sql_sealed.emails r", layered)
        self.assertIn(f"t.{write_stamp.WRITE_STAMP} FROM biz.emails t", layered)


@unittest.skipIf(pg_testdb.psycopg is None, "psycopg missing")
class StampAndShipTests(unittest.TestCase):
    def setUp(self) -> None:
        from operating.pg import scratch_db
        self.db, dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, self.db)
        self.dsn = scratch_db.superuser_dsn(dsn)
        self.pg = pg_testdb.psycopg.connect(self.dsn, autocommit=True)
        self.addCleanup(self.pg.close)
        self.pg.execute(SCHEMA)

    def test_a_shipped_table_takes_this_databases_units_and_its_own_stamp(self):
        """The copy numbered (B) as 1 and a new combination as 9; here A is 1 and B is 2.
        Every shipped row ends with the unit of its own audience and marks here, a new
        combination is numbered here, a row of no single audience has none; every row is
        stamped by this database's COPY transaction, never the copy's value."""
        import importlib.util
        from operating.pg import write_stamp
        spec = importlib.util.spec_from_file_location(
            "ship_swap", os.path.join(os.path.dirname(__file__), "..", "..", "deploy", "spark",
                                      "train", "ship_swap.py"))
        ship = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ship)
        p = self.pg
        p.execute("CREATE TABLE biz.emails_ship (handle text, unit int, audience_keys text[], "
                  "rec_marks text[])")
        for sql in write_stamp.write_stamp_sql("biz.emails_ship"):
            p.execute(sql)
        rows = [("s1", 1, [B], ["[]"]), ("s2", 9, [C], ["[]"]), ("s3", 1, [A], ["[]"]),
                ("s4", 2, [A, B], ["[]"]), ("s5", None, [A], ['["finance"]'])]
        with p.transaction():
            xid = p.execute("SELECT pg_current_xact_id()::text").fetchone()[0]
            with p.cursor().copy("COPY biz.emails_ship (handle, unit, audience_keys, rec_marks) "
                                 "FROM STDIN") as cp:
                for r in rows:
                    cp.write_row(r)
        self.assertEqual(ship.units_here(p, "biz", "emails_ship"), 4)
        got = dict(p.execute("SELECT handle, unit FROM biz.emails_ship").fetchall())
        units = {(k, m[0]): u for u, k, m in p.execute(
            "SELECT unit, audience_key, marks FROM biz.comms_units")}
        self.assertEqual(got, {"s1": units[(B, "[]")], "s2": units[(C, "[]")],
                               "s3": units[(A, "[]")], "s4": None,
                               "s5": units[(A, '["finance"]')]})
        self.assertEqual(units[(A, "[]")], 1)
        stamps = {r[0] for r in p.execute("SELECT written_xid::text FROM biz.emails_ship "
                                          "WHERE handle IN ('s3')")}
        self.assertEqual(stamps, {xid})   # unchanged by the remap: its unit was right
        later = p.execute("SELECT count(*) FROM biz.emails_ship WHERE written_xid::text <> %s",
                          (xid,)).fetchone()[0]
        self.assertEqual(later, 4)        # the remapped rows: stamped again, past any index

    def test_search_chunks_stamp_and_delete_log_and_their_rollback(self):
        from operating.pg import dp_train, write_stamp
        from operating.sealed_search import candidates
        p = self.pg
        p.execute("CREATE TABLE search.chunks (chunk_id text PRIMARY KEY, body text)")
        p.execute("INSERT INTO search.chunks SELECT 'c' || i, 'b' FROM generate_series(1, 60) i")
        self.assertTrue(dp_train.stamp_search(p)["stamped"])
        self.assertTrue(dp_train.stamp_search(p)["stamped"])          # idempotent
        old = p.execute("SELECT count(*) FROM search.chunks WHERE written_xid IS NULL"
                        ).fetchone()[0]
        self.assertEqual(old, 60)   # metadata only: no rewrite of the rows already there
        with p.transaction():
            snap = p.execute("SELECT pg_current_snapshot()::text").fetchone()[0]
        cut = candidates.cutoff(snap)
        p.execute("UPDATE search.chunks SET body = 'new' WHERE chunk_id = 'c7'")
        p.execute("INSERT INTO search.chunks VALUES ('c99', 'new')")
        p.execute("DELETE FROM search.chunks WHERE chunk_id IN ('c1', 'c2')")
        past = {r[0] for r in p.execute(
            f"SELECT chunk_id FROM search.chunks WHERE {candidates.recheck_sql(cut)}")}
        self.assertEqual(past, {"c7", "c99"})
        hook = {r[0] for r in p.execute(   # plx_aead's ``column > value``: a superset
            f"SELECT chunk_id FROM search.chunks WHERE written_xid > '{cut['value']}'::xid8")}
        self.assertTrue(past <= hook)
        gone = {r[0] for r in p.execute(
            f"SELECT chunk_id FROM {write_stamp.GONE} g WHERE "
            f"{candidates.recheck_sql(cut, 'g')}")}
        self.assertEqual(gone, {"c1", "c2"})
        # the follower reads the rows past the cut-off by the partial stamp index
        self.assertTrue(p.execute("SELECT to_regclass(%s)", (
            "search." + write_stamp.stamp_index_name(write_stamp.SEARCH_CHUNKS),)).fetchone()[0])
        self.assertFalse(dp_train.unstamp_search(p)["stamped"])
        self.assertIsNone(p.execute("SELECT to_regclass(%s)", (write_stamp.GONE,)).fetchone()[0])
        p.execute("DELETE FROM search.chunks WHERE chunk_id = 'c3'")   # no trigger left

    def test_the_cells_log_names_every_sealed_cell_written_or_deleted(self):
        """Every statement's sealed cells (insert, rewrite, delete; a plain cell sealed in
        place), never a plain one; the step skips it (said) without the sealing column."""
        from operating.pg import dp_train, write_stamp
        p = self.pg
        p.execute("CREATE TABLE IF NOT EXISTS search.chunks (chunk_id text PRIMARY KEY, body text)")
        p.execute("DROP TABLE IF EXISTS ontology.value_cells")
        p.execute("CREATE TABLE ontology.value_cells (src bigint, field int, value text, "
                  "PRIMARY KEY (src, field))")
        self.assertIn("skipped", str(dp_train.stamp_search(p)["cells_log"]))
        p.execute("ALTER TABLE ontology.value_cells ADD COLUMN value_enc bytea")
        self.assertIs(dp_train.stamp_search(p)["cells_log"], True)

        def logged():
            return sorted(p.execute(f"SELECT src, field FROM {write_stamp.CELLS_LOG}"
                                    ).fetchall())
        p.execute("INSERT INTO ontology.value_cells SELECT i, 1, CASE WHEN i % 2 = 0 THEN 'v' "
                  "END, CASE WHEN i % 2 = 1 THEN '\\x00'::bytea END FROM generate_series(1, 60) i")
        self.assertEqual(logged(), [(i, 1) for i in range(1, 61, 2)])
        p.execute(f"TRUNCATE {write_stamp.CELLS_LOG}")
        p.execute("UPDATE ontology.value_cells SET value_enc = '\\x01'::bytea, value = NULL "
                  "WHERE src IN (2, 3)")        # 2 sealed in place, 3 rewritten
        p.execute("DELETE FROM ontology.value_cells WHERE src IN (4, 5)")   # 5 sealed
        self.assertEqual(logged(), [(2, 1), (3, 1), (5, 1)])
        self.assertTrue(p.execute(f"SELECT bool_and(written_xid IS NOT NULL) FROM "
                                  f"{write_stamp.CELLS_LOG}").fetchone()[0])
        dp_train.unstamp_search(p)
        self.assertIsNone(p.execute("SELECT to_regclass(%s)", (write_stamp.CELLS_LOG,)
                                    ).fetchone()[0])
        p.execute("DELETE FROM ontology.value_cells WHERE src = 7")   # no trigger left

    def test_a_generation_swap_never_drops_a_column_a_later_step_added(self):
        from operating.pg import ontology_swap
        p = self.pg
        p.execute("CREATE SCHEMA ontology_next")
        for t in ("objects", "text_fields", "text_chunks", "chunk_words"):
            p.execute(f"CREATE TABLE ontology_next.{t} (LIKE ontology.{t})")
        with p.cursor() as cur:
            self.assertEqual(ontology_swap.dropped_columns(cur), [])
        p.execute("ALTER TABLE ontology.text_fields ADD COLUMN unit integer")
        with p.cursor() as cur:
            self.assertEqual(ontology_swap.dropped_columns(cur), ["text_fields.unit"])


class CellsWritersTests(unittest.TestCase):
    """The cells writers that write ``value`` plaintext refuse a declared personal field while
    the switch is not off; off, they never query (today's write)."""

    def test_refusals_follow_the_switch(self):
        from operating.crypto import cells

        class Cur:
            def __init__(self):
                self.n = 0

            def execute(self, *a, **k):
                self.n += 1
                raise AssertionError("no query while off")
        cur = Cur()
        cells.refuse_declared(cur, [5, 6], "w", {cells.SWITCH: "off"})
        cells.refuse_whole("load", {})
        self.assertEqual(cur.n, 0)
        with mock.patch.object(cells, "field_ids", return_value={6: "email"}):
            for mode in ("read", "on"):
                with self.subTest(mode=mode):
                    with self.assertRaises(cells.CellsWriteError):
                        cells.refuse_declared(object(), [5, 6], "w", {cells.SWITCH: mode})
                    cells.refuse_declared(object(), [5, 7], "w", {cells.SWITCH: mode})
                    with self.assertRaises(cells.CellsWriteError):
                        cells.refuse_whole("load", {cells.SWITCH: mode})
        with self.assertRaises(cells.CellsConfigError):   # an unknown switch value: closed
            cells.refuse_whole("load", {cells.SWITCH: "maybe"})
        self.assertEqual(cells.PENDING_WRITERS, ())


class AudienceStoredTests(unittest.TestCase):
    """Train 10.2 a/b: the objects' audience key and the store_meta list as stored, each
    batch's names registered before a row carries its token; off, the rows untouched."""

    def test_rows_and_list_follow_the_switch(self):
        from operating.crypto import audience
        rows = [("o1", "mail:a"), ("o2", ""), ("o3", None), ("o4", "mail:b"), ("o5", "mail:a")]
        with mock.patch.dict(os.environ, {audience.SWITCH: ""}):
            self.assertIs(audience.stored_rows(rows, 1), rows)
            self.assertEqual(audience.stored_list('["mail:a"]'), '["mail:a"]')
        calls = []

        def stored_many(keys, kind=audience.KIND_AUDIENCE):
            calls.append(list(keys))
            return ["t:" + k for k in keys]
        from operating.crypto import identity
        with mock.patch.dict(os.environ, {audience.SWITCH: "on",
                                          identity.DSN_ENV: "host=/nonexistent"}), \
                mock.patch.object(audience, "PENDING_AUDIENCE_CONSUMERS", ()), \
                mock.patch.object(audience, "STORED_BATCH", 2), \
                mock.patch.object(audience, "stored_many", stored_many):
            got = list(audience.stored_rows(iter(rows), 1))
            self.assertEqual(got, [("o1", "t:mail:a"), ("o2", ""), ("o3", None),
                                   ("o4", "t:mail:b"), ("o5", "t:mail:a")])
            self.assertEqual(calls, [["mail:a"], ["mail:b"], ["mail:a"]])   # per batch
            self.assertEqual(json.loads(audience.stored_list('["mail:b", "mail:a", ""]')),
                             ["", "t:mail:a", "t:mail:b"])
        with mock.patch.dict(os.environ, {audience.SWITCH: "on"}), \
                mock.patch.object(audience, "PENDING_AUDIENCE_CONSUMERS", ("a writer",)), \
                self.assertRaises(audience.AudienceConfigError):   # census not empty: refused
            list(audience.stored_rows(rows, 1))


if __name__ == "__main__":
    unittest.main()
