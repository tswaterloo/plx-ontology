"""The link slice kept in Postgres (migration 0028, CC-P-07): ``ontology.link_marks``.

Live 11-13..11-14: every host's first read of a data version scanned the whole 128 GB
link_rows for the link slice (213 calls, 316-421 s each). Rebuilt by ``link_marks.refresh``
and carried over a delta layer by its apply, a reader takes it from a few rows instead, only
while it is current.
Checked here at the boundary: the
slice a reader gets equals the composed read on every evidence shape after a refresh; it is
not used (readers fall back to link_rows; nothing refuses the write itself) after any later
write (to the table, straight to a partition, an update, a delete, a TRUNCATE), a write during the refresh, a moved data version or generation, other gated
schemes, a new partition, another table or counts not kept; a layer's fold keeps it current
and covering; a whole facts read takes it without reading a link_rows range; undo drops it;
an apply's command line (train, steps, link_apply, link_partitions) refreshes it after.
Migration 0109: a refresh after writes reads only the link types Postgres logged as changed
and keeps the very rows a full build keeps; a write the log cannot attribute, a new basis
(code, SQL functions, schemes), new partition files, a missing trigger, a state not kept or
a failed build that counted layers in each make it a full build that says why; a layer the
slice carried is not logged; adopt starts the log from a current slice and only then.
Scratch Postgres database, no network, no credentials. Evidence: isolated-fixture.
"""

from __future__ import annotations

import io
import os
import tempfile
import unittest
from unittest import mock

from operating.tests import pg_testdb
from operating.tests.test_pg_schema_migrate import MIGRATIONS

TEXTS = {9001: "graph-mail://m/1", 9002: "api://public.x/1", 9003: 'graph-mail://q"x',
         9004: "sharepoint://s/2", 9005: "teams-chat://c/3"}
SKELETONS = {9101: '["%s","%s"]', 9102: '["sharepoint://lit/9","%s"]', 9103: '{"a":"%s"}',
             9104: '["100%% api://p","%s"]', 9105: '["x\\u0041","%s"]', 9106: '["%s"]'}
ROWS = [  # (id, type, evidence_id, ek, slots, evidence_handles, superseded_at)
    ("L1", "A.b", 9101, 2, [9001, 9002], None, None),
    ("L2", "A.b", 9102, 1, [9004], None, "2026-01-02T00:00:00Z"),
    ("L3", "A.b", 9101, 2, [9003, 9004], None, None),   # an odd slot text
    ("L4", "C.d", 9103, 1, [9005], None, None),         # not an array
    ("L5", "C.d", 9104, 1, [9001], None, "2025-05-05"),
    ("L6", "C.d", 9105, 1, [9004], None, None),
    ("L7", "C.d", 9106, 2, [9002, 9005], None, None),   # a surplus slot
    ("L8", "E.f", None, 0, [], '["graph-mail://p/7"]', "not a time"),
    ("L9", "E.f", 9101, 2, [9004, 9005, 9001], None, None),
]
INSERT = ("INSERT INTO ontology.link_rows (link_id, link_type, from_object, to_object, tier, "
          "binding_kind, why_not, markings, recorded_at, reason, evidence_id, ek, slots, "
          "evidence_handles, superseded_at) VALUES (%s, %s, 'a', 'b', 'T1', 'key', '', %s, "
          "'2026-01-01', 'r', %s, %s, %s, %s, %s)")


def _insert(pg, rows):
    pg.execute("SELECT pg_stat_force_next_flush()")   # the counts shared at once
    for lid, ltype, evidence, ek, slots, plain, until in rows:
        pg.execute(INSERT, (lid, ltype, f'["m{lid[-1]}"]', evidence, ek, slots, plain, until))


