"""No sum across currencies or units, model-free (``operating.figure_sums``): rows holding more
than one currency or unit are split or refused with the reason, never printed as one number;
one currency and unit passes unchanged. The Ask's references and the report model's totals
read the rule from this one place."""
import unittest
from decimal import Decimal as D

from operating import figure_sums as fs
from operating import report_model as rm


class Rule(unittest.TestCase):
    def test_mixed_currencies_split_and_are_refused_as_one_number(self):
        rows = [(D(10), "CAD", None), (D(5), "USD", None), (D(2), "cad ", None)]
        self.assertEqual(fs.split(rows), {("CAD", None): D(12), ("USD", None): D(5)})
        self.assertIn("several currencies (CAD, USD)", fs.refusal(fs.split(rows)))
        with self.assertRaises(ValueError):
            fs.one(rows)

    def test_mixed_units_split_and_are_refused_as_one_number(self):
        rows = [(D(10), None, "kg"), (D(4), None, "lb"), (D(1), None, "kg")]
        self.assertEqual(fs.split(rows), {(None, "kg"): D(11), (None, "lb"): D(4)})
        self.assertIn("several units (kg, lb)", fs.refusal(fs.split(rows), "quantities"))
        with self.assertRaises(ValueError):
            fs.one(rows)

    def test_a_row_without_a_unit_or_currency_beside_rows_with_one_is_a_mix(self):
        self.assertIn("none stated", fs.refusal(fs.split([(D(1), "CAD", None), (D(2), None, None)])))
        self.assertIn("unit not recorded", fs.refusal(fs.split([(D(1), None, "kg"), (D(2), None, "")])))

    def test_one_currency_and_unit_passes_unchanged(self):
        self.assertEqual(fs.one([(D("1.5"), "CAD", "kg"), (D("2.5"), "CAD", "kg")]),
                         (D(4), ("CAD", "kg")))
        self.assertEqual(fs.one([(D(3), None, None), (D(4), None, None)]), (D(7), (None, None)))


class EveryRendererGoesThroughIt(unittest.TestCase):
    def test_the_ask_splits_mixed_units_and_unrecorded_units_and_prints_one_only_when_one(self):
        import json
        from operator_api import ask_refs as r
        rid = "sql://" + "c" * 20

        def result(cells):
            return {"type": "tool_call", "name": "plx.sql", "result": json.dumps({
                "result": rid, "columns": ["k", "qty", "uom"],
                "profile": {"rows": len(cells), "exact": True, "columns": [
                    {"column": "qty", "nulls": 0, "distinct": 2, "sum": "3"},
                    {"column": "uom", "nulls": 0, "distinct": 2}]},
                "rows": [{"cite": f"{rid}#row={i}", "cells": c} for i, c in enumerate(cells)]})}

        def render(cells):
            return r.render("{{sum(%s[k=a].qty)}}" % rid, [result(cells)],
                            today=__import__("datetime").date(2026, 11, 23))
        # a sum over several units is its parts, every number shown, never one false total;
        # the rows with no unit recorded are a part of their own
        for cells, said in (([["a", "1", "kg"], ["a", "2", "lb"]], "1 kg + 2 lb"),
                            ([["a", "1", "kg"], ["a", "2", None]], "1 kg + 2 with no unit recorded"),
                            ([["a", "5", "kg"], ["a", "1", "lb"], ["a", "3", "kg"]], "8 kg + 1 lb")):
            got = render(cells)
            self.assertEqual((got.text, got.bad), (said, []), cells)
        self.assertEqual(render([["a", "1", "kg"], ["a", "2", "kg"]]).text, "3 kg")
        # a smallest, largest or mean across units has no split: refused, with why
        for name in ("min", "max", "avg"):
            got = r.render("{{%s(%s[k=a].qty)}}" % (name, rid),
                           [result([["a", "1", "kg"], ["a", "2", "lb"]])],
                           today=__import__("datetime").date(2026, 11, 23))
            self.assertIn("several units (kg, lb)", got.bad[0], name)
            self.assertNotIn("3", got.text.replace(r.UNRESOLVED, ""), name)

    def test_the_ask_splits_mixed_currencies_over_rows_and_prints_one_only_when_one(self):
        import json
        from operator_api import ask_refs as r
        rid = "sql://" + "d" * 20

        def render(cells, ref):
            res = {"type": "tool_call", "name": "plx.sql", "result": json.dumps({
                "result": rid, "columns": ["k", "total", "total_currency"],
                "profile": {"rows": len(cells), "exact": True, "columns": [
                    {"column": "total", "nulls": 0, "distinct": 2,
                     "sum": [{"currency": "CAD", "sum": "3"}]}]},
                "rows": [{"cite": f"{rid}#row={i}", "cells": c} for i, c in enumerate(cells)]})}
            return r.render("{{%s(%s[k=a].total%s)}}" % (ref[0], rid, ref[1]), [res],
                            today=__import__("datetime").date(2026, 11, 23))
        mixed = [["a", "1", "CAD"], ["a", "2", "USD"], ["a", "4", "CAD"]]
        got = render(mixed, ("sum", ""))
        self.assertEqual((got.text, got.bad), ("5 CAD + 2 USD", []))
        self.assertIn("several currencies", render(mixed, ("max", "")).bad[0])
        # a row with no currency beside rows with one is a part of its own
        got = render([["a", "1", "CAD"], ["a", "7", None]], ("sum", ""))
        self.assertEqual((got.text, got.bad), ("1 CAD + 7 with no currency recorded", []))

        self.assertEqual(render([["a", "1", "CAD"], ["a", "2", "CAD"]], ("sum", "")).text, "3")

    def test_the_report_totals_split_by_the_same_rule(self):
        columns = [{"name": "Amount", "type": "money"}, {"name": "Currency", "type": "text"}]
        rows = [["10", "CAD"], ["5", "USD"]]
        sums, why = rm._money_totals(columns, rows, [0], {0: 1})
        self.assertEqual(sums, {})
        # the reader gets every number, never one total across currencies
        self.assertEqual(why, ["Amount is not totalled: its rows are in more than one currency; "
                               "by currency: 10.00 CAD + 5.00 USD."])
        # a cell that is no number adds nothing: no "0.00" part for its currency
        sums, why = rm._money_totals(columns, [["10", "CAD"], ["5", "USD"], ["n/a", "EUR"]], [0], {0: 1})
        self.assertEqual(why, ["Amount is not totalled: its rows are in more than one currency; "
                               "by currency: 10.00 CAD + 5.00 USD."])
        sums, why = rm._money_totals([dict(columns[0]), columns[1]], [["10", "CAD"], ["5", "CAD"]],
                                     [0], {0: 1})
        self.assertEqual((sums, why), ({0: "15"}, []))


if __name__ == "__main__":
    unittest.main()
