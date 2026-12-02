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
           "status": "open", "total": Decimal("10"), "total_basis": "header",
           "source_systems": "filemaker,portal"}
    row.update(over)
    return row


class Pg:
    """The purchase_orders view and what each row's page shows (its lines, documents and
    their verdicts, given per handle)."""

    def __init__(self, rows, *, shared=(), lines=None, docs=None, broken=()):
        self.rows, self.shared, self.lines = rows, set(shared), lines or {}
        self.docs, self.broken = docs or {}, set(broken)
        self.rolled = 0

    def execute(self, sql, params=None):
        p = params or {}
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
                po(4, total=Decimal("0"), total_basis="header"),            # 0, lines priced
                po(5, order_date=None),                                     # no date
                po(6, total=None, total_basis="lines")]                     # computed, said
        docs = {r["handle"]: {"gm://a": ev, "sp://log": log, "sp://png": lead}
                for r in rows}
        pg = Pg(rows, shared={"PO100439"},
                lines={rows[3]["handle"]: (2, 2, Decimal("30")),
                       rows[5]["handle"]: (1, 1, Decimal("12"))},
                docs={r["handle"]: list(docs[r["handle"]]) for r in rows})
        got = self.run_score(pg, docs)["kinds"]["purchase_order"]
        failed = {f["handle"]: set(f["failed"]) for f in got["fails"]}
        self.assertEqual(failed, {rows[1]["handle"]: {"identity"},
                                  rows[2]["handle"]: {"counterparty"},
                                  rows[3]["handle"]: {"totals"},
                                  rows[4]["handle"]: {"dates"}})
        self.assertEqual((got["n"], got["pass"], got["pct"]), (6, 2, 33.3))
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