class LinkMarks(unittest.TestCase):
    plain = False   # link_rows partitioned (a new database)
    layers = __import__("itertools").count(1)

    def setUp(self):
        import psycopg
        name, self.dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, name)
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            for migration in MIGRATIONS:
                if self.plain and migration.name.startswith("0017"):
                    # a table holding rows stays plain (the served one until DI-03)
                    _insert(pg, ROWS[-1:])
                pg.execute(migration.read_text(encoding="utf-8"))
            if self.plain:
                pg.execute("DELETE FROM ontology.link_rows")
            kind = pg.execute("SELECT relkind FROM pg_class "
                              "WHERE oid = 'ontology.link_rows'::regclass").fetchone()[0]
            self.assertEqual(kind, "r" if self.plain else "p")
            for tid, text in TEXTS.items():
                pg.execute("INSERT INTO ontology.link_texts VALUES (%s, %s)", (tid, text))
            for kid, text in SKELETONS.items():
                pg.execute("INSERT INTO ontology.link_skeletons VALUES (%s, %s)", (kid, text))
            _insert(pg, ROWS)
        facts_dir = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, facts_dir, True)
        self.enterContext(mock.patch.dict(os.environ, {"PLX_PG_FACTS_DIR": facts_dir}))

    def sql(self, *statements):
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            pg.execute("SELECT pg_stat_force_next_flush()")   # the counts shared at once
            out = None
            for statement in statements:
                cur = pg.execute(*statement) if isinstance(statement, tuple) else \
                    pg.execute(statement)
                out = cur.fetchall() if cur.description else out
            return out

    def as_superuser(self, *statements):
        """``statements`` on one connection as the cluster's superuser login (scratch_db), or
        None when this cluster gives the run none."""
        import psycopg
        from operating.pg import scratch_db
        try:
            pg = psycopg.connect(scratch_db.superuser_dsn(self.dsn), autocommit=True)
        except psycopg.OperationalError:
            return None
        with pg:
            if not pg.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user"
                              ).fetchone()[0]:
                return None
            out = None
            for statement in statements:
                cur = pg.execute(*statement) if isinstance(statement, tuple) else \
                    pg.execute(statement)
                out = cur.fetchall() if cur.description else out
            return out

    def reader(self):
        from operating.pg.ontology_reader import PgStoreReader
        reader = PgStoreReader.open(self.dsn, only=False)
        self.addCleanup(reader.close)
        return reader

    def slice_of(self, kept: bool):
        """The link slice a reader gets: from the kept rows (not taken when not current:
        None) or composed from link_rows the generic way."""
        from operating import ontology_tools as ot, ontology_tools_traverse as tt
        reader = self.reader()
        if kept:
            rows = reader.link_marks(sorted(tt.GATED_SCHEMES))
            return None if rows is None else tt._folded_slices(rows)
        reader.slice_rows = lambda kind, schemes, **kw: None
        tools = tt.TraverseTools(ot.OntologyTools(reader, ot.ReadPolicy("plx", {})))
        with reader.lock:
            return tools._slices("link")

    def refresh(self, **kw):
        from operating.pg import link_marks
        return link_marks.refresh(self.dsn, workers=2, log=io.StringIO(), settle=0, **kw)

    def assertCovers(self, kept, composed):
        """Every marking and gated handle of the composed slice is kept, with an end at
        least as late (more is allowed: a slice may only look less covered)."""
        for name, (marks, handles) in composed.items():
            self.assertIn(name, kept)
            got_marks, got_handles = kept[name]
            for mark, until in marks.items():
                self.assertGreaterEqual(got_marks.get(mark, ""), until, (name, mark))
            if handles is None:
                self.assertIsNone(got_handles, name)
                continue
            if got_handles is None:
                continue   # past the cap: no handle is taken as checked
            for handle, until in handles.items():
                self.assertGreaterEqual(got_handles.get(handle, ""), until, (name, handle))

    def kept_now(self):
        from operating import ontology_tools_traverse as tt
        return self.reader().link_marks(sorted(tt.GATED_SCHEMES)) is not None

    def test_a_refresh_keeps_the_composed_slice_exactly(self):
        self.assertIsNone(self.slice_of(True), "never built: read from link_rows")
        out = self.refresh()
        self.assertTrue(out["readers_use_it"], out)
        composed = self.slice_of(False)
        self.assertEqual(self.slice_of(True), composed)
        # one type alone, as a call's typed read asks it
        from operating import ontology_tools_traverse as tt
        rows = self.reader().link_marks(sorted(tt.GATED_SCHEMES), "C.d")
        self.assertEqual(tt._folded_slices(rows), {"C.d": composed["C.d"]})
        # the slice_rows entry every caller goes through takes the kept rows
        reader = self.reader()
        with mock.patch.object(reader, "link_odd", side_effect=AssertionError("scanned")):
            self.assertEqual(tt._folded_slices(reader.slice_rows("link", sorted(
                tt.GATED_SCHEMES))), composed)
        self.assertTrue(self.refresh()["readers_use_it"], "a second refresh is the same")
        self.assertEqual(self.slice_of(True), composed)

    def test_any_later_write_sends_readers_to_link_rows_until_a_refresh(self):
        leaf = self.sql("SELECT relid::regclass::text FROM pg_partition_tree("
                        "'ontology.link_rows') WHERE isleaf LIMIT 1")
        target = leaf[0][0] if leaf else "ontology.link_rows"
        writes = [
            ("an insert", (INSERT, ("W1", "Q.q", '["secret"]', None, 0, [], "[]", None))),
            # straight into a partition, past anything on the parent (review b560a49f98)
            ("a write to a leaf", (INSERT.replace("ontology.link_rows", target),
                                   ("W2", "Q.r", '["secret"]', None, 0, [], "[]", None))),
            ("an update", ("UPDATE ontology.link_rows SET markings = '[\"hr\"]' "
                           "WHERE link_id = 'L2'",)),
            ("a supersede", ("UPDATE ontology.link_rows SET superseded_at = '2026-02-02' "
                             "WHERE link_id = 'L1'",)),
            ("a delete", ("DELETE FROM ontology.link_rows WHERE link_id = 'L6'",)),
        ]
        for what, statement in writes:
            self.assertTrue(self.refresh()["readers_use_it"], what)
            self.sql(statement)
            self.assertFalse(self.kept_now(), what)
            self.assertIsNone(self.slice_of(True), what)
            self.assertTrue(self.refresh()["readers_use_it"], what)
            self.assertEqual(self.slice_of(True), self.slice_of(False), what)
        kept = self.slice_of(True)
        self.assertIn('["secret"]', kept["Q.q"][0])
        self.assertIn('["secret"]', kept["Q.r"][0])
        self.assertIn('["hr"]', kept["A.b"][0])
        self.sql(f"TRUNCATE {target}")
        self.assertFalse(self.kept_now(), "a truncate")

    def test_a_state_it_cannot_vouch_for_reads_link_rows(self):
        from operating import ontology_tools_traverse as tt
        self.assertTrue(self.refresh()["readers_use_it"])
        # other gated schemes than the ones it was built for
        self.assertIsNone(self.reader().link_marks(["graph-mail"]))
        # a load or a delta layer moved the data version (no link written)
        self.sql("INSERT INTO ontology.load_state (name, value, updated_at) VALUES "
                 "('delta:x', '{}', now() + interval '1 hour')")
        self.assertFalse(self.kept_now())
        self.assertTrue(self.refresh()["readers_use_it"])
        # another generation
        self.sql("INSERT INTO ontology.load_state (name, value) VALUES ('generation', "
                 "'{\"content_digest\": \"other\"}') ON CONFLICT (name) DO UPDATE SET "
                 "value = excluded.value, updated_at = ontology.load_state.updated_at")
        self.assertFalse(self.kept_now())
        self.assertTrue(self.refresh()["readers_use_it"])
        # migration 0108 uses a deterministic statement-trigger counter (not pgstat), so
        # track_counts = off still vouches; disabling the trigger fails closed to False.
        vouched = self.as_superuser("SET track_counts = off", (
            "SELECT ontology.link_marks_vouched(%s::text[])", (sorted(tt.GATED_SCHEMES),)))
        if vouched is not None:
            self.assertEqual(vouched[0][0], True)
        self.sql("ALTER TABLE ontology.link_rows DISABLE TRIGGER link_marks_bump")
        self.assertFalse(self.kept_now())
        self.assertTrue(self.refresh()["readers_use_it"])
        # a partition swapped in (a rebuild's fill): the leaves differ
        if not self.plain:
            self.sql("CREATE TABLE ontology.lr_swap (LIKE ontology.link_rows INCLUDING DEFAULTS "
                     "INCLUDING CONSTRAINTS)",
                     "INSERT INTO ontology.lr_swap (link_id, link_type, from_object, to_object, "
                     "tier, binding_kind, why_not, markings, recorded_at, reason, "
                     "evidence_handles) VALUES ('S1', 'Z.z', 'a', 'b', 'T1', 'key', '', "
                     "'[\"secret\"]', '2026-01-01', 'r', '[]')")
            self.assertTrue(self.refresh()["readers_use_it"])
            self.sql("ALTER TABLE ontology.link_rows ATTACH PARTITION ontology.lr_swap "
                     "FOR VALUES IN ('Z.z')")
            self.assertFalse(self.kept_now())
            self.assertTrue(self.refresh()["readers_use_it"])
            self.assertIn('["secret"]', self.slice_of(True)["Z.z"][0])
        else:   # another table under the name (the plain-to-partitioned conversion)
            self.sql("ALTER TABLE ontology.link_rows RENAME TO link_rows_old",
                     "CREATE TABLE ontology.link_rows (LIKE ontology.link_rows_old INCLUDING ALL)",
                     "INSERT INTO ontology.link_rows SELECT * FROM ontology.link_rows_old")
            self.assertFalse(self.kept_now(), "another table: never vouched for")
        # undo: an older schema (no kept slice), read from link_rows, no error
        from operating.pg import link_marks
        link_marks.undo(self.dsn)
        self.assertIsNone(self.reader().link_marks(sorted(tt.GATED_SCHEMES)))
        self.assertFalse(link_marks.refresh(self.dsn, settle=0)["readers_use_it"])

    def build(self):
        """The build record (``ontology.link_marks_build``) as ``status`` gives it."""
        import psycopg
        from operating.pg import link_marks
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            return link_marks.status(pg)["build"]

    def work_tables(self):
        return self.sql("SELECT relname FROM pg_class c JOIN pg_namespace n ON "
                        "n.oid = c.relnamespace WHERE nspname = 'ontology' AND relname IN "
                        "('link_marks_parts', 'link_marks_next', 'link_marks_catchup')")

    def test_a_write_outside_a_layer_during_the_build_leaves_it_unkept(self):
        from operating.pg import link_marks
        real = link_marks._bounds

        def write_then_bounds(conn, pieces):
            self.sql((INSERT, ("D1", "A.b", '["late"]', None, 0, [], "[]", None)))
            return real(conn, pieces)

        with mock.patch.object(link_marks, "_bounds", side_effect=write_then_bounds):
            out = self.refresh()
        self.assertFalse(out["readers_use_it"], out)
        self.assertEqual(out["phase"], "building")
        self.assertIsNotNone(out["build"]["failed_at"], out)
        self.assertFalse(out["build"]["active"])
        self.assertEqual(out["build"]["why"], link_marks.FAILED)
        self.assertEqual(self.work_tables(), [], "a failed build leaves no tables")
        self.assertTrue(self.refresh()["readers_use_it"])
        self.assertIn('["late"]', self.slice_of(True)["A.b"][0])
        self.assertIsNone(self.build()["failed_at"], "a kept build clears the failure")

    def test_layers_go_on_during_the_build_and_are_caught_up_at_a_short_swap(self):
        # review 3f30c615a8: the rebuild held the delta layers off for the whole read
        # (30-60 min on served); now they write beside it and the swap holds them seconds
        import psycopg
        from operating.pg import link_marks
        real = link_marks._bounds
        seen = []
        moved = INSERT.replace("'a', 'b'", "'a2', 'b'")

        def layers_during_the_read(conn, pieces):
            with psycopg.connect(self.dsn, autocommit=True) as other:
                seen.append(other.execute(
                    f"SELECT pg_try_advisory_lock({link_marks.WRITERS_LOCK})").fetchone()[0])
                other.execute(f"SELECT pg_advisory_unlock({link_marks.WRITERS_LOCK})")
            seen.append(self.kept_now())   # readers: not kept while it builds
            # two layers, each in its own transaction: the build counts both in
            self.fold([(moved, ("G1", "G.g", '["mid"]', None, 0, [],
                                '["sharepoint://g/1"]', None))])
            self.fold([("UPDATE ontology.link_rows SET from_object = 'a2', "
                        "markings = '[\"later\"]' WHERE link_id = 'L4'",)])
            return real(conn, pieces)

        with mock.patch.object(link_marks, "_bounds", side_effect=layers_during_the_read):
            out = self.refresh()
        self.assertEqual(seen, [True, False], "a layer takes the lock mid-build")
        self.assertTrue(out["readers_use_it"], out)
        self.assertEqual(out["build"]["layers"], 2)
        kept, composed = self.slice_of(True), self.slice_of(False)
        self.assertCovers(kept, composed)
        self.assertIn('["mid"]', kept["G.g"][0])
        self.assertIn('["later"]', kept["C.d"][0])
        self.assertEqual(self.work_tables(), [])
        # the next layer carries the kept slice as before
        current, added = self.fold([(moved, ("G2", "G.g", '["next"]', None, 0, [], "[]",
                                             None))])
        self.assertTrue(current)
        self.assertTrue(self.kept_now())

    def test_a_layer_under_way_at_the_start_fails_the_build_and_records_it(self):
        import psycopg
        from operating.pg import link_marks
        self.sql((INSERT, ("W1", "A.b", '["w"]', None, 0, [], "[]", None)))
        with psycopg.connect(self.dsn, autocommit=True) as layer:
            layer.execute(f"SELECT pg_advisory_lock({link_marks.WRITERS_LOCK})")
            with mock.patch.object(link_marks, "WRITERS_WAIT_SECONDS", 0.2):
                out = self.refresh()
        self.assertFalse(out["readers_use_it"])
        self.assertIn("writers' lock", out["build"]["why"])
        self.assertIsNotNone(out["build"]["failed_at"])
        self.assertTrue(self.refresh()["readers_use_it"])
        self.assertIn('["w"]', self.slice_of(True)["A.b"][0])

    def test_a_failing_worker_records_its_time_and_the_back_off_holds(self):
        # live 11-15 5:57 AM ET: the build died (its own workers deadlocked) with why NULL,
        # so no back-off applied and every layer would have started it again
        from operating.pg import link_marks
        with mock.patch.object(link_marks, "_STAGE", link_marks._STAGE + " nonsense"):
            out = self.refresh()
        self.assertFalse(out["readers_use_it"], out)
        self.assertIsNotNone(out["build"]["failed_at"], out)
        self.assertTrue(out["build"]["why"].startswith("SyntaxError"), out["build"])
        self.assertEqual(self.work_tables(), [])
        with mock.patch.object(link_marks, "refresh", side_effect=AssertionError("again")):
            later = link_marks.refresh_if_stale(self.dsn, retry_after=3600)
            self.assertTrue(later.get("retry_later"), later)
            self.assertEqual(link_marks.start_rebuild(self.dsn), "never_built")
        # a build killed mid-way (active, nobody holds the lock): its start backs off too
        self.sql("UPDATE ontology.link_marks_build SET active = true, failed_at = NULL, "
                 "started_at = now() - interval '10 minutes'")
        with mock.patch.object(link_marks, "refresh", side_effect=AssertionError("again")):
            self.assertTrue(link_marks.refresh_if_stale(self.dsn, retry_after=3600)
                            .get("retry_later"))
        out = link_marks.refresh_if_stale(self.dsn, retry_after=60, workers=2,
                                          log=io.StringIO(), settle=0)
        self.assertTrue(out["readers_use_it"], out)

    def test_workers_never_write_the_same_key_and_lose_no_row(self):
        # the 11-15 deadlock: two workers' INSERT ... ON CONFLICT on one key from different
        # link-id ranges. Every range here shares the keys; one range per link, 8 workers.
        from operating.pg import link_marks
        for n in (1, 10, 60):
            self.sql("DELETE FROM ontology.link_rows")
            self.sql(*[(INSERT, (f"K{i:03d}", "S.s", '["same"]', 9101, 2, [9001, 9004],
                                 None, f"2026-03-{1 + i % 28:02d}" if i % 3 else None))
                       for i in range(n)])
            ids = [row[0] for row in self.sql("SELECT link_id FROM ontology.link_rows "
                                              "ORDER BY link_id COLLATE \"C\"")]
            staged = []

            def every_link(conn, pieces):
                # its one index: the generated id's primary key (LM-MIG), nothing on the
                # slice's key for two workers to wait on
                staged.append(self.sql(
                    "SELECT array_agg(a.attname::text || ':' || i.indisprimary::text) "
                    "FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND "
                    "a.attnum = ANY (i.indkey) WHERE i.indrelid = "
                    "'ontology.link_marks_parts'::regclass")[0][0])
                return [None, *ids[1:], None]

            with mock.patch.object(link_marks, "_bounds", side_effect=every_link):
                out = link_marks.refresh(self.dsn, workers=8, log=io.StringIO(), settle=0,
                                         full=True)
            self.assertTrue(out["readers_use_it"], (n, out))
            self.assertEqual(staged, [["id:true"]],
                             "the staging table has no slice key to wait on")
            self.assertEqual(self.slice_of(True), self.slice_of(False), n)
            self.assertEqual(self.sql("SELECT count(*) FROM ontology.link_marks "
                                      "GROUP BY link_type, markings, handle "
                                      "HAVING count(*) > 1"), [], n)

    def test_the_swap_is_whole_or_nothing(self):
        import threading
        import psycopg
        from operating.pg import link_marks
        composed = self.slice_of(False)
        # a reader holding the old table through every swap: nothing changes, recorded
        with psycopg.connect(self.dsn) as held:
            held.execute("SELECT count(*) FROM ontology.link_marks")
            with mock.patch.object(link_marks, "SWAP_TRIES", 2), \
                    mock.patch.object(link_marks, "SWAP_LOCK_TIMEOUT_MS", 100):
                out = self.refresh()
            self.assertEqual(held.execute("SELECT phase FROM ontology.link_marks_state"
                                          ).fetchone()[0], "building")
            held.rollback()
        self.assertFalse(out["readers_use_it"], out)
        self.assertIn("readers held", out["build"]["why"])
        self.assertEqual(self.work_tables(), [])
        # readers through a build and its swap: no slice, or the whole one; the grants of
        # the old table carried to the one swapped in (the API's role reads it)
        self.sql("GRANT SELECT ON ontology.link_marks TO PUBLIC")
        from operating import ontology_tools_traverse as tt
        got, stop, reader = [], threading.Event(), self.reader()

        def read():
            while not stop.is_set():
                rows = reader.link_marks(sorted(tt.GATED_SCHEMES))
                got.append(None if rows is None else tt._folded_slices(rows))

        thread = threading.Thread(target=read)
        thread.start()
        try:
            self.assertTrue(self.refresh()["readers_use_it"])
        finally:
            stop.set()
            thread.join()
        for slice_ in got + [self.slice_of(True)]:
            self.assertIn(slice_, (None, composed))
        self.assertEqual(self.slice_of(True), composed)
        self.assertTrue(self.sql("SELECT has_table_privilege('public', "
                                 "'ontology.link_marks', 'SELECT')")[0][0])
        self.assertEqual(self.sql("SELECT conname FROM pg_constraint WHERE conrelid = "
                                  "'ontology.link_marks'::regclass AND contype = 'p'"),
                         [("link_marks_pkey",)])

    def test_a_layer_starts_one_rebuild_apart_only_after_a_first_build(self):
        import psycopg
        from operating.pg import link_marks
        with mock.patch("subprocess.Popen") as popen:
            self.assertEqual(link_marks.start_rebuild(self.dsn), "never_built")
            self.assertTrue(self.refresh()["readers_use_it"])
            self.sql((INSERT, ("B1", "A.b", '["b"]', None, 0, [], "[]", None)))
            with psycopg.connect(self.dsn, autocommit=True) as other:
                other.execute(f"SELECT pg_advisory_lock({link_marks.LOCK})")
                self.assertEqual(link_marks.start_rebuild(self.dsn), "busy")
            with mock.patch.object(link_marks, "_last_start", 0.0), \
                    mock.patch.dict(os.environ, {"PLX_LINK_MARKS_LOG": os.devnull}):
                self.assertEqual(link_marks.start_rebuild(self.dsn), "started")
                self.assertEqual(link_marks.start_rebuild(self.dsn), "started_lately")
            self.sql("UPDATE ontology.link_marks_build SET failed_at = now()")
            with mock.patch.object(link_marks, "_last_start", 0.0):
                self.assertEqual(link_marks.start_rebuild(self.dsn), "retry_later")
        self.assertEqual(popen.call_count, 1)
        args, kw = popen.call_args
        self.assertIn("--if-stale", args[0])
        self.assertTrue(kw["start_new_session"])
        self.assertIs(kw["stdin"], __import__("subprocess").DEVNULL)

    def test_a_role_that_may_not_write_it_never_tries(self):
        # the API's read-only role: every API process started a refresh that failed
        import psycopg
        from operating.pg import link_marks
        self.assertTrue(self.refresh()["readers_use_it"])
        self.sql((INSERT, ("P1", "A.b", '["p"]', None, 0, [], "[]", None)))
        self.assertFalse(self.kept_now())
        login, role = self._login(), f"plx_marks_reader_{os.getpid()}_{int(self.plain)}"
        made = self.as_superuser(
            f"DROP ROLE IF EXISTS {role}",
            f"CREATE ROLE {role} NOLOGIN",
            f"GRANT USAGE ON SCHEMA ontology TO {role}",
            f"GRANT SELECT ON ALL TABLES IN SCHEMA ontology TO {role}",
            f"GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA ontology TO {role}",
            f"GRANT {role} TO {login}")
        if made is None:
            self.skipTest("no superuser login on this cluster to make a read-only role")
        self.addCleanup(self.as_superuser, f"DROP OWNED BY {role}",
                        f"DROP ROLE IF EXISTS {role}")
        with mock.patch.object(link_marks, "refresh", side_effect=AssertionError):
            out = link_marks.refresh_if_stale(self._as_role(role))
        self.assertTrue(out.get("not_writable"), out)
        self.assertFalse(out["readers_use_it"])
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            self.assertEqual(pg.execute("SELECT phase FROM ontology.link_marks_state"
                                        ).fetchone()[0], "kept", "never reset")

    def _login(self):
        return self.sql("SELECT quote_ident(current_user)")[0][0]

    def _as_role(self, role):
        from psycopg.conninfo import conninfo_to_dict, make_conninfo
        parts = conninfo_to_dict(self.dsn)
        return make_conninfo(**{**parts, "options": f"{parts.get('options', '')} -c role={role}"})

    def fold(self, statements):
        """A layer's transaction as ``ontology_delta.apply_layer`` runs it: current or not
        before it writes, its link writes, its data version moved, the fold."""
        import psycopg
        from operating.pg import link_marks
        with psycopg.connect(self.dsn) as pg:
            pg.execute("SELECT pg_stat_force_next_flush()")
            with pg.cursor() as cur:
                cur.execute(f"SELECT pg_advisory_xact_lock({link_marks.WRITERS_LOCK})")
                start = link_marks.layer_start(cur)
                cur.execute("CREATE TEMP TABLE owned (object_id text PRIMARY KEY) "
                            "ON COMMIT DROP")
                cur.execute("INSERT INTO owned VALUES ('a2')")
                for statement in statements:
                    cur.execute(*statement)
                cur.execute("INSERT INTO ontology.load_state (name, value, updated_at) "
                            "VALUES (%s, '{}', now() + interval '2 hours')",
                            (f"delta:{next(self.layers)}",))
                added = link_marks.fold_layer(cur, start)
            pg.commit()
        return start["current"], added

    def test_a_layer_fold_keeps_it_current_and_covering(self):
        self.assertTrue(self.refresh()["readers_use_it"])
        moved = INSERT.replace("'a', 'b'", "'a2', 'b'")
        current, added = self.fold([
            (moved, ("F1", "A.b", '["fin"]', None, 0, [], '["sharepoint://f/1"]', None)),
            (moved, ("F2", "N.n", '["new"]', 9101, 2, [9001, 9004], None, "2026-04-04")),
            ("UPDATE ontology.link_rows SET from_object = 'a2', superseded_at = '2026-05-05' "
             "WHERE link_id = 'L9'",)])
        self.assertTrue(current)
        self.assertGreater(added, 0)
        self.assertTrue(self.kept_now(), "the fold moved it to the layer's version")
        kept, composed = self.slice_of(True), self.slice_of(False)
        self.assertCovers(kept, composed)
        self.assertEqual(kept["N.n"], composed["N.n"])
        self.assertIn('["fin"]', kept["A.b"][0])
        # a write outside any layer: refused again; a layer over it folds nothing
        self.sql((INSERT, ("X1", "A.b", '["x"]', None, 0, [], "[]", None)))
        self.assertFalse(self.kept_now())
        self.assertEqual(self.fold([(moved, ("F3", "A.b", '["y"]', None, 0, [], "[]", None))]),
                         (False, 0))
        self.assertFalse(self.kept_now())

    def test_a_whole_facts_read_takes_the_kept_slice_without_a_link_range(self):
        from operating import ontology_tools_traverse as tt
        self.assertTrue(self.refresh()["readers_use_it"])
        expected = self.slice_of(False)
        real = tt._range_slices

        def no_link(tools, kind, *args, **kw):
            if kind == "link":
                raise AssertionError("read a link_rows range")
            return real(tools, kind, *args, **kw)

        with mock.patch.object(tt, "_range_slices", side_effect=no_link):
            _, facts = tt._read_pg_facts_parallel(self.dsn, (), workers=2)
        self.assertEqual(facts[("slices", "link")], expected)
        # not kept: the ranges are read as before, the same facts
        self.sql("SELECT ontology.link_marks_stale('test')")
        _, facts = tt._read_pg_facts_parallel(self.dsn, (), workers=2)
        self.assertEqual(facts[("slices", "link")], expected)
        # under the working day's cap (1 parallel worker per statement): the same facts
        with mock.patch.dict(os.environ, {"PLX_FACTS_DAY_WORKERS": "1",
                                          "PLX_FACTS_DAY_HOURS": "0-24"}):
            _, facts = tt._read_pg_facts_parallel(self.dsn, ())
        self.assertEqual(facts[("slices", "link")], expected)

    def test_an_api_start_refreshes_only_when_asked_and_stale(self):
        from operating.pg import link_marks
        with mock.patch.dict(os.environ, {"PLX_LINK_MARKS_REFRESH": "off"}):
            self.assertIsNone(link_marks.start_refresh_if_stale(self.dsn))
        out = link_marks.refresh_if_stale(self.dsn, settle=0)
        self.assertTrue(out["readers_use_it"])
        with mock.patch.object(link_marks, "refresh", side_effect=AssertionError("rebuilt")):
            self.assertTrue(link_marks.refresh_if_stale(self.dsn)["readers_use_it"])


    def test_an_apply_refreshes_it_after(self):
        from operating.pg import link_marks, ontology_migrate
        self.assertTrue(self.refresh()["readers_use_it"])
        self.sql((INSERT, ("A1", "Q.q", '["secret"]', None, 0, [], "[]", None)))
        self.assertFalse(self.kept_now())
        with mock.patch.dict(os.environ, {"PLX_LINK_MARKS_REFRESH": "off"}):
            self.assertIsNone(link_marks.after_apply(self.dsn, "train", settle=0))
        self.assertFalse(self.kept_now())
        # the train's command line: an applied layer refreshes (a refused one does not)
        calls = []
        with mock.patch.object(ontology_migrate, "apply_migration",
                               return_value={"applied": False}), \
                mock.patch.object(link_marks, "after_apply",
                                  side_effect=lambda *a, **k: calls.append(a)), \
                mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(ontology_migrate.main(["--dsn", self.dsn, "apply", "x"]), 1)
        self.assertEqual(calls, [])
        real = link_marks.after_apply
        with mock.patch.object(ontology_migrate, "apply_migration",
                               return_value={"applied": True}), \
                mock.patch.object(link_marks, "after_apply",
                                  side_effect=lambda d, w: real(d, w, settle=0)), \
                mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(ontology_migrate.main(["--dsn", self.dsn, "apply", "x"]), 0)
        self.assertTrue(self.kept_now())
        self.assertIn('["secret"]', self.slice_of(True)["Q.q"][0])
        # a failed refresh never fails the apply that already committed
        with mock.patch.object(link_marks, "refresh_if_stale", side_effect=RuntimeError), \
                mock.patch("sys.stderr", io.StringIO()):
            self.assertIsNone(link_marks.after_apply(self.dsn, "steps"))

    # LM-MIG: the build record declared by migration 0032, and a
    # build killed while marked active no longer holds the delta's rebuilds off for good

    def test_migration_0032_declares_the_build_record_and_keeps_one_already_there(self):
        from operating.pg import link_marks
        (owner, me, rows), = self.sql(
            "SELECT pg_get_userbyid(c.relowner), current_user, (SELECT count(*) FROM "
            "ontology.link_marks_build) FROM pg_class c "
            "WHERE c.oid = 'ontology.link_marks_build'::regclass")
        self.assertEqual((owner, rows), (me, 1))
        (api,), = self.sql("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_api')")
        if api:
            self.assertEqual(self.sql("SELECT has_table_privilege('plx_api', "
                                      "'ontology.link_marks_build', 'SELECT')"), [(True,)])
        self.assertTrue(self.refresh()["readers_use_it"])
        kept = self.build()["kept_at"]
        # the served database: the first build made it at run time, then 0032 runs
        from operating.tests.test_pg_schema_migrate import MIGRATIONS
        text = next(m for m in MIGRATIONS if m.name.startswith("0032")).read_text("utf-8")
        self.sql(text)
        self.assertEqual(self.build()["kept_at"], kept, "0032 keeps the record as it is")
        self.assertEqual(self.sql("SELECT count(*) FROM ontology.link_marks_build"), [(1,)])
        # a database without 0032: the first refresh makes it, granted as link_marks is
        self.sql("DROP TABLE ontology.link_marks_build",
                 "GRANT SELECT ON ontology.link_marks TO PUBLIC")
        self.assertTrue(self.refresh()["readers_use_it"])
        self.assertIsNotNone(self.build()["kept_at"])
        self.assertEqual(self.sql("SELECT has_table_privilege('public', "
                                  "'ontology.link_marks_build', 'SELECT')"), [(True,)])
        # an emptied record gets its one row back, no DDL
        self.sql("DELETE FROM ontology.link_marks_build")
        with mock.patch.object(link_marks, "BUILD_SQL", "SELECT nonsense()"):
            self.assertTrue(self.refresh()["readers_use_it"])
        self.assertEqual(self.sql("SELECT count(*) FROM ontology.link_marks_build"), [(1,)])

    def test_every_work_table_has_a_primary_key_and_0032_gives_leftovers_one(self):
        # train 6's undo capture refuses an ontology table without a primary key
        from operating.pg import link_marks
        real, seen = link_marks._bounds, []
        keyless = ("SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = "
                   "c.relnamespace WHERE n.nspname = 'ontology' AND c.relkind IN ('r', 'p') "
                   "AND c.relname LIKE 'link_marks%' AND NOT EXISTS (SELECT 1 FROM "
                   "pg_constraint k WHERE k.conrelid = c.oid AND k.contype = 'p')")

        def look(conn, pieces):
            seen.append((sorted(r[0] for r in self.work_tables()), self.sql(keyless)))
            return real(conn, pieces)

        with mock.patch.object(link_marks, "_bounds", side_effect=look):
            self.assertTrue(self.refresh()["readers_use_it"])
        self.assertEqual(seen, [(["link_marks_catchup", "link_marks_parts"], [])])
        # a killed build's keyless leftovers (made by the code before): 0032 keys them
        self.sql("CREATE UNLOGGED TABLE ontology.link_marks_parts (LIKE ontology.link_marks)",
                 "INSERT INTO ontology.link_marks_parts VALUES ('A.b', 'm', '', 'x'), "
                 "('A.b', 'm', '', 'x')",
                 "CREATE UNLOGGED TABLE ontology.link_marks_catchup (object_id text NOT NULL)")
        self.assertEqual(sorted(r[0] for r in self.sql(keyless)),
                         ["link_marks_catchup", "link_marks_parts"])
        from operating.tests.test_pg_schema_migrate import MIGRATIONS
        text = next(m for m in MIGRATIONS if m.name.startswith("0032")).read_text("utf-8")
        self.sql(text, text)   # twice: idempotent
        self.assertEqual(self.sql(keyless), [])
        self.assertEqual(self.sql("SELECT count(DISTINCT id) FROM ontology.link_marks_parts"),
                         [(2,)])
        self.assertTrue(self.refresh()["readers_use_it"], "a build drops and remakes them")

    def _killed_build(self, hours_ago=0.1):
        """A build that marked itself active and made its work tables, then died."""
        from operating.pg import link_marks
        self.sql(f"CREATE UNLOGGED TABLE {link_marks.CATCHUP} ({link_marks.WORK_ID}, "
                 "object_id text NOT NULL)",
                 ("UPDATE ontology.link_marks_build SET active = true, broken = NULL, "
                  "failed_at = NULL, why = NULL, counter = ontology.link_marks_counter(), "
                  "started_at = now() - make_interval(secs => %s)", (hours_ago * 3600,)),
                 "UPDATE ontology.link_marks_state SET phase = 'building'")

    def test_a_build_killed_while_active_is_reset_by_the_next_layer(self):
        import psycopg
        from operating.pg import link_marks
        self.assertTrue(self.refresh()["readers_use_it"])
        self._killed_build()
        moved = INSERT.replace("'a', 'b'", "'a2', 'b'")
        with mock.patch.object(link_marks, "LAYER_SETTLE_SECONDS", 0.2):
            current, _ = self.fold([(moved, ("K1", "A.b", '["k"]', None, 0, [], "[]", None))])
        self.assertFalse(current)
        build = self.build()
        self.assertFalse(build["active"], build)
        self.assertEqual(build["why"], link_marks.DEAD)
        self.assertIsNotNone(build["failed_at"])
        self.assertEqual(self.work_tables(), [], "its catch-up table no longer fills")
        self.assertEqual(self.sql("SELECT why FROM ontology.link_marks_state"),
                         [(f"build failed: {link_marks.DEAD}",)])
        # the lock is free again for a refresher, and the delta's rebuild follows the
        # usual back-off, then starts (before: never, the dead build counted every layer in)
        with psycopg.connect(self.dsn, autocommit=True) as other:
            self.assertTrue(other.execute(
                f"SELECT pg_try_advisory_lock({link_marks.LOCK})").fetchone()[0])
        with mock.patch("subprocess.Popen") as popen, \
                mock.patch.dict(os.environ, {"PLX_LINK_MARKS_LOG": os.devnull}):
            with mock.patch.object(link_marks, "_last_start", 0.0):
                self.assertEqual(link_marks.start_rebuild(self.dsn), "retry_later")
            self.sql("UPDATE ontology.link_marks_build SET failed_at = now() - "
                     "interval '2 hours'")
            with mock.patch.object(link_marks, "_last_start", 0.0), \
                    mock.patch.dict(os.environ, {"PLX_LINK_MARKS_REFRESH": "unit"}):
                # the unit's alone (plx-link-marks.service): a delta cycle or an API
                # starts none, as its build died with that unit's control group (11-21)
                self.assertEqual(link_marks.start_rebuild(self.dsn), "by_unit")
                self.assertIsNone(link_marks.start_refresh_if_stale(self.dsn))
            self.assertEqual(popen.call_count, 0)
            with mock.patch.object(link_marks, "_last_start", 0.0):
                self.assertEqual(link_marks.start_rebuild(self.dsn), "started")
        self.assertEqual(popen.call_count, 1)
        self.assertTrue(self.refresh()["readers_use_it"])
        self.assertIn('["k"]', self.slice_of(True)["A.b"][0])

    def test_a_live_build_is_never_reset_and_a_stalled_one_keeps_its_tables(self):
        import psycopg
        from operating.pg import link_marks
        self.assertTrue(self.refresh()["readers_use_it"])
        self._killed_build()
        with psycopg.connect(self.dsn, autocommit=True) as refresher:
            refresher.execute(f"SELECT pg_advisory_lock({link_marks.LOCK})")
            current, _ = self.fold([("SELECT 1",)])
            build = self.build()
            self.assertTrue(build["active"], "a refresher holding its lock is alive")
            self.assertIsNone(build["why"])
            self.assertEqual(build["layers"], 1, "the layer counted in its chain")
            # active past the stale time: taken as stalled; its tables are its own
            self.sql("UPDATE ontology.link_marks_build SET started_at = now() - "
                     "interval '7 hours'")
            self.fold([("SELECT 1",)])
            build = self.build()
            self.assertFalse(build["active"])
            self.assertEqual(build["why"], link_marks.STALE)
            self.assertEqual(self.work_tables(), [("link_marks_catchup",)])
            self.assertEqual(build["layers"], 1, "not counted in any more")

    def test_interrupted_build_resumes_only_unfinished_ranges_across_delta_layers(self):
        import psycopg
        from operating.pg import link_marks
        # Force 4 explicit spans across ROWS (L1..L9)
        fixed_cuts = [None, "L3", "L6", "L8", None]
        executed_spans: list[tuple] = []
        fail_once = {"armed": True}
        real_connect = psycopg.connect

        class _FailSpanCursor:
            def __init__(self, cur):
                self._cur = cur

            def __enter__(self):
                self._cur.__enter__()
                return self

            def __exit__(self, *a):
                return self._cur.__exit__(*a)

            def __getattr__(self, name):
                return getattr(self._cur, name)

            def execute(self, sql, params=None):
                if isinstance(sql, str) and "INSERT INTO ontology.link_marks_parts" in sql:
                    span = (params["lo"], params["hi"])
                    if fail_once["armed"] and span == ("L6", "L8"):
                        fail_once["armed"] = False
                        raise RuntimeError("simulated mid-build interruption")
                    executed_spans.append(span)
                return self._cur.execute(sql, params) if params is not None else self._cur.execute(sql)

        class _WrapConn:
            def __init__(self, conn):
                self._conn = conn

            def __enter__(self):
                self._conn.__enter__()
                return self

            def __exit__(self, *a):
                return self._conn.__exit__(*a)

            def __getattr__(self, name):
                return getattr(self._conn, name)

            def cursor(self, *a, **kw):
                return _FailSpanCursor(self._conn.cursor(*a, **kw))

        # Run single-worker first so spans (None, "L3") and ("L3", "L6") finish before ("L6", "L8") fails
        with mock.patch.object(link_marks, "_bounds", return_value=fixed_cuts), \
                mock.patch("psycopg.connect", side_effect=lambda *a, **kw: _WrapConn(real_connect(*a, **kw))):
            out = link_marks.refresh(self.dsn, workers=1, log=io.StringIO(), settle=0)
        self.assertFalse(out["readers_use_it"], out)
        done_first = out["build"].get("ranges_done", 0)
        self.assertEqual(done_first, 2)
        self.assertEqual(out["build"].get("ranges_total"), 4)
        self.assertEqual(len(executed_spans), 2)
        # A delta layer arriving while paused keeps the chain intact instead of discarding progress
        moved = INSERT.replace("'a', 'b'", "'a2', 'b'")
        self.fold([(moved, ("R1", "R.r", '["resumed"]', None, 0, [], "[]", None))])
        self.assertEqual(self.build()["layers"], 1)
        # Second refresh resumes ONLY the 2 unfinished spans (never re-reading the first 2!)
        resumed_log = io.StringIO()
        with mock.patch.object(link_marks, "_bounds", side_effect=AssertionError("should not recompute bounds")), \
                mock.patch("psycopg.connect", side_effect=lambda *a, **kw: _WrapConn(real_connect(*a, **kw))):
            out2 = link_marks.refresh(self.dsn, workers=1, log=resumed_log, settle=0)
        self.assertTrue(out2["readers_use_it"], out2)
        self.assertIn(f"resume: {done_first}/4 ranges already staged", resumed_log.getvalue())
        self.assertEqual(len(executed_spans), 4, "each of the 4 spans was read exactly once")
        self.assertEqual(len(set(executed_spans)), 4, "no span was re-read on resume")
        self.assertCovers(self.slice_of(True), self.slice_of(False))
        self.assertIn('["resumed"]', self.slice_of(True)["R.r"][0])
        self.assertEqual(self.work_tables(), [])
        self.assertGreater(out2["rows"], 0)
        # status() must NOT run SELECT count(*) FROM ontology.link_marks
        seen_sql: list[str] = []
        with real_connect(self.dsn, autocommit=True) as pg:
            real_cursor = pg.cursor

            class _SpyCursor:
                def __init__(self, c):
                    self._c = c

                def __enter__(self):
                    self._c.__enter__()
                    return self

                def __exit__(self, *a):
                    return self._c.__exit__(*a)

                def __getattr__(self, name):
                    return getattr(self._c, name)

                def execute(self, sql, params=None):
                    seen_sql.append(str(sql))
                    return self._c.execute(sql, params) if params is not None else self._c.execute(sql)

            with mock.patch.object(pg, "cursor", side_effect=lambda *a, **kw: _SpyCursor(real_cursor(*a, **kw))):
                st = link_marks.status(pg)
        self.assertGreater(st["rows"], 0)
        self.assertFalse(any("count(*) from ontology.link_marks" in s.lower() for s in seen_sql), seen_sql)


    # migration 0109: a refresh recomputes only the link types Postgres logged as changed,
    # with the same rows a full build makes; anything the log cannot vouch for is a full
    # build that says why

    def marks_rows(self):
        return self.sql("SELECT link_type, markings, handle, until FROM ontology.link_marks "
                        "ORDER BY 1, 2, 3")

    def dirty_types(self):
        return [r[0] for r in self.sql("SELECT DISTINCT coalesce(link_type, '*') "
                                       "FROM ontology.link_marks_dirty ORDER BY 1")]

    def assertBuilt(self, out, mode, why=None):
        self.assertTrue(out["readers_use_it"], out)
        self.assertEqual(out["build"]["mode"], mode, out["build"])
        if why is not None:
            self.assertIn(why, out["build"]["full_why"] or "", out["build"])
        self.assertEqual(self.slice_of(True), self.slice_of(False))

    def test_a_fold_that_moves_no_end_rewrites_no_kept_row(self):
        def physical():
            # xmax too: a kept key the fold only locked is a WAL record per key all the same
            # (an upsert locks every conflicting row before its WHERE skips it; 12-16: 0.8 GB
            # of Heap LOCK in 8 h shipped to the standby)
            return self.sql("SELECT link_type, markings, handle, until, xmin::text, "
                            "xmax::text, ctid::text FROM ontology.link_marks ORDER BY 1, 2, 3")

        self.assertTrue(self.refresh()["readers_use_it"])
        moved = INSERT.replace("'a', 'b'", "'a2', 'b'")
        current, added = self.fold([
            (moved, ("F1", "A.b", '["fin"]', None, 0, [], '["sharepoint://f/1"]', None))])
        self.assertTrue(current)
        self.assertGreater(added, 0)
        before = physical()
        # the same records folded again: every end is kept already, so nothing is written
        self.assertEqual(self.fold([]), (True, 0))
        self.assertEqual(physical(), before)
        self.assertTrue(self.kept_now())

    def test_logged_replays_do_not_rewrite_marks_and_only_real_differences_are_written(self):
        def physical_rows():
            return {row[:3]: row[3:] for row in self.sql(
                "SELECT link_type, markings, handle, until, xmin::text, ctid::text "
                "FROM ontology.link_marks")}

        self.assertBuilt(self.refresh(), "full")
        initial = physical_rows()
        self.sql("UPDATE ontology.link_rows SET markings = markings WHERE link_type = 'A.b'")
        self.assertEqual(self.dirty_types(), ["A.b"])
        self.assertBuilt(self.refresh(), "incremental")
        self.assertEqual(initial, physical_rows())

        # A finite end replaces an open one, another end reopens. One type
        # disappears and a new type shares an evidence handle with an old one.
        self.sql("UPDATE ontology.link_rows SET superseded_at = '2026-05-01' WHERE link_id = 'L1'",
                 "UPDATE ontology.link_rows SET superseded_at = NULL WHERE link_id = 'L2'",
                 "DELETE FROM ontology.link_rows WHERE link_type = 'E.f'",
                 (INSERT, ("N1", "N.new", '["n"]', 9101, 2, [9001, 9004], None, None)))
        self.assertBuilt(self.refresh(), "incremental")
        after = physical_rows()
        self.assertTrue(initial.keys() - after.keys())
        self.assertTrue(after.keys() - initial.keys())
        self.assertFalse(any(k[0] == "E.f" for k in after))
        self.assertTrue(any(k[0] == "N.new" for k in after))
        shared = initial.keys() & after.keys()
        same = {k for k in shared if initial[k][0] == after[k][0]}
        self.assertTrue(any(k[0] == "A.b" for k in same))
        for k in same:
            self.assertEqual(initial[k], after[k])
        self.assertTrue(any(initial[k][0] == "~" for k in shared - same))
        self.assertTrue(any(after[k][0] == "~" for k in shared - same))
        exact = self.marks_rows()
        self.assertBuilt(self.refresh(full=True), "full")
        self.assertEqual(self.marks_rows(), exact)

    def staged(self, rows, kept=()):
        """A staging table as an incremental build leaves it (keyed), holding ``rows``,
        beside a kept table of the fixture's full build plus ``kept``."""
        from operating.pg import link_marks
        self.addCleanup(self.sql, f"DROP TABLE IF EXISTS {link_marks.PARTS}")
        self.sql(link_marks.PARTS_SQL, link_marks.PARTS_KEY_SQL)
        for table, values in ((link_marks.PARTS, rows), ("ontology.link_marks", kept)):
            if values:
                self.sql((f"INSERT INTO {table} (link_type, markings, handle, until) "
                          "SELECT * FROM unnest(%s::text[], %s::text[], %s::text[], %s::text[])",
                          tuple(list(col) for col in zip(*values))))

    def test_merge_groups_staged_duplicates_and_writes_only_differences_at_any_chunk_size(self):
        from operating.pg import link_marks

        self.assertBuilt(self.refresh(), "full")
        before = self.marks_rows()
        others = [r for r in before if r[0] != "A.b"]
        # 60 keys: some kept as staged, some with a moved end, some new, some gone; a
        # staged key twice (a full build's ranges); a type not logged left as it is
        kept = [("A.b", f"m{i:02d}", "", "2026-01-01") for i in range(40)]
        staged = ([("A.b", f"m{i:02d}", "", "2026-01-01") for i in range(10)] +
                  [("A.b", f"m{i:02d}", "", "~") for i in range(10, 20)] +
                  [("A.b", f"n{i:02d}", "h", "2026-02-02") for i in range(40)] +
                  [("A.b", "n00", "h", "2026-03-03"), ("C.d", "unlogged", "", "~")])
        want = sorted([("A.b", f"m{i:02d}", "", "2026-01-01") for i in range(10)] +
                      [("A.b", f"m{i:02d}", "", "~") for i in range(10, 20)] +
                      [("A.b", "n00", "h", "2026-03-03")] +
                      [("A.b", f"n{i:02d}", "h", "2026-02-02") for i in range(1, 40)] + others)
        self.staged(staged, kept)
        old_ab = sum(r[0] == "A.b" for r in before)
        for n in (1, 10, 60, None):
            with self.subTest(chunk=n):
                self.sql("DELETE FROM ontology.link_marks WHERE link_type = 'A.b'")
                self.sql(("INSERT INTO ontology.link_marks SELECT * FROM unnest("
                          "%s::text[], %s::text[], %s::text[], %s::text[])",
                          tuple(list(col) for col in zip(*[r for r in before if r[0] == "A.b"]
                                                         + kept))))
                with mock.patch.object(link_marks, "_chunk_rows", return_value=n) if n \
                        else __import__("contextlib").nullcontext():
                    removed, written, chunks = link_marks._merge_changed_types(
                        self.dsn, ["A.b", "N.none"], workers=3)
                    self.assertEqual(self.marks_rows(), want, "no row lost or doubled")
                    self.assertEqual(removed, 20 + old_ab)
                    self.assertEqual(written, 10 + 40)
                    if n:   # at most n keys of either table a chunk, both types walked
                        self.assertGreaterEqual(chunks, -(-50 // n) + 1)
                    # a replay finds nothing to write
                    self.assertEqual(link_marks._merge_changed_types(
                        self.dsn, ["A.b"], workers=2)[:2], (0, 0))
        self.assertEqual(link_marks._merge_changed_types(self.dsn, []), (0, 0, 0))

    def test_a_large_change_set_merges_in_chunks_under_a_temp_file_limit_it_used_to_pass(self):
        """12-16 8:04 and 8:31 AM ET: the merge of 43 logged types (10.7M kept marks) was
        one statement, a hash full join and a delete hashing the whole kept table, and
        spilled past ``temp_file_limit`` (4 GB). Here the same shape at a small scale: under
        a work_mem and temp file limit the old statement fails, the chunked merge writes
        every row."""
        import psycopg
        from operating.pg import link_marks
        name = self.sql("SELECT current_database()")[0][0]
        made = self.as_superuser(f"ALTER DATABASE {name} SET work_mem = '64kB'",
                                 f"ALTER DATABASE {name} SET temp_file_limit = '512kB'")
        if made is None:
            self.skipTest("no superuser login on this cluster to set temp_file_limit")
        self.assertBuilt(self.refresh(), "full")
        n = 20000
        kept = [("A.b", f"k{i:06d}", f"graph-mail://m/{i:06d}", "2026-01-01")
                for i in range(n)]
        staged = ([("A.b", f"k{i:06d}", f"graph-mail://m/{i:06d}", "~")
                   for i in range(0, n, 2)] +
                  [("A.b", f"s{i:06d}", f"graph-mail://m/{i:06d}", "2026-02-02")
                   for i in range(n)])
        self.staged(staged, kept)
        whole = ("SELECT count(*) FROM (SELECT link_type, markings, handle, until FROM "
                 "ontology.link_marks WHERE link_type = 'A.b') kept FULL JOIN (SELECT "
                 "link_type, markings, handle, max(until) AS until FROM "
                 f"{link_marks.PARTS} WHERE link_type = 'A.b' GROUP BY 1, 2, 3) staged "
                 "USING (link_type, markings, handle) WHERE kept.until IS DISTINCT FROM "
                 "staged.until")
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            pg.execute("SET enable_mergejoin = off")
            with self.assertRaises(psycopg.errors.ConfigurationLimitExceeded):
                pg.execute(whole)
        rows = self.marks_rows()
        others = [r for r in rows if r[0] != "A.b"]
        built_ab = len(rows) - len(others) - n   # the fixture's own A.b marks: not staged
        removed, written, chunks = link_marks._merge_changed_types(self.dsn, ["A.b"], 4)
        self.assertGreater(chunks, 10)
        self.assertEqual((removed, written), (n // 2 + built_ab, n // 2 + n))
        self.assertEqual(self.marks_rows(), sorted(
            others + [("A.b", f"k{i:06d}", f"graph-mail://m/{i:06d}", "~")
                      for i in range(0, n, 2)] +
            [("A.b", f"s{i:06d}", f"graph-mail://m/{i:06d}", "2026-02-02") for i in range(n)]))

    def test_a_merge_that_stops_part_way_is_never_read_and_the_next_build_is_exact(self):
        from operating.pg import link_marks
        self.assertBuilt(self.refresh(), "full")
        self.sql((INSERT, ("N1", "N.new", '["n"]', 9101, 2, [9001, 9004], None, None)),
                 "UPDATE ontology.link_rows SET superseded_at = '2026-03-03' "
                 "WHERE link_id IN ('L1', 'L4')")
        real = link_marks._merge_chunk_sql
        calls = []

        def second_fails(lo, hi):
            calls.append((lo, hi))
            if len(calls) == 2:
                return "SELECT 1 / (length(%(t)s) * 0), 0"
            return real(lo, hi)

        with mock.patch.object(link_marks, "_chunk_rows", return_value=1), \
                mock.patch.object(link_marks, "_merge_chunk_sql", side_effect=second_fails):
            out = self.refresh()
        self.assertFalse(out["readers_use_it"], out)
        self.assertIn("DivisionByZero", out["build"]["why"])
        self.assertIsNone(self.reader().link_marks(sorted(link_marks._schemes())),
                          "a part-written kept table is never read")
        self.assertEqual(self.dirty_types(), ["A.b", "C.d", "N.new"], "still logged")
        with mock.patch.object(link_marks, "_chunk_rows", return_value=2):
            self.assertBuilt(self.refresh(), "incremental")
        incremental = self.marks_rows()
        self.assertBuilt(self.refresh(full=True), "full")
        self.assertEqual(incremental, self.marks_rows(), "row for row the full build's")

    def test_an_incremental_build_reads_only_logged_types_and_equals_a_full_one(self):
        self.assertBuilt(self.refresh(), "full")   # never built; the log's start
        self.assertEqual(self.dirty_types(), [], "a kept build takes its rows off")
        self.sql((INSERT, ("N1", "N.new", '["n"]', 9101, 2, [9001, 9004], None, None)),
                 ("UPDATE ontology.link_rows SET superseded_at = '2026-03-03' "
                  "WHERE link_id = 'L1'",),
                 # the delta's upsert: its transition tables on a partitioned table too
                 (INSERT + (" ON CONFLICT (link_id)" if self.plain else
                            " ON CONFLICT (link_id, link_type)") +
                  " DO UPDATE SET markings = excluded.markings", ("L3", "A.b", '["hr"]', 9101, 2, [9003, 9004], None,
                                        None)),
                 ("DELETE FROM ontology.link_rows WHERE link_type = 'E.f'",),  # a type gone
                 ("UPDATE ontology.link_rows SET markings = markings WHERE false",))  # no row
        self.assertEqual(self.dirty_types(), ["A.b", "E.f", "N.new"])
        # a marker on an untouched type: an incremental build never reads or rewrites it
        self.sql("INSERT INTO ontology.link_marks VALUES ('C.d', 'marker', '', '~')")
        out = self.refresh()
        self.assertEqual(out["build"]["mode"], "incremental", out["build"])
        self.assertEqual(out["build"]["touched"], 3)
        self.assertIsNone(out["build"]["full_why"])
        self.assertTrue(out["readers_use_it"], out)
        self.assertEqual(self.dirty_types(), [])
        rows = self.marks_rows()
        self.assertIn(("C.d", "marker", "", "~"), rows)
        self.assertFalse([r for r in rows if r[0] == "E.f"], "a type with no rows left")
        self.assertTrue([r for r in rows if r[0] == "N.new"])
        self.assertIn('["hr"]', self.slice_of(True)["A.b"][0])
        self.sql("DELETE FROM ontology.link_marks WHERE markings = 'marker'")
        incremental = self.marks_rows()
        self.assertBuilt(self.refresh(full=True), "full", "asked for a full build")
        self.assertEqual(incremental, self.marks_rows(), "row for row the full build's")
        # nothing logged since: an incremental build of no type still keeps it current
        self.sql("SELECT ontology.link_marks_stale('test')")
        self.sql("UPDATE ontology.link_marks_state SET phase = 'building'")
        self.assertBuilt(self.refresh(), "incremental")
        self.assertEqual(self.marks_rows(), incremental)

    def test_whatever_the_log_cannot_vouch_for_rebuilds_in_full_and_says_why(self):
        from operating.pg import link_marks
        self.assertBuilt(self.refresh(), "full")
        leaf = self.sql("SELECT relid::regclass::text FROM pg_partition_tree("
                        "'ontology.link_rows') WHERE isleaf LIMIT 1")
        table = leaf[0][0] if leaf else "ontology.link_rows"
        n = iter(range(100))

        def write(target="ontology.link_rows"):
            i = next(n)
            self.sql((INSERT.replace("ontology.link_rows", target),
                      (f"Z{i}", "A.b", f'["z{i}"]', None, 0, [], "[]", None)))

        cases = [
            ("the composing SQL functions changed", "code or SQL functions",
             lambda: self.sql("ALTER FUNCTION ontology.sq_l9_time(text) COST 77")),
            ("a trigger went missing", "dirty-log triggers were missing",
             lambda: self.sql("DROP TRIGGER link_marks_dirty_ins ON ontology.link_rows")),
            ("a partition's file rewritten", "partitions or their files",
             lambda: self.sql(f"VACUUM FULL {table}")),
            ("a state that is not kept", "state stale",
             lambda: self.sql("SELECT ontology.link_marks_stale('test')")),
        ]
        if leaf:
            cases.append(("a write to a partition itself", "could not attribute",
                          lambda: write(table)))
        for what, why, change in cases:
            change()
            write()
            self.assertBuilt(self.refresh(), "full", why)
            write()
            self.assertBuilt(self.refresh(), "incremental")
        with mock.patch.object(link_marks, "_GROUPED", link_marks._GROUPED + " "):
            write()
            self.assertBuilt(self.refresh(), "full", "code or SQL functions")
        write()
        self.assertBuilt(self.refresh(), "full", "code or SQL functions")  # changed back
        with mock.patch.object(link_marks, "_schemes",
                               return_value=sorted(link_marks._schemes() + ["zz-test"])):
            write()
            out = self.refresh()
            self.assertEqual(out["build"]["mode"], "full")
            self.assertIn("gated schemes", out["build"]["full_why"])
        write()
        self.assertBuilt(self.refresh(), "full", "gated schemes")   # changed back
        self.sql("TRUNCATE ontology.link_rows")
        self.assertEqual(self.dirty_types(), ["*"])
        self.assertBuilt(self.refresh(), "full", "partitions or their files")   # new files
        self.assertEqual(self.marks_rows(), [])

    def test_a_layer_the_slice_carried_is_not_logged_and_a_failed_build_logs_every_type(self):
        from operating.pg import link_marks
        self.assertBuilt(self.refresh(), "full")
        moved = INSERT.replace("'a', 'b'", "'a2', 'b'")
        current, _ = self.fold([(moved, ("F1", "A.b", '["f1"]', None, 0, [], "[]", None))])
        self.assertTrue(current)
        self.assertEqual(self.dirty_types(), [], "folded: carried by the kept slice")
        self.sql((INSERT, ("X1", "C.d", '["x"]', None, 0, [], "[]", None)))
        current, _ = self.fold([(moved, ("F2", "N.n", '["f2"]', None, 0, [], "[]", None))])
        self.assertFalse(current)
        self.assertEqual(self.dirty_types(), ["C.d", "N.n"], "not current: logged")
        real = link_marks._catch_up
        calls = []

        def a_layer_then_a_failure(conn, schemes, table=link_marks.NEXT):
            calls.append(table)
            # a layer counted into this build (its rows off the log), then the build dies
            self.fold([(moved, ("F3", "G.g", '["f3"]', None, 0, [], "[]", None))])
            raise RuntimeError("killed")

        # the log's NULL row survives a layer that logged it itself and was then carried
        import psycopg
        with psycopg.connect(self.dsn) as pg:
            pg.execute("SELECT ontology.link_marks_note_unattributed()")
            pg.execute(moved, ("F9", "A.b", '["f9"]', None, 0, [], "[]", None))
            pg.execute("SELECT ontology.link_marks_carried()")
        self.assertEqual(self.dirty_types(), ["*", "C.d", "N.n"])
        self.sql("DELETE FROM ontology.link_marks_dirty WHERE link_type IS NULL")
        with mock.patch.object(link_marks, "_catch_up", side_effect=a_layer_then_a_failure):
            out = self.refresh()
        self.assertEqual(calls, ["ontology.link_marks"], "an incremental build's catch-up")
        self.assertFalse(out["readers_use_it"])
        self.assertIn("*", self.dirty_types(), "the layer's types are lost with the build")
        self.assertBuilt(self.refresh(), "full", "could not attribute")
        self.assertIn('["f3"]', self.slice_of(True)["G.g"][0])
        self.assertIs(link_marks._catch_up, real)

    def test_adopt_starts_the_log_from_a_current_kept_slice_and_refuses_otherwise(self):
        from operating.pg import link_marks
        self.assertBuilt(self.refresh(), "full")
        # a kept slice from before migration 0109: no basis, the log's start row
        self.sql("UPDATE ontology.link_marks_state SET basis = NULL, leaves = NULL",
                 "SELECT ontology.link_marks_note_unattributed()")
        self.sql((INSERT, ("D1", "A.b", '["d"]', None, 0, [], "[]", None)))
        self.assertEqual(link_marks.adopt(self.dsn),
                         {"adopted": False, "why": "the kept slice is not current"})
        self.assertBuilt(self.refresh(), "full")
        self.sql("UPDATE ontology.link_marks_state SET basis = NULL, leaves = NULL",
                 "SELECT ontology.link_marks_note_unattributed()")
        self.assertTrue(link_marks.adopt(self.dsn)["adopted"])
        self.assertEqual(self.dirty_types(), [])
        self.assertTrue(self.kept_now(), "adopting moves nothing readers check")
        self.sql((INSERT, ("D2", "C.d", '["d2"]', None, 0, [], "[]", None)))
        self.assertBuilt(self.refresh(), "incremental")
        incremental = self.marks_rows()
        self.assertBuilt(self.refresh(full=True), "full")
        self.assertEqual(incremental, self.marks_rows())

    def test_undo_drops_the_log_and_its_triggers(self):
        from operating.pg import link_marks
        self.refresh()
        link_marks.undo(self.dsn)
        self.assertEqual(self.sql("SELECT count(*) FROM pg_trigger WHERE tgname LIKE "
                                  "'link_marks_dirty%'"), [(0,)])
        self.assertEqual(self.sql("SELECT to_regclass('ontology.link_marks_dirty') IS NULL"),
                         [(True,)])
        self.sql((INSERT, ("U1", "A.b", '["u"]', None, 0, [], "[]", None)))   # writes go on


class PlainLinkMarks(LinkMarks):
    """The same over a link_rows that is not partitioned (the served table today)."""
    plain = True


if __name__ == "__main__":
    unittest.main()
