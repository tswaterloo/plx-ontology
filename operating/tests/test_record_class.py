"""The record class (``record_class``: real, pilot, test, unknown): one column on every
business record view, computed in one place (``business_views.classify`` from
``test_records.record_class``, the BC-only rule ``business_views.bc_only`` and the named
test-record lists), and one statement in the measures of how each class is counted (test
left out and said, pilot counted and flagged). The counts run on a throwaway Postgres."""
from __future__ import annotations

import importlib
import json
import pkgutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import operating.pg as pg_pkg
from operating import measures as ms
from operating import test_records as tr
from operating.pg import business_views as bv
from operating.pg import business_views_code as code
from operating.pg import record_class as rc

# every view of a business record: orders, invoices, purchase orders, receipts, shipments,
# receivables and payables, heads and lines; parties, items, production, stock and prices
# (contract C3: a view is classed unless it says why its rows are no business record)
RECORD_VIEWS = {
    "sales_orders", "sales_order_lines", "sales_invoices", "sales_invoice_lines",
    "purchase_orders", "purchase_order_lines", "receipts", "receipt_lines",
    "supplier_invoices", "shipments", "customer_balances", "supplier_balances",
    "receivable_documents", "stock", "lots", "purchase_invoices", "sales_history",
    "customers", "suppliers", "products", "batches", "assembly_orders", "quotes",
    "freight_bills", "certificates_of_analysis", "batch_materials", "formulations",
    "formulation_ingredients", "raw_material_specs", "rd_samples", "projects",
    "selling_prices", "stock_movements", "bin_stock", "stock_history", "stock_monthly",
    "lot_stock", "item_stock_by_location", "bom_components", "sharepoint_list_items",
    "gl_postings", "unit_conversions", "finished_products",
}


def _all_views() -> dict:
    for m in pkgutil.iter_modules(pg_pkg.__path__):
        if m.name.startswith("business_views"):
            importlib.import_module(f"operating.pg.{m.name}")
    return bv.VIEWS


def rec(binding: str, oid: str = "o1") -> bv.Rec:
    return bv.Rec(object_id=oid, object_type="T", binding=binding, audience_key="a")


