"""The one read of stock for typed-graph readers (``operating.pg.stock_reads``) on a throwaway
Postgres holding the business views' tables and permission classes: it answers what ``biz.stock``
and ``biz.lots`` state (the stock definition), as the definition leaves things out: a figure no
source states (never 0), a BC pilot or test record, a row or column a reader may not open, an
expired lot (judged on the day it is read).

SYNTHETIC rows only; evidence label: isolated-fixture."""
from __future__ import annotations

from datetime import date, timedelta
import sqlite3
import unittest

from operating import autopilot_queue
from operating.pg import stock_reads
from operating.tests import pg_testdb
from operating.tests import test_autopilot as ta

SCHEMA = """
CREATE SCHEMA IF NOT EXISTS biz;
CREATE TABLE biz.access_classes (id int primary key, audience_keys text[], rec_marks text[],
  doc_marks text[], blocked boolean);
CREATE TABLE biz.col_classes (id int primary key, marks jsonb, needs jsonb);
CREATE TABLE biz.lineage (view text, handle text, object_ids text[], cites jsonb);
CREATE TABLE biz.stock (handle text, on_hand numeric, on_hand_unit text, status text,
  record_class text, access_class int, col_class int, ai_ok boolean);
CREATE TABLE biz.lots (handle text, status text, expiry_date date, remaining_quantity numeric,
  remaining_unit text, record_class text, access_class int, col_class int, ai_ok boolean,
  product_handle text);
INSERT INTO biz.access_classes VALUES (1, '{a}', '{[]}', '{}', false),
  (2, '{a}', '{"[\\"finance\\"]"}', '{}', false), (3, '{a}', '{[]}', '{doc}', false),
  (4, '{a}', '{[]}', '{}', true);
INSERT INTO biz.col_classes VALUES (0, '{}', '{}'), (1, '{"on_hand": "[\\"pii\\"]"}', '{}'),
  (2, '{}', '{"remaining_quantity": {"audience_keys": ["b"]}}');
"""


