"""Wave 28B tests: Wave 27C tool/package wiring (portal_po_number, stock.product_handle/stock_source),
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
    ontology_tools,
    ontology_tools_packages as pkg,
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


def _scoped_package_tool(dsn: str, classes: set[int] = frozenset({0})) -> pkg.PackageTools:
    """PackageTools wired to execute ``work(pg)`` inside a real PG transaction over ``biz_sql``
    with Door-v2 session class bits set (same semantics as ``_run_scoped``)."""
    tool = pkg.PackageTools(base=SimpleNamespace())

    def _run_scoped(_actor, work):
        with psycopg.connect(dsn) as conn:
            with conn.transaction():
                conn.execute("SET LOCAL search_path = biz_sql, pg_catalog")
                _set_door_classes(conn, set(classes))
                return work(conn)

    tool._run_scoped = _run_scoped
    return tool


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

    def test_contracts_reflect_include_pilot_true_and_27c_typed_fields(self):
        raw = ontology_tools.load_contracts()
        po_tool = raw["tools"]["plx.purchase_order_package"]
        self.assertIn("default true", po_tool["input"]["properties"]["include_pilot"]["description"].lower())
        self.assertIn("include_pilot=false", po_tool["description"].lower())
        typed_props = raw["$defs"]["package_typed_fields"]["properties"]
        self.assertIn("portal_po_number", typed_props)
        self.assertIn("stock_source", typed_props)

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

    def test_purchase_order_package_portal_po_number_and_default_include_pilot(self):
        views = (
            "purchase_orders", "purchase_order_lines", "receipts", "receipt_lines",
            "supplier_invoices", "freight_bills", "emails", "teams_messages", "attachments",
        )
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            _setup_guarded_views(conn, views)
            conn.execute(
                "CREATE TABLE biz_sql.record_links (from_handle text, to_handle text, "
                "link_type text, from_type text, to_type text, tier text, withheld text[])"
            )
            # 1) Migrated Portal+FM PO: canonical po_number='PO5148', portal_po_number='PO100453', pilot=False
            conn.execute(
                "INSERT INTO biz.purchase_orders "
                "(handle, po_number, portal_po_number, supplier_po_number, supplier, order_date, "
                "requested_date, status, total, total_currency, pilot, supplier_handle, source_systems, "
                "access_class, col_class, ai_ok) VALUES "
                "('api://public.app_purchase_order/m1@v1', 'PO5148', 'PO100453', 'PO5148', 'Northwind', "
                "'2026-10-01', '2026-10-15', 'open', 4200.00, 'CAD', false, 'api://sup/1', 'filemaker,portal', 0, 0, true), "
                "('bc://purchaseOrders/p1@v1', 'PO100453', NULL, NULL, 'Northwind', "
                "'2026-10-02', '2026-10-16', 'open', 1500.00, 'USD', true, 'api://sup/1', 'bc', 0, 0, true)"
            )
            conn.execute(
                "INSERT INTO biz.purchase_order_lines "
                "(handle, po_handle, po_number, portal_po_number, supplier, item_code, description, "
                "ordered_quantity, uom, line_total, line_total_currency, pilot, access_class, col_class, ai_ok) VALUES "
                "('api://pol/1', 'api://public.app_purchase_order/m1@v1', 'PO5148', 'PO100453', 'Northwind', "
                "'RM-1', 'Glycerin', 100, 'KG', 4200.00, 'CAD', false, 0, 0, true), "
                "('bc://pol/p1', 'bc://purchaseOrders/p1@v1', 'PO100453', NULL, 'Northwind', "
                "'RM-2', 'Pilot Item', 10, 'KG', 1500.00, 'USD', true, 0, 0, true)"
            )
            conn.execute(
                "INSERT INTO biz.receipts "
                "(handle, po_handle, receipt_number, received_date, status, po_number, supplier, "
                "line_count, total_received_qty, pilot, access_class, col_class, ai_ok) VALUES "
                "('api://rec/1', NULL, 'RC-1', '2026-10-10', 'posted', 'PO100453', 'Northwind', 1, 100, false, 0, 0, true)"
            )
            conn.execute(
                "INSERT INTO biz.supplier_invoices "
                "(handle, supplier, document_number, document_type, document_date, original_amount, "
                "original_amount_currency, amount_due, amount_due_currency, paid, po_number, payee_class, "
                "pilot, access_class, col_class, ai_ok) VALUES "
                "('api://inv/1', 'Northwind', 'INV-1', 'invoice', '2026-10-11', 4200.00, 'CAD', "
                "0.00, 'CAD', true, '100453', 'trade', false, 0, 0, true)"
            )

        tool = _scoped_package_tool(self.dsn)
        # Default call: include_pilot defaults to True; finds BOTH migrated PO (via portal_po_number) AND BC pilot PO
        out = tool.call(pkg.PO_PACKAGE, {"po": "PO100453"}, actor=None)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["summary"]["po_count"], 2)
        self.assertEqual(out["summary"]["non_pilot_po_count"], 1)
        self.assertEqual(out["summary"]["pilot_po_count"], 1)
        self.assertEqual(out["summary"]["status_counts"]["pilot"], 1)
        self.assertEqual(out["summary"]["status_counts"]["non_pilot_total"], 1)
        self.assertEqual(out["summary"]["pilot_totals_by_currency"], {"USD": "1500.00"})
        self.assertEqual(out["summary"]["non_pilot_totals_by_currency"], {"CAD": "4200.00"})
        by_num = {r["po_number"]: r for r in out["purchase_orders"]}
        self.assertIn("PO5148", by_num)
        self.assertEqual(by_num["PO5148"]["portal_po_number"], "PO100453")
        self.assertFalse(by_num["PO5148"]["pilot"])
        self.assertIn("PO100453", by_num)
        self.assertTrue(by_num["PO100453"]["pilot"])
        self.assertEqual(len(out["pilot_purchase_orders"]), 1)
        self.assertEqual(out["pilot_purchase_orders"][0]["po_number"], "PO100453")
        self.assertEqual(len(out["lines"]), 2)
        self.assertEqual(len(out["receipts"]), 1)
        self.assertEqual(len(out["supplier_invoices"]), 1)
        self.assertEqual(out["supplier_invoices"][0]["match_basis"], "po_number")

        # Explicit include_pilot=False excludes pilot from purchase_orders but keeps breakout
        out_np = tool.call(pkg.PO_PACKAGE, {"po": "PO100453", "include_pilot": False}, actor=None)
        self.assertTrue(out_np["ok"], out_np)
        self.assertEqual([r["po_number"] for r in out_np["purchase_orders"]], ["PO5148"])
        self.assertEqual(out_np["summary"]["pilot_po_count"], 1)
        self.assertEqual(out_np["pilot_purchase_orders"][0]["po_number"], "PO100453")

        # Empty non-pilot early return (include_pilot=False when only a pilot PO matches) includes non_pilot_po_count=0
        out_only_pilot = tool.call(
            pkg.PO_PACKAGE,
            {"handle": "bc://purchaseOrders/p1@v1", "include_pilot": False},
            actor=None,
        )
        self.assertTrue(out_only_pilot["ok"], out_only_pilot)
        self.assertEqual(out_only_pilot["summary"]["po_count"], 0)
        self.assertEqual(out_only_pilot["summary"]["non_pilot_po_count"], 0)
        self.assertEqual(out_only_pilot["summary"]["pilot_po_count"], 1)

    def test_party_brief_and_shipment_cost_include_pilot_and_portal_po_number(self):
        views = (
            "staff", "customers", "customer_balances", "sales_orders", "shipments",
            "suppliers", "supplier_balances", "purchase_orders", "purchase_order_lines",
            "freight_bills", "supplier_invoices", "emails", "teams_messages", "attachments",
        )
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            _setup_guarded_views(conn, views)
            conn.execute(
                "INSERT INTO biz.customers (handle, name, customer_code, currency, party_handles, "
                "access_class, col_class, ai_ok) VALUES "
                "('api://c/1', 'Bluejay', 'BLUE01', 'CAD', ARRAY['api://c/1'], 0, 0, true)"
            )
            conn.execute(
                "INSERT INTO biz.shipments (handle, customer_handle, customer, shipment_number, "
                "ship_date, status, pilot, access_class, col_class, ai_ok) VALUES "
                "('api://sh/1', 'api://c/1', 'Bluejay', 'SH-1', '2026-11-10', 'shipped', false, 0, 0, true), "
                "('bc://sh/p1', 'api://c/1', 'Bluejay', 'SH-P1', '2026-11-12', 'shipped', true, 0, 0, true)"
            )
            conn.execute(
                "INSERT INTO biz.suppliers (handle, name, supplier_code, currency, party_handles, "
                "access_class, col_class, ai_ok) VALUES "
                "('api://s/1', 'Northwind', 'V100', 'CAD', ARRAY['api://s/1'], 0, 0, true)"
            )
            conn.execute(
                "INSERT INTO biz.purchase_orders (handle, supplier_handle, supplier, po_number, "
                "portal_po_number, supplier_po_number, order_date, status, total, total_currency, "
                "pilot, access_class, col_class, ai_ok) VALUES "
                "('api://po/1', 'api://s/1', 'Northwind', 'PO5148', 'PO100453', 'PO5148', "
                "'2026-11-01', 'open', 1000.00, 'CAD', false, 0, 0, true), "
                "('bc://po/p1', 'api://s/1', 'Northwind', 'PO100888', NULL, NULL, "
                "'2026-11-05', 'open', 500.00, 'CAD', true, 0, 0, true)"
            )
            conn.execute(
                "INSERT INTO biz.purchase_order_lines (handle, po_handle, po_number, portal_po_number, "
                "supplier, item_code, description, ordered_quantity, uom, po_status, expected_date, "
                "pilot, access_class, col_class, ai_ok) VALUES "
                "('api://pol/1', 'api://po/1', 'PO5148', 'PO100453', 'Northwind', 'RM-1', 'Oil', "
                "50, 'KG', 'open', '2026-11-20', false, 0, 0, true), "
                "('bc://pol/p1', 'bc://po/p1', 'PO100888', NULL, 'Northwind', 'RM-2', 'Pilot Oil', "
                "20, 'KG', 'open', '2026-11-22', true, 0, 0, true)"
            )
            conn.execute(
                "INSERT INTO biz.supplier_invoices (handle, supplier, document_number, document_type, "
                "document_date, original_amount, original_amount_currency, amount_due, "
                "amount_due_currency, paid, po_number, payee_class, pilot, access_class, col_class, ai_ok) VALUES "
                "('bc://ap/p1', 'Northwind', 'PINV-1', 'invoice', '2026-11-15', 250.00, 'CAD', "
                "250.00, 'CAD', false, 'PO100453', 'expense', true, 0, 0, true)"
            )

        tool = _scoped_package_tool(self.dsn)
        brief = tool.call(pkg.PARTY_BRIEF, {"parties": ["Bluejay", "Northwind"], "include_contact": False}, actor=None)
        self.assertTrue(brief["ok"], brief)
        ships = brief["customers"][0]["recent_shipments"]
        self.assertEqual({(s["shipment_number"], s["pilot"]) for s in ships}, {("SH-1", False), ("SH-P1", True)})
        open_pos = brief["suppliers"][0]["open_purchase_orders"]
        # counted as open_purchase_orders counts them: a BC pilot order is counted and listed
        # like every other measure's default, flagged as pilot with its count
        self.assertEqual(open_pos["count"], 2)
        said = open_pos["counted_as"]["count"]
        self.assertEqual([(x["parameter"], x["count"]) for x in said["left_out"]],
                         [("test_records", 0)])
        self.assertEqual([(x["parameter"], x["count"]) for x in said["flagged"]],
                         [("bc_pilot", 1)])
        orders = {o["po_number"]: o for o in open_pos["orders"]}
        self.assertEqual(orders["PO5148"]["portal_po_number"], "PO100453")
        self.assertFalse(orders["PO5148"]["pilot"])
        self.assertTrue(orders["PO100888"]["pilot"])

        sc = tool.call(pkg.SHIPMENT_COST, {"po": "PO100453", "include_documents": False}, actor=None)
        self.assertTrue(sc.get("ok"), sc)
        self.assertEqual({r["po_number"] for r in sc["related_purchase_orders"]}, {"PO5148"})
        self.assertEqual(sc["related_purchase_orders"][0]["portal_po_number"], "PO100453")
        self.assertFalse(sc["related_purchase_orders"][0]["pilot"])
        self.assertEqual(len(sc["freight_ap_invoices"]), 1)
        self.assertTrue(sc["freight_ap_invoices"][0]["pilot"])

        sc_cust = tool.call(pkg.SHIPMENT_COST, {"customer": "Bluejay", "include_documents": False}, actor=None)
        self.assertTrue(sc_cust.get("ok"), sc_cust)
        self.assertEqual(
            {(s["shipment_number"], s["pilot"]) for s in sc_cust["shipments"]},
            {("SH-1", False), ("SH-P1", True)},
        )

    def test_pricing_catalog_brief_stock_product_handle_stock_source_and_pilot_breakout(self):
        views = ("products", "stock", "sales_invoice_lines", "quotes", "customers", "sharepoint_files", "attachments")
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            _setup_guarded_views(conn, views)
            # Product handle matches stock.product_handle even when stock.item_code differs!
            conn.execute(
                "INSERT INTO biz.products (handle, item_code, name, active, unit_price, unit_price_currency, "
                "source_systems, access_class, col_class, ai_ok) VALUES "
                "('api://prod/1', 'FG-LEGACY-1', 'Aloe Lotion', true, 18.00, 'CAD', 'bc,sage', 0, 0, true)"
            )
            conn.execute(
                "INSERT INTO biz.stock (handle, product_handle, item_code, name, on_hand, on_hand_unit, "
                "stock_source, access_class, col_class, ai_ok) VALUES "
                "('api://prod/1', 'api://prod/1', 'BC-ALOE-1', 'Aloe Lotion', 250, 'EA', 'bc', 0, 0, true)"
            )
            conn.execute(
                "INSERT INTO biz.sales_invoice_lines (handle, invoice_handle, customer, item_code, "
                "item_name, invoice_date, quantity, quantity_unit, unit_price, unit_price_currency, "
                "margin_pct, pilot, access_class, col_class, ai_ok) VALUES "
                "('api://sil/1', 'api://si/1', 'West Coast', 'FG-LEGACY-1', 'Aloe Lotion', '2026-11-01', "
                "100, 'EA', 15.00, 'CAD', 40.0, false, 0, 0, true), "
                "('bc://sil/p1', 'bc://si/p1', 'West Coast', 'FG-LEGACY-1', 'Aloe Lotion', '2026-11-02', "
                "10, 'EA', 99.00, 'CAD', 80.0, true, 0, 0, true)"
            )

        tool = _scoped_package_tool(self.dsn)
        out = tool.call(pkg.PRICING_BRIEF, {"query": "Aloe", "customer": "West Coast", "since": "2026-01-01"}, actor=None)
        self.assertTrue(out["ok"], out)
        prod = out["products"][0]
        self.assertEqual(prod["on_hand"], "250")
        self.assertEqual(prod["stock_source"], "bc")
        items = {bool(it["pilot"]): it for it in out["customer_pricing"]["items"]}
        self.assertEqual(set(items.keys()), {False, True})
        self.assertEqual(items[False]["avg_unit_price"], "15.0000")
        self.assertEqual(items[True]["avg_unit_price"], "99.0000")

    def test_pricing_catalog_brief_says_expired_lots_beside_on_hand_and_nothing_where_none(self):
        views = ("products", "stock", "lots", "sales_invoice_lines", "quotes", "customers",
                 "sharepoint_files", "attachments")
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            _setup_guarded_views(conn, views)
            for n, name in ((1, "Aloe Lotion"), (2, "Aloe Soap"), (3, "Aloe Gel")):
                conn.execute(
                    "INSERT INTO biz.products (handle, item_code, name, active, source_systems, "
                    "access_class, col_class, ai_ok) VALUES (%s, %s, %s, true, 'sage', 0, 0, true)",
                    (f"api://prod/{n}", f"FG-{n}", name))
                conn.execute(
                    "INSERT INTO biz.stock (handle, product_handle, item_code, name, on_hand, "
                    "on_hand_unit, stock_source, access_class, col_class, ai_ok) VALUES "
                    "(%s, %s, %s, %s, 250, 'EA', 'sage', 0, 0, true)",
                    (f"api://prod/{n}", f"api://prod/{n}", f"FG-{n}", name))
            for h, prod, expiry, qty, unit in (
                    ("l1", 1, "2000-01-01", 4, "EA"), ("l2", 1, "2000-01-01", 3, "KG"),
                    ("l3", 2, "2999-01-01", 9, "EA"),      # not expired: no line
                    ("l4", 3, None, 9, "EA")):             # expiry unknown: no line
                conn.execute(
                    "INSERT INTO biz.lots (handle, product_handle, status, expiry_date, "
                    "remaining_quantity, remaining_unit, access_class, col_class, ai_ok) VALUES "
                    "(%s, %s, 'released', %s, %s, %s, 0, 0, true)",
                    (h, f"api://prod/{prod}", expiry, qty, unit))
        tool = _scoped_package_tool(self.dsn)
        out = tool.call(pkg.PRICING_BRIEF, {"query": "Aloe"}, actor=None)
        self.assertTrue(out["ok"], out)
        # a product row's name and item code may come back as cited values: read them as text
        said = sorted((str(p.get("item_code")), p.get("expired_in_lots")) for p in out["products"])
        # every text the tool returns is fenced as untrusted text (the prompt-injection defence)
        self.assertEqual([w for _, w in said],
                         [{"untrusted_text": "4 EA and 3 KG in expired lots"}, None, None])
        self.assertIn("FG-1", said[0][0])
        self.assertEqual({p["on_hand"] for p in out["products"]}, {"250"})

    def test_pre27c_schema_fallback_without_portal_po_number_or_stock_product_handle(self):
        views = (
            "products", "stock", "sales_invoice_lines", "quotes", "customers",
            "sharepoint_files", "attachments", "purchase_orders", "purchase_order_lines",
            "receipts", "receipt_lines", "supplier_invoices", "freight_bills", "emails", "teams_messages",
        )
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            _setup_guarded_views(
                conn,
                views,
                drop_cols={
                    "stock": {"product_handle", "stock_source"},
                    "purchase_orders": {"portal_po_number"},
                    "purchase_order_lines": {"portal_po_number"},
                },
            )
            conn.execute(
                "CREATE TABLE biz_sql.record_links (from_handle text, to_handle text, "
                "link_type text, from_type text, to_type text, tier text, withheld text[])"
            )
            conn.execute(
                "INSERT INTO biz.products (handle, item_code, name, active, access_class, col_class, ai_ok) VALUES "
                "('api://prod/1', 'SKU-1', 'Legacy Cream', true, 0, 0, true)"
            )
            conn.execute(
                "INSERT INTO biz.stock (handle, item_code, name, on_hand, on_hand_unit, access_class, col_class, ai_ok) VALUES "
                "('api://prod/1', 'SKU-1', 'Legacy Cream', 75, 'EA', 0, 0, true)"
            )
            conn.execute(
                "INSERT INTO biz.purchase_orders (handle, po_number, supplier_po_number, supplier, "
                "order_date, status, total, total_currency, pilot, access_class, col_class, ai_ok) VALUES "
                "('api://po/old', 'PO7001', '7001', 'Legacy Co', '2026-10-01', 'open', 500, 'CAD', false, 0, 0, true)"
            )

        tool = _scoped_package_tool(self.dsn)
        pout = tool.call(pkg.PRICING_BRIEF, {"query": "Legacy Cream", "since": "2026-01-01"}, actor=None)
        self.assertTrue(pout["ok"], pout)
        self.assertEqual(pout["products"][0]["on_hand"], "75")

        po_out = tool.call(pkg.PO_PACKAGE, {"po": "PO7001"}, actor=None)
        self.assertTrue(po_out["ok"], po_out)
        self.assertEqual(po_out["purchase_orders"][0]["po_number"], "PO7001")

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
