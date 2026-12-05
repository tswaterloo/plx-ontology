"""One definition of a BC pilot purchase order and one cost-sanity rule: every late-PO check,
the late list, the sidebar's late by supplier, the supplier page and the supplier lead-time
tile read the view's pilot column through the late measure or the one SQL fragment (never a
filter of their own), and the price alerts' cost guard is the one the margin measures use."""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

from operating import page_reads as pr
from operating.pg import alerts
from operating.measures import record_class_sql, where_sql
from operating.po_pilot import bc_pilot_po_sql

ROOT = Path(__file__).resolve().parents[2]
class PilotPurchaseOrder(unittest.TestCase):
    def test_the_rule_is_the_view_column(self):
        """One definition: the purchase order view's pilot column (``pilot_po``); every SQL
        reader asks it through the one fragment."""
        self.assertEqual(bc_pilot_po_sql("p"), "coalesce((to_jsonb(p) ->> 'pilot')::boolean, false)")
        self.assertEqual(bc_pilot_po_sql(),
                         "coalesce((to_jsonb(purchase_orders) ->> 'pilot')::boolean, false)")

    def test_every_late_po_read_counts_with_the_late_measure(self):
        """Served 12-01: BC's test PO100109 and BC 106001 were Home's late POs and drew a
        chase draft to the real supplier, so pilot orders were left out; 12-04 a measured run
        showed that wrong (a PO 142 days late called "not counted"): the late measure now counts
        a pilot order, flagged. Every late read (the po_late alert, Home's and the review's late
        lists, the supplier page) counts with the measure, so the convention flows through."""
        measures = json.loads((ROOT / "operating/measures.json").read_text())["measures"]
        by = {m["id"]: m for m in measures}
        # 12-04 convention (a measured run called a PO 142 days late "not counted"): a BC
        # pilot purchase order is a real order: every purchase-order measure counts it,
        # flagged as pilot (open, late, placed and spend alike)
        for mid, default in (("late_purchase_orders", True), ("open_purchase_orders", True),
                             ("purchases_ordered", True), ("purchase_orders_placed", True)):
            params = {p["id"]: p for p in by[mid].get("parameters") or ()}
            self.assertEqual((params["bc_pilot"]["excludes_where"], params["bc_pilot"]["default"]),
                             ("pilot", default), mid)
        # the per-supplier count and value count pilot orders in, their number said beside
        self.assertNotIn("NOT coalesce(pilot, false)", by["po_count_and_value_by_supplier"]["sql"])
        po_class = record_class_sql("purchase_orders")
        self.assertIn(f"FILTER (WHERE {po_class} = 'pilot') AS pilot_po_count",
                      by["po_count_and_value_by_supplier"]["sql"])
        # a test PO is no order: left out of the count and value (the record class)
        self.assertIn(f"{po_class} <> 'test'", by["po_count_and_value_by_supplier"]["sql"])
        self.assertNotIn("source_systems", by["po_count_and_value_by_supplier"]["sql"])
        # the per-person alerts count late POs with the late measure itself (pilot left out)
        alerts_late = by["open_alerts_by_person"]["sql"].split("late_po AS")[-1]
        self.assertIn("{where:late_purchase_orders}", alerts_late)
        self.assertNotIn("source_systems", alerts_late)
        late = where_sql("late_purchase_orders")
        from operating import measures as ms
        self.assertIn(late, ms.measures()["open_alerts_by_person"]["sql"])
        self.assertNotIn("pilot", late)
        # (the rule's FROM names the view ``r``: the same where, read for that alias)
        self.assertIn(where_sql("late_purchase_orders", alias="r"), alerts.RULES["po_late"].select)
        # the open-PO alerts read open_purchase_orders' rows, with no pilot guard of their own
        from operating.governed_truth import governed_where
        for rule in ("po_due", "po_undated"):
            self.assertIn(governed_where("open_purchase_orders", "r"), alerts.RULES[rule].select, rule)
            self.assertNotIn("pilot", alerts.RULES[rule].select, rule)
        for name in ("late_po_count", "late_po_list", "late_po_suppliers",
                     "alerts_late_po_count", "alerts_late_po_list", "alerts_late_po_suppliers"):
            # (the page reads name the view ``p``: the same where, read for that alias)
            self.assertIn(where_sql("late_purchase_orders", alias="p"), pr.QUERIES[name].sql, name)
        # the supplier page's open orders and totals are open_purchase_orders' rows, the
        # pilot ones flagged (``pilot``), never left out by a guard of the page's own
        for name in ("supplier_open_pos", "supplier_open_totals"):
            self.assertIn(where_sql("open_purchase_orders"), pr.QUERIES[name].sql, name)
            self.assertNotIn("NOT " + bc_pilot_po_sql(), pr.QUERIES[name].sql, name)
        self.assertIn(bc_pilot_po_sql() + " AS pilot", pr.QUERIES["supplier_open_pos"].sql)
        self.assertIn("FILTER (WHERE " + bc_pilot_po_sql() + ") AS pilot",
                      pr.QUERIES["supplier_open_totals"].sql)
        self.assertNotIn("NOT " + bc_pilot_po_sql("p"), pr.QUERIES["supplier_same_name"].sql)
        self.assertIn(governed_where("open_purchase_orders", "p"), pr.QUERIES["supplier_same_name"].sql)
        self.assertNotIn("pilot", pr.QUERIES["po_dating"].sql)
        self.assertIn(where_sql("purchases_ordered"), pr.QUERIES["supplier_buys_years"].sql)

    def test_the_lead_time_tile_reads_every_linked_receipt(self):
        """The tile read Receipt.receives links, which FileMaker receipts' POs never matched
        (its note: "FileMaker receipts carry no PO link yet"): it reads the receipts view's
        po_handle, pilot POs and receipts left out."""
        tiles = json.loads((ROOT / "operator_api/insights_builtin.json").read_text())["insights"]
        lead = next(t for t in tiles if t["id"] == "supplier_lead_time")
        self.assertIn("FROM receipts r JOIN purchase_orders p ON p.handle = r.po_handle",
                      lead["sql"])
        self.assertIn("NOT " + bc_pilot_po_sql("p"), lead["sql"])
        self.assertIn("NOT coalesce(r.pilot, false)", lead["sql"])
        self.assertNotIn("record_links", lead["sql"])
        self.assertNotIn("no PO link", lead["about"])