class StockReads(unittest.TestCase):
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
        for table in ("stock", "lots", "lineage"):
            self.pg.execute(f"DELETE FROM biz.{table}")
        self.n = 0

    def item(self, objects, on_hand, unit="kg", *, record_class="real", access=1, col=0,
             ai_ok=True, status="stated"):
        self.n += 1
        handle = f"s{self.n}"
        self.pg.execute("INSERT INTO biz.stock VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                        (handle, on_hand, unit, status, record_class, access, col, ai_ok))
        self.pg.execute("INSERT INTO biz.lineage VALUES ('stock', %s, %s, %s)", (
            handle, objects, '{"on_hand": ["cell-%s", "row.q"]}' % handle))
        return handle

    def lot(self, objects, remaining, expiry, status="released", unit="kg", *,
            record_class="real", access=1, col=0, product=None):
        self.n += 1
        handle = f"l{self.n}"
        self.pg.execute("INSERT INTO biz.lots VALUES (%s, %s, %s, %s, %s, %s, %s, %s, true, %s)",
                        (handle, status, expiry, remaining, unit, record_class, access, col,
                         product))
        self.pg.execute("INSERT INTO biz.lineage VALUES ('lots', %s, %s, %s)", (
            handle, objects, '{"remaining_quantity": ["cell-%s", "row.q"]}' % handle))

    def test_an_item_states_the_definitions_figure_on_every_record_of_it(self):
        handle = self.item(["Product:a", "Product:b", "RelSageIcItemLocation:x"], "12.500")
        got = stock_reads.stated(self.conn, stock_reads.ITEM, ["Product:a", "Product:b"])
        self.assertEqual(sorted(got), ["Product:a", "Product:b"])
        row = got["Product:b"]
        self.assertEqual((row["value"], row["unit"], row["l1_handle"], row["markings"]),
                         ("12.5", "kg", "cell-" + handle, "[]"))
        every = stock_reads.stated(self.conn, stock_reads.ITEM, object_type="Product")
        self.assertEqual(sorted(every), ["Product:a", "Product:b"])   # records of that type only
        self.assertEqual(stock_reads.as_values(got)["Product:a"]["props"]["quantity_on_hand"][0],
                         got["Product:a"])

    def test_a_figure_no_source_states_is_absent_never_zero(self):
        self.item(["Product:none"], None, None, status="not_stated")
        self.item(["Product:zero"], "0")
        got = stock_reads.stated(self.conn, stock_reads.ITEM, ["Product:none", "Product:zero"])
        self.assertEqual(list(got), ["Product:zero"])          # a stated 0 is a figure
        self.assertEqual(got["Product:zero"]["value"], "0")

    def test_test_records_and_rows_a_reader_may_not_open_are_left_out_and_a_pilot_one_is_read(self):
        self.item(["Product:pilot"], "5", record_class="pilot")
        self.item(["Product:test"], "5", record_class="test")
        self.item(["Product:finance"], "5", access=2)
        self.item(["Product:doc"], "5", access=3)
        self.item(["Product:blocked"], "5", access=4)       # held for the AI only on ai_ok
        self.item(["Product:no-ai"], "5", ai_ok=False)
        self.item(["Product:marked"], "5", col=1)           # the figure's own column is marked
        self.item(["Product:real"], "5")
        ids = ["Product:pilot", "Product:test", "Product:finance", "Product:doc",
               "Product:no-ai", "Product:marked", "Product:real"]
        got = stock_reads.stated(self.conn, stock_reads.ITEM, ids)
        # 11-23: Freightcom is read like any other data (no ai_ok filter): a row with
        # ai_ok false is read as any other row (12-16, view_reads.READABLE)
        self.assertEqual(sorted(got), ["Product:no-ai", "Product:pilot", "Product:real"])

    def test_an_expired_lot_is_unavailable_judged_the_day_it_is_read(self):
        today = date.today()
        self.lot(["Lot:past"], "9", today - timedelta(days=10))
        self.lot(["Lot:future"], "9", today + timedelta(days=10))
        self.lot(["Lot:stored"], "9", today + timedelta(days=10), status="expired")
        self.lot(["Lot:unstated"], None, today + timedelta(days=10))
        self.lot(["Lot:pilot"], "9", today + timedelta(days=10), record_class="pilot")
        self.lot(["Lot:column"], "9", today + timedelta(days=10), col=2)
        got = stock_reads.stated(self.conn, stock_reads.LOT, [
            "Lot:past", "Lot:future", "Lot:stored", "Lot:unstated", "Lot:pilot", "Lot:column"])
        self.assertEqual(list(got), ["Lot:future", "Lot:pilot"])   # a pilot lot is read
        self.assertEqual((got["Lot:future"]["state"], got["Lot:future"]["value"],
                          got["Lot:future"]["expiry"]),
                         ("released", "9", str(today + timedelta(days=10))))

    def expired_line(self, product="p1"):
        rows = self.pg.execute(stock_reads.expired_in_lots_sql("biz"), {"handle": product})
        return stock_reads.expired_words([{"unit": u, "quantity": q} for u, q in rows.fetchall()])

    def test_expired_lots_are_said_beside_an_on_hand_that_still_counts_them(self):
        past, soon = date.today() - timedelta(days=3), date.today() + timedelta(days=30)
        self.item(["Product:a"], "20")
        self.lot(["Lot:x"], "4", past, product="p1")
        self.lot(["Lot:y"], "2.5", past, status="expired", product="p1")   # QC says expired
        self.lot(["Lot:z"], "9", soon, product="p1")                       # not expired
        self.lot(["Lot:q"], "1", past, record_class="pilot", product="p1")
        self.lot(["Lot:n"], None, past, product="p1")                      # no stated quantity
        self.assertEqual(self.expired_line(), "7.5 kg in expired lots")   # the pilot lot's 1 counts
        self.assertEqual(stock_reads.stated(self.conn, stock_reads.ITEM, ["Product:a"])
                         ["Product:a"]["value"], "20")                    # on_hand unchanged

    def test_no_expired_lot_says_nothing_and_units_are_never_added(self):
        past, soon = date.today() - timedelta(days=3), date.today() + timedelta(days=30)
        self.lot(["Lot:a"], "9", soon, product="p1")
        self.assertIsNone(self.expired_line())
        self.assertIsNone(self.expired_line("none"))
        self.lot(["Lot:b"], "4", past, unit="kg", product="p1")
        self.lot(["Lot:c"], "3", past, unit="L", product="p1")
        self.lot(["Lot:d"], "1", past, unit="kg", product="p1")
        self.assertEqual(self.expired_line(), "3 L and 5 kg in expired lots")

    def expired_by_handle(self, *handles):
        rows = self.pg.execute(stock_reads.expired_in_lots_by_handle_sql("biz"), {
            "handles": stock_reads.handles_text(handles)})
        return stock_reads.expired_words_by_handle(
            [{"handle": h, "unit": u, "quantity": q} for h, u, q in rows.fetchall()])

    def test_many_items_expired_lots_in_one_read_each_unit_listed_never_added(self):
        past, soon = date.today() - timedelta(days=3), date.today() + timedelta(days=30)
        self.lot(["Lot:a"], "4", past, unit="kg", product="p1")
        self.lot(["Lot:b"], "1", past, unit="kg", product="p1")
        self.lot(["Lot:c"], "3", past, unit="L", product="p1")
        self.lot(["Lot:d"], "2.5", past, status="expired", unit="kg", product="p2")
        self.lot(["Lot:e"], "9", soon, product="p3")                       # not expired
        self.lot(["Lot:f"], "7", past, record_class="pilot", product="p4")  # pilot lot: counted
        self.lot(["Lot:g"], "7", past, record_class="test", product="p4")   # test lot
        self.lot(["Lot:h"], None, past, product="p5")                      # no stated quantity
        self.lot(["Lot:i"], "8", None, product="p6")                       # expiry unknown
        self.lot(["Lot:j"], "5", past, product="elsewhere")                # not asked for
        got = self.expired_by_handle("p1", "p2", "p3", "p4", "p5", "p6", "p7")
        self.assertEqual(got, {"p1": "3 L and 5 kg in expired lots",
                               "p2": "2.5 kg in expired lots",
                               "p4": "7 kg in expired lots"})   # the pilot lot counts, the test one not
        # the same words as the one-item read gives for each
        self.assertEqual(got["p1"], self.expired_line("p1"))
        self.assertEqual(got["p2"], self.expired_line("p2"))
        self.assertEqual(self.expired_by_handle(), {})

    def test_the_rows_of_a_product_list_get_the_line_only_where_expired_lots_exist(self):
        past = date.today() - timedelta(days=3)
        self.lot(["Lot:a"], "4", past, product="p1")
        rows = [{"handle": "p1", "on_hand": "20"}, {"handle": "p2", "on_hand": "5"},
                {"handle": "p1x", "on_hand": None}]
        self.lot(["Lot:b"], "4", past, product="p1x")
        stock_reads.say_expired(self.pg, rows, "biz")
        self.assertEqual([r.get("expired_in_lots") for r in rows],
                         ["4 kg in expired lots", None, None])   # no figure, no line
        self.assertEqual(rows[0]["on_hand"], "20")                # the figure is untouched

    def test_a_failed_read_leaves_the_rows_as_they_were(self):
        rows = [{"handle": "p1", "on_hand": "20"}]
        stock_reads.say_expired(self.pg, rows, "no_such_schema")
        self.assertEqual(rows, [{"handle": "p1", "on_hand": "20"}])

    def test_a_lot_with_no_quantity_is_answered_on_request_for_its_date_and_state(self):
        soon = date.today() + timedelta(days=5)
        self.lot(["Lot:u"], None, soon, product="p1")
        self.assertEqual(stock_reads.stated(self.conn, stock_reads.LOT, ["Lot:u"]), {})
        got = stock_reads.stated(self.conn, stock_reads.LOT, ["Lot:u"], require_quantity=False)
        self.assertEqual((got["Lot:u"]["value"], got["Lot:u"]["state"], got["Lot:u"]["expiry"]),
                         (None, "released", str(soon)))

    def test_a_store_without_the_views_and_no_ids_state_nothing(self):
        file_store = sqlite3.connect(":memory:")
        self.assertEqual(stock_reads.stated(file_store, stock_reads.ITEM, ["Product:a"]), {})
        self.assertEqual(stock_reads.stated(self.conn, stock_reads.ITEM, []), {})
        with self.assertRaises(ValueError):
            stock_reads.stated(self.conn, stock_reads.ITEM, object_type="x'; --")


class ExpiredLotsPageRead(unittest.TestCase):
    """The list page's one read of expired lots takes a page's worth of handles, no other
    parameter takes more than a short string."""

    def wanted(self, name, params):
        from operating import page_reads as pr
        return pr._wanted({"reads": [{"name": name, "params": params}]})

    def test_a_page_of_handles_is_one_parameter_and_other_long_text_is_refused(self):
        from operating import page_reads as pr
        handles = "\n".join(f"api://prod/{n:0>40}" for n in range(100))
        self.assertGreater(len(handles), 200)
        (got,) = self.wanted("stock_expired_lots", {"handles": handles})
        self.assertEqual(got[0], "stock_expired_lots")
        with self.assertRaises(pr.PageReadError):
            self.wanted("stock_expired_lots", {"handles": handles * 5})
        with self.assertRaises(pr.PageReadError):
            self.wanted("product_expired_lots", {"handle": "x" * 201})

    def test_the_batched_sql_reads_many_handles_and_the_one_item_form_is_unchanged(self):
        many, one = (stock_reads.expired_in_lots_by_handle_sql(),
                     stock_reads.expired_in_lots_sql())
        self.assertIn("= ANY(string_to_array(%(handles)s", many)
        self.assertIn("GROUP BY product_handle, remaining_unit", many)
        self.assertIn("product_handle = %(handle)s", one)
        self.assertNotIn("handles", one)
        for sql in (many, one):    # the same state judgment and the same pilot and test rule
            self.assertIn("'expired'", sql)
            self.assertIn("record_class", sql)


class AutopilotStock(ta.Fixture):
    """The promise date reads the definition's figure: one it does not state is unknown."""

    def lines(self, order: str, item: str, need: str) -> None:
        line = self.w.obj("SalesOrderLine", {"outstanding_quantity": need, "uom": "EA"})
        self.w.link(autopilot_queue.SO_LINE_OF, line, order)
        self.w.link(autopilot_queue.SO_LINE_ITEM, line, item)

    def test_a_stock_figure_the_definition_does_not_state_is_unknown_never_zero(self):
        order = self.w.obj("SalesOrder", {"order_number": "SO-8002", "status": "Open"})
        stated = self.w.obj("Product", {"code": "SYN-4", "quantity_on_hand": ("10", "EA")})
        unstated = self.w.obj("Product", {"code": "SYN-5"})
        self.lines(order, stated, "6")
        self.lines(order, unstated, "6")
        got = self.availability(order)
        self.assertIsNone(got["date"])
        self.assertEqual(got["unknown_reasons"], {"on_hand_not_stated": 1})
        by_item = {line["item"]: line for line in got["lines"]}
        self.assertEqual(by_item["SYN-4"]["on_hand"], "10")
        self.assertIsNone(by_item["SYN-5"]["on_hand"])
        self.assertEqual(by_item["SYN-5"]["unknown"], "on_hand_not_stated")


if __name__ == "__main__":
    unittest.main()
