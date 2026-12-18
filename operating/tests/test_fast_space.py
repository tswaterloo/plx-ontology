"""The dense walk's indexes on fast storage (``operating.pg.fast_space``): the tablespace is
made only when the box's and every standby's directory is ready (a standby without it stops
replaying), and the move puts every walk index there without blocking, the partitioned
parent too (a new kind's index follows), and ``back`` undoes it.

Evidence label: isolated-fixture + disposable scratch Postgres (``pg_testdb``).
"""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from operating.pg import fast_space as fs

try:
    import psycopg
    from operating.tests import pg_testdb
except ImportError:  # pragma: no cover
    psycopg = None
    pg_testdb = None


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class _Conn:
    """Answers the catalog reads ``create`` makes; records every statement."""

    def __init__(self, slots, existing=None):
        self.slots, self.existing, self.sql = slots, existing, []

    def execute(self, sql, params=None):
        self.sql.append(sql)
        if "FROM pg_tablespace" in sql:
            return _Rows([(self.existing,)] if self.existing else [])
        if sql.startswith("SHOW data_directory"):
            return _Rows([("/data/pg/17/main",)])
        if "pg_replication_slots" in sql:
            return _Rows([(s,) for s in self.slots])
        return _Rows([])


class CreateRefusesUntilReadyTests(unittest.TestCase):
    def created(self, conn):
        return [q for q in conn.sql if q.startswith("CREATE TABLESPACE")]

    def test_a_standby_without_the_directory_or_an_unknown_slot_refuses(self):
        with mock.patch.object(fs, "box_problem", return_value=None):
            conn = _Conn(["plx_s7d3d"])
            with mock.patch.object(fs, "standby_problem",
                                   return_value="standby_dir_missing: s7d3d:/x") as probe:
                with self.assertRaisesRegex(RuntimeError, "standby_dir_missing"):
                    fs.create(conn)
            probe.assert_called_once_with("s7d3d")
            self.assertEqual(self.created(conn), [])
            conn = _Conn(["plx_s7d3d", "archive"])   # a standby that cannot be checked
            with mock.patch.object(fs, "standby_problem", return_value=None):
                with self.assertRaisesRegex(RuntimeError, "fast_space_unknown_slot: archive"):
                    fs.create(conn)
            self.assertEqual(self.created(conn), [])
            conn = _Conn(["plx_s7d3d"])
            with mock.patch.object(fs, "standby_problem",
                                   return_value="standby_unchecked: s7d3d: ssh exit 255"):
                with self.assertRaisesRegex(RuntimeError, "standby_unchecked"):
                    fs.create(conn)
            self.assertEqual(self.created(conn), [])

    def test_ready_everywhere_creates_once_and_another_location_refuses(self):
        with mock.patch.object(fs, "box_problem", return_value=None), \
                mock.patch.object(fs, "standby_problem", return_value=None):
            conn = _Conn(["plx_s7d3d"])
            out = fs.create(conn)
            self.assertTrue(out["created"])
            self.assertEqual(out["standbys_checked"], ["s7d3d"])
            self.assertEqual(self.created(conn), [
                f"CREATE TABLESPACE {fs.TABLESPACE} OWNER postgres LOCATION '{fs.LOCATION}'"])
            again = _Conn(["plx_s7d3d"], existing=fs.LOCATION)
            self.assertFalse(fs.create(again)["created"])
            self.assertEqual(self.created(again), [])
            with self.assertRaisesRegex(RuntimeError, "fast_space_elsewhere"):
                fs.create(_Conn([], existing="/somewhere/else"))

    def test_the_box_directory_must_exist_be_postgres_0700_and_off_the_data_mount(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIn("box_dir_missing", fs.box_problem(os.path.join(d, "none")))
            self.assertIn("box_dir_bad_path", fs.box_problem(d + "/it's"))
            os.chmod(d, 0o700)
            problem = fs.box_problem(d)   # the test's user, not postgres
            self.assertIn("box_dir_owner_or_mode", problem)
            with mock.patch.object(fs.pwd, "getpwuid") as who:
                who.return_value.pw_name = "postgres"
                self.assertIsNone(fs.box_problem(d))
                self.assertIn("box_dir_same_mount", fs.box_problem(d, data_dir=d))

    def test_the_standby_is_checked_as_its_recovery_process_sees_the_path(self):
        """12-18: the host path existed, the standby's namespace (a private /data2/pgtmp)
        did not have it, and replay stopped. The probe looks through each recovery
        process's own root; no recovery process, or ssh failing, refuses."""
        import subprocess
        self.assertIn("^postgres: startup", fs.standby_probe("/x"))
        with tempfile.TemporaryDirectory() as d:
            fake = os.path.join(d, "bin")
            os.mkdir(fake)
            seen = os.path.join(d, "seen")
            os.mkdir(seen, 0o700)

            def probe(location, pids):   # pgrep answers with ``pids`` (this process: its root)
                with open(os.path.join(fake, "pgrep"), "w") as f:
                    f.write("#!/bin/sh\n" + "".join(f"echo {p}\n" for p in pids))
                os.chmod(os.path.join(fake, "pgrep"), 0o755)
                env = {**os.environ, "PATH": fake + ":" + os.environ["PATH"]}
                return subprocess.run(["bash", "-c", fs.standby_probe(location)],
                                      env=env).returncode
            me = os.getpid()
            self.assertEqual(probe(seen, [me]), 0)
            self.assertEqual(probe(os.path.join(d, "missing"), [me]), 1)
            self.assertEqual(probe(seen, []), 3)   # no recovery process: nothing checked
        for code, want in ((0, None), (1, "standby_dir_missing"), (3, "no recovery process"),
                           (255, "standby_unchecked")):
            with self.subTest(code=code), mock.patch.object(fs.subprocess, "run") as run:
                run.return_value.returncode, run.return_value.stderr = code, ""
                got = fs.standby_problem("s7d3d")
                self.assertTrue(got is None if want is None else want in got, got)


@unittest.skipIf(psycopg is None, "psycopg not installed")
class MoveTests(unittest.TestCase):
    def setUp(self):
        self.name, self.dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, self.name)
        self.space = f"plx_fast_t{os.getpid()}"
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            if not conn.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user"
                                ).fetchone()[0]:
                self.skipTest("a tablespace needs a superuser on the scratch cluster")
            conn.execute("SET allow_in_place_tablespaces = on")
            conn.execute(f"CREATE TABLESPACE {self.space} LOCATION ''")
            conn.execute("CREATE SCHEMA search")
            conn.execute("CREATE TABLE search.chunk_vectors (kind text, v int) "
                         "PARTITION BY LIST (kind)")
            for k in ("mail", "attachment"):
                conn.execute(f"CREATE TABLE search.chunk_vectors_k_{k} PARTITION OF "
                             f"search.chunk_vectors FOR VALUES IN ('{k}')")
            conn.execute("CREATE INDEX chunk_vectors_bq ON search.chunk_vectors (v)")
            conn.execute("CREATE TABLE search.chunks (content_sha text, kind text, n int)")
            conn.execute("CREATE INDEX chunks_sha_perm ON search.chunks (content_sha, kind) "
                         "INCLUDE (n)")
            conn.execute("CREATE TABLE search.chunk_bits (kind text, k text, "
                         "CONSTRAINT chunk_bits_slice PRIMARY KEY (kind, k))")
            conn.execute("INSERT INTO search.chunk_vectors SELECT CASE WHEN g % 2 = 0 THEN "
                         "'mail' ELSE 'attachment' END, g FROM generate_series(1, 2000) g")
            conn.execute("INSERT INTO search.chunks SELECT md5(g::text), 'mail', g "
                         "FROM generate_series(1, 2000) g")
            conn.execute("INSERT INTO search.chunk_bits SELECT 'mail', g::text "
                         "FROM generate_series(1, 2000) g")
        self.addCleanup(self._drop_space)
        patcher = mock.patch.object(fs, "TABLESPACE", self.space)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _drop_space(self):
        pg_testdb.drop_db(self.name)   # its relations first: then the tablespace is empty
        with psycopg.connect(pg_testdb.ADMIN_DSN, autocommit=True) as conn:
            conn.execute(f"DROP TABLESPACE IF EXISTS {self.space}")

    def run_job(self, target):
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            out = fs.moves(conn, target, max_load=100000, say=lambda row: None,
                           free_gb=lambda path: 1000.0)
            self.assertNotIn("stopped", out)
            self.assertEqual(out["left"], [])
            # no load_state row: a checkpoint there would make the follower re-read every
            # traverse fact in full (the fold reads it as a load)
            self.assertIsNone(conn.execute("SELECT to_regclass('ontology.load_state')"
                                           ).fetchone()[0])
            return {i["index"]: i["tablespace"] for i in fs.status(conn)["indexes"]}

    def test_move_puts_every_walk_index_there_valid_and_back_undoes_it(self):
        where = self.run_job(self.space)
        self.assertEqual(set(where), {
            "search.chunk_vectors_k_mail_v_idx",
            "search.chunk_vectors_k_attachment_v_idx", "search.chunks_sha_perm",
            "search.chunk_bits_slice"})
        self.assertEqual(set(where.values()), {self.space}, where)
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'search' "
                "AND NOT i.indisvalid").fetchone()[0], 0)
            # nothing lost: the moved indexes answer as before
            conn.execute("SET enable_seqscan = off")
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM search.chunk_vectors WHERE v BETWEEN 1 AND 2000"
            ).fetchone()[0], 2000)
            self.assertEqual(conn.execute(
                "SELECT n FROM search.chunks WHERE content_sha = md5('77') AND kind = 'mail'"
            ).fetchone()[0], 77)
            # a new kind's index is made in the tablespace (the parent's)
            conn.execute("CREATE TABLE search.chunk_vectors_k_teams PARTITION OF "
                         "search.chunk_vectors FOR VALUES IN ('teams')")
            from operating.pg.maintenance import _tablespace_of
            self.assertEqual(_tablespace_of(conn, "search.chunk_vectors_bq"), self.space)
            self.assertEqual(_tablespace_of(conn, "search.chunk_vectors_k_teams_v_idx"),
                             self.space)
        where = self.run_job("pg_default")
        self.assertEqual(set(where.values()), {"pg_default"}, where)
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            self.assertEqual(_tablespace_of(conn, "search.chunk_vectors_bq"), "pg_default")
            fs.drop(conn)
            self.assertIsNone(conn.execute("SELECT 1 FROM pg_tablespace WHERE spcname = %s",
                                           (self.space,)).fetchone())

    def test_a_missing_walk_index_refuses_and_drop_refuses_while_in_use(self):
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            conn.execute(f"ALTER INDEX {fs.PARENT} SET TABLESPACE {self.space}")
            conn.execute(f"ALTER INDEX search.chunks_sha_perm SET TABLESPACE {self.space}")
            with self.assertRaisesRegex(RuntimeError, "fast_space_not_empty"):
                fs.drop(conn)
            conn.execute("DROP INDEX search.chunks_sha_perm")
            with self.assertRaisesRegex(LookupError, "search.chunks_sha_perm"):
                fs.moves(conn, self.space)

    def test_the_disk_floor_stops_before_a_copy_and_says_so(self):
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            out = fs.moves(conn, self.space, say=lambda row: None, floor_gb=60,
                           free_gb=lambda path: 60.0)
            self.assertIn("disk_floor", out["stopped"])
            self.assertEqual(out["moved"], [])
            self.assertEqual({i["tablespace"] for i in fs.status(conn)["indexes"]},
                             {"pg_default"})


if __name__ == "__main__":
    unittest.main()
