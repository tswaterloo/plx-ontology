"""Nothing stops, goes partial or never runs without an alarm (12-15): output freshness
(``output_late:<producer>``), timers that are not scheduled, long unknowns, and status files
the host watch can read. Plus the ratchet: every migration-created table and every state store
has a row in deploy/ops/expected-outputs.json."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest
from unittest import mock

from operating import ops_alarms, ops_alarms_outputs as outputs, ops_alarms_timers as timers
from operating import ops_alarms_unknown as unknown

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2030, 1, 10, 12, 0, tzinfo=timezone.utc)


def iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


# ---- the ratchet -------------------------------------------------------------------------

_CREATE = re.compile(r"create\s+(?:unlogged\s+)?table\s+(?:if\s+not\s+exists\s+)?"
                     r"([a-z_]\w*\.)?(\"?[a-z_]\w*\"?)(\s+partition\s+of)?", re.I)
_DROP = re.compile(r"drop\s+table\s+(?:if\s+exists\s+)?([\w.,\s]+?)(?:cascade|;)", re.I)


def migration_tables() -> set[str]:
    """Tables the migrations create and do not drop (partitions belong to their parent)."""
    created, dropped = _migration_ddl()
    return created - dropped


def migration_created() -> set[str]:
    """Every table some migration creates, dropped later or not."""
    return _migration_ddl()[0]


def _migration_ddl() -> tuple[set[str], set[str]]:
    created, dropped = set(), set()
    files = sorted((ROOT / "operating" / "pg" / "migrations").glob("*.sql")) + sorted(
        (ROOT / "operating" / "jobq" / "migrations").glob("*.sql"))
    for f in files:
        text = re.sub(r"--[^\n]*", "", f.read_text(encoding="utf-8"))
        for m in _CREATE.finditer(text):
            if not m.group(3):
                created.add(f"{(m.group(1) or 'public.').rstrip('.').lower()}."
                            f"{m.group(2).strip(chr(34)).lower()}")
        for m in _DROP.finditer(text):
            for name in m.group(1).split(","):
                name = name.strip().lower()
                if name:
                    dropped.add(name if "." in name else "public." + name)
    return created, dropped


def state_stores() -> set[str]:
    """The state stores, as the backup defines them (one definition)."""
    from deploy.backup import plx_backup as b
    return set(b.STATE_FILES) | set(b.OPTIONAL_STATE_FILES) | set(b.MADE_STORES)


class RatchetTest(unittest.TestCase):
    def test_every_table_and_state_store_has_a_row(self) -> None:
        table = outputs.load_table({})
        pg = {r["target"] for r in table["outputs"] if r["kind"] == "pg"}
        stores = {r["target"].rsplit(":", 1)[0] if r["kind"] == "sqlite" else r["target"]
                  for r in table["outputs"] if r["kind"] != "pg"}
        tables = migration_tables()
        self.assertGreater(len(tables), 100)   # the parse found the migrations
        self.assertEqual(sorted(tables - pg), [],
                         "add a row (watched, or watch false with why) to "
                         "deploy/ops/expected-outputs.json")
        self.assertEqual(sorted(state_stores() - stores), [],
                         "add a row for each state store to deploy/ops/expected-outputs.json")

    def test_no_row_names_a_table_a_migration_dropped(self) -> None:
        # 12-18: five rows (item_acl_state, item_audiences, write_journal, matter_places,
        # person_profiles) outlived the migrations that dropped their tables (0145, 0146);
        # a row for a table that cannot exist reads as a watched output that is not there
        pg = {r["target"] for r in outputs.load_table({})["outputs"]
              if r["kind"] == "pg" and r.get("database", "plx") == "plx"}
        self.assertEqual(sorted(pg & (migration_created() - migration_tables())), [],
                         "remove the row of each dropped table from "
                         "deploy/ops/expected-outputs.json")

    def test_the_audit_producers_are_watched(self) -> None:
        watched = {r["producer"] for r in outputs.load_table({})["outputs"]
                   if r.get("watch") is not False}
        # 12-16: memory_facts and own_issued_judged named producers that had stopped on purpose
        # (facts from answer values, 11-17; the own-issued hide list, retired 12-09): the
        # producers now writing those outputs stay watched in their place (the Ask memory's
        # distill; the document readings that replaced the hide list), never dropped
        for producer in ("memory_distill", "memory_answer_records", "alerts_opened",
                         "alert_judge_judged_nothing", "alert_judge_cursor", "meeting_transcripts",
                         "record_history", "record_comms", "source_checked_relations",
                         "embedding_gate", "landed_actuals", "bc_unit_reads", "people_map",
                         "document_readings", "jobq_events", "employee_policy", "link_judge",
                         "portal_absence_rotation"):
            self.assertIn(producer, watched)


# ---- the table fails closed --------------------------------------------------------------

def write_table(folder: Path, rows: list) -> dict:
    path = folder / "outputs.json"
    path.write_text(json.dumps({"schema": outputs.TABLE_SCHEMA, "outputs": rows}))
    return {outputs.TABLE_ENV: str(path)}


class TableTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_an_unknown_or_unsafe_row_is_refused_and_alarms(self) -> None:
        good = {"producer": "p", "kind": "file", "target": "x", "late_h": 1, "why": "w"}
        for bad, words in (({**good, "late": 2}, "unknown fields late"),
                           ({**good, "kind": "s3"}, "kind must be"),
                           ({**good, "why": ""}, "no why"),
                           ({**good, "late_h": 0}, "late_h"),
                           ({**good, "kind": "pg", "target": "biz.t; drop", "time_col": "at"},
                            "schema.table"),
                           ({**good, "kind": "pg", "target": "biz.t", "time_col": "at",
                             "where": "1=1; DELETE FROM biz.t"}, "one SQL expression"),
                           ({**good, "kind": "pg", "target": "biz.t"}, "exactly one of"),
                           ({**good, "held": {"why": "x"}}, "held needs"),
                           ({"kind": "pg", "target": "biz.t", "watch": False}, "no why")):
            env = write_table(self.dir, [bad])
            with self.assertRaisesRegex(ValueError, words):
                outputs.load_table(env)
            found = outputs.checks(self.dir, NOW, None, {}, env)
            self.assertEqual([(c["name"], c["state"]) for c in found],
                             [("output_table", "breach")])
        env = write_table(self.dir, [good, dict(good)])
        with self.assertRaisesRegex(ValueError, "named twice"):
            outputs.load_table(env)


# ---- readings over real SQL ----------------------------------------------------------------

class Stores:
    """A "Postgres" of attached SQLite schemas: the rows' SQL runs on a real engine."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute(f"ATTACH '{folder / 'biz.db'}' AS biz")
        self.conn.execute("CREATE TABLE biz.log (kind TEXT, at TEXT, grp TEXT, stale TEXT)")
        self.conn.execute("CREATE TABLE biz.cursor (consumer TEXT, position INT, head INT)")
        self.opened = 0

    def connect(self, key, row):
        self.opened += 1
        return outputs.Db(_Shared(self.conn), "?")


