"""A line over time is drawn in time order with its missing months present."""
from __future__ import annotations

import unittest

from operator_api import charts as ch
from operator_api import models as m


def line(rows, cols=("month", "v"), **kw):
    spec = {"kind": "line", "x": cols[0], "y": [cols[-1]]}
    spec.update(kw.pop("spec", {}))
    return ch.build(spec, cols, rows, **kw)


class TimeOrderTest(unittest.TestCase):
    def test_unordered_months_are_sorted(self):
        out = line([["2026-03", 3], ["2026-01", 1], ["2026-02", 2], ["2026-06", 6]])
        self.assertEqual(out["labels"], ["2026-01", "2026-02", "2026-03", "2026-04", "2026-05", "2026-06"])
        self.assertEqual(out["series"][0]["values"], [1, 2, 3, None, None, 6])
        m.AskChart(**out)

    def test_split_series_each_in_order(self):
        rows = [["2026-04", "a", 4], ["2026-01", "a", 1], ["2026-02", "b", 2], ["2026-04", "b", 5]]
        out = ch.build({"kind": "line", "x": "month", "y": ["v"], "split": "s"},
                       ("month", "s", "v"), rows)
        self.assertEqual(out["labels"], ["2026-01", "2026-02", "2026-03", "2026-04"])
        by = {s["name"]: s["values"] for s in out["series"]}
        self.assertEqual(by["a"], [1, None, None, 4])
        self.assertEqual(by["b"], [None, 2, None, 5])

    def test_missing_month_zero_for_a_sum_gap_for_an_average(self):
        """Whether a month with no row is 0 is what the requester (the model) said the values
        are over time: a flow (a sum or count) is 0, anything else a gap; never a catalogue's."""
        rows = [["2026-01", 5], ["2026-03", 7]]
        flow = {"over_time": "flow", "over_time_why": "invoices issued each month"}
        level = {"over_time": "level", "over_time_why": "the balance at month end"}
        self.assertEqual(line(rows, spec=flow)["series"][0]["values"], [5, 0.0, 7])
        out = line(rows, spec=level)
        self.assertEqual(out["series"][0]["values"], [5, None, 7])
        self.assertIn("no data", out["aggregation"])
        self.assertIn("zero", line(rows, spec=flow)["aggregation"])
        self.assertEqual(line(rows)["series"][0]["values"], [5, None, 7])   # unsaid: a gap

    def test_year_boundary_and_days(self):
        out = line([["2026-02", 1], ["2025-11", 2]])
        self.assertEqual(out["labels"], ["2025-11", "2025-12", "2026-01", "2026-02"])
        # days are ordered but not filled: a weekly series has no missing days
        out = line([["2026-01-15", 1], ["2026-01-01", 2], ["2026-01-08", 3]], cols=("day", "v"))
        self.assertEqual(out["labels"], ["2026-01-01", "2026-01-08", "2026-01-15"])
        self.assertEqual(out["series"][0]["values"], [2, 3, 1])
        self.assertNotIn("aggregation", out)

    def test_panels_each_ordered(self):
        rows = [["x", "2026-02", 2], ["x", "2026-01", 1], ["y", "2026-03", 3], ["y", "2026-01", 9]]
        out = ch.build({"kind": "line", "x": "month", "y": ["v"], "facet": "f"},
                       ("f", "month", "v"), rows)
        self.assertEqual([p["labels"] for p in out["panels"]],
                         [["2026-01", "2026-02"], ["2026-01", "2026-02", "2026-03"]])

    def test_other_labels_keep_query_order(self):
        out = line([["Beta", 1], ["Alpha", 2]])
        self.assertEqual(out["labels"], ["Beta", "Alpha"])
        self.assertNotIn("aggregation", out)

    def test_complete_series_is_not_annotated(self):
        out = line([["2026-02", 2], ["2026-01", 1]])
        self.assertNotIn("aggregation", out)

    def test_over_time_said_flow_for_every_value_decides_zero_fill_never_a_catalogue(self):
        rows = [["2026-03", 3], ["2026-01", 1]]
        flow = ch.build({"kind": "line", "x": "m", "y": ["v"], "over_time": {"v": "flow"},
                         "over_time_why": "a count per month"},
                        ("m", "v"), rows)
        self.assertEqual(flow["series"][0]["values"], [1, 0, 3])
        said_nothing = ch.build({"kind": "line", "x": "m", "y": ["v"]}, ("m", "v"), rows)
        self.assertNotEqual(said_nothing["series"][0]["values"], [1, 0, 3])


if __name__ == "__main__":
    unittest.main()
