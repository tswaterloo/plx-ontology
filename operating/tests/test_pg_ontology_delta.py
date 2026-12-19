"""A row-delta layer applied to the Postgres ontology (``operating.pg.ontology_delta``):
over a loaded generation, each object the layer owns then holds exactly a full build's
rows of the newer captures; a layer of another generation or applied before changes
nothing."""

from __future__ import annotations

import contextlib
import os
import gzip
import io
import json
from pathlib import Path
import sqlite3
import tempfile
from typing import Any
import unittest
from unittest import mock
import zlib

from operating import call_limits
from operating.tests import pg_testdb

MIGRATIONS = [Path(__file__).resolve().parents[1] / "pg" / "migrations" / name
              for name in ("0006_ontology.sql", "0007_ontology_compact.sql",
                           "0008_ontology_read.sql", "0009_schema_migrations.sql",
                           "0010_ontology_words.sql", "0011_ontology_word_order.sql",
                           "0013_link_rows_step_reads.sql", "0014_ontology_autovacuum.sql",
                           "0018_drop_byte_order_key_twins.sql")]


class ReloadRoomTests(unittest.TestCase):
    """Live 2026-11-06: the Postgres copy (a fixed 150 GB floor) left a cold build too
    little room. A load keeps the next build's room (``build_reserve``) and a new
    generation's reload starts only when it fits beside it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        generations = self.state / "projection" / "generations"
        for name, size in (("00000001", 300), ("00000002", 400)):
            (generations / name).mkdir(parents=True)
            (generations / name / "store.sqlite").write_bytes(b"\0" * size)
        self.source = generations / "00000002" / "store.sqlite"
        reserve = mock.patch("operating.host.build_reserve",
                             return_value={"reserve_bytes": 1000})
        reserve.start()
        self.addCleanup(reserve.stop)

    def room(self, free, *, in_place=True, min_free=0):
        from operating.pg import ontology_delta, ontology_load
        with mock.patch.object(ontology_load, "_free_bytes", return_value=free):
            return ontology_delta.reload_room(self.state, self.source, held_bytes=500,
                                              in_place=in_place, min_free=min_free)

    def test_a_reload_waits_until_it_fits_beside_the_builds_room(self):
        # in place: the held copy (500) is emptied first, the load writes 500, 1000 kept
        self.assertEqual((self.room(999)["state"], self.room(999)["previous_bytes"]),
                         ("waiting_for_prune", 300))
        self.assertTrue(self.room(1000)["fits"])
        # beside the held copy: room for both
        self.assertEqual(self.room(1499, in_place=False)["state"], "waiting_for_prune")
        self.assertTrue(self.room(1500, in_place=False)["fits"])
        # a higher fixed floor still counts
        self.assertEqual(self.room(1000, min_free=2000)["floor_bytes"], 2000)
        # the previous generation pruned: what is short is space
        (self.state / "projection" / "generations" / "00000001" / "store.sqlite").unlink()
        self.assertEqual(self.room(999)["state"], "waiting_for_space")

    def test_the_load_floor_is_the_builds_room_on_its_file_system(self):
        from operating.pg import ontology_load
        self.assertEqual(ontology_load.build_floor(None, 0, self.state)[1:],
                         (1000, {"reserve_bytes": 1000}))
        self.assertEqual(ontology_load.build_floor(str(self.state), 5000, self.state)[1], 5000)
        self.assertEqual(ontology_load.build_floor("/x", 7, None), ("/x", 7, None))
        # builds retired: no build's room is held, only the fixed floor
        with mock.patch.dict(os.environ, {"PLX_BUILDS_OFF": "1"}):
            self.assertEqual(ontology_load.build_floor(None, 7, self.state), (None, 7, None))
        (self.state / "projection" / "CURRENT").write_text("{}")
        self.assertEqual(ontology_load.state_of(self.source), self.state.resolve())
        self.assertIsNone(ontology_load.state_of(self.state / "elsewhere.sqlite"))


class DeltaToPostgresTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.name, cls.dsn = pg_testdb.create_db()
        cls.addClassCleanup(pg_testdb.drop_db, cls.name)
        import psycopg
        with psycopg.connect(cls.dsn, autocommit=True) as pg:
            for migration in MIGRATIONS:
                pg.execute(migration.read_text(encoding="utf-8"))

    def test_layers_never_rebuild_the_kept_link_slice_and_a_build_counts_them_in(self):
        # live 11-15: the slice was never current from migration 0028 on; review
        # 3f30c615a8: a rebuild inside the delta cycle held every layer off for 30-60 min.
        # A layer never rebuilds it; a build beside the layers counts each one in.
        from ontology.tests.test_delta import DeltaEquivalenceTests
        from ontology.tests.test_projection import T1, T2
        from datetime import timedelta
        from operating.pg import link_marks, ontology_delta, ontology_load
        import psycopg

        fixture = DeltaEquivalenceTests("test_changed_records_equal_a_full_build_and_nothing_"
                                        "else_is_owned")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.capture(T1)
        base = fixture.full("gen1.sqlite")
        fixture.fake.set("public.app_purchase_order", "po-a", status="RECEIVED")
        fixture.capture(T2)
        report = fixture.cycle(base)
        fixture.fake.set("public.app_purchase_order_line", "l1", purchase_order_id="po-b")
        fixture.capture(T2 + timedelta(hours=1))
        later = fixture.cycle(base)
        fixture.fake.set("public.app_purchase_order", "po-a", status="CLOSED")
        fixture.capture(T2 + timedelta(hours=2))
        last = fixture.cycle(base)
        # a database of its own: the class's carries no kept slice for its other layers
        name, dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, name)
        with psycopg.connect(dsn, autocommit=True) as pg:
            for migration in MIGRATIONS:
                pg.execute(migration.read_text(encoding="utf-8"))
        ontology_load.load(base, dsn, workers=1, replace=True, log=io.StringIO())
        with psycopg.connect(dsn, autocommit=True) as pg, pg.cursor() as cur:
            if not link_marks.present(cur):   # a replacing load drops it: migrated again
                cur.execute((Path(link_marks.__file__).parent / "migrations" /
                             "0028_link_marks.sql").read_text(encoding="utf-8"))
            self.assertTrue(link_marks.present(cur))

        def kept():
            with psycopg.connect(dsn, autocommit=True) as pg, pg.cursor() as cur:
                return link_marks.vouched_now(cur)

        self.assertFalse(kept(), "a load leaves it not current")
        # not current, never built: the layer goes on, nothing rebuilt or started
        with mock.patch.object(link_marks, "refresh", side_effect=AssertionError("rebuilt")), \
                mock.patch("subprocess.Popen", side_effect=AssertionError("started")):
            first = ontology_delta.apply_layer(report["store"], dsn)
        self.assertTrue(first["applied"], first)
        self.assertEqual(first["link_marks_rebuild"], "never_built")
        applied = []
        real = link_marks._bounds

        def a_layer_mid_build(conn, pieces):   # the follower goes on during the read
            applied.append(ontology_delta.apply_layer(later["store"], dsn))
            return real(conn, pieces)

        with mock.patch.object(link_marks, "_bounds", side_effect=a_layer_mid_build), \
                mock.patch("subprocess.Popen", side_effect=AssertionError("started")):
            out = link_marks.refresh(dsn, workers=2, log=io.StringIO(), settle=5)
        self.assertTrue(applied[0]["applied"], applied)
        self.assertNotIn("link_marks_rebuild", applied[0], "a build counted it in")
        self.assertTrue(out["readers_use_it"], out)
        self.assertEqual(out["build"]["layers"], 1)
        self.assertTrue(kept())
        # current now: the next layer carries it in its own transaction, no rebuild
        with mock.patch.object(link_marks, "refresh", side_effect=AssertionError), \
                mock.patch("subprocess.Popen", side_effect=AssertionError("started")):
            again = ontology_delta.apply_layer(last["store"], dsn)
        self.assertTrue(again["applied"], again)
        self.assertNotIn("link_marks_rebuild", again)
        self.assertTrue(kept())

    def test_owned_objects_hold_the_full_builds_rows_once(self):
        from ontology.tests.test_delta import DeltaEquivalenceTests
        from ontology.tests.test_projection import T1, T2
        from operating.pg import ontology_delta, ontology_load
        from operating.pg.ontology_parity import _BY_OBJECT, _pg_rows, _sqlite_rows
        import psycopg

        fixture = DeltaEquivalenceTests("test_changed_records_equal_a_full_build_and_nothing_"
                                        "else_is_owned")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.capture(T1)
        base = fixture.full("gen1.sqlite")
        ontology_load.load(base, self.dsn, workers=1, replace=True, log=io.StringIO())
        fixture.fake.set("public.app_purchase_order", "po-a", status="RECEIVED")
        fixture.fake.set("public.app_purchase_order_line", "l1", purchase_order_id="po-b")
        fixture.capture(T2)
        report = fixture.cycle(base)
        full = fixture.full("gen2.sqlite")

        applied = ontology_delta.apply_layer(report["store"], self.dsn)
        self.assertTrue(applied["applied"], applied)
        with sqlite3.connect(report["store"]) as layer:
            owned = [r[0] for r in layer.execute("SELECT object_id FROM delta_owned")]
        self.assertGreaterEqual(len(owned), 3)
        # its cost: every part timed, the rows it compared are every copied row of the owned
        # objects (one object row each, their versions, values and links besides)
        self.assertEqual(set(applied["seconds"]), set(ontology_delta.APPLY_STAGES))
        self.assertTrue(all(v >= 0 for v in applied["seconds"].values()), applied["seconds"])
        self.assertEqual(applied["rows"], sum(v for k, v in applied.items()
                                              if k.startswith("copied.")))
        self.assertEqual(applied["copied.objects"], len(owned))
        self.assertGreater(applied["rows"], len(owned))
        conn = sqlite3.connect(f"file:{full}?mode=ro", uri=True)
        self.addCleanup(conn.close)
        with psycopg.connect(self.dsn) as pg, pg.cursor() as cur:
            for oid in owned:
                for part in [*_BY_OBJECT, "object_values"]:
                    self.assertEqual(_sqlite_rows(conn, part, oid), _pg_rows(cur, part, oid),
                                     f"{part}:{oid}")
        # the owned objects' words are the full build's: a word of a replaced value is
        # gone, a new one found (every term either generation indexes, every value row)
        from operating.pg.ontology_reader import VALUE_WORD_JOIN
        from operating.pg.sqlite_compat import PgCompatConnection
        words = PgCompatConnection(self.dsn)
        self.addCleanup(words.close)
        words.words = True
        conn.execute("CREATE VIRTUAL TABLE temp.v_new USING fts5vocab(main, value_text, row)")
        terms = {r[0] for r in conn.execute("SELECT term FROM temp.v_new")}
        with sqlite3.connect(f"file:{base}?mode=ro", uri=True) as old:
            old.execute("CREATE VIRTUAL TABLE temp.v_old USING fts5vocab(main, value_text, row)")
            terms |= {r[0] for r in old.execute("SELECT term FROM temp.v_old")}
        sql = ("SELECT v.object_id, v.property, v.field_path, v.value FROM {} "
               "WHERE value_text MATCH :q AND v.object_id IN (SELECT value FROM json_each(:o))")
        mine = json.dumps(owned)
        found = 0
        for term in sorted(terms):
            query = {"q": f'"{term}"', "o": mine}
            expected = sorted(tuple(r) for r in conn.execute(sql.format(
                "value_text f JOIN object_values_numbered v ON v.row_no = f.rowid"), query))
            self.assertEqual(sorted(tuple(r) for r in words.execute(
                sql.format(VALUE_WORD_JOIN), query)), expected, term)
            found += bool(expected)
        self.assertGreater(found, 2)

        # a link the layer wrote, written again by another transaction: its undo is refused
        from operating.pg.step_staging import StageRefused
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            pg.execute("UPDATE ontology.link_rows SET tier = tier WHERE link_id = (SELECT "
                       "link_id FROM delta_stage.undo_inserted LIMIT 1)")
        with self.assertRaisesRegex(StageRefused, "delta_undo_links_written_since"):
            ontology_delta.undo_layer(self.dsn, Path(report["store"]).name)

        again = ontology_delta.apply_layer(report["store"], self.dsn)
        self.assertEqual((again["applied"], again["reason"]), (False, "already_applied"))
        # a load in progress (a table not recorded loaded) takes no layer
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            kept = pg.execute("SELECT value FROM ontology.load_state WHERE name = "
                              "'table:link_rows'").fetchone()[0]
            pg.execute("DELETE FROM ontology.load_state WHERE name = 'table:link_rows'")
            self.assertEqual(ontology_delta.apply_layer(report["store"], self.dsn)["reason"],
                             "generation_loading")
            pg.execute("INSERT INTO ontology.load_state (name, value) VALUES "
                       "('table:link_rows', %s)", (psycopg.types.json.Jsonb(kept),))

        # follow: what a state directory serves; the layer above is applied once, and a
        # served generation Postgres does not hold is reported, never half applied
        state = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, state, True)
        (state / "projection" / "generations" / "00000001").mkdir(parents=True)
        (state / "projection" / "delta").mkdir()
        (state / "projection" / "generations" / "00000001" / "store.sqlite").hardlink_to(base)
        (state / "projection" / "ontology.sqlite").hardlink_to(base)
        with sqlite3.connect(base) as conn:
            digest = conn.execute("SELECT value FROM store_meta WHERE key = "
                                  "'content_digest'").fetchone()[0]
        (state / "projection" / "delta" / "CURRENT.json").write_text(json.dumps(
            {"base_digest": digest, "layers": [{"store": report["store"], "owned": 3}]}))
        out = ontology_delta.follow(state, self.dsn, log=io.StringIO())
        self.assertEqual((out["state"], out["layers"]["applied_now"], "loaded" in out),
                         ("current", 0, False))
        # Postgres the only store with its SQLite generation retired: the layers follow
        # over the generation Postgres holds, nothing is loaded; one not whole is refused
        served = state / "projection" / "ontology.sqlite"
        served.unlink()
        with mock.patch.dict(os.environ, {"PLX_ONTOLOGY_PG": "only",
                                          "PLX_ONTOLOGY_DEFER": ""}):
            out = ontology_delta.follow(state, self.dsn, log=io.StringIO())
            self.assertEqual((out["state"], out["held"], "loaded" in out),
                             ("current", digest, False), out)
            with mock.patch.object(ontology_delta, "apply_listed",
                                   side_effect=AssertionError("applied")), \
                    mock.patch("operating.pg.ontology_load.ORDER",
                               ("objects", "a_table_never_loaded")):
                out = ontology_delta.follow(state, self.dsn, log=io.StringIO())
            self.assertEqual(out["state"], "not_whole_and_no_generation")
            # ... and while its file is still on disk before the retirement, nothing
            # opens it (an open file holds the generation's inode: it could never be
            # deleted): not the digest read, not the facts' word index (``text_store``);
            # a file no SQLite could read proves it
            served.write_bytes(b"not a store " * 512)
            from operating import ontology_tools_traverse as tt
            with mock.patch.object(tt, "prime_pg_facts", wraps=tt.prime_pg_facts) as prime:
                out = ontology_delta.follow(state, self.dsn, log=io.StringIO())
            self.assertEqual((out["state"], out["held"], "loaded" in out),
                             ("current", digest, False), out)
            self.assertEqual([c.kwargs["text_store"] for c in prime.call_args_list], [None])
            with mock.patch.object(ontology_delta, "apply_listed",
                                   side_effect=AssertionError("applied")), \
                    mock.patch("operating.pg.ontology_load.ORDER",
                               ("objects", "a_table_never_loaded")):
                out = ontology_delta.follow(state, self.dsn, log=io.StringIO())
            self.assertEqual(out["state"], "not_whole_and_no_generation")
            served.unlink()
        served.hardlink_to(base)
        # mode 1 still reads the served generation's word index beside Postgres
        with mock.patch.object(tt, "prime_pg_facts", wraps=tt.prime_pg_facts) as prime, \
                mock.patch.dict(os.environ, {"PLX_ONTOLOGY_PG": "1"}):
            out = ontology_delta.follow(state, self.dsn, log=io.StringIO())
        self.assertEqual(out["state"], "current", out)
        self.assertEqual([c.kwargs["text_store"] for c in prime.call_args_list], [served])
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            pg.execute("UPDATE ontology.load_state SET value = jsonb_set(value, "
                       "'{content_digest}', '\"sha256:other\"') WHERE name = 'generation'")
        out = ontology_delta.follow(state, self.dsn, reload=False, log=io.StringIO())
        self.assertEqual(out["state"], "generation_differs")
        # a reload in place waits for requests begun on Postgres before the publish
        out = ontology_delta.follow(state, self.dsn, log=io.StringIO())
        self.assertEqual(out["state"], "waiting_for_readers")


    def test_rows_a_layer_holds_unchanged_stay_where_they_are(self):
        """GA-F6: an owned object's rows the layer holds unchanged are not rewritten (same
        row, same number: no dead tuple, no WAL), while what changed is written, and the
        owned objects still hold exactly the full build's rows."""
        from ontology.tests.test_delta import DeltaEquivalenceTests
        from ontology.tests.test_projection import T1, T2
        from operating.pg import ontology_delta, ontology_load
        from operating.pg.ontology_parity import _BY_OBJECT, _pg_rows, _sqlite_rows
        import psycopg

        fixture = DeltaEquivalenceTests("test_changed_records_equal_a_full_build_and_nothing_"
                                        "else_is_owned")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.capture(T1)
        base = fixture.full("gen1.sqlite")
        ontology_load.load(base, self.dsn, workers=1, replace=True, log=io.StringIO())
        fixture.fake.set("public.app_purchase_order", "po-a", status="RECEIVED")
        fixture.fake.set("public.app_purchase_order_line", "l1", purchase_order_id="po-b")
        fixture.capture(T2)
        report = fixture.cycle(base)
        full = fixture.full("gen2.sqlite")
        with sqlite3.connect(report["store"]) as layer:
            owned = [r[0] for r in layer.execute("SELECT object_id FROM delta_owned")]

        def snapshot(cur):
            cur.execute("SELECT object_id, l1_handle, ver, xmin::text, superseded_at FROM "
                        "ontology.object_versions WHERE object_id = ANY(%s)", (owned,))
            versions = {(r[0], r[1]): r[2:] for r in cur.fetchall()}
            cur.execute("SELECT s.ver, c.field, c.xmin::text FROM ontology.value_cells c "
                        "JOIN ontology.value_sources s ON s.src = c.src JOIN "
                        "ontology.object_versions v ON v.ver = s.ver WHERE v.object_id = "
                        "ANY(%s)", (owned,))
            cells = {(r[0], r[1]): r[2] for r in cur.fetchall()}
            cur.execute("SELECT l.link_id, l.xmin::text, l.row_no, v.* FROM "
                        "ontology.link_rows l JOIN ontology.links v ON v.link_id = l.link_id "
                        "WHERE l.from_object = ANY(%s) OR l.to_object = ANY(%s)",
                        (owned, owned))
            links = {r[0]: (r[1], r[2], r[3:]) for r in cur.fetchall()}
            return versions, cells, links

        with psycopg.connect(self.dsn) as pg, pg.cursor() as cur:
            before = snapshot(cur)
        # one owned object a batch: every link is compared and applied in its own part
        with mock.patch.object(ontology_delta, "_LINK_BATCH", 1):
            applied = ontology_delta.apply_layer(report["store"], self.dsn)
        self.assertTrue(applied["applied"], applied)
        with psycopg.connect(self.dsn) as pg, pg.cursor() as cur:
            after = snapshot(cur)
            conn = sqlite3.connect(f"file:{full}?mode=ro", uri=True)
            self.addCleanup(conn.close)
            for oid in owned:
                for part in [*_BY_OBJECT, "object_values"]:
                    self.assertEqual(_sqlite_rows(conn, part, oid), _pg_rows(cur, part, oid),
                                     f"{part}:{oid}")

        # versions held before and after keep their number; untouched ones their row
        same = [k for k in before[0] if k in after[0]]
        self.assertTrue(same)
        for k in same:
            self.assertEqual(before[0][k][0], after[0][k][0], k)
        quiet = [k for k in same if before[0][k][2] == after[0][k][2]]
        self.assertTrue(quiet)
        for k in quiet:
            self.assertEqual(before[0][k][1], after[0][k][1], k)
        kept_cells = [c for c in before[1] if c in after[1]]
        self.assertTrue(kept_cells)
        self.assertTrue(all(before[1][c] == after[1][c] for c in kept_cells))
        # a link row of the same content is the same row; one that changed is rewritten
        unchanged = [i for i in before[2] if i in after[2] and before[2][i][2] == after[2][i][2]]
        self.assertTrue(unchanged)
        for i in unchanged:
            self.assertEqual(before[2][i][:2], after[2][i][:2], i)
        changed = [i for i in before[2] if i in after[2] and before[2][i][2] != after[2][i][2]]
        for i in changed:
            self.assertNotEqual(before[2][i][1], after[2][i][1], i)   # renumbered
        self.assertGreater(applied["kept.object_versions"], 0)
        self.assertGreater(applied["kept.link_rows"], 0)
        # something changed and was written: the layer is not a no-op
        self.assertGreater(applied["copied.object_versions"]
                           + applied["written.object_versions"], 0)

        # NW-14: the links went through the staged apply with undo (one write path with the
        # step migrations): taking the layer's links back restores the owned objects'
        # served links as they were, row numbers included; only the newest layer's
        from operating.pg.step_staging import StageRefused
        self.assertGreater(applied["written.link_rows"], 0)
        # the transaction kept for this layer's step is the one every link it inserted
        # carries (no later transaction has rewritten them yet)
        with sqlite3.connect(report["store"]) as layer:
            digest = layer.execute("SELECT value FROM store_meta WHERE key = "
                                   "'content_digest'").fetchone()[0]
        step = ontology_delta._link_step(digest, Path(report["store"]).name)
        with psycopg.connect(self.dsn) as pg:
            kept_xmin = pg.execute("SELECT value FROM delta_stage.meta WHERE key = %s",
                                   (f"xmin:{step}",)).fetchone()[0]
            wrote = {r[0] for r in pg.execute(
                "SELECT DISTINCT l.xmin::text FROM ontology.link_rows l JOIN "
                "delta_stage.undo_inserted u ON u.link_id = l.link_id WHERE u.step = %s",
                (step,))}
        self.assertTrue(wrote)
        self.assertEqual(set(json.loads(kept_xmin)), wrote)
        with self.assertRaises(StageRefused):
            ontology_delta.undo_layer(self.dsn, "never-applied.sqlite")
        undone = ontology_delta.undo_layer(self.dsn, Path(report["store"]).name)
        self.assertEqual(undone, {"removed": applied["written.link_rows"],
                                  "restored": applied["undo.link_rows"]})
        with psycopg.connect(self.dsn) as pg, pg.cursor() as cur:
            back = snapshot(cur)[2]
        self.assertEqual({i: v[1:] for i, v in back.items()},
                         {i: v[1:] for i, v in before[2].items()})
        with self.assertRaises(StageRefused):   # taken back once
            ontology_delta.undo_layer(self.dsn, Path(report["store"]).name)

    def assert_cover(self, kept, read, families):
        """``kept`` holds every fact a full read finds (a slice never narrower, so no
        absence is claimed that a full read would withhold)."""
        from operating import ontology_tools_traverse as tt
        # the layer mark a reader notes beside its facts (``_carried``) is not a fact
        self.assertEqual(set(kept) - {tt._LAYER_MARK}, set(read) - {tt._LAYER_MARK})
        self.assertLessEqual(set(read["audience_keys"]), set(kept["audience_keys"]))
        for name, keys in read["audiences"].items():
            self.assertLessEqual(set(keys), set(kept["audiences"][name]))
        for part, held in zip(read["event_types"], kept["event_types"]):
            for name, kinds in part.items():
                self.assertLessEqual(kinds, held[name])
        for kind in tt._SLICE_ROWS:
            for name, (marks, handles) in read[("slices", kind)].items():
                held_marks, held_handles = kept[("slices", kind)][name]
                for mark, until in marks.items():
                    self.assertGreaterEqual(held_marks[mark], until)
                if held_handles is not None:
                    self.assertIsNotNone(handles)
                    for handle, until in handles.items():
                        self.assertGreaterEqual(held_handles[handle], until)
        for family in families:
            runs, held = read[("cell_span", family)], kept[("cell_span", family)]
            for low, high in runs or ():   # every run read lies in the kept runs' union
                self.assertTrue(any(a <= low and high <= b for a, b in held), family)
            # the chunk runs, known on both sides (the fixture's words are in Postgres):
            # every run a full read finds lies in a kept run (no chunk of the family
            # outside the runs the folded facts narrow a search to)
            runs, held = read[("chunk_span", family)], kept[("chunk_span", family)]
            self.assertIsNotNone(runs, family)
            self.assertIsNotNone(held, family)
            for low, high in runs:
                self.assertTrue(any(a <= low and high <= b for a, b in held), family)

    def test_an_applied_layer_keeps_the_traverse_facts_of_the_version_it_made(self):
        """The follower keeps the facts of every data version (``prime_pg_facts`` after a
        load, ``fold_layer_facts`` per layer): a host opening after a layer loads them at
        once, never reading them on a request, and they cover every fact a full read
        finds (a slice never narrower, so no absence is claimed that a full read would
        withhold); a layer applied while something else changed keeps nothing."""
        from unittest import mock
        from ontology.tests.test_delta import DeltaEquivalenceTests
        from ontology.tests.test_projection import T1, T2
        from operating import ontology_tools as ot, ontology_tools_evidence as ev
        from operating import ontology_tools_traverse as tt
        from operating.pg import ontology_delta, ontology_load
        from operating.pg.ontology_reader import PgStoreReader
        import psycopg

        facts_dir = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, facts_dir, True)
        self.enterContext(mock.patch.dict(os.environ, {"PLX_PG_FACTS_DIR": facts_dir}))
        tt._LOADED.clear()
        self.addCleanup(tt._LOADED.clear)
        fixture = DeltaEquivalenceTests("test_changed_records_equal_a_full_build_and_nothing_"
                                        "else_is_owned")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.capture(T1)
        base = fixture.full("gen1.sqlite")
        ontology_load.load(base, self.dsn, workers=1, replace=True, log=io.StringIO())
        self.assertTrue(tt.prime_pg_facts(self.dsn))          # the follower, after a load
        fixture.fake.set("public.app_purchase_order", "po-a", status="RECEIVED")
        fixture.capture(T2)
        layer = fixture.cycle(base)["store"]
        applied = ontology_delta.apply_layer(layer, self.dsn)
        self.assertTrue(applied["applied"] and applied["facts_kept"], applied)

        def opened():
            reader = PgStoreReader.open(self.dsn, only=False)
            self.addCleanup(reader.close)
            return tt.TraverseTools(ot.OntologyTools(reader, ot.ReadPolicy("plx", {})))

        families = ev.STORE_DOCUMENT_FAMILIES
        tt._LOADED.clear()   # a later process
        later = opened()
        self.assertTrue(later.prime_lazily(families))         # loaded at once, no scan
        kept = dict(later.store.facts[1])
        full = opened()
        with full.store.lock:
            full._audience_keys(), full._audiences(), full._event_type_maps()
            for kind in tt._SLICE_ROWS:
                full._slices(kind)
            for family in families:
                full.cell_span(family)
                full.chunk_span(family)
        read = full.store.facts[1]
        self.assert_cover(kept, read, families)
        # something else changed after the version a fold reads from: nothing is folded
        with psycopg.connect(self.dsn) as pg:
            before = pg.execute("SELECT ontology.sq_data_version()").fetchone()[0]
            pg.execute("UPDATE ontology.load_state SET updated_at = now() "
                       "WHERE name = 'generation'")
        self.assertFalse(tt.fold_layer_facts(self.dsn, layer, [], before - 1,
                                             (f"delta:{Path(layer).name}", "delta_layers")))

    def test_a_not_known_chunk_span_is_read_whole_by_the_next_fold(self):
        """A family's chunk runs kept as not known (the exact read ran past its limit under
        load) are not folded on as not known: the next layer's fold reads the family's
        runs whole, so a search of it is narrowed to its runs again (live 11-18: SharePoint
        not known since some version, every search read every family's matches, 75-110 s);
        a fold whose whole read runs past its own limit keeps them not known."""
        from unittest import mock
        from ontology.tests.test_delta import DeltaEquivalenceTests
        from ontology.tests.test_projection import T1, T2
        from operating import ontology_tools as ot, ontology_tools_evidence as ev
        from operating import ontology_tools_traverse as tt
        from operating.pg import ontology_delta, ontology_load, ontology_reader
        from operating.pg.ontology_reader import PgStoreReader

        facts_dir = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, facts_dir, True)
        self.enterContext(mock.patch.dict(os.environ, {"PLX_PG_FACTS_DIR": facts_dir}))
        tt._LOADED.clear()
        self.addCleanup(tt._LOADED.clear)
        fixture = DeltaEquivalenceTests("test_changed_records_equal_a_full_build_and_nothing_"
                                        "else_is_owned")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.capture(T1)
        base = fixture.full("gen1.sqlite")
        ontology_load.load(base, self.dsn, workers=1, replace=True, log=io.StringIO())
        families = ev.STORE_DOCUMENT_FAMILIES
        slow = ("SELECT pg_sleep(2)::text::bigint, NULL::bigint, %(family)s || %(low)s "
                "|| %(high)s || %(runs)s::text")
        # the follower's read past even its patient limit: kept as not known
        with mock.patch.object(ontology_reader, "CHUNK_SPAN_SQL", slow), \
                mock.patch.object(ontology_reader, "CHUNK_SPAN_PATIENT_MS", 200):
            self.assertTrue(tt.prime_pg_facts(self.dsn))

        def kept_now():
            tt._LOADED.clear()   # a later process
            reader = PgStoreReader.open(self.dsn, only=False)
            self.addCleanup(reader.close)
            later = tt.TraverseTools(ot.OntologyTools(reader, ot.ReadPolicy("plx", {})))
            self.assertTrue(later.prime_lazily(families))
            return dict(later.store.facts[1]), later

        kept, _ = kept_now()
        self.assertTrue(all(kept[("chunk_span", f)] is None for f in families), kept)
        fixture.fake.set("public.app_purchase_order", "po-a", status="RECEIVED")
        fixture.capture(T2)
        # a fold whose whole read runs past its limit: still not known, nothing else lost
        runs_sql = ontology_reader.chunk_runs_sql
        with mock.patch.object(ontology_reader, "CHUNK_SPAN_PATIENT_MS", 1), \
                mock.patch.object(ontology_reader, "chunk_runs_sql",
                                  lambda schema="", owned=False:
                                  runs_sql(schema, owned=True) if owned else slow):
            layer = fixture.cycle(base)["store"]
            applied = ontology_delta.apply_layer(layer, self.dsn)
        self.assertTrue(applied["applied"] and applied["facts_kept"], applied)
        kept, _ = kept_now()
        self.assertTrue(all(kept[("chunk_span", f)] is None for f in families), kept)
        # the next layer's fold reads them whole: known, and they hold every run a full
        # read finds
        fixture.fake.set("public.app_purchase_order", "po-a", status="CLOSED")
        fixture.capture(T2)
        layer = fixture.cycle(Path(layer))["store"]
        applied = ontology_delta.apply_layer(layer, self.dsn)
        self.assertTrue(applied["applied"] and applied["facts_kept"], applied)
        kept, later = kept_now()
        full = PgStoreReader.open(self.dsn, only=False)
        self.addCleanup(full.close)
        for family in families:
            held, read = kept[("chunk_span", family)], full.family_chunk_span(family)
            self.assertIsNotNone(held, family)
            self.assertEqual(held, read, family)

    def test_a_whole_read_leaves_the_folds_own_settings_as_they_were(self):
        """The whole-family read runs by hashes with its own limit and memory
        (``WHOLE_RUNS_SETTINGS``) and hands the fold's transaction back with the fold's own
        settings, read or not; past its limit it is not known, said in the log, and the
        transaction goes on (live 12-02: the read by nested loop never finished, 133 times
        cancelled at 300 s in 40 h)."""
        import psycopg
        from unittest import mock
        from ontology.tests.test_delta import DeltaEquivalenceTests
        from ontology.tests.test_projection import T1
        from operating import ontology_tools_evidence as ev
        from operating import ontology_tools_traverse as tt
        from operating.pg import ontology_load, ontology_reader

        fixture = DeltaEquivalenceTests("test_changed_records_equal_a_full_build_and_nothing_"
                                        "else_is_owned")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.capture(T1)
        ontology_load.load(fixture.full("gen1.sqlite"), self.dsn, workers=1, replace=True,
                           log=io.StringIO())
        names = ("statement_timeout", "enable_nestloop", "enable_mergejoin", "work_mem")

        def settings(cur):
            cur.execute("SELECT " + ", ".join(f"current_setting('{n}')" for n in names))
            return cur.fetchone()
        exact = ontology_reader.PgStoreReader.open(self.dsn, only=False)
        self.addCleanup(exact.close)
        with psycopg.connect(self.dsn) as pg, pg.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = 123456")
            cur.execute("SET LOCAL work_mem = '7MB'")
            before = settings(cur)
            for family in ev.STORE_DOCUMENT_FAMILIES:
                params = {"family": family, "low": family + ":",
                          "high": family + chr(ord(":") + 1), "runs": ontology_reader.CELL_RUNS}
                got = tt._whole_chunk_runs(cur, params)
                self.assertIsInstance(got, tt._WholeRuns, family)
                # the same runs as the reader's own exact read
                self.assertEqual(tuple(got), exact.family_chunk_span(family) or (), family)
                self.assertEqual(settings(cur), before, family)
            slow = ("SELECT pg_sleep(2)::text::bigint, NULL::bigint, %(family)s || %(low)s "
                    "|| %(high)s || %(runs)s::text")
            with mock.patch.object(ontology_reader, "CHUNK_SPAN_PATIENT_MS", 50), \
                    mock.patch.object(ontology_reader, "chunk_runs_sql",
                                      lambda schema="", owned=False: slow), \
                    self.assertLogs(tt.LOG, "WARNING") as said:
                self.assertIsNone(tt._whole_chunk_runs(cur, params))
            self.assertIn("QueryCanceled", said.output[0])
            self.assertEqual(settings(cur), before)
            cur.execute("SELECT 1")
            self.assertEqual(cur.fetchone(), (1,))

    def test_a_version_no_fold_can_keep_is_read_by_the_follower_never_by_the_cycle(self):
        """No earlier version's facts kept for this fact code (a deploy that changed it, a
        fresh facts folder), so no layer could be folded: the cycle says why and leaves
        the full read to the follower, which keeps them before any host's first request
        (11-12: pages waited 70-150 s per process on them). The cycle never reads them in
        full (12-14: hours under the unit's memory bound while the next cycle waited),
        never waits on another process's read, and a newer version another writer kept
        meanwhile counts as kept."""
        from unittest import mock
        from ontology import delta
        from ontology.tests.test_delta import DeltaEquivalenceTests, normalizer
        from ontology.tests.test_projection import T1, T2
        from operating import ontology_tools_evidence as ev, ontology_tools_traverse as tt
        from operating.pg import ontology_load

        facts_dir = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, facts_dir, True)
        self.enterContext(mock.patch.dict(os.environ, {"PLX_PG_FACTS_DIR": facts_dir}))
        tt._LOADED.clear()
        self.addCleanup(tt._LOADED.clear)
        fixture = DeltaEquivalenceTests("test_changed_records_equal_a_full_build_and_nothing_"
                                        "else_is_owned")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.capture(T1)
        base = fixture.full("gen1.sqlite")
        ontology_load.load(base, self.dsn, workers=1, replace=True, log=io.StringIO())
        # nothing kept for any version: the layer's fold has nothing to fold from
        self.assertIsNone(tt._read_facts(*tt._store_identity_of(self.dsn)))
        fixture.fake.set("public.app_purchase_order", "po-a", status="RECEIVED")
        fixture.capture(T2)
        report = delta.build_delta(fixture.state, fixture.mirror_path, fixture.root / "delta",
                                   base_path=base, schema=fixture.schema,
                                   normalizer=normalizer,
                                   environ={"PLX_DELTA_BASE_PG": "1", "PLX_PG_DSN": self.dsn})
        self.assertEqual(report["postgres"]["applied_now"], 1, report)
        said = report["postgres"]
        self.assertEqual((said.get("facts_kept"), said.get("facts_left_to"),
                          said.get("facts_catch_up")),
                         (False, "follower", "none_kept_for_this_store_and_code"), said)
        now = tt._store_identity_of(self.dsn)
        self.assertIsNone(tt._read_facts(*now))
        # the follower's pass (``follow``: the same call after its apply) reads them
        from operating.pg import ontology_delta
        followed: dict = {}
        self.assertTrue(ontology_delta._keep_facts(self.dsn, followed))
        kept = tt._read_facts(*now)
        self.assertIsNotNone(kept, "the version the cycle made has no facts kept")
        # every fact a host's prime reads: none is read on its first request
        self.assertLessEqual(set(tt._fact_keys(ev.STORE_DOCUMENT_FAMILIES)), set(kept))
        # facts kept for this very version meanwhile: kept, nothing folded or read
        marker, identity = now
        with mock.patch.object(tt, "_owned_facts", side_effect=AssertionError("folded")):
            self.assertTrue(tt.catch_up_pg_facts(self.dsn))
        # facts of a later version than Postgres holds (a restore went back): never
        # taken for this version's, refused and said
        tt._save_facts(marker, {**identity, "data_version": str(int(
            identity["data_version"]) + 1)}, kept)
        later: dict = {}
        self.assertFalse(tt.catch_up_pg_facts(self.dsn, why=later))
        self.assertEqual(later, {"catch_up": "kept_for_a_later_version"})
        tt._save_facts(marker, identity, kept)
        import psycopg
        # a Portal mass removal since (operating.pg.mass_removal: objects marked, nothing
        # deleted) keeps the facts true: carried to the new version, nothing read (12-18:
        # scan 41's apply made pg-follow re-read every link fact for 46 min); its undo
        # (objects served again) and any other write are read in full
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            pg.execute("INSERT INTO ontology.load_state (name, value, updated_at) VALUES "
                       "('mass_removal:9', '{\"complete\": true}', now() + interval '1 s')")
        removal: dict = {}
        with mock.patch.object(tt, "_owned_facts", side_effect=AssertionError("read")):
            self.assertTrue(tt.catch_up_pg_facts(self.dsn, why=removal))
        self.assertEqual(removal, {"catch_up": "removals_only"})
        self.assertEqual(tt._read_facts(*tt._store_identity_of(self.dsn)), kept)
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            pg.execute("UPDATE ontology.load_state SET value = '{\"undone\": true}', "
                       "updated_at = now() + interval '2 s' WHERE name = 'mass_removal:9'")
        undone: dict = {}
        self.assertFalse(tt.catch_up_pg_facts(self.dsn, why=undone))
        self.assertEqual(undone, {"catch_up": "load_or_migration_since"})
        marker, identity = tt._store_identity_of(self.dsn)
        tt._save_facts(marker, identity, kept)
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            pg.execute("DELETE FROM ontology.load_state WHERE name = 'mass_removal:9'")
            pg.execute("INSERT INTO ontology.load_state (name, value, updated_at) VALUES "
                       "('migration:x', '{}', now() + interval '3 s')")
        other: dict = {}
        self.assertFalse(tt.catch_up_pg_facts(self.dsn, why=other))
        self.assertEqual(other, {"catch_up": "load_or_migration_since"})
        # a fold never waits on another process holding the facts lock: refused, said
        import fcntl
        holder = os.open(f"{marker}.lock", os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, holder)
        fcntl.flock(holder, fcntl.LOCK_EX)
        busy: dict = {}   # flock: a second open file conflicts, in this process too
        ontology_delta._keep_facts(self.dsn, busy, whole=False)
        self.assertEqual((busy.get("facts_kept"), busy.get("facts_catch_up", "")[:5]),
                         (False, "busy:"), busy)

    def test_a_host_reads_the_facts_whole_in_a_process_of_its_own(self):
        """A host over a version with no facts kept reads them off the request path in a
        process of its own (a whole read's rows never stay in a serving process): this
        process reads nothing whole, the facts are kept, and a later host loads them at
        once. A read that cannot run keeps nothing and says so."""
        from unittest import mock
        from ontology.tests.test_delta import DeltaEquivalenceTests
        from ontology.tests.test_projection import T1
        from operating import ontology_tools as ot, ontology_tools_evidence as ev
        from operating import ontology_tools_traverse as tt
        from operating.pg import ontology_load
        from operating.pg.ontology_reader import PgStoreReader

        facts_dir = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, facts_dir, True)
        self.enterContext(mock.patch.dict(os.environ, {"PLX_PG_FACTS_DIR": facts_dir}))
        tt._LOADED.clear()
        self.addCleanup(tt._LOADED.clear)
        fixture = DeltaEquivalenceTests("test_changed_records_equal_a_full_build_and_nothing_"
                                        "else_is_owned")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.capture(T1)
        ontology_load.load(fixture.full("gen1.sqlite"), self.dsn, workers=1, replace=True,
                           log=io.StringIO())

        def opened():
            reader = PgStoreReader.open(self.dsn, only=False)
            self.addCleanup(reader.close)
            return tt.TraverseTools(ot.OntologyTools(reader, ot.ReadPolicy("plx", {})))

        families = ev.STORE_DOCUMENT_FAMILIES
        tt._BACKGROUND.clear()
        host = opened()
        whole = AssertionError("read whole in the serving process")
        with mock.patch.object(tt, "_read_pg_facts_parallel", side_effect=whole):
            self.assertFalse(host.prime_lazily(families))       # read in the background
            self.assertTrue(host._pending[2].wait(300))
        tt._LOADED.clear()
        later = opened()
        self.assertTrue(later.prime_lazily(families))           # kept: loaded at once
        self.assertIn("audience_keys", later.store.facts[1])
        import psycopg
        gone = psycopg.conninfo.make_conninfo(self.dsn, dbname=f"{self.name}_no_such_db")
        self.assertFalse(tt._keep_pg_facts_apart(gone, families))

    def test_a_call_waits_for_facts_only_when_earlier_ones_can_be_folded(self):
        """With no facts kept for the database, the background reads them whole (half an
        hour and more on a large store): a call does not wait for that read and reads
        what it needs itself at once. With an earlier version's facts kept (a fold:
        seconds) it waits up to ``PG_REQUEST_WAIT_SECONDS`` as before."""
        import threading
        import time as _time
        from unittest import mock
        from ontology.tests.test_delta import DeltaEquivalenceTests
        from ontology.tests.test_projection import T1
        from operating import ontology_tools as ot, ontology_tools_evidence as ev
        from operating import ontology_tools_traverse as tt
        from operating.pg import ontology_load
        from operating.pg.ontology_reader import PgStoreReader

        facts_dir = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, facts_dir, True)
        self.enterContext(mock.patch.dict(os.environ, {"PLX_PG_FACTS_DIR": facts_dir}))
        tt._LOADED.clear()
        self.addCleanup(tt._LOADED.clear)
        fixture = DeltaEquivalenceTests("test_changed_records_equal_a_full_build_and_nothing_"
                                        "else_is_owned")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.capture(T1)
        ontology_load.load(fixture.full("gen1.sqlite"), self.dsn, workers=1, replace=True,
                           log=io.StringIO())
        families = ev.STORE_DOCUMENT_FAMILIES

        def waited(within: Any = None) -> float:
            release = threading.Event()
            self.addCleanup(release.set)
            tt._BACKGROUND.clear()
            reader = PgStoreReader.open(self.dsn, only=False)
            self.addCleanup(reader.close)
            host = tt.TraverseTools(ot.OntologyTools(reader, ot.ReadPolicy("plx", {})))
            with mock.patch.object(tt, "_keep_pg_facts_apart",
                                   side_effect=lambda *a, **k: release.wait(60) and False), \
                    mock.patch.object(tt, "PG_REQUEST_WAIT_SECONDS", 3):
                self.assertFalse(host.prime_lazily(families))   # read in the background
                started = _time.monotonic()
                with within() if within is not None else contextlib.nullcontext():
                    host._current_facts(("no_such_fact",))
                took = _time.monotonic() - started
                release.set()
                self.assertTrue(host._pending is None or host._pending[2].wait(60))
            return took

        self.assertLess(waited(), 2)            # nothing kept: no wait
        reader = PgStoreReader.open(self.dsn, only=False)
        marker = tt._store_identity(reader.conn)[0]
        reader.close()
        tt.facts_path(marker).write_text("{}", encoding="utf-8")   # an earlier version's
        self.assertGreaterEqual(waited(), 2.5)  # kept before: waits for the fold
        # never past the SQL deadline of the thread asking (a 4 s involvement check
        # waited the whole wait)
        self.assertLess(waited(lambda: call_limits.sql_deadline(_time.monotonic() + 0.5)),
                        1.5)

    def test_a_facts_read_is_cut_at_the_deadline_only_inside_facts_cut(self):
        """A whole-table fact read on Postgres (``_store_cached``) ends at the SQL
        deadline inside ``call_limits.facts_cut`` (an interrupt; nothing kept; the
        session's own statement limit restored), and only there: under a plain request
        deadline it goes on, so the background read that keeps the page reuses it."""
        import sqlite3
        import time as _time
        from operating import ontology_tools as ot
        from operating import ontology_tools_traverse as tt
        from operating.pg.ontology_reader import PgStoreReader
        reader = PgStoreReader.open(self.dsn, only=False)
        self.addCleanup(reader.close)
        host = tt.TraverseTools(ot.OntologyTools(reader, ot.ReadPolicy("plx", {})))
        (before,) = reader.conn._pg.execute("SHOW statement_timeout").fetchone()

        def slow() -> str:
            return reader.conn.execute("SELECT 'read' FROM pg_sleep(1.0)").fetchone()[0]
        with call_limits.facts_cut(_time.monotonic() + 0.3):
            started = _time.monotonic()
            with self.assertRaisesRegex(sqlite3.OperationalError, "interrupt"):
                host._store_cached(("cut_fact",), slow)
            self.assertLess(_time.monotonic() - started, 0.9)
        self.assertNotIn(("cut_fact",), host.store.facts[1])
        self.assertEqual(reader.conn._pg.execute("SHOW statement_timeout").fetchone()[0],
                         before)
        with call_limits.sql_deadline(_time.monotonic() + 0.3):
            self.assertEqual(host._store_cached(("plain_fact",), slow), "read")

    def test_a_host_folds_the_layers_since_the_kept_version_instead_of_reading_it_whole(self):
        """A layer applied without its facts kept (a follower that did not fold): the
        host's background read folds the facts kept for the version before it over the
        layer file, never scanning the store, and they cover a full read; a load_state
        change that is no layer's, or a layer file no longer there, folds nothing."""
        from unittest import mock
        from ontology.tests.test_delta import DeltaEquivalenceTests
        from ontology.tests.test_projection import T1, T2
        from operating import ontology_tools as ot, ontology_tools_evidence as ev
        from operating import ontology_tools_traverse as tt
        from operating.pg import ontology_delta, ontology_load
        from operating.pg.ontology_reader import PgStoreReader
        import psycopg

        facts_dir = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, facts_dir, True)
        self.enterContext(mock.patch.dict(os.environ, {"PLX_PG_FACTS_DIR": facts_dir}))
        tt._LOADED.clear()
        self.addCleanup(tt._LOADED.clear)
        fixture = DeltaEquivalenceTests("test_changed_records_equal_a_full_build_and_nothing_"
                                        "else_is_owned")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.capture(T1)
        base = fixture.full("gen1.sqlite")
        ontology_load.load(base, self.dsn, workers=1, replace=True, log=io.StringIO())
        self.assertTrue(tt.prime_pg_facts(self.dsn))
        fixture.fake.set("public.app_purchase_order", "po-a", status="RECEIVED")
        fixture.capture(T2)
        layer = Path(fixture.cycle(base)["store"])
        with mock.patch.object(tt, "fold_layer_facts", return_value=False):
            applied = ontology_delta.apply_layer(layer, self.dsn)
        self.assertTrue(applied["applied"] and not applied["facts_kept"], applied)

        def opened():
            reader = PgStoreReader.open(self.dsn, only=False)
            self.addCleanup(reader.close)
            return tt.TraverseTools(ot.OntologyTools(reader, ot.ReadPolicy("plx", {})))

        families = ev.STORE_DOCUMENT_FAMILIES
        tt._LOADED.clear()
        self.assertFalse(opened()._kept_facts(*tt._store_identity(opened().store.conn),
                                              families))   # nothing kept for this version
        # Postgres's record of the layer's objects short and its file gone: nothing
        # folded (the version is read in full)
        with mock.patch.object(tt, "_recorded_owned", return_value=None):
            self.assertFalse(tt.catch_up_pg_facts(self.dsn, tempfile.mkdtemp()))
        # the layer's file gone (a host without the delta folder, Postgres alone): its
        # objects are read from Postgres's record of the apply, never the whole store
        host = opened()
        with mock.patch.object(tt, "_read_pg_facts_parallel",
                               side_effect=AssertionError("read the store whole")):
            host._pg_prime_reader(families, None)
        tt._LOADED.clear()
        later = opened()
        self.assertTrue(later.prime_lazily(families))   # loaded at once, no scan
        full = opened()
        with full.store.lock:
            full._audience_keys(), full._audiences(), full._event_type_maps()
            for kind in tt._SLICE_ROWS:
                full._slices(kind)
            for family in families:
                full.cell_span(family)
                full.chunk_span(family)
        self.assert_cover(dict(later.store.facts[1]), full.store.facts[1], families)
        # a change that is no layer's since the kept version: nothing folded
        marker, now = tt._store_identity(later.store.conn)
        tt._save_facts(marker, {**now, "data_version": str(int(now["data_version"]) - 1)},
                       later.store.facts[1])
        with psycopg.connect(self.dsn) as pg:
            pg.execute("UPDATE ontology.load_state SET updated_at = now() "
                       "WHERE name = 'generation'")
        self.assertFalse(tt.catch_up_pg_facts(self.dsn, layer.parent))

    def test_a_reader_carries_its_audiences_and_odd_links_over_a_layer_only_growing(self):
        """Live 2026-11-11: after every layer a page's first hop read the audiences per
        type and the odd slot links whole again (half a minute each under load). A reader
        holding them carries them over a layer, each with the layer's objects' own rows
        added, without a whole read, and they cover a full read of the new version; when
        the layer's odd links cannot be read by object they are read again, never
        guessed."""
        from ontology.tests.test_delta import DeltaEquivalenceTests
        from ontology.tests.test_projection import T1, T2
        from operating import ontology_tools as ot, ontology_tools_traverse as tt
        from operating.pg import ontology_delta, ontology_load
        from operating.pg.ontology_reader import PgStoreReader

        facts_dir = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, facts_dir, True)
        self.enterContext(mock.patch.dict(os.environ, {"PLX_PG_FACTS_DIR": facts_dir}))
        tt._LOADED.clear()
        self.addCleanup(tt._LOADED.clear)
        fixture = DeltaEquivalenceTests("test_changed_records_equal_a_full_build_and_nothing_"
                                        "else_is_owned")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.capture(T1)
        base = fixture.full("gen1.sqlite")
        ontology_load.load(base, self.dsn, workers=1, replace=True, log=io.StringIO())

        def opened():
            reader = PgStoreReader.open(self.dsn, only=False)
            self.addCleanup(reader.close)
            return tt.TraverseTools(ot.OntologyTools(reader, ot.ReadPolicy("plx", {})))

        holders = {"carried": opened(), "unreadable": opened()}
        for tools in holders.values():
            with tools.store.lock:
                held = tools._audiences()
                link_types = [r[0] for r in tools.store.conn.execute(
                    "SELECT DISTINCT link_type FROM links")]
                tools._slices_of("link", link_types)
                self.assertIn(tt._LINK_ODD, tools.store.facts[1])
        fixture.fake.set("public.app_purchase_order", "po-a", status="RECEIVED")
        fixture.capture(T2)
        layer = Path(fixture.cycle(base)["store"])
        with mock.patch.object(tt, "fold_layer_facts", return_value=False):
            applied = ontology_delta.apply_layer(layer, self.dsn)
        self.assertTrue(applied["applied"], applied)
        # the audience keys of the layer's objects taken out of what one reader holds
        # (as if the layer brought them): the carry adds them back from its own rows.
        # This layer's alone: the class database keeps earlier tests' layers.
        owned_keys = {tuple(r) for r in holders["carried"].store.conn.execute(
            "SELECT object_type, audience_key FROM objects WHERE object_id IN "
            "(SELECT object_id FROM ontology.applied_owned WHERE layer = :layer)",
            {"layer": applied["layer"]})}
        self.assertTrue(owned_keys)
        holders["carried"].store.facts[1]["audiences"] = {
            k: tuple(a for a in v if (k, a) not in owned_keys) for k, v in held.items()}

        full = opened()
        with full.store.lock:
            fresh_audiences, fresh_odd = full._audiences(), full.store.link_odd()
        whole = mock.Mock(side_effect=AssertionError("read whole again"))
        carried = holders["carried"]
        with carried.store.lock, mock.patch.object(carried.store, "link_odd", whole), \
                mock.patch.object(carried, "_grouped_slices", whole):
            facts = carried._current_facts("anything")
            self.assertIn("audiences", facts)
            for name, keys in fresh_audiences.items():
                self.assertLessEqual(set(keys), set(facts["audiences"][name]), name)
            self.assertLessEqual(set(fresh_odd), set(facts[tt._LINK_ODD]))
            self.assertEqual(carried._audiences(), facts["audiences"])
        # the layer's odd links unreadable by object (past the cap): not carried, so
        # the next hop reads them whole again
        other = holders["unreadable"]
        with other.store.lock, mock.patch.object(other.store, "link_odd_of",
                                                 return_value=None):
            facts = other._current_facts("anything")
            self.assertNotIn(tt._LINK_ODD, facts)
            self.assertIn("audiences", facts)

    def test_the_link_slice_read_natively_equals_the_composed_read_and_a_prime_is_loud(self):
        """Real ontology 2026-11-07: the link slice composed 25M packed evidence texts
        (minutes), and a prime over which a delta layer landed kept only its last facts
        and returned False in silence. The native read gives the composed read's slice on
        every evidence shape (plain, packed, a gated skeleton literal, an odd slot text,
        an object skeleton, a literal percent, a backslash, a surplus slot); a prime over
        a moving data version keeps nothing and says why, and reads again when allowed."""
        from ontology.tests.test_delta import DeltaEquivalenceTests
        from ontology.tests.test_projection import T1
        from operating import ontology_tools as ot, ontology_tools_traverse as tt
        from operating.pg import ontology_load
        from operating.pg.ontology_reader import PgStoreReader
        import psycopg

        facts_dir = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, facts_dir, True)
        self.enterContext(mock.patch.dict(os.environ, {"PLX_PG_FACTS_DIR": facts_dir}))
        tt._LOADED.clear()
        self.addCleanup(tt._LOADED.clear)
        fixture = DeltaEquivalenceTests("test_changed_records_equal_a_full_build_and_nothing_"
                                        "else_is_owned")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.capture(T1)
        base = fixture.full("gen1.sqlite")
        ontology_load.load(base, self.dsn, workers=1, replace=True, log=io.StringIO())
        texts = {9001: "graph-mail://m/1", 9002: "api://public.x/1", 9003: 'graph-mail://q"x',
                 9004: "sharepoint://s/2", 9005: "teams-chat://c/3"}
        skeletons = {9101: '["%s","%s"]', 9102: '["sharepoint://lit/9","%s"]',
                     9103: '{"a":"%s"}', 9104: '["100%% api://p","%s"]',
                     9105: '["x\\u0041","%s"]', 9106: '["%s"]'}
        rows = [  # (id, type, evidence_id, ek, slots, evidence_handles, superseded_at)
            ("L1", "A.b", 9101, 2, [9001, 9002], None, None),
            ("L2", "A.b", 9102, 1, [9004], None, "2026-01-02T00:00:00Z"),
            ("L3", "A.b", 9101, 2, [9003, 9004], None, None),   # an odd slot text
            ("L4", "C.d", 9103, 1, [9005], None, None),         # not an array
            ("L5", "C.d", 9104, 1, [9001], None, "2025-05-05"),
            ("L6", "C.d", 9105, 1, [9004], None, None),
            ("L7", "C.d", 9106, 2, [9002, 9005], None, None),   # a surplus slot
            ("L8", "E.f", None, 0, [], '["graph-mail://p/7"]', "not a time"),
            ("L9", "E.f", 9101, 3, [9004, 9005, 9001], None, None),  # the reason's slot
        ]
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            for tid, text in texts.items():
                pg.execute("INSERT INTO ontology.link_texts VALUES (%s, %s)", (tid, text))
            for kid, text in skeletons.items():
                pg.execute("INSERT INTO ontology.link_skeletons VALUES (%s, %s)", (kid, text))
            for lid, ltype, evidence, ek, slots, plain, until in rows:
                pg.execute(
                    "INSERT INTO ontology.link_rows (link_id, link_type, from_object, "
                    "to_object, tier, binding_kind, why_not, markings, recorded_at, reason, "
                    "evidence_id, ek, slots, evidence_handles, superseded_at) VALUES "
                    "(%s, %s, 'a', 'b', 'T1', 'key', '', %s, '2026-01-01', 'r', %s, %s, %s, "
                    "%s, %s)", (lid, ltype, f'["m{lid[-1]}"]', evidence,
                                ek if lid != "L9" else 2, slots, plain, until))

        def slice_of(native):
            reader = PgStoreReader.open(self.dsn, only=False)
            self.addCleanup(reader.close)
            if not native:
                reader.slice_rows = lambda kind, schemes: None
            else:
                self.assertIsNotNone(reader.slice_rows("link", sorted(tt.GATED_SCHEMES)))
            tools = tt.TraverseTools(ot.OntologyTools(reader, ot.ReadPolicy("plx", {})))
            with reader.lock:
                return tools._slices("link")

        composed = slice_of(False)
        self.assertEqual(slice_of(True), composed)
        # read side by side over one snapshot, each kind cut into key ranges: the same
        # facts as one reader reading them one after another
        whole = PgStoreReader.open(self.dsn, only=False, text_store=base)
        self.addCleanup(whole.close)
        serial = tt.TraverseTools(ot.OntologyTools(whole, ot.ReadPolicy("plx", {})))
        families = ("graph-mail", "portal")
        with whole.lock:
            expected = {key: tt._fact_value(serial, key) for key in tt._fact_keys(families)}
        cuts = {"link": [None, "L3", "L7", None], "object": [None, "N", "S", None],
                "event": [None, "e", None]}
        with mock.patch.object(tt, "_pg_key_bounds",
                               side_effect=lambda cur, kind, pieces: cuts[kind]):
            identity, parallel = tt._read_pg_facts_parallel(
                self.dsn, families, text_store=base, workers=3)
        self.assertEqual(set(parallel), set(expected))
        for key, value in expected.items():
            self.assertEqual(parallel[key], value, key)
        self.assertEqual(parallel[("slices", "link")], composed)
        # F7: cut into 1, 10 or 60 byte-order ranges (bounds past ASCII among them) and
        # read by the plain key indexes (no byte-order twin, migration 0018): the same
        # facts, no row lost or read twice at a bound
        probes = ["L", "L3", "L9", "N", "S", "e", "z", "\u00e9", "\u00e9t\u00e9", "\U0001f600"]
        for n in (1, 10, 60):
            keys = sorted({f"{p}{i}" for i in range(n) for p in probes},
                          key=str.encode)[:max(n - 1, 0)]
            cut_n = {kind: [None, *keys, None] for kind in ("link", "object", "event")}
            with mock.patch.object(tt, "_pg_key_bounds",
                                   side_effect=lambda cur, kind, pieces: cut_n[kind]):
                _identity, got = tt._read_pg_facts_parallel(
                    self.dsn, families, text_store=base, workers=3)
            for key, value in expected.items():
                self.assertEqual(got[key], value, (n, key))
        # one worker on a table of more rows than a part may hold: cut by the table's
        # size, not the worker count (live, 12 parts of 80M links each spilled past the
        # temp limit), and the same facts
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            pg.execute("ANALYZE ontology.link_rows")
            with pg.cursor() as cur, mock.patch.object(tt, "FACTS_ROWS_PER_PART", 2):
                self.assertGreaterEqual(len(tt._pg_key_bounds(cur, "link", 1)) - 1, 4)
        with mock.patch.object(tt, "FACTS_ROWS_PER_PART", 2):
            _, small = tt._read_pg_facts_parallel(self.dsn, families, text_store=base,
                                                  workers=1)
        self.assertEqual(small, parallel)
        # a part whose hashes spill past the temp limit is read again as its two halves
        # (live: one of 80 link parts did, and two hours of reading kept nothing)
        real, spans = tt._range_slices, []

        def spilling(tools, kind, lo, hi, odd, c=' COLLATE "C"'):
            spans.append((kind, lo, hi))
            if kind == "link" and lo is None and hi is None:
                raise psycopg.errors.ConfigurationLimitExceeded("temp_file_limit")
            return real(tools, kind, lo, hi, odd, c)
        with mock.patch.object(tt, "_range_slices", spilling), \
                mock.patch.object(tt, "_pg_key_bounds", lambda cur, kind, pieces: [None, None]):
            _, halved = tt._read_pg_facts_parallel(self.dsn, families, text_store=base,
                                                   workers=2)
        self.assertEqual(halved, parallel)
        links = [span for span in spans if span[0] == "link"]
        self.assertEqual(len(links), 3)   # the whole range, then its two halves
        self.assertEqual(links[1][2], links[2][1])
        # any other failure is not retried: nothing is kept
        with mock.patch.object(tt, "_range_slices", side_effect=psycopg.errors.QueryCanceled(
                "statement timeout")), self.assertRaises(psycopg.errors.QueryCanceled):
            tt._read_pg_facts_parallel(self.dsn, families, text_store=base, workers=2)
        # a layer's objects' links read by index (from or to them) give the composed
        # read's slice of those links
        # and one type's links by its index give the composed read's slice of that type
        with whole.lock:
            by_index = serial._read_slice_rows("link", ["a", "zz-none"])
            typed = {name: serial._read_slices("link", name) for name in composed}
            whole.slice_rows = lambda kind, schemes, **kw: None
            by_view = serial._read_slice_rows("link", ["a", "zz-none"])
        self.assertEqual(by_index, by_view)
        for name, value in composed.items():
            self.assertEqual(typed[name], {name: value}, name)
        self.assertEqual(set(by_index), {"A.b", "C.d", "E.f"})   # the inserted links
        # each type read alone (a page's hops, ``_slices_of``) scans for the odd slot
        # texts once per store state, not once per type; too many odd links (None):
        # every type is read the composed way, with the same facts
        for odd_result in ("real", None):
            per_type = PgStoreReader.open(self.dsn, only=False, text_store=base)
            self.addCleanup(per_type.close)
            real_odd, scans = per_type.link_odd, []
            per_type.link_odd = lambda: scans.append(1) or (
                real_odd() if odd_result == "real" else None)
            hops = tt.TraverseTools(ot.OntologyTools(per_type, ot.ReadPolicy("plx", {})))
            with per_type.lock:
                got = {name: hops._slices_of("link", [name]) for name in composed}
                got.update({name: hops._slices_of("link", [name]) for name in composed})
            for name, value in composed.items():
                self.assertEqual(got[name], {name: value}, (odd_result, name))
            self.assertEqual(len(scans), 1, odd_result)
        self.assertEqual(set(composed["A.b"][1]), {"graph-mail://m/1", "sharepoint://s/2",
                                                   "sharepoint://lit/9"})
        # an object skeleton and a surplus slot give nothing; an escaped literal (read
        # as before) gives its slot
        self.assertEqual(set(composed["C.d"][1]), {"graph-mail://m/1", "sharepoint://s/2"})

        # a writer moves the data version while the facts are read: they are read over
        # one snapshot and kept, in one attempt, under the version they were read at
        # (never under the version the writer made); that one is then read anew
        read = tt._fact_value
        moved = []

        def moving(tools, key):
            if not moved:
                moved.append(key)
                with psycopg.connect(self.dsn, autocommit=True) as pg:
                    pg.execute("UPDATE ontology.load_state SET updated_at = now() + "
                               "interval '1 second' WHERE name = 'generation'")
            return read(tools, key)

        with psycopg.connect(self.dsn) as pg:
            before = pg.execute("SELECT ontology.sq_data_version()").fetchone()[0]
        with mock.patch.object(tt, "_fact_value", moving):
            self.assertTrue(tt.prime_pg_facts(self.dsn, text_store=base, attempts=1))
        self.assertTrue(moved)
        marker = [str(Path(facts_dir) / p) for p in os.listdir(facts_dir)
                  if p.startswith("pg-") and not p.endswith(".lock")][0]
        self.assertEqual(tt._kept_identity(marker)["data_version"], str(before))
        with psycopg.connect(self.dsn) as pg:
            self.assertGreater(pg.execute("SELECT ontology.sq_data_version()").fetchone()[0],
                               before)
        self.assertFalse(tt.catch_up_pg_facts(self.dsn, facts_dir))   # no layer's change
        self.assertTrue(tt.prime_pg_facts(self.dsn, text_store=base, attempts=1))
        tt._LOADED.clear()
        later = PgStoreReader.open(self.dsn, only=False, text_store=base)
        self.addCleanup(later.close)
        tools = tt.TraverseTools(ot.OntologyTools(later, ot.ReadPolicy("plx", {})))
        self.assertTrue(tools.prime_lazily(__import__(
            "operating.ontology_tools_evidence", fromlist=["x"]).STORE_DOCUMENT_FAMILIES))

    def test_over_a_postgres_base_each_cycle_brings_only_its_changes_and_nothing_folds(self):
        """``PLX_DELTA_BASE_PG``: the closure reads Postgres, each cycle's layer is applied
        in the cycle, the next cycle projects only its own changes over it, and the fold
        has nothing to do; every owned object then holds a full build's rows. With
        Postgres the only store (``PLX_ONTOLOGY_PG=only``) a cycle does so with no SQLite
        generation on disk."""
        from datetime import timedelta
        from ontology import delta
        from ontology.tests.test_delta import DeltaEquivalenceTests, normalizer
        from ontology.tests.test_projection import T1, T2
        from operating.pg import ontology_delta, ontology_load
        from operating.pg.ontology_parity import _BY_OBJECT, _pg_rows, _sqlite_rows
        import psycopg

        fixture = DeltaEquivalenceTests("test_changed_records_equal_a_full_build_and_nothing_"
                                        "else_is_owned")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.capture(T1)
        base = fixture.full("gen1.sqlite")
        ontology_load.load(base, self.dsn, workers=1, replace=True, log=io.StringIO())
        environ = {"PLX_DELTA_BASE_PG": "1", "PLX_PG_DSN": self.dsn}

        def cycle(**options):
            return delta.build_delta(fixture.state, fixture.mirror_path, fixture.root / "delta",
                                     base_path=base, schema=fixture.schema,
                                     normalizer=normalizer, environ=environ, **options)

        def retired(**options):
            # Postgres the only store: the SQLite generation is gone (compressed cold) and
            # the cycle projects against Postgres with no switch of its own
            cold = base.with_name(base.name + ".cold")
            base.rename(cold)
            try:
                return delta.build_delta(
                    fixture.state, fixture.mirror_path, fixture.root / "delta",
                    base_path=base, schema=fixture.schema, normalizer=normalizer,
                    environ={"PLX_ONTOLOGY_PG": "only", "PLX_DELTA_BASE_PG": "0",
                             "PLX_PG_DSN": self.dsn}, **options)
            finally:
                cold.rename(base)

        fixture.fake.set("public.app_purchase_order", "po-a", status="RECEIVED")
        fixture.capture(T2)
        first = cycle()
        self.assertEqual((first["layer"], first["postgres"]["applied_now"]), ("added", 1),
                         first)
        # the cycle record carries what its apply cost, per part and per row compared (the
        # delta_apply_cost alarm reads it: 12-15 it compared cost per record across mixes)
        measure = first["postgres"]["apply"]
        self.assertTrue(measure["measured"], measure)
        self.assertGreater(measure["rows"], first["postgres"]["owned"])
        self.assertEqual(set(measure["seconds"]), set(ontology_delta.APPLY_STAGES))
        # and where its rows went, per table (kept, deleted, copied, ...)
        self.assertTrue(any(k.startswith("copied.") for k in measure["tables"]), measure)
        self.assertTrue(all(isinstance(v, int) for v in measure["tables"].values()))
        self.assertAlmostEqual(measure["row_seconds"], sum(
            measure["seconds"][s] for s in ontology_delta.ROW_STAGES), places=2)
        fixture.fake.set("public.app_purchase_order_line", "l1", purchase_order_id="po-b")
        fixture.capture(T2 + timedelta(hours=1))
        second = retired()
        self.assertEqual((second["layer"], second["postgres"]["applied_now"]), ("added", 1),
                         second)
        self.assertEqual(second["followed"]["portal_api"], 1)   # only its own change
        self.assertEqual(cycle(compact_only=True)["layer"],
                         "none: Postgres holds every layer")
        full = fixture.full("gen3.sqlite")
        conn = sqlite3.connect(f"file:{full}?mode=ro", uri=True)
        self.addCleanup(conn.close)
        owned = set()
        for report in (first, second):
            with sqlite3.connect(report["store"]) as layer:
                owned |= {r[0] for r in layer.execute("SELECT object_id FROM delta_owned")}
        with psycopg.connect(self.dsn) as pg, pg.cursor() as cur:
            for oid in sorted(owned):
                for part in [*_BY_OBJECT, "object_values"]:
                    self.assertEqual(_sqlite_rows(conn, part, oid), _pg_rows(cur, part, oid),
                                     f"{part}:{oid}")


    def _kept_pair(self):
        """Two Postgres copies of one generation (keep on, keep off) and a fixture whose
        generated orders carry a write stamp no binding reads (``updated_at``):
        :meth:`_restamp` points po-b at generated order 1 (po-a's) and restamps that order,
        which the back-link opens with nothing but a restamp since its served version, a
        record that keeps its links (``ontology.delta_kept``: its binding reads its own
        records alone)."""
        from ontology.tests import test_projection
        from ontology.tests.test_delta import DeltaEquivalenceTests
        from ontology.tests.test_projection import T1
        from operating.pg import ontology_load
        import psycopg
        stamped = mock.patch.dict(test_projection.CATALOG, {
            "public.generated_purchase_order": [
                *test_projection.CATALOG["public.generated_purchase_order"], "updated_at"]})
        stamped.start()
        self.addCleanup(stamped.stop)
        fixture = DeltaEquivalenceTests("test_changed_records_equal_a_full_build_and_nothing_"
                                        "else_is_owned")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.capture(T1)
        base = fixture.full("gen1.sqlite")
        name, other = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, name)
        with psycopg.connect(other, autocommit=True) as pg:
            for migration in MIGRATIONS:
                pg.execute(migration.read_text(encoding="utf-8"))
        for dsn in (self.dsn, other):
            ontology_load.load(base, dsn, workers=1, replace=True, log=io.StringIO())
            with psycopg.connect(dsn, autocommit=True) as pg:   # no other test's queue
                pg.execute("DELETE FROM ontology.reproject")
        return fixture, base, other

    @staticmethod
    def _restamp(fixture, at):
        fixture.fake.set("public.app_purchase_order", "po-b",
                         custom_fields={"source": "portal", "fmGeneratedPoId": 1})
        fixture.fake.set("public.generated_purchase_order", 1, updated_at=at.isoformat())
        fixture.capture(at)

    def _kept_cycle(self, fixture, base, dsn, keep=True):
        from ontology import delta, delta_kept
        from ontology.tests.test_delta import normalizer
        root = fixture.root / ("delta-keep" if keep else "delta-all")
        with contextlib.ExitStack() as stack:
            if not keep:
                stack.enter_context(mock.patch.object(delta_kept, "own_rows_bindings",
                                                      return_value=frozenset()))
            state = fixture.state if keep else fixture.root / "state-all"
            if not keep and not state.exists():
                import shutil
                shutil.copytree(fixture.state, state, symlinks=True)
            return delta.build_delta(state, fixture.mirror_path, root, base_path=base,
                                     schema=fixture.schema, normalizer=normalizer,
                                     environ={"PLX_DELTA_BASE_PG": "1", "PLX_PG_DSN": dsn})

    def _served(self, dsn):
        """What the business views read (``business_views.Reader._link_rows`` of every
        link type) and every object, version and value row."""
        from operating.pg import business_views as bv
        from operating.pg.sqlite_compat import PgCompatConnection
        import psycopg
        conn = PgCompatConnection(dsn)
        self.addCleanup(conn.close)
        reader = bv.Reader(conn, None)
        with psycopg.connect(dsn) as pg:
            types = [r[0] for r in pg.execute(
                "SELECT DISTINCT link_type FROM ontology.link_rows ORDER BY 1")]
            # every column but the ones a database numbers rows by (``row_no``, ``ver``)
            rows = {}
            for t in ("objects", "object_removals", "identifiers", "object_versions",
                      "object_values"):
                cols = [r[0] for r in pg.execute(
                    "SELECT column_name FROM information_schema.columns WHERE table_schema "
                    "= 'ontology' AND table_name = %s AND column_name NOT IN ('row_no', "
                    "'ver') ORDER BY ordinal_position", (t,))]
                rows[t] = sorted(map(tuple, pg.execute(
                    f"SELECT {', '.join(cols)} FROM ontology.{t}").fetchall()), key=repr)
        return sorted(map(tuple, reader._link_rows(types, None)), key=repr), rows

    def test_a_restamped_hub_keeps_its_links_and_every_business_view_read_is_unchanged(self):
        """An owned record whose content did not change keeps its
        served links to records the cycle does not own; its partners are not projected.
        What the business views read is a whole projection's, row for row."""
        from datetime import timedelta
        from ontology.tests.test_projection import T2
        import psycopg
        fixture, base, other = self._kept_pair()
        with psycopg.connect(self.dsn) as pg:
            before = {r[0] for r in pg.execute(
                "SELECT link_id FROM ontology.link_rows WHERE (from_object LIKE %s OR "
                "to_object LIKE %s) AND superseded_at IS NULL",
                ('%t.fm_po:{"id":1}%', '%t.fm_po:{"id":1}%'))}
        self._restamp(fixture, T2)
        kept = self._kept_cycle(fixture, base, self.dsn)
        whole = self._kept_cycle(fixture, base, other, keep=False)
        self.assertGreaterEqual(kept["links_kept"]["kept"], 1, kept.get("links_kept"))
        self.assertGreaterEqual(kept["links_kept"]["objects"], 1)
        self.assertEqual(kept["postgres"]["applied_now"], 1, kept["postgres"])
        self.assertEqual(whole["links_kept"]["kept"], 0)
        # the kept cycle left the hub's links to unowned records as served, the whole
        # one wrote them all again; the same business reads
        self.assertGreater(kept["postgres"]["apply"]["tables"]["kept.layer_rows_left_out"], 0)
        self.assertEqual(whole["postgres"]["apply"]["tables"]["kept.layer_rows_left_out"], 0)
        self.assertEqual(kept["postgres"]["apply"]["kept"],
                         {"objects": 1, "access_or_markings_moved": 0})
        self.assertEqual(self._served(self.dsn), self._served(other))
        # generated order 1's served links to the records the cycle did not own stay as written
        with psycopg.connect(self.dsn) as pg:
            after = {r[0] for r in pg.execute(
                "SELECT link_id FROM ontology.link_rows WHERE (from_object LIKE %s OR "
                "to_object LIKE %s) AND superseded_at IS NULL AND from_object NOT LIKE %s",
                ('%t.fm_po:{"id":1}%', '%t.fm_po:{"id":1}%', '%"po-b"%'))}
        self.assertTrue(after)
        self.assertLessEqual(after, before)
        # a later cycle with nothing new changes nothing
        fixture.capture(T2 + timedelta(minutes=5))
        self.assertEqual(self._kept_cycle(fixture, base, self.dsn)["layer"],
                         "none: nothing new")

    def test_a_kept_hub_whose_access_moved_is_projected_again_whole_next_cycle(self):
        """A link may read either end's access or markings: a kept record whose projected
        ones differ from the served keeps its links that cycle and is queued; the next
        cycle projects it with its partners, as a whole projection does."""
        from datetime import timedelta
        from ontology.tests.test_projection import T2
        import psycopg
        fixture, base, other = self._kept_pair()
        with psycopg.connect(self.dsn, autocommit=True) as pg:   # the served access moved
            pg.execute("UPDATE ontology.objects SET audience_key = 'moved' WHERE "
                       "object_id LIKE %s", ('%t.fm_po:{"id":1}%',))
        self._restamp(fixture, T2)
        first = self._kept_cycle(fixture, base, self.dsn)
        self.assertGreaterEqual(first["postgres"]["layers"], 1)
        with psycopg.connect(self.dsn) as pg:
            queued = [r[0] for r in pg.execute("SELECT object_id FROM ontology.reproject")]
        self.assertTrue(any('t.fm_po:{"id":1}' in q for q in queued), queued)
        self.assertEqual(first["postgres"]["apply"]["kept"],
                         {"objects": 1, "access_or_markings_moved": 1}, first["postgres"])
        fixture.capture(T2 + timedelta(minutes=5))
        again = self._kept_cycle(fixture, base, self.dsn)
        self.assertEqual(again["layer"], "added", again)
        self._kept_cycle(fixture, base, other, keep=False)
        self.assertEqual(self._served(self.dsn), self._served(other))
        with psycopg.connect(self.dsn) as pg:
            self.assertEqual(pg.execute("SELECT count(*) FROM ontology.reproject WHERE "
                                        "object_id LIKE %s", ('%t.fm_po:{"id":1}%',)).fetchone()[0], 0)

    def test_a_link_purged_from_a_kept_hub_stays_purged(self):
        """An exclusion purge deletes rows in Postgres itself
        (``operating.mail_exclusion_purge``): a later cycle keeping the record's links
        never writes the purged one back."""
        from ontology.tests.test_projection import T2
        import psycopg
        fixture, base, _other = self._kept_pair()
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            purged = pg.execute(
                "DELETE FROM ontology.link_rows WHERE (to_object LIKE %s AND from_object "
                "LIKE %s) OR (from_object LIKE %s AND to_object LIKE %s) RETURNING link_id",
                ('%t.fm_po:{"id":1}%', '%"po-a"%', '%t.fm_po:{"id":1}%', '%"po-a"%')).fetchall()
        self.assertTrue(purged)
        self._restamp(fixture, T2)
        report = self._kept_cycle(fixture, base, self.dsn)
        self.assertGreaterEqual(report["links_kept"]["kept"], 1)
        with psycopg.connect(self.dsn) as pg:
            self.assertEqual(pg.execute(
                "SELECT count(*) FROM ontology.link_rows WHERE (to_object LIKE %s AND "
                "from_object LIKE %s) OR (from_object LIKE %s AND to_object LIKE %s)",
                ('%t.fm_po:{"id":1}%', '%"po-a"%', '%t.fm_po:{"id":1}%', '%"po-a"%')).fetchone()[0], 0)

    def test_a_cycle_that_fails_after_its_closure_resumes_from_it_while_it_holds(self):
        """Over the Postgres base a cycle keeps its closure and mention listing until it
        publishes: one that failed later (11-11: the disk filled at projection, 17 min of
        closure lost) resumes from them, with the same result as a fresh cycle; a record
        changed again since is the only one closed again."""
        from datetime import timedelta
        from unittest import mock
        from ontology import delta
        from ontology.tests.test_delta import DeltaEquivalenceTests, normalizer
        from ontology.tests.test_projection import T1, T2
        from operating.pg import ontology_load
        from operating.pg.ontology_parity import _BY_OBJECT, _pg_rows, _sqlite_rows
        import psycopg

        fixture = DeltaEquivalenceTests("test_changed_records_equal_a_full_build_and_nothing_"
                                        "else_is_owned")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.capture(T1)
        base = fixture.full("gen1.sqlite")
        ontology_load.load(base, self.dsn, workers=1, replace=True, log=io.StringIO())
        environ = {"PLX_DELTA_BASE_PG": "1", "PLX_PG_DSN": self.dsn}
        checkpoint = fixture.root / "delta" / delta.CHECKPOINT

        def cycle(**options):
            return delta.build_delta(fixture.state, fixture.mirror_path, fixture.root / "delta",
                                     base_path=base, schema=fixture.schema,
                                     normalizer=normalizer, environ=environ, **options)

        full_disk = sqlite3.OperationalError("database or disk is full")
        closure = delta.closure
        fixture.fake.set("public.app_purchase_order", "po-a", status="RECEIVED")
        fixture.fake.set("public.app_purchase_order", "po-b", status="CANCELLED")
        fixture.capture(T2)
        with mock.patch.object(delta, "project_layer", side_effect=full_disk):
            with self.assertRaises(sqlite3.OperationalError):
                cycle()
        self.assertTrue(checkpoint.is_file())
        # failed again after the checkpoint: still held, the closure is never read again
        with mock.patch.object(delta, "closure", side_effect=AssertionError("re-read")), \
                mock.patch.object(delta, "project_layer", side_effect=full_disk):
            with self.assertRaises(sqlite3.OperationalError):
                cycle()
        held = json.loads(gzip.open(checkpoint, "rt").read())
        self.assertGreater(sum(map(len, held["read"].values())), 1, held["read"])
        # a record changed again since: only it is closed again, the rest is resumed
        fixture.fake.set("public.app_purchase_order", "po-a", status="CLOSED")
        fixture.capture(T2 + timedelta(hours=1))
        reads = []
        with mock.patch.object(delta, "closure",
                               side_effect=lambda p, b, c, part, *a, **k: reads.append(
                                   {s: list(v) for s, v in part.items() if v})
                               or closure(p, b, c, part, *a, **k)), \
                mock.patch.object(delta, "project_layer", side_effect=full_disk):
            with self.assertRaises(sqlite3.OperationalError):
                cycle()
        self.assertEqual([sorted(r) for r in reads[:1]], [["portal_api"]], reads)
        self.assertEqual(len(reads[0]["portal_api"]), 1, reads)
        self.assertIn("po-a", json.dumps(reads[0]), reads)
        with mock.patch.object(delta, "closure", side_effect=AssertionError("re-read")):
            resumed = cycle()
        self.assertEqual((resumed["resumed"], resumed["layer"]), ("mentions", "added"), resumed)
        self.assertEqual(resumed["postgres"]["applied_now"], 1, resumed)
        self.assertFalse(checkpoint.exists())
        again = cycle()   # its records closed: nothing left open
        self.assertEqual(again["layer"], "none: nothing new", again)
        full = fixture.full("gen2.sqlite")
        conn = sqlite3.connect(f"file:{full}?mode=ro", uri=True)
        self.addCleanup(conn.close)
        with sqlite3.connect(resumed["store"]) as layer:
            owned = {r[0] for r in layer.execute("SELECT object_id FROM delta_owned")}
        self.assertTrue(owned)
        with psycopg.connect(self.dsn) as pg, pg.cursor() as cur:
            for oid in sorted(owned):
                for part in [*_BY_OBJECT, "object_values"]:
                    self.assertEqual(_sqlite_rows(conn, part, oid), _pg_rows(cur, part, oid),
                                     f"{part}:{oid}")

    def test_an_unreadable_or_foreign_checkpoint_is_removed_and_never_resumed(self):
        """A checkpoint that is torn, of another key or format, or names a record closed
        since is removed: the cycle reads its closure again."""
        from ontology import delta
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = delta.State(root / "state.sqlite")
            state.add("portal_api", [("r", "1")], {("r", "1"): "a"})
            read = {"portal_api": state.opened("portal_api", [("r", "1")])}
            path = root / delta.CHECKPOINT

            def save(key="k", stage="closure"):
                delta._save_checkpoint(root, key, stage, {"portal_api": [("r", "1")]},
                                       {"portal_api": {("r", "1")}}, read, {"closure": {}})
                return delta._resume(root, "k", state) if path.is_file() else "gone"
            self.assertEqual(save()["found"]["portal_api"], {("r", "1")})
            self.assertIsNone(save(key="other"))
            self.assertFalse(path.exists())
            self.assertIsNone(save(stage="projected"))
            path.write_bytes(b"\x1f\x8b torn")
            self.assertIsNone(delta._resume(root, "k", state))
            self.assertFalse(path.exists())
            save()
            state.close_over({}, {"portal_api": [("r", "1")]}, read)   # published since
            self.assertIsNone(delta._resume(root, "k", state))
            self.assertFalse(path.exists())

    def test_a_backlog_past_the_cap_drains_a_part_a_cycle_to_the_full_builds_rows(self):
        """11-13: a 213,931-record catch-up was one cycle (4 h projecting, 18.8 GB) killed
        by its unit's timeout. Over the Postgres base a cycle follows at most
        ``PLX_DELTA_MAX_FOLLOWED`` open records, oldest first, and leaves the rest open:
        the backlog drains a layer a cycle, each applied before the next closure, every
        record followed once, and Postgres ends with a full build's rows, as one uncapped
        cycle leaves them (the uncapped cycle is checked against the same full build)."""
        from ontology import delta
        from ontology.tests.test_delta import DeltaEquivalenceTests, normalizer
        from ontology.tests.test_projection import T1, T2
        from operating.pg import ontology_load
        from operating.pg.ontology_parity import _BY_OBJECT, _pg_rows, _sqlite_rows
        import psycopg

        def run(cap: str | None) -> tuple[list[dict], set[str], Path]:
            name, dsn = pg_testdb.create_db()
            self.addCleanup(pg_testdb.drop_db, name)
            with psycopg.connect(dsn, autocommit=True) as pg:
                for migration in MIGRATIONS:
                    pg.execute(migration.read_text(encoding="utf-8"))
            fixture = DeltaEquivalenceTests("test_changed_records_equal_a_full_build_and_"
                                            "nothing_else_is_owned")
            fixture.setUp()
            self.addCleanup(fixture.doCleanups)
            fixture.capture(T1)
            base = fixture.full("gen1.sqlite")
            ontology_load.load(base, dsn, workers=1, replace=True, log=io.StringIO())
            environ = {"PLX_DELTA_BASE_PG": "1", "PLX_PG_DSN": dsn}
            if cap is not None:
                environ["PLX_DELTA_MAX_FOLLOWED"] = cap
            # a backlog: a changed order, a re-pointed line, a new line, a cancelled order
            fixture.fake.set("public.app_purchase_order", "po-a", status="RECEIVED",
                             total_cost="36.00")
            fixture.fake.set("public.app_purchase_order_line", "l1", purchase_order_id="po-b")
            fixture.fake.tables["public.app_purchase_order_line"].append(
                {"id": "l9", "purchase_order_id": "po-c", "quantity": "7", "uom": "EA",
                 "unit_cost": "1"})
            fixture.fake.set("public.app_purchase_order", "po-b", status="CANCELLED")
            fixture.capture(T2)
            reports = []
            for _ in range(8):
                report = delta.build_delta(fixture.state, fixture.mirror_path,
                                           fixture.root / "delta", base_path=base,
                                           schema=fixture.schema, normalizer=normalizer,
                                           environ=environ)
                with psycopg.connect(dsn) as pg:
                    row = pg.execute("SELECT value FROM ontology.store_meta WHERE key = %s",
                                     (delta.READS_KEY,)).fetchone()
                said = json.loads(row[0])
                # mail is never read here (no people exclusion): skipped, never served
                self.assertEqual((said["graph_mail"]["state"],
                                  said["graph_mail"]["served_through"]), ("skipped", None))
                portal = said["portal_api"]
                if report["layer"] == "none: nothing new":
                    # every record the scans found is applied: served up to this scan
                    self.assertEqual(report["reads"], {"noted": 2, "settled": True})
                    self.assertEqual((portal["state"], portal["served_through"]),
                                     ("complete", portal["read_from"]))
                    break
                self.assertEqual((report["layer"], report["postgres"]["applied_now"]),
                                 ("added", 1), report)
                if report.get("deferred"):   # a capped catch-up: never served past it
                    self.assertEqual((portal["state"], portal["left"],
                                      portal["served_through"]),
                                     ("capped", report["deferred"]["portal_api"], None))
                else:
                    self.assertEqual(portal["state"], "complete")
                reports.append(report)
            else:
                self.fail("the backlog never drained")
            full = fixture.full("gen2.sqlite")
            owned: set[str] = set()
            for report in reports:
                with sqlite3.connect(report["store"]) as layer:
                    owned |= {r[0] for r in layer.execute("SELECT object_id FROM delta_owned")}
            conn = sqlite3.connect(f"file:{full}?mode=ro", uri=True)
            self.addCleanup(conn.close)
            with psycopg.connect(dsn) as pg, pg.cursor() as cur:
                for oid in sorted(owned):
                    for part in [*_BY_OBJECT, "object_values"]:
                        self.assertEqual(_sqlite_rows(conn, part, oid),
                                         _pg_rows(cur, part, oid), f"{cap}:{part}:{oid}")
            state = delta.State(fixture.root / "delta" / "state.sqlite")
            self.addCleanup(state.close)
            self.assertEqual(state.open_count(), 0)
            return reports, owned, full

        whole, whole_owned, _ = run(None)
        self.assertEqual(len(whole), 1, whole)
        backlog = sum(whole[0]["followed"].values())
        self.assertGreaterEqual(backlog, 3, whole[0])
        self.assertEqual(whole[0]["followed_cap"], delta.MAX_FOLLOWED)
        self.assertNotIn("deferred", whole[0])
        parts, parts_owned, _ = run("1")
        # one record a cycle, every record once, the rest said open until it drains
        self.assertEqual([sum(r["followed"].values()) for r in parts], [1] * backlog, parts)
        self.assertEqual([sum(r.get("deferred", {}).values()) for r in parts],
                         list(range(backlog - 1, -1, -1)), parts)
        # the parts together own every object the whole cycle owned (each part's own
        # changes, and partners re-linked; never fewer)
        self.assertLessEqual(whole_owned, parts_owned)

    def test_the_cycle_cap_reads_a_number_and_never_turns_off_on_a_bad_value(self):
        from ontology import delta
        self.assertEqual(delta.cycle_cap({}), delta.MAX_FOLLOWED)
        self.assertEqual(delta.cycle_cap({"PLX_DELTA_MAX_FOLLOWED": "500"}), 500)
        self.assertEqual(delta.cycle_cap({"PLX_DELTA_MAX_FOLLOWED": "0"}), 0)
        self.assertEqual(delta.cycle_cap({"PLX_DELTA_MAX_FOLLOWED": "-3"}), 0)
        for bad in ("lots", "", " ", "inf", "nan"):
            self.assertEqual(delta.cycle_cap({"PLX_DELTA_MAX_FOLLOWED": bad}),
                             delta.MAX_FOLLOWED, bad)

    def test_a_record_changed_again_during_a_cycle_stays_open_for_the_next(self):
        """A cycle closes its records as it read them: one changed again while it ran
        (reopened under a newer mark) stays open, so the next cycle follows the change."""
        from ontology import delta
        with tempfile.TemporaryDirectory() as tmp:
            state = delta.State(Path(tmp) / "state.sqlite")
            state.add("portal_api", [("r", "1"), ("r", "2")], {("r", "1"): "a", ("r", "2"): "a"})
            read = {"portal_api": state.opened("portal_api", [("r", "1"), ("r", "2")])}
            state.add("portal_api", [("r", "2")], {("r", "2"): "b"})   # changed meanwhile
            state.close_over({}, {"portal_api": [("r", "1"), ("r", "2")]}, read)
            self.assertEqual(state.changed("portal_api", open_only=True), [("r", "2")])

    def test_a_postgres_base_never_builds_over_a_layer_it_lacks_and_a_trim_is_said(self):
        """Over the Postgres base: a published layer Postgres has not applied is applied
        before the closure reads it, and while it cannot be no layer is built (the changes
        stay open); a pointer that dropped a layer says ``partial``; back on the SQLite
        base the next layer is cumulative again (whole)."""
        from datetime import timedelta
        from unittest import mock
        from ontology import delta
        from ontology.tests.test_delta import DeltaEquivalenceTests, normalizer
        from ontology.tests.test_projection import T1, T2
        from operating.pg import ontology_delta, ontology_load
        import psycopg

        fixture = DeltaEquivalenceTests("test_changed_records_equal_a_full_build_and_nothing_"
                                        "else_is_owned")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.capture(T1)
        base = fixture.full("gen1.sqlite")
        ontology_load.load(base, self.dsn, workers=1, replace=True, log=io.StringIO())
        environ = {"PLX_DELTA_BASE_PG": "1", "PLX_PG_DSN": self.dsn}
        pointer = fixture.root / "delta" / delta.POINTER

        def cycle(env=environ, **options):
            return delta.build_delta(fixture.state, fixture.mirror_path, fixture.root / "delta",
                                     base_path=base, schema=fixture.schema,
                                     normalizer=normalizer, environ=env, **options)

        def published():
            return json.loads(pointer.read_text(encoding="utf-8"))

        refused = {"applied": False, "refused": ["generation_loading"], "layers": 1}
        fixture.fake.set("public.app_purchase_order", "po-a", status="RECEIVED")
        fixture.capture(T2)
        with mock.patch.object(ontology_delta, "apply_listed", return_value=refused):
            first = cycle()   # published; its apply refused
        self.assertEqual(first["layer"], "added", first)
        fixture.fake.set("public.app_purchase_order_line", "l1", purchase_order_id="po-b")
        fixture.capture(T2 + timedelta(hours=1))
        with mock.patch.object(ontology_delta, "apply_listed", return_value=refused):
            waiting = cycle()
        self.assertEqual((waiting["layer"], waiting["status"]),
                         ("none: Postgres behind the published layers", "postgres_behind"))
        self.assertEqual(waiting["postgres_behind"], [Path(first["store"]).name])
        self.assertEqual(published()["store"], first["store"])   # nothing published
        caught_up = cycle()   # the missing layer applied first, then this cycle's own
        self.assertEqual(caught_up["layer"], "added", caught_up)
        self.assertEqual(caught_up["postgres_before"]["applied_now"], 1)
        self.assertEqual(caught_up["followed"]["portal_api"], 1)   # the open change kept
        with psycopg.connect(self.dsn) as pg:
            applied = {r[0] for r in pg.execute(
                "SELECT substr(name, 7) FROM ontology.load_state WHERE name LIKE 'delta:%'")}
        self.assertTrue({Path(first["store"]).name, Path(caught_up["store"]).name} <= applied)
        self.assertEqual((published()["base"], published()["partial"]), ("postgres", False))
        # one layer kept past the ones Postgres applied: the oldest leaves, the pointer
        # says it no longer holds every change
        fixture.fake.set("public.app_purchase_order", "po-a", status="CLOSED")
        fixture.capture(T2 + timedelta(hours=2))
        with mock.patch.object(delta, "PG_KEPT_LAYERS", 1):
            trimmed = cycle()
        body = published()
        self.assertEqual([Path(s).name for s in [item["store"] for item in body["layers"]]],
                         [Path(trimmed["store"]).name, Path(caught_up["store"]).name])
        self.assertTrue(body["partial"])
        # back on the SQLite base (the rollback): the next layer holds every change again
        fixture.fake.set("public.app_purchase_order_line", "l1", purchase_order_id="po-a")
        fixture.capture(T2 + timedelta(hours=3))
        back = cycle(env={"PLX_PG_DSN": self.dsn})
        self.assertEqual(back["layer"], "compacted", back)
        self.assertEqual((published()["base"], published()["partial"]), ("sqlite", False))


    def test_a_big_layer_postgres_applied_and_search_took_in_is_released_from_disk(self):
        """F5: over the Postgres base a big layer Postgres applied leaves the pointer and
        the disk at the next published cycle once the readers following the layers took
        it in, not 47 cycles later; one the search follower has not taken in stays."""
        from datetime import timedelta
        from ontology import delta
        from ontology.tests.test_delta import DeltaEquivalenceTests, normalizer
        from ontology.tests.test_projection import T1, T2
        from operating.pg import ontology_load

        fixture = DeltaEquivalenceTests("test_changed_records_equal_a_full_build_and_nothing_"
                                        "else_is_owned")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.capture(T1)
        base = fixture.full("gen1.sqlite")
        ontology_load.load(base, self.dsn, workers=1, replace=True, log=io.StringIO())
        environ = {"PLX_DELTA_BASE_PG": "1", "PLX_PG_DSN": self.dsn,
                   "PLX_DELTA_RELEASE_BYTES": "1"}   # every layer counts as big
        pointer = fixture.root / "delta" / delta.POINTER
        cursor = fixture.state / "search" / "follow.json"
        cursor.parent.mkdir(parents=True, exist_ok=True)

        def cycle():
            return delta.build_delta(fixture.state, fixture.mirror_path, fixture.root / "delta",
                                     base_path=base, schema=fixture.schema,
                                     normalizer=normalizer, environ=environ)

        def took(*stores):
            cursor.write_text(json.dumps({"digest": "d", "layers": list(stores),
                                          "updated_at": "2099-01-01T00:00:00+00:00"}))

        def served():
            return [Path(item["store"]).name for item in
                    json.loads(pointer.read_text(encoding="utf-8"))["layers"]]

        fixture.fake.set("public.app_purchase_order", "po-a", status="RECEIVED")
        fixture.capture(T2)
        first = cycle()
        self.assertEqual((first["layer"], first["postgres"]["applied_now"]), ("added", 1), first)
        old = Path(first["store"])
        os.utime(old, (old.stat().st_mtime - 3600,) * 2)   # past prune's grace
        took()   # the search follower has not taken the first layer in: it stays
        fixture.fake.set("public.app_purchase_order_line", "l1", purchase_order_id="po-b")
        fixture.capture(T2 + timedelta(hours=1))
        second = cycle()
        self.assertEqual(served(), [Path(second["store"]).name, old.name])
        self.assertEqual(second["released"], {"held": {old.name: ["search_follow"]}})
        self.assertTrue(old.is_file())
        took(first["store"])   # now it has: the next cycle lets it go, off the disk too
        fixture.fake.set("public.app_purchase_order", "po-a", status="CLOSED")
        fixture.capture(T2 + timedelta(hours=2))
        third = cycle()
        self.assertEqual(served(), [Path(third["store"]).name, Path(second["store"]).name])
        self.assertEqual(third["released"]["layers"], [old.name])
        self.assertIn(old.name, third["pruned"]["removed"])
        self.assertFalse(old.exists())
        self.assertTrue(json.loads(pointer.read_text(encoding="utf-8"))["partial"])

    def test_link_degree_decides_the_backlink_cap_alike_on_both_bases_in_one_read(self):
        """``Base.degree``: whether an object gaining a link holds more than the cap is
        decided as an exact count would, on the SQLite generation and on Postgres, counted
        no further than the cap + 1 per end and in one read per 500 objects (11-11: a
        per-object full count took 6-9 s on a 160k-link hub)."""
        from ontology import delta
        from ontology.tests.test_delta import DeltaEquivalenceTests
        from ontology.tests.test_projection import T1
        from operating.pg import ontology_load

        fixture = DeltaEquivalenceTests("test_changed_records_equal_a_full_build_and_nothing_"
                                        "else_is_owned")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.capture(T1)
        store = fixture.full("gen1.sqlite")
        ontology_load.load(store, self.dsn, workers=1, replace=True, log=io.StringIO())
        with sqlite3.connect(store) as conn:
            exact = dict(conn.execute(
                "SELECT o, COUNT(*) FROM (SELECT from_object AS o FROM link_rows UNION ALL "
                "SELECT to_object FROM link_rows) GROUP BY o"))
            ids = [r[0] for r in conn.execute("SELECT object_id FROM objects")]
        ids.append("no-such-object")
        top = max(exact.values())
        self.assertGreaterEqual(top, 3)   # the fixture holds an object over a small cap
        bases = [delta.Base(store), delta.Base(store, postgres=self.dsn)]
        for base in bases:
            self.addCleanup(base.close)

        class Counted:
            def __init__(self, conn):
                self.conn, self.reads = conn, 0

            def execute(self, *args):
                self.reads += 1
                return self.conn.execute(*args)

        for base in bases:
            for cap in (0, 1, top - 1, top):
                real, base.conn = base.conn, Counted(base.conn)
                try:
                    got = base.degree(ids * 2, cap)   # duplicates name one object once
                    reads = base.conn.reads
                finally:
                    base.conn = real
                self.assertEqual(reads, 1, (base.postgres, cap))
                self.assertEqual(set(got), set(ids))
                for oid in ids:
                    held = exact.get(oid, 0)
                    self.assertEqual(got[oid] <= cap, held <= cap, (base.postgres, cap, oid))
                    if held <= cap:
                        self.assertEqual(got[oid], held, (base.postgres, cap, oid))

    def test_identifier_holders_are_read_per_kind_alike_on_both_bases(self):
        """``Base.holders``: the objects holding each (kind, value), of one binding or any,
        a value held by more than the cap counted and not followed, as one lookup per value
        did; read once per kind and 500 values, on SQLite and on Postgres."""
        from ontology import delta
        from ontology.tests.test_delta import DeltaEquivalenceTests
        from ontology.tests.test_projection import T1
        from operating.pg import ontology_load

        fixture = DeltaEquivalenceTests("test_changed_records_equal_a_full_build_and_nothing_"
                                        "else_is_owned")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.capture(T1)
        store = fixture.full("gen1.sqlite")
        ontology_load.load(store, self.dsn, workers=1, replace=True, log=io.StringIO())
        with sqlite3.connect(store) as conn:
            held: dict[tuple[str, str], set[tuple[str, str]]] = {}
            for kind, value, oid, binding in conn.execute(
                    "SELECT i.identifier_kind, i.normalized, i.object_id, o.binding_id FROM "
                    "identifiers i JOIN objects o ON o.object_id = i.object_id"):
                held.setdefault((kind, value), set()).add((oid, binding))
        keys = sorted(held) + [(sorted(held)[0][0], "no-such-value")]
        bindings = sorted({b for pairs in held.values() for _, b in pairs})
        top = max(len(v) for v in held.values())
        self.assertGreaterEqual(top, 2)   # a value over a small cap
        kinds = len({k for k, _ in keys})

        class Counted:
            def __init__(self, conn):
                self.conn, self.reads = conn, 0

            def execute(self, *args):
                self.reads += 1
                return self.conn.execute(*args)

        bases = [delta.Base(store), delta.Base(store, postgres=self.dsn)]
        for base in bases:
            self.addCleanup(base.close)
        for cap in (1, top - 1, top):
            for binding in (None, bindings[0]):
                want, over = set(), 0
                for key in keys:
                    oids = {o for o, b in held.get(key, ()) if binding in (None, b)}
                    if len(oids) > cap:
                        over += 1
                    else:
                        want |= oids
                for base in bases:
                    real, base.conn = base.conn, Counted(base.conn)
                    try:
                        with mock.patch.object(delta, "LOOKUP_CAP", cap):
                            got = base.holders(keys + keys[:3], binding)
                        reads = base.conn.reads
                    finally:
                        base.conn = real
                    self.assertEqual(got, (want, over), (base.postgres, cap, binding))
                    self.assertEqual(reads, kinds, (base.postgres, cap, binding))

    def test_lineage_links_of_the_asked_types_are_the_links_rows_of_those_types(self):
        """``Base.typed_links`` (the closure's lineage chains): the links of the asked types
        at either end of the objects, every one ``links_of`` returns of those types and no
        other, in one read per 500 objects, on SQLite and on Postgres."""
        from collections import Counter
        from ontology import delta
        from ontology.tests.test_delta import DeltaEquivalenceTests
        from ontology.tests.test_projection import T1
        from operating.pg import ontology_load

        fixture = DeltaEquivalenceTests("test_changed_records_equal_a_full_build_and_nothing_"
                                        "else_is_owned")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.capture(T1)
        store = fixture.full("gen1.sqlite")
        ontology_load.load(store, self.dsn, workers=1, replace=True, log=io.StringIO())
        with sqlite3.connect(store) as conn:
            ids = sorted(r[0] for r in conn.execute("SELECT object_id FROM objects"))
            types = sorted({r[0] for r in conn.execute("SELECT link_type FROM link_rows")})
        self.assertGreaterEqual(len(types), 2)
        bases = [delta.Base(store), delta.Base(store, postgres=self.dsn)]
        for base in bases:
            self.addCleanup(base.close)
        for base in bases:
            every = Counter((r["link_type"], r["from_object"], r["to_object"])
                            for r in base.links_of(ids))
            for asked in ([types[0]], types[1:], types, ["no-such-type"]):
                want = Counter({k: n for k, n in every.items() if k[0] in asked})
                reads = []
                real = base.conn

                class Counted:
                    def execute(self, *args):
                        reads.append(args[0])
                        return real.execute(*args)

                base.conn = Counted()
                try:
                    got = Counter((r["link_type"], r["from_object"], r["to_object"])
                                  for r in base.typed_links(ids, asked))
                finally:
                    base.conn = real
                self.assertEqual(got, want, (base.postgres, asked))
                self.assertEqual(len(reads), 1, (base.postgres, asked))

    def test_a_new_generation_loads_beside_the_served_one_and_swaps_in_at_once(self):
        """``ontology_swap``: generation 2 loads into ``ontology_next`` while generation 1
        is served, then one swap; every row read afterwards is generation 2's."""
        from ontology.tests.test_delta import DeltaEquivalenceTests
        from ontology.tests.test_projection import T1, T2
        from operating.pg import ontology_load, ontology_swap
        from operating.pg.ontology_parity import parity
        from unittest import mock
        import psycopg

        fixture = DeltaEquivalenceTests("test_changed_records_equal_a_full_build_and_nothing_"
                                        "else_is_owned")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.capture(T1)
        first = fixture.full("gen1.sqlite")
        ontology_load.load(first, self.dsn, workers=1, replace=True, log=io.StringIO())
        fixture.fake.set("public.app_purchase_order", "po-a", status="RECEIVED")
        fixture.capture(T2)
        second = fixture.full("gen2.sqlite")
        self.assertTrue(ontology_swap.prepare_next(self.dsn))
        with mock.patch.object(ontology_load, "SCHEMA", ontology_swap.NEXT):
            ontology_load.load(second, self.dsn, workers=1, log=io.StringIO())
        self.assertFalse(ontology_swap.prepare_next(   # resumed, kept
            self.dsn, sqlite3.connect(second).execute(
                "SELECT value FROM store_meta WHERE key = 'content_digest'").fetchone()[0]))
        self.assertEqual(parity(str(first), self.dsn, sample=20)["differing"], [])
        ontology_swap.swap(self.dsn)
        self.assertEqual(parity(str(second), self.dsn, sample=40)["differing"], [])
        with psycopg.connect(self.dsn) as pg:
            self.assertIsNone(pg.execute("SELECT 1 FROM pg_namespace WHERE nspname = "
                                         "'ontology_next'").fetchone())
            self.assertGreater(pg.execute("SELECT count(*) FROM ontology.links").fetchone()[0], 0)
            self.assertGreater(pg.execute("SELECT ontology.sq_data_version()").fetchone()[0], 0)
            # the steps' per-object contradicted read keeps its partial index (migration
            # 0013); the unread lead one is gone (0148)
            held = {r[0] for r in pg.execute(
                "SELECT indexname FROM pg_indexes WHERE schemaname = 'ontology' "
                "AND tablename = 'link_rows'")}
            self.assertIn("link_rows_contra_from", held)
            self.assertNotIn("link_rows_lead_from", held)
            # and the big tables their autovacuum options (migration 0014)
            options = dict(pg.execute(
                "SELECT relname, reloptions FROM pg_class WHERE relnamespace = "
                "'ontology'::regnamespace AND relname IN ('link_rows', 'value_cells')"))
            for table in ("link_rows", "value_cells"):
                self.assertIn("autovacuum_vacuum_insert_scale_factor=0.01",
                              options[table] or [], table)


