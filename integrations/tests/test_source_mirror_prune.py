"""Bounded ``row_version`` retention & incremental vacuum tests for ``integrations.source_mirror``.

Evidence label: ``isolated-fixture`` (temporary SQLite databases only; no network calls).
"""
from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from integrations import source_mirror as sm
from operating.declared_schema.source_mirror import _CHANGE_DDL, _DDL

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)


def _iso(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%S.000000Z")


def _make_mirror_db(path: Path, *, incremental: bool = True) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), isolation_level=None)
    if incremental:
        conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(_DDL)
    for col in ("seen_through_capture INTEGER", "seen_through_at TEXT"):
        try:
            conn.execute(f"ALTER TABLE relation_state ADD COLUMN {col}")
        except sqlite3.OperationalError:
            pass
    conn.executescript(_CHANGE_DDL)
    return conn


def _insert_capture(conn: sqlite3.Connection, cid: int, relation: str, days_ago: float,
                    state: str = "complete") -> None:
    ts = _iso(days_ago)
    conn.execute(
        """INSERT INTO capture (capture_id, relation, mode, reason, started_at, finished_at,
           since_sent, catalog_revision, columns_json, page_count, rows_received,
           keys_new, keys_changed, keys_unchanged, keys_absent,
           health_before_json, health_after_json)
           VALUES (?, ?, 'incremental', 'test', ?, ?, NULL, 'r1', '["id"]', 1, 1,
                   0, 1, 0, 0, '{}', '{}')""",
        (cid, relation, ts, ts))
    conn.execute("INSERT INTO capture_state (capture_id, state) VALUES (?, ?)", (cid, state))


