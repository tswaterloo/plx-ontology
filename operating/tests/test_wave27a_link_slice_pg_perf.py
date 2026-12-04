"""Wave 27A tests: single-pass ``link_slice_sql`` parity + planner fix, deterministic
``link_marks`` statement-trigger counter (migration 0108), duplicate ``written_xid`` index
drops, cursor-aware ``ontology.applied_owned`` retention pruner, and ``biz.record_links``
anti-join cleanup.

Evidence label: ``isolated-fixture`` (throwaway Postgres via ``pg_testdb``).
"""
from __future__ import annotations

import io
import inspect
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

import psycopg

from operating.pg import chunked, generic_records, link_marks, maintenance, ontology_reader
from operating.tests import pg_testdb
from operating.tests.test_pg_schema_migrate import MIGRATIONS

ROOT = Path(__file__).resolve().parents[2]
MIG_0108 = ROOT / "operating/pg/migrations/0108_link_marks_deterministic_counter.sql"

INSERT_LINK = (
    "INSERT INTO ontology.link_rows (link_id, link_type, from_object, to_object, tier, "
    "binding_kind, why_not, markings, recorded_at, reason, evidence_id, ek, slots, "
    "evidence_handles, superseded_at) VALUES (%s, %s, %s, %s, %s, 'key', '', %s, "
    "'2026-01-01', 'r', %s, %s, %s, %s, %s)"
)


def _reference_link_slice_sql(where: str = "TRUE") -> str:
    """Reference generic composed link slice query (authoritative semantics)."""
    end = ontology_reader._LINK_END
    return (
        "SELECT name, markings, gated, MAX(until) FROM ("
        f"SELECT l.link_type AS name, l.markings, NULL::text AS gated, {end} AS until "
        f"FROM ontology.link_rows l WHERE {where} GROUP BY 1, 2 "
        "UNION ALL "
        "SELECT l.link_type, l.markings, ontology.sq_l9_gated(%(schemes)s::text[], "
        "coalesce(l.evidence_handles, ontology.link_text(l.evidence_id, l.slots, 1, l.ek))), "
        f"{end} FROM ontology.link_rows l "
        f"WHERE (l.evidence_id IS NOT NULL OR l.evidence_handles IS NOT NULL) AND ({where}) "
        "GROUP BY 1, 2, 3) r GROUP BY 1, 2, 3"
    )


class LinkSliceSinglePassTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db_name, self.dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, self.db_name)
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            for mig in MIGRATIONS:
                pg.execute(mig.read_text(encoding="utf-8"))
            # Populate link_texts & link_skeletons with realistic scale so planner picks PK probes
            texts = {
                9001: "graph-mail://m/1",
                9002: "api://public.x/1",
                9003: 'graph-mail://q"x',
                9004: "sharepoint://s/2",
                9005: "teams-chat://c/3",
            }
            with pg.cursor() as cur:
                cur.executemany(
                    "INSERT INTO ontology.link_texts (id, text) VALUES (%s, %s)",
                    list(texts.items()),
                )
                cur.execute(
                    "INSERT INTO ontology.link_texts (id, text) "
                    "SELECT g, 'api://filler.table/' || repeat('x', 80) || g::text "
                    "FROM generate_series(10000, 25000) g"
                )
            skeletons = {
                9101: '["%s","%s"]',
                9102: '["sharepoint://lit/9","%s"]',
                9103: '{"a":"%s"}',
                9104: '["100%% api://p","%s"]',
                9105: '["x\\u0041","%s"]',
                9106: '["%s"]',
            }
            with pg.cursor() as cur:
                cur.executemany(
                    "INSERT INTO ontology.link_skeletons (id, text) VALUES (%s, %s)",
                    list(skeletons.items()),
                )
                cur.execute(
                    "INSERT INTO ontology.link_skeletons (id, text) "
                    "SELECT g, '[\"api://skel/' || repeat('y', 120) || g::text || '\",\"%s\"]' "
                    "FROM generate_series(10000, 15000) g"
                )
            rows = [
                # Packed plain rows (slots + skeleton literal + percent escape)
                ("L01", "A.b", "O:1", "O:2", "T1", '["m1"]', 9101, 2, [9001, 9002], None, None),
                ("L02", "A.b", "O:1", "O:3", "T1", '["m1"]', 9102, 1, [9004], None, "2026-01-02T00:00:00Z"),
                # Odd slot text (contains quote)
                ("L03", "A.b", "O:2", "O:3", "T1", '["m2"]', 9101, 2, [9003, 9004], None, None),
                # Odd skeletons (non-array, backslash escape, hole mismatch)
                ("L04", "C.d", "O:3", "O:4", "T1", '["m3"]', 9103, 1, [9005], None, None),
                ("L05", "C.d", "O:4", "O:5", "T1", '["m3"]', 9104, 1, [9001], None, "2025-05-05"),
                ("L06", "C.d", "O:5", "O:6", "T1", '["m4"]', 9105, 1, [9004], None, None),
                ("L07", "C.d", "O:6", "O:1", "T1", '["m4"]', 9106, 2, [9002, 9005], None, None),
                # Unpacked rows: gated, non-gated, unicode backslash escape, empty, invalid JSON, multi-gated
                ("L08", "E.f", "O:1", "O:7", "T1", '["m5"]', None, 0, [], '["graph-mail://p/7"]', "not a time"),
                ("L09", "E.f", "O:7", "O:8", "T1", '["m5"]', None, 0, [], '["api://public/9"]', "2026-03-01T12:00:00Z"),
                ("L10", "E.f", "O:8", "O:9", "T1", '["m6"]', None, 0, [], r'["graph-mail\u003a//esc/10"]', None),
                ("L11", "E.f", "O:9", "O:1", "T1", '["m6"]', None, 0, [], '[]', "2026-02-01"),
                ("L12", "E.f", "O:2", "O:2", "T1", '["m7"]', None, 0, [], 'not-json', "2026-02-02"),
                ("L13", "A.b", "O:1", "O:9", "T1", '["m1"]', None, 0, [], '["graph-mail://m/1","sharepoint://s/9"]', "2026-04-01"),
                ("L14", "E.f", "O:3", "O:8", "T1", '["m8"]', 9101, 2, [9004, 9005, 9001], None, None),
            ]
            for r in rows:
                pg.execute(INSERT_LINK, r)
            pg.execute("ANALYZE ontology.link_rows")
            pg.execute("ANALYZE ontology.link_skeletons")
            pg.execute("ANALYZE ontology.link_texts")

    def test_exact_folded_parity_across_all_modes(self) -> None:
        from operating import ontology_tools_traverse as tt

        schemes = sorted(tt.GATED_SCHEMES)
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            odd_texts = pg.execute(
                ontology_reader.LINK_ODD_SQL, {"cap": ontology_reader.LINK_ODD_CAP + 1}
            ).fetchone()[0] or []
            odd = list(
                pg.execute(ontology_reader.LINK_ODD_ROWS_SQL, {"texts": odd_texts}).fetchone()[0] or []
            )

            # 1. Full slice
            got_full = tt._folded_slices(
                pg.execute(ontology_reader.link_slice_sql(), {"schemes": schemes, "odd": odd}).fetchall()
            )
            ref_full = tt._folded_slices(
                pg.execute(_reference_link_slice_sql("TRUE"), {"schemes": schemes}).fetchall()
            )
            self.assertEqual(got_full, ref_full)

            # 2. Ranged slices (multiple sub-ranges including open ends)
            for lo, hi in [(None, "L05"), ("L05", "L11"), ("L11", None), ("L02", "L13")]:
                got_r = tt._folded_slices(
                    pg.execute(
                        ontology_reader.link_slice_sql(ranged=True),
                        {"schemes": schemes, "odd": odd, "lo": lo, "hi": hi},
                    ).fetchall()
                )
                ref_r = tt._folded_slices(
                    pg.execute(
                        _reference_link_slice_sql(
                            '(%(lo)s::text IS NULL OR l.link_id COLLATE "C" >= %(lo)s) '
                            'AND (%(hi)s::text IS NULL OR l.link_id COLLATE "C" < %(hi)s)'
                        ),
                        {"schemes": schemes, "lo": lo, "hi": hi},
                    ).fetchall()
                )
                self.assertEqual(got_r, ref_r, (lo, hi))

            # 3. Owned slice
            owned = ["O:1", "O:2", "O:8"]
            got_o = tt._folded_slices(
                pg.execute(
                    ontology_reader.link_slice_sql(owned=True),
                    {"schemes": schemes, "odd": odd, "owned": owned},
                ).fetchall()
            )
            ref_o = tt._folded_slices(
                pg.execute(
                    _reference_link_slice_sql(
                        "l.from_object = ANY(%(owned)s::text[]) OR l.to_object = ANY(%(owned)s::text[])"
                    ),
                    {"schemes": schemes, "owned": owned},
                ).fetchall()
            )
            self.assertEqual(got_o, ref_o)

            # 4. Typed slice (every link_type)
            for name in ("A.b", "C.d", "E.f"):
                got_t = tt._folded_slices(
                    pg.execute(
                        ontology_reader.link_slice_sql(typed=True),
                        {"schemes": schemes, "odd": odd, "name": name},
                    ).fetchall()
                )
                ref_t = tt._folded_slices(
                    pg.execute(
                        _reference_link_slice_sql("l.link_type = %(name)s"),
                        {"schemes": schemes, "name": name},
                    ).fetchall()
                )
                self.assertEqual(got_t, ref_t, name)

            # 5. Empty schemes edge case
            got_empty = tt._folded_slices(
                pg.execute(ontology_reader.link_slice_sql(), {"schemes": [], "odd": odd}).fetchall()
            )
            ref_empty = tt._folded_slices(
                pg.execute(_reference_link_slice_sql("TRUE"), {"schemes": []}).fetchall()
            )
            self.assertEqual(got_empty, ref_empty)

    def test_slice_rows_never_disables_nestloop_or_sort_and_uses_pk_probes(self) -> None:
        from operating import ontology_tools_traverse as tt

        src = inspect.getsource(ontology_reader.PgStoreReader.slice_rows)
        self.assertNotIn("SET LOCAL enable_nestloop", src)
        self.assertNotIn("SET LOCAL enable_sort", src)

        schemes = sorted(tt.GATED_SCHEMES)
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            plan = "\n".join(
                r[0]
                for r in pg.execute(
                    "EXPLAIN " + ontology_reader.link_slice_sql(ranged=True),
                    {"schemes": schemes, "odd": [], "lo": "L01", "hi": "L15"},
                ).fetchall()
            )
        self.assertIn("CTE base", plan)
        self.assertIn("CTE skel", plan)
        self.assertIn("CTE packed", plan)
        self.assertNotIn("Seq Scan on link_texts", plan)
        self.assertNotIn("Seq Scan on link_skeletons", plan)


class DeterministicLinkMarksTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db_name, self.dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, self.db_name)
        facts_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, facts_dir, True)
        self.enterContext(mock.patch.dict(os.environ, {"PLX_PG_FACTS_DIR": facts_dir}))
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            for mig in MIGRATIONS:
                pg.execute(mig.read_text(encoding="utf-8"))
            pg.execute(INSERT_LINK, ("L1", "A.b", "a", "b", "T1", '["m1"]', None, 0, [], '["graph-mail://m/1"]', None))

    def test_mvcc_consistency_during_delta_and_rollback_and_copy(self) -> None:
        from operating import ontology_tools_traverse as tt

        schemes = sorted(tt.GATED_SCHEMES)
        out = link_marks.refresh(self.dsn, workers=2, log=io.StringIO(), settle=0)
        self.assertTrue(out["readers_use_it"], out)

        with psycopg.connect(self.dsn, autocommit=True) as reader_conn:
            # 1. Start a delta layer transaction, write to link_rows (bumping write_seq)
            with psycopg.connect(self.dsn) as delta:
                with delta.cursor() as cur:
                    cur.execute(f"SELECT pg_advisory_xact_lock({link_marks.WRITERS_LOCK})")
                    start = link_marks.layer_start(cur)
                    self.assertTrue(start["current"])
                    cur.execute("CREATE TEMP TABLE owned (object_id text PRIMARY KEY) ON COMMIT DROP")
                    cur.execute("INSERT INTO owned VALUES ('a2')")
                    cur.execute(
                        INSERT_LINK,
                        ("L2", "A.b", "a2", "b", "T1", '["m2"]', None, 0, [], '["sharepoint://s/2"]', None),
                    )
                    # While delta is STILL UNCOMMITTED, concurrent API reader MUST still see vouched=True!
                    self.assertTrue(
                        reader_conn.execute(
                            "SELECT ontology.link_marks_vouched(%s::text[])", (schemes,)
                        ).fetchone()[0],
                        "concurrent reader must not see transient un-vouched window mid-delta",
                    )
                    cur.execute(
                        "INSERT INTO ontology.load_state (name, value, updated_at) "
                        "VALUES ('delta:d1', '{}', now() + interval '1 hour')"
                    )
                    link_marks.fold_layer(cur, start)
                delta.commit()

            # Immediately after commit (ZERO pgstat flush / ZERO sleep), reader sees vouched=True!
            self.assertTrue(
                reader_conn.execute(
                    "SELECT ontology.link_marks_vouched(%s::text[])", (schemes,)
                ).fetchone()[0]
            )

            # 2. A rolled-back external write MUST NOT un-vouch link_marks
            with psycopg.connect(self.dsn) as aborted:
                aborted.execute(
                    INSERT_LINK,
                    ("L_ABORT", "A.b", "x", "y", "T1", '["m9"]', None, 0, [], "[]", None),
                )
                aborted.rollback()
            self.assertTrue(
                reader_conn.execute(
                    "SELECT ontology.link_marks_vouched(%s::text[])", (schemes,)
                ).fetchone()[0]
            )

            # 3. COPY FROM STDIN outside a layer immediately un-vouches (0ms, no pgstat flush!)
            with psycopg.connect(self.dsn, autocommit=True) as writer:
                with writer.cursor().copy(
                    "COPY ontology.link_rows (link_id, link_type, from_object, to_object, tier, "
                    "binding_kind, why_not, markings, recorded_at, reason, evidence_handles) FROM STDIN"
                ) as cp:
                    cp.write_row(("L_COPY", "A.b", "x", "y", "T1", "key", "", '["cp"]', "2026-01-01", "r", "[]"))
            self.assertFalse(
                reader_conn.execute(
                    "SELECT ontology.link_marks_vouched(%s::text[])", (schemes,)
                ).fetchone()[0]
            )

    def test_migration_0108_carries_already_vouched_state_without_nonconcurrent_drops(self) -> None:
        from operating import ontology_tools_traverse as tt

        schemes = sorted(tt.GATED_SCHEMES)
        sql_text = MIG_0108.read_text(encoding="utf-8")
        # P0 #2: never alter ontology.link_marks_state (AB-BA deadlock) and never run
        # non-concurrent DROP INDEX inside a transactional migration.
        non_comment = "\n".join(
            line for line in sql_text.splitlines() if not line.lstrip().startswith("--")
        )
        self.assertNotIn("ALTER TABLE", non_comment.upper())
        self.assertNotIn("DROP INDEX", non_comment.upper())
        self.assertIn("pg_advisory_xact_lock(hashtext('ontology_delta'))", non_comment)
        self.assertIn("SET LOCAL lock_timeout = '30s'", non_comment)

        name, dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, name)
        with psycopg.connect(dsn, autocommit=True) as pg:
            # Apply all migrations BEFORE 0108
            for mig in MIGRATIONS:
                if mig.name.startswith("0108"):
                    continue
                pg.execute(mig.read_text(encoding="utf-8"))
            pg.execute("SELECT pg_stat_force_next_flush()")
            pg.execute(INSERT_LINK, ("L1", "A.b", "a", "b", "T1", '["m1"]', None, 0, [], "[]", None))

        # Refresh under pre-0108 pgstat counter so link_marks is kept & vouched
        out = link_marks.refresh(dsn, workers=2, log=io.StringIO(), settle=0)
        self.assertTrue(out["readers_use_it"], out)

        with psycopg.connect(dsn, autocommit=True) as pg:
            old_counter = pg.execute("SELECT counter FROM ontology.link_marks_state").fetchone()[0]
            self.assertFalse(old_counter.startswith("det:"))
            # Apply 0108 inside a transaction (just like migrate.py)
            with pg.transaction():
                pg.execute(sql_text)
            # Vouched seamlessly without rebuilding!
            self.assertTrue(
                pg.execute("SELECT ontology.link_marks_vouched(%s::text[])", (schemes,)).fetchone()[0]
            )
            new_counter = pg.execute("SELECT counter FROM ontology.link_marks_state").fetchone()[0]
            self.assertTrue(new_counter.startswith("det:"), new_counter)
            slot_count = pg.execute("SELECT count(*) FROM ontology.link_marks_write_slots").fetchone()[0]
            self.assertEqual(slot_count, 64)

    def test_sharded_64_slots_aggregation_and_fail_closed_under_64_rows(self) -> None:
        from operating import ontology_tools_traverse as tt

        schemes = sorted(tt.GATED_SCHEMES)
        out = link_marks.refresh(self.dsn, workers=2, log=io.StringIO(), settle=0)
        self.assertTrue(out["readers_use_it"], out)

        with psycopg.connect(self.dsn, autocommit=True) as pg:
            self.assertEqual(
                pg.execute("SELECT count(*) FROM ontology.link_marks_write_slots").fetchone()[0], 64
            )
            before = pg.execute("SELECT ontology.link_marks_counter()").fetchone()[0]
            before_sum = int(before.rsplit("|", 1)[1])

            # Concurrent-style increments across distinct slots aggregate into sum(write_seq)
            pg.execute("UPDATE ontology.link_marks_write_slots SET write_seq = write_seq + 3 WHERE slot = 0")
            pg.execute("UPDATE ontology.link_marks_write_slots SET write_seq = write_seq + 5 WHERE slot = 17")
            pg.execute("UPDATE ontology.link_marks_write_slots SET write_seq = write_seq + 7 WHERE slot = 63")
            after = pg.execute("SELECT ontology.link_marks_counter()").fetchone()[0]
            after_sum = int(after.rsplit("|", 1)[1])
            self.assertEqual(after_sum, before_sum + 15)
            self.assertFalse(
                pg.execute("SELECT ontology.link_marks_vouched(%s::text[])", (schemes,)).fetchone()[0]
            )

            # Fail closed when < 64 slots exist
            out2 = link_marks.refresh(self.dsn, workers=2, log=io.StringIO(), settle=0)
            self.assertTrue(out2["readers_use_it"], out2)
            pg.execute("DELETE FROM ontology.link_marks_write_slots WHERE slot = 63")
            self.assertIsNone(pg.execute("SELECT ontology.link_marks_counter()").fetchone()[0])
            self.assertFalse(
                pg.execute("SELECT ontology.link_marks_vouched(%s::text[])", (schemes,)).fetchone()[0]
            )
            # Restoring slot 63 restores deterministic counting
            pg.execute("INSERT INTO ontology.link_marks_write_slots (slot, write_seq) VALUES (63, 0)")
            self.assertIsNotNone(pg.execute("SELECT ontology.link_marks_counter()").fetchone()[0])

    def test_undo_drops_triggers_and_write_slots_cleanly_so_later_writes_succeed(self) -> None:
        link_marks.undo(self.dsn)
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            self.assertIsNone(
                pg.execute("SELECT to_regclass('ontology.link_marks_write_slots')").fetchone()[0]
            )
            pg.execute(INSERT_LINK, ("L_AFTER_UNDO", "A.b", "a", "b", "T1", '["m1"]', None, 0, [], "[]", None))
            cnt = pg.execute("SELECT count(*) FROM ontology.link_rows WHERE link_id = 'L_AFTER_UNDO'").fetchone()[0]
            self.assertEqual(cnt, 1)


class AppliedOwnedPrunerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db_name, self.dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, self.db_name)
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            pg.execute("CREATE SCHEMA ontology")
            pg.execute("CREATE TABLE ontology.applied_owned (seq bigserial PRIMARY KEY, layer text NOT NULL, object_id text NOT NULL)")
            pg.execute("CREATE INDEX applied_owned_layer_idx ON ontology.applied_owned (layer)")
            pg.execute("CREATE TABLE ontology.store_meta (key text PRIMARY KEY, value text NOT NULL)")
            pg.execute("CREATE TABLE ontology.load_state (name text PRIMARY KEY, value jsonb NOT NULL DEFAULT '{}'::jsonb, updated_at timestamptz NOT NULL DEFAULT now())")
            # Insert 100 rows across 10 layers (10 rows each: layer-1 = seq 1..10, ..., layer-10 = seq 91..100)
            for layer_i in range(1, 11):
                layer_name = f"layer-{layer_i:02d}.sqlite"
                age_hours = (11 - layer_i) * 12  # layer-10 is 12h old, layer-07 is 48h, layer-01 is 120h
                pg.execute(
                    "INSERT INTO ontology.load_state (name, value, updated_at) "
                    "VALUES (%s, '{}'::jsonb, now() - make_interval(hours => %s))",
                    (f"delta:{layer_name}", age_hours),
                )
                for row_j in range(10):
                    pg.execute(
                        "INSERT INTO ontology.applied_owned (layer, object_id) VALUES (%s, %s)",
                        (layer_name, f"Email:e:{layer_i}:{row_j}"),
                    )

    def _set_cursors(self, pg, **cursors: int) -> None:
        pg.execute("DELETE FROM ontology.store_meta")
        for key, through in cursors.items():
            pg.execute(
                "INSERT INTO ontology.store_meta (key, value) VALUES (%s, %s)",
                (key, json.dumps({"through": through})),
            )

    def test_fails_closed_when_cursors_missing_or_invalid(self) -> None:
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            # No cursors -> refuses to prune
            res = maintenance.prune_applied_owned(pg, safety_margin_rows=5, retention_hours=0, check_wal_budget=False)
            self.assertEqual(res["status"], "no_cursors")
            self.assertEqual(res["deleted"], 0)
            self.assertEqual(pg.execute("SELECT count(*) FROM ontology.applied_owned").fetchone()[0], 100)

            # Malformed whole_steps cursor -> refuses to prune
            pg.execute("INSERT INTO ontology.store_meta VALUES ('whole_steps', '{bad json')")
            res = maintenance.prune_applied_owned(pg, safety_margin_rows=5, retention_hours=0, check_wal_budget=False)
            self.assertEqual(res["status"], "invalid_cursor")
            self.assertEqual(res["invalid_cursors"], ["whole_steps"])
            self.assertEqual(res["deleted"], 0)

            # Non-integer through -> refuses to prune
            pg.execute("UPDATE ontology.store_meta SET value = '{\"through\": \"50\"}' WHERE key = 'whole_steps'")
            res = maintenance.prune_applied_owned(pg, safety_margin_rows=5, retention_hours=0, check_wal_budget=False)
            self.assertEqual(res["status"], "invalid_cursor")
            self.assertEqual(res["deleted"], 0)
            self.assertEqual(pg.execute("SELECT count(*) FROM ontology.applied_owned").fetchone()[0], 100)

            # Missing core whole_steps cursor (only sub-cursor present) -> fails closed
            self._set_cursors(pg, **{"whole_steps:with_people": 90})
            res = maintenance.prune_applied_owned(pg, safety_margin_rows=5, retention_hours=0, check_wal_budget=False)
            self.assertEqual(res["status"], "missing_core_cursors")
            self.assertEqual(res["missing_core_cursors"], ["whole_steps"])
            self.assertEqual(res["deleted"], 0)

            # migration_in_progress in store_meta -> fails closed even when cursors are valid
            self._set_cursors(pg, whole_steps=90)
            pg.execute("INSERT INTO ontology.store_meta VALUES ('migration_in_progress', '{\"key\":\"m1\"}')")
            res = maintenance.prune_applied_owned(pg, safety_margin_rows=5, retention_hours=0, check_wal_budget=False)
            self.assertEqual(res["status"], "migration_in_progress")
            self.assertEqual(res["deleted"], 0)
            pg.execute("DELETE FROM ontology.store_meta WHERE key = 'migration_in_progress'")

            # Huge non-cursor store_meta row (>64 KB) is filtered in SQL and ignored cleanly
            pg.execute(
                "INSERT INTO ontology.store_meta VALUES ('source_condition_unmet', %s)",
                ('{"blob":"' + ("x" * 100_000) + '"}',),
            )
            cursors, invalid = maintenance.applied_owned_cursors(pg)
            self.assertEqual(cursors, {"whole_steps": 90})
            self.assertEqual(invalid, [])

            # Missing ontology.load_state when retention_hours > 0 -> fails closed
            pg.execute("DROP TABLE ontology.load_state")
            res = maintenance.prune_applied_owned(pg, safety_margin_rows=5, retention_hours=48.0, check_wal_budget=False)
            self.assertEqual(res["status"], "missing_load_state")
            self.assertEqual(res["deleted"], 0)
            self.assertEqual(pg.execute("SELECT count(*) FROM ontology.applied_owned").fetchone()[0], 100)

    def test_refuses_open_outer_transaction_and_job_sets_bounded_statement_timeout(self) -> None:
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            self._set_cursors(pg, whole_steps=60)
            job = maintenance.applied_owned_prune(pg, run="t27a_to")
            self.assertEqual(len(job.slices), 1)
            self.assertEqual(job.slices[0].statement_seconds, 30)

        # Non-autocommit connection with an already-open transaction MUST be rejected
        with psycopg.connect(self.dsn, autocommit=False) as open_tx:
            open_tx.execute("SELECT 1")  # puts connection into INTRANS
            with self.assertRaisesRegex(RuntimeError, "applied_owned_prune_open_tx"):
                maintenance.prune_applied_owned(
                    open_tx, safety_margin_rows=5, retention_hours=0, check_wal_budget=False
                )
            open_tx.rollback()

    def test_respects_min_cursor_safety_margin_retention_window_and_batches(self) -> None:
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            # 4 cursors: slowest is whole_steps at 60, others at 85..95
            self._set_cursors(
                pg,
                whole_steps=60,
                **{
                    "whole_steps:with_people": 85,
                    "whole_steps:people_directory": 90,
                    "whole_steps:sender_parties": 95,
                },
            )
            # Retention 48h keeps layer-08 (36h, seq 71..80), layer-09 (24h, 81..90), layer-10 (12h, 91..100).
            # Slowest cursor is 60; margin 15 -> cutoff = min(60-15=45, 100-15=85, 71-1=70) = 45.
            dry = maintenance.prune_applied_owned(
                pg, safety_margin_rows=15, retention_hours=48.0, batch_size=10,
                max_delete_rows=25, dry_run=True, check_wal_budget=False,
            )
            self.assertEqual(dry["status"], "dry_run")
            self.assertEqual(dry["cutoff_seq"], 45)
            self.assertEqual(dry["eligible"], 45)
            self.assertEqual(dry["deleted"], 0)
            self.assertTrue(dry["capped"])

            # First real run capped at 25 rows in batches of 10 -> 3 batches (10+10+5), 25 deleted
            run1 = maintenance.prune_applied_owned(
                pg, safety_margin_rows=15, retention_hours=48.0, batch_size=10,
                max_delete_rows=25, check_wal_budget=False,
            )
            self.assertEqual(run1["status"], "pruned")
            self.assertEqual(run1["deleted"], 25)
            self.assertEqual(run1["batches"], 3)
            self.assertTrue(run1["capped"])
            self.assertEqual(pg.execute("SELECT min(seq), max(seq) FROM ontology.applied_owned").fetchone(), (26, 100))

            # Second run deletes remaining 20 rows (seq 26..45), never touching seq >= 46
            run2 = maintenance.prune_applied_owned(
                pg, safety_margin_rows=15, retention_hours=48.0, batch_size=10,
                max_delete_rows=50, check_wal_budget=False,
            )
            self.assertEqual(run2["status"], "pruned")
            self.assertEqual(run2["deleted"], 20)
            self.assertFalse(run2["capped"])
            self.assertEqual(pg.execute("SELECT min(seq), max(seq) FROM ontology.applied_owned").fetchone(), (46, 100))

            # Now advance all cursors to 100 with margin=0, retention_hours=48h:
            # recent layers (<=48h: layer-08 seq 71..80, layer-09, layer-10) MUST be preserved!
            self._set_cursors(pg, whole_steps=100)
            run3 = maintenance.prune_applied_owned(
                pg, safety_margin_rows=0, retention_hours=48.0, batch_size=20,
                max_delete_rows=100, check_wal_budget=False,
            )
            self.assertEqual(run3["cutoff_seq"], 70)
            self.assertEqual(run3["deleted"], 25)  # seq 46..70
            self.assertEqual(pg.execute("SELECT min(seq), max(seq) FROM ontology.applied_owned").fetchone(), (71, 100))

            # Even with retention_hours=0 and safety_margin_rows=0, max(seq) (100) is NEVER deleted!
            run4 = maintenance.prune_applied_owned(
                pg, safety_margin_rows=0, retention_hours=0.0, batch_size=50,
                max_delete_rows=100, check_wal_budget=False,
            )
            self.assertEqual(run4["cutoff_seq"], 99)
            self.assertEqual(pg.execute("SELECT min(seq), max(seq) FROM ontology.applied_owned").fetchone(), (100, 100))

    def test_chunked_job_factory_runs_cleanly(self) -> None:
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            self._set_cursors(pg, whole_steps=60)
            job = maintenance.applied_owned_prune(
                pg, run="t27a", safety_margin_rows="10", retention_hours="0",
                batch_size="20", max_delete_rows="100", vacuum="0",
            )
        with mock.patch.object(maintenance.wal_budget.Budget, "wait", return_value=None):
            out = chunked.run(self.dsn, job, workers=1, log=io.StringIO())
        self.assertEqual(out["state"], "done")
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            self.assertEqual(pg.execute("SELECT min(seq), max(seq) FROM ontology.applied_owned").fetchone(), (51, 100))


