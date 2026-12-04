"""Wave 21E unit tests: proactive_incremental (keyset pagination, SerializationFailure retry,
no feed commit on failed detector, monotonic inbox_epoch, WAL truncate), autopilot_memory
(Ask junk-fact filter + fail-closed people exclusion), assist_plan (cycle-scoped held dict +
30d recency cutoff), and teams_file_links (skipping already-checked unmatched messages across
capture WAL touches).

Evidence label: isolated-fixture (synthetic data only)."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from integrations.people_exclusion import PeopleExclusion
from operating import assist_plan as ap
from operating import autopilot_memory as apm
from operating import proactive_engine as pe
from operating import proactive_incremental as pi
from operating.pg import teams_file_links as tfl
from operating.tests import pg_testdb

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None


class _FakeSerializationFailure(Exception):
    sqlstate = "40001"


class ProactiveIncrementalResilienceTests(unittest.TestCase):
    def test_link_reads_uses_keyset_pagination_without_offset(self) -> None:
        con = sqlite3.connect(":memory:")
        con.execute(
            "CREATE TABLE link_rows ("
            "link_id TEXT, link_type TEXT, from_object TEXT, to_object TEXT, "
            "tier TEXT, markings TEXT, superseded_at TEXT)"
        )
        for i in range(12):
            con.execute(
                "INSERT INTO link_rows VALUES (?, 'mentions', 'Person:hub', ?, 'verified', '[]', NULL)",
                (f"lnk-{i:03d}", f"Obj:{i:03d}"),
            )
        executed_sql: list[str] = []

        class _SpyConn:
            def execute(self, sql, params=()):
                executed_sql.append(sql)
                return con.execute(sql, params)

        st = SimpleNamespace(conn=_SpyConn())
        with patch.object(pi, "PRINT_ROWS", 5):
            collected = []
            for end, rows in pi._link_reads(st, ["Person:hub"]):
                if end == "from_object":
                    collected.extend(r[2] for r in rows)
        self.assertEqual(collected, [f"lnk-{i:03d}" for i in range(12)])
        self.assertTrue(any("(l.link_id, l.link_type) > (?, ?)" in s for s in executed_sql))
        self.assertFalse(any("OFFSET" in s.upper() for s in executed_sql))
        con.close()

    def test_run_pass_retries_serialization_failure_and_skips_feed_commit_on_failed_detector(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "store.sqlite"
            store.write_bytes(b"")
            inbox = pe.inbox_path(store)
            pe._open_inbox(inbox).close()

            attempts = {"n": 0}
            fake_feed = SimpleNamespace(summary=lambda: {"end": 42})

            def fake_compute_core(*args, **kwargs):
                attempts["n"] += 1
                if attempts["n"] < 3:
                    raise _FakeSerializationFailure("conflict with recovery")
                summary = {
                    "as_of": "2026-12-03",
                    "state": "ran",
                    "failed_detectors": ["late_po"],
                    "whole": {"detectors": {"late_po": {"status": "failed"}}},
                }
                state_payload = {
                    "inc_transport": 1,
                    "generation": "gen1",
                    "reader": "sqlite",
                    "moment": "2026-12-03T00:00:00+00:00",
                    "as_of": "2026-12-03",
                    "prints": {"PurchaseOrder:1": ["fp-new", []]},
                    "taken": ["layer-1.sqlite"],
                    "failed_detectors": ["late_po"],
                    "summary": summary,
                }
                return summary, state_payload, fake_feed

            with patch.object(pi, "_compute_core", side_effect=fake_compute_core), \
                    patch("time.sleep"), \
                    patch("operating.pg.change_feed.commit_to") as mock_commit:
                out = pi.run_pass(store)
            self.assertEqual(attempts["n"], 3)
            mock_commit.assert_not_called()
            self.assertFalse(out["feed"]["committed"])
            self.assertEqual(out["feed"]["skipped_reason"], "detector_failed")
            # Regression: failed detector MUST NOT advance prints or layers in changes.sqlite
            with sqlite3.connect(pi.changes_path(inbox)) as ch:
                self.assertEqual(ch.execute("SELECT count(*) FROM prints").fetchone()[0], 0)
                self.assertEqual(ch.execute("SELECT count(*) FROM layers").fetchone()[0], 0)
                self.assertEqual(ch.execute("SELECT count(*) FROM passes").fetchone()[0], 1)

    def test_inbox_epoch_rejects_stale_fold_and_apply_skips_feed_on_failed_detector(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "store.sqlite"
            store.write_bytes(b"")
            inbox = pe.inbox_path(store)
            conn = pe._open_inbox(inbox)
            conn.execute("INSERT OR REPLACE INTO meta VALUES ('inbox_epoch', '5')")
            conn.commit()
            conn.close()

            export = Path(tmp) / "export"
            export.mkdir()
            stale_fold = {
                "fold_transport": 1,
                "digest": "gen1@1",
                "results": {},
                "gaps": {},
                "populations": {},
                "inbox_epoch": 3,
            }
            (export / "fold-1.json").write_text(json.dumps(stale_fold), encoding="utf-8")
            stale_inc = {
                "inc_transport": 1,
                "generation": "gen1",
                "reader": "postgres",
                "moment": "2026-12-03T00:00:00+00:00",
                "as_of": "2026-12-03",
                "prints": {},
                "taken": [],
                "inbox_epoch": 3,
                "fold_files": ["fold-1.json"],
                "summary": {"state": "ran"},
            }
            (export / "inc-1.json").write_text(json.dumps(stale_inc), encoding="utf-8")

            with patch.object(pe, "served_generation", return_value="gen1"), \
                    patch.object(pe, "write_fold_payload") as mock_write:
                res = pi.apply_fold_payloads(store, export)
            mock_write.assert_not_called()
            self.assertEqual(res["applied"], 0)
            self.assertGreaterEqual(res["stale"], 2)

            # Now test a current-epoch inc with a failed detector: fold applies, feed NOT committed
            export2 = Path(tmp) / "export2"
            export2.mkdir()
            good_inc = {
                "inc_transport": 1,
                "generation": "gen1",
                "reader": "postgres",
                "moment": "2026-12-03T01:00:00+00:00",
                "as_of": "2026-12-03",
                "prints": {"PurchaseOrder:2": ["fp-2", []]},
                "taken": ["layer-2.sqlite"],
                "inbox_epoch": 5,
                "fold_files": [],
                "failed_detectors": ["late_po"],
                "feed": {"consumer": "proactive_incremental", "state": "ok", "start": 1, "end": 10},
                "summary": {"state": "ran", "failed_detectors": ["late_po"]},
            }
            (export2 / "inc-2.json").write_text(json.dumps(good_inc), encoding="utf-8")
            with patch.object(pe, "served_generation", return_value="gen1"), \
                    patch("operating.pg.change_feed.commit_to") as mock_commit, \
                    patch.object(pi, "_checkpoint_inbox_wal") as mock_ckpt:
                res2 = pi.apply_fold_payloads(store, export2)
            self.assertEqual(res2["applied"], 1)
            mock_commit.assert_not_called()
            mock_ckpt.assert_called_once_with(inbox)
            with sqlite3.connect(pi.changes_path(inbox)) as ch:
                self.assertEqual(ch.execute("SELECT count(*) FROM prints").fetchone()[0], 0)
                self.assertEqual(ch.execute("SELECT count(*) FROM layers").fetchone()[0], 0)
                self.assertEqual(ch.execute("SELECT count(*) FROM passes").fetchone()[0], 1)


class AutopilotMemoryAndAssistPlanTests(unittest.TestCase):
    def test_memory_drops_ask_facts_and_enforces_fail_closed_people_exclusion(self) -> None:
        excluded_oid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        owner_oid = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        guard = PeopleExclusion([excluded_oid])
        now = dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.timezone.utc)
        rows = [
            (1, f"employee:{owner_oid}", "instruction", "user", now, "tone",
             "Keep customer updates brief.", 0.9, 1.0, []),
            (2, f"employee:{owner_oid}", "fact", "ask", now, "junk",
             "Deprecated ask answer fragment.", 0.7, 0.8, []),
            (3, f"employee:{owner_oid}", "preference", "user", now, "cc",
             "Loop in colleague on shipping.", 0.8, 1.0, [excluded_oid]),
            (4, f"employee:{owner_oid}", "preference", "user", now, "note",
             "Coordinate with Excluded Person Name on schedule.", 0.8, 1.0, []),
        ]

        class _FakePg:
            def __init__(self) -> None:
                self.queries: list[str] = []

            def execute(self, sql, params=None):
                self.queries.append(sql)
                if "to_regclass('memory.item')" in sql:
                    return SimpleNamespace(fetchone=lambda: ("memory.item",))
                if "to_regclass('biz.staff')" in sql:
                    return SimpleNamespace(fetchone=lambda: (None,))
                if "FROM memory.item" in sql:
                    return SimpleNamespace(fetchall=lambda: rows)
                return SimpleNamespace(fetchall=lambda: [])

        pg = _FakePg()
        got = apm._query_pg_memory_items(
            pg,
            owner_oid,
            "sales",
            people_guard=guard,
            excluded_names=["Excluded Person Name"],
        )
        self.assertEqual([r["id"] for r in got], [1])
        self.assertTrue(any("NOT (kind = 'fact' AND source = 'ask')" in q for q in pg.queries))

        # Unavailable exclusion guard MUST fail closed to empty list
        bad_guard = PeopleExclusion(unavailable="excluded_people_file_unreadable")
        self.assertEqual(
            apm._query_pg_memory_items(pg, owner_oid, "sales", people_guard=bad_guard),
            [],
        )
        # When state_dir is set (live host) and env exclusion is absent, MUST also fail closed
        absent_guard = PeopleExclusion(unavailable="excluded_people_oids_absent")
        with patch.object(apm, "_active_people_guard", return_value=absent_guard):
            self.assertEqual(
                apm._query_pg_memory_items(pg, owner_oid, "sales", state_dir=Path("/tmp")),
                [],
            )

        # Savepoint isolation on transactional (autocommit=False) PG connections:
        # privilege error on biz.staff must roll back only its savepoint, never poison outer tx.
        tx_state = {"entered": 0, "aborted": False}

        class _TxPg:
            autocommit = False

            def transaction(self):
                class _Savepoint:
                    def __enter__(self_sp):
                        tx_state["entered"] += 1
                        return self_sp

                    def __exit__(self_sp, exc_type, exc, tb):
                        return False

                return _Savepoint()

            def execute(self, sql, params=None):
                if "biz.staff" in sql:
                    raise PermissionError("permission denied for biz.staff")
                if "to_regclass('memory.item')" in sql:
                    return SimpleNamespace(fetchone=lambda: ("memory.item",))
                if "FROM memory.item" in sql:
                    return SimpleNamespace(fetchall=lambda: rows[:1])
                return SimpleNamespace(fetchall=lambda: [])

        got_tx = apm._query_pg_memory_items(_TxPg(), owner_oid, "sales", people_guard=guard)
        self.assertEqual([r["id"] for r in got_tx], [1])
        self.assertGreaterEqual(tx_state["entered"], 1)

    def test_run_plans_shares_cycle_held_dict_so_learning_sqlite_opens_once(self) -> None:
        now = dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.timezone.utc)
        cols = [
            "matter_id", "owner_person", "kind", "title", "detail", "basis_at",
            "counterpart", "sources", "next_act", "due_at", "touched_at",
        ]
        matters = [
            ("m-1", "owner-a", "conversation", "T1", "D1", now, "C1", {}, "reply", None, now),
            ("m-2", "owner-b", "conversation", "T2", "D2", now, "C2", {}, "reply", None, now),
            ("m-3", "owner-c", "conversation", "T3", "D3", now, "C3", {}, "reply", None, now),
        ]

        class _Pg:
            def execute(self, sql, params=None):
                low = " ".join(sql.lower().split())
                if "to_regclass('memory.item')" in low:
                    return SimpleNamespace(fetchone=lambda: (None,))
                if "from assist.matters" in low and "select m.matter_id" in low:
                    return SimpleNamespace(
                        description=[SimpleNamespace(name=c) for c in cols],
                        fetchall=lambda: matters,
                    )
                return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: (1,))

        seen_held_ids: list[int] = []
        lesson_loads = {"n": 0}

        def fake_lessons(_q):
            lesson_loads["n"] += 1
            return SimpleNamespace(by_person=lambda _p: [], all=lambda: [])

        orig_resolve = apm.resolve_memory_entries

        def spy_resolve(*args, **kwargs):
            if kwargs.get("held") is not None:
                seen_held_ids.append(id(kwargs["held"]))
            return orig_resolve(*args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(apm, "_lessons", side_effect=fake_lessons), \
                patch.object(apm, "_writing_style", return_value=[]), \
                patch.object(apm, "resolve_memory_entries", side_effect=spy_resolve):
            res = ap.run_plans(
                _Pg(),
                lambda _p: '{"acts":[{"act":"reply","about":"Ack"}],"why":"Routine."}',
                lambda m: m["title"],
                lambda batch: {m["matter_id"]: ([], 0) for m in batch},
                state_dir=Path(tmp),
                now=now,
            )
        self.assertEqual(res["planned"], 3)
        self.assertEqual(len(seen_held_ids), 3)
        self.assertEqual(len(set(seen_held_ids)), 1)
        self.assertEqual(lesson_loads["n"], 1)

    def test_todo_sql_enforces_30d_recency_and_14d_due_cutoff(self) -> None:
        sql = ap._todo_sql()
        self.assertIn("coalesce(m.touched_at, m.basis_at) >= %(recency_cutoff)s", sql)
        self.assertIn("m.due_at >= %(due_recency_cutoff)s", sql)
        now = dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.timezone.utc)
        rec, due = ap._recency_cutoffs(now)
        self.assertEqual(rec, now - dt.timedelta(days=30))
        self.assertEqual(due, now - dt.timedelta(days=14))


@unittest.skipIf(psycopg is None, "psycopg not installed")
class TeamsFileLinksSkipTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.name, cls.dsn = pg_testdb.create_db()
        cls.pg = psycopg.connect(cls.dsn, autocommit=True)
        migration = (Path(tfl.__file__).parent / "migrations" / "0055_teams_file_links.sql").read_text()
        for stmt in (
            "CREATE SCHEMA biz",
            "CREATE SCHEMA biz_sql",
            "CREATE SCHEMA ontology",
            "CREATE TABLE biz.teams_messages (handle text, object_ids text[], "
            "audience_keys text[], rec_marks text[], col_marks jsonb, ai_ok boolean)",
            "CREATE TABLE biz.sharepoint_files (handle text, object_ids text[], "
            "audience_keys text[], rec_marks text[], col_marks jsonb, ai_ok boolean, "
            "name text, path text, mime_type text, size numeric)",
            "CREATE VIEW biz_sql.teams_messages AS SELECT handle FROM biz.teams_messages",
            "CREATE VIEW biz_sql.sharepoint_files AS SELECT handle, name, path, mime_type, size FROM biz.sharepoint_files",
            "CREATE TABLE biz.state (view text PRIMARY KEY, built_at text NOT NULL, digest text, "
            "rows bigint NOT NULL, seconds double precision, notes jsonb NOT NULL DEFAULT '{}')",
            "CREATE TABLE ontology.value_fields (field int PRIMARY KEY, property text)",
            "CREATE TABLE ontology.object_versions (ver bigint PRIMARY KEY, object_id text)",
            "CREATE TABLE ontology.value_sources (src bigint PRIMARY KEY, ver bigint)",
            "CREATE TABLE ontology.value_cells (src bigint, field int, value text)",
            migration,
        ):
            cls.pg.execute(stmt)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.pg.close()
        pg_testdb.drop_db(cls.name)

    def test_wal_touch_without_new_items_skips_unmatched_rescan_and_new_file_relinks(self) -> None:
        self.pg.execute("TRUNCATE biz.teams_file_links, biz.state, biz.teams_messages, biz.sharepoint_files")
        self.pg.execute("TRUNCATE ontology.value_cells, ontology.value_sources, ontology.object_versions, ontology.value_fields")
        self.pg.execute("INSERT INTO ontology.value_fields VALUES (1, 'attachments')")
        self.pg.execute("INSERT INTO ontology.object_versions VALUES (10, 'TeamsChatMessage:TM_UNMATCHED')")
        self.pg.execute("INSERT INTO ontology.value_sources VALUES (100, 10)")
        self.pg.execute(
            "INSERT INTO ontology.value_cells VALUES (100, 1, "
            "'[{\"content_url\":\"https://t.sharepoint.com/sites/S/Docs/later.docx\"}]')"
        )
        self.pg.execute(
            "INSERT INTO biz.teams_messages VALUES ('teams://m1', ARRAY['TeamsChatMessage:TM_UNMATCHED'], "
            "ARRAY['chat:c'], '{}', '{}', true)"
        )
        self.pg.execute(
            "INSERT INTO biz.sharepoint_files VALUES ('sp://f1', ARRAY[%s], "
            "ARRAY['sharepoint:d'], '{}', '{}', true, 'later.docx', '/later.docx', 'application/pdf', 100)",
            (tfl.file_object_id("b!drv", "ITEM_LATER"),),
        )
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "capture.db"
            con = sqlite3.connect(db)
            con.execute("CREATE TABLE items (drive_id TEXT, item_id TEXT, path TEXT, record TEXT, superseded_at TEXT, removed_reason TEXT)")
            con.execute("CREATE TABLE runs (id INTEGER PRIMARY KEY, note TEXT)")
            con.execute("INSERT INTO items VALUES ('b!drv', 'ITEM_OTHER', '/other.docx', ?, NULL, NULL)",
                        (json.dumps({"original_url": "https://t.sharepoint.com/sites/S/Docs/other.docx"}),))
            con.commit()
            con.close()

            first = tfl.run(self.dsn, db, new=True, min_free_gb=0)
            self.assertEqual(first["unmatched"], 1)
            self.assertEqual(first["written"], 0)

            # Simulate capture touching runs/mtime without adding any new items rows
            con = sqlite3.connect(db)
            con.execute("INSERT INTO runs (note) VALUES ('heartbeat')")
            con.commit()
            con.close()
            with patch.object(tfl, "capture_addresses", side_effect=AssertionError("should not rescan")):
                second = tfl.run(self.dsn, db, new=True, min_free_gb=0)
            self.assertTrue(second.get("skipped"))

            # Now a new SharePoint file arrives in items -> items_sig changes -> TM_UNMATCHED links!
            con = sqlite3.connect(db)
            con.execute("INSERT INTO items VALUES ('b!drv', 'ITEM_LATER', '/later.docx', ?, NULL, NULL)",
                        (json.dumps({"original_url": "https://t.sharepoint.com/sites/S/Docs/later.docx"}),))
            con.commit()
            con.close()
            third = tfl.run(self.dsn, db, new=True, min_free_gb=0)
            self.assertEqual(third["written"], 1)

            # In-place removal changes _capture_items_sig (active count drops)
            sig_before = tfl._capture_items_sig(db)
            con = sqlite3.connect(db)
            con.execute("UPDATE items SET removed_reason = 'deleted' WHERE item_id = 'ITEM_OTHER'")
            con.commit()
            con.close()
            sig_after = tfl._capture_items_sig(db)
            self.assertNotEqual(sig_before, sig_after)

    def test_lagging_biz_tables_do_not_advance_watermark_and_relink_once_projected(self) -> None:
        self.pg.execute("TRUNCATE biz.teams_file_links, biz.state, biz.teams_messages, biz.sharepoint_files")
        self.pg.execute("TRUNCATE ontology.value_cells, ontology.value_sources, ontology.object_versions, ontology.value_fields")
        self.pg.execute("INSERT INTO ontology.value_fields VALUES (1, 'attachments')")
        self.pg.execute("INSERT INTO ontology.object_versions VALUES (20, 'TeamsChatMessage:TM_LAG')")
        self.pg.execute("INSERT INTO ontology.value_sources VALUES (200, 20)")
        self.pg.execute(
            "INSERT INTO ontology.value_cells VALUES (200, 1, "
            "'[{\"content_url\":\"https://t.sharepoint.com/sites/S/Docs/lag.docx\"}]')"
        )
        self.pg.execute(
            "INSERT INTO biz.teams_messages VALUES ('teams://m_lag', ARRAY['TeamsChatMessage:TM_LAG'], "
            "ARRAY['chat:c'], '{}', '{}', true)"
        )
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "capture.db"
            con = sqlite3.connect(db)
            con.execute("CREATE TABLE items (drive_id TEXT, item_id TEXT, path TEXT, record TEXT, superseded_at TEXT, removed_reason TEXT)")
            con.execute("INSERT INTO items VALUES ('b!drv', 'ITEM_LAG', '/lag.docx', ?, NULL, NULL)",
                        (json.dumps({"original_url": "https://t.sharepoint.com/sites/S/Docs/lag.docx"}),))
            con.commit()
            con.close()
            # biz.sharepoint_files does NOT have ITEM_LAG yet -> written=0 < links=1 -> watermark MUST NOT advance
            first = tfl.run(self.dsn, db, new=True, min_free_gb=0)
            self.assertEqual(first["links"], 1)
            self.assertEqual(first["written"], 0)
            self.assertIsNone(tfl._read_watermark(self.pg))
            # Once biz.sharepoint_files catches up, next run writes the link cleanly
            self.pg.execute(
                "INSERT INTO biz.sharepoint_files VALUES ('sp://f_lag', ARRAY[%s], "
                "ARRAY['sharepoint:d'], '{}', '{}', true, 'lag.docx', '/lag.docx', 'application/pdf', 100)",
                (tfl.file_object_id("b!drv", "ITEM_LAG"),),
            )
            second = tfl.run(self.dsn, db, new=True, min_free_gb=0)
            self.assertEqual(second["written"], 1)
            self.assertIsNotNone(tfl._read_watermark(self.pg))


if __name__ == "__main__":
    unittest.main()
