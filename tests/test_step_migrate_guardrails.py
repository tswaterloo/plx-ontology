"""Tests for the step-migration preflight, timeout, held-key skip, and data-wipe
guardrails (ontology.step_migrate, operating.step_spark_runner, operating.pg.ontology_migrate)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from ontology import held_keys, input_guard, owner_links, step_migrate as sm
from ontology.schema import load_schema
from operating import step_spark_runner as runner
from operating.pg import ontology_migrate as om


class _FakePG:
    def __init__(self, *, in_recovery: bool = False, server_version: int = 170002):
        self.in_recovery = in_recovery
        self.info = mock.Mock(server_version=server_version)
        self.autocommit = False
        self.statements: list[str] = []
        self.committed = 0

    def execute(self, sql: str, params=()):
        self.statements.append(sql)
        res = mock.Mock()
        if "pg_is_in_recovery" in sql:
            res.fetchone.return_value = (self.in_recovery,)
        elif "server_version_num" in sql:
            res.fetchone.return_value = (str(self.info.server_version),)
        else:
            res.fetchone.return_value = (0,)
        return res

    def commit(self):
        self.committed += 1


class StepMigrateGuardrailsTests(unittest.TestCase):

    def test_with_owners_declares_rel_sage_ar_salesperson_and_guard_pins_hold(self):
        from ontology import step_layer_workers as slw
        schema = load_schema()
        declared = sm.STEPS["with_owners"].declared(schema)
        self.assertIn(owner_links.SALESPERSON, declared)
        self.assertLessEqual({"Person", owner_links.SALESPERSON, *owner_links.OWNERS}, declared)
        # Held-keys, input-guard, and step_layer_workers source digests must remain pinned!
        self.assertEqual(held_keys.source_digest(), held_keys.GUARD_DIGEST)
        self.assertEqual(input_guard.source_digest(), input_guard.GUARD_DIGEST)
        self.assertEqual(slw.source_digest(), slw.BUILD_LAYER_DIGEST)
        # Neither step_migrate.py nor step_spark_runner.py nor ontology_migrate.py is in step_code.json
        step_code = Path(__file__).resolve().parents[1] / "ontology" / "step_code.json"
        listed = step_code.read_text("utf-8")
        for path in ("ontology/step_migrate.py", "ontology/step_layer_workers.py",
                     "operating/step_spark_runner.py", "operating/pg/ontology_migrate.py"):
            self.assertNotIn(path, listed)

    def test_configure_pg_session_sets_timeouts_and_refuses_standby(self):
        pg = _FakePG(in_recovery=False, server_version=170002)
        with mock.patch.dict(os.environ, {"PLX_PG_TEMP_FILE_LIMIT": "64GB"}):
            sm._configure_pg_session(pg, allow_standby=False)
        self.assertIn("SET idle_in_transaction_session_timeout = 0", pg.statements)
        self.assertIn("SET statement_timeout = 0", pg.statements)
        self.assertIn("SET transaction_timeout = 0", pg.statements)
        self.assertIn("SET temp_file_limit = '64GB'", pg.statements)
        self.assertEqual(pg.committed, 1)

        standby = _FakePG(in_recovery=True)
        with self.assertRaisesRegex(RuntimeError, "step_migrate_refused_standby"):
            sm._configure_pg_session(standby, allow_standby=False)

        with mock.patch.dict(os.environ, {"PLX_PG_TEMP_FILE_LIMIT": "50GB; DROP TABLE x"}):
            with self.assertRaisesRegex(ValueError, "invalid_temp_file_limit"):
                sm._configure_pg_session(_FakePG(), allow_standby=True)

    def test_preflight_resources_enforces_disk_and_memory_floors(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out.sqlite"
            mem = Path(tmp) / "meminfo"
            mem.write_text("MemTotal:       65536000 kB\nMemAvailable:    8388608 kB\n")
            usage = mock.Mock(free=20 * 1024**3)
            with mock.patch.dict(os.environ, {"SQLITE_TMPDIR": tmp, "PLX_STEP_CONCURRENCY": "4"}), \
                    mock.patch("shutil.disk_usage", return_value=usage):
                with self.assertRaises(RuntimeError) as ctx:
                    sm.preflight_resources(out, "dbname=unused", meminfo=mem)
            msg = str(ctx.exception)
            self.assertIn("sqlite_tmp_low_disk", msg)
            self.assertIn("out_dir_low_disk", msg)
            self.assertIn("low_mem_available", msg)

            # With ample disk + concurrency=1 (or >= 12 GiB RAM), preflight passes
            mem.write_text("MemTotal:       65536000 kB\nMemAvailable:   20971520 kB\n")
            ok_usage = mock.Mock(free=300 * 1024**3)
            with mock.patch.dict(os.environ, {"SQLITE_TMPDIR": tmp, "PLX_STEP_CONCURRENCY": "4"}), \
                    mock.patch("shutil.disk_usage", return_value=ok_usage):
                info = sm.preflight_resources(out, "dbname=unused", meminfo=mem)
            self.assertEqual(info["errors"], [])

    def test_build_from_state_fails_fast_on_people_guard(self):
        from ontology import build_budget
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "steps.sqlite"
            with mock.patch.object(build_budget, "people_guard",
                                   return_value="excluded_people_missing"):
                with self.assertRaisesRegex(RuntimeError, "people_guard_failed:excluded_people_missing"):
                    sm.build_from_state({"steps": {"run": {}}}, load_schema(),
                                        Path(tmp), out, dsn="dbname=unused")

    def test_check_apply_step_wipe_catches_prefix_and_link_type_drops(self):
        with tempfile.TemporaryDirectory() as tmp:
            layer = Path(tmp) / "layer.sqlite"
            conn = sqlite3.connect(layer)
            conn.execute("CREATE TABLE link_rows (link_id TEXT, link_type TEXT, from_object TEXT)")
            # owner: still has 50 MCTask.assigned_to links, but 0 SalesOrder.sales_rep links!
            # formula: has 0 links total!
            conn.executemany(
                "INSERT INTO link_rows VALUES (?, ?, ?)",
                [(f"owner:t:{i}", "MCTask.assigned_to", f"MCTask:{i}") for i in range(50)],
            )
            conn.commit()
            conn.close()

            owned = [
                {"prefix": "formula:", "end": sm.prefix_end("formula:"), "from": None},
                {"prefix": "owner:", "end": sm.prefix_end("owner:"), "from": None},
            ]

            class _FakeCur:
                def __init__(self):
                    self._last = None

                def execute(self, sql, params=()):
                    if "GROUP BY link_type" in sql:
                        self._last = [("MCTask.assigned_to", 50), ("SalesOrder.sales_rep", 22977)]
                    elif "formula:" in params:
                        self._last = (30642,)
                    else:
                        self._last = (23027,)

                def fetchone(self):
                    return self._last

                def fetchall(self):
                    return self._last

            with mock.patch("ontology.pg_byte_order.key_collate", return_value=""):
                with self.assertRaises(om.Refused) as ctx:
                    om._check_apply_step_wipe(_FakeCur(), layer, owned)
            msg = str(ctx.exception)
            self.assertIn("prefix:formula::pg=30642", msg)
            self.assertIn("link_type:owner:SalesOrder.sales_rep:pg=22977", msg)

    def test_spark_runner_uses_clean_projector_and_copies_formula_texts(self):
        src = Path(runner.__file__).read_text("utf-8")
        self.assertIn("build_steps._CleanProjector(sm._projector(new, srcs, None))", src)
        self.assertIn('formula_texts="with_formula_lines" in run', src)


if __name__ == "__main__":
    unittest.main()
