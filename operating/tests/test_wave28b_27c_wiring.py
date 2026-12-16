"""Wave 28B tests: Wave 27C wiring (portal_po_number in the name finder and the purchasing loop),
silent pilot IS NOT TRUE filter removal, SQL catalog dedup, and reader-scoped
describe('mission_control_items') summary.

Includes both fast unit tests and real scratch-PostgreSQL tests through Door-v2 guarded views.
"""
from __future__ import annotations

import ast
import dataclasses
import datetime as dt
from decimal import Decimal
import json
from pathlib import Path
from types import SimpleNamespace
import unittest

import psycopg

from operating import (
    name_finder as nf,
    ontology_tools_sql as sqlt,
    ontology_tools_sql_catalog as sql_cat,
    ontology_tools_sql_check as sql_check,
    purchasing_loop as pl,
)
from operating.pg import business_views as bv
from operating.pg import door
from operating.tests import pg_testdb

ROOT = Path(__file__).resolve().parents[2]


def _setup_guarded_views(conn: psycopg.Connection, view_names: tuple[str, ...],
                         *, drop_cols: dict[str, set[str]] | None = None) -> None:
    """Create ``biz.<table>`` tables and Door-v2 ``biz_sql.<table>`` guarded views."""
    drop_cols = drop_cols or {}
    conn.execute(Path(bv.MIGRATION).read_text(encoding="utf-8"))
    conn.execute("CREATE SCHEMA IF NOT EXISTS biz_sql")
    for name in view_names:
        v = bv.VIEWS[name]
        dropped = drop_cols.get(name, set())
        if dropped:
            v = dataclasses.replace(v, cols=[c for c in v.cols if c.name not in dropped])
        cols_ddl = ", ".join(f'"{n}" {k}' for n, k in bv.columns(v))
        conn.execute(f"DROP VIEW IF EXISTS biz_sql.{name} CASCADE")
        conn.execute(f"DROP TABLE IF EXISTS biz.{name} CASCADE")
        conn.execute(f"CREATE TABLE biz.{name} ({cols_ddl})")
        pg_testdb.class_rows_from_pilot(conn, name, {c.name for c in v.cols})
        conn.execute(door.view_ddl(conn, v, "biz", "biz_sql"))


def _set_door_classes(conn: psycopg.Connection, classes: set[int]) -> None:
    arr = "{" + ",".join(str(b) for b in sorted(classes)) + "}"
    conn.execute("SELECT set_config('plx.classes', %s, true)", (arr,))
    conn.execute("SELECT set_config('plx.dclasses', '{}', true)")
    conn.execute("SELECT set_config('plx.d_hidden', '{}', true)")


