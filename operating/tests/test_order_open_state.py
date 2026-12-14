"""The order views state FACTS and judge nothing (12-08 owner): an open sales order's
``open_state`` says only what its records say is owed (``order_state.open_state``), never that
nobody is working it, so no open order is hidden or called stale for being quiet (before 12-08
258 of 752 open orders were "stale" and dropped, 47 of them past their required date). How long
an order has been quiet is its own fact (``last_activity``, ``days_since_activity``). A purchase
order past only an ESTIMATE (order day plus a lead time) is no longer
invented at all: an order nobody stated a date for is undated (12-08: 37 of 46 "late" POs
were late only against such an invented date)."""
import datetime as dt
import unittest
from decimal import Decimal
from types import SimpleNamespace as NS

from operating import measures, po_status, record_lists as rl
from operating.pg import business_views as bv
from operating.pg import order_state as os_

DAY = dt.date(2026, 11, 23)


def order(status="open", outstanding=None, activity=()):
    return NS(status=status, outstanding=outstanding, activity=tuple(activity),
              ordered_on=min(activity, default=None), last_invoice=None)


def ago(days):
    return DAY - dt.timedelta(days)


class OpenStateIsAFact(unittest.TestCase):
    def test_an_open_order_is_outstanding_however_long_quiet(self):
        self.assertIsNone(os_.open_state(order("closed", activity=[ago(5)])))
        # ordered in 2020 and never touched since, or nothing dated at all: still owed, never
        # "stale" (the rule that hid it is gone; the reader judges from last_activity)
        for o in (order(activity=[ago(2400)]), order(), order(activity=[ago(30)])):
            self.assertEqual(os_.open_state(o), os_.OUTSTANDING)

    def test_lines_owing_nothing_say_so_and_unstated_lines_say_nothing(self):
        self.assertEqual(os_.open_state(order(outstanding=Decimal(0))), "nothing_outstanding")
        self.assertEqual(os_.open_state(order(outstanding=Decimal(5))), "outstanding")
        self.assertEqual(os_.open_state(order(outstanding=None)), "outstanding")

    def test_owed_reads_both_layouts_and_unknown_words_stay_owed(self):
        """A table built before 12-08 stores live or stale: both owed (stale was a
        judgment). Only a stated fact (nothing owed, a copy) leaves an order un-owed; an
        unexpected word fails toward counting the order, never toward hiding it."""
        for state in ("outstanding", "live", "stale", None, "", "something_new"):
            self.assertTrue(os_.is_owed(state), state)
        for state in ("nothing_outstanding", "copy_of_record", " Copy_Of_Record "):
            self.assertFalse(os_.is_owed(state), state)
        sql = os_.owed_sql("r")
        self.assertIn("NOT IN ('nothing_outstanding', 'copy_of_record')", sql)
        self.assertNotIn("live", sql)
        self.assertNotIn("stale", sql)

    def test_a_day_after_the_day_judged_is_no_work(self):
        future = order(activity=[ago(400), DAY + dt.timedelta(8)])
        self.assertEqual(os_.last_activity(future, DAY), ago(400))

    def test_the_reference_pace_is_the_closed_orders_own_and_needs_enough_of_them(self):
        def closed(n):
            return [NS(status="closed", ordered_on=DAY - dt.timedelta(500),
                       last_invoice=DAY - dt.timedelta(500 - i % 100)) for i in range(n)]
        self.assertIsNone(os_.settle_days_of(closed(os_.SETTLE_MIN_ORDERS - 1)))
        pace = os_.settle_days_of(closed(1000))
        self.assertGreaterEqual(pace, 97)
        self.assertLessEqual(pace, 100)
        self.assertEqual(os_.settle_days_of([NS(status="open", ordered_on=None, last_invoice=None)]
                                         * 1000), None)   # open orders say nothing

    def test_the_view_states_the_facts_and_no_verdict_column(self):
        spec = bv.VIEWS["sales_orders"]
        cols = {c.name: c.doc for c in spec.cols}
        self.assertIn("days_since_activity", cols)
        self.assertIn("last_activity", cols)
        self.assertNotIn("stale (", cols["open_state"])
        self.assertIn("decides nothing", cols["settle_days"])
        self.assertGreaterEqual(spec.version, 7)


def sales_row(handle, po, owner="c1", of_record=True, status="open", state="outstanding",
              systems=None):
    row = bv.Row()
    row.objects = [f"obj-{handle}"]
    row.systems = systems or (["sage"] if of_record else ["portal"])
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
        self.assertEqual(self.state(rows, "sage1"), "outstanding")
        for h in ("fm2", "fm3", "fm4", "fm5", "fm6"):
            self.assertEqual(self.state(rows, h), "outstanding", h)
        # the order of record's record is read into the copy's column (its permission class)
        copy = next(r for r in rows if r.values["handle"] == "fm1")
        self.assertIn("obj-sage1", copy.col_reads["open_state"])

    def test_a_closed_copy_has_no_state_to_change_but_is_a_copy(self):
        rows = [sales_row("a", "P1"), sales_row("b", "P1", of_record=False, status="closed",
                                                state=None)]
        bv.mark_copies(rows)
        self.assertIsNone(self.state(rows, "b"))
        # whatever its status a copy is a copy: a count over every order counts it once
        flags = {r.values["handle"]: r.values[bv.COPY_OF_RECORD] for r in rows}
        self.assertEqual(flags, {"a": False, "b": True})
        self.assertIn("obj-a", rows[1].col_reads[bv.COPY_OF_RECORD])

    def test_an_order_entry_form_beside_the_copy_is_no_second_order(self):
        rows = [sales_row("sage1", "P7"), sales_row("app1", "P7", of_record=False),
                sales_row("form1", "P7", of_record=False, systems=["filemaker"]),
                sales_row("form2", "P8", of_record=False, systems=["filemaker"]),
                sales_row("app2", "P9", of_record=False)]   # a Portal-only order
        bv.mark_copies(rows)
        got = {r.values["handle"]: (r.values[bv.COPY_OF_RECORD], r.values[bv.ORDER_ENTRY_FORM])
               for r in rows}
        self.assertEqual(got, {"sage1": (False, False), "app1": (True, False),
                               "form1": (False, True), "form2": (False, True),
                               "app2": (False, False)})
        self.assertEqual(self.state(rows, "app1"), "copy_of_record")


