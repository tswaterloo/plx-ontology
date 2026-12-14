"""Regression tests for Wave 20A admin incident root-cause fixes.

Covers:
1. Product-push scrub hygiene (``evals.watch.surface_truth.load_pilots``, no hardcoded
   internal names in ``surface_truth.py`` or ``test_wave19b_pipeline_stripdown.py``).
2. ``chunk_runs_sql`` streaming ``lag``/``lead`` rewrite (no ``MAX() OVER ()`` tuplestore)
   and ``chunk_runs_by_unit_sql`` + ``_whole_chunk_runs`` unit-table fast path.
3. ``ontology.delta.run`` closing ``Captures`` immediately after closure so capture WALs
   checkpoint during mentions/projection/Postgres apply.
4. ``operating.proactive_engine`` bounded retry on transient Postgres standby
   ``SerializationFailure`` / ``DeadlockDetected`` errors within a detector's time window.
5. Systemd unit hardening: ``plx-proactive-inc`` load gate (15.5 / 30 min) and
   ``plx-quality-watch`` background resource bounds.
"""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


class SurfaceTruthAndScrubHygieneTests(unittest.TestCase):
    def test_load_pilots_prefers_env_then_people_json_then_default(self) -> None:
        from evals.watch import surface_truth as st

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            qw = state / "quality-watch"
            qw.mkdir()
            (qw / "people.json").write_text(
                json.dumps(["Alice@Example.com", "bob@example.com"]),
                encoding="utf-8",
            )
            self.assertEqual(
                st.load_pilots(state, environ={"PLX_SURFACE_TRUTH_PILOTS": "One@Ex.com, two@ex.com"}),
                ("one@ex.com", "two@ex.com"),
            )
            self.assertEqual(
                st.load_pilots(state, environ={}),
                ("alice@example.com", "bob@example.com"),
            )
            self.assertEqual(
                st.load_pilots(None, environ={}),
                st.DEFAULT_PILOTS,
            )

    def test_fixed_files_contain_no_hardcoded_internal_username(self) -> None:
        # Guard against regressions that break plx-rishi-push code scrubbing.
        needle = "tan" + "ush"
        # (operator_api/tests/test_wave19b_pipeline_stripdown.py, the other file fixed then,
        # was deleted since: nothing left to scrub)
        for rel in (
            "evals/watch/surface_truth.py",
        ):
            text = (ROOT / rel).read_text(encoding="utf-8").lower()
            self.assertNotIn(needle, text, f"{rel} must not hardcode internal username")