class _Shared:
    def __init__(self, conn):
        self.conn = conn

    def execute(self, sql, params=()):
        return self.conn.execute(sql, params)

    def close(self):
        pass


class ReadingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = Stores(self.dir)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def add(self, kind, at, grp="g", stale=None):
        self.db.conn.execute("INSERT INTO biz.log VALUES (?, ?, ?, ?)",
                             (kind, iso(at), grp, None if stale is None else iso(stale)))

    def run_rows(self, rows, held=None, now=NOW, **kw):
        env = write_table(self.dir, rows)
        found = outputs.checks(self.dir, now, "dbname=x", held if held is not None else {},
                               env, connect=self.db.connect, **kw)
        return {c["name"]: c for c in found if c["name"] != "output_table"}

    def test_newest_row_late_fresh_and_never(self) -> None:
        row = {"producer": "facts", "kind": "pg", "target": "biz.log", "time_col": "at",
               "where": "kind = 'fact'", "late_h": 72, "why": "w"}
        c = self.run_rows([row])["output_late:facts"]
        self.assertEqual((c["state"], c["level"]), ("breach", "high"))
        self.assertIn("no row ever", c["detail"])
        self.add("fact", NOW - timedelta(hours=80))
        self.assertEqual(self.run_rows([row])["output_late:facts"]["state"], "breach")
        self.add("fact", NOW - timedelta(hours=1))
        c = self.run_rows([row])["output_late:facts"]
        self.assertEqual((c["state"], c["value"]), ("ok", 1.0))

    def test_upstream_quiet_is_said_not_alarmed_and_busy_upstream_alarms(self) -> None:
        row = {"producer": "facts", "kind": "pg", "target": "biz.log", "time_col": "at",
               "where": "kind = 'fact'", "late_h": 24, "why": "w",
               "upstream": {"target": "biz.log", "time_col": "at",
                            "where": "kind = 'answer'", "min_rows": 3}}
        self.add("fact", NOW - timedelta(days=20))
        for i in range(2):
            self.add("answer", NOW - timedelta(hours=i + 1))
        c = self.run_rows([row])["output_late:facts"]
        self.assertEqual(c["state"], "ok")
        self.assertIn("quiet, not late", c["detail"])
        self.add("answer", NOW - timedelta(hours=5))
        self.assertEqual(self.run_rows([row])["output_late:facts"]["state"], "breach")

    def test_min_rows_in_the_window(self) -> None:
        row = {"producer": "p", "kind": "pg", "target": "biz.log", "time_col": "at",
               "late_h": 24, "min_rows": 3, "why": "w"}
        self.add("x", NOW - timedelta(hours=1))
        self.add("x", NOW - timedelta(hours=2))
        c = self.run_rows([row])["output_late:p"]
        self.assertEqual(c["state"], "breach")
        self.assertIn("2 rows within 24.0 h, under 3", c["detail"])
        self.add("x", NOW - timedelta(hours=3))
        self.assertEqual(self.run_rows([row])["output_late:p"]["state"], "ok")

    def test_each_late_group_is_named_at_one_ten_and_sixty(self) -> None:
        row = {"producer": "units", "kind": "pg", "target": "biz.log", "group_by": "grp",
               "time_col": "at", "where": "kind = 'ok'", "late_h": 6, "why": "w"}
        for n in (1, 10, 60):
            self.db.conn.execute("DELETE FROM biz.log")
            for i in range(n):   # every third group's last good read is old; one never had one
                good = NOW - timedelta(hours=10 if i % 3 == 0 else 1)
                self.add("ok", good, grp=f"u{i:02d}")
                self.add("failed", NOW, grp=f"u{i:02d}")
            self.add("failed", NOW, grp="never")
            late = sorted([f"u{i:02d}" for i in range(n) if i % 3 == 0] + ["never"])
            c = self.run_rows([row])["output_late:units"]
            self.assertEqual((c["state"], c["value"]), ("breach", float(len(late))))
            for g in late:
                self.assertIn(g + " (", c["detail"])
            self.assertIn(f"{len(late)} of {n + 1} grp values", c["detail"])
            self.assertNotIn("u01 (", c["detail"])

    def test_group_where_leaves_out_groups_made_only_of_unjudged_rows(self) -> None:
        # source_checked: a binding whose capture states nothing is not judged, while one
        # whose every check is old (or that never had one among judged rows) still is
        row = {"producer": "checks", "kind": "pg", "target": "biz.log", "group_by": "grp",
               "group_where": "kind <> 'unstated'", "time_col": "at",
               "where": "kind <> 'unstated'", "late_h": 6, "why": "w"}
        self.add("unstated", NOW, grp="silent")
        self.add("checked", NOW - timedelta(hours=1), grp="fresh")
        self.add("checked", NOW - timedelta(hours=10), grp="old")
        self.add("unstated", NOW, grp="old")
        c = self.run_rows([row])["output_late:checks"]
        self.assertEqual((c["state"], c["value"]), ("breach", 1.0))
        self.assertIn("old (", c["detail"])
        self.assertNotIn("silent", c["detail"])
        self.assertIn("1 of 2 grp values", c["detail"])
        with self.assertRaisesRegex(ValueError, "group_where goes with group_by"):
            outputs.load_table(write_table(
                self.dir, [{k: v for k, v in row.items() if k != "group_by"}]))

    def test_a_state_held_too_long_from_its_own_column_and_from_the_alarm_state(self) -> None:
        own = {"producer": "stale", "kind": "pg", "target": "biz.log", "exists": True,
               "since_col": "stale", "where": "stale IS NOT NULL", "late_h": 6, "why": "w"}
        self.assertEqual(self.run_rows([own])["output_late:stale"]["state"], "ok")
        self.add("h", NOW - timedelta(days=21), stale=NOW - timedelta(days=21))
        c = self.run_rows([own])["output_late:stale"]
        self.assertEqual(c["state"], "breach")   # opens at once: the rows say since when
        held_row = dict(own, producer="flag")
        held_row.pop("since_col")
        held: dict = {}
        self.assertEqual(self.run_rows([held_row], held)["output_late:flag"]["state"], "ok")
        later = self.run_rows([held_row], held, now=NOW + timedelta(hours=7))
        self.assertEqual(later["output_late:flag"]["state"], "breach")
        self.db.conn.execute("DELETE FROM biz.log")
        self.run_rows([held_row], held, now=NOW + timedelta(hours=8))
        self.assertNotIn("bad_since", held["outputs"]["flag"])

    def test_a_cursor_that_stops_behind_its_feed(self) -> None:
        self.db.conn.execute("INSERT INTO biz.cursor VALUES ('judge', 10, 20)")
        row = {"producer": "cursor", "kind": "pg", "target": "biz.cursor",
               "where": "consumer = 'judge'", "value": "position", "pending": "position < head",
               "late_h": 6, "why": "w"}
        held: dict = {}
        self.assertEqual(self.run_rows([row], held)["output_late:cursor"]["state"], "ok")
        c = self.run_rows([row], held, now=NOW + timedelta(hours=7))["output_late:cursor"]
        self.assertEqual(c["state"], "breach")
        self.assertIn("still at 10", c["detail"])
        self.db.conn.execute("UPDATE biz.cursor SET position = 15")
        self.assertEqual(self.run_rows([row], held, now=NOW + timedelta(hours=8))
                         ["output_late:cursor"]["state"], "ok")
        self.db.conn.execute("UPDATE biz.cursor SET position = 20")   # caught up: nothing due
        self.assertEqual(self.run_rows([row], held, now=NOW + timedelta(hours=30))
                         ["output_late:cursor"]["state"], "ok")
        self.db.conn.execute("DELETE FROM biz.cursor")
        self.assertEqual(self.run_rows([row], held)["output_late:cursor"]["state"], "unknown")

    def test_a_hold_quiets_until_its_date_then_alarms(self) -> None:
        row = {"producer": "p", "kind": "pg", "target": "biz.log", "time_col": "at",
               "late_h": 1, "why": "w", "held": {"why": "retired on purpose", "until": "2030-01-12"}}
        c = self.run_rows([row])["output_late:p"]
        self.assertEqual(c["state"], "ok")
        self.assertIn("held until 2030-01-12: retired on purpose", c["detail"])
        c = self.run_rows([row], now=NOW + timedelta(days=3))["output_late:p"]
        self.assertEqual(c["state"], "breach")
        self.assertIn("its hold ended", c["detail"])

    def test_unreadable_stores_and_the_budget_are_unknown_and_said(self) -> None:
        rows = [{"producer": "lite", "kind": "sqlite", "target": "nowhere/x.sqlite:runs",
                 "time_col": "at", "late_h": 1, "why": "w"},
                {"producer": "bad_col", "kind": "pg", "target": "biz.log",
                 "time_col": "no_such", "late_h": 1, "why": "w"}]
        found = outputs.checks(self.dir, NOW, None, {}, write_table(self.dir, rows[:1]))
        self.assertEqual(found[1]["state"], "unknown")
        self.assertIn("could not be read: FileNotFoundError", found[1]["detail"])
        found = self.run_rows(rows)
        self.assertEqual(found["output_late:bad_col"]["state"], "unknown")
        ticks = iter([0.0, 0.0, 500.0, 500.0, 500.0])
        found = self.run_rows(rows, clock=lambda: next(ticks), budget_s=90)
        self.assertIn("budget ran out", found["output_late:bad_col"]["detail"])
        self.assertEqual(found["output_late:bad_col"]["state"], "unknown")

    def test_no_dsn_is_unknown_never_ok(self) -> None:
        row = {"producer": "p", "kind": "pg", "target": "biz.log", "time_col": "at",
               "late_h": 1, "why": "w"}
        found = outputs.checks(self.dir, NOW, None, {}, write_table(self.dir, [row]))
        self.assertEqual(found[1]["state"], "unknown")
        self.assertIn("ConnectionError", found[1]["detail"])

    def test_sqlite_store_read_only_with_text_times(self) -> None:
        path = self.dir / "cap" / "capture.sqlite"
        path.parent.mkdir()
        with sqlite3.connect(path) as conn:
            conn.execute("CREATE TABLE versions (kind TEXT, recorded_at TEXT)")
            conn.execute("INSERT INTO versions VALUES ('calendar_event', ?)",
                         (NOW.isoformat().replace("+00:00", "Z"),))
        before = path.stat().st_mtime_ns
        row = {"producer": "transcripts", "kind": "sqlite", "target": "cap/capture.sqlite:versions",
               "time_col": "recorded_at", "where": "kind = 'meeting_transcript'",
               "late_h": 168, "why": "w"}
        c = outputs.checks(self.dir, NOW, None, {}, write_table(self.dir, [row]))[1]
        self.assertEqual(c["state"], "breach")
        self.assertIn("no row ever", c["detail"])
        self.assertEqual(path.stat().st_mtime_ns, before)

    def test_json_fields_time_expectation_and_event_files(self) -> None:
        gate = self.dir / "search" / "embedded_gate.json"
        gate.parent.mkdir()
        gate.write_text(json.dumps({"at": NOW.timestamp() - 600, "gate": {"status": "fail"}}))
        policy = self.dir / "policy.json"
        rows = [{"producer": "gate", "kind": "json_field", "target": "search/embedded_gate.json",
                 "time_field": "at", "expect": {"gate.status": "pass"}, "late_h": 3, "why": "w"},
                {"producer": "policy", "kind": "json_field", "target": str(policy),
                 "expect": {"state": "in_force"}, "since_field": "since", "missing_ok": True,
                 "late_h": 1, "why": "w"},
                {"producer": "built", "kind": "json_field", "target": "built.json",
                 "time_field": "built_at", "late_h": 48, "why": "w"}]
        (self.dir / "built.json").write_text(json.dumps({"built_at": "2029-10-27T12:04:47+00:00"}))
        held: dict = {}
        found = {c["name"]: c for c in outputs.checks(self.dir, NOW, None, held,
                                                      write_table(self.dir, rows))}
        self.assertEqual(found["output_late:gate"]["state"], "ok")   # failing 0 h so far
        self.assertIn("gate.status is 'fail', expected 'pass'", found["output_late:gate"]["detail"])
        self.assertEqual(found["output_late:policy"]["state"], "ok")
        self.assertIn("not written", found["output_late:policy"]["detail"])
        self.assertEqual(found["output_late:built"]["state"], "breach")
        later = {c["name"]: c for c in outputs.checks(
            self.dir, NOW + timedelta(hours=4), None, held, write_table(self.dir, rows))}
        self.assertEqual(later["output_late:gate"]["state"], "breach")   # fresh, failing 4 h
        policy.write_text(json.dumps({"state": "kept_last_good", "since": "2030-01-01T00:00:00Z"}))
        found = {c["name"]: c for c in outputs.checks(self.dir, NOW, None, {},
                                                      write_table(self.dir, rows))}
        self.assertEqual(found["output_late:policy"]["state"], "breach")

    def test_the_embedding_gate_row_judges_the_file_its_producer_writes(self) -> None:
        """12-16: the row read ``at`` and ``gate.status``, fields the producer never wrote, so it
        said "could not be read: KeyError" for hours. The live row over a file written by
        ``write_gate_state``: late after 3 h failing, the shortfall's ETA in the line, clear on
        a pass."""
        from operating.embed import follow
        row = next(r for r in outputs.load_table()["outputs"]
                   if r.get("producer") == "embedding_gate")
        counts = [("mail", 1000, 900), ("teams", 100, 100)]
        start = NOW - timedelta(hours=2)
        follow.write_gate_state(self.dir, follow.gate_from_counts(counts), basis="t",
                                now=lambda: start.timestamp())
        follow.write_gate_state(self.dir, follow.gate_from_counts([("mail", 1000, 920),
                                                                   ("teams", 100, 100)]),
                                basis="t", now=lambda: NOW.timestamp())
        held: dict = {}
        first = outputs.checks(self.dir, NOW, None, held, write_table(self.dir, [row]))[1]
        self.assertEqual(first["state"], "ok", first["detail"])          # failing 0 h so far
        self.assertIn("status is 'fail', expected 'pass'", first["detail"])
        self.assertIn("mail 30 short, falling 10/h: about 3.0 h", first["detail"])
        later = outputs.checks(self.dir, NOW + timedelta(hours=3, minutes=1), None, held,
                               write_table(self.dir, [row]))[1]
        self.assertEqual(later["state"], "breach", later["detail"])   # stale and failing
        follow.write_gate_state(self.dir, follow.gate_from_counts([("mail", 1000, 960),
                                                                   ("teams", 100, 100)]),
                                basis="t", now=lambda: (NOW + timedelta(hours=3)).timestamp())
        passed = outputs.checks(self.dir, NOW + timedelta(hours=3, minutes=1), None, held,
                                write_table(self.dir, [row]))[1]
        self.assertEqual(passed["state"], "ok", passed["detail"])
        self.assertIn("as expected", passed["detail"])

    def test_a_say_field_needs_expect_and_an_absent_one_is_said(self) -> None:
        (self.dir / "x.json").write_text(json.dumps({"status": "fail"}))
        bad = {"producer": "x", "kind": "json_field", "target": "x.json", "time_field": "t",
               "say_field": "eta.line", "late_h": 1, "why": "w"}
        found = outputs.checks(self.dir, NOW, None, {}, write_table(self.dir, [bad]))
        self.assertTrue(any(c["name"] == "output_table" and c["state"] == "breach"
                            for c in found), found)
        good = {"producer": "x", "kind": "json_field", "target": "x.json",
                "expect": {"status": "pass"}, "say_field": "eta.line", "late_h": 1, "why": "w"}
        c = outputs.checks(self.dir, NOW, None, {}, write_table(self.dir, [good]))[1]
        self.assertIn("eta.line not written", c["detail"])



