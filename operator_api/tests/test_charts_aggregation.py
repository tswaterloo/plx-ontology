"""Unit tests for PLAN-P2-A10 (Genie GG1c + GG2):
- GG1c: explicit time-series aggregation (>60 daily points -> weekly totals, >60 weeks ->
  monthly totals, >60 months -> yearly totals) with exact Decimal totals, zero silent
  truncation, and plain-English disclosure on the chart payload.
- GG2: structured result profile and coverage metadata extracted in ``simple_ask._cited``
  for both ``plx.sql`` and ``plx.search`` results.
"""

from __future__ import annotations

import datetime as dt
import unittest
from decimal import Decimal

from operator_api import charts as ch
from operator_api import models as m
from operator_api import simple_ask


WHY = "orders placed each day add up to the week's orders"
FLOW = {"over_time": "flow", "over_time_why": WHY}


def _daily_rows(n: int, start: dt.date = dt.date(2026, 1, 5), value: str = "10.25"):
    return [[(start + dt.timedelta(days=i)).isoformat(), value] for i in range(n)]


class ChartTimeSeriesAggregationTest(unittest.TestCase):
    def test_under_cap_daily_series_is_not_aggregated(self):
        rows = _daily_rows(ch.MAX_TIME_POINTS)
        out = ch.build({"kind": "line", "x": "day", "y": ["revenue"]}, ("day", "revenue"), rows)
        self.assertEqual(len(out["labels"]), ch.MAX_TIME_POINTS)
        self.assertIsNone(out.get("aggregation"))
        self.assertEqual(out["rows"], ch.MAX_TIME_POINTS)
        self.assertEqual(out["shown"], ch.MAX_TIME_POINTS)
        m.AskChart(**out)

    def test_240_daily_points_aggregate_to_weekly_totals_with_disclosure(self):
        # 2026-01-05 is a Monday -> 240 days (> 180 cap) spans 35 ISO weeks (34 full weeks + 2 days)
        rows = _daily_rows(240, start=dt.date(2026, 1, 5), value="10.25")
        out = ch.build({"kind": "line", "x": "day", "y": ["revenue"], **FLOW}, ("day", "revenue"), rows)
        self.assertEqual(len(out["labels"]), 35)
        self.assertEqual(out["aggregation"],
                         "240 daily points shown as 35 weekly totals (added up: " + WHY + ")")
        # Zero silent truncation: exact sum matches all 240 rows
        expected_total = float(Decimal("10.25") * 240)
        self.assertAlmostEqual(sum(out["series"][0]["values"]), expected_total, places=4)
        self.assertEqual(out["rows"], 240)
        self.assertEqual(out["shown"], 240)
        # First week has 7 days of 10.25 = 71.75; last partial week has 2 days = 20.50
        self.assertAlmostEqual(out["series"][0]["values"][0], 71.75, places=4)
        self.assertAlmostEqual(out["series"][0]["values"][-1], 20.50, places=4)
        self.assertNotIn("\u2014", out["aggregation"])
        m.AskChart(**out)

    def test_over_cap_weeks_of_daily_points_aggregate_to_monthly_totals(self):
        # 1300 daily points (~186 weeks > MAX_TIME_POINTS weeks) -> monthly totals
        rows = _daily_rows(1300, start=dt.date(2023, 1, 1), value="5")
        out = ch.build({"kind": "area", "x": "day", "y": ["orders"], **FLOW}, ("day", "orders"), rows)
        self.assertLessEqual(len(out["labels"]), ch.MAX_TIME_POINTS)
        self.assertRegex(out["labels"][0], r"^\d{4}-\d{2}$")
        self.assertTrue(out["aggregation"].startswith(
            f"1300 daily points shown as {len(out['labels'])} monthly totals"))
        self.assertAlmostEqual(sum(out["series"][0]["values"]), 6500.0, places=4)
        m.AskChart(**out)

    def test_over_cap_weekly_points_aggregate_to_monthly_totals(self):
        start = dt.date(2023, 1, 2)  # Monday
        rows = [[(start + dt.timedelta(days=7 * i)).isoformat(), "100"] for i in range(190)]
        out = ch.build({"kind": "bar", "x": "week", "y": ["spend"], **FLOW}, ("week", "spend"), rows)
        self.assertLessEqual(len(out["labels"]), ch.MAX_TIME_POINTS)
        self.assertTrue(out["aggregation"].startswith(
            f"190 weekly points shown as {len(out['labels'])} monthly totals"))
        self.assertAlmostEqual(sum(out["series"][0]["values"]), 19000.0, places=4)
        m.AskChart(**out)

    def test_non_date_labels_are_never_aggregated(self):
        rows = [[f"customer_{i}", str(i + 1)] for i in range(220)]
        out = ch.build({"kind": "bar", "x": "customer", "y": ["total"]}, ("customer", "total"), rows)
        self.assertEqual(len(out["labels"]), 220)
        self.assertIsNone(out.get("aggregation"))

    def test_faceted_daily_series_aggregates_per_panel_and_discloses(self):
        start = dt.date(2026, 1, 5)
        rows = []
        for ccy in ("CAD", "USD"):
            for i in range(200):
                rows.append([(start + dt.timedelta(days=i)).isoformat(), ccy, "2"])
        out = ch.build(
            {"kind": "line", "x": "day", "y": ["revenue"], "facet": "currency", **FLOW},
            ("day", "currency", "revenue"),
            rows,
        )
        self.assertEqual(len(out["panels"]), 2)
        for panel in out["panels"]:
            self.assertEqual(len(panel["labels"]), 29)
            self.assertAlmostEqual(sum(panel["series"][0]["values"]), 400.0, places=4)
        self.assertTrue(out["aggregation"].startswith("200 daily points shown as 29 weekly totals"))
        m.AskChart(**out)

    def test_null_values_in_bucket_stay_null_when_all_missing(self):
        start = dt.date(2026, 1, 5)
        rows = []
        for i in range(190):
            val = None if i < 7 else "1"
            rows.append([(start + dt.timedelta(days=i)).isoformat(), val])
        out = ch.build({"kind": "line", "x": "day", "y": ["v"], **FLOW}, ("day", "v"), rows)
        self.assertIsNone(out["series"][0]["values"][0])
        self.assertEqual(out["series"][0]["values"][1], 7.0)
        # a level's empty bucket stays empty too, never 0
        out = ch.build({"kind": "line", "x": "day", "y": ["v"]}, ("day", "v"), rows)
        self.assertIsNone(out["series"][0]["values"][0])
        self.assertEqual(out["series"][0]["values"][1], 1.0)


