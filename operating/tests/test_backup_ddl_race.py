"""The nightly dump against schema changes (12-14: all three attempts of a night failed while
the raw sources copy swapped tables): transient ``__next`` tables are neither dumped nor
counted (the counted set is the dumped set) and never wait the dump; a table swapped in
after the dump's snapshot is never dumped empty: the attempt is thrown away and tried again;
a lock not free, in our hold or in pg_dump's own LOCK TABLE, is tried again after the DDL
job yields; a race lasting past the wait fails the night, typed in the manifest, and the
backup alarm says it. The DDL side: the raw sources copy's swaps wait while the backup runs.
Real Postgres (``pg_testdb``) and pg_dump 17."""
from __future__ import annotations

import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from operating.tests import pg_testdb

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

ROOT = Path(__file__).resolve().parents[2]
BACKUP = ROOT / "deploy" / "backup"
_spec = importlib.util.spec_from_file_location("plx_backup_race", BACKUP / "plx_backup.py")
plx_backup = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plx_backup)


def _pg_bin() -> str | None:
    if os.environ.get("PG_BIN"):
        return os.environ["PG_BIN"]
    if Path("/usr/lib/postgresql/17/bin/pg_dump").exists():
        return "/usr/lib/postgresql/17/bin"
    found = shutil.which("pg_dump")
    return str(Path(found).resolve().parent) if found else None


class DumpRaceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.pg_bin = _pg_bin()
        if cls.pg_bin is None:
            raise unittest.SkipTest("no pg_dump")
        cls.db, dsn = pg_testdb.create_db()
        server = {k: os.environ[v] for k, v in (("host", "PGHOST"), ("port", "PGPORT"))
                  if os.environ.get(v)}
        cls.dsn = psycopg.conninfo.make_conninfo(dsn, **server)

    @classmethod
    def tearDownClass(cls) -> None:
        pg_testdb.drop_db(cls.db)

    def setUp(self) -> None:
        with psycopg.connect(self.dsn, autocommit=True) as c:
            c.execute("DROP SCHEMA IF EXISTS keep CASCADE")
            c.execute("DROP SCHEMA IF EXISTS raw CASCADE")
            c.execute("CREATE SCHEMA keep")
            c.execute("CREATE SCHEMA raw")
            c.execute("CREATE TABLE keep.t AS SELECT g AS n FROM generate_series(1, 3) g")
            c.execute("CREATE TABLE keep.s AS SELECT g AS n FROM generate_series(1, 2) g")
            c.execute("CREATE VIEW keep.v AS SELECT n FROM keep.t")
            c.execute("CREATE TABLE keep.big__next AS SELECT g AS n FROM generate_series(1, 7) g")
            c.execute("CREATE TABLE raw.r (k text)")
            c.execute("CREATE TABLE raw.r__next (k text)")
        self.tmp = Path(tempfile.mkdtemp(prefix="plx-backup-race-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        env = {"PG_BIN": self.pg_bin, "PLX_BACKUP_PG_SCHEMA_ONLY": "raw",
               "PLX_BACKUP_LOCK_WAIT": "1s", "PLX_BACKUP_RACE_POLL_S": "0.05",
               "PLX_BACKUP_RACE_WAIT_MIN": "1"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.target = self.tmp / "x.dump"
        self.blockers: list = []
        self.addCleanup(self._close_blockers)

    def _close_blockers(self) -> None:
        for conn in self.blockers:
            with contextlib.suppress(Exception):
                conn.close()

    def blocker(self, statement: str):
        """Another session holding ``statement``'s lock in an open transaction."""
        conn = psycopg.connect(self.dsn)
        conn.execute(statement)
        self.blockers.append(conn)
        return conn

    def toc(self) -> list[tuple[str, str]]:
        """(kind, schema.name) of every TABLE / TABLE DATA entry of the dump."""
        listed = subprocess.run([f"{self.pg_bin}/pg_restore", "-l", str(self.target)],
                                capture_output=True, text=True, check=True).stdout
        out = []
        for line in listed.splitlines():
            if line.startswith(";") or not line.strip():
                continue
            for kind in ("TABLE DATA", "TABLE"):
                at = line.find(f" {kind} ")
                if at >= 0:
                    rest = line[at + len(kind) + 2:].split()
                    out.append((kind, f"{rest[0]}.{rest[1]}"))
                    break
        return out

    def dumped_rows(self, table: str) -> int:
        schema, name = table.split(".")
        text = subprocess.run([f"{self.pg_bin}/pg_restore", "--data-only", "-n", schema,
                               "-t", name, "-f", "-", str(self.target)],
                              capture_output=True, text=True, check=True).stdout
        rows, inside = 0, False
        for line in text.splitlines():
            if line.startswith("COPY "):
                inside = True
            elif line == "\\.":
                inside = False
            elif inside:
                rows += 1
        return rows

    def test_transient_tables_are_neither_dumped_nor_counted_and_never_wait_the_dump(self):
        # an index build on a __next table holds ACCESS EXCLUSIVE for minutes (12-14: pg_dump
        # waited its 300 s on one and failed)
        self.blocker("LOCK TABLE keep.big__next IN ACCESS EXCLUSIVE MODE")
        races: list = []
        counts = plx_backup._dump(self.dsn, self.target, races=races)
        self.assertEqual(races, [])
        mine = {k: v for k, v in counts.items() if k.split(".")[0] in ("keep", "raw")}
        self.assertEqual(mine, {"keep.t": 3, "keep.s": 2, "raw.r": None})
        toc = self.toc()
        self.assertFalse([e for e in toc if "__next" in e[1]], toc)
        # the counted set is the dumped set: every table, and data for every counted one
        self.assertEqual({n for k, n in toc if k == "TABLE"}, set(counts))
        self.assertEqual({n for k, n in toc if k == "TABLE DATA"},
                         {n for n, v in counts.items() if v is not None})
        self.assertEqual(self.dumped_rows("keep.t"), 3)

    def test_a_job_s_unlogged_stage_is_left_out_by_the_one_rule_and_its_drop_never_waits(self):
        # 12-19: plx-history-pull's DROP TABLE biz.page_items_stage_history queued behind the
        # dump's hold and pg_dump's LOCK TABLE behind the DROP: two nights without a dump. Any
        # unlogged table is a job's stage, whatever its name (one with pattern characters too)
        with psycopg.connect(self.dsn, autocommit=True) as c:
            c.execute("CREATE UNLOGGED TABLE keep.page_stage AS SELECT g AS n "
                      "FROM generate_series(1, 4) g")
            c.execute('CREATE UNLOGGED TABLE keep."odd*.stage""x" (n bigserial, v text)')
            c.execute('INSERT INTO keep."odd*.stage""x" (v) VALUES (\'a\')')
            c.execute('CREATE TABLE keep."odd_.stage""x" AS SELECT 1 AS n')   # logged: kept
            # an unlogged table a kept view reads: its definition must come back, so kept
            c.execute("CREATE UNLOGGED TABLE keep.viewed AS SELECT 1 AS n")
            c.execute("CREATE VIEW keep.reads_viewed AS SELECT n FROM keep.viewed")
        real = plx_backup._hold
        dropped: list = []

        def hold_then_drop(conn, lock_wait):
            held = real(conn, lock_wait)
            with psycopg.connect(self.dsn, autocommit=True) as job:   # the job's next stage
                job.execute("SET lock_timeout = '2s'")
                job.execute("DROP TABLE IF EXISTS keep.page_stage")
                job.execute('DROP TABLE keep."odd*.stage""x"')
            dropped.append(1)
            return held

        races: list = []
        with mock.patch.object(plx_backup, "_hold", hold_then_drop):
            counts = plx_backup._dump(self.dsn, self.target, races=races)
        self.assertEqual((races, dropped), ([], [1]))
        mine = {k: v for k, v in counts.items() if k.split(".")[0] in ("keep", "raw")}
        self.assertEqual(mine, {"keep.t": 3, "keep.s": 2, "raw.r": None, 'keep.odd_.stage"x': 1,
                                "keep.viewed": 1})
        toc = self.toc()
        self.assertEqual({n for k, n in toc if k == "TABLE"}, set(counts))
        listed = subprocess.run([f"{self.pg_bin}/pg_restore", "-l", str(self.target)],
                                capture_output=True, text=True, check=True).stdout
        self.assertNotIn("page_stage", listed)
        self.assertNotIn("odd*", listed)   # the table and its owned sequence
        # a restore of the set brings the kept definitions up and counts what was counted
        db, dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, db)
        server = {k: os.environ[v] for k, v in (("host", "PGHOST"), ("port", "PGPORT"))
                  if os.environ.get(v)}
        target = psycopg.conninfo.make_conninfo(dsn, **server)
        subprocess.run([f"{self.pg_bin}/pg_restore", "--exit-on-error", "--no-owner",
                        "--no-tablespaces", "-d", target, str(self.target)], check=True,
                       capture_output=True)
        with psycopg.connect(target) as conn:
            back = plx_backup.table_counts(conn, skip_schemas=["raw"])
            self.assertEqual(conn.execute("SELECT n FROM keep.reads_viewed").fetchall(), [(1,)])
        self.assertEqual({k: v for k, v in back.items() if k.split(".")[0] in ("keep", "raw")},
                         mine)

    def test_a_table_swapped_after_the_snapshot_is_never_dumped_empty(self):
        real = plx_backup._hold
        swaps = []

        def swap_then_hold(conn, lock_wait):
            if not swaps:   # the copy's swap commits between the snapshot and the locks
                with psycopg.connect(self.dsn, autocommit=True) as other:
                    other.execute("CREATE TABLE keep.s_new AS SELECT g AS n "
                                  "FROM generate_series(1, 4) g")
                    other.execute("DROP TABLE keep.s")
                    other.execute("ALTER TABLE keep.s_new RENAME TO s")
                swaps.append(1)
            return real(conn, lock_wait)

        races: list = []
        with mock.patch.object(plx_backup, "_hold", swap_then_hold):
            counts = plx_backup._dump(self.dsn, self.target, races=races)
        self.assertEqual(len(races), 1, races)
        self.assertIn("swapped_after_snapshot", races[0]["why"])
        # the retry's snapshot sees the swapped-in rows; the count and the dump agree
        self.assertEqual(counts["keep.s"], 4)
        self.assertEqual(self.dumped_rows("keep.s"), 4)

    def test_a_table_truncated_after_the_snapshot_is_never_dumped_empty(self):
        # TRUNCATE keeps the oid but not MVCC-safe: the snapshot would read the table empty
        real = plx_backup._hold
        done = []

        def truncate_then_hold(conn, lock_wait):
            if not done:
                with psycopg.connect(self.dsn, autocommit=True) as other:
                    other.execute("BEGIN")
                    other.execute("TRUNCATE keep.t")
                    other.execute("INSERT INTO keep.t SELECT generate_series(1, 5)")
                    other.execute("COMMIT")
                done.append(1)
            return real(conn, lock_wait)

        races: list = []
        with mock.patch.object(plx_backup, "_hold", truncate_then_hold):
            counts = plx_backup._dump(self.dsn, self.target, races=races)
        self.assertEqual(len(races), 1, races)
        self.assertIn("rewritten_after_snapshot:1 (first \"keep\".\"t\")", races[0]["why"])
        self.assertEqual(counts["keep.t"], 5)
        self.assertEqual(self.dumped_rows("keep.t"), 5)

    def test_a_lock_not_free_is_tried_again_once_the_ddl_job_yields(self):
        held = self.blocker("LOCK TABLE keep.t IN ACCESS EXCLUSIVE MODE")
        slept = []

        def yield_then_sleep(seconds):
            slept.append(seconds)
            held.commit()   # the DDL job's transaction ends; it waits out the backup now

        races: list = []
        counts = plx_backup._dump(self.dsn, self.target, races=races, sleep=yield_then_sleep)
        self.assertEqual([r["why"] for r in races], ["lock_not_free_within:1s"])
        self.assertEqual(len(slept), 1)
        self.assertEqual(counts["keep.t"], 3)
        self.assertEqual(self.dumped_rows("keep.t"), 3)

    def test_a_ddl_request_queued_before_pg_dump_s_own_lock_is_tried_again(self):
        real = plx_backup._run_pg_dump
        waiter: dict = {}

        def queue_ddl_then_dump(*args, **kwargs):
            if not waiter:
                conn = psycopg.connect(self.dsn, autocommit=True)
                self.blockers.append(conn)
                pid = conn.info.backend_pid

                def ddl():
                    conn.execute("BEGIN")
                    conn.execute("LOCK TABLE keep.t IN ACCESS EXCLUSIVE MODE")
                    conn.execute("COMMIT")
                waiter["thread"] = threading.Thread(target=ddl, daemon=True)
                waiter["thread"].start()
                with psycopg.connect(self.dsn, autocommit=True) as probe:
                    for _ in range(200):   # queued behind the snapshot session's lock
                        if probe.execute("SELECT EXISTS (SELECT FROM pg_locks WHERE pid = %s "
                                         "AND NOT granted)", (pid,)).fetchone()[0]:
                            break
                        time.sleep(0.05)
                    else:
                        self.fail("the DDL request never queued")
            return real(*args, **kwargs)

        races: list = []
        stderr = io.StringIO()
        with mock.patch.object(plx_backup, "_run_pg_dump", queue_ddl_then_dump), \
                mock.patch.object(plx_backup.sys, "stderr", stderr):
            counts = plx_backup._dump(self.dsn, self.target, races=races)
        waiter["thread"].join(10)
        self.assertEqual([r["why"] for r in races], ["pg_dump_lock_not_free_within:1s"],
                         stderr.getvalue()[-2000:])
        self.assertIn("Query was: LOCK TABLE", stderr.getvalue())   # passed through
        self.assertEqual(counts["keep.t"], 3)
        self.assertEqual(self.dumped_rows("keep.t"), 3)

    def test_a_race_past_the_wait_fails_the_night_typed_and_the_alarm_says_it(self):
        self.blocker("LOCK TABLE keep.t IN ACCESS EXCLUSIVE MODE")   # a job that never yields
        state = self.tmp / "state"
        state.mkdir()
        (state / "label.json").write_text("{}")
        config = self.tmp / "config"
        config.mkdir()
        (config / "plx-demo.service").write_text("[Service]\nExecStart=/bin/true\n")
        root = self.tmp / "backups"
        with mock.patch.dict(os.environ, {
                "PLX_PG_DSN": self.dsn, "PLX_BACKUP_DIR": str(root),
                "PLX_STATE_DIR": str(state), "PLX_BACKUP_STATE_FILES": "label.json",
                "PLX_BACKUP_EXTRA_FILES": "", "PLX_BACKUP_CONFIG_PATHS": str(config),
                "PLX_BACKUP_MIN_FREE_GB": "0", "PLX_BACKUP_RACE_WAIT_MIN": "0.005"}), \
                mock.patch.object(plx_backup.sys, "stderr", io.StringIO()):
            code, out = plx_backup.backup()
        self.assertEqual(code, 6, out)
        self.assertTrue(out["pg_problem"].startswith("ddl_race: lock_not_free_within:1s ("),
                        out["pg_problem"])
        self.assertGreaterEqual(len(out["pg_races"]), 1)
        manifest = json.loads(next((root / "daily").glob("manifest-*.json")).read_text())
        self.assertEqual(manifest["pg_problem"], out["pg_problem"])
        self.assertFalse(list((root / "daily").glob("plx-*.dump")))   # no partial dump kept
        from operating import ops_alarms, ops_alarms_backup
        when, why = ops_alarms.newest_backup(root)
        self.assertIsNone(when, why)   # not a complete set: the age alarm keeps counting
        [check] = ops_alarms_backup.set_partial_check(root)
        self.assertEqual((check["name"], check["state"]), ("backup_set_partial", "breach"))
        self.assertIn("dump: ddl_race: lock_not_free_within:1s", check["detail"])


class TransientNamesTest(unittest.TestCase):
    def test_the_backup_leaves_out_the_copy_s_own_new_table_suffix(self):
        from operating.pg import raw_sources
        self.assertIn(raw_sources.NEXT_SUFFIX, plx_backup.TRANSIENT_TABLE_SUFFIXES)
        for suffix in plx_backup.TRANSIENT_TABLE_SUFFIXES:   # pg_dump pattern characters
            self.assertFalse(set(suffix) & set('*?".'), suffix)
        self.assertTrue(plx_backup.transient("x__next"))
        self.assertFalse(plx_backup.transient("next_steps"))
        self.assertTrue(plx_backup.transient("any_name", "u"))
        self.assertFalse(plx_backup.transient("any_name", "u", needed=True))

    def test_no_migration_makes_an_unlogged_table(self):
        # a restore leaves every unlogged table out: one a migration made (not its job) would
        # be missing after a restore while the migration ledger says it ran
        import re
        found = []
        for path in sorted((ROOT / "operating").glob("**/migrations/*.sql")):
            text = re.sub(r"/\*.*?\*/", " ", path.read_text(encoding="utf-8"), flags=re.S)
            text = re.sub(r"--[^\n]*", " ", text)
            if re.search(r"\bUNLOGGED\b", text, re.I):
                found.append(path.name)
        self.assertEqual(found, [])


class _FakePg:
    """The session ``raw_sources._locked`` drives: a transaction and statements."""

    def __init__(self):
        self.statements: list[str] = []

    @contextlib.contextmanager
    def transaction(self):
        yield

    def execute(self, statement, *args):
        self.statements.append(statement)


class RawSourcesYieldTest(unittest.TestCase):
    def setUp(self):
        from ontology import window_lock
        from operating.pg import raw_sources
        self.wl, self.rs = window_lock, raw_sources
        self.tmp = Path(tempfile.mkdtemp(prefix="plx-raw-yield-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        env = {k: v for k, v in os.environ.items() if k != window_lock.ENV_DIR}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.rs._WINDOWS.update, dict(self.rs._WINDOWS))
        self.rs._WINDOWS["state"] = str(self.tmp)
        poll = mock.patch.object(self.rs, "BACKUP_POLL_SECONDS", 0.02)
        poll.start()
        self.addCleanup(poll.stop)
        self.addCleanup(self.wl.unguard, "backup")

    def test_a_swap_waits_while_the_backup_runs_and_goes_on_when_it_ends(self):
        # the backup holds its running lock (backup.sh: guard-exec backup)
        self.assertIsNone(self.wl.guard("backup", state_dir=self.tmp))
        done = threading.Event()
        pg = _FakePg()
        err = io.StringIO()

        def swap():
            with mock.patch.object(self.wl.sys, "stderr", err):
                self.rs._locked(pg, lambda pg: (pg.execute("ALTER TABLE x RENAME TO y"),
                                                done.set()))

        worker = threading.Thread(target=swap, daemon=True)
        worker.start()
        self.assertFalse(done.wait(0.5))
        self.assertEqual(pg.statements, [])   # no DDL, not even the lock_timeout setting
        self.wl.unguard("backup")             # the backup ends
        self.assertTrue(done.wait(5))
        worker.join(5)
        self.assertIn("ALTER TABLE x RENAME TO y", pg.statements)
        said = [json.loads(line) for line in err.getvalue().splitlines()]
        self.assertEqual((said[0]["yield"], said[0]["to"]), ("raw-sources", "backup"))
        self.assertEqual(said[-1]["state"], "done")

    def test_no_backup_running_means_no_wait(self):
        pg = _FakePg()
        started = time.monotonic()
        self.assertEqual(self.rs._locked(pg, lambda pg: "ok"), "ok")
        self.assertLess(time.monotonic() - started, 1.0)


if __name__ == "__main__":
    unittest.main()
