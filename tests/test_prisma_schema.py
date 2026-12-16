"""prisma/ stays the structure of the real tables (tools/gen_prisma.py).

* Each SQLite store's schema (prisma/app/<store>.prisma) is regenerated from its declared
  steps and must equal the checked-in file; a file for a store that no longer exists fails.
* schema.prisma names the digest of operating/pg/migrations: a new or edited migration
  fails here until the file is regenerated (no database needed).
* With a Postgres server, a scratch database built by the migrations is introspected and
  rendered (plus the indexes only production holds) and must equal schema.prisma.
* Unknown database facts fail generation instead of being guessed.
* The throwaway cluster leaves nothing behind: a failed initdb or start removes its folder and
  exits 75 (the host's failure, no verdict); a run killed outright is swept by the next one.
"""
from __future__ import annotations

import copy
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import gen_prisma as gp  # noqa: E402


class AppSchemas(unittest.TestCase):
    def test_every_declared_store_has_its_current_schema(self):
        rendered = gp.render_app()
        on_disk = {p.name for p in gp.APP_DIR.glob("*.prisma")}
        self.assertEqual(on_disk, set(rendered), "run python3 tools/gen_prisma.py app")
        for name, text in rendered.items():
            self.assertEqual((gp.APP_DIR / name).read_text("utf-8"), text,
                             f"{name} is stale: run python3 tools/gen_prisma.py app")

    def test_a_table_change_changes_the_rendered_schema(self):
        import sqlite3
        conn = sqlite3.connect(":memory:")
        conn.executescript("CREATE TABLE t (id TEXT PRIMARY KEY NOT NULL, n INTEGER)")
        before = gp.render_sqlite_store("s", "s", gp.introspect_sqlite(conn), 1)
        conn.executescript("ALTER TABLE t ADD COLUMN extra TEXT")
        after = gp.render_sqlite_store("s", "s", gp.introspect_sqlite(conn), 1)
        self.assertNotEqual(before, after)
        self.assertIn("extra String?", after)

    def test_a_table_rows_cannot_be_addressed_by_is_ignored_not_given_an_id(self):
        import sqlite3
        conn = sqlite3.connect(":memory:")
        conn.executescript("CREATE TABLE k (key TEXT PRIMARY KEY, v TEXT NOT NULL)")
        text = gp.render_sqlite_store("s", "s", gp.introspect_sqlite(conn), 1)
        self.assertIn("@@ignore", text)

    def test_an_unknown_sqlite_type_fails(self):
        import sqlite3
        conn = sqlite3.connect(":memory:")
        conn.executescript("CREATE TABLE t (id INTEGER PRIMARY KEY, g GEOMETRY)")
        with self.assertRaises(gp.GenerationError):
            gp.render_sqlite_store("s", "s", gp.introspect_sqlite(conn), 1)


def _catalog():
    column = {"name": "id", "format": "text", "type": "text", "array": False, "element": None,
              "not_null": True, "default": None, "generated": False, "identity": None}
    return {"functions": [], "sequences": [], "relations": {"ontology.t": {
        "schema": "ontology", "name": "t", "kind": "table", "columns": [column],
        "primary_key": {"name": "t_pkey", "columns": ["id"], "definition": ""},
        "uniques": [], "checks": [], "foreign_keys": [], "indexes": [], "triggers": []}}}


