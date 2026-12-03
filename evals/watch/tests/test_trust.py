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


class SampleFilesTest(unittest.TestCase):
    def test_sample_files_excludes_system_and_unconfirmed_records(self):
        from unittest import mock
        from operating import record_evidence as rev

        sp_rows = [
            ("sp://ts", "resync-po100022.ts", "/Documents/plx-customer-portal/portal/tmp/resync-po100022.ts",
             "application/octet-stream", 100, None, "captured", ["rec:1"], [], []),
            ("sp://opus", "Castor PO4442.0", "/Bruker/OPUS_8.2.28/DATA/MEAS/Castor PO4442.0",
             "application/octet-stream", 100, None, "captured", ["rec:1"], [], []),
            ("sp://lead", "Alex Morgan Receipt.pdf", "/Personal/_Archive/Alex Morgan Receipt.pdf",
             "application/pdf", 100, None, "captured", ["rec:2"], [], []),
            ("sp://shot", "Jordan_Email.png", "/Quote Examples/VendorA/Jordan_Email.png",
             "image/png", 100, None, "captured", ["rec:2"], [], []),
            ("sp://good", "OR1000142532 Packing Slip.pdf", "/CM Brands/OR1000142532 Packing Slip.pdf",
             "application/pdf", 200, None, "captured", ["rec:3"], [], []),
        ]
        att_rows = [
            ("gm://att1#attachment=1", "Order #OR1000114011.PDF", "pdf", "application/pdf", 500,
             "m1", ["rec:4"], [], []),
        ]

        def fake_draw(_pg, table, *_a, **_kw):
            return sp_rows if "sharepoint" in table else att_rows

        def fake_assess(_pg, root, docs):
            h = docs[0]["citation"]
            if h in ("sp://good", "gm://att1#attachment=1"):
                return {h: rev.Verdict(rev.EVIDENCE, "ok")}
            return {h: rev.Verdict(rev.POSSIBLE, "unconfirmed")}

        with mock.patch.object(trust, "draw", side_effect=fake_draw), \
             mock.patch.object(trust, "labels", side_effect=lambda _pg, hs: [f"Rec {h}" for h in hs]), \
             mock.patch.object(rev, "root_of_row", side_effect=lambda _pg, rh: f"root:{rh}"), \
             mock.patch.object(rev, "assess", side_effect=fake_assess):
            items = trust.sample_files(object(), 2, "2026-12-02")
        self.assertEqual([it["handle"] for it in items], ["sp://good", "gm://att1#attachment=1"])


class SampleCalendarTest(unittest.TestCase):
    def test_sample_calendar_excludes_solo_noise_but_keeps_real_meetings_and_rule_fails(self):
        from unittest import mock

        start = dt.datetime(2026, 12, 10, 14, 0, tzinfo=dt.timezone.utc)
        end = dt.datetime(2026, 12, 10, 14, 30, tzinfo=dt.timezone.utc)
        rows = [
            ("cal://focus", "Focus time", "ship@petrasoap.com", [], None, start, end, False, False, "mb1", [], [], []),
            ("cal://catch", "Catch up on messages", "ship@petrasoap.com", ["ship@petrasoap.com"], None, start, end, False, False, "mb1", [], [], []),
            ("cal://talk", "Talk to Jesse", "ali@petrasoap.com", ["ali@petrasoap.com"], None, start, end, False, False, "mb2", [], [], []),
            ("cal://good", "Trafilea and Petra", "a@trafilea.com", ["a@trafilea.com", "maria@petrasoap.com"],
             "<p>Room 2</p>", start, end, False, False, "mb3", [], [], []),
            ("cal://badtime", "Ops Sync", "vince@petrasoap.com", ["ross@petrasoap.com"], None,
             end, start, False, True, "mb4", [], [], []),
        ]

        class _Cur:
            def fetchall(self):
                return rows

        class _Pg:
            def execute(self, sql, params=None):
                return _Cur()

        with mock.patch.object(trust, "labels", side_effect=lambda _pg, hs: list(hs)):
            items = trust.sample_calendar(_Pg(), 5, "2026-12-02", now=dt.datetime(2026, 12, 2, tzinfo=dt.timezone.utc))
        self.assertEqual([it["key"] for it in items], ["cal://good", "cal://badtime"])
        self.assertIsNone(items[0]["fail"])
        self.assertIn("location: Room 2", items[0]["shown"])
        self.assertNotIn("<p>", items[0]["shown"])
        self.assertEqual(items[1]["fail"]["reason"], "time_wrong")


