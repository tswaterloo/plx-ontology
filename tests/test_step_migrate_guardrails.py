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
                    om._wipe_guard(om._check_apply_step_wipe(_FakeCur(), layer, owned),
                                   False, {})
            msg = str(ctx.exception)
            self.assertIn("prefix:formula::pg=30642", msg)
            self.assertIn("link_type:owner:SalesOrder.sales_rep:pg=22977", msg)

    def test_spark_runner_uses_clean_projector_and_copies_formula_texts(self):
        src = Path(runner.__file__).read_text("utf-8")
        self.assertIn("build_steps._CleanProjector(sm._projector(new, srcs, None))", src)
        self.assertIn('formula_texts="with_formula_lines" in run', src)

    def test_check_apply_step_wipe_catches_partial_drops_past_the_margin(self):
        with tempfile.TemporaryDirectory() as tmp:
            layer = Path(tmp) / "layer.sqlite"
            conn = sqlite3.connect(layer)
            conn.execute("CREATE TABLE link_rows (link_id TEXT, link_type TEXT, from_object TEXT)")
            # mention: has 800 Email + 100 Attachment (900 total vs 5000 PG = 18% < 50%)
            rows = [(f"mention:e:{i}", "Email.mentions_sales_order", f"Email:{i}") for i in range(800)]
            rows += [(f"mention:a:{i}", "Attachment.mentions_sales_order", f"Attachment:{i}") for i in range(100)]
            conn.executemany("INSERT INTO link_rows VALUES (?, ?, ?)", rows)
            conn.commit()
            conn.close()

            owned = [{"prefix": "mention:", "end": sm.prefix_end("mention:"), "from": None}]

            class _FakeCur:
                def __init__(self):
                    self._last = None

                def execute(self, sql, params=()):
                    if "GROUP BY link_type" in sql:
                        self._last = [("Email.mentions_sales_order", 1000),
                                      ("Attachment.mentions_sales_order", 4000)]
                    else:
                        self._last = (5000,)

                def fetchone(self):
                    return self._last

                def fetchall(self):
                    return self._last

            with mock.patch("ontology.pg_byte_order.key_collate", return_value=""):
                with self.assertRaises(om.Refused) as ctx:
                    om._wipe_guard(om._check_apply_step_wipe(_FakeCur(), layer, owned),
                                   False, {})
            msg = str(ctx.exception)
            self.assertIn("prefix_drop:mention::layer=900:pg=5000", msg)
            self.assertIn("link_type_drop:mention:Attachment.mentions_sales_order:layer=100:pg=4000", msg)
            # 800 of 1000 (20% lost) passed the old 50% bar: past the 2% / 100-row margin
            self.assertIn("link_type_drop:mention:Email.mentions_sales_order:layer=800:pg=1000",
                          msg)

    def test_the_drop_margin_is_two_percent_and_a_hundred_rows(self):
        # the 12-08 near-wipe: 5.37M of 6.16M mention links would have gone (13%)
        self.assertTrue(sm.drop_findings("mention:", 6_160_000, 6_160_000 - 5_370_000))
        self.assertEqual(sm.drop_findings("mention:", 6_160_000, 6_160_000 - 123_000), [])
        self.assertTrue(sm.drop_findings("mention:", 6_160_000, 6_160_000 - 123_300))
        self.assertEqual(sm.drop_findings("small:", 1_000, 900), [])    # 100 rows: within
        self.assertTrue(sm.drop_findings("small:", 1_000, 899))
        self.assertEqual(sm.drop_findings("tiny:", 99, 0), [])         # under the floor
        self.assertEqual(sm.drop_findings("tiny:", 100, 0), ["prefix:tiny::pg=100"])
        self.assertEqual(sm.drop_findings("grow:", 5_000, 9_000), [])

    def _staged_cur(self, served, gone, written):
        class _Cur:
            def __init__(self):
                self.rows = []

            def execute(self, sql, params=()):
                if ".gone g JOIN" in sql:
                    self.rows = list(gone.items())
                elif ".links WHERE step" in sql:
                    self.rows = list(written.items())
                elif "FROM ontology.link_rows WHERE" in sql:
                    self.rows = list(served.items()) if params[0] == "mention:" else []
                else:
                    raise AssertionError(sql)

            def fetchall(self):
                return self.rows
        return _Cur()

    def test_a_staged_step_wiping_links_is_refused_unless_a_reason_is_given(self):
        # an in-place run's difference: 5.37M of 6.16M mention links gone, 0.1M written
        cur = self._staged_cur({"Email.mentions_purchase_order": 6_160_000},
                               {"Email.mentions_purchase_order": 5_370_000},
                               {"Email.mentions_purchase_order": 100_000})
        record = {"staged": {"mentions": {"parts": 1}}, "scope": [], "delta_mark": 0,
                  "id": "x", "to": "steps:x"}
        with mock.patch("ontology.pg_byte_order.key_collate", return_value=""):
            with self.assertRaises(om.Refused) as ctx:
                om._apply_steps(cur, Path("unused"), record, {"steps": {}})
            self.assertIn("prefix_drop:mentions:mention::layer=890000:pg=6160000",
                          str(ctx.exception))
            self.assertIn("link_type_drop:mentions:mention:Email.mentions_purchase_order",
                          str(ctx.exception))
            # with a reason: let through, the reason and what it let through recorded
            out: dict = {}
            om._wipe_guard(om._check_staged_step_wipe(cur, ["mentions"]),
                           "owner: purge of retracted mentions", out)
            self.assertEqual(out["prefix_drop_allowed"]["reason"],
                             "owner: purge of retracted mentions")
            self.assertTrue(out["prefix_drop_allowed"]["findings"])
            # a replacement (gone and written alike) is no drop
            same = self._staged_cur({"Email.mentions_purchase_order": 6_160_000},
                                    {"Email.mentions_purchase_order": 2_000_000},
                                    {"Email.mentions_purchase_order": 2_000_000})
            self.assertEqual(om._check_staged_step_wipe(same, ["mentions"]), [])
            # a staged step this code owns no prefixes of: unknown, refused
            self.assertEqual(om._check_staged_step_wipe(same, ["no_such_step"]),
                             ["staged_step_unknown:no_such_step"])

    def test_require_full_blobs_refuses_sparse_mail_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            mail_dir = state / "mail-capture"
            blobs = mail_dir / "blobs" / "sha256"
            blobs.mkdir(parents=True)
            db = mail_dir / "capture.db"
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE messages (body_status TEXT, body_sha256 TEXT)")
            shas = [f"{i:064x}" for i in range(20)]
            conn.executemany("INSERT INTO messages VALUES ('captured', ?)", [(s,) for s in shas])
            conn.commit()
            conn.close()

            with self.assertRaisesRegex(RuntimeError, "mentions_missing_binary_blobs"):
                runner._require_full_blobs(state)

            # With PLX_ALLOW_SPARSE_BLOBS=1, override passes
            with mock.patch.dict(os.environ, {"PLX_ALLOW_SPARSE_BLOBS": "1"}):
                runner._require_full_blobs(state)

            # With >= 50% blobs present on disk (plain or .z compressed), preflight passes
            for i, sha in enumerate(shas[:12]):
                suffix = ".z" if i % 2 == 0 else ""
                p = blobs / sha[:2] / f"{sha}{suffix}"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"hello")
            runner._require_full_blobs(state)


