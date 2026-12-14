"""Records' lists are generated from the business views' metadata: every view the page door
serves has one, a list shows only what the metadata allows, and its named reads are fixed
statements (sort, filters and text are bound, never spliced)."""
import re
import unittest

from operating import page_reads, record_lists as rl
from operating.pg import business_views as bv
from operating.pg.copies_sql import disputes_select


class RecordListSpecs(unittest.TestCase):
    def test_every_view_the_page_door_serves_has_a_list_and_no_other_does(self):
        plain = {n for n, v in bv.VIEWS.items() if v.fill is None and v.listed}
        self.assertEqual(set(rl.specs()), plain)
        for communications in [n for n, v in bv.VIEWS.items() if v.fill is not None]:
            self.assertNotIn(communications, rl.specs())

    def test_a_list_shows_no_permission_key_or_unpaired_money_column(self):
        for spec in rl.specs().values():
            view = bv.VIEWS[spec.view]
            names = [c.name for c in spec.columns]
            self.assertEqual(len(names), len(set(names)), spec.view)
            for c in spec.columns:
                self.assertIsNotNone(view.col(c.name), (spec.view, c.name))
                self.assertNotIn(c.name, ("handle", "access_class", "col_class", "ai_ok", "source_systems"))
                self.assertNotRegex(c.name, r"_handles?$")
                if c.kind == "money":   # money is never shown without its currency
                    self.assertEqual(view.col(c.currency).kind, "currency", (spec.view, c.name))
            self.assertIn(spec.sort, names)
            self.assertIn(spec.direction, ("asc", "desc"))
            for f in spec.filters:
                # the BC pilot flag is read with the row and offered as a filter, never a column
                self.assertIn(f.name, names + ([rl.PILOT] if spec.pilot else []) + [rl.SCOPE])

    def test_a_list_leaves_out_the_pilot_flag_a_repeated_total_and_the_columns_blank_in_the_data(self):
        every = {c.name for spec in rl.specs().values() for c in spec.columns}
        self.assertNotIn("pilot", every)
        self.assertNotIn("lines_total", every)
        po = {c.name for c in rl.specs()["purchase_orders"].columns}
        self.assertNotIn("requested_date", po)
        self.assertEqual(rl.specs()["purchase_orders"].sort, "order_date")

    def test_a_yes_no_filter_is_the_columns_own_value_never_a_measure(self):
        """12-09: no measure re-reads a column (whether a batch is really held is the model's
        judgement, asked): the batches' on-hold filter is the stored flag, NULL its own third
        choice, as every other yes/no filter."""
        from operating import measures
        sql = rl.queries()["list__batches__count"].sql
        self.assertNotIn(measures.where_sql("batches_on_hold"), sql)
        self.assertIn("(%(f_on_hold)s = 'no' AND NOT \"on_hold\")", sql)
        self.assertIn(("unknown", "Not recorded"), rl.boolean_values("batches", "on_hold"))

    def test_on_hold_yes_leaves_out_records_their_own_status_says_cancelled(self):
        """Review 12-10: every cancelled batch carries the on-hold flag (2,073 of 2,632 live),
        so "yes" leaves out rows whose own status is the source's exact "Cancelled" and offers
        them as a choice of their own, said in its label: no row lost, none guessed."""
        sql = rl.queries()["list__batches__count"].sql
        self.assertIn("(%(f_on_hold)s = 'yes' AND \"on_hold\" AND NOT coalesce(\"status\" IN "
                      "('Cancelled'), false))", sql)
        self.assertIn("(%(f_on_hold)s = 'ended' AND \"on_hold\" AND coalesce(\"status\" IN "
                      "('Cancelled'), false))", sql)
        values = dict(rl.boolean_values("batches", "on_hold"))
        self.assertEqual(set(values), {"yes", "no", "ended", "unknown"})
        self.assertIn("Cancelled", values["yes"])
        # a flag with no ended status declared stays the plain column
        self.assertNotIn("ended", dict(rl.boolean_values("lots", "on_hold")))
        self.assertNotIn(("unknown", "Not recorded"), rl.boolean_values("purchase_orders", "pilot"))
        sql = rl.queries()["list__sales_orders__count"].sql
        self.assertIn('"of_record" = (%(f_of_record)s = \'yes\')', sql)
        self.assertIn('"of_record" IS NULL', sql)

    def test_status_columns_are_listed_and_filterable(self):
        spec = rl.specs()["purchase_orders"]
        self.assertEqual({f.name for f in spec.filters if f.kind == "choice"}, {"status", "verdict"})
        self.assertEqual(rl.label_of("po_number"), "PO number")

    def test_reads_are_fixed_statements_with_every_value_bound(self):
        reads = rl.queries()
        for spec in rl.specs().values():
            for c in spec.columns:
                for direction in ("asc", "desc"):
                    q = reads[rl.list_name(spec.view, c.name, direction)]
                    self.assertEqual(set(q.params), set(re.findall(r"%\((\w+)\)s", q.sql)))
                    # the row's handle, withheld cells and disputed copies (said in place
                    # of a blank, ``copies_sql.said``)
                    self.assertIn("handle, withheld, " + disputes_select(spec.view) + " FROM",
                                  q.sql)
                    self.assertTrue(q.sql.rstrip().endswith("OFFSET %(offset)s"))
            self.assertIn(f"list__{spec.view}__count", reads)
        # they are the ones the page door answers (an unknown name is refused there)
        for name in reads:
            self.assertEqual(page_reads.QUERIES[name], reads[name])

    def test_every_record_list_shows_real_records_by_default_with_the_measures_own_class(self):
        from operating import measures
        scoped = [s for s in rl.specs().values() if s.scoped]
        self.assertTrue(scoped)
        self.assertIn("sales_orders", {s.view for s in scoped})
        for spec in scoped:
            self.assertIsNotNone(spec.filter(rl.SCOPE))
            cls = measures.record_class_sql(spec.view)
            for name in (rl.list_name(spec.view, spec.sort, spec.direction), f"list__{spec.view}__count"):
                sql = rl.queries()[name].sql
                self.assertIn(f"{cls} = 'test'", sql)
                self.assertIn(f"{cls} = 'pilot'", sql)
                self.assertIn(f"%({rl.param(rl.SCOPE)})s = 'all'", sql)   # one filter lifts it
            self.assertIn(f"list__{spec.view}__left_out", rl.queries())

    def test_the_counts_beside_a_filters_options_are_of_the_rows_the_list_shows(self):
        reads = rl.queries()
        for spec in rl.specs().values():
            if not spec.scoped or f"list__{spec.view}__choices" not in reads:
                continue
            q = reads[f"list__{spec.view}__choices"]
            self.assertIn(rl._scope_term(spec), q.sql)   # the list's own scope text, not a copy
            self.assertIn(rl.param(rl.SCOPE), q.params)
        self.assertIn(rl._scope_term(rl.specs()["sales_orders"]),
                      reads["list__sales_orders__choices"].sql)

    def test_the_sales_order_list_leaves_out_quotes_by_the_booked_measures_own_row_definition(self):
        from operating import measures
        sql = rl.queries()["list__sales_orders__count"].sql
        self.assertIn(measures.base_where_sql("orders_booked"), sql)
        self.assertIn("'quotes'", rl.queries()["list__sales_orders__left_out"].sql)

    def test_days_late_and_the_verdict_are_the_stored_columns_never_a_measure(self):
        """A list cell is the column as the view holds it: no late measure blanks a row's days
        or turns a verdict into "late (not counted)" (12-09: what is really late is the model's)."""
        from operating import measures
        for view, measure in (("sales_orders", "late_orders"),
                              ("purchase_orders", "late_purchase_orders")):
            sql = rl.queries()[rl.list_name(view, "days_late", "desc")].sql
            self.assertNotIn(measures.where_sql(measure), sql)
            self.assertIn('SELECT "', sql)
            self.assertIn('ORDER BY "days_late" DESC NULLS LAST', sql)
            self.assertEqual(rl.shown_sql(view, "days_late"), '"days_late"')
        self.assertEqual(rl.shown_sql("purchase_orders", "verdict"), '"verdict"')
        self.assertNotIn("not counted", rl.queries()["list__purchase_orders__choices"].sql)
        self.assertFalse(hasattr(rl, "measured_filters"))


if __name__ == "__main__":
    unittest.main()
