"""The nightly record-quality check at its boundaries: ``record_quality.score`` over a sample
of business rows (each rule's verdict, a record that cannot be read fails, the same handles
read again score the same records), its status as the number check's line and the ops
alarm's, and its part in the quality watch (a fall is a regression, a failed run is said).
Evidence: isolated-fixture."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from operating import ops_alarms_numbers
from operating import record_evidence as rev
from operating import record_quality as rq

TODAY = date(2026, 12, 2)


class Result:
    def __init__(self, rows, cols=None):
        self.rows = list(rows)
        self.description = [type("C", (), {"name": c})() for c in (cols or ())]

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


def po(n, **over):
    row = {"handle": f"api://po/{n}@v", "po_number": f"PO1{n:05d}",
           "supplier_po_number": f"PO{n}", "supplier": "Actera", "supplier_handle": "bc://v/1",
           "order_date": date(2026, 10, 1), "requested_date": None, "promised_date": None,
           "status": "open", "subtotal": Decimal("10"),
           "source_systems": "filemaker,portal"}
    row.update(over)
    return row


class Pg:
    """The purchase_orders view and what each row's page shows (its lines, documents and
    their verdicts, given per handle)."""

    def __init__(self, rows, *, shared=(), lines=None, docs=None, broken=(), unbuilt=False):
        self.rows, self.shared, self.lines = rows, set(shared), lines or {}
        self.unbuilt = unbuilt      # the view has no subtotal column until its rebuild
        self.docs, self.broken = docs or {}, set(broken)
        self.rolled = 0

    def execute(self, sql, params=None):
        p = params or {}
        if sql == rq.HAS_COLUMN_SQL:                    # does the view hold the column yet
            return Result([] if self.unbuilt else [(1,)])
        if sql.startswith("SELECT count(*) FILTER"):    # the disagreement count of the view
            if self.unbuilt:
                raise AssertionError("the count read a column the view does not have")
            return Result([(sum(bool(r.get("lines_differ")) for r in self.rows),
                            sum(r.get("lines_differ") is not None for r in self.rows))])
        if sql.startswith("SELECT * FROM biz.purchase_orders ORDER BY md5"):
            cols = list(self.rows[0])
            return Result([tuple(r.values()) for r in self.rows][:p["n"]], cols)
        if sql.startswith("SELECT * FROM biz.purchase_orders WHERE handle = ANY"):
            cols = list(self.rows[0])
            return Result([tuple(r.values()) for r in self.rows if r["handle"] in p["h"]], cols)
        if "FROM biz.purchase_orders WHERE" in sql:     # record_identity.holders
            n = 2 if p["v"] in self.shared else 1
            return Result([(f"h{i}", f"supplier{i}", None, "bc") for i in range(n)])
        if sql.startswith("SELECT count(*), count(line_total)"):
            return Result([self.lines.get(p["h"], (0, 0, None))])
        if sql == rev.ROW_ROOT_SQL:
            if p["h"] in self.broken:
                raise RuntimeError("relation does not exist")
            return Result([("purchase_orders", [f"PurchaseOrder:x:{p['h']}"])])
        if sql == rq.DOCS_SQL:
            return Result([(h, None) for h in self.docs.get(p["r"][0].split(":", 2)[2], {})])
        raise AssertionError(f"unexpected statement: {sql[:70]}")

    def rollback(self):
        self.rolled += 1


def verdicts(handle_docs):
    def fake(pg, root, docs, today):
        held = handle_docs.get(root.split(":", 2)[2], {})
        return {d["citation"]: held[d["citation"]] for d in docs}
    return fake


def read_root(pg, oid, today):
    return rev.Root(frozenset({oid}))


class Score(unittest.TestCase):
    def run_score(self, pg, docs=None, **kw):
        with mock.patch.object(rev, "assess", verdicts(docs or {})), \
                mock.patch.object(rev, "read_root", read_root):
            return rq.score(pg, seed="2026-12-02", today=TODAY, kinds=["purchase_order"], **kw)

    def test_each_rule_on_a_purchase_order(self):
        ev = rev.Verdict(rev.EVIDENCE, "linked", "verified")
        lead = rev.Verdict(rev.POSSIBLE, "only cites the number", "lead")
        log = rev.Verdict(rev.LEFT_OUT, "a system file")
        rows = [po(1),                                                      # passes
                po(2, supplier_po_number=None, po_number="PO100439"),       # shared number
                po(3, supplier=None),                                       # no supplier
                po(4, subtotal=Decimal("0")),           # 0 beside priced lines: the summary's
                po(5, order_date=None),                                     # no date
                po(6, subtotal=None)]                   # no header amount: nothing compared
        docs = {r["handle"]: {"gm://a": ev, "sp://log": log, "sp://png": lead}
                for r in rows}
        pg = Pg(rows, shared={"PO100439"},
                lines={rows[3]["handle"]: (2, 2, Decimal("30")),
                       rows[5]["handle"]: (1, 1, Decimal("12"))},
                docs={r["handle"]: list(docs[r["handle"]]) for r in rows})
        got = self.run_score(pg, docs)["kinds"]["purchase_order"]
        failed = {f["handle"]: set(f["failed"]) for f in got["fails"]}
        # a header beside lines that differ is no failure of the order: the view's one
        # summary count says it (two statements, neither chosen)
        self.assertEqual(failed, {rows[1]["handle"]: {"identity"},
                                  rows[2]["handle"]: {"counterparty"},
                                  rows[4]["handle"]: {"dates"}})
        self.assertEqual((got["n"], got["pass"], got["pct"]), (6, 3, 50.0))
        self.assertEqual(got["rules"]["totals"], {"pass": 4, "fail": 0, "na": 2})
        # today's page lists only the evidence: the lead and the log are not on it
        self.assertEqual(got["rules"]["links"], {"pass": 6, "fail": 0, "na": 0})
        # the page before 12-02 listed everything it found: both rules fail on every row
        before = rq.Shown(listed=lambda v: True, confirmed=lambda v: v.tier in rev.TRUSTED,
                          junk=lambda v: v.shown == rev.LEFT_OUT)
        old = self.run_score(pg, docs, shown=before)["kinds"]["purchase_order"]
        self.assertEqual(old["rules"]["links"]["fail"], 6)
        self.assertEqual(old["rules"]["system_files"]["fail"], 6)
        # the same handles score the same records (a before/after comparison)
        again = self.run_score(pg, docs, sample={"purchase_order": got["handles"]})
        self.assertEqual(again["kinds"]["purchase_order"]["handles"], got["handles"])

    def test_a_partial_sum_of_priced_lines_is_no_check_of_a_missing_header(self):
        """Three lines of which two carry a trusted price: the sum of those two is no figure
        to compare a header with, so the totals rule does not apply; a header no copy states
        is compared with nothing (the lines' sum never stands in for it); a stated header
        equal to its fully priced lines passes."""
        rows = [po(1), po(2, subtotal=None), po(3, subtotal=Decimal("30"))]
        pg = Pg(rows, lines={rows[0]["handle"]: (3, 2, Decimal("30")),
                             rows[1]["handle"]: (2, 2, Decimal("30")),
                             rows[2]["handle"]: (2, 2, Decimal("30"))})
        got = self.run_score(pg)["kinds"]["purchase_order"]
        self.assertEqual(got["rules"]["totals"], {"pass": 1, "fail": 0, "na": 2})

    def test_many_disagreeing_orders_are_one_summary_item_not_one_failure_each(self):
        rows = [po(n, lines_differ=n % 4 != 0) for n in range(1, 41)]
        pg = Pg(rows, lines={r["handle"]: (1, 1, Decimal("9310")) for r in rows})
        res = self.run_score(pg)
        kind = res["kinds"]["purchase_order"]
        self.assertEqual(kind["fails"], [])          # no per-order failure
        self.assertEqual(res["disagreements"]["purchase_order"],
                         {"noun": "PO", "count": 30, "of": 40, "share_pct": 75.0})
        text = rq.line(res)
        self.assertEqual(text.count("state a total and lines that disagree"), 1)
        self.assertIn("30 of 40 POs (75.0%)", text)

    def test_the_summary_says_the_change_since_the_last_run(self):
        import tempfile
        from datetime import datetime, timezone
        from pathlib import Path
        rows = [po(n, lines_differ=n <= 3) for n in range(1, 11)]
        pg = Pg(rows, lines={r["handle"]: (1, 1, Decimal("10")) for r in rows})
        day1, day2 = (datetime(2026, 12, d, 6, tzinfo=timezone.utc) for d in (1, 2))
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            first = self.run_score(pg)
            rq.write_status(state, first, now=day1)
            self.assertIsNone(first["disagreements"]["purchase_order"]["change"])
            self.assertIsNone(first["disagreements"]["purchase_order"]["share_change"])
            for r in rows[3:6]:
                r["lines_differ"] = True
            second = self.run_score(Pg(rows, lines=pg.lines))
            rq.write_status(state, second, now=day2)
            shown = second["disagreements"]["purchase_order"]
            self.assertEqual((shown["change"], shown["share_change"]), (3, 30.0))
            self.assertIn("(+3 since the last run, its share +30.0 points)",
                          rq.read_status(state)["line"])

    def test_a_second_run_on_the_same_day_compares_with_the_day_before_not_itself(self):
        import tempfile
        from datetime import datetime, timezone
        from pathlib import Path
        rows = [po(n, lines_differ=n <= 3) for n in range(1, 11)]
        lines = {r["handle"]: (1, 1, Decimal("10")) for r in rows}
        at = lambda d, h: datetime(2026, 12, d, h, tzinfo=timezone.utc)  # noqa: E731
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            rq.write_status(state, self.run_score(Pg(rows, lines=lines)), now=at(1, 6))
            for r in rows[3:6]:
                r["lines_differ"] = True
            for hour in (6, 9, 12):             # three runs on the one day: each says +3
                res = self.run_score(Pg(rows, lines=lines))
                rq.write_status(state, res, now=at(2, hour))
                self.assertEqual(res["disagreements"]["purchase_order"]["change"], 3, hour)
                self.assertEqual(res["disagreements"]["purchase_order"]["share_change"], 30.0)
            # the next day the change is against that day
            res = self.run_score(Pg(rows, lines=lines))
            rq.write_status(state, res, now=at(3, 6))
            self.assertEqual(res["disagreements"]["purchase_order"]["change"], 0)

    def test_a_view_not_yet_rebuilt_leaves_the_check_running_with_no_disagreement_count(self):
        """A deploy before the rebuild: the column does not exist; the nightly records part
        neither fails nor reads it, and the line says nothing of it."""
        import tempfile
        from pathlib import Path
        rows = [po(n) for n in range(1, 6)]
        pg = Pg(rows, unbuilt=True)
        res = self.run_score(pg)
        shown = res["disagreements"]["purchase_order"]
        self.assertEqual((shown["count"], shown["of"], shown["share_pct"]), (None, None, None))
        self.assertNotIn("disagree", rq.line(res))
        with tempfile.TemporaryDirectory() as tmp:
            rq.write_status(Path(tmp), res)          # no count to subtract: no change either
            self.assertIsNone(res["disagreements"]["purchase_order"]["change"])

    def test_a_record_that_cannot_be_read_fails_and_is_said(self):
        rows = [po(1), po(2)]
        pg = Pg(rows, broken={rows[1]["handle"]})
        got = self.run_score(pg)["kinds"]["purchase_order"]
        self.assertEqual((got["n"], got["pass"]), (2, 1))
        self.assertIn("RuntimeError", json.dumps(got["fails"]))
        self.assertEqual(pg.rolled, 1)

    def test_no_row_lost_or_doubled(self):
        for n in (1, 10, 60):
            rows = [po(i) for i in range(1, n + 1)]
            got = self.run_score(Pg(rows), n=n)["kinds"]["purchase_order"]
            self.assertEqual(sorted(got["handles"]), sorted(r["handle"] for r in rows))
            self.assertEqual(got["pass"], n)


class Reported(unittest.TestCase):
    def test_the_score_is_a_line_of_the_number_check_alarm(self):
        with tempfile.TemporaryDirectory() as d:
            state = Path(d)
            result = {"kinds": {"purchase_order": {"n": 50, "pass": 45, "pct": 90.0}},
                      "all": {"n": 50, "pass": 45, "pct": 90.0}}
            rq.write_status(state, result)
            self.assertEqual(rq.read_status(state)["line"],
                             "records passing 90.0% of 50 (purchase_order 90.0%)")
            (state / "numbers-check").mkdir()
            (state / "numbers-check" / "status.json").write_text(json.dumps({
                "checked_at": "2026-12-02T09:00:00Z", "ok": True, "total": 3, "mismatch": 0,
                "unreadable": 0, "results": [],
                "record_quality": {"line": rq.read_status(state)["line"]}}))
            from datetime import datetime, timezone
            check = ops_alarms_numbers.numbers_check(
                state, datetime(2026, 12, 2, 12, tzinfo=timezone.utc), True)
            self.assertIn("records passing 90.0% of 50", check["detail"])

    def _numbers_check(self, disagreements, **status):
        from datetime import datetime, timezone
        with tempfile.TemporaryDirectory() as d:
            state = Path(d)
            (state / "numbers-check").mkdir()
            (state / "numbers-check" / "status.json").write_text(json.dumps({
                "checked_at": "2026-12-02T09:00:00Z", "ok": True, "total": 3, "mismatch": 0,
                "unreadable": 0, "results": [], **status,
                "record_quality": {"line": "records passing 90.0% of 50",
                                   "disagreements": disagreements}}))
            return ops_alarms_numbers.numbers_check(
                state, datetime(2026, 12, 2, 12, tzinfo=timezone.utc), True)

    def test_a_higher_share_of_disagreeing_orders_is_a_breach_a_count_rising_with_the_table_is_not(self):
        def kinds(count, change, share_change):
            return {"purchase_order": {"noun": "PO", "count": count, "of": 100, "change": change,
                                       "share_change": share_change, "share_pct": float(count)}}
        worse = self._numbers_check(kinds(40, 3, 1.5))
        self.assertEqual((worse["state"], worse["value"]), ("breach", 1))
        # the count rose (an ordinary new order) at a flat share, a fall, a first run, a view
        # not yet rebuilt: information in the line, no alarm
        for change, share in ((1, 0.0), (7, 0.0), (7, -0.2), (-5, -1.0), (None, None)):
            self.assertEqual(self._numbers_check(kinds(40, change, share))["state"], "ok", change)
        self.assertEqual(self._numbers_check(
            {"purchase_order": {"noun": "PO", "count": None, "of": None, "change": None,
                                "share_change": None}})["state"], "ok")
        self.assertEqual(self._numbers_check({})["state"], "ok")
        # a worse share adds to the numbers that differ, it does not hide them
        both = self._numbers_check(kinds(40, 2, 0.4), mismatch=1)
        self.assertEqual((both["state"], both["value"]), ("breach", 2))

    def test_the_share_change_is_computed_from_the_orders_not_the_rounded_share(self):
        import tempfile
        from datetime import datetime, timezone
        from pathlib import Path
        at = lambda d: datetime(2026, 12, d, 6, tzinfo=timezone.utc)  # noqa: E731
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            first = {"disagreements": {"purchase_order": {"noun": "PO", "count": 50, "of": 100,
                                                          "share_pct": 50.0}}}
            rq.write_status(state, first, now=at(1))
            # twice the orders, twice the disagreeing: the count rose by 50, the share did not
            flat = {"disagreements": {"purchase_order": {"noun": "PO", "count": 100, "of": 200,
                                                         "share_pct": 50.0}}}
            rq.write_status(state, flat, now=at(2))
            d = flat["disagreements"]["purchase_order"]
            self.assertEqual((d["change"], d["share_change"]), (50, 0.0))
            self.assertEqual(self._numbers_check(flat["disagreements"])["state"], "ok")
            worse = {"disagreements": {"purchase_order": {"noun": "PO", "count": 101, "of": 200,
                                                          "share_pct": 50.5}}}
            rq.write_status(state, worse, now=at(3))
            self.assertEqual(worse["disagreements"]["purchase_order"]["share_change"], 0.5)
            self.assertEqual(self._numbers_check(worse["disagreements"])["state"], "breach")

    def test_the_watch_alarms_a_fall_and_says_a_failed_run(self):
        from evals.watch import core, nightly
        history = [{"records": {"all": {"n": 450, "pct": 92.0},
                                "purchase_order": {"n": 50, "pct": 90.0}}}] * 3
        tonight = {"records": {"all": {"n": 450, "pct": 70.0},
                               "purchase_order": {"n": 50, "pct": 40.0}}}
        fell = {r["metric"] for r in core.regressions(history, tonight, metrics=nightly.METRICS)
                if not r.get("unmeasured")}
        self.assertIn("records.all.pct", fell)
        self.assertIn("records.purchase_order.pct", fell)
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(rq, "run", side_effect=OSError("standby down")):
            status = nightly.run(Path(d), people_file=None, n=0, holdout_k=0, pool=0,
                                 needs_n=0, recall_m=0, days=1, only={"records"}, conc=1)
        self.assertEqual(status["parts"]["records"]["status"], "failed")
        self.assertIn("standby down", status["parts"]["records"]["reason"])


if __name__ == "__main__":
    unittest.main()
