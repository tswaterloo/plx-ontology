"""The purchase orders past their date and the closed ones (``operating.page_reads``): every
order past its date is listed and counted however old (12-08: no 365-day cut and no "probably
closed" group out of the count); QUIET (nothing recorded since its date: no receipt, no message
after the date, no change to the record) is a fact, a filter and a sub-count inside the list,
never a threshold; a closed order is in no list, count or supplier tally. The queries run on a
throwaway Postgres holding the minimal views they read."""
from __future__ import annotations

import unittest

from operating import page_reads as pr
from operating.tests import pg_testdb

SETUP = """
CREATE TABLE purchase_orders (handle text, po_number text, supplier text, days_late int,
  promised_date date, requested_date date, order_date date, status text, total numeric,
  total_currency text, purchaser text, line_count int, withheld text[], source_systems text,
  verdict text, pilot boolean, record_class text, total_basis text);
CREATE TABLE record_links (link_type text, to_handle text);
CREATE TABLE purchase_order_lines (po_handle text, line_total numeric, line_total_currency text,
  ordered_quantity numeric, received_quantity numeric, unit_price numeric, unit_price_currency text, amount_basis text);
CREATE TABLE alerts (rule text, state text, handle text);
CREATE TABLE records (handle text, record_id text, changed_at text, first_seen text);
"""
D = "2026-01-01"


def po(h, late, supplier="S", status="open", ordered="2025-12-01", requested=D, verdict="late"):
    return (h, h.upper(), supplier, late, None, requested, ordered, status, None, None, None, 1,
            [], "bc,portal", verdict, False, "real")