class OneDefinitionOfLate(unittest.TestCase):
    def test_the_orders_measures_leave_out_only_stated_facts(self):
        for name in ("open_orders", "late_orders", "late_order_share", "open_orders_not_live"):
            m = measures.measures()[name]
            text = measures.where_sql(name)
            self.assertNotIn("'live'", text, name)
            self.assertNotIn("'stale'", text, name)
            self.assertNotIn("not_live", [p["id"] for p in measures.parameters_of(m)], name)
            self.assertEqual(m["version"], measures.version(m), name)
        m = measures.measures()["late_orders"]
        self.assertEqual([p["id"] for p in measures.parameters_of(m)],
                         ["copy_of_record", "order_entry_forms", "nothing_outstanding",
                          "test_records", "bc_pilot"])
        where = measures.where_sql("late_orders")
        # 12-09: one default for every measure, a BC pilot order is counted (record_class =
        # 'pilot' says which); the named parameter bc_pilot=false leaves it out when asked
        pilot = {p["id"]: p for p in measures.parameters_of(m)}["bc_pilot"]
        self.assertIs(pilot["default"], True)
        self.assertNotIn(f"({pilot['excludes_where']}) IS NOT TRUE", where)
        self.assertIn(f"({pilot['excludes_where']}) IS NOT TRUE",
                      measures.effective_where(m, {"bc_pilot": False}))
        self.assertIn("'copy_of_record') IS NOT TRUE", where)
        self.assertIn("'nothing_outstanding') IS NOT TRUE", where)
        self.assertNotIn("'nothing_outstanding'",
                         measures.effective_where(m, {"nothing_outstanding": True}))
        self.assertNotIn("AND of_record)", where)   # a copy-only order counts like any other
        self.assertIn("of_record IS NOT NULL", where)

    def test_the_purchase_order_list_filters_the_stored_verdict_never_a_measure(self):
        # 127411a3a4 (12-10): a record list shows and filters the columns as the view
        # stores them; no measure re-reads the verdict ("late (not counted)" is gone)
        sql = rl.queries()["list__purchase_orders__count"].sql
        self.assertNotIn(measures.where_sql("late_purchase_orders"), sql)
        self.assertIn('"verdict" = %(f_verdict)s', sql)
        choices = rl.queries()["list__purchase_orders__choices"].sql
        self.assertNotIn("late (not counted)", choices)
        self.assertIn('"verdict"::text AS value', choices)


class PurchaseOrdersAreJudgedOnlyAgainstStatedDates(unittest.TestCase):
    def test_a_stated_date_passed_is_late_and_nothing_is_worked_out(self):
        due, today = dt.date(2026, 11, 1), dt.date(2026, 12, 1)
        for basis in po_status.BASES:
            need = po_status.Need(lo=due, hi=due, basis=basis)
            self.assertEqual(po_status.verdict(po_status.OPEN, need, None, today),
                             (po_status.LATE, None), basis)
        self.assertEqual(po_status.BASES, ("requested", "vendor_eta"))
        self.assertFalse(hasattr(po_status, "PAST_ESTIMATE"))
        self.assertEqual(po_status.verdict(po_status.OPEN, po_status.Need(), None, today),
                         (po_status.UNKNOWN, "no_requested_date"))

    def test_the_measure_counts_stated_dates_only(self):
        m = measures.measures()["late_purchase_orders"]
        self.assertEqual(m["version"], measures.version(m))
        self.assertEqual(m["where"], "verdict = 'late'")
        self.assertNotIn("estimated_dates", [p["id"] for p in measures.parameters_of(m)])


class LateOrdersHideNothing(unittest.TestCase):
    def test_the_late_order_page_lists_old_and_quiet_owed_orders_on_both_layouts(self):
        """No age or quiet cut: a 2,100-day-old owed order past its date is counted on a
        table built before 12-08 (open_state stale) and after (outstanding). Only stated facts
        leave one out: nothing owed, a copy of record, a test record."""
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
                  "required_date date, order_date date, record_class text)")
        today = dt.date.today()
        for h, late, state, cls in (
                ("recent", 16, "outstanding", "real"),
                ("old_new_layout", 2100, "outstanding", "real"),
                ("old_old_layout", 2100, "stale", "real"),
                ("live_old_layout", 30, "live", "real"),
                ("owes_nothing", 40, "nothing_outstanding", "real"),
                ("copy", 40, "copy_of_record", "real"),
                ("trial", 16, "outstanding", "test")):
            required = today - dt.timedelta(days=late)
            c.execute("INSERT INTO sales_orders VALUES (%s, 'open', 'standard', true, %s, "
                      "'sage', %s, %s, %s, %s)", (h, late, state, required, required, cls))
        count = pr.QUERIES["late_order_count"].sql
        self.assertEqual(c.execute(count).fetchone()[0], 4)
        self.assertNotIn("365", pr.QUERIES["late_order_list"].sql)


if __name__ == "__main__":
    unittest.main()