if __name__ == "__main__":
    unittest.main()


class ServedReadsTests(unittest.TestCase):
    """How far the served data reaches into each capture (``delta_reads``): only a
    complete read whose earlier layers Postgres holds moves it (review 2dedd09881)."""

    def test_only_a_complete_settled_read_moves_the_served_position(self):
        from operating.pg.ontology_delta import merge_reads
        read = lambda at, state="complete", **extra: {"read_from": at, "state": state,
                                                      "left": 0, **extra}
        held = merge_reads(None, {"portal_api": read("t1"), "graph_mail": read("t1")},
                           settled=True)
        self.assertEqual(held["portal_api"]["served_through"], "t1")
        nxt = {"portal_api": read("t2", "capped", left=5),
               "graph_mail": read("t2", "skipped", reason="people_exclusion_unavailable"),
               "bc": read("t2", "exploded"), "teams": read("t2")}
        got = merge_reads(json.dumps(held), nxt, settled=False)
        self.assertEqual({s: (e["state"], e["served_through"]) for s, e in got.items()},
                         {"portal_api": ("capped", "t1"), "graph_mail": ("skipped", "t1"),
                          "bc": ("unknown", None), "teams": ("waiting", None)})
        self.assertEqual(got["portal_api"]["left"], 5)
        # an older cycle's read (a layer applied late) never moves a newer one back
        again = merge_reads(json.dumps(got), {"portal_api": read("t0")}, settled=True)
        self.assertEqual(again["portal_api"], got["portal_api"])
        # unreadable held or read: nothing held, nothing read
        for bad in ("not json", "[1]", json.dumps({"portal_api": "x"})):
            self.assertEqual(merge_reads(bad, {"teams": read("t3")}, settled=True),
                             {"teams": {**read("t3"), "reason": None,
                                        "served_through": "t3", "captured_through": None,
                                       "refresh_overdue": False}})
        # captured_through: the earlier of the read's start and the capture's own refresh
        stamps = lambda at, refreshed: {"read_from": at, "state": "complete", "left": 0,
                                        "refreshed_at": refreshed}
        got = merge_reads(None, {"teams": stamps("2026-11-18T10:00:00.000000Z",
                                                 "2026-11-17T08:00:00.000000Z"),
                                 "bc": stamps("2026-11-18T10:00:00.000000Z",
                                              "2026-11-18T11:00:00.000000Z"),
                                 "mc": stamps("2026-11-18T10:00:00.000000Z", "garbage")},
                          settled=True)
        self.assertEqual({s: e["captured_through"] for s, e in got.items()},
                         {"teams": "2026-11-17T08:00:00.000000Z",
                          "bc": "2026-11-18T10:00:00.000000Z", "mc": None})
        self.assertEqual(merge_reads(None, {"teams": {"state": "complete"}, "x": 3},
                                     settled=True), {})

    def test_the_served_freshness_follows_the_served_position(self):
        """11-18: mail, Teams and SharePoint were read in full every cycle, yet store_meta
        freshness kept their last full-build times (Nov 13 / 10 / 6), so every answer said
        the mail was 5 days stale. A served position newer than an entry moves it up; a
        capped read marks it partial; nothing older, no copy served while the source was
        out, no source without an entry and no unreadable value is touched."""
        import datetime as dt
        import psycopg
        from operating.pg import ontology_delta
        from ontology.delta import READS_KEY
        try:
            name, dsn = pg_testdb.create_db()
        except Exception as exc:  # noqa: BLE001 - no local server
            self.skipTest(f"no test database: {type(exc).__name__}")
        self.addCleanup(pg_testdb.drop_db, name)
        now = dt.datetime.now(dt.timezone.utc)
        at = lambda hours: (now - dt.timedelta(hours=hours)).isoformat()
        old = at(24 * 5)
        held = [{"source": "graph_mail", "captured_at": old, "lag_seconds": 444931,
                 "completeness": "complete", "stale": True},
                {"source": "sharepoint", "captured_at": old, "completeness": "partial",
                 "stale": True, "served_from": "persisted_capture", "label": "copy"},
                {"source": "teams", "captured_at": at(0.1), "completeness": "complete",
                 "stale": False},
                {"source": "portal_api", "captured_at": None, "completeness": "unknown",
                 "stale": False},
                {"source": "brain", "captured_at": None, "completeness": "unknown",
                 "stale": False}]
        with psycopg.connect(dsn, autocommit=True) as pg:
            pg.execute("CREATE SCHEMA ontology")
            pg.execute("CREATE TABLE ontology.store_meta (key text PRIMARY KEY, value text)")
            pg.execute("CREATE TABLE ontology.load_state (name text PRIMARY KEY)")
            pg.execute("INSERT INTO ontology.store_meta VALUES ('freshness', %s)",
                       (json.dumps(held),))

        def fresh():
            with psycopg.connect(dsn) as pg:
                value = pg.execute("SELECT value FROM ontology.store_meta WHERE key = "
                                   "'freshness'").fetchone()[0]
            try:
                return {e["source"]: e for e in json.loads(value)}
            except ValueError:
                return value
        read = lambda hours, state="complete", left=0: {"read_from": at(hours),
                                                        "state": state, "left": left,
                                                        "refreshed_at": at(hours + 0.01)}
        ontology_delta.note_reads(dsn, {"graph_mail": read(1), "sharepoint": read(1),
                                        "teams": read(2), "portal_api": read(3)}, [])
        ontology_delta.note_reads(dsn, {"portal_api": read(0.5, "capped", 7)}, [])
        got = fresh()
        self.assertEqual(got["graph_mail"]["captured_at"], at(1.01))
        self.assertFalse(got["graph_mail"]["stale"])
        self.assertTrue(3500 <= got["graph_mail"]["lag_seconds"] <= 3700)
        self.assertEqual(got["graph_mail"]["completeness"], "complete")
        # capped now: the last complete read's position, and partial
        self.assertEqual((got["portal_api"]["captured_at"], got["portal_api"]["completeness"]),
                         (at(3.01), "partial"))
        for kept in ("sharepoint", "teams", "brain"):     # a copy, a newer entry, no read
            self.assertEqual(got[kept], {e["source"]: e for e in held}[kept])
        with psycopg.connect(dsn, autocommit=True) as pg:
            pg.execute("UPDATE ontology.store_meta SET value = 'not json' WHERE key = "
                       "'freshness'")
        ontology_delta.note_reads(dsn, {"graph_mail": read(0.2)}, [])
        self.assertEqual(fresh(), "not json")
        with psycopg.connect(dsn) as pg:                  # the served position still moved
            reads = json.loads(pg.execute("SELECT value FROM ontology.store_meta WHERE key "
                                          "= %s", (READS_KEY,)).fetchone()[0])
        self.assertEqual(reads["graph_mail"]["served_through"], at(0.2))

    def test_a_dead_capture_stays_stale_however_recent_the_read(self):
        """Review 201871e7b7: a cycle reads the unchanged store of a capture that stopped
        (mail's 10 h outage, 11-12) completely every few minutes; the served freshness
        is the earlier of that read and the capture's own last refresh from its system,
        so a capture last refreshed 40 h ago stays 40 h old and stale. A read stating no
        refresh time moves nothing. A capped read marks the source partial, and a later
        complete read puts back the generation's own completeness."""
        import datetime as dt
        import psycopg
        from operating.pg import ontology_delta
        try:
            name, dsn = pg_testdb.create_db()
        except Exception as exc:  # noqa: BLE001 - no local server
            self.skipTest(f"no test database: {type(exc).__name__}")
        self.addCleanup(pg_testdb.drop_db, name)
        now = dt.datetime.now(dt.timezone.utc)
        at = lambda hours: (now - dt.timedelta(hours=hours)).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ")
        held = [{"source": s, "captured_at": at(48), "lag_seconds": 48 * 3600,
                 "completeness": "complete", "stale": True}
                for s in ("graph_mail", "teams", "portal_api", "sharepoint")]
        judged = {"graph_mail": {"messages": {"completeness": "complete"}},
                  "teams": {"chatMessages": {"completeness": "complete"},
                            "channelMessages": {"completeness": "partial"}},
                  "portal_api": {"purchase_orders": {"completeness": "complete"}}}
        with psycopg.connect(dsn, autocommit=True) as pg:
            pg.execute("CREATE SCHEMA ontology")
            pg.execute("CREATE TABLE ontology.store_meta (key text PRIMARY KEY, value text)")
            pg.execute("CREATE TABLE ontology.load_state (name text PRIMARY KEY)")
            pg.execute("INSERT INTO ontology.store_meta VALUES ('freshness', %s), "
                       "('relation_completeness', %s)", (json.dumps(held), json.dumps(judged)))

        def fresh():
            with psycopg.connect(dsn) as pg:
                return {e["source"]: e for e in json.loads(pg.execute(
                    "SELECT value FROM ontology.store_meta WHERE key = 'freshness'"
                ).fetchone()[0])}
        read = lambda hours, refreshed, state="complete", left=0: {
            "read_from": at(hours), "state": state, "left": left, "refreshed_at": refreshed}
        ontology_delta.note_reads(dsn, {
            "graph_mail": read(1 / 6, at(40)),      # dead capture, read 10 min ago
            "teams": read(1 / 6, at(0.5)),          # live capture
            "portal_api": read(1 / 6, None),        # no refresh time known
            "sharepoint": read(1 / 6, at(0.2), "capped", 3)}, [])
        got = fresh()
        mail = got["graph_mail"]
        self.assertEqual(mail["captured_at"], at(40))
        self.assertTrue(mail["stale"])
        self.assertTrue(40 * 3600 - 60 <= mail["lag_seconds"] <= 40 * 3600 + 60, mail)
        self.assertEqual((got["teams"]["captured_at"], got["teams"]["stale"]), (at(0.5), False))
        self.assertEqual(got["portal_api"]["captured_at"], at(48))    # nothing moved
        self.assertEqual((got["sharepoint"]["captured_at"], got["sharepoint"]["completeness"]),
                         (at(48), "partial"))
        # a capped read, then a complete one: partial, then the generation's own again
        ontology_delta.note_reads(dsn, {"portal_api": read(0.1, at(0.12), "capped", 2)}, [])
        self.assertEqual(fresh()["portal_api"]["completeness"], "partial")
        ontology_delta.note_reads(dsn, {"portal_api": read(0.05, at(0.06)),
                                        "teams": read(0.05, at(0.06))}, [])
        got = fresh()
        self.assertEqual((got["portal_api"]["completeness"], got["portal_api"]["captured_at"]),
                         ("complete", at(0.06)))
        self.assertEqual(got["teams"]["completeness"], "partial")   # as the build judged it

    def test_a_layer_over_one_postgres_refused_does_not_settle(self):
        from operating.pg import ontology_delta
        calls = []
        results = {"a": {"applied": False, "reason": "other_schema"},
                   "b": {"applied": True}, "c": {"applied": False,
                                                 "reason": "already_applied"}}

        def apply(layer, dsn, *, newer=(), settled=True):
            calls.append((layer, settled))
            return {"layer": layer, **results[layer]}

        quiet = {"_feed_mark": None, "recompute_whole_steps": {"pending": False},
                 "recompute_person_links": {"pending": False}, "refresh_repeats": {}}
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(ontology_delta, "apply_layer",
                                                  side_effect=apply))
            for name, value in quiet.items():
                stack.enter_context(mock.patch.object(ontology_delta, name,
                                                      return_value=value))
            ontology_delta.apply_listed(["b", "a"], "dsn")   # newest first
            # a layer below refused (other schema): the newer one applies unsettled
            self.assertEqual(calls, [("a", True), ("b", False)])
            calls.clear()
            ontology_delta.apply_listed(["b", "c"], "dsn")
            # one below already applied: settled
            self.assertEqual(calls, [("c", True), ("b", True)])