class LevelsAreNeverAddedUpTest(unittest.TestCase):
    """F6: a balance, stock, price or rate compressed by week is each week's last value;
    only a value the chart's requester states is a flow is added up, and the chart says
    which it did."""

    def test_unstated_flat_balance_stays_flat(self):
        rows = _daily_rows(336, value="1000")
        out = ch.build({"kind": "line", "x": "day", "y": ["balance"]}, ("day", "balance"), rows)
        self.assertEqual(len(out["labels"]), 48)
        self.assertEqual(set(out["series"][0]["values"]), {1000.0})
        self.assertEqual(out["aggregation"],
                         "336 daily points shown as 48 weekly values, each the week's last "
                         "(not added up: the chart does not say its values add up over time)")
        m.AskChart(**out)

    def test_level_keeps_the_latest_day_of_each_bucket_in_time_order(self):
        start = dt.date(2026, 1, 5)
        rows = [[(start + dt.timedelta(days=i)).isoformat(), str(i)] for i in range(200)]
        rows.reverse()                       # rows newest first: last is by date, not row order
        rows[0][1] = None                    # the newest day has no value: the one before is last
        out = ch.build({"kind": "line", "x": "day", "y": ["stock"], "over_time": "level",
                        "over_time_why": "units on hand at the end of each day"},
                       ("day", "stock"), rows)
        self.assertEqual(out["series"][0]["values"][:2], [6.0, 13.0])
        self.assertEqual(out["series"][0]["values"][-1], 198.0)
        self.assertIn("each the week's last (not added up: units on hand", out["aggregation"])
        self.assertEqual(out["spec"]["over_time"], {"stock": "level"})

    def test_monthly_level_over_years_is_the_years_last_month(self):
        rows = [[f"{2000 + i // 12:04d}-{i % 12 + 1:02d}", str(i)] for i in range(200)]
        out = ch.build({"kind": "line", "x": "month", "y": ["price"]}, ("month", "price"), rows)
        self.assertEqual(out["labels"][0], "2000")
        self.assertEqual(out["series"][0]["values"][0], 11.0)
        self.assertIn("monthly points shown as 17 yearly values", out["aggregation"])

    def test_combo_adds_the_flow_and_keeps_the_level(self):
        rows = [[r[0], "5", "1000"] for r in _daily_rows(336)]
        out = ch.build({"kind": "combo", "x": "day", "y": ["orders"], "y2": ["balance"],
                        "over_time": {"orders": "flow"}, "over_time_why": WHY},
                       ("day", "orders", "balance"), rows)
        by = {s["name"]: s["values"] for s in out["series"]}
        self.assertEqual(set(by["orders"]), {35.0})
        self.assertEqual(set(by["balance"]), {1000.0})
        self.assertIn("orders added up per week", out["aggregation"])
        self.assertIn("balance the week's last value (not added up)", out["aggregation"])
        m.AskChart(**out)

    def test_a_statement_that_cannot_be_read_draws_nothing(self):
        for bad in ({"over_time": "stock", "over_time_why": "x"},       # unknown word
                    {"over_time": "flow"},                              # no reason
                    {"over_time": {"other": "flow"}, "over_time_why": "x"},
                    {"over_time": ["flow"], "over_time_why": "x"},
                    {"over_time_why": 3}):
            with self.subTest(bad=bad), self.assertRaises(ch.NotDrawn):
                ch.build({"kind": "line", "x": "day", "y": ["v"], **bad}, ("day", "v"),
                         _daily_rows(3))
            self.assertIsNone(ch.parse({"kind": "line", "x": "day", "y": ["v"], **bad}))

    def test_the_model_says_what_a_series_is_over_time_and_no_catalogue_overrides_it(self):
        """WHO DECIDES (owner 12-08): what a series is over time is the model's word on the
        chart (``over_time`` with its reason), even over a catalogue measure's result; the host
        draws what was said and keeps it on the spec, so a pinned tile draws the same."""
        rows = _daily_rows(336, value="1000")
        events = [{"type": "tool_call", "name": "plx.sql", "is_error": False,
                   "arguments": {"measure": "ar_trend", "by": "day"},
                   "result": {"result": "sql://ar1", "columns": ["day", "open_ar"],
                              "rows": [{"cells": r} for r in rows]}}]
        for said in ("level", "flow"):
            with self.subTest(said=said):
                text = ('```chart {"type": "line", "result": "sql://ar1", "x": "day", '
                        f'"y": ["open_ar"], "over_time": "{said}", "over_time_why": "the model read it"}}\n```')
                _, drawn = ch.blocks(text, events)
                self.assertEqual(len(drawn), 1)
                out = drawn[0]
                self.assertEqual(out["spec"]["over_time"], {"open_ar": said})
                self.assertNotIn("measure", out)
                again = ch.build(out["spec"], ("day", "open_ar"), rows)
                self.assertEqual(again["series"], out["series"])
                m.AskChart(**out)