class OneClassPerRecord(unittest.TestCase):
    def test_every_business_record_view_carries_the_one_class_column(self):
        views = _all_views()
        self.assertEqual({n for n, v in views.items() if v.classed}, RECORD_VIEWS)
        for name in RECORD_VIEWS:
            cols = [c.name for c in views[name].cols]
            for col in ("pilot", "is_test", "record_class"):
                self.assertEqual(cols.count(col), 1, (name, col))

    def test_the_class_reads_test_before_pilot_and_never_guesses_real(self):
        self.assertEqual(tr.record_class(test=True, pilot=True), "test")
        self.assertEqual(tr.record_class(test=True, pilot=None), "test")
        self.assertEqual(tr.record_class(test=False, pilot=True), "pilot")
        self.assertEqual(tr.record_class(test=False, pilot=False), "real")
        self.assertEqual(tr.record_class(test=False, pilot=None), "unknown")
        self.assertEqual(set(tr.CLASSES), {"real", "pilot", "test", "unknown"})

    def test_bc_only_is_bc_alone_and_unknown_without_a_named_system(self):
        self.assertIsNone(rc.bc_only([]))
        self.assertIsNone(rc.bc_only([rec("")]))
        self.assertFalse(rc.bc_only([rec("sage.orders")]))
        self.assertTrue(rc.bc_only([rec("bc.sales_orders")]))
        self.assertFalse(rc.bc_only([rec("bc.purchase_orders", "b"), rec("portal.pos", "d")]))
        # a copy that holds no document of its own (a never-sent draft) does not make it real
        self.assertTrue(rc.bc_only([rec("bc.purchase_orders", "b"), rec("portal.pos", "d")],
                                   holds_nothing=("d",)))

    def test_classify_reads_the_rows_labels_parties_and_the_named_lists(self):
        def row(**values):
            r = bv.Row()
            r.values.update(values)
            return r

        plain = row(order_number="SO-1001", customer="Acme Supply")
        self.assertEqual(rc.classify(plain, None, pilot=False, labels=("order_number",),
                                     parties=("customer",)), "real")
        self.assertEqual((plain.values["pilot"], plain.values["is_test"]), (False, False))
        bc = row(order_number="SO-1002", customer="Acme Supply")
        self.assertEqual(rc.classify(bc, None, pilot=True, labels=("order_number",),
                                     parties=("customer",)), "pilot")
        self.assertTrue(bc.values["pilot"])
        uat = row(order_number="UAT-77", customer="Acme Supply")
        self.assertEqual(rc.classify(uat, None, pilot=True, labels=("order_number",)), "test")
        party = row(order_number="SO-1003", customer="Test Customer")
        self.assertEqual(rc.classify(party, None, pilot=False, labels=("order_number",),
                                     parties=("customer",)), "test")
        unread = row(order_number="SO-1004")
        self.assertEqual(rc.classify(unread, None, pilot=None, labels=("order_number",)),
                         "unknown")
        self.assertFalse(unread.values["pilot"])
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "list.json"
            path.write_text(json.dumps({"version": 3, "records": ["SO-1005"]}))
            with mock.patch.object(tr, "REPO_LIST", path):
                named = row(order_number="so-1005")
                self.assertEqual(rc.classify(named, None, pilot=False,
                                             labels=("order_number",)), "test")

    def test_a_batch_is_judged_on_its_products_name_as_the_product_itself_is(self):
        labels = _all_views()["batches"].labels
        self.assertIn("product", labels)

        def batch(product):
            r = bv.Row()
            r.values.update(batch_code="B-1", lot_number="L-1", item_code="BULK-1", product=product)
            return r

        retired = batch("Calm Serum Base (DO NOT USE)")
        self.assertEqual(rc.classify(retired, None, pilot=False, labels=labels), "test")
        self.assertTrue(retired.values["is_test"])
        self.assertEqual(rc.classify(batch("Calm Serum Base"), None, pilot=False, labels=labels),
                         "real")
        self.assertEqual(rc.classify(batch("Test Kitchen Base"), None, pilot=False, labels=labels),
                         "real")   # a real name with the word in it is no test (test_records)

    def test_a_row_its_builder_left_unclassified_is_unknown_never_real(self):
        def build(rd, as_of):
            r = bv.Row()
            r.values["order_number"] = "SO-9"
            yield r

        with self.assertLogs(level="WARNING"):
            got = list(rc.classed_rows("sales_orders", build)(None, None))
        self.assertEqual(got[0].values["record_class"], "unknown")

    def test_the_repository_list_names_only_what_a_source_marks_and_moves_the_prints(self):
        data = json.loads(tr.REPO_LIST.read_text(encoding="utf-8"))
        self.assertIsInstance(data.get("version"), int)
        self.assertIsInstance(data.get("records"), list)
        self.assertIn("source system", data.get("note", ""))
        views = _all_views()
        before = {n: code.fingerprint(v) for n, v in views.items()}
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "list.json"
            path.write_text(json.dumps({"version": data["version"] + 1, "records": ["X-1"]}))
            with mock.patch.object(tr, "REPO_LIST", path):
                self.assertNotEqual(tr.list_version(), "")
                after = {n: code.fingerprint(v) for n, v in views.items()}
        moved = {n for n in views if before[n] != after[n]}
        self.assertEqual(moved, RECORD_VIEWS)