class ChunkRunsSqlOptimizationTests(unittest.TestCase):
    def test_chunk_runs_sql_has_no_full_frame_max_window_and_unit_variant_skips_objects(self) -> None:
        from operating.pg import ontology_reader as ordr

        sql = ordr.chunk_runs_sql("ontology.")
        self.assertNotIn("MAX(chunk_id) OVER ()", sql)
        self.assertIn("lag(chunk_id) OVER (ORDER BY chunk_id)", sql)
        self.assertIn("lead(chunk_id) OVER (ORDER BY chunk_id)", sql)

        unit_sql = ordr.chunk_runs_by_unit_sql("ontology.")
        self.assertNotIn("MAX(chunk_id) OVER ()", unit_sql)
        self.assertIn("LEFT JOIN biz.comms_units", unit_sql)
        self.assertIn("bool_or(bad)", unit_sql)
        self.assertNotIn("ontology.objects", unit_sql)
        self.assertNotIn("ontology.text_fields", unit_sql)

    def test_streaming_lag_lead_matches_cell_runs_on_all_edge_cases(self) -> None:
        """Verify the exact CTE semantics against SQLite 3.35+ on empty, single,
        contiguous, and multi-gap chunk id sequences."""
        from operating.pg.ontology_reader import cell_runs

        cte = (
            "WITH g AS ("
            "  SELECT chunk_id, chunk_id - lag(chunk_id) OVER (ORDER BY chunk_id) AS gap, "
            "  lead(chunk_id) OVER (ORDER BY chunk_id) AS next_id FROM fam"
            "), edges AS MATERIALIZED ("
            "  SELECT chunk_id, gap, next_id FROM g "
            "  WHERE gap IS NULL OR gap > 1 OR next_id IS NULL"
            ") "
            "SELECT e.chunk_id, e.gap, (SELECT MAX(chunk_id) FROM edges) AS last_id "
            "FROM edges e WHERE e.gap IS NULL OR e.gap > 1 "
            "ORDER BY e.gap DESC NULLS FIRST, e.chunk_id LIMIT ?"
        )
        cases = [
            ([], 10, None),
            ([42], 10, ((42, 42),)),
            ([10, 11, 12], 10, ((10, 12),)),
            ([10, 11, 20, 21, 50], 10, ((10, 11), (20, 21), (50, 50))),
            ([1, 2, 10, 11, 100, 101], 2, ((1, 11), (100, 101))),
        ]
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute("CREATE TABLE fam (chunk_id INTEGER PRIMARY KEY)")
        for ids, runs_limit, expected in cases:
            conn.execute("DELETE FROM fam")
            conn.executemany("INSERT INTO fam VALUES (?)", [(i,) for i in ids])
            rows = conn.execute(cte, (runs_limit,)).fetchall()
            self.assertEqual(cell_runs(rows, 0), expected, f"ids={ids}, limit={runs_limit}")

    def test_unit_sql_detects_null_and_unmapped_units_in_single_pass(self) -> None:
        """Verify LEFT JOIN + bad_n running sum flags any NULL or unmapped unit row."""
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute("CREATE TABLE text_chunks (chunk_id INTEGER PRIMARY KEY, unit INTEGER)")
        conn.execute("CREATE TABLE comms_units (unit INTEGER PRIMARY KEY, audience_key TEXT)")
        conn.execute("INSERT INTO comms_units VALUES (1, 'mail:a'), (2, 'teams:b')")

        # SQLite equivalent of chunk_runs_by_unit_sql (CAST(bad AS INT), MAX(bad) for bool_or)
        sql = (
            "WITH fam AS ("
            "  SELECT t.chunk_id, (t.unit IS NULL OR u.unit IS NULL) AS bad "
            "  FROM text_chunks t LEFT JOIN comms_units u ON u.unit = t.unit "
            "  WHERE ((u.audience_key >= ? AND u.audience_key < ?) OR u.audience_key = ? "
            "         OR t.unit IS NULL OR u.unit IS NULL)"
            "), g AS ("
            "  SELECT chunk_id, bad, "
            "  chunk_id - lag(chunk_id) OVER (ORDER BY chunk_id) AS gap, "
            "  lead(chunk_id) OVER (ORDER BY chunk_id) AS next_id, "
            "  sum(CAST(bad AS INTEGER)) OVER (ORDER BY chunk_id ROWS UNBOUNDED PRECEDING) AS bad_n "
            "  FROM fam"
            "), edges AS MATERIALIZED ("
            "  SELECT chunk_id, gap, next_id, bad FROM g "
            "  WHERE gap IS NULL OR gap > 1 OR next_id IS NULL OR (bad AND bad_n = 1)"
            ") "
            "SELECT e.chunk_id, e.gap, "
            "(SELECT MAX(chunk_id) FROM edges) AS last_id, "
            "(SELECT MAX(bad) FROM edges) AS any_bad "
            "FROM edges e WHERE e.gap IS NULL OR e.gap > 1 "
            "ORDER BY e.gap DESC NULLS FIRST, e.chunk_id LIMIT 64"
        )
        # Clean rows: any_bad is falsy
        conn.executemany("INSERT INTO text_chunks VALUES (?, ?)", [(10, 1), (11, 1), (12, 2)])
        rows_clean = conn.execute(sql, ("mail:", "mail;", "mail")).fetchall()
        self.assertEqual(rows_clean, [(10, None, 11, 0)])

        # NULL unit row in middle of contiguous range: any_bad is truthy
        conn.execute("INSERT INTO text_chunks VALUES (13, NULL)")
        rows_null = conn.execute(sql, ("mail:", "mail;", "mail")).fetchall()
        self.assertTrue(any(r[3] for r in rows_null), rows_null)

        # Unmapped unit row (unit=999 absent from comms_units): any_bad is truthy
        conn.execute("DELETE FROM text_chunks WHERE chunk_id = 13")
        conn.execute("INSERT INTO text_chunks VALUES (14, 999)")
        rows_unmapped = conn.execute(sql, ("mail:", "mail;", "mail")).fetchall()
        self.assertTrue(any(r[3] for r in rows_unmapped), rows_unmapped)

    def test_whole_chunk_runs_prefers_unit_sql_checks_metadata_and_falls_back_on_bad_unit(self) -> None:
        from operating import ontology_tools_traverse as tt

        executed: list[str] = []

        class _FakeCur:
            def __init__(self, unit_ready: bool, unit_rows=None, fallback_rows=None) -> None:
                self._unit_ready = unit_ready
                self._unit_rows = unit_rows if unit_rows is not None else [(10, None, 20, False)]
                self._fallback_rows = fallback_rows if fallback_rows is not None else [(10, None, 25)]
                self._last = ""

            def execute(self, sql: str, params=None) -> None:
                self._last = sql
                executed.append(sql)

            def fetchone(self):
                if "pg_trigger" in self._last:
                    return (self._unit_ready,)
                if "current_setting" in self._last:
                    return ("10000", "on", "on", "64MB")
                return (1,)

            def fetchall(self):
                if "LEFT JOIN biz.comms_units" in self._last:
                    return list(self._unit_rows)
                return list(self._fallback_rows)

        params = {"family": "mail", "low": "mail:", "high": "mail;", "runs": 64}

        # 1. Unit ready + clean rows -> uses unit SQL, verifies privilege & all 5 triggers
        executed.clear()
        got = tt._whole_chunk_runs(_FakeCur(True), params)
        self.assertEqual(tuple(got), ((10, 20),))
        meta_q = executed[0]
        self.assertIn("has_table_privilege('biz.comms_units', 'SELECT')", meta_q)
        self.assertIn("text_fields", meta_q)
        self.assertIn("t.tgenabled <> 'D'", meta_q)
        for trig in ("text_unit", "text_unit_moved", "text_units_new", "text_units_moved"):
            self.assertIn(trig, meta_q)
        self.assertTrue(any("LEFT JOIN biz.comms_units" in q for q in executed))
        self.assertFalse(any("JOIN ontology.text_fields" in q for q in executed))

        # 2. Unit ready, but any_bad=True -> falls back to chunk_runs_sql
        executed.clear()
        got_bad = tt._whole_chunk_runs(
            _FakeCur(True, unit_rows=[(10, None, 20, True)], fallback_rows=[(10, None, 25)]),
            params,
        )
        self.assertEqual(tuple(got_bad), ((10, 25),))
        self.assertTrue(any("LEFT JOIN biz.comms_units" in q for q in executed))
        self.assertTrue(any("JOIN ontology.text_fields" in q for q in executed))

        # 3. Unit not ready -> skips unit SQL and runs chunk_runs_sql directly
        executed.clear()
        got_fb = tt._whole_chunk_runs(_FakeCur(False, fallback_rows=[(10, None, 20)]), params)
        self.assertEqual(tuple(got_fb), ((10, 20),))
        self.assertTrue(any("JOIN ontology.text_fields" in q for q in executed))
        self.assertFalse(any("LEFT JOIN biz.comms_units" in q for q in executed))