class CitedProfileMetadataTest(unittest.TestCase):
    def test_sql_result_extracts_rows_time_range_views_and_truncation_note(self):
        events = [
            {
                "type": "tool_call",
                "name": "plx.sql",
                "is_error": False,
                "arguments": {"sql": "SELECT order_date, total FROM purchase_orders"},
                "result": {
                    "result": "sql://abc123",
                    "columns": ["order_date", "total"],
                    "rows": [
                        {"cite": "sql://abc123#row=0", "cells": ["2026-01-10", "100"]},
                        {"cite": "sql://abc123#row=1", "cells": ["2026-11-20", "250"]},
                    ],
                    "row_count": 2,
                    "truncated": True,
                    "views": ["purchase_orders"],
                    "as_of": "2026-11-25T10:00:00Z",
                    "profile": {
                        "rows": 240,
                        "exact": True,
                        "columns": {
                            "order_date": {"min": "2026-01-10", "max": "2026-11-20", "nulls": 0, "distinct": 120},
                            "total": {"min": "10", "max": "5000", "sum": "90000", "nulls": 0, "distinct": 200},
                        },
                    },
                },
            }
        ]
        tables = simple_ask.cited(events)
        self.assertEqual(len(tables), 1)
        prof = tables[0]["profile"]
        self.assertEqual(prof["rows_read"], 240)
        self.assertEqual(prof["rows_shown"], 2)
        self.assertTrue(prof["exact"])
        self.assertEqual(prof["time_range"], "2026-01-10 to 2026-11-20")
        self.assertEqual(prof["views"], ["purchase_orders"])
        self.assertEqual(prof["coverage_note"], "Showing 2 of 240 rows.")
        m.CitedTable(**tables[0])

    def test_search_result_extracts_coverage_window_sources_and_withheld_note(self):
        events = [
            {
                "type": "tool_call",
                "name": "plx.search",
                "is_error": False,
                "arguments": {"query": "freight"},
                "result": {
                    "documents": [
                        {"citation": "original://mail/1", "snippet": "Freight invoice attached"},
                    ],
                    "coverage": {
                        "shown": 1,
                        "matched": 14,
                        "sources": ["mail", "teams"],
                        "since": "2026-10-01",
                        "until": "2026-11-25",
                    },
                    "completeness": {"complete": False, "truncated": True},
                    "egress_withheld": 2,
                },
            }
        ]
        tables = simple_ask.cited(events)
        self.assertEqual(len(tables), 1)
        prof = tables[0]["profile"]
        self.assertEqual(prof["rows_read"], 14)
        self.assertEqual(prof["rows_shown"], 1)
        self.assertFalse(prof["exact"])
        self.assertEqual(prof["time_range"], "2026-10-01 to 2026-11-25")
        self.assertEqual(prof["views"], ["mail", "teams"])
        self.assertIn("Showing 1 of 14 matching items.", prof["coverage_note"])
        self.assertIn("2 items withheld by access policy.", prof["coverage_note"])
        self.assertNotIn("\u2014", prof["coverage_note"])
        m.CitedTable(**tables[0])


if __name__ == "__main__":
    unittest.main()