class CostSanity(unittest.TestCase):
    def test_the_price_alerts_leave_out_the_lines_the_margin_measures_do(self):
        measures = json.loads((ROOT / "operating/measures.json").read_text())
        wrong = next(m for m in measures["measures"] if m["id"] == "cost_looks_wrong")
        times = int(re.search(r"margin < -(\d+) \* revenue", wrong["where"]).group(1))
        self.assertEqual(times, alerts.COST_WRONG_TIMES - 1)
        self.assertIn(f"l.margin < -{times} * l.revenue", alerts.COST_LOOKS_WRONG_SQL)
        # the rule's floor takes only lines passing it; the money read uses the same one
        self.assertIn("AND NOT " + alerts.COST_LOOKS_WRONG_SQL + " THEN l.revenue - l.margin",
                      alerts._LINES)
        self.assertIn(alerts.COST_LOOKS_WRONG_SQL, pr.QUERIES["alerts_impact_top"].sql)

    def test_the_price_drop_does_not_judge_an_item_booked_at_no_cost(self):
        sql = " ".join(alerts.RULES["customer_price_drop"].select.split())
        self.assertIn("HAVING count(*) FILTER (WHERE floor > 0) * 2 >= count(*)", sql)

    def test_the_tiles_state_the_rules_thresholds(self):
        tiles = {t["id"]: t["sql"] for t in json.loads(
            (ROOT / "operator_api/insights_builtin.json").read_text())["insights"]}
        self.assertIn(f"paid < cost * {alerts.COST_TOLERANCE}", tiles["customers_below_cost"])
        self.assertIn(f"- {alerts.OWN_DROP})", tiles["customers_price_dropped"])
        self.assertIn(f"margin < -{alerts.COST_WRONG_TIMES - 1} * revenue", tiles["customers_below_cost"])
        for sql in (tiles["customers_below_cost"], tiles["customers_price_dropped"]):
            self.assertIn(f"{alerts.PRICE_DAYS}", sql)


if __name__ == "__main__":
    unittest.main()


class PilotColumnBeforeTheViewsRebuild(unittest.TestCase):
    """Review 12-02: deploys apply migrations but never rebuild the views, and every late
    list, alert and PO measure reads purchase_orders.pilot. Migration 0095 makes the column
    exist on the served tables and in the door's guarded views (as built before it, without
    pilot), backfilled by the earlier rule, so nothing errors between deploy and rebuild."""

    def test_the_migration_adds_pilot_to_the_tables_and_the_door_views(self):
        import dataclasses
        import re as re_
        import psycopg
        from operating.pg import business_views as bv
        from operating.pg import door
        from operating.tests import pg_testdb
        name, dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, name)
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(open(bv.MIGRATION, encoding="utf-8").read())
            c.execute("CREATE SCHEMA IF NOT EXISTS biz_sql")
            for table in ("purchase_orders", "purchase_order_lines"):
                old = bv.VIEWS[table]
                old = dataclasses.replace(old, cols=[x for x in old.cols if x.name != "pilot"])
                cols = ", ".join(f'"{n}" {k}' for n, k in bv.columns(old))
                c.execute(f"CREATE TABLE biz.{table} ({cols})")
                c.execute(door.view_ddl(c, old, "biz", "biz_sql"))
            for h, held in (("a", "bc"), ("b", "bc,portal"), ("c", None)):
                c.execute("INSERT INTO biz.purchase_orders (handle, source_systems, access_class,"
                          " col_class, ai_ok) VALUES (%s, %s, 0, 0, true)", (h, held))
                c.execute("INSERT INTO biz.purchase_order_lines (handle, po_handle, access_class,"
                          " col_class, ai_ok) VALUES (%s, %s, 0, 0, true)", ("l" + h, h))
            path = ROOT / "operating/pg/migrations/0095_purchase_orders_pilot.sql"
            for _ in range(2):   # applied twice: the second run changes nothing
                c.execute(path.read_text(encoding="utf-8"))
            got = dict(c.execute("SELECT handle, pilot FROM biz.purchase_orders").fetchall())
            self.assertEqual(got, {"a": True, "b": False, "c": False})
            lines = dict(c.execute("SELECT po_handle, pilot FROM biz.purchase_order_lines").fetchall())
            self.assertEqual(lines, got)
            for table in ("purchase_orders", "purchase_order_lines"):
                cols = [r[0] for r in c.execute(
                    "SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0 "
                    "AND NOT attisdropped ORDER BY attnum", (f"biz_sql.{table}",))]
                self.assertEqual(cols.count("pilot"), 1, (table, cols))
                opts = c.execute("SELECT reloptions FROM pg_class WHERE oid = %s::regclass",
                                 (f"biz_sql.{table}",)).fetchone()[0]
                self.assertIn("security_barrier=true", opts)
                # the guarded view still filters by class (its WHERE kept)
                self.assertTrue(re_.search(r"access_class", c.execute(
                    "SELECT pg_get_viewdef(%s::regclass)", (f"biz_sql.{table}",)).fetchone()[0]))