class PostgresSchema(unittest.TestCase):
    def test_schema_names_the_current_migrations(self):
        text = gp.PG_OUT.read_text("utf-8")
        self.assertIn(f"// Migrations: sha256 {gp.migrations_digest()} ", text,
                      "a migration changed: run python3 tools/gen_prisma.py pg "
                      "--scratch-cluster")

    def test_unknown_column_type_index_method_and_default_fail(self):
        for path, value in ((("columns", 0, "type"), "cidr"),
                            (("columns", 0, "default"), "gen_random_uuid()")):
            catalog = _catalog()
            target = catalog["relations"]["ontology.t"]
            target[path[0]][path[1]][path[2]] = value
            with self.assertRaises(gp.GenerationError, msg=value):
                gp.render_pg(catalog)
        catalog = _catalog()
        catalog["relations"]["ontology.t"]["indexes"].append({
            "table": "ontology.t", "name": "t_odd", "method": "bloom", "include": [],
            "columns": [{"name": "id", "opclass_default": True, "collation": None,
                         "desc": False}], "predicate": None, "expression": False,
            "definition": ""})
        with self.assertRaises(gp.GenerationError):
            gp.render_pg(catalog)

    def test_what_prisma_cannot_say_is_written_as_a_comment(self):
        catalog = _catalog()
        rel = catalog["relations"]["ontology.t"]
        rel["checks"].append({"name": "t_id_check", "columns": ["id"],
                              "definition": "CHECK ((id <> ''::text))"})
        rel["indexes"].append({
            "table": "ontology.t", "name": "t_live", "method": "btree", "include": [],
            "columns": [{"name": "id", "opclass_default": True, "collation": None,
                         "desc": False}], "predicate": "(id <> 'x'::text)",
            "expression": False,
            "definition": "CREATE INDEX t_live ON ontology.t USING btree (id) WHERE ..."})
        text = gp.render_pg(catalog)
        self.assertIn("/// check t_id_check: CHECK ((id <> ''::text))", text)
        self.assertIn("/// index not expressible in Prisma: CREATE INDEX t_live", text)
        self.assertNotIn('map: "t_live"', text)

    def test_a_production_only_index_a_migration_now_makes_fails(self):
        catalog = {"functions": [], "sequences": [], "relations": {}}
        for index in gp.PRODUCTION_ONLY_INDEXES:
            catalog["relations"].setdefault(index["table"], {"indexes": []})
        first = gp.PRODUCTION_ONLY_INDEXES[0]
        catalog["relations"][first["table"]]["indexes"].append(copy.deepcopy(first))
        with self.assertRaises(gp.GenerationError):
            gp.with_production_only(catalog)

    def test_schema_equals_the_migrated_structure(self):
        from operating.tests import pg_testdb
        name, dsn = pg_testdb.create_db()
        try:
            gp.build_from_migrations(dsn)
            catalog = gp.with_production_only(gp.catalog_from(dsn))
        finally:
            pg_testdb.drop_db(name)
        self.assertEqual(gp.render_pg(catalog), gp.PG_OUT.read_text("utf-8"),
                         "run python3 tools/gen_prisma.py pg --scratch-cluster")

    def test_a_database_that_holds_a_schema_is_never_migrated(self):
        from operating.tests import pg_testdb
        import psycopg
        name, dsn = pg_testdb.create_db()
        try:
            with psycopg.connect(dsn, autocommit=True) as conn:
                conn.execute("CREATE SCHEMA ontology")
            with self.assertRaises(gp.GenerationError):
                gp.build_from_migrations(dsn)
            with psycopg.connect(dsn) as conn:
                self.assertIsNone(conn.execute(
                    "SELECT to_regclass('plx_meta.migrations')").fetchone()[0])
        finally:
            pg_testdb.drop_db(name)