class Stale(unittest.TestCase):
    def setUp(self):
        import psycopg
        self.name, self.dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, self.name)
        self.c = psycopg.connect(self.dsn, autocommit=True)
        self.addCleanup(self.c.close)
        self.c.execute(SETUP)

    def add(self, *pos):
        for row in pos:
            self.c.execute("INSERT INTO purchase_orders VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,"
                           "%s,%s,%s,%s,%s,%s)", row)

    def q(self, name, **params):
        params.setdefault("closed", "")
        if "after" in pr.QUERIES[name].params:
            params.setdefault("after", "")
        if "alive" in pr.QUERIES[name].params:
            params.setdefault("alive", "")
        cols = pr.QUERIES[name]
        self.assertEqual(set(params), set(cols.params), name)   # every parameter named, none extra
        cur = self.c.execute(cols.sql, params)
        self.cols = [d.name for d in cur.description]   # read a column by its name, never its place
        return cur.fetchall()

    def handles(self, name, **params):
        rows = self.q(name, **params)
        return [r[self.cols.index("handle")] for r in rows]

    def split(self, closed="", alive=""):
        """(every listed order, the quiet ones): the quiet are a subset of the list, never apart,
        and the date groups add up to the count."""
        a = {"closed": closed, "alive": alive}
        listed = self.handles("late_po_list", **a, limit=500, offset=0)
        quiet = self.handles("late_po_stale_list", **a, limit=500, offset=0)
        self.assertEqual(self.q("late_po_count", **a)[0][0], len(listed))
        self.assertEqual(self.q("late_po_stale_count", **a)[0][0], len(quiet))
        self.assertTrue(set(quiet) <= set(listed))
        groups = self.q("late_po_buckets", **a)
        self.assertEqual(sum(r[self.cols.index("late")] for r in groups), len(listed))
        self.assertEqual(sum(r[self.cols.index("late")] for r in groups
                             if r[self.cols.index("stale")]), len(quiet))
        return listed, quiet

    def lead_basis(self):
        """One closed order given 45 days: the longest ever asked."""
        self.add(po("c1", None, status="closed", ordered="2025-11-01", requested="2025-12-16",
                    verdict="neither"))

    def test_an_order_past_its_date_is_listed_however_old_and_quiet_is_only_a_fact(self):
        self.add(po("a", 400))
        self.assertEqual(self.split(), (["a"], ["a"]))

    def test_the_list_values_only_what_is_still_to_receive_per_line(self):
        """M6: open lines (ordered above received) x unit price, one currency; an unpriced open
        line is counted, never valued; a received line never counts."""
        self.add(po("a", 5))
        for q, r, up, cur in ((10, 4, "2.5", "USD"), (3, 3, "9", "USD"), (5, None, None, "USD"),
                              (2, 0, "1", "USD")):
            self.c.execute("INSERT INTO purchase_order_lines (po_handle, ordered_quantity, "
                           "received_quantity, unit_price, unit_price_currency) VALUES "
                           "('a', %s, %s, %s, %s)", (q, r, up, cur))
        rows = self.q("late_po_list", limit=5, offset=0)
        row = dict(zip(self.cols, rows[0]))
        self.assertEqual((row["open_lines"], row["open_unpriced"], row["open_currencies"],
                          row["open_currency"], row["open_value"]), (3, 1, 1, "USD", 17))

    def open_row(self, handle, lines):
        """The late list's row of one order whose lines are (ordered, received, unit price, line
        total, currency)."""
        self.add(po(handle, 5))
        for q, r, up, lt, cur in lines:
            self.c.execute("INSERT INTO purchase_order_lines (po_handle, ordered_quantity, "
                           "received_quantity, unit_price, unit_price_currency, line_total, "
                           "line_total_currency) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                           (handle, q, r, up, cur, lt, cur if lt is not None else None))
        rows = self.q("late_po_list", limit=5, offset=0)
        return dict(zip(self.cols, rows[0]))

    def test_open_value_is_the_lines_own_total_not_quantity_times_a_price_of_another_basis(self):
        """A line priced per lot (2,000 each at 1,500 per 1,000) states a total of 3,000; quantity
        x price would say 3,000,000. The stated total is the value; the disagreement is counted."""
        row = self.open_row("a", [(2000, 0, "1500", "3000", "CAD")])
        self.assertEqual((row["open_value"], row["open_currency"], row["open_basis_differs"]),
                         (3000, "CAD", 1))

    def test_a_partly_received_line_is_valued_by_its_unreceived_share_of_its_total(self):
        row = self.open_row("a", [(10, 4, "10", "100", "USD"), (5, 5, "9", "45", "USD")])
        self.assertEqual((row["open_lines"], row["open_value"], row["open_basis_differs"]),
                         (1, 60, 0))

    def test_a_line_without_a_total_falls_back_to_quantity_times_price_and_a_mix_is_summed(self):
        row = self.open_row("a", [(10, 4, "2.5", None, "USD"), (4, 0, "7", "28", "USD")])
        self.assertEqual((row["open_value"], row["open_basis_differs"], row["open_unpriced"]),
                         (43, 0, 0))

    def test_a_total_that_differs_only_by_rounding_is_no_disagreement(self):
        row = self.open_row("a", [(3, 0, "3.3333", "10.00", "USD")])
        self.assertEqual((row["open_value"], row["open_basis_differs"]), (10, 0))

    def test_no_lateness_threshold_decides_quiet_and_nothing_leaves_the_count(self):
        self.lead_basis()
        self.add(po("old", 136), po("recent", 30), po("edge", 45), po("edge1", 46))
        listed, quiet = self.split()
        self.assertEqual(sorted(listed), ["edge", "edge1", "old", "recent"])
        self.assertEqual(sorted(quiet), ["edge", "edge1", "old", "recent"])   # no 45-day cut

    def test_each_sign_of_life_keeps_a_very_late_order_live(self):
        self.lead_basis()
        self.add(*[po(h, 200) for h in ("rcpt", "mail", "chat", "chg", "bare")])
        self.c.execute("INSERT INTO record_links VALUES ('Receipt.receives', 'rcpt')")
        self.c.execute("INSERT INTO records VALUES ('chg', 'r-chg', '2026-03-01T10:00:00Z', "
                       "'2025-12-02T10:00:00Z')")
        # a message after the needed-by date is a sign of life the API reads and passes as ``alive``
        listed, quiet = self.split(alive="mail\nchat")
        self.assertEqual(sorted(listed), ["bare", "chat", "chg", "mail", "rcpt"])
        self.assertEqual(quiet, ["bare"])

    def test_activity_before_the_needed_by_date_or_no_change_at_all_is_no_sign_of_life(self):
        self.lead_basis()
        self.add(po("early", 200), po("same", 200))
        self.c.execute("INSERT INTO records VALUES ('same', 'r-same', '2025-12-02T10:00:00Z', "
                       "'2025-12-02T10:00:00Z')")      # first seen = last changed: never changed
        listed, quiet = self.split()
        self.assertEqual((sorted(listed), sorted(quiet)), (["early", "same"], ["early", "same"]))
        cands = [r[0] for r in self.q("late_po_candidates")]     # both are asked of the mail index
        self.assertEqual(sorted(cands), ["early", "same"])

    def test_a_closed_order_leaves_every_list_count_and_supplier_tally(self):
        self.lead_basis()
        self.add(*[po(f"p{k:02d}", 10 + k, supplier=f"S{k % 3}") for k in range(60)],
                 po("s1", 500, supplier="S0"))
        for n in (1, 10, 60):                                  # no order lost, none repeated
            closed = [f"p{k:02d}" for k in range(n)]
            listed, quiet = self.split("\n".join(closed))
            self.assertEqual(set(listed), ({f"p{k:02d}" for k in range(60)} | {"s1"})
                             - set(closed))               # every one past its date, however late
            self.assertTrue(set(closed).isdisjoint(listed) and set(closed).isdisjoint(quiet))
            self.assertEqual(len(listed), 61 - n)
            self.assertEqual(len(set(listed)), len(listed))
            tally = sum(r[1] for r in self.q("late_po_suppliers", closed="\n".join(closed),
                                             limit=500))
            self.assertEqual(tally, len(listed))
        before = self.split("")
        after = self.split("s1")                               # closing one leaves list and group
        self.assertEqual(after[0], [h for h in before[0] if h != "s1"])
        self.assertEqual(after[1], [h for h in before[1] if h != "s1"])

    def test_a_retired_po_late_alert_adds_no_candidate(self):
        # the fixed-threshold po_late rule is retired (8a37c267ee, 12-09): a row of it left in
        # the alerts table makes no order a candidate; the order's own verdict decides
        self.lead_basis()
        self.add(po("viaalert", 300, verdict="neither"))
        self.c.execute("INSERT INTO alerts VALUES ('po_late', 'open', 'viaalert')")
        self.assertEqual([r[0] for r in self.q("late_po_candidates")], [])

    def test_closing_one_order_never_closes_another_whose_name_it_holds(self):
        self.add(po("p1", 5), po("p10", 6))
        listed, _ = self.split("p1")
        self.assertEqual(listed, ["p10"])

    def test_old_orders_are_listed_and_sales_orders_follow_what_is_owed(self):
        # 12-08: a 2018 PO 2,900 days past its date is listed like a recent one (no 365-day
        # cut); a record change after its date means it is not quiet
        self.add(
            po("zombie2018", 2900, ordered="2018-04-01", requested="2018-05-01"),
            po("recent2026", 12, ordered="2026-10-01", requested="2026-11-01"),
        )
        self.c.execute(
            "INSERT INTO records VALUES ('zombie2018', 'r-z', '2026-11-20T10:00:00Z', "
            "'2018-04-01T10:00:00Z')"
        )
        listed, quiet = self.split()
        self.assertEqual(listed, ["zombie2018", "recent2026"])
        self.assertEqual(quiet, ["recent2026"])

        # A sales order's age decides nothing: the late_orders measure counts every owed order
        # past its required date, a 2020 order nobody worked since (open_state stale on a
        # table built before 12-08) as much as one invoiced last month; a test order is out.
        self.c.execute(
            "CREATE TABLE sales_orders (handle text, order_number text, customer text, "
            "customer_po text, order_type text, of_record boolean, days_late int, "
            "required_date date, order_date date, status text, value numeric, "
            "value_currency text, salesperson text, line_count int, withheld text[], "
            "source_systems text, verdict text, open_state text, record_class text, "
            "undated boolean)"
        )
        self.c.execute(
            "INSERT INTO sales_orders VALUES "
            "('so-2020', 'SO-2020', 'OldCo', 'CPO-1', 'standard', true, 2100, '2020-06-01', "
            "'2020-05-01', 'open', 100, 'CAD', 'Rep', 1, '{}', 'sage', 'late', 'stale', 'real', false),"
            "('so-2020-worked', 'SO-2020W', 'OldCo', 'CPO-3', 'standard', true, 2050, "
            "'2020-07-20', '2020-07-01', 'open', 100, 'CAD', 'Rep', 1, '{}', 'sage', 'late', "
            "'live', 'real', false),"
            "('so-2026', 'SO-2026', 'NewCo', 'CPO-2', 'standard', true, 10, '2026-11-01', "
            "'2026-10-15', 'open', 200, 'CAD', 'Rep', 1, '{}', 'bc', 'late', 'outstanding', 'real', false),"
            "('so-done', 'SO-D', 'NewCo', 'CPO-5', 'standard', true, 10, '2026-11-01', "
            "'2026-10-15', 'open', 200, 'CAD', 'Rep', 1, '{}', 'sage', 'late', "
            "'nothing_outstanding', 'real', false),"
            "('so-test', 'SO-T', 'NewCo', 'CPO-4', 'standard', true, 10, '2026-11-01', "
            "'2026-10-15', 'open', 200, 'CAD', 'Rep', 1, '{}', 'bc', 'late', 'outstanding', 'test', false)"
        )
        self.assertEqual(self.c.execute(pr.QUERIES["late_order_count"].sql).fetchone()[0], 3)
        got_orders = [r[9] for r in self.c.execute(
            pr.QUERIES["late_order_list"].sql, {"limit": 50, "offset": 0}
        ).fetchall()]
        self.assertEqual(got_orders, ["so-2020", "so-2020-worked", "so-2026"])


if __name__ == "__main__":
    unittest.main()