class TextInPlaceTests(unittest.TestCase):
    """The text step (``ontology_delta._diff_text``): a field whose newer capture holds the
    same text takes its new handle and citation in place; its chunks and words are not
    deleted and written again. What search reads is a full rewrite's, row for row."""

    @classmethod
    def setUpClass(cls):
        cls.name, cls.dsn = pg_testdb.create_db()
        cls.addClassCleanup(pg_testdb.drop_db, cls.name)
        import psycopg
        with psycopg.connect(cls.dsn, autocommit=True) as pg:
            for migration in MIGRATIONS:
                pg.execute(migration.read_text(encoding="utf-8"))

    FIELD = ("document_kind", "sender_class", "markings")

    def _layer(self, fields):
        """A layer file holding ``fields``: (object, handle, citation, path, digest, chunks)."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "layer.sqlite"
        with closing_sqlite(path) as conn:
            conn.execute("CREATE TABLE text_fields (field_id INTEGER PRIMARY KEY, object_id TEXT, "
                         "version_handle TEXT, citation TEXT, field_path TEXT, document_kind TEXT, "
                         "sender_class TEXT, markings TEXT, text_digest TEXT)")
            conn.execute("CREATE TABLE text_chunks (field_id INTEGER, start INTEGER, body BLOB)")
            for n, (obj, handle, cite, fpath, digest, chunks) in enumerate(fields, 1):
                conn.execute("INSERT INTO text_fields VALUES (?, ?, ?, ?, ?, 'mail', 'internal', "
                             "'[]', ?)", (n, obj, handle, cite, fpath, digest))
                for start, body in chunks:
                    conn.execute("INSERT INTO text_chunks VALUES (?, ?, ?)",
                                 (n, start, zlib.compress(body.encode("utf-8"))))
            conn.commit()
        return sqlite3.connect(path)

    def _apply(self, cur, layer, owned, *, in_place=True):
        from operating.pg import ontology_delta
        cur.execute("CREATE TEMP TABLE owned (object_id text PRIMARY KEY) ON COMMIT DROP")
        for oid in owned:
            cur.execute("INSERT INTO owned VALUES (%s)", (oid,))
        with contextlib.ExitStack() as stack:
            if not in_place:   # the old path: every moved field written again
                stack.enter_context(mock.patch.object(
                    ontology_delta.comms, "sealing", return_value=True))
                stack.enter_context(mock.patch.object(
                    ontology_delta, "_chunk_sealer", return_value=lambda n, f, body: body))
            return ontology_delta._diff_text(layer, cur, json.dumps(sorted(owned)))

    def _search_rows(self, cur):
        """What search reads, without the row numbers a writer mints: each field, each of its
        chunks, each chunk's words."""
        cur.execute("SELECT object_id, version_handle, citation, field_path, document_kind, "
                    "sender_class, markings, text_digest FROM ontology.text_fields")
        fields = sorted(cur.fetchall())
        cur.execute("SELECT f.object_id, f.field_path, c.start, c.body FROM ontology.text_chunks c "
                    "JOIN ontology.text_fields f ON f.field_id = c.field_id")
        chunks = sorted((r[0], r[1], r[2], bytes(r[3])) for r in cur.fetchall())
        cur.execute("SELECT f.object_id, f.field_path, c.start, w.words::text FROM "
                    "ontology.chunk_words w JOIN ontology.text_chunks c ON c.chunk_id = "
                    "w.chunk_id JOIN ontology.text_fields f ON f.field_id = c.field_id")
        words = sorted(cur.fetchall())
        return fields, chunks, words

    def test_a_restamped_field_keeps_its_chunks_and_words_and_search_reads_the_same(self):
        import psycopg
        served = [("O:1", "h:1@a-1", "c1", "body", "d1",
                   [(0, "purchase order PO-1001 for Croda"), (33, "delivery next week")]),
                  ("O:2", "h:2@a-1", "c2", "body", "d2", [(0, "old text of two")]),
                  ("O:3", "h:3@a-1", "c3", "body", "d3", [(0, "a gone field")])]
        newer = [("O:1", "h:1@a-9", "c1b", "body", "d1",            # restamp: same text
                  [(0, "purchase order PO-1001 for Croda"), (33, "delivery next week")]),
                 ("O:2", "h:2@a-9", "c2b", "body", "d2b", [(0, "new text of two")]),
                 ("O:4", "h:4@a-9", "c4", "body", "d4", [(0, "a new object")])]
        owned = ["O:1", "O:2", "O:3", "O:4"]
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            for table in ("chunk_words", "text_chunks", "text_fields"):
                pg.execute(f"DELETE FROM ontology.{table}")
            with pg.transaction(), pg.cursor() as cur:
                self._apply(cur, self._layer(served), owned)
            before = pg.execute(
                "SELECT c.chunk_id, w.xmin::text FROM ontology.chunk_words w JOIN "
                "ontology.text_chunks c ON c.chunk_id = w.chunk_id JOIN ontology.text_fields f "
                "ON f.field_id = c.field_id WHERE f.object_id = 'O:1' ORDER BY 1").fetchall()
            self.assertEqual(len(before), 2)
            results = {}
            for in_place in (True, False):
                tx = pg.transaction()
                tx.__enter__()
                try:
                    with pg.cursor() as cur:
                        report = self._apply(cur, self._layer(newer), owned, in_place=in_place)
                        results[in_place] = (report, self._search_rows(cur), cur.execute(
                            "SELECT c.chunk_id, w.xmin::text FROM ontology.chunk_words w JOIN "
                            "ontology.text_chunks c ON c.chunk_id = w.chunk_id JOIN "
                            "ontology.text_fields f ON f.field_id = c.field_id WHERE "
                            "f.object_id = 'O:1' ORDER BY 1").fetchall())
                finally:
                    tx.__exit__(psycopg.Rollback, psycopg.Rollback(), None)
        (moved, rows_in_place, o1_in_place) = results[True]
        (whole, rows_whole, o1_whole) = results[False]
        # search reads the same fields, chunks and words either way
        self.assertEqual(rows_in_place, rows_whole)
        fields = rows_in_place[0]
        self.assertIn(("O:1", "h:1@a-9", "c1b", "body", "mail", "internal", "[]", "d1"), fields)
        self.assertEqual(sorted(f[0] for f in fields), ["O:1", "O:2", "O:4"])
        # in place: O:1's chunk and word rows are the very rows served before (not rewritten)
        self.assertEqual(o1_in_place, before)
        self.assertEqual((moved["moved.text_fields"], moved["deleted.chunk_words"]), (1, 2))
        # the old path deleted and wrote O:1 again
        self.assertNotEqual([r[0] for r in o1_whole], [r[0] for r in before])
        self.assertEqual((whole["moved.text_fields"], whole["deleted.chunk_words"]), (0, 4))
        self.assertEqual(whole["text_in_place"], "off_while_sealing")


def closing_sqlite(path):
    return contextlib.closing(sqlite3.connect(path))
