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
from operating.measures import left_out_sql, record_class_sql, where_sql
from operating.measures import bc_pilot_sql, pilot_or_test_sql
from operating.po_pilot import bc_pilot_po_sql

ROOT = Path(__file__).resolve().parents[2]
class PilotPurchaseOrder(unittest.TestCase):
    def test_the_rule_is_the_view_column(self):
        """One definition: the record class the measures leave out (``bc_pilot``), never the
        raw ``pilot`` flag (a test record that BC alone holds is a test, not a pilot); every
        SQL reader asks it through the one fragment."""
        self.assertEqual(bc_pilot_po_sql("p"), f"({record_class_sql('p')} = 'pilot')")
        self.assertEqual(bc_pilot_po_sql(), f"({record_class_sql('purchase_orders')} = 'pilot')")
        from operating import measures
        bucket = {p["id"]: p for p in measures.parameters_of(
            measures.measures()["open_purchase_orders"])}["bc_pilot"]["excludes_where"]
        self.assertEqual(f"({bucket})", bc_pilot_po_sql())

    def test_one_pilot_definition_for_every_record_kind(self):
        """The invoice, line, receipt and shipment readers ask the same class as the purchase
        orders: ``bc_pilot_sql`` (the class is pilot) and ``pilot_or_test_sql`` (a read that
        leaves out what every measure leaves out by default), through the ``{pilot:}`` and
        ``{pilot_or_test:}`` fills, and the measures' bc_pilot exclusions say the same text."""
        from operating import measures as ms
        for view in ("sales_invoices", "sales_invoice_lines", "receipts", "shipments",
                     "supplier_invoices", "purchase_orders"):
            self.assertEqual(bc_pilot_sql(view), f"({record_class_sql(view)} = 'pilot')")
            self.assertEqual(bc_pilot_po_sql(view), bc_pilot_sql(view))
            self.assertEqual(pilot_or_test_sql(view), f"({record_class_sql(view)} IN ('pilot', 'test'))")
            self.assertEqual(ms.fill("{pilot:x} {pilot_or_test:x}"),
                             bc_pilot_sql("x") + " " + pilot_or_test_sql("x"))
        # every measure's bc_pilot exclusion is that class over its own view
        for mid, m in ms.measures().items():
            if m.get("source") or m.get("sql") or not m.get("view"):
                continue
            for p in ms.parameters_of(m):
                if p["id"] == "bc_pilot":
                    self.assertEqual(f"({p['excludes_where']})", bc_pilot_sql(m["view"]), mid)

    def test_the_class_reads_the_flags_of_a_table_built_before_it(self):
        """A test record that BC alone holds is flagged pilot and classed test: the pilot read
        leaves it to the test rule, the left-out read leaves it out either way."""
        sql = bc_pilot_sql("t")
        self.assertIn("(to_jsonb(t) ->> 'is_test') = 'true' THEN 'test'", sql)
        self.assertLess(sql.index("'is_test'"), sql.index("'pilot') = 'true'"))
        self.assertIn("IN ('pilot', 'test')", pilot_or_test_sql("t"))

    def test_the_one_definition_sorts_rows_the_same_in_postgres(self):
        """On real rows, a table with the class and one built before it: pilot is the class
        pilot; the left-out read adds test, so a BC record a test rule marks (flagged pilot,
        classed test) stays out of both counts of a pilot-or-test read."""
        try:
            import psycopg
            from operating.tests import pg_testdb
            name, dsn = pg_testdb.create_db()
        except Exception as exc:  # no Postgres server: the SQL-text tests still run
            self.skipTest(f"no Postgres server: {exc}")
        self.addCleanup(pg_testdb.drop_db, name)
        c = psycopg.connect(dsn, autocommit=True)
        self.addCleanup(c.close)
        c.execute("CREATE TABLE inv (id int, pilot boolean, record_class text)")
        rows = [(1, False, "real"), (2, True, "pilot"), (3, True, "test"), (4, False, "test"),
                (5, None, "unknown"), (6, None, None)]
        for r in rows:
            c.execute("INSERT INTO inv VALUES (%s, %s, %s)", r)
        c.execute("CREATE TABLE old_inv (id int, pilot boolean, is_test boolean)")
        for r in [(1, False, False), (2, True, False), (3, True, True), (4, False, True),
                  (5, None, None)]:
            c.execute("INSERT INTO old_inv VALUES (%s, %s, %s)", r)

        def ids(table, cond):
            return [r[0] for r in c.execute(f"SELECT id FROM {table} WHERE {cond} ORDER BY id")]
        self.assertEqual(ids("inv", bc_pilot_sql("inv")), [2])
        self.assertEqual(ids("inv", pilot_or_test_sql("inv")), [2, 3, 4])
        self.assertEqual(ids("inv", "NOT " + pilot_or_test_sql("inv")), [1, 5, 6])
        # a table built before the class: the flags it held read the same way
        self.assertEqual(ids("old_inv", bc_pilot_sql("old_inv")), [2])
        self.assertEqual(ids("old_inv", "NOT " + pilot_or_test_sql("old_inv")), [1, 5])
        # through an alias, as the readers write it
        got = [r[0] for r in c.execute(
            f"SELECT i.id FROM inv i WHERE {bc_pilot_sql('i')} ORDER BY i.id")]
        self.assertEqual(got, [2])

    def test_every_late_po_read_counts_with_the_late_measure(self):
        """Served 12-01: BC's test PO100109 and BC 106001 were Home's late POs and drew a
        chase draft to the real supplier; 12-05 a 1,000 kg CA$664,210 pilot order stood among
        Home's 9 late POs while revenue left pilot out. One default for every measure: a pilot
        order is left out and said, and every late read (the po_late alert, Home's and the
        review's late lists, the supplier page) counts with the measure, so it flows through."""
        measures = json.loads((ROOT / "operating/measures.json").read_text())["measures"]
        by = {m["id"]: m for m in measures}
        # a BC pilot purchase order is left out by every purchase-order measure (open, late,
        # placed and spend alike), by the one record class, and said with its count
        po_class = record_class_sql("purchase_orders")
        for mid in ("late_purchase_orders", "open_purchase_orders", "purchases_ordered",
                    "purchase_orders_placed"):
            params = {p["id"]: p for p in by[mid].get("parameters") or ()}
            self.assertEqual((params["bc_pilot"]["excludes_where"], params["bc_pilot"]["default"]),
                             (f"{po_class} = 'pilot'", False), mid)
        # the per-supplier count and value leave pilot orders out, their number said beside
        self.assertIn(f"FILTER (WHERE {po_class} <> 'pilot') AS po_count",
                      by["po_count_and_value_by_supplier"]["sql"])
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
        self.assertIn(f"({po_class} = 'pilot') IS NOT TRUE", late)
        # (the rule's FROM names the view ``r``: the same where, read for that alias)
        self.assertIn(where_sql("late_purchase_orders", alias="r"), alerts.RULES["po_late"].select)
        # the open-PO alerts read open_purchase_orders' rows, with no pilot guard of their own
        from operating.governed_truth import governed_where
        for rule in ("po_due", "po_undated"):
            self.assertIn(governed_where("open_purchase_orders", "r"), alerts.RULES[rule].select, rule)
            self.assertNotIn("NOT " + bc_pilot_po_sql("r"), alerts.RULES[rule].select, rule)
        for name in ("late_po_count", "late_po_list", "late_po_suppliers",
                     "alerts_late_po_count", "alerts_late_po_list", "alerts_late_po_suppliers"):
            # (the page reads name the view ``p``: the same where, read for that alias)
            self.assertIn(where_sql("late_purchase_orders", alias="p"), pr.QUERIES[name].sql, name)
        # the supplier page's open orders and totals are open_purchase_orders' rows: the
        # measure leaves pilot out, the page counts the ones left out beside (``pilot``) from
        # the measure's own bucket, never by a guard of the page's own
        for name in ("supplier_open_pos", "supplier_open_totals"):
            self.assertIn(where_sql("open_purchase_orders"), pr.QUERIES[name].sql, name)
            self.assertNotIn("NOT " + bc_pilot_po_sql(), pr.QUERIES[name].sql, name)
        self.assertIn(bc_pilot_po_sql() + " AS pilot", pr.QUERIES["supplier_open_pos"].sql)
        left_out = dict((p["id"], w) for p, w in left_out_sql("open_purchase_orders"))["bc_pilot"]
        self.assertIn(f"FILTER (WHERE {left_out}) AS pilot", pr.QUERIES["supplier_open_totals"].sql)
        self.assertNotIn("NOT " + bc_pilot_po_sql("p"), pr.QUERIES["supplier_same_name"].sql)
        self.assertIn(governed_where("open_purchase_orders", "p"), pr.QUERIES["supplier_same_name"].sql)
        self.assertIn(governed_where("open_purchase_orders", "p"), pr.QUERIES["po_dating"].sql)
        self.assertIn(where_sql("purchases_ordered"), pr.QUERIES["supplier_buys_years"].sql)

    def test_the_lead_time_tile_reads_every_linked_receipt(self):
        """The tile read Receipt.receives links, which FileMaker receipts' POs never matched
        (its note: "FileMaker receipts carry no PO link yet"): it reads the receipts view's
        po_handle, pilot POs and receipts left out."""
        tiles = json.loads((ROOT / "operator_api/insights_builtin.json").read_text())["insights"]
        from operating import measures as ms
        lead = next(t for t in tiles if t["id"] == "supplier_lead_time")
        self.assertIn("FROM receipts r JOIN purchase_orders p ON p.handle = r.po_handle",
                      lead["sql"])
        self.assertIn("NOT {pilot:p}", lead["sql"])
        self.assertIn("NOT " + bc_pilot_po_sql("p"), ms.fill(lead["sql"]))
        # one definition on both sides of the join: the receipt's class, never its raw flag
        self.assertIn("NOT {pilot:r}", lead["sql"])
        self.assertIn("NOT " + bc_pilot_sql("r"), ms.fill(lead["sql"]))
        self.assertNotIn("r.pilot", lead["sql"])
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