def _insert_version(conn: sqlite3.Connection, relation: str, key: str, cid: int,
                    superseded_by: int, days_ago: float, *, run_index: int = 0,
                    run_length: int = 1, pad: str = "v") -> None:
    payload = json.dumps({"id": key, "cid": cid, "run": run_index, "pad": pad})
    conn.execute(
        """INSERT INTO row_version (relation, key_json, capture_id, run_index, run_length,
           row_json, row_digest, last_seen_capture, last_seen_at, superseded_by_capture)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (relation, key, cid, run_index, run_length, payload, f"d-{cid}-{run_index}",
         cid, _iso(days_ago), superseded_by))


def _insert_current(conn: sqlite3.Connection, relation: str, key: str, cid: int,
                    days_ago: float = 1.0) -> None:
    ts = _iso(days_ago)
    payload = json.dumps({"id": key, "cid": cid, "current": True})
    conn.execute(
        """INSERT INTO row_current (relation, key_json, run_index, run_length, row_json,
           row_digest, capture_id, first_seen_capture, first_seen_at, last_seen_capture,
           last_seen_at)
           VALUES (?, ?, 0, 1, ?, ?, ?, 1, ?, ?, ?)""",
        (relation, key, payload, f"cur-{cid}", cid, _iso(200), cid, ts))


class SourceMirrorPruneTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_new_source_mirror_enables_incremental_auto_vacuum(self) -> None:
        db_path = self.root / "fresh.sqlite"
        with sm.SourceMirror(db_path, None, {"public.*": ["staff:ops"]}, tenant="plx"):
            pass
        conn = sqlite3.connect(str(db_path))
        try:
            mode = conn.execute("PRAGMA auto_vacuum").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(mode, 2)

    def test_prune_preserves_current_newest_per_key_recent_and_watermarks(self) -> None:
        db_path = self.root / "mirror.sqlite"
        conn = _make_mirror_db(db_path, incremental=True)
        rel = "public.orders"
        key_a = '{"id":1}'
        key_b = '{"id":2}'
        # 10 old captures (200..110 days ago) + 2 recent captures (20, 5 days ago) + 1 in-progress
        for idx in range(1, 11):
            _insert_capture(conn, idx, rel, days_ago=210 - idx * 10)
        _insert_capture(conn, 11, rel, days_ago=20)
        _insert_capture(conn, 12, rel, days_ago=5)
        _insert_capture(conn, 13, rel, days_ago=1, state="in_progress")

        # Mark capture 2 as relation_state.last_full_capture_id (active watermark) so it is
        # protected even though it is 190 days old and outside keep_per_key!
        conn.execute(
            """INSERT INTO relation_state (relation, catalog_revision, catalog_entry_json,
               key_columns_json, columns_json, key_unique, last_full_capture_id,
               last_full_traversal_at, last_capture_id, last_refresh_at, last_refresh_mode,
               last_read_seconds, row_count, absent_count, null_since_rows, future_since_rows,
               health_before_json, health_after_json, identifier_columns_json,
               seen_through_capture, seen_through_at)
               VALUES (?, 'r1', '{}', '["id"]', '["id"]', 1, 2, ?, 12, ?, 'incremental',
                       1.0, 2, 0, 0, 0, '{}', '{}', '[]', 2, ?)""",
            (rel, _iso(190), _iso(5), _iso(190)))

        # key_a has versions at captures 1..11 (10 old + 1 recent), current at 12.
        # Capture 7 has two run_index rows (0 and 1) to verify multi-row versions stay intact.
        for cid in range(1, 12):
            days_ago = 210 - cid * 10 if cid <= 10 else 20
            if cid == 7:
                _insert_version(conn, rel, key_a, cid, cid + 1, days_ago, run_index=0, run_length=2)
                _insert_version(conn, rel, key_a, cid, cid + 1, days_ago, run_index=1, run_length=2)
            else:
                _insert_version(conn, rel, key_a, cid, cid + 1, days_ago)
        _insert_current(conn, rel, key_a, 12, days_ago=5)

        # key_b has an old version superseded by in_progress capture 13 (must NEVER be pruned!)
        # plus 6 older versions at captures 1..6 (only 1..5 eligible if keep_per_key=3 -> keeps 4,5,6
        # plus 1 is superseded by 2=watermark, 2 is watermark itself, etc.). Let's put key_b on
        # a second relation without watermarks on 1..6 to test pure in_progress protection!
        rel2 = "public.items"
        for cid in range(21, 31):
            _insert_capture(conn, cid, rel2, days_ago=250 - (cid - 20) * 10)
        _insert_capture(conn, 31, rel2, days_ago=1, state="in_progress")
        # Version 21 superseded by in_progress capture 31 (must be protected!)
        _insert_version(conn, rel2, key_b, 21, 31, days_ago=240)
        for cid in range(22, 30):
            _insert_version(conn, rel2, key_b, cid, cid + 1, days_ago=250 - (cid - 20) * 10)
        _insert_current(conn, rel2, key_b, 30, days_ago=2)

        before_current = conn.execute(
            "SELECT relation, key_json, row_json, capture_id FROM row_current ORDER BY 1, 2"
        ).fetchall()
        conn.close()

        # Dry-run first: MUST make zero writes!
        before_bytes = db_path.read_bytes()
        dry = sm.prune_history(
            db_path, keep_days=90, keep_per_key=5, batch_size=2,
            vacuum_pages=100, dry_run=True, now=NOW)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["rows_deleted"], 0)
        self.assertGreater(dry["rows_eligible"], 0)
        self.assertEqual(db_path.read_bytes(), before_bytes)

        # Real prune with small batch_size=2 to exercise batched transactions.
        res = sm.prune_history(
            db_path, keep_days=90, keep_per_key=5, batch_size=2,
            vacuum_pages=500, dry_run=False, now=NOW)
        self.assertFalse(res["dry_run"])
        self.assertEqual(res["rows_deleted"], dry["rows_eligible"])
        self.assertGreaterEqual(res["batches"], 2)

        conn = sqlite3.connect(str(db_path))
        try:
            # 1) row_current is completely untouched
            after_current = conn.execute(
                "SELECT relation, key_json, row_json, capture_id FROM row_current ORDER BY 1, 2"
            ).fetchall()
            self.assertEqual(after_current, before_current)

            # 2) key_a on public.orders:
            #    Unique cids were [1..11].
            #    keep_per_key=5 keeps [7, 8, 9, 10, 11] (both run_index rows of 7!).
            #    Watermark capture_id=2 protects cid=1 (superseded_by=2) and cid=2 (capture_id=2).
            #    Old unprotected versions [3, 4, 5, 6] MUST be deleted!
            kept_a = conn.execute(
                "SELECT capture_id, run_index FROM row_version WHERE relation = ? AND key_json = ? "
                "ORDER BY capture_id, run_index", (rel, key_a)).fetchall()
            self.assertEqual(kept_a, [(1, 0), (2, 0), (7, 0), (7, 1), (8, 0), (9, 0), (10, 0), (11, 0)])

            # 3) key_b on public.items:
            #    Unique cids were [21..29].
            #    keep_per_key=5 keeps [25, 26, 27, 28, 29].
            #    cid=21 has superseded_by_capture=31 (in_progress) -> MUST be kept!
            #    Old unprotected versions [22, 23, 24] MUST be deleted!
            kept_b = [r[0] for r in conn.execute(
                "SELECT capture_id FROM row_version WHERE relation = ? AND key_json = ? "
                "ORDER BY capture_id", (rel2, key_b)).fetchall()]
            self.assertEqual(kept_b, [21, 25, 26, 27, 28, 29])
        finally:
            conn.close()

    def test_superseding_capture_recent_or_missing_prevents_prune(self) -> None:
        db_path = self.root / "sup_recent.sqlite"
        conn = _make_mirror_db(db_path, incremental=True)
        rel = "public.docs"
        _insert_capture(conn, 1, rel, days_ago=180)
        _insert_capture(conn, 2, rel, days_ago=10)  # superseded only 10 days ago!
        _insert_version(conn, rel, '{"id":10}', 1, 2, days_ago=180)
        _insert_current(conn, rel, '{"id":10}', 2, days_ago=10)
        # Missing superseding capture 999 in capture table -> MUST fail closed (not deleted!)
        _insert_version(conn, rel, '{"id":11}', 1, 999, days_ago=180)
        _insert_current(conn, rel, '{"id":11}', 999, days_ago=180)
        conn.close()

        res = sm.prune_history(db_path, keep_days=90, keep_per_key=0, now=NOW)
        self.assertEqual(res["rows_deleted"], 0)
        self.assertEqual(res["preserved_by_age"], 2)

    def test_cursor_round_robin_and_decoupled_incremental_vacuum_on_budget_exhausted(self) -> None:
        db_path = self.root / "cursor.sqlite"
        cursor_path = self.root / ".cursor.json"
        conn = _make_mirror_db(db_path, incremental=True)
        pad = "p" * 8_000
        cid = 1
        for rel in ("public.a_first", "public.z_last"):
            for i in range(1, 12):
                _insert_capture(conn, cid, rel, days_ago=200 - i)
                if i < 11:
                    _insert_version(conn, rel, '{"id":1}', cid, cid + 1, days_ago=200 - i, pad=pad)
                else:
                    _insert_current(conn, rel, '{"id":1}', cid, days_ago=1)
                cid += 1
        conn.close()

        # Synthetic monotonic clock that exhausts scan budget (max_seconds=5) after a few ticks
        # while allowing the decoupled incremental_vacuum pass (vacuum_max_seconds=30) to run!
        ticks = iter([0.0, 0.1, 0.2, 0.3, 6.0, 6.0, 6.1, 6.2, 6.3, 6.4, 6.5, 6.6, 6.7, 6.8, 6.9, 7.0])
        last_t = [0.0]

        def fake_mono() -> float:
            try:
                last_t[0] = next(ticks)
            except StopIteration:
                last_t[0] += 0.1
            return last_t[0]

        r1 = sm.prune_history(
            db_path, keep_days=90, keep_per_key=2, batch_size=2,
            vacuum_pages=5000, vacuum_max_seconds=30.0, max_seconds=5.0,
            cursor_path=cursor_path, now=NOW, monotonic=fake_mono)
        self.assertTrue(r1["budget_exhausted"])
        self.assertGreater(r1["rows_deleted"], 0)
        # Eligible count stays strictly consistent with per_relation even on budget_exhausted
        self.assertEqual(
            r1["rows_eligible"],
            sum(v["eligible"] for v in r1["per_relation"].values()))
        # Decoupled incremental_vacuum ran even though scan hit max_seconds!
        self.assertTrue(r1["incremental_vacuum_ran"])
        self.assertTrue(cursor_path.is_file())

        # Second run resumes from persisted cursor and cleans public.z_last too!
        r2 = sm.prune_history(
            db_path, keep_days=90, keep_per_key=2, batch_size=2,
            vacuum_pages=5000, cursor_path=cursor_path, now=NOW)
        self.assertFalse(r2["budget_exhausted"])
        self.assertIn("public.z_last", r2["per_relation"])
        self.assertGreater(r2["per_relation"]["public.z_last"]["deleted"], 0)
        self.assertEqual(r2["cursor"], {"relation": None, "after_key": None})

    def test_incremental_vacuum_reclaims_pages_and_enable_helper_switches_legacy_db(self) -> None:
        db_path = self.root / "legacy.sqlite"
        conn = _make_mirror_db(db_path, incremental=False)
        self.assertEqual(conn.execute("PRAGMA auto_vacuum").fetchone()[0], 0)
        rel = "public.big"
        for cid in range(1, 32):
            _insert_capture(conn, cid, rel, days_ago=200 - cid)
        big_pad = "x" * 16_000
        for cid in range(1, 31):
            _insert_version(conn, rel, '{"id":1}', cid, cid + 1, days_ago=200 - cid, pad=big_pad)
        _insert_current(conn, rel, '{"id":1}', 31, days_ago=1)
        conn.close()

        # Legacy DB with auto_vacuum=0 skips incremental_vacuum cleanly.
        r0 = sm.prune_history(db_path, keep_days=90, keep_per_key=10, vacuum_pages=5000, now=NOW)
        self.assertEqual(r0["rows_deleted"], 20)
        self.assertFalse(r0["incremental_vacuum_ran"])
        self.assertEqual(r0["incremental_vacuum_skipped_reason"], "auto_vacuum_not_incremental")

        # Insufficient disk headroom refuses VACUUM before running!
        with self.assertRaisesRegex(RuntimeError, "insufficient_disk_space_for_vacuum"):
            sm.enable_incremental_vacuum(
                db_path, min_free_bytes=60 * 1024 ** 3, free_bytes_fn=lambda _p: 10 * 1024 ** 3)

        # Dry-run enable_incremental_vacuum makes no change.
        en_dry = sm.enable_incremental_vacuum(
            db_path, min_free_bytes=0, dry_run=True)
        self.assertTrue(en_dry["would_enable"])
        self.assertFalse(en_dry["changed"])
        self.assertTrue(en_dry["has_disk_headroom"])

        # Enable incremental auto_vacuum on legacy DB (one-time VACUUM).
        en = sm.enable_incremental_vacuum(db_path, min_free_bytes=0, dry_run=False)
        self.assertTrue(en["changed"])
        self.assertEqual(en["auto_vacuum_after"], 2)
        # Second call is idempotent no-op.
        en2 = sm.enable_incremental_vacuum(db_path, min_free_bytes=0, dry_run=False)
        self.assertFalse(en2["changed"])

        # Now prune remaining 8 old versions and verify incremental_vacuum actually shrinks pages!
        r1 = sm.prune_history(db_path, keep_days=90, keep_per_key=2, vacuum_pages=5000, now=NOW)
        self.assertEqual(r1["rows_deleted"], 8)
        self.assertTrue(r1["incremental_vacuum_ran"])
        self.assertGreater(r1["pages_reclaimed"], 0)
        self.assertGreater(r1["bytes_reclaimed"], 0)

    def test_cli_prune_subcommand_runs_without_audience_or_principal(self) -> None:
        db_path = self.root / "cli.sqlite"
        conn = _make_mirror_db(db_path, incremental=True)
        for cid in range(1, 8):
            _insert_capture(conn, cid, "public.t", days_ago=200 - cid)
        for cid in range(1, 7):
            _insert_version(conn, "public.t", '{"id":1}', cid, cid + 1, days_ago=200 - cid)
        _insert_current(conn, "public.t", '{"id":1}', 7, days_ago=1)
        conn.close()

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = sm.main(["prune", "--db", str(db_path), "--keep-days", "90",
                          "--keep-per-key", "2", "--dry-run"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["schema"], "plx-source-mirror-prune/v1")
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["rows_eligible"], 4)
        self.assertEqual(payload["rows_deleted"], 0)


if __name__ == "__main__":
    unittest.main()
