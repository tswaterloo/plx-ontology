"""The one read of a purchase order line (``operating.pg.po_line_reads``) on a throwaway Postgres
holding ``biz.purchase_order_lines``, ``biz.purchase_orders`` and the permission classes: it states
what the definitions state (price, quantities, expected date, the order's status and total, each
with the cell to cite), an unverified line has no price but still states its quantities, a column
a reader may not open is not stated, and rows that state a figure differently are still
answered: that figure None, every row's figures in ``copies``.

SYNTHETIC rows only; evidence label: isolated-fixture."""
from __future__ import annotations

import sqlite3
import unittest

from operating.pg import po_line_reads
from operating.tests import pg_testdb
from operating.tests.test_po_price_reads import SCHEMA as PRICE_SCHEMA

SCHEMA = PRICE_SCHEMA.replace(
    "(0, '{}', '{}'),", "(0, '{}', '{}'), (3, '{\"received_quantity\": \"pii\"}', '{}'),")
LINE = "PurchaseOrderLine:"


class PoLineReads(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        from operating.pg.sqlite_compat import PgCompatConnection
        cls.name, cls.dsn = pg_testdb.create_db()
        with psycopg.connect(cls.dsn, autocommit=True) as pg:
            pg_testdb.apply_migrations(pg, pg_testdb.ontology_migrations())
            pg.execute(SCHEMA)
        cls.conn = PgCompatConnection(cls.dsn)

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()
        pg_testdb.drop_db(cls.name)

    def setUp(self):
        import psycopg
        self.pg = psycopg.connect(self.dsn, autocommit=True)
        self.addCleanup(self.pg.close)
        for table in ("purchase_order_lines", "purchase_orders", "lineage"):
            self.pg.execute(f"DELETE FROM biz.{table}")
        self.n = 0

    def order(self, handle="po1", total="500.00", *, col=0, access=1):
        self.pg.execute("INSERT INTO biz.purchase_orders VALUES (%s,%s,'CAD','real',%s,%s,true)",
                        (handle, total, access, col))
        self.pg.execute("INSERT INTO biz.lineage VALUES ('purchase_orders', %s, %s, %s)",
                        (handle, [], '{"total": ["po-cell-%s"]}' % handle))

    def line(self, oid, price="2.5", *, basis="stated", ordered="10", received="4",
             status="open", expected="2026-11-30", expected_basis="bc_expected_receipt_date",
             col=0, po="po1"):
        self.n += 1
        handle = f"l{self.n}"
        self.pg.execute(
            "INSERT INTO biz.purchase_order_lines (handle, unit_price, amount_basis, record_class, "
            "access_class, col_class, ai_ok, ordered_quantity, received_quantity, uom, "
            "expected_date, expected_basis, po_status, po_handle, unit_price_currency) "
            "VALUES (%s,%s,%s,'real',1,%s,true,%s,%s,'kg',%s,%s,%s,%s,'CAD')",
            (handle, price, basis, col, ordered, received, expected, expected_basis, status, po))
        cites = ('{"unit_price": ["p-%s"], "ordered_quantity": ["o-%s"], '
                 '"received_quantity": ["r-%s"], "expected_date": ["e-%s"], "po_status": ["s-%s"]}'
                 % ((handle,) * 5))
        self.pg.execute("INSERT INTO biz.lineage VALUES ('purchase_order_lines', %s, %s, %s)",
                        (handle, [oid], cites))
        return handle

    def test_a_line_states_its_figures_and_the_orders_with_their_cells(self):
        self.order()
        h = self.line(LINE + "a")
        row = po_line_reads.stated(self.conn, [LINE + "a", "RelSagePoDetail:x"])[LINE + "a"]
        self.assertEqual((row["unit_price"], row["amount_basis"], row["currency"]),
                         ("2.5", "stated", "CAD"))
        self.assertEqual((row["ordered_quantity"], row["received_quantity"], row["uom"]),
                         ("10", "4", "kg"))
        self.assertEqual((row["expected_date"], row["expected_basis"], row["po_status"]),
                         ("2026-11-30", "bc_expected_receipt_date", "open"))
        self.assertEqual((row["po_total"], row["po_total_currency"]), ("500", "CAD"))
        self.assertEqual(row["handles"]["received_quantity"], "r-" + h)
        self.assertEqual(row["handles"]["po_total"], "po-cell-po1")

    def test_an_unverified_line_has_no_price_but_its_quantities_and_status(self):
        self.order()
        self.line(LINE + "m", None, basis="migrated_unverified")
        row = po_line_reads.stated(self.conn, [LINE + "m"])[LINE + "m"]
        self.assertIsNone(row["unit_price"])
        self.assertIsNone(row["handles"]["unit_price"])
        self.assertEqual((row["amount_basis"], row["ordered_quantity"], row["po_status"]),
                         ("migrated_unverified", "10", "open"))
        self.assertEqual(po_line_reads.unit_prices(self.conn, [LINE + "m"]), {})

    def test_a_closed_order_states_closed_and_a_zero_received_is_a_stated_zero(self):
        self.order()
        self.line(LINE + "c", status="closed", received="0")
        row = po_line_reads.stated(self.conn, [LINE + "c"])[LINE + "c"]
        self.assertEqual((row["po_status"], row["received_quantity"]), ("closed", "0"))

    def test_a_marked_column_is_not_stated_and_has_no_cell(self):
        self.order()
        self.line(LINE + "p", col=3)                    # received_quantity carries a marking
        row = po_line_reads.stated(self.conn, [LINE + "p"])[LINE + "p"]
        self.assertIsNone(row["received_quantity"])
        self.assertIsNone(row["handles"]["received_quantity"])
        self.assertEqual(row["ordered_quantity"], "10")

    def test_an_order_total_its_reader_may_not_open_is_not_stated(self):
        self.order(access=2)                            # a finance-marked order row
        self.line(LINE + "f")
        row = po_line_reads.stated(self.conn, [LINE + "f"])[LINE + "f"]
        self.assertIsNone(row["po_total"])
        self.assertIsNone(row["handles"]["po_total"])

    def test_rows_of_one_line_that_differ_are_answered_with_every_copy(self):
        self.order()
        h1 = self.line(LINE + "x", received="4")
        h2 = self.line(LINE + "x", received="7")
        self.line(LINE + "same", received="4")
        self.line(LINE + "same", received="4.000")
        got = po_line_reads.stated(self.conn, [LINE + "x", LINE + "same"])
        self.assertEqual(sorted(got), [LINE + "same", LINE + "x"])   # never dropped (D10)
        self.assertNotIn("copies", got[LINE + "same"])
        row = got[LINE + "x"]
        # the figure the rows differ on: none chosen, each listed with its row; the rest stand
        self.assertIsNone(row["received_quantity"])
        self.assertIsNone(row["handles"]["received_quantity"])
        self.assertEqual(row["ordered_quantity"], "10")
        self.assertEqual(sorted((c["handle"], c["received_quantity"]) for c in row["copies"]),
                         sorted([(h1, "4"), (h2, "7")]))

    def test_a_store_without_the_views_and_no_ids_state_nothing(self):
        self.assertEqual(po_line_reads.stated(sqlite3.connect(":memory:"), [LINE + "a"]), {})
        self.assertEqual(po_line_reads.stated(self.conn, []), {})


if __name__ == "__main__":
    unittest.main()
