"""The nightly invariants (``operating.numbers_invariants``): each rule counts what breaks one
definition and a RISING share alarms through ``disagreement_worse``; a standing count and a
first run do not. Evidence label: isolated-fixture (the number check's fake app and database)."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from operating import numbers_check as nc
from operating import numbers_invariants as inv
from operating import ops_alarms_numbers as alarm
from operating.tests.test_numbers_check import FakeApp, FakeDb, api_for, world

NIGHT = [datetime(2026, 12, d, 6, 20, tzinfo=timezone.utc) for d in (2, 3, 4, 5)]


def run_rules(routes=None, answers=None, **broken):
    base_routes, base_answers = world(**broken)
    ctx = nc.Ctx(api_for(FakeApp({**base_routes, **(routes or {})})),
                 FakeDb({**base_answers, **(answers or {})}), NIGHT[0])
    got = {r.id: r for r in nc.run_checks(ctx, "invariant")}
    return got, ctx.disagreements


class Rules(unittest.TestCase):
    def test_a_healthy_world_breaks_no_rule_and_nothing_is_unreadable(self):
        got, rules = run_rules()
        self.assertTrue(got and all(r.status == "match" for r in got.values()),
                        {k: r.detail for k, r in got.items() if r.status != "match"})
        for key in ("late.card_vs_list", "late.buckets_vs_total", "po_value.total_basis",
                    "owed.above_total", "currency.rows_across", "lists.count_vs_measure"):
            self.assertEqual(rules[key]["count"], 0, key)

    def test_late_surfaces_that_count_apart_are_counted(self):
        _got, rules = run_rules(
            routes={"sidebar": {"late_total": 4}, "late?offset=0&limit=1": {
                "total": 1, "buckets": [{"id": "lead_time", "kind": "listed", "count": 3},
                                        {"id": "unplaced", "kind": "listed", "count": 1}]}})
        self.assertEqual(rules["late.sidebar_vs_list"]["count"], 3)
        self.assertEqual(rules["late.buckets_vs_total"]["count"], 3)
        self.assertEqual(rules["late.unplaced"]["count"], 1)

    def test_po_value_and_owed_and_currency_rules_count_rows(self):
        _got, rules = run_rules(answers={
            "po_value_lines": [(578, 4)], "po_value": [(5000, 2, 6000, 7, 5000, 376, 9)],
            "owed": [(100, 90, 5, 6)], "owed_empty": [(10, 3)], "currency_rows": [(100, 8)]})
        want = {"po_value.unverified_line_priced": 4, "po_value.total_not_positive": 2,
                "po_value.total_basis": 7, "po_value.lines_total_zero": 376,
                "po_value.header_lines_differ": 9, "owed.above_total": 5, "owed.negative": 6,
                "owed.empty_with_receivable": 3, "currency.rows_across": 8}
        self.assertEqual({k: rules[k]["count"] for k in want}, want)
        self.assertEqual(rules["po_value.total_basis"]["of"], 6000)

    def test_a_list_that_counts_apart_from_its_measure_is_counted(self):
        _got, rules = run_rules(routes={
            "records/list?view=batches&f=on_hold:yes&limit=1&facets=false": {"total": 8}})
        self.assertEqual(rules["lists.count_vs_measure"]["count"], 5)

    def test_a_tile_off_the_stored_values_is_counted_and_an_unreadable_one_said(self):
        _got, rules = run_rules(answers={"measure_values": lambda p: [("now", "", 99, 0)]})
        self.assertGreater(rules["tiles.value_vs_measure"]["count"], 0)
        self.assertGreater(rules["tiles.unread"]["count"], 0)   # the world serves a few tiles

    def declared_world(self, usd_held="396553.00"):
        """A world whose two linked built-in tiles are served beside their stored values."""
        from operating import insight_links as links
        month = links.period_key({"period": "this_month"})
        shown = {"receivables_overdue_net": [("now", "CAD", 1, "120481.07"), ("now", "USD", 1, usd_held)],
                 "revenue": [(month, "CAD", 1, "5000.00")]}

        def held(p):
            return shown.get(p[0], [("now", "", 3, 3)])
        routes = {"insights/revenue_this_month_outlook": {
            "columns": ["currency", "month_so_far", "full_months"], "rows": [["CAD", "5000.00", 12]]}}
        linked = set(links.declared_links())
        self.assertEqual(linked, {"receivables_to_chase", "revenue_this_month_outlook"})
        return run_rules(routes=routes, answers={"measure_values": held})[1]

    def test_a_declared_builtin_total_equal_to_its_measure_breaks_no_rule(self):
        rules = self.declared_world()
        self.assertEqual((rules["tiles.builtin_vs_measure"]["count"], rules["tiles.builtin_vs_measure"]["of"],
                          rules["tiles.builtin_unread"]["count"]), (0, 3, 0))

    def test_a_declared_builtin_total_off_its_measure_is_counted(self):
        rules = self.declared_world(usd_held="1.00")
        self.assertEqual(rules["tiles.builtin_vs_measure"]["count"], 1)

    def test_a_surface_that_cannot_be_read_is_unreadable_never_a_pass(self):
        got, _rules = run_rules(routes={"sidebar": lambda p: (503, {"error": {"code": "down"}})})
        self.assertEqual(got["invariant.late"].status, "unreadable")

    def test_the_catalogue_states_a_currency_on_every_money_measure(self):
        self.assertFalse([k for k, m in inv.money_measures().items()
                          if not inv.states_currency(m)])
        self.assertFalse(inv.states_currency({"unit": "money", "per": "", "sql": "SELECT 1"}))
        self.assertTrue(inv.states_currency(
            {"per": "", "sql": "SELECT sum(t) FROM x GROUP BY total_currency"}))

    def test_a_tile_with_a_breakdown_is_not_compared(self):
        body = {"columns": ["customer", "value"], "rows": [["a", "1"]]}
        self.assertIsNone(inv._tile_points(body, ""))
        aux = {"columns": ["month", "c", "value", "row_count"], "rows": [["2026-11-01", "CAD", "2", "3"]]}
        self.assertEqual(inv._tile_points(aux, "c"), {("month:2026-11", "CAD"): "2"})


class LinesSumOfZero(unittest.TestCase):
    def settle(self, **values):
        from types import SimpleNamespace
        from operating.pg import business_views  # noqa: F401 - its submodules import in this order
        from operating.pg.business_views_supply_pricing import settle_total
        row = SimpleNamespace(values=dict(values), cites={"lines_total": ["h", "p"]},
                              col_marks={"lines_total": "x"})
        settle_total(row)
        return row.values

    def test_lines_that_all_state_zero_sum_to_no_price_never_zero(self):
        got = self.settle(total=None, lines_total=Decimal("0.00"), lines_total_currency="CAD",
                          lines_basis="verified")
        self.assertEqual((got["lines_total"], got["lines_total_currency"], got["lines_basis"]),
                         (None, None, None))
        self.assertIsNone(got["header_lines_differ"])

    def test_a_header_total_stays_beside_lines_of_zero_and_priced_lines_stay(self):
        got = self.settle(total=Decimal("50"), total_basis="header", lines_total=Decimal("0"),
                          lines_total_currency="CAD", lines_basis="verified")
        self.assertEqual((got["total"], got["lines_total"]), (Decimal("50"), None))
        kept = self.settle(total=Decimal("100"), total_basis="header",
                           lines_total=Decimal("95"), lines_total_currency="CAD",
                           total_currency="CAD", lines_basis="verified")
        self.assertEqual((kept["lines_total"], kept["header_lines_differ"]),
                         (Decimal("95"), False))


class Mechanism(unittest.TestCase):
    """The one share-change mechanism: only a rising share breaches."""

    def night(self, state, day, count, of=100, unreadable=False):
        routes, answers = world()
        answers["owed"] = nc.Unreadable("the invoices cannot be read") if unreadable else [(of, of, count, 0)]
        nc.run(state, api=api_for(FakeApp(routes)), db=FakeDb(answers), now=NIGHT[day])
        held = json.loads((state / "numbers-check" / "status.json").read_text())
        return held, alarm.numbers_check(state, NIGHT[day], False)

    def worse(self, held):
        mine = {k: d for k, d in held["disagreements"].items() if k.startswith("owed.")}
        return alarm.disagreement_worse({"disagreements": mine})

    def test_standing_is_information_rising_breaches_and_a_first_run_says_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            held, _ = self.night(state, 0, 2)
            self.assertIsNone(held["disagreements"]["owed.above_total"]["share_change"])
            self.assertEqual(self.worse(held), 0)
            held, _ = self.night(state, 1, 2)
            self.assertEqual(held["disagreements"]["owed.above_total"]["share_change"], 0)
            self.assertEqual(self.worse(held), 0)
            held, found = self.night(state, 2, 5)
            self.assertGreater(held["disagreements"]["owed.above_total"]["share_change"], 0)
            self.assertEqual(self.worse(held), 1)
            self.assertEqual(found["state"], "breach")
            self.assertIn("invoices still owing more than their total", found["detail"])

    def test_an_unreadable_night_carries_the_last_baseline_so_a_rise_after_it_still_breaches(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self.night(state, 0, 2)
            held, _ = self.night(state, 1, 0, unreadable=True)
            got = held["disagreements"]["owed.above_total"]
            self.assertIsNone(got["count"])                      # the group is still said unread
            self.assertEqual(got["baseline"], {"day": "2026-12-02", "count": 2, "of": 100})
            self.assertEqual([r["status"] for r in held["results"] if r["id"] == "invariant.owed"],
                             ["unreadable"])
            held, _ = self.night(state, 2, 1, unreadable=True)   # a second night unread: still unchanged
            self.assertEqual(held["disagreements"]["owed.above_total"]["baseline"],
                             {"day": "2026-12-02", "count": 2, "of": 100})
            held, found = self.night(state, 3, 5)
            self.assertEqual(held["disagreements"]["owed.above_total"]["baseline"]["count"], 2)
            self.assertGreater(held["disagreements"]["owed.above_total"]["share_change"], 0)
            self.assertEqual(self.worse(held), 1)

    def test_a_share_that_falls_is_not_a_breach(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self.night(state, 0, 5)
            held, _ = self.night(state, 1, 2)
            self.assertLess(held["disagreements"]["owed.above_total"]["share_change"], 0)
            self.assertEqual(self.worse(held), 0)


if __name__ == "__main__":
    unittest.main()