# ---- timers that are not scheduled ---------------------------------------------------------

def unit_text(**props) -> str:
    return "\n".join(f"{k}={v}" for k, v in props.items()) + "\n\n"


class TimerScheduleTest(unittest.TestCase):
    def table(self, rows: dict, star: dict | None = None) -> dict:
        return {"schema": timers.TABLE_SCHEMA, "timers": {"box": {"system": rows},
                                                         "*": {"system": star or {}}}}

    def test_missing_inactive_disabled_and_held_timers(self) -> None:
        rows = {"plx-a.timer": {"late_h": 1, "why": "every 5 min"},
                "plx-b.timer": {"late_h": 1, "why": "x"},
                "plx-c.timer": {"late_h": 1, "why": "x"},
                "plx-d.timer": {"late_h": 1, "why": "x"},
                "plx-e.timer": {"late_h": 1, "why": "x",
                                "held": {"why": "off for the migration", "until": "2030-01-11"}},
                "plx-f.timer": {"watch": False, "why": "retired"}}
        star = {"plx-any.timer": {"late_h": 1, "why": "wherever it exists"}}
        text = ("@scope system\n"
                + unit_text(Id="plx-b.timer", LoadState="loaded", ActiveState="inactive",
                            UnitFileState="disabled")
                + unit_text(Id="plx-c.timer", LoadState="loaded", ActiveState="active",
                            UnitFileState="disabled", Unit="plx-c.service")
                + unit_text(Id="plx-d.timer", LoadState="loaded", ActiveState="active",
                            UnitFileState="enabled", Unit="plx-d.service")
                + "@scope user\n\n@end\n")
        found = {c["name"]: c for c in timers.box_checks(lambda: text, self.table(rows, star),
                                                         {}, NOW)}
        state = {k.split(":")[-1]: c["state"] for k, c in found.items()
                 if k.startswith("timer_not_scheduled:")}
        self.assertEqual(state, {"plx-a.timer": "breach", "plx-b.timer": "breach",
                                 "plx-c.timer": "breach", "plx-d.timer": "ok",
                                 "plx-e.timer": "ok"})
        self.assertIn("not installed", found["timer_not_scheduled:box:system:plx-a.timer"]["detail"])
        self.assertIn("not after the next reboot",
                      found["timer_not_scheduled:box:system:plx-c.timer"]["detail"])
        self.assertIn("held until 2030-01-11",
                      found["timer_not_scheduled:box:system:plx-e.timer"]["detail"])
        later = {c["name"]: c for c in timers.box_checks(
            lambda: text, self.table(rows, star), {}, NOW + timedelta(days=2))}
        self.assertEqual(later["timer_not_scheduled:box:system:plx-e.timer"]["state"], "breach")
        self.assertTrue(timers.covered("timer_not_scheduled:box:system:plx-a.timer", found))
        unread = {c["name"]: c for c in timers.box_checks(
            lambda: "cut off", self.table(rows), {}, NOW)}
        self.assertFalse(timers.covered("timer_not_scheduled:box:system:plx-a.timer", unread))
        with self.assertRaisesRegex(ValueError, "held needs"):
            tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
            self.addCleanup(os.unlink, tmp.name)
            json.dump(self.table({"plx-x.timer": {"late_h": 1, "why": "x",
                                                  "held": {"why": "x"}}}), tmp)
            tmp.close()
            timers.load_table({timers.TABLE_ENV: tmp.name})

    def test_a_disabled_timer_no_longer_silences_its_outcome_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "intervals.json"
            path.write_text(json.dumps(self.table(
                {"plx-ask-canary.timer": {"late_h": 1, "why": "every 20 min"}})))
            env = {timers.TABLE_ENV: str(path)}
            disabled = [{"Id": "plx-ask-canary.timer", "UnitFileState": "disabled"}]
            state = Path(tmp) / "state"
            state.mkdir()
            found = {c["name"]: c for c in ops_alarms.expected_outcome_checks(
                state, NOW, env, disabled)}
            self.assertEqual(found["ask_canary"]["state"], "breach")
            self.assertIn("installed but has not run", found["ask_canary"]["detail"])
            self.assertNotIn("exclusion_leak", found)   # no row, not enabled: not expected
            path.write_text("{")                      # unreadable table: expected (closed)
            self.assertTrue(ops_alarms._timer_enabled([], "plx-exclusion-leak.timer", env))