class Wave28BUnitAndContractTests(unittest.TestCase):
    def test_name_finder_includes_portal_po_number(self):
        po_entity = next(e for e in nf.ENTITIES if e[1] == "purchase_orders")
        self.assertIn("portal_po_number", po_entity[2])
        sql = nf.statement("PO100453")
        sql_check.check(sql, schemas=frozenset(), allowed_schema="")
        self.assertIn("portal_po_number ILIKE '%po100453%'", sql)
        cand = nf.candidates_sql("PO100453", "purchase_orders", "biz")
        self.assertIn("portal_po_number ILIKE '%po100453%'", cand)

    def test_sql_catalog_has_no_duplicate_dict_keys_and_keeps_full_supplier_balances_doc(self):
        src = (ROOT / "operating/ontology_tools_sql_catalog.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        dups: list[tuple[object, int, int]] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict):
                seen: dict[object, int] = {}
                for k in node.keys:
                    if k is None:
                        continue
                    val = ast.literal_eval(k) if isinstance(k, ast.Constant) else ast.unparse(k)
                    if val in seen:
                        dups.append((val, seen[val], k.lineno))
                    seen[val] = k.lineno
        self.assertEqual(dups, [], f"Duplicate dict keys in ontology_tools_sql_catalog.py: {dups}")
        sb_doc = sql_cat.DOC_UNTIL_TRAIN[("supplier_balances", "")]
        self.assertIn("supplier_invoices (source_systems bc)", sb_doc)

    def test_purchasing_loop_matches_portal_po_number_and_tracks_pilot_in_memory(self):
        today = dt.date(2026, 12, 3)
        po_migrated = {
            "handle": "api://public.app_purchase_order/m-1@v1",
            "po_number": "PO5148",
            "portal_po_number": "PO100453",
            "supplier_po_number": "PO5148",
            "supplier": "Alpha Chem",
            "order_date": "2026-11-01",
            "requested_date": "2026-11-15",
            "status": "open",
            "pilot": False,
        }
        po_pilot = {
            "handle": "bc://purchaseOrders/p-1@v1",
            "po_number": "PO100999",
            "portal_po_number": None,
            "supplier_po_number": None,
            "supplier": "Alpha Chem",
            "order_date": "2026-11-05",
            "requested_date": "2026-11-20",
            "status": "open",
            "pilot": True,
        }
        receipts = [
            {
                "handle": "api://rec/1",
                "receipt_number": "RC-5148",
                "received_date": "2026-11-12",
                "po_number": "PO100453",
                "supplier": "Alpha Chem",
                "total_received_qty": Decimal("100"),
                "pilot": False,
            },
            {
                "handle": "bc://rec/p1",
                "receipt_number": "RC-PILOT",
                "received_date": "2026-11-14",
                "po_number": "PO100999",
                "supplier": "Alpha Chem",
                "total_received_qty": Decimal("50"),
                "pilot": True,
            },
        ]
        invoices = [
            {
                "handle": "api://inv/1",
                "supplier": "Alpha Chem",
                "document_number": "INV-5148",
                "document_type": "invoice",
                "document_date": "2026-11-13",
                "po_number": "100453",
                "pilot": False,
            },
            {
                "handle": "bc://inv/p1",
                "supplier": "Alpha Chem",
                "document_number": "INV-PILOT",
                "document_type": "invoice",
                "document_date": "2026-11-15",
                "po_number": "PO100999",
                "pilot": True,
            },
        ]
        report = pl.build_purchasing_loop(
            purchase_orders=[po_migrated, po_pilot],
            receipts=receipts,
            supplier_invoices=invoices,
            as_of=today,
        )
        by_po = {it.po_number: it for it in report.items}
        self.assertEqual(by_po["PO5148"].portal_po_number, "PO100453")
        self.assertFalse(by_po["PO5148"].pilot)
        self.assertEqual(by_po["PO5148"].receipt_numbers, ("RC-5148",))
        self.assertEqual(by_po["PO5148"].invoice_numbers, ("INV-5148",))
        self.assertEqual(by_po["PO5148"].to_dict()["portal_po_number"], "PO100453")
        self.assertFalse(by_po["PO5148"].to_dict()["pilot"])

        self.assertTrue(by_po["PO100999"].pilot)
        self.assertEqual(by_po["PO100999"].receipt_numbers, ("RC-PILOT",))
        self.assertEqual(by_po["PO100999"].invoice_numbers, ("INV-PILOT",))
        self.assertTrue(by_po["PO100999"].to_dict()["pilot"])


class Wave28BRealPGTests(unittest.TestCase):
    def setUp(self):
        self.db_name, self.dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, self.db_name)

    def test_purchasing_loop_load_lifecycle_portal_po_number_and_pilot(self):
        views = ("purchase_orders", "receipts", "supplier_invoices", "suppliers")
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            _setup_guarded_views(conn, views)
            conn.execute(
                "INSERT INTO biz.purchase_orders (handle, po_number, portal_po_number, supplier_po_number, "
                "supplier, supplier_handle, order_date, requested_date, status, source_systems, pilot, "
                "access_class, col_class, ai_ok) VALUES "
                "('api://po/m1', 'PO5148', 'PO100453', 'PO5148', 'Alpha Chem', 'api://sup/1', "
                "'2026-11-01', '2026-11-10', 'open', 'filemaker,portal', false, 0, 0, true), "
                "('bc://po/p1', 'PO100999', NULL, NULL, 'Alpha Chem', 'api://sup/1', "
                "'2026-11-05', '2026-11-15', 'open', 'bc', true, 0, 0, true)"
            )
            conn.execute(
                "INSERT INTO biz.receipts (handle, po_handle, receipt_number, received_date, po_number, "
                "supplier, total_received_qty, pilot, access_class, col_class, ai_ok) VALUES "
                "('api://rec/1', NULL, 'RC-5148', '2026-11-09', 'PO100453', 'Alpha Chem', 100, false, 0, 0, true)"
            )
            conn.execute(
                "INSERT INTO biz.supplier_invoices (handle, supplier, supplier_handle, document_number, "
                "document_type, document_date, original_amount, original_amount_currency, amount_due, "
                "amount_due_currency, paid, po_number, pilot, access_class, col_class, ai_ok) VALUES "
                "('api://inv/1', 'Alpha Chem', 'api://sup/1', 'INV-5148', 'invoice', '2026-11-10', "
                "1000, 'CAD', 0, 'CAD', true, '100453', false, 0, 0, true)"
            )

        with psycopg.connect(self.dsn) as conn:
            with conn.transaction():
                _set_door_classes(conn, {0})

                # Lookup migrated PO by Portal synthetic number PO100453
                rep_portal = pl.load_lifecycle_from_pg(conn, "biz_sql", po_number="PO100453", as_of=dt.date(2026, 12, 3))
                self.assertEqual(len(rep_portal.items), 1)
                self.assertEqual(rep_portal.items[0].po_number, "PO5148")
                self.assertEqual(rep_portal.items[0].portal_po_number, "PO100453")
                self.assertFalse(rep_portal.items[0].pilot)
                self.assertEqual(rep_portal.items[0].receipt_numbers, ("RC-5148",))
                self.assertEqual(rep_portal.items[0].invoice_numbers, ("INV-5148",))

                # Lookup BC pilot PO by po_number and by handle
                rep_pilot = pl.load_lifecycle_from_pg(conn, "biz_sql", po_number="PO100999", as_of=dt.date(2026, 12, 3))
                self.assertEqual(len(rep_pilot.items), 1)
                self.assertTrue(rep_pilot.items[0].pilot)
                rep_handle = pl.load_lifecycle_from_pg(conn, "biz_sql", handle="bc://po/p1", as_of=dt.date(2026, 12, 3))
                self.assertEqual(len(rep_handle.items), 1)
                self.assertTrue(rep_handle.items[0].pilot)

                # the system Assist loop reads pilot POs too (flagged by their class)
                rep_sys = pl.load_lifecycle_all(conn, as_of=dt.date(2026, 12, 3))
                self.assertEqual(sorted(i.po_number for i in rep_sys.items), ["PO100999", "PO5148"])

    def test_describe_mission_control_items_returns_reader_scoped_summary(self):
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            _setup_guarded_views(conn, ("mission_control_items",))
            conn.execute(
                "INSERT INTO biz.mission_control_items "
                "(handle, item_id, item_kind, project, bucket, title, status, source_system, "
                "access_class, col_class, ai_ok) VALUES "
                "('mc://t/1', 'TASK-1', 'task', 'ops-core', 'todo', 'Fix conveyor', 'in_progress', 'mission_control', 0, 0, true), "
                "('mc://t/2', 'TASK-2', 'task', 'ops-core', 'todo', 'Audit labels', 'backlog', 'mission_control', 0, 0, true), "
                "('mc://a/1', 'APR-1', 'approval', 'ops-core', 'TASK-1', 'Approve PO', 'pending', 'mission_control', 0, 0, true), "
                "('planner-task://p/1', 'PT-1', 'planner_task', 'Supply Chain Plan', 'Inbound', 'Order drums', 'in_progress', 'planner', 0, 0, true), "
                "('mc://t/sec1', 'TASK-9', 'task', 'secret-exec', 'exec', 'Board memo', 'in_progress', 'mission_control', 5, 0, true), "
                "('mc://t/sec2', 'TASK-10', 'task', 'secret-exec', 'exec', 'M&A review', 'backlog', 'mission_control', 5, 0, true)"
            )

        def _describe_with_classes(classes: set[int]) -> dict:
            tool = sqlt.SqlTool(SimpleNamespace())
            bits = sorted(classes)

            def _reader(_actor):
                return (None, SimpleNamespace())

            def _scoped(_conn, _door, work, extra=None):
                with psycopg.connect(self.dsn) as c:
                    with c.transaction():
                        c.execute("SET LOCAL search_path = biz_sql, pg_catalog")
                        _set_door_classes(c, set(bits))
                        return work(c)

            tool._reader = _reader
            tool._scoped = _scoped
            tool._comms_settings = lambda _s, _a: None
            tool._full = lambda _a: False
            tool._served = lambda _a: bv.listed()
            # Bypass reader_grant(scope) by mocking Door/reader_grant lookup on fake scope
            orig_rg = sqlt.reader_grant
            sqlt.reader_grant = lambda _s, full=False: SimpleNamespace()
            try:
                return tool._describe("mission_control_items", actor=None)
            finally:
                sqlt.reader_grant = orig_rg

        basic = _describe_with_classes({0})
        self.assertIn("mission_control_summary", basic)
        s_basic = basic["mission_control_summary"]
        self.assertEqual(
            {r["item_kind"]: r["count"] for r in s_basic["by_item_kind"]},
            {"task": 2, "approval": 1, "planner_task": 1},
        )
        self.assertEqual(
            {r["source_system"]: r["count"] for r in s_basic["by_source_system"]},
            {"mission_control": 3, "planner": 1},
        )
        basic_projects = {r["project"]: r["count"] for r in s_basic["top_projects"]}
        self.assertEqual(basic_projects, {"ops-core": 3, "Supply Chain Plan": 1})
        self.assertNotIn("secret-exec", json.dumps(basic))

        priv = _describe_with_classes({0, 5})
        s_priv = priv["mission_control_summary"]
        self.assertEqual(
            {r["item_kind"]: r["count"] for r in s_priv["by_item_kind"]},
            {"task": 4, "approval": 1, "planner_task": 1},
        )
        priv_projects = {r["project"]: r["count"] for r in s_priv["top_projects"]}
        self.assertEqual(priv_projects["secret-exec"], 2)

    def test_names_query_falls_back_cleanly_on_pre27c_purchase_orders_without_portal_po_number(self):
        views = ("customers", "suppliers", "products", "sales_orders", "purchase_orders")
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            _setup_guarded_views(conn, views, drop_cols={"purchase_orders": {"portal_po_number"}})
            conn.execute(
                "INSERT INTO biz.purchase_orders (handle, po_number, supplier_po_number, supplier, "
                "order_date, status, total, total_currency, pilot, access_class, col_class, ai_ok) VALUES "
                "('api://po/legacy7001', 'PO7001', '7001', 'Legacy Vendor', '2026-10-01', 'open', "
                "500, 'CAD', false, 0, 0, true)"
            )

        tool = sqlt.SqlTool(SimpleNamespace())
        self_dsn = self.dsn

        def _store_handles(_conn, sql, params):
            with psycopg.connect(self_dsn) as c:
                try:
                    with c.transaction():
                        return [r[0] for r in c.execute(sql, params or None)]
                except psycopg.Error:
                    return None

        orig_call = tool._call

        def _fake_sql_call(args, actor, internal=False):
            if "sql" in args and len(args) == 1:
                self.assertIs(internal, True)
                sql = args["sql"]
                with psycopg.connect(self_dsn) as c:
                    try:
                        with c.transaction():
                            c.execute("SET LOCAL search_path = biz_sql, pg_catalog")
                            _set_door_classes(c, {0})
                            cur = c.execute(sql)
                            cols = [d[0] for d in cur.description or ()]
                            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
                            return {
                                "columns": cols,
                                "rows": rows,
                                "row_count": len(rows),
                                "scope": f"reads views; {len(rows)} of {len(rows)} rows shown",
                            }
                    except psycopg.errors.UndefinedColumn as exc:
                        raise sqlt.ToolError("sql_error", str(exc).splitlines()[0]) from None
            self.assertIs(internal, False)
            return orig_call(args, actor, internal=internal)

        tool._reader = lambda _a: (None, SimpleNamespace())
        tool._store_handles = _store_handles
        tool._sharepoint_lists_for_actor = lambda *_a, **_kw: []
        tool._call = _fake_sql_call

        out = tool.call("plx.sql", {"names": "PO7001"}, actor=None)
        self.assertNotIn("error", out, out)
        self.assertEqual(out["row_count"], 1)
        self.assertEqual(out["rows"][0]["kind"], "purchase order")
        self.assertEqual(out["rows"][0]["example"], "PO7001")
        self.assertNotIn("portal_po_number", out["scope"])

    def test_fit_mission_control_summary_keeps_summary_on_tight_truncation_flag_boundary(self):
        from unittest import mock

        base = {
            "mission_control_summary": {
                "by_item_kind": [{"item_kind": "task", "count": 5}],
                "by_source_system": [{"source_system": "mission_control", "count": 5}],
                "top_projects": [
                    {"project": f"proj-{i}", "source_system": "mission_control", "count": 1}
                    for i in range(4)
                ],
            },
            "mission_control_summary_note": "note",
        }
        # Exact tight boundary: 2 projects fit without the truncated flag, 2 + flag overflows,
        # 1 + flag fits cleanly. Must keep summary with 1 project + truncated flag (never drop it!).
        cap = len(json.dumps({
            **base,
            "mission_control_summary": {
                **base["mission_control_summary"],
                "top_projects": base["mission_control_summary"]["top_projects"][:2],
            },
        }))
        with mock.patch.object(sqlt, "_fits_response", side_effect=lambda obj: len(json.dumps(obj)) <= cap):
            fitted = sqlt._fit_mission_control_summary(base)
        self.assertIn("mission_control_summary", fitted)
        self.assertEqual(len(fitted["mission_control_summary"]["top_projects"]), 1)
        self.assertTrue(fitted["mission_control_summary"]["top_projects_truncated"])

        # Even tighter boundary: 0 projects fit without flag, 0 + flag overflows -> keep summary without flag!
        cap0 = len(json.dumps({
            **base,
            "mission_control_summary": {
                **base["mission_control_summary"],
                "top_projects": [],
            },
        }))
        with mock.patch.object(sqlt, "_fits_response", side_effect=lambda obj: len(json.dumps(obj)) <= cap0):
            fitted0 = sqlt._fit_mission_control_summary(base)
        self.assertIn("mission_control_summary", fitted0)
        self.assertEqual(fitted0["mission_control_summary"]["top_projects"], [])
        self.assertNotIn("top_projects_truncated", fitted0["mission_control_summary"])


if __name__ == "__main__":
    unittest.main()