class MeasuresCountByClass(unittest.TestCase):
    def test_every_measure_over_a_record_view_says_how_each_class_is_counted(self):
        over = [m for m in ms.measures().values() if m.get("view") in RECORD_VIEWS
                and ms.effective_where(m)]
        self.assertTrue(over)
        for m in over:
            params = {p["id"]: p for p in ms.parameters_of(m)}
            self.assertIn("test_records", params, m["id"])
            test = params["test_records"]
            self.assertIs(test.get("default"), False, m["id"])
            self.assertIn("record_class", test["excludes_where"], m["id"])
            self.assertIn("'test'", test["excludes_where"], m["id"])
            if "bc_pilot" in params:
                # one default for every measure: a pilot record is counted (record_class
                # says which); bc_pilot=false is the named choice that leaves it out
                self.assertIs(params["bc_pilot"].get("default"), True, m["id"])
                self.assertTrue(params["bc_pilot"].get("says"), m["id"])
            # the class is read plain, as its column: no flag fallback, no whole-row read
            self.assertNotIn("is_test", ms.effective_where(m), m["id"])
            self.assertNotIn("to_jsonb", test["excludes_where"], m["id"])

    def test_counts_leave_test_and_pilot_out_and_count_unknown_flagged(self):
        try:
            import psycopg
            from operating.tests import pg_testdb
            name, dsn = pg_testdb.create_db()
        except Exception as exc:  # no Postgres here: the module's other tests still run
            self.skipTest(f"no Postgres server: {exc}")
        self.addCleanup(pg_testdb.drop_db, name)
        c = psycopg.connect(dsn, autocommit=True)
        self.addCleanup(c.close)
        c.execute("CREATE TABLE sales_orders (handle text, status text, order_type text, "
                  "of_record boolean, days_late int, source_systems text, open_state text, "
                  "undated boolean, pilot boolean, is_test boolean, record_class text)")
        rows = [("real", False, False), ("pilot", True, False), ("test", False, True),
                ("unknown", False, False)]
        for cls, pilot, test in rows:
            c.execute("INSERT INTO sales_orders VALUES (%s, 'open', 'standard', true, 3, "
                      "'sage', 'live', false, %s, %s, %s)", (cls, pilot, test, cls))

        def handles(where):
            return sorted(r[0] for r in c.execute(
                f"SELECT handle FROM sales_orders WHERE {where}").fetchall())

        # one default for every measure: real and pilot records (and the unclassifiable,
        # flagged); test records are left out and said
        self.assertEqual(handles(ms.where_sql("open_orders")), ["pilot", "real", "unknown"])
        self.assertEqual(handles(ms.where_sql("late_orders")), ["pilot", "real", "unknown"])
        left = {p["id"]: handles(w) for p, w in ms.left_out_sql("open_orders")}
        self.assertEqual(left["test_records"], ["test"])
        self.assertNotIn("bc_pilot", left)   # nothing of the pilot class is left out
        self.assertEqual(handles(ms.counted_where("open_orders", {"bc_pilot": False})),
                         ["real", "unknown"])
        # counted in when the reader asks for them, and the alias form reads the same
        self.assertEqual(handles(ms.counted_where("open_orders", {"test_records": True})),
                         ["pilot", "real", "test", "unknown"])
        self.assertEqual(sorted(r[0] for r in c.execute(
            "SELECT o.handle FROM sales_orders o WHERE "
            + ms.where_sql("open_orders", alias="o")).fetchall()), ["pilot", "real", "unknown"])


    def test_the_class_column_leaves_the_same_test_rows_out_of_every_order_measure(self):
        """A sales_orders table keeps its test orders out of every order measure and says
        how many, by the plain ``record_class`` column (12-05 review: open_orders 397 -> 400);
        an unclassed row is counted, never guessed a test."""
        try:
            import psycopg
            from operating.tests import pg_testdb
            name, dsn = pg_testdb.create_db()
        except Exception as exc:  # no Postgres here: the module's other tests still run
            self.skipTest(f"no Postgres server: {exc}")
        self.addCleanup(pg_testdb.drop_db, name)
        c = psycopg.connect(dsn, autocommit=True)
        self.addCleanup(c.close)
        c.execute("CREATE TABLE sales_orders (handle text, status text, order_type text, "
                  "of_record boolean, days_late int, source_systems text, open_state text, "
                  "order_date date, value numeric, record_class text)")
        for h, cls in (("real", "real"), ("test", "test"), ("unflagged", None)):
            c.execute("INSERT INTO sales_orders VALUES (%s, 'open', 'standard', true, 3, "
                      "'sage', 'live', '2026-11-01', 10, %s)", (h, cls))

        def handles(where):
            return sorted(r[0] for r in c.execute(
                f"SELECT handle FROM sales_orders WHERE {where}").fetchall())

        for measure in ("open_orders", "late_orders", "orders_booked", "order_value_booked"):
            self.assertEqual(handles(ms.where_sql(measure)), ["real", "unflagged"], measure)
            left = {p["id"]: handles(w) for p, w in ms.left_out_sql(measure)}
            self.assertEqual(left["test_records"], ["test"], measure)
        # the one text, from the one place it is made
        for m in ms.measures().values():
            for p in ms.parameters_of(m):
                if p["id"] == "test_records":
                    self.assertEqual(p["excludes_where"],
                                     f"{ms.record_class_sql(m['view'])} = 'test'", m["id"])


if __name__ == "__main__":
    unittest.main()