# ---- long unknowns --------------------------------------------------------------------------

class UnknownTest(unittest.TestCase):
    def test_unknown_past_its_bound_breaches_and_judging_again_clears(self) -> None:
        held: dict = {}
        checks = [{"name": "capture_newest:transcripts", "state": "unknown",
                   "detail": "no record captured in 42 days"},
                  {"name": "capture_completeness", "state": "unknown"},
                  {"name": "disk_capacity:/data", "state": "unknown"}]
        first = {c["name"]: c for c in unknown.long_unknowns(held, checks, NOW)}
        self.assertEqual(first["capture_newest:transcripts:unknown_too_long"]["state"], "ok")
        self.assertNotIn("capture_completeness:unknown_too_long", first)   # by design
        later = {c["name"]: c for c in unknown.long_unknowns(
            held, checks, NOW + timedelta(hours=25))}
        c = later["capture_newest:transcripts:unknown_too_long"]
        self.assertEqual((c["state"], c["level"]), ("breach", "high"))
        self.assertIn("last said: no record captured in 42 days", c["detail"])
        self.assertEqual(later["disk_capacity:/data:unknown_too_long"]["state"], "ok")  # 8 days
        self.assertIn("Could not judge for too long", ops_alarms.line(c))
        judged = [dict(checks[0], state="ok")] + checks[1:]
        self.assertEqual(unknown.long_unknowns(held, judged, NOW + timedelta(hours=26))[0]["name"],
                         "disk_capacity:/data:unknown_too_long")
        self.assertNotIn("capture_newest:transcripts", held[unknown.HELD_KEY])

    def test_a_source_too_new_to_judge_waits_for_its_history_then_its_bound(self) -> None:
        # 12-17: transcripts, first captured 12-16, need two weeks of history to be judged
        # (``capture_newest``), and the 24 h long-unknown bound paged on day two. The clock
        # counts from the check's own judged_from; a check unknown for any other reason
        # (no record at all) keeps the bound from when it became unknown.
        from operating import ops_alarms_freshness as fresh
        first = fresh._hour(NOW - timedelta(days=1))
        got = {"first_hour": first, "stored": {}, "own": {str(first): 3},
               "newest_own": "2030-01-09T18:01:00Z", "newest_stored": "2030-01-09T18:01:00Z"}
        young = fresh.judge("transcripts", got, NOW)
        self.assertEqual(young["state"], "unknown")
        self.assertEqual(young["judged_from"], fresh._iso(first + fresh.MIN_WEEKS * 168))
        self.assertIn("judged from", young["detail"])
        dead = {"name": "capture_newest:teams", "state": "unknown",
                "detail": "no record captured in 42 days"}
        held: dict = {}
        unknown.long_unknowns(held, [young, dead], NOW)
        later = {c["name"]: c for c in unknown.long_unknowns(
            held, [young, dead], NOW + timedelta(hours=25))}
        self.assertEqual(later["capture_newest:transcripts:unknown_too_long"]["state"], "ok")
        self.assertIn("counted from", later["capture_newest:transcripts:unknown_too_long"]
                      ["detail"])
        self.assertEqual(later["capture_newest:teams:unknown_too_long"]["state"], "breach")
        # still unknown a day past the time it should judge from: it pages
        end = datetime.fromisoformat(young["judged_from"].replace("Z", "+00:00"))
        past = {c["name"]: c for c in unknown.long_unknowns(
            held, [young, dead], end + timedelta(hours=25))}
        c = past["capture_newest:transcripts:unknown_too_long"]
        self.assertEqual((c["state"], c["level"]), ("breach", "high"))

    def test_the_pass_keeps_unknown_since_across_runs(self) -> None:
        from operating.tests.test_ops_alarms import Fake, no_send, own_interval_table
        from operating.tests.test_ops_health import make_state
        own_interval_table(self)
        with tempfile.TemporaryDirectory() as tmp:
            root = make_state(Path(tmp), delta_built="2030-01-02T13:00:00Z",
                              capture="2030-01-02T11:58:00Z")
            fake = Fake()
            fake.units["user"] = None   # the user manager cannot answer: units:user unknown
            start = datetime(2030, 1, 2, 12, 0, tzinfo=timezone.utc)
            with no_send():
                ops_alarms.run_pass(root, now=start, environ={}, probes=fake.probes(), dsn=None)
                status = ops_alarms.run_pass(root, now=start + timedelta(hours=25), environ={},
                                             probes=fake.probes(), dsn=None)
            held = json.loads((root / "ops-alarms" / "state.json").read_text())
            self.assertIn("units:user", held[unknown.HELD_KEY])
            self.assertIn("units:user:unknown_too_long", [i["key"] for i in status["open"]])
            mode = (root / "ops-alarms" / "status.json").stat().st_mode & 0o777
            self.assertEqual(mode, 0o640)


