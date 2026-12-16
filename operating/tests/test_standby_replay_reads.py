"""Standby reads that survive WAL replay (``operating.standby_route.survive`` / ``keyed_pages``).

12-15: link_judge's export on the Ask's standby (archive shipping, max_standby_archive_delay
30 s, hot_standby_feedback off) was cancelled "conflict with recovery" three times in a row: a
whole-table statement held the replay back. A long read is now short keyed pages, each repeated
when the replay cancels it; nothing is cut, and a read cancelled past the bound raises.
Evidence label: ``isolated-fixture`` (a stand-in connection that serves pages by key and cancels
the ones it is told to)."""
from __future__ import annotations

import datetime as dt
import gzip
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import threading
import types
import unittest
from typing import Any
from unittest import mock

from operating import standby_route as sr

ROOT = Path(__file__).resolve().parents[2]


class Conflict(Exception):
    sqlstate = "40001"


def conflict() -> Conflict:
    return Conflict("canceling statement due to conflict with recovery")


class Conn:
    """A stand-in autocommit connection over ``rows`` (key first): it answers the page
    statements ``keyed_pages`` sends, by key and limit, and cancels the statements numbered in
    ``cancel`` (1-based) as a replaying standby does."""

    def __init__(self, rows: list[tuple], cancel: set[int] = frozenset(), autocommit: bool = True):
        self.rows = sorted(rows)
        self.cancel = set(cancel)
        self.autocommit = autocommit
        self.statements = 0

    def execute(self, sql: str, args: dict[str, Any]) -> "Conn":
        self.statements += 1
        if self.statements in self.cancel:
            raise conflict()
        limit = int(re.search(r"LIMIT (\d+)", sql).group(1))
        after = args.get("plx_after")
        self.result = [r for r in self.rows if after is None or r[0] > after][:limit]
        return self

    def fetchall(self) -> list[tuple]:
        return self.result

    def fetchone(self) -> tuple:
        """A bound statement (``key_ranges``): the page's max key and its count."""
        keys = [r[0] for r in self.result]
        return (max(keys) if keys else None, len(keys))


class KeyedPagesTests(unittest.TestCase):
    def read(self, conn: Conn, page_rows: int) -> list[tuple]:
        return list(sr.keyed_pages(conn, "SELECT t.object_ids[1] AS k, t.subject FROM biz.emails t",
                                   "k", page_rows=page_rows, sleep=lambda s: None))

    def test_every_row_once_at_1_10_60_rows_with_cancelled_pages(self):
        for n in (1, 10, 60):
            for page_rows in (1, 7, 60, 100):
                with self.subTest(n=n, page_rows=page_rows):
                    rows = [(f"o{i:03d}", f"subject {i}") for i in range(n)]
                    conn = Conn(rows, cancel={1, 3, 4})     # the first page and later ones cut
                    got = self.read(conn, page_rows)
                    self.assertEqual(got, sorted(rows))        # none lost, none twice, in key order

    def test_each_page_is_its_own_short_statement_by_key(self):
        conn = Conn([(f"o{i:03d}", "") for i in range(20)])
        sent: list[tuple[str, dict]] = []
        real = conn.execute
        conn.execute = lambda sql, args: (sent.append((sql, dict(args))), real(sql, args))[1]
        self.read(conn, 7)
        self.assertEqual(len(sent), 3)                    # 7 + 7 + 6 rows: the short page ends it
        self.assertNotIn("plx_after", sent[0][1])
        self.assertIn("WHERE k > %(plx_after)s ORDER BY 1 LIMIT 7", sent[1][0])
        self.assertEqual((sent[1][1]["plx_after"], sent[2][1]["plx_after"]), ("o006", "o013"))

    def test_a_transaction_or_a_bad_page_size_is_refused(self):
        with self.assertRaises(ValueError):
            self.read(Conn([("a", "")], autocommit=False), 5)
        with self.assertRaises(ValueError):
            self.read(Conn([("a", "")]), 0)


