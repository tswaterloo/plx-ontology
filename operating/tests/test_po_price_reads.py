"""The one read of a purchase order line's price (``operating.pg.po_price_reads``) on a throwaway
Postgres holding ``biz.purchase_order_lines`` and the permission classes: it answers what the line
definition states, so an unverified migrated line (NULL price, its own figure kept apart) has none,
and a row or column a reader may not open is withheld.

SYNTHETIC rows only; evidence label: isolated-fixture."""
from __future__ import annotations

import sqlite3
import unittest

from operating.pg import po_price_reads
from operating.tests import pg_testdb

SCHEMA = """
CREATE SCHEMA IF NOT EXISTS biz;
CREATE TABLE biz.access_classes (id int primary key, audience_keys text[], rec_marks text[],
  doc_marks text[], blocked boolean);
CREATE TABLE biz.col_classes (id int primary key, marks jsonb, needs jsonb);
CREATE TABLE biz.lineage (view text, handle text, object_ids text[], cites jsonb);
CREATE TABLE biz.purchase_order_lines (handle text, unit_price numeric, amount_basis text,
  stated_unit_price numeric, record_class text, access_class int, col_class int, ai_ok boolean,
  line_total numeric, ordered_quantity numeric, received_quantity numeric, uom text,
  expected_date date, expected_basis text, po_status text, po_handle text,
  unit_price_currency text);
CREATE TABLE biz.purchase_orders (handle text, total numeric, total_currency text,
  record_class text, access_class int, col_class int, ai_ok boolean);
INSERT INTO biz.access_classes VALUES (1, '{a}', '{[]}', '{}', false),
  (2, '{a}', '{"[\\"finance\\"]"}', '{}', false);
INSERT INTO biz.col_classes VALUES (0, '{}', '{}'), (1, '{"unit_price": "[\\"pii\\"]"}', '{}'),
  (2, '{}', '{"unit_price": {"audience_keys": ["b"]}}');
"""


class PoPriceReads(unittest.TestCase):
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

    def line(self, oid, price, basis="stated", *, stated_price=None, record_class="real",
             access=1, col=0, ai_ok=True):
        self.n += 1
        handle = f"p{self.n}"
        self.pg.execute("INSERT INTO biz.purchase_order_lines VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                        (handle, price, basis, stated_price, record_class, access, col, ai_ok))
        self.pg.execute("INSERT INTO biz.lineage VALUES ('purchase_order_lines', %s, %s, %s)", (
            handle, [oid, "RelSagePoDetail:x"], '{"unit_price": ["cell-%s", "row.q"]}' % handle))
        return handle

    def test_a_stated_price_is_returned_with_its_cell_on_the_typed_line(self):
        handle = self.line("PurchaseOrderLine:a", "2.500")
        got = po_price_reads.stated(self.conn, ["PurchaseOrderLine:a", "RelSagePoDetail:x"])
        self.assertEqual(list(got), ["PurchaseOrderLine:a"])        # typed lines only
        self.assertEqual((got["PurchaseOrderLine:a"]["value"],
                          got["PurchaseOrderLine:a"]["amount_basis"],
                          got["PurchaseOrderLine:a"]["l1_handle"]), ("2.5", "stated", "cell-" + handle))

    def test_an_unverified_migrated_line_states_no_price(self):
        self.line("PurchaseOrderLine:m", None, "migrated_unverified", stated_price="40.00")
        self.assertEqual(po_price_reads.stated(self.conn, ["PurchaseOrderLine:m"]), {})

    def test_withheld_rows_and_columns_are_left_out(self):
        self.line("PurchaseOrderLine:marked", "3", col=1)       # the price column is marked
        self.line("PurchaseOrderLine:needs", "3", col=2)        # a further requirement
        self.line("PurchaseOrderLine:finance", "3", access=2)
        self.line("PurchaseOrderLine:no-ai", "3", ai_ok=False)
        self.line("PurchaseOrderLine:pilot", "3", record_class="pilot")
        self.line("PurchaseOrderLine:real", "3")
        ids = ["PurchaseOrderLine:" + n for n in
               ("marked", "needs", "finance", "no-ai", "pilot", "real")]
        # withheld rows are left out; a BC pilot line is read like any other (its class is a
        # column), and so is a row whose ai_ok is false: the owner dropped the Freightcom no-AI
        # rule on 11-23 and the AI's reads no longer filter on ai_ok (8035e641e7)
        self.assertEqual(sorted(po_price_reads.stated(self.conn, ids)),
                         ["PurchaseOrderLine:no-ai", "PurchaseOrderLine:pilot",
                          "PurchaseOrderLine:real"])

    def test_two_rows_of_one_line_that_disagree_state_no_price(self):
        self.line("PurchaseOrderLine:clash", "2.50")
        self.line("PurchaseOrderLine:clash", "3.00")
        self.line("PurchaseOrderLine:same", "2.50")
        self.line("PurchaseOrderLine:same", "2.5000")
        got = po_price_reads.stated(self.conn, ["PurchaseOrderLine:clash", "PurchaseOrderLine:same"])
        self.assertEqual(list(got), ["PurchaseOrderLine:same"])
        self.assertEqual(got["PurchaseOrderLine:same"]["value"], "2.5")

    def test_a_store_without_the_views_and_no_ids_state_nothing(self):
        self.assertEqual(po_price_reads.stated(sqlite3.connect(":memory:"),
                                               ["PurchaseOrderLine:a"]), {})
        self.assertEqual(po_price_reads.stated(self.conn, []), {})


if __name__ == "__main__":
    unittest.main()
