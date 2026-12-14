"""The nightly invariants (``operating.numbers_invariants``): each rule counts what breaks one
definition and a RISING share alarms through ``disagreement_worse``; a standing count and a
first run do not. Evidence label: isolated-fixture (the number check's fake app and database)."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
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
        for key in ("po_value.system_value_without_copy", "owed.above_total",
                    "currency.rows_across"):
            self.assertEqual(rules[key]["count"], 0, key)
        # retired 12-09: the late purchase orders are the model's answer (numbers_checks
        # late_pos holds the surfaces to its one count) and no list filter is a measure
        self.assertFalse([k for k in got if k.startswith(("invariant.late", "invariant.lists"))])
        self.assertFalse([k for k in rules if k.startswith(("late.", "lists."))])

    def test_po_value_and_owed_and_currency_rules_count_rows(self):
        _got, rules = run_rules(answers={
            "po_value_lines": [(578, 4)], "po_value": [(6000, 7, 9)],
            "owed": [(100, 90, 5, 6)], "owed_empty": [(10, 3)], "currency_rows": [(100, 8)]})
        want = {"po_value.unverified_line_unstated": 4,
                "po_value.system_value_without_copy": 7, "po_value.amount_without_currency": 9,
                "owed.above_total": 5, "owed.negative": 6,
                "owed.empty_with_receivable": 3, "currency.rows_across": 8}
        self.assertEqual({k: rules[k]["count"] for k in want}, want)
        self.assertEqual(rules["po_value.system_value_without_copy"]["of"], 6000)

    def test_every_statement_passes_psycopg_placeholder_parsing(self):
        # 12-14: po_value's LIKE '%,x,%' made psycopg refuse the statement ("got '%,'") and the
        # whole invariant read unreadable every night; the fake database never parsed SQL
        try:
            from psycopg import adapt
            from psycopg._queries import PostgresQuery
        except ImportError:   # pragma: no cover
            self.skipTest("psycopg not installed")
        sent: list[tuple[str, tuple]] = []

        class Recording(FakeDb):
            def q(self, sql, params=()):
                sent.append((sql, tuple(params)))
                return super().q(sql, params)
        base_routes, base_answers = world()
        db = Recording(base_answers)
        nc.run_checks(nc.Ctx(api_for(FakeApp(base_routes)), db, NIGHT[0]), "invariant")
        self.assertIn("po_value", db.sqls)
        for sql, params in sent:
            with self.subTest(sql[:60]):
                PostgresQuery(adapt.Transformer()).convert(sql, params)

    def test_a_figure_that_cannot_be_read_is_unreadable_never_a_pass(self):
        got, _rules = run_rules(answers={"owed": RuntimeError("standby down")})
        self.assertEqual(got["invariant.owed"].status, "unreadable")

    def test_the_catalogue_states_a_currency_on_every_money_measure(self):
        self.assertFalse([k for k, m in inv.money_measures().items()
                          if not inv.states_currency(m)])
        self.assertFalse(inv.states_currency({"unit": "money", "per": "", "sql": "SELECT 1"}))
        self.assertTrue(inv.states_currency(
            {"per": "", "sql": "SELECT sum(t) FROM x GROUP BY total_currency"}))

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