class RecordLinksAntiJoinTests(unittest.TestCase):
    def test_dead_links_removes_duplicate_link_type_predicate_and_forces_custom_plan(self) -> None:
        src = inspect.getsource(generic_records._dead_links)
        self.assertNotIn("r.link_type = l.link_type", src)
        self.assertIn("SET plan_cache_mode = force_custom_plan", src)

    def test_dead_links_detects_missing_superseded_and_tier_changed_links(self) -> None:
        db_name, dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, db_name)
        with psycopg.connect(dsn, autocommit=True) as pg:
            for mig in MIGRATIONS:
                pg.execute(mig.read_text(encoding="utf-8"))
            pg.execute("CREATE SCHEMA IF NOT EXISTS biz")
            pg.execute(
                "CREATE TABLE biz.record_links ("
                "from_id text NOT NULL, link_type text NOT NULL, to_id text NOT NULL, tier text NOT NULL)"
            )
            # Live link in ontology.link_rows
            pg.execute(INSERT_LINK, ("L1", "A.b", "O:1", "O:2", "verified", '["m"]', None, 0, [], "[]", None))
            # Superseded link in ontology.link_rows
            pg.execute(INSERT_LINK, ("L2", "A.b", "O:1", "O:3", "verified", '["m"]', None, 0, [], "[]", "2026-01-05"))
            # Tier-changed link in ontology.link_rows
            pg.execute(INSERT_LINK, ("L3", "A.b", "O:1", "O:4", "inferred", '["m"]', None, 0, [], "[]", None))
            with pg.cursor() as cur:
                cur.executemany(
                    "INSERT INTO biz.record_links (from_id, link_type, to_id, tier) VALUES (%s, %s, %s, %s)",
                    [
                        ("O:1", "A.b", "O:2", "verified"),   # still live -> NOT dead
                        ("O:1", "A.b", "O:3", "verified"),   # superseded -> DEAD
                        ("O:1", "A.b", "O:4", "verified"),   # tier changed -> DEAD
                        ("O:1", "A.b", "O:5", "verified"),   # deleted -> DEAD
                    ],
                )
        dead = sorted(generic_records._dead_links(dsn, "biz", workers=2, sweep=True))
        self.assertEqual(
            dead,
            [
                ("O:1", "A.b", "O:3"),
                ("O:1", "A.b", "O:4"),
                ("O:1", "A.b", "O:5"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