class SampleEmailsLinksAndRecordsTest(unittest.TestCase):
    def test_sample_emails_filters_unconfirmed_and_enriches_party_and_alias_context(self):
        from unittest import mock
        from operating import record_evidence as rev

        sent = dt.datetime(2026, 5, 26, 13, 55, tzinfo=dt.timezone.utc)
        rows = [
            ("gm://unconfirmed", "Re: random", "alex@acme-mfg.example", ["sam@acme-mfg.example"], [],
             "t0", "mb1", sent, sent, "Short note", [], ["bc://vendors/v1"], ["api://po/unconf"], 0),
            ("gm://confirmed", "RE: R-1531 Verification and documents", "alex@acme-mfg.example",
             ["sam@acme-mfg.example"], [], "t1", "mb1", sent, sent,
             "I fixed R-1531 and will request the SDS.", [], ["bc://vendors/v1"], ["api://po/100083"], 0),
        ]

        class _Cur:
            def __init__(self, r):
                self._r = r
            def fetchall(self):
                return self._r

        class _Pg:
            def execute(self, sql, params=None):
                if "FROM biz.records" in sql and "type, coalesce" in sql:
                    return _Cur([("api://po/100083", "PurchaseOrder", "PO100083")])
                if "FROM biz.records" in sql:
                    return _Cur([("bc://vendors/v1", "Northfield Ingredients")])
                if "FROM biz.purchase_orders" in sql:
                    return _Cur([("api://po/100083", "PO100083", "PO5148", "Northfield Ingredients")])
                if "FROM biz.purchase_order_lines" in sql:
                    return _Cur([("api://po/100083", "R-1531")])
                return _Cur([])

        def fake_assess(_pg, root, docs):
            h = docs[0]["citation"]
            if h == "gm://confirmed":
                return {h: rev.Verdict(rev.EVIDENCE, "cites this record's number and is from or to its counterparty")}
            return {h: rev.Verdict(rev.POSSIBLE, "unconfirmed")}

        with mock.patch.object(trust, "draw", return_value=rows), \
             mock.patch.object(rev, "root_of_row", side_effect=lambda _pg, rh: f"root:{rh}"), \
             mock.patch.object(rev, "assess", side_effect=fake_assess):
            items = trust.sample_emails(_Pg(), 5, "2026-12-03")
        self.assertEqual([it["key"] for it in items], ["gm://confirmed"])
        shown = items[0]["shown"]
        self.assertIn("Northfield Ingredients", shown)
        self.assertIn("also PO5148", shown)
        self.assertIn("items R-1531", shown)
        self.assertIn("evidence basis:", shown)

    def test_sample_links_skips_contradictory_lead_customer_po_links(self):
        from unittest import mock

        drawn = [
            ("PurchaseOrder:a:1", {"other_id": "CustomerPoDocument:b:1", "link_type": "CustomerPoDocument.for_purchase_order", "dir": "in", "tier": "lead"}, "link:bad"),
            ("PurchaseOrder:a:2", {"other_id": "PurchaseOrderLine:b:2", "link_type": "PurchaseOrderLine.line_of", "dir": "in", "tier": "verified"}, "link:ok"),
        ]
        recs = {
            "PurchaseOrder:a:1": ("PurchaseOrder", "PO236", {"po_number": "PO236", "fm_po_number": "PO236"}),
            "CustomerPoDocument:b:1": ("CustomerPoDocument", "PO30009804", {"tier": "lead"}),
            "PurchaseOrder:a:2": ("PurchaseOrder", "PO5508", {"po_number": "PO5508"}),
            "PurchaseOrderLine:b:2": ("PurchaseOrderLine", "Line 1", {"description": "PO5508 material"}),
        }

        class _Cur:
            def __init__(self, row):
                self._row = row
            def fetchone(self):
                return self._row

        class _Pg:
            def execute(self, sql, params=None):
                return _Cur(recs.get(params[0]))

        with mock.patch.object(trust, "draw", return_value=drawn):
            items = trust.sample_links(_Pg(), 5, "2026-12-03")
        self.assertEqual([it["key"] for it in items], ["link:ok"])

    def test_check_records_uses_fallback_label_for_sales_order_missing_order_number(self):
        class _Cur:
            def __init__(self, rows):
                self._rows = rows
            def fetchall(self):
                return self._rows

        class _Pg:
            def execute(self, sql, params=None):
                rtype = params[0]
                if rtype == "SalesOrder":
                    return _Cur([
                        ('SalesOrder:portal.fm_order_entry:{"id":109}', None, "2025-03-28",
                         {"fm_id": "109", "customer_po": "MARCH 2025", "fm_status": "Closed"}, "api://so/109"),
                    ])
                return _Cur([])

        res = trust.check_records(_Pg(), "2026-12-03", per_type=5, today=TODAY)
        self.assertEqual(res["failures"], [])
        self.assertEqual(res["by_record_type"]["SalesOrder"], {"n": 1, "ok": 1, "pct": 100.0})


if __name__ == "__main__":
    unittest.main()
