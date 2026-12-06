"""An open order is live only while the records show it is still going
(``order_state.open_state``): decided from what every order has, its newest activity (order,
invoice and shipment dates) and, when it has one, its required date, against how long closed
orders take, never a fixed age. An undated order is judged by its activity alone, never live
by default (12-05: 300 of 364 live open orders had no usable required date, 173 of them with
no activity for longer than closed orders take)."""
import datetime as dt
import unittest
from decimal import Decimal
from types import SimpleNamespace as NS

from operating import measures, record_lists as rl
from operating.pg import business_views as bv
from operating.pg import order_state as os_

DAY = dt.date(2026, 11, 23)


def order(status="open", outstanding=None, activity=()):
    return NS(status=status, outstanding=outstanding, activity=tuple(activity),
              ordered_on=min(activity, default=None), last_invoice=None)


def ago(days):
    return DAY - dt.timedelta(days)


class OpenState(unittest.TestCase):
    def state(self, o, required=None, settle=121):
        return os_.open_state(o, required, DAY, settle)

    def test_a_closed_order_has_no_state_and_a_working_one_is_live(self):
        self.assertIsNone(self.state(order("closed"), ago(5)))
        self.assertEqual(self.state(order(activity=[ago(30)]), ago(5)), "live")

    def test_lines_owing_nothing_are_not_late_but_unstated_lines_say_nothing(self):
        self.assertEqual(self.state(order(outstanding=Decimal(0)), ago(900)), "nothing_outstanding")
        self.assertEqual(self.state(order(outstanding=Decimal(5), activity=[ago(9)]), ago(5)),
                         "live")
        self.assertEqual(self.state(order(outstanding=None, activity=[ago(9)]), ago(5)), "live")

    def test_dated_orders_are_judged_as_before(self):
        """Dated: stale only when both its required date and its newest work are older than
        the pace (as the rule always said); late or not is days_late, unchanged."""
        old = ago(400)
        self.assertEqual(self.state(order(activity=[old]), ago(300)), "stale")
        self.assertEqual(self.state(order(activity=[old]), ago(121)), "live")   # not past the pace
        recent = order(activity=[old, ago(10)])                                 # still invoiced
        self.assertEqual(self.state(recent, ago(300)), "live")
        self.assertEqual(self.state(order(), ago(300)), "stale")                # nothing dated
        self.assertEqual(self.state(order(activity=[old]), ago(300), settle=None), "live")  # no pace
        # a promised date still ahead keeps an old order going (a long-lead order)
        self.assertEqual(self.state(order(activity=[old]), DAY + dt.timedelta(30)), "live")

    def test_an_undated_inactive_order_is_not_live(self):
        """No usable required date and nothing done for longer than closed orders take: stale,
        never live by default (the old rule needed days_late, so it said live forever)."""
        self.assertEqual(self.state(order(activity=[ago(2400)])), "stale")      # ordered 2020
        self.assertEqual(self.state(order(activity=[ago(122)])), "stale")
        self.assertEqual(self.state(order()), "stale")       # no dated work at all: nothing shows it alive

    def test_an_undated_active_order_is_live_and_undated(self):
        self.assertEqual(self.state(order(activity=[ago(121)])), "live")
        # an invoice or a shipment last month keeps an old undated order going
        self.assertEqual(self.state(order(activity=[ago(2400), ago(20)])), "live")
        self.assertEqual(self.state(order(activity=[ago(2400)]), settle=None), "live")   # no pace

    def test_a_day_after_the_day_judged_is_no_work(self):
        future = order(activity=[ago(400), DAY + dt.timedelta(8)])
        self.assertEqual(os_.last_activity(future, DAY), ago(400))
        self.assertEqual(self.state(future), "stale")

    def test_the_pace_is_the_closed_orders_own_and_needs_enough_of_them(self):
        def closed(n):
            return [NS(status="closed", ordered_on=DAY - dt.timedelta(500),
                       last_invoice=DAY - dt.timedelta(500 - i % 100)) for i in range(n)]
        self.assertIsNone(os_.settle_days_of(closed(os_.SETTLE_MIN_ORDERS - 1)))
        pace = os_.settle_days_of(closed(1000))
        self.assertGreaterEqual(pace, 97)
        self.assertLessEqual(pace, 100)
        self.assertEqual(os_.settle_days_of([NS(status="open", ordered_on=None, last_invoice=None)]
                                         * 1000), None)   # open orders say nothing


def sales_row(handle, po, owner="c1", of_record=True, status="open", state="live"):
    row = bv.Row()
    row.objects = [f"obj-{handle}"]
    row.values.update(handle=handle, customer_po=po, customer_handle=owner,
                      of_record=of_record, status=status, open_state=state)
    return row


