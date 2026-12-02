"""The trust scoreboard at its boundaries: a record's rule check names what is wrong, an item the
judge cannot answer is never a pass or a fail, a source that does not open fails its item, a type
below 90% or fallen past its noise is alarmed, and a stale number check is not read as a pass."""

from __future__ import annotations

import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

from evals.watch import judge as jd
from evals.watch import trust

TODAY = dt.date(2026, 12, 2)
GOOD = {"po_number": "PO1", "total_cost": 10.0}


def it(i: int, fail=None, handle=None) -> dict:
    return {"type": "files", "key": f"k{i}", "shown": f"file {i}", "handle": handle, "fail": ({"reason": fail[0], "why": fail[1]} if fail else None)}


class RecordRulesTest(unittest.TestCase):
    def reasons(self, *a):
        return [r for r, _ in trust.record_problems(*a, TODAY)]

    def test_clean_record_has_no_problem(self):
        self.assertEqual(self.reasons("PO1", "2026-03-04", GOOD), [])

    def test_each_defect_is_named(self):
        self.assertEqual(self.reasons("", "2026-03-04", GOOD), ["label_missing"])
        self.assertEqual(self.reasons("a1b2c3d4-0000-4000-8000-000000000000", None, GOOD), ["label_is_a_raw_id"])
        self.assertEqual(self.reasons("PO1", "not a date", GOOD), ["date_unparseable"])
        self.assertEqual(self.reasons("PO1", "2031-01-01", GOOD), ["date_implausible"])
        self.assertEqual(self.reasons("PO1", None, {"total_cost": -5}), ["negative_amount"])
        self.assertEqual(self.reasons("PO1", None, {}), ["no_fields"])


class JudgeTest(unittest.TestCase):
    def run_judge(self, items, answers):
        calls = []

        def ask(system, text, spend, check):
            calls.append(text)
            return answers(text)
        return trust.judge(items, "files", jd.Spend(), ask), calls

    def test_unanswered_and_thin_are_neither_pass_nor_fail(self):
        rows, _ = self.run_judge([it(1), it(2), it(3)], lambda t: None if "1" in t else {"ok": None} if "2" in t else {"ok": True})
        b = trust.block(rows)
        self.assertEqual((b["n"], b["ok"], b["unjudged"], b["pct"]), (1, 1, 2, 100.0))

    def test_rule_failure_stands_without_a_judge_turn_and_unknown_reason_is_other(self):
        rows, calls = self.run_judge([it(1, ("not_a_business_document", "no file name")), it(2)],
                                     lambda t: {"ok": False, "reason": "invented", "why": "x"})
        self.assertEqual(len(calls), 1)
        self.assertEqual([r["verdict"]["reason"] for r in rows], ["not_a_business_document", "other"])
        self.assertEqual(trust.block(rows)["pct"], 0.0)

    def test_no_row_lost_at_1_10_60(self):
        for n in (1, 10, 60):
            rows, calls = self.run_judge([it(i) for i in range(n)], lambda t: {"ok": True})
            self.assertEqual((len(rows), len(calls), trust.block(rows)["n"]), (n, n, n))


class OpensTest(unittest.TestCase):
    def test_source_that_does_not_open_fails_a_passing_item_and_no_walk_is_said(self):
        rows, _ = JudgeTest().run_judge([it(1, handle="h1"), it(2, handle="h2"), it(3, handle="h3"), it(4, handle="h4")], lambda t: {"ok": True})
        walked = {"gets": [{"id": "trust:files:k1", "status": 200}, {"id": "trust:files:k2", "status": 404},
                          {"id": "trust:files:k4", "status": "not_read:box_busy"}]}
        trust.apply_opens(rows, walked)
        self.assertEqual([r.get("opens") for r in rows], ["yes", "no", "unchecked", "unchecked"])
        b = trust.block(rows)
        self.assertEqual((b["n"], b["ok"], b["reasons"][0]["reason"], b["opens_unchecked"]), (4, 3, "does_not_open", 2))
        walkless, _ = JudgeTest().run_judge([it(1, handle="h1")], lambda t: {"ok": True})
        trust.apply_opens(walkless, None)
        self.assertEqual((walkless[0]["opens"], trust.block(walkless)["pct"]), ("unchecked", 100.0))


class AlarmTest(unittest.TestCase):
    def rec(self, pct, n=20):
        return {"trust": {"files": {"pct": pct, "n": n}}}

    def test_floor_drop_and_small_samples(self):
        hist = [self.rec(97.0) for _ in range(7)]
        self.assertEqual(trust.regressions(hist, self.rec(96.0), ["files"]), [])
        fell = trust.regressions(hist, self.rec(80.0), ["files"])
        self.assertEqual([r["metric"] for r in fell], ["trust.files.pct"])
        low = trust.regressions([self.rec(80.0)] * 7, self.rec(80.0), ["files"])
        self.assertTrue(low[0]["floor"] and low[0]["baseline"] == 90.0)
        self.assertEqual(trust.regressions(hist, self.rec(10.0, n=3), ["files"]), [])
        self.assertEqual(trust.regressions(hist, {"trust": {}}, ["files"]), [{"metric": "trust.files.pct", "unmeasured": True}])


class NumbersTest(unittest.TestCase):
    def status(self, at, results):
        d = Path(tempfile.mkdtemp()) / "s.json"
        d.write_text(json.dumps({"checked_at": at.isoformat(), "results": results}))
        return d

    def test_mismatch_and_unreadable_are_not_right_and_stale_is_not_read(self):
        now = dt.datetime(2026, 12, 2, 12, tzinfo=dt.timezone.utc)
        rs = [{"label": "a", "status": "match"}, {"label": "b", "status": "mismatch", "page": 1, "truth": 2},
              {"label": "c", "status": "unreadable"}, {"label": "d", "status": "match"}]
        b, why = trust.from_numbers(self.status(now - dt.timedelta(hours=3), rs), now)
        self.assertEqual((b["n"], b["pct"], why), (4, 50.0, None))
        self.assertEqual(b["reasons"][0]["example"]["why"], "page 1 vs database 2")
        old, why = trust.from_numbers(self.status(now - dt.timedelta(hours=80), rs), now)
        self.assertIsNone(old)
        self.assertIn("last ran", why)
        self.assertEqual(trust.from_numbers(Path("/nonexistent"), now)[0], None)


class TableTest(unittest.TestCase):
    def test_every_type_has_a_row_and_unmeasured_says_so(self):
        t = {"files": {"n": 20, "pct": 70.0, "ok": 14, "reasons": [{"reason": "x", "count": 6, "example": {"item": "i", "why": "w"}}]}}
        text = trust.table("2026-12-02", t, {"emails": "boom"}, [{"metric": "trust.files.pct", "tonight": 70}])
        self.assertEqual(text.count("\n| "), len(trust.ORDER) + 1)
        self.assertIn("70.0% ALARM", text)
        self.assertIn("boom", text)
        self.assertIn("Not measured tonight", trust.summary(t, {}))


if __name__ == "__main__":
    unittest.main()