class DeltaCapturesEarlyCloseTests(unittest.TestCase):
    def test_delta_run_closes_captures_before_mentions_stage(self) -> None:
        src = (ROOT / "ontology" / "delta.py").read_text(encoding="utf-8")
        idx_closure_done = src.index('report["seconds"]["closure_read"]')
        idx_captures_close = src.index("captures.close()", src.index("captures = Captures("))
        idx_mentions = src.index("mail_subset(state_dir")
        self.assertLess(idx_captures_close, idx_closure_done)
        self.assertLess(idx_captures_close, idx_mentions)


class ProactiveEngineTransientRetryTests(unittest.TestCase):
    def test_failure_cause_identifies_serialization_and_deadlock(self) -> None:
        from operating.proactive_engine_budget import _failure_cause

        for pg_err in ("SerializationFailure", "DeadlockDetected"):
            err = sqlite3.OperationalError(f"postgres: {pg_err}: transient conflict")
            self.assertEqual(_failure_cause(err), [f"postgres_{pg_err}"])


class SystemdUnitHardeningTests(unittest.TestCase):
    def test_proactive_inc_load_gate_and_quality_watch_resource_bounds(self) -> None:
        inc_conf = (
            ROOT / "deploy/systemd/host/plx-proactive-inc.service.d/zzz-box-protect-1129.conf"
        ).read_text(encoding="utf-8")
        self.assertIn("--max-load 15.5 --run-after 30", inc_conf)

        qw_svc = (ROOT / "deploy/systemd/plx-quality-watch.service").read_text(encoding="utf-8")
        self.assertIn("Slice=plx-bg.slice", qw_svc)
        self.assertIn("Nice=19", qw_svc)
        self.assertIn("IOSchedulingClass=idle", qw_svc)
        self.assertIn("CPUQuota=150%", qw_svc)


if __name__ == "__main__":
    unittest.main()