class CopiesOfOrdersOfRecord(unittest.TestCase):
    def state(self, rows, handle):
        return next(r for r in rows if r.values["handle"] == handle).values["open_state"]

    def test_a_copy_is_the_order_of_record_only_when_the_pair_is_held_once_each(self):
        rows = [sales_row("sage1", "PO-77"), sales_row("fm1", " po-77 ", of_record=False),
                sales_row("sage2", "NA"), sales_row("fm2", "NA", of_record=False),
                sales_row("fm3", "NA", of_record=False),      # a generic PO held twice
                sales_row("sage3", "PO-9"), sales_row("sage4", "PO-9"),
                sales_row("fm4", "PO-9", of_record=False),   # two orders of record: no proof
                sales_row("fm5", "PO-77", owner="c2", of_record=False),   # another customer
                sales_row("fm6", "", of_record=False)]
        bv.mark_copies(rows)
        self.assertEqual(self.state(rows, "fm1"), "copy_of_record")
        self.assertEqual(self.state(rows, "sage1"), "live")
        for h in ("fm2", "fm3", "fm4", "fm5", "fm6"):
            self.assertEqual(self.state(rows, h), "live", h)
        # the order of record's record is read into the copy's column (its permission class)
        copy = next(r for r in rows if r.values["handle"] == "fm1")
        self.assertIn("obj-sage1", copy.col_reads["open_state"])

    def test_a_closed_copy_has_no_state_to_change(self):
        rows = [sales_row("a", "P1"), sales_row("b", "P1", of_record=False, status="closed",
                                                state=None)]
        bv.mark_copies(rows)
        self.assertIsNone(self.state(rows, "b"))


class OneDefinitionOfLate(unittest.TestCase):
    def test_the_orders_measure_counts_only_live_open_orders_and_every_system(self):
        where = measures.where_sql("late_orders")
        # only live orders by default: the not-live ones are a stated parameter, counted in on request
        self.assertIn("(coalesce(to_jsonb(sales_orders) ->> 'open_state', 'live') <> 'live') IS NOT TRUE",
                      where)
        m = measures.measures()["late_orders"]
        # 12-04: late_orders leaves out the same buckets as open_orders, copies of record first
        self.assertEqual([p["id"] for p in measures.parameters_of(m)],
                         ["copy_of_record", "order_entry_forms", "not_live", "test_records",
                          "bc_pilot"])
        # 12-05 (988c024dc9): one default for every measure, a BC pilot order is left out and
        # said (record_class = 'pilot'); asked for, it counts
        pilot = {p["id"]: p for p in measures.parameters_of(m)}["bc_pilot"]
        self.assertIs(pilot["default"], False)
        self.assertEqual(pilot["excludes_where"], f"{measures.record_class_sql('sales_orders')} = 'pilot'")
        self.assertIn(f"({pilot['excludes_where']}) IS NOT TRUE", where)
        self.assertNotIn(pilot["excludes_where"], measures.effective_where(m, {"bc_pilot": True}))
        self.assertIn("'copy_of_record') IS NOT TRUE", where)
        # switched on, the not-live orders count (the copies of record stay left out)
        self.assertNotIn("'live') <> 'live'", measures.effective_where(m, {"not_live": True}))
        self.assertNotIn("AND of_record)", where)   # a copy-only order counts like any other
        self.assertIn("of_record IS NOT NULL", where)   # (names the column: no default filter)

    def test_the_purchase_order_list_counts_late_by_the_measure(self):
        sql = rl.queries()["list__purchase_orders__count"].sql
        self.assertIn(measures.where_sql("late_purchase_orders"), sql)
        choices = rl.queries()["list__purchase_orders__choices"].sql
        self.assertIn("late (not counted)", choices)


class LateOrdersOnEitherLayout(unittest.TestCase):
    def test_the_late_order_page_keeps_the_legacy_cut_until_the_view_rebuilds(self):
        """Code lands before the order view rebuilds (12-05 review): a table without
        ``undated`` has the old open_state, which calls a 2020 order live, so the late-order
        page keeps the 365-day legacy cut there (``order_state.legacy_late_sql``, the alert's
        too); on the rebuilt table the stored open_state decides alone. A test order (is_test
        on the old table) is out on both."""
        try:
            import psycopg
            from operating.tests import pg_testdb
            name, dsn = pg_testdb.create_db()
        except Exception as exc:  # no Postgres here: the module's other tests still run
            self.skipTest(f"no Postgres server: {exc}")
        self.addCleanup(pg_testdb.drop_db, name)
        from operating import page_reads as pr
        c = psycopg.connect(dsn, autocommit=True)
        self.addCleanup(c.close)
        c.execute("CREATE TABLE sales_orders (handle text, status text, order_type text, "
                  "of_record boolean, days_late int, source_systems text, open_state text, "
                  "required_date date, order_date date, is_test boolean)")
        today = dt.date.today()
        for h, late, required, test in (
                ("recent", 16, today - dt.timedelta(days=16), False),
                ("legacy", 2100, today - dt.timedelta(days=2100), False),
                ("trial", 16, today - dt.timedelta(days=16), True)):
            c.execute("INSERT INTO sales_orders VALUES (%s, 'open', 'standard', true, %s, "
                      "'sage', 'live', %s, %s, %s)", (h, late, required, required, test))
        count = pr.QUERIES["late_order_count"].sql
        self.assertEqual(c.execute(count).fetchone()[0], 1)          # recent only
        c.execute("ALTER TABLE sales_orders ADD COLUMN undated boolean, "
                  "ADD COLUMN record_class text")
        c.execute("UPDATE sales_orders SET record_class = CASE WHEN is_test THEN 'test' "
                  "ELSE 'real' END")
        # rebuilt: a live order is late however old its date (the view has judged it worked)
        self.assertEqual(c.execute(count).fetchone()[0], 2)          # recent and legacy

if __name__ == "__main__":
    unittest.main()