def _probe(types, name):
    """A money property added to the fixture's order line, as contract-purchasing added
    ``outstanding_cost`` (the line's ``unit_cost`` under another name)."""
    import copy
    unit_cost = next(p for p in types["PurchaseOrderLine"]["properties"]
                     if p["name"] == "unit_cost")
    return {**copy.deepcopy(unit_cost), "name": name}


class EarlyCutoffPlanTests(unittest.TestCase):
    """``schema_migrate.cutoff_plan``: which touched types the apply may cut off."""

    def _diff(self, edit):
        import copy
        from ontology.schema_migrate import diff
        from ontology.tests.test_projection import DOMAIN, compiled_schema
        doc = copy.deepcopy(DOMAIN)
        edit({t["id"]: t for t in doc["object_types"]})
        old, new = compiled_schema(copy.deepcopy(DOMAIN)), compiled_schema(doc)
        return diff(old, new, present=["supply_pegging"]), new

    def test_an_added_property_no_step_reads_is_a_candidate(self):
        def edit(types):
            types["PurchaseOrderLine"]["properties"].append(_probe(types, "open_cost_probe"))
        record, new = self._diff(edit)
        self.assertIn("supply_pegging", record["steps_required"])
        from ontology.schema_migrate import cutoff_plan
        plan = cutoff_plan(record, new)
        self.assertEqual(plan["refused"], [])
        self.assertEqual(plan["types"]["PurchaseOrderLine"]["ignore"], ["open_cost_probe"])
        # another schema than the layer's: unknown, no cutoff
        self.assertEqual(cutoff_plan(record, load_schema())["refused"],
                         ["cutoff_schema_unknown"])

    def test_a_changed_identifier_property_keeps_its_steps_required(self):
        def edit(types):
            po = types["PurchaseOrder"]["properties"]
            prop = next(p for p in po if p["name"] == "po_number")
            # the order number read from another column of the gold order
            next(s for s in prop["sources"] if s["binding"] == "t.gold_po")["path"] = "status"
        record, new = self._diff(edit)
        from ontology.schema_migrate import cutoff_plan
        plan = cutoff_plan(record, new)
        self.assertNotIn("PurchaseOrder", plan["types"])
        self.assertTrue(plan["refused"] or "PurchaseOrder" in plan["not_candidates"], plan)

    def test_an_added_property_a_step_names_is_never_ignored(self):
        def edit(types):
            types["PurchaseOrderLine"]["properties"].append(_probe(types, "evidence"))
        record, new = self._diff(edit)
        from ontology.schema_migrate import cutoff_plan, step_read_properties
        self.assertIn("evidence", step_read_properties(new))   # document_fields names it
        plan = cutoff_plan(record, new)
        self.assertEqual(plan["types"]["PurchaseOrderLine"],
                         {"ignore": [], "read_added": ["evidence"]})

    def _reranked(self, also=None):
        """order_date's two sources ranked the other way round (an authority-only change)."""
        def edit(types):
            prop = next(p for p in types["PurchaseOrder"]["properties"] if p["name"] == "order_date")
            import copy
            prop["authority"] = copy.deepcopy(prop["authority"])   # the fixture shares it
            prop["authority"]["precedence"].reverse()
            if also:
                also(prop)
        return self._diff(edit)

    def test_an_authority_only_change_is_a_candidate_unless_a_step_reads_it(self):
        """12-15: ranking two PO money properties re-ran 13 steps none of which reads them.
        The projected value (and its cells' ranks) may change, nothing else of the
        property; whether a step reads it comes from the steps' declared reads."""
        from ontology import step_migrate
        from ontology.schema_migrate import cutoff_plan, step_read_properties
        record, new = self._reranked()
        self.assertEqual(record["changes"]["types"]["PurchaseOrder"],
                         {"properties": {"order_date": "authority"}})
        self.assertIn("supply_pegging", record["steps_required"])
        inputs = lambda schema: {"PurchaseOrder"}   # noqa: E731
        cases = {
            # a step reading the order's other properties by name only
            "unread": (step_migrate.Spec((), (), inputs=inputs, properties=lambda: ["po_number"]),
                       {"types": {"PurchaseOrder": {"ignore": ["order_date"], "read_added": []}}}),
            # a step naming it: the value it read may differ
            "named": (step_migrate.Spec((), (), inputs=inputs, properties=lambda: ["order_date"]),
                      {"not_candidates": {"PurchaseOrder": "authority_changed_read:order_date"}}),
            # a step reading the order's values whole, naming none of them
            "whole": (step_migrate.Spec((), (), inputs=inputs, whole_values=inputs),
                      {"not_candidates": {"PurchaseOrder": "authority_changed_read:order_date"}}),
            "every type whole": (step_migrate.Spec((), (), inputs=inputs,
                                                   whole_values=lambda schema: None),
                                 {"not_candidates": {"PurchaseOrder": "authority_changed_read:order_date"}}),
        }
        for name, (spec, want) in cases.items():
            with self.subTest(name):
                plan = cutoff_plan(record, new, specs={"s": spec})
                self.assertEqual(plan["refused"], [])
                for key, value in want.items():
                    self.assertEqual(plan[key], value)
                if "types" not in want:
                    self.assertNotIn("PurchaseOrder", plan["types"])
        # the shipped steps decide by what they read, never a fixed answer
        plan = cutoff_plan(record, new)
        read = "order_date" in step_read_properties(new)
        self.assertEqual("PurchaseOrder" in plan["not_candidates"], read, plan)

    def test_a_ranking_change_with_another_source_change_is_not_authority_only(self):
        from ontology.schema_migrate import cutoff_plan
        def retype(prop):
            prop["description"] = prop.get("description", "") + " (re-described)"
            prop["sources"][0]["path"] = prop["sources"][0]["path"] + "_x"
        record, new = self._reranked(retype)
        self.assertEqual(record["changes"]["types"]["PurchaseOrder"]["properties"]["order_date"],
                         "changed")
        plan = cutoff_plan(record, new)
        self.assertNotIn("PurchaseOrder", plan["types"])

    def test_a_step_reading_values_naming_no_property_declares_what_it_reads_whole(self):
        """The cutoff's read set is the steps' declared reads: a value query in a step's code
        that names no property (a version's values read whole) must come with the types it
        may read that way (``Spec.whole_values``), or an ignored cell could reach it."""
        import ast
        import re
        from ontology import step_migrate
        from ontology.schema import load_schema
        schema = load_schema()
        root = Path(step_migrate.ROOT)
        undeclared = []
        for name, spec in step_migrate.STEPS.items():
            for rel in spec.code:
                if not rel.endswith(".py"):
                    continue
                for node in ast.walk(ast.parse((root / rel).read_text(encoding="utf-8"))):
                    if isinstance(node, ast.JoinedStr):
                        text = "".join(v.value for v in node.values if isinstance(v, ast.Constant))
                    elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                        text = node.value
                    else:
                        continue
                    if re.search(r"\bselect\b", text, re.I) and re.search(
                            r"\b(object_values|value_cells)\b", text) and not re.search(
                            r"\b(property|field_path)\b", text):
                        whole = spec.whole_values(schema)
                        if whole is not None and not whole:
                            undeclared.append((name, rel, node.lineno))
        self.assertEqual(undeclared, [])

    def test_a_dropped_unit_or_reparse_refuses_the_cutoff(self):
        from ontology.schema_migrate import cutoff_plan
        record, new = self._diff(lambda types: types["PurchaseOrderLine"]["properties"].append(
            _probe(types, "p")))
        for key, value, why in (("units", {**record["units"], "dropped": ["l:x"]},
                                 "cutoff_dropped_units"),
                                ("identifier_reparse", [{"x": 1}], "cutoff_identifier_reparse"),
                                ("timestamp_rezone", {"events": ["e"]}, "cutoff_timestamp_rezone"),
                                ("document_bindings", ["t.gold_line"], "cutoff_document_bindings")):
            self.assertIn(why, cutoff_plan({**record, key: value}, new)["refused"])


if __name__ == "__main__":
    unittest.main()