# ---- the host watch can read what it reports on -------------------------------------------

class HostReadTest(unittest.TestCase):
    def test_status_and_keeper_files_are_group_readable_whatever_the_umask(self) -> None:
        from tests.test_ops_host_tools import keeper
        old = os.umask(0o077)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "status.json"
                (Path(tmp) / "status.json.tmp").write_text("{}")   # an old temp at 0600
                os.chmod(Path(tmp) / "status.json.tmp", 0o600)
                ops_alarms._write(path, {"a": 1}, ops_alarms.STATUS_MODE)
                self.assertEqual(path.stat().st_mode & 0o777, 0o640)
                keeper.write_json(Path(tmp) / "ingest-keeper.json", {"state": "running"})
                self.assertEqual((Path(tmp) / "ingest-keeper.json").stat().st_mode & 0o777,
                                 0o640)
        finally:
            os.umask(old)

    @unittest.skipIf(os.geteuid() == 0, "root reads every file")
    def test_an_unreadable_status_is_said_never_taken_for_a_stop(self) -> None:
        from tests.test_ops_host_tools import NOW as HNOW, HostAlarmTest, alarm
        with tempfile.TemporaryDirectory() as tmp:
            ops, state = Path(tmp) / "ops", Path(tmp) / "state"
            (state / "host").mkdir(parents=True)
            (state / "ops-alarms").mkdir()
            ops.mkdir()
            status = state / "ops-alarms" / "status.json"
            status.write_text(json.dumps({"checked_at": iso(HNOW), "open": []}))
            (ops / "ingest-keeper.json").write_text(json.dumps({"state": "running"}))
            os.chmod(status, 0)
            os.chmod(ops / "ingest-keeper.json", 0)
            probes = HostAlarmTest.probes(self)
            found = alarm.summarize(ops=ops, state=state, data=Path(tmp), probes=probes, now=HNOW)
            text = "\n".join(found["attention"])
            self.assertIn("in-app alarm status cannot be read: status.json unreadable", text)
            self.assertIn("capture keeper state cannot be read", text)
            self.assertNotIn("capture keeper has not run", text)
            self.assertNotIn("plx-ops-health) has not run", text)
            watched = alarm.host_conditions(state=state, data=Path(tmp), ops=ops,
                                            probes=probes, now=HNOW)
            self.assertIn("status file unreadable", watched["host:alarms_not_running"]["line"])
            os.chmod(status, 0o640)
            found = alarm.summarize(ops=ops, state=state, data=Path(tmp), probes=probes, now=HNOW)
            text = "\n".join(found["attention"])
            self.assertNotIn("in-app alarm", text)
            self.assertNotIn("plx-ops-health", text)


if __name__ == "__main__":
    unittest.main()
