"""The late purchase orders' two groups and the closed ones (``operating.page_reads``):
live, stale ("probably closed or missed in the data") and closed are exclusive and together
every late order; a closed order is in no list, count or supplier tally; a sign of life (a
receipt, a message after the needed-by date, a change to the record) keeps a very late order
live; no closed order to measure from (no longest lead time) means nothing is stale. The
queries run on a throwaway Postgres holding the minimal views they read."""
from __future__ import annotations

import unittest

from operating import page_reads as pr
from operating.tests import pg_testdb

SETUP = """
CREATE TABLE purchase_orders (handle text, po_number text, supplier text, days_late int,
  promised_date date, requested_date date, order_date date, status text, total numeric,
  total_currency text, purchaser text, line_count int, withheld text[], source_systems text,
  verdict text, pilot boolean);
CREATE TABLE record_links (link_type text, to_handle text);
CREATE TABLE purchase_order_lines (po_handle text, line_total numeric, line_total_currency text,
  ordered_quantity numeric, received_quantity numeric, unit_price numeric, unit_price_currency text);
CREATE TABLE alerts (rule text, state text, handle text);
CREATE TABLE records (handle text, record_id text, changed_at text, first_seen text);
"""
D = "2026-01-01"


def po(h, late, supplier="S", status="open", ordered="2025-12-01", requested=D, verdict="late"):
    return (h, h.upper(), supplier, late, None, requested, ordered, status, None, None, None, 1,
            [], "bc,portal", verdict, False)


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
                           "%s,%s,%s,%s,%s)", row)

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
        a = {"closed": closed, "alive": alive}
        live = self.handles("late_po_list", **a, limit=500, offset=0)
        stale = self.handles("late_po_stale_list", **a, limit=500, offset=0)
        self.assertEqual(self.q("late_po_count", **a)[0][0], len(live))
        self.assertEqual(self.q("late_po_stale_count", **a)[0][0], len(stale))
        return live, stale

    def lead_basis(self):
        """One closed order given 45 days: the longest ever asked."""
        self.add(po("c1", None, status="closed", ordered="2025-11-01", requested="2025-12-16",
                    verdict="neither"))

    def test_nothing_is_stale_while_there_is_no_closed_order_to_measure(self):
        self.add(po("a", 400))
        self.assertEqual(self.split(), (["a"], []))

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

    def test_a_very_late_order_with_no_sign_of_life_is_stale_and_a_less_late_one_is_not(self):
        self.lead_basis()
        self.add(po("old", 136), po("recent", 30), po("edge", 45), po("edge1", 46))
        live, stale = self.split()
        self.assertEqual(sorted(stale), ["edge1", "old"])       # later than 45 days, nothing else
        self.assertEqual(sorted(live), ["edge", "recent"])

    def test_each_sign_of_life_keeps_a_very_late_order_live(self):
        self.lead_basis()
        self.add(*[po(h, 200) for h in ("rcpt", "mail", "chat", "chg", "bare")])
        self.c.execute("INSERT INTO record_links VALUES ('Receipt.receives', 'rcpt')")
        self.c.execute("INSERT INTO records VALUES ('chg', 'r-chg', '2026-03-01T10:00:00Z', "
                       "'2025-12-02T10:00:00Z')")
        # a message after the needed-by date is a sign of life the API reads and passes as ``alive``
        live, stale = self.split(alive="mail\nchat")
        self.assertEqual(sorted(live), ["chat", "chg", "mail", "rcpt"])
        self.assertEqual(stale, ["bare"])

    def test_activity_before_the_needed_by_date_or_no_change_at_all_is_no_sign_of_life(self):
        self.lead_basis()
        self.add(po("early", 200), po("same", 200))
        self.c.execute("INSERT INTO records VALUES ('same', 'r-same', '2025-12-02T10:00:00Z', "
                       "'2025-12-02T10:00:00Z')")      # first seen = last changed: never changed
        self.assertEqual(self.split(), ([], ["early", "same"]))
        cands = [r[0] for r in self.q("late_po_candidates")]     # both are asked of the mail index
        self.assertEqual(sorted(cands), ["early", "same"])

    def test_a_closed_order_leaves_every_list_count_and_supplier_tally(self):
        self.lead_basis()
        self.add(*[po(f"p{k:02d}", 10 + k, supplier=f"S{k % 3}") for k in range(60)],
                 po("s1", 500, supplier="S0"))
        for n in (1, 10, 60):                                  # no order lost, none repeated
            closed = [f"p{k:02d}" for k in range(n)]
            live, stale = self.split("\n".join(closed))
            self.assertEqual(set(live), {f"p{k:02d}" for k in range(60) if 10 + k <= 45}
                             - set(closed))               # the 45-day lead: later ones are stale
            self.assertTrue(set(closed).isdisjoint(live) and set(closed).isdisjoint(stale))
            self.assertEqual(len(live) + len(stale), 61 - n)
            self.assertEqual(len(set(live)), len(live))
            tally = sum(r[1] for r in self.q("late_po_suppliers", closed="\n".join(closed),
                                             limit=500))
            self.assertEqual(tally, len(live))
        before = self.split("")[1]
        after = self.split("s1")[1]                            # closing a stale one leaves its group
        self.assertEqual(after, [h for h in before if h != "s1"])

    def test_an_order_only_the_alert_finds_late_is_also_asked_of_the_mail_index(self):
        self.lead_basis()
        self.add(po("viaalert", 300, verdict="neither"))
        self.c.execute("INSERT INTO alerts VALUES ('po_late', 'open', 'viaalert')")
        self.assertEqual([r[0] for r in self.q("late_po_candidates")], ["viaalert"])

    def test_closing_one_order_never_closes_another_whose_name_it_holds(self):
        self.add(po("p1", 5), po("p10", 6))
        live, _ = self.split("p1")
        self.assertEqual(live, ["p10"])

    def test_legacy_zombie_pos_fold_out_and_orders_follow_their_open_state(self):
        # Even without any closed PO baseline or with a recent ERP sync touch, a 2018 zombie PO
        # (> 365 days late and requested before CURRENT_DATE - 365) folds into stale, never live.
        self.add(
            po("zombie2018", 2900, ordered="2018-04-01", requested="2018-05-01"),
            po("recent2026", 12, ordered="2026-10-01", requested="2026-11-01"),
        )
        self.c.execute(
            "INSERT INTO records VALUES ('zombie2018', 'r-z', '2026-11-20T10:00:00Z', "
            "'2018-04-01T10:00:00Z')"
        )
        live, stale = self.split(alive="zombie2018")
        self.assertEqual(live, ["recent2026"])
        self.assertEqual(stale, ["zombie2018"])

        # A sales order's age decides nothing on its own: the late_orders measure counts an
        # order only while its view's open_state is live (worked within the time closed
        # orders take). A 2020 order nobody worked since is stale and off the list; a
        # 2020 order invoiced last month is live and stays late, however old its date.
        # (A table built before open_state keeps the old cut: test_order_open_state.)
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
            "'2026-10-15', 'open', 200, 'CAD', 'Rep', 1, '{}', 'bc', 'late', 'live', 'real', false),"
            "('so-test', 'SO-T', 'NewCo', 'CPO-4', 'standard', true, 10, '2026-11-01', "
            "'2026-10-15', 'open', 200, 'CAD', 'Rep', 1, '{}', 'bc', 'late', 'live', 'test', false)"
        )
        self.assertEqual(self.c.execute(pr.QUERIES["late_order_count"].sql).fetchone()[0], 2)
        got_orders = [r[9] for r in self.c.execute(
            pr.QUERIES["late_order_list"].sql, {"limit": 50, "offset": 0}
        ).fetchall()]
        self.assertEqual(got_orders, ["so-2020-worked", "so-2026"])


if __name__ == "__main__":
    unittest.main()