class KeyRangesTests(unittest.TestCase):
    def test_the_ranges_cover_every_key_once_at_1_10_60_with_cancelled_bounds(self):
        for n in (0, 1, 10, 60):
            for page_rows in (1, 7, 60, 100):
                with self.subTest(n=n, page_rows=page_rows):
                    keys = [f"o{i:03d}" for i in range(n)]
                    conn = Conn([(k,) for k in keys], cancel={1, 2})
                    ranges = list(sr.key_ranges(conn, "SELECT t.object_ids[1] AS k FROM biz.emails t",
                                                "k", page_rows=page_rows, sleep=lambda s: None))
                    covered = [k for k in keys for lo, hi in ranges
                               if (lo is None or k > lo) and k <= hi]
                    self.assertEqual(covered, keys)            # each key in exactly one range
                    self.assertTrue(all(lo is None for lo, _ in ranges[:1]))


class SurviveTests(unittest.TestCase):
    def test_a_replay_cancel_is_repeated_and_anything_else_raised(self):
        calls = []

        def read():
            calls.append(1)
            if len(calls) < 3:
                raise conflict()
            return "rows"
        waits: list[float] = []
        self.assertEqual(sr.survive(read, sleep=waits.append), "rows")
        self.assertEqual(waits, [sr.CONFLICT_BACKOFF_S, 2 * sr.CONFLICT_BACKOFF_S])

        def broken():
            raise Conflict("deadlock detected")         # 40001 but no replay: never repeated
        with self.assertRaises(Conflict):
            sr.survive(broken, sleep=lambda s: self.fail("repeated"))

    def test_cancelled_past_the_bound_raises_never_a_partial_answer(self):
        calls = []

        def always():
            calls.append(1)
            raise conflict()
        with self.assertLogs("operating.standby_route", "ERROR"), self.assertRaises(Conflict):
            sr.survive(always, tries=3, sleep=lambda s: None)
        self.assertEqual(len(calls), 3)

    def test_the_definition_sees_a_cancel_through_its_wrappers_and_nothing_else(self):
        # the compat layer's sqlite3 error raised from the driver's, psql's text (no SQLSTATE)
        try:
            try:
                raise conflict()
            except Conflict as exc:
                raise sqlite3.OperationalError("postgres: store unreadable") from exc
        except sqlite3.OperationalError as wrapped:
            self.assertTrue(sr.recovery_conflict(wrapped))
        self.assertTrue(sr.recovery_conflict(RuntimeError(
            "psql failed: ERROR:  canceling statement due to conflict with recovery")))
        other = Conflict("terminating connection due to conflict with recovery")
        other.sqlstate = "57P04"                       # the database was dropped: not a replay
        self.assertFalse(sr.recovery_conflict(other))
        self.assertFalse(sr.recovery_conflict(RuntimeError("relation x does not exist")))


# ------------------------------------------------------------------ one test per job class
# Every job that reads a standby reads it one of these ways; each way survives a replay cancel
# and raises one still cancelled after ``CONFLICT_TRIES`` (never an empty or partial answer).

def _no_sleep():
    return mock.patch.object(sr.time, "sleep")


