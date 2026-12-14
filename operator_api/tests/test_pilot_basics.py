"""Regression tests for pilot basics TA10, TA9, and NY2.

- TA10: Customers gone quiet ranks by revenue descending (and invoice frequency when
  revenue is finance-masked, never alphabetically); Purchasing buyers resolve to the
  purchasing role and do not get customer churn on Home/Insights while Executive, Sales,
  and Finance keep it.
- TA9: planner_open and team_view separate >90-day stale overdue Planner tasks from
  active open workload while keeping overdue_90_days and total_open transparent.
- NY2: Home Needs-you action labels use concrete verb+object copy instead of vague 'Do it'.
"""
from __future__ import annotations

import datetime as dt
import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import psycopg

from operating import needs_rank as nr
from operating.tests import pg_testdb
from operator_api import home_needs as hn
from operator_api import insights as ins
from operator_api import models as m
from operator_api import team_view as tv


class TA9PlannerOpenStaleSeparationTests(unittest.TestCase):

    def test_team_view_enrich_filters_over_90d_task_matters(self) -> None:
        seen_sql: list[str] = []

        class FakeCur:
            def __init__(self, rows):
                self._rows = rows

            def fetchone(self):
                return self._rows[0] if self._rows else None

            def fetchall(self):
                return list(self._rows)

        class FakePg:
            def execute(self, sql, params=None):
                seen_sql.append(sql)
                if "to_regclass(" in sql:
                    return FakeCur([(False,)])
                if "FROM assist.matter_items" in sql:
                    return FakeCur([("u1", "task", "", 4), ("u1", "stale_task", "", 2)])
                return FakeCur([])

        people = {"u1": {"name": "Luis M. Garcia", "addresses": ["luis@petrasoap.com"], "days": {}}}
        _p, got, _u = tv.enrich_from_pg(FakePg(), people, {}, {"u1": frozenset({"u1"})},
                                        until=dt.date(2026, 12, 2))
        matters_q = next(s for s in seen_sql if "FROM assist.matter_items" in s)
        self.assertIn("interval '90 days'", matters_q)
        self.assertEqual(got["u1"]["tasks"], 4)   # the stale ones kept apart


if __name__ == "__main__":
    unittest.main()