def _running(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return state != "Z"


class ScratchClusterCleanup(unittest.TestCase):
    """12-15: an orphaned postmaster and /tmp/plxprisma-* folders leaked from the lander's
    scratch clusters (a failed initdb kept its folder; pg_ctl's server outlived a killed run)."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.scratch = self.tmp / "t"
        self.scratch.mkdir()
        patch = mock.patch.object(tempfile, "tempdir", str(self.scratch))
        patch.start()
        self.addCleanup(patch.stop)

    def fake_bindir(self, initdb: str, postgres: str) -> Path:
        bindir = self.tmp / "bin"
        bindir.mkdir(exist_ok=True)
        for name, body in (("initdb", initdb), ("postgres", postgres), ("pg_isready", "exit 2\n")):
            (bindir / name).write_text("#!/bin/sh\n" + body)
            (bindir / name).chmod(0o755)
        return bindir

    def leftovers(self) -> list:
        return sorted(self.scratch.glob(gp.SCRATCH_PREFIX + "*"))

    def test_a_failed_initdb_or_start_leaves_no_folder_and_is_the_hosts_failure(self) -> None:
        cases = (("echo 'initdb: could not create directory' >&2; exit 1\n", "exit 0\n", "initdb failed"),
                 ('mkdir -p "$2"\n', "echo 'FATAL: could not create shared memory'; exit 1\n",
                  "the server exited"))
        for initdb, postgres, said in cases:
            bindir = self.fake_bindir(initdb, postgres)
            with mock.patch.dict(os.environ, {"PLX_PG_BINDIR": str(bindir)}):
                with self.assertRaisesRegex(gp.ClusterUnavailable, said):
                    with gp.ScratchCluster():
                        self.fail("entered")
                self.assertEqual(self.leftovers(), [], said)
                with mock.patch.object(gp, "_compare_or_write") as wrote:
                    self.assertEqual(gp.main(["pg", "--scratch-cluster"]), gp.INFRA_EXIT)
                wrote.assert_not_called()
            self.assertEqual(self.leftovers(), [])

    def test_a_dead_runs_server_and_folder_are_swept_a_live_runs_never(self) -> None:
        dead = self.scratch / (gp.SCRATCH_PREFIX + "dead")
        live = self.scratch / (gp.SCRATCH_PREFIX + "live")
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        for root, owner in ((dead, gone.pid), (live, os.getpid())):
            (root / "data").mkdir(parents=True)
            (root / gp.OWNER_FILE).write_text(str(owner))
        server = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)", str(dead)])
        self.addCleanup(lambda: server.poll() is None and server.kill())
        (dead / "data" / "postmaster.pid").write_text(f"{server.pid}\n{dead}/data\n")
        stranger = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
        self.addCleanup(stranger.kill)
        reused = self.scratch / (gp.SCRATCH_PREFIX + "reused")   # its pid now another process's
        (reused / "data").mkdir(parents=True)
        (reused / gp.OWNER_FILE).write_text(str(gone.pid))
        for root in (live, reused):
            (root / "data" / "postmaster.pid").write_text(f"{stranger.pid}\n")
        self.assertEqual(gp.sweep_leftovers(), [str(dead), str(reused)])
        server.wait(timeout=20)
        self.assertEqual(self.leftovers(), [live])
        self.assertIsNone(stranger.poll(), "a process not naming the folder is never signalled")

    def test_a_real_cluster_killed_with_its_group_leaves_no_server_and_the_next_run_sweeps(self) -> None:
        try:
            gp._pg_bindir()
            import psycopg  # noqa: F401
        except Exception as exc:   # said, never a silent pass
            self.skipTest(f"no Postgres server with pgvector or psycopg here: {exc}")
        script = ("import sys, time; sys.path.insert(0, sys.argv[1]); import tempfile; "
                  "tempfile.tempdir = sys.argv[2]; import gen_prisma as gp\n"
                  "with gp.ScratchCluster() as c:\n"
                  "    print(open(c.data / 'postmaster.pid').read().split()[0], flush=True)\n"
                  "    time.sleep(300)\n")
        run = subprocess.Popen([sys.executable, "-c", script, str(ROOT / "tools"), str(self.scratch)],
                               stdout=subprocess.PIPE, text=True, start_new_session=True)
        self.addCleanup(lambda: run.poll() is None and os.killpg(run.pid, signal.SIGKILL))
        server = int(run.stdout.readline())
        self.assertTrue(_running(server))
        os.killpg(run.pid, signal.SIGKILL)   # what the lander's timeout ends with
        run.wait(timeout=10)
        deadline = time.monotonic() + 10
        while _running(server) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertFalse(_running(server), "the server ended with its group")
        self.assertEqual(len(self.leftovers()), 1)
        self.assertEqual(len(gp.sweep_leftovers()), 1)
        self.assertEqual(self.leftovers(), [])


if __name__ == "__main__":
    unittest.main()