class CompatReaderTests(unittest.TestCase):
    """The ontology reads (``PgCompatConnection``): plan_resident, history_resident, plan_batch,
    proactive_incremental, vendor_watch, assist_nightly, answer_bank, source_precedence and
    every Ask tool a Spark job runs. 12-16: history_resident lost records to "postgres:
    SerializationFailure: canceling statement due to conflict with recovery"."""

    def conn(self, *, recovery: bool = True, status: str = "IDLE"):
        import psycopg
        from operating.pg import sqlite_compat as sc
        c = object.__new__(sc.PgCompatConnection)
        c._lock, c._trace, c._recovery, c._released = threading.RLock(), None, recovery, False
        held = mock.Mock(closed=False)
        held.pgconn.transaction_status = getattr(psycopg.pq.TransactionStatus, status)
        c._conn = held
        c.live = lambda: c._conn
        c.reconnects = []
        c._reconnect = lambda why, retry=False: c.reconnects.append(why)
        c._lost = lambda: True
        return c

    def failing(self, c, outcomes):
        """``_execute`` answers per call from ``outcomes``: an exception class to raise as the
        compat layer raises it (from the driver's error), else the rows."""
        calls = []

        def execute(sql, parameters):
            calls.append(sql)
            got = outcomes[min(len(calls), len(outcomes)) - 1]
            if isinstance(got, BaseException):
                raise sqlite3.OperationalError(f"postgres: {type(got).__name__}: {got}") from got
            return got
        c._execute = execute
        return calls

    def test_a_cancelled_read_on_the_standby_is_read_again(self):
        c = self.conn()
        calls = self.failing(c, [conflict(), conflict(), "rows"])
        with _no_sleep() as slept:
            self.assertEqual(c.execute("SELECT 1"), "rows")
        self.assertEqual(len(calls), 3)
        self.assertEqual([a.args[0] for a in slept.call_args_list],
                         [sr.CONFLICT_BACKOFF_S, 2 * sr.CONFLICT_BACKOFF_S])

    def test_a_session_the_replay_ended_is_opened_again_even_for_a_gated_read(self):
        import psycopg
        c = self.conn()
        ended = psycopg.errors.SerializationFailure(
            "terminating connection due to conflict with recovery")
        # an item-gated read (CASE ... END) is no plain read_only statement: the lost-session
        # retry passes it by, the replay's survive runs it again on the new session
        sql = "SELECT CASE WHEN x THEN 1 END FROM objects"
        calls = self.failing(c, [ended, "rows"])
        with _no_sleep():
            self.assertEqual(c.execute(sql), "rows")
        self.assertEqual((len(calls), c.reconnects), (2, ["lost during a statement"]))

    def test_cancelled_past_the_tries_raises(self):
        c = self.conn()
        calls = self.failing(c, [conflict()])
        with _no_sleep(), self.assertLogs("operating.standby_route", "ERROR"), \
                self.assertRaises(sqlite3.OperationalError):
            c.execute("SELECT 1")
        self.assertEqual(len(calls), sr.CONFLICT_TRIES)

    def test_never_repeated_in_a_transaction_on_the_primary_or_for_another_error(self):
        for kwargs, error in (({"status": "INTRANS"}, conflict()),
                              ({"recovery": False}, conflict()),
                              ({}, Conflict("relation x does not exist"))):
            with self.subTest(**kwargs, error=str(error)):
                c = self.conn(**kwargs)
                calls = self.failing(c, [error, "rows"])
                with _no_sleep() as slept, self.assertRaises(sqlite3.OperationalError):
                    c.execute("SELECT 1")
                self.assertEqual((len(calls), slept.call_count), (1, 0))


class _Cursor:
    def __init__(self, rows):
        self.rows = list(rows)

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def __iter__(self):
        return iter(self.rows)


class CommTextComputeTests(unittest.TestCase):
    """An autocommit job's own statements (comm_text compute; document_readings export the
    same way). 12-16 13:36 UTC: plx-comm-text failed, its emails statement cancelled."""

    class Pg:
        def __init__(self, rows, cancel_tail):
            self.rows, self.cancel_tail, self.tail_runs = rows, cancel_tail, 0
            self.autocommit = True

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            from operating.pg import comm_text as ct
            if sql.startswith("SET"):
                return _Cursor([])
            if sql == ct.STATE_EXISTS_SQL:
                return _Cursor([("biz.comm_text_state",)])
            if sql == ct.STATE_SQL:
                return _Cursor([("emails", dt.datetime(2025, 1, 1, tzinfo=dt.timezone.utc), 5,
                                 None, 0, 0, None)])
            if "max(field_id)" in sql:
                return _Cursor([(9,)])
            if "fd2.field_id > %(mark)s" in sql:
                self.tail_runs += 1
                if self.tail_runs <= self.cancel_tail:
                    raise conflict()
                return _Cursor(self.rows)
            return _Cursor([])

    def run_compute(self, n, cancel_tail):
        from operating.pg import comm_text as ct
        at = dt.datetime(2026, 12, 16, tzinfo=dt.timezone.utc)
        rows = [(f"graph-mail://m{i}", at, i, 0, True, f"'w{i}'") for i in range(n)]
        pg = self.Pg(rows, cancel_tail)
        with tempfile.TemporaryDirectory() as tmp, _no_sleep(), \
                mock.patch("psycopg.connect", return_value=pg):
            out = Path(tmp) / "rows.jsonl.gz"
            got = ct.compute("postgresql:///plx", str(out), log=lambda *a, **k: None)
            with gzip.open(out, "rt", encoding="utf-8") as fh:
                lines = [json.loads(x) for x in fh]
        return got, lines, pg

    def test_every_row_once_at_1_10_60_with_the_statement_cancelled(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                got, lines, pg = self.run_compute(n, cancel_tail=2)
                self.assertEqual(got, {"emails": {"computed": n}})
                self.assertEqual(pg.tail_runs, 3)
                self.assertTrue(lines[0]["header"])
                self.assertEqual([r[0] for r in lines[1:]],
                                 [f"graph-mail://m{i}" for i in range(n)])

    def test_still_cancelled_the_pass_fails_and_says_so(self):
        with self.assertLogs("operating.standby_route", "ERROR"), self.assertRaises(Conflict):
            self.run_compute(3, cancel_tail=sr.CONFLICT_TRIES)


class NewSessionReaderTests(unittest.TestCase):
    """A read whose connection is opened inside the repeated read (source_rows' people rule,
    proactive's links and store rows, plan_batch's targets): a session the replay ended is
    replaced by the next try."""

    def test_the_people_rule_is_read_again_on_a_new_session(self):
        from operating import source_rows
        opened = []

        def connect(where, attach_keys=True):
            conn = mock.Mock()
            n = len(opened)
            opened.append(conn)

            def execute(sql, *a):
                if sql.startswith("SET"):
                    return _Cursor([])
                if n == 0:
                    raise conflict()
                return _Cursor([("api://portal/po/1@v3",), ("bc://po/2@v1",)])
            conn.execute.side_effect = execute
            return conn
        with _no_sleep(), mock.patch.object(sr, "route", return_value=("standby", None)), \
                mock.patch("operating.pg.pool.connect", side_effect=connect):
            got = source_rows.excluded_handles("primary")
        self.assertEqual(got, frozenset({"api://portal/po/1", "bc://po/2"}))
        self.assertEqual(len(opened), 2)
        for conn in opened:
            conn.close.assert_called_once()


class PsqlReaderTests(unittest.TestCase):
    """A psql reader (the plaintext meter's coverage counts on a Spark, no psycopg there)."""

    def test_psql_cancel_is_run_again_another_error_raised_at_once(self):
        from operating.crypto import coverage
        cancel = subprocess.CompletedProcess([], 1, "", "ERROR:  canceling statement due to "
                                             "conflict with recovery\nDETAIL:  User query might "
                                             "have needed to see row versions that must be removed.")
        ok = subprocess.CompletedProcess([], 0, "a\x1fb\n", "")
        with _no_sleep(), mock.patch.object(coverage.subprocess, "run",
                                            side_effect=[cancel, ok]) as run:
            self.assertEqual(coverage.Db("postgresql:///plx").rows("SELECT 1"), [["a", "b"]])
        self.assertEqual(run.call_count, 2)
        missing = subprocess.CompletedProcess([], 1, "", 'ERROR:  relation "x" does not exist')
        with _no_sleep(), mock.patch.object(coverage.subprocess, "run",
                                            side_effect=[missing, ok]) as run, \
                self.assertRaisesRegex(coverage.CoverageError, "does not exist"):
            coverage.Db("postgresql:///plx").rows("SELECT 1")
        self.assertEqual(run.call_count, 1)


class TransactionReaderTests(unittest.TestCase):
    """A read in a transaction of its own (the question bank's truth reads): rolled back and
    read again; a session the replay ended is opened again; still cancelled, the item is
    unanswerable (TruthError), never an empty truth."""

    def fake(self, outcomes):
        made = []

        def connect():
            conn = mock.MagicMock(closed=False)
            made.append(conn)
            cur = conn.cursor.return_value.__enter__.return_value
            cur.description = [types.SimpleNamespace(name="n")]

            def execute(sql, params):
                got = outcomes.pop(0) if len(outcomes) > 1 else outcomes[0]
                if got == "ended":
                    conn.rollback.side_effect = RuntimeError("connection is closed")

                    def closed():
                        conn.closed = True
                    conn.close.side_effect = closed
                    raise Conflict("terminating connection due to conflict with recovery")
                if isinstance(got, BaseException):
                    raise got
                cur.fetchall.return_value = got
            cur.execute.side_effect = execute
            return conn
        return made, connect

    def test_cancelled_and_ended_reads_are_read_again(self):
        from evals.qbank import db
        made, connect = self.fake([conflict(), "ended", [(7,)]])
        with _no_sleep(), mock.patch.object(db, "connect", side_effect=connect), \
                mock.patch.object(db, "_idle", db.queue.LifoQueue()):
            self.assertEqual(db.query("SELECT 7 AS n"), [{"n": 7}])
        self.assertEqual(len(made), 2)     # the first session ended by the replay, replaced

    def test_still_cancelled_the_item_is_unanswerable(self):
        from evals.qbank import db
        _made, connect = self.fake([conflict()])
        with _no_sleep(), mock.patch.object(db, "connect", side_effect=connect), \
                mock.patch.object(db, "_idle", db.queue.LifoQueue()), \
                self.assertLogs("operating.standby_route", "ERROR"), \
                self.assertRaisesRegex(db.TruthError, "conflict with recovery"):
            db.query("SELECT 7 AS n")


# ------------------------------------------------------------------ ratchet: every reader named
# How each standby reader survives the replay. A job a Spark runs (spark_run reads the Spark's
# hot standby only) or a box module that routes to a standby, not named here, fails this test:
# name it with its way, and give it one (a way below, through the shared helpers).
#   compat:  reads only through PgCompatConnection (its execute survives); no raw psycopg here
#   survive: its own reads go through standby_route.survive / keyed_pages / key_ranges
#   loop:    a resident loop: a failed cycle is said and run again (its record reads: compat)
#   pass:    the whole pass runs again on a replay cancel (search_follow.sh, exit 75)
#   box:     runs on the box against the primary (an apply, an alarm, a pull)
#   fallback: a live API read: a standby failure is read on the primary at once (mark_failed)
#   manual:  a hand-run check; a cancel fails it loudly
SPARK_JOBS = {
    "operating.answer_bank_store": "compat",
    "operating.assist_nightly": "compat",
    "operating.doc_style_mine": "compat",
    "operating.autopilot_roster": "compat",
    "operating.system_activity": "compat",
    "operating.vendor_watch": "compat",
    "operating.source_precedence": "compat",
    "operating.pg.comm_text": "survive",
    "operating.document_readings": "survive",
    "operating.crypto.plaintext_meter": "survive",     # its reads: operating.crypto.coverage
    "evals.qbank.bank": "survive",                     # its reads: evals.qbank.db
    "operating.proactive_incremental": "survive",
    "operator_api.plan_batch": "survive",
    "operator_api.plan_resident": "loop",
    "operator_api.history_resident": "loop",
    "operating.embed": "pass",
    "operating.ops_alarms_timers": "box",
    "operating.model_account": "box",
    "operating.pg.plan_sections": "box",
    "operating.pg.record_history": "box",
    "scripts/spark_pilot_verify.py": "manual",
}
# where a "survive" job's reads live, when not in its own module
READS_IN = {"operating.crypto.plaintext_meter": "operating/crypto/coverage.py",
            "evals.qbank.bank": "evals/qbank/db.py"}
BOX_READERS = {
    "operating/numbers_check.py": "survive",
    "operating/pg/link_judge.py": "survive",
    "operating/source_rows.py": "survive",
    "operator_api/org_document.py": "survive",
    "operator_api/people_map.py": "survive",
    "operating/standby_route.py": "survive",
    # plx.sql: scoped_read turns a replay cancel into Busy and SqlTool._scoped asks again
    "operating/ontology_tools_sql.py": "busy",
    "operating/page_reads.py": "fallback",
    "operator_api/backend_screens.py": "fallback",
    "operator_api/backend_warm.py": "fallback",
    "operator_api/file_finder.py": "fallback",
    "operator_api/served.py": "fallback",
    "operator_api/standby_reads.py": "fallback",
    "evals/watch/nightly.py": "survive",
    # the quality watch's records part: run under survive by evals/watch/nightly.py
    "operating/record_quality.py": "via evals/watch/nightly.py",
    "evals/genie_source_truth.py": "manual",
    "evals/watch/surface_truth.py": "manual",
}
HELPERS = re.compile(r"\b(survive|keyed_pages|key_ranges)\(")
ROUTES = re.compile(r"standby_route\.route\(|ask_standby_dsn\(|\bstandby_dsn\(|read_dsn\(|"
                    r"PLX_NUMBERS_DSN|_standby_target\(|/run/plx-standby")


def _spark_modules() -> dict[str, set[str]]:
    """Every module (``-m x``) or script a Spark job's runner names -> the runners."""
    out: dict[str, set[str]] = {}
    for f in sorted((ROOT / "deploy" / "spark").glob("*.sh")):
        text = f.read_text(encoding="utf-8")
        if f.name == "spark_run.sh" or not re.search(
                r'(\$\{?spark_run\}?|/spark_run\.sh)"?\s', text):
            continue
        for m in re.findall(r"-m\s+([A-Za-z_][\w.]*)", text) + re.findall(
                r"python3\s+((?:scripts|tools|deploy)/[\w/]+\.py)", text):
            out.setdefault(m, set()).add(f.name)
    return out


def _source(module: str) -> str:
    rel = module if module.endswith(".py") else module.replace(".", "/")
    for path in (ROOT / rel, ROOT / f"{rel}.py", ROOT / rel / "__init__.py"):
        if path.is_file():
            return path.read_text(encoding="utf-8")
    raise AssertionError(f"{module}: no source found")


class EveryStandbyReaderIsNamedTests(unittest.TestCase):
    def test_every_spark_job_names_how_it_survives_the_replay(self):
        found = _spark_modules()
        self.assertTrue(found, "no Spark job found: the scan is broken")
        unnamed = {m: sorted(r) for m, r in found.items() if m not in SPARK_JOBS}
        self.assertEqual(unnamed, {}, "a Spark job reads the standby with no way named to survive "
                         "its replay: add it to SPARK_JOBS and read through standby_route.survive "
                         "/ keyed_pages or PgCompatConnection")
        for module, way in SPARK_JOBS.items():
            with self.subTest(module=module, way=way):
                source = _source(READS_IN.get(module, module))
                if way == "survive":
                    self.assertRegex(source, HELPERS)
                elif way == "compat":
                    self.assertNotIn("psycopg.connect", source)
                elif way == "pass":
                    self.assertIn("STANDBY_CONFLICT_EXIT", _source("operating/embed/follow.py"))

    def test_every_box_module_routing_to_a_standby_names_how_it_survives(self):
        routed = set()
        # product code (tools/ holds hand-run checks: a cancel fails them loudly)
        paths = [p for top in ("operating", "operator_api", "evals", "integrations", "ontology",
                               "scripts", "deploy") for p in (ROOT / top).rglob("*.py")]
        for path in paths:
            rel = path.relative_to(ROOT).as_posix()
            if "/tests/" in rel or path.name.startswith("test_"):
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if ROUTES.search(text):
                routed.add(rel)
        self.assertIn("operating/source_rows.py", routed, "the scan is broken")
        self.assertEqual(sorted(routed - set(BOX_READERS)), [],
                         "a module routes reads to a standby with no way named to survive its "
                         "replay: add it to BOX_READERS and read through standby_route.survive")
        for rel, way in BOX_READERS.items():
            with self.subTest(module=rel, way=way):
                text = (ROOT / rel).read_text(encoding="utf-8")
                if way == "survive":
                    self.assertRegex(text, HELPERS)
                elif way == "fallback":
                    self.assertRegex(text, r"mark_failed|_mark_standby_failed|standby_reads")
                elif way == "busy":
                    self.assertIn('raise Busy("the standby was applying', text)
                elif way.startswith("via "):
                    runner = way.split(" ", 1)[1]
                    self.assertRegex((ROOT / runner).read_text(encoding="utf-8"), HELPERS)
                elif way == "manual":   # no unit runs it
                    stem = Path(rel).with_suffix("").as_posix()
                    for unit in (ROOT / "deploy").rglob("*"):
                        if unit.is_file() and unit.suffix in (".service", ".sh", ".timer") \
                                and "rishi" not in unit.name:
                            text = unit.read_text(encoding="utf-8", errors="replace")
                            self.assertNotIn(stem, text.replace(".", "/"), unit.name)
                else:
                    self.assertIn(way, ("fallback", "busy", "survive"))


if __name__ == "__main__":
    unittest.main()
