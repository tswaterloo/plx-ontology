"""Wave 19B — Ask Pipeline Strip-Down & End-to-End Speed Optimizer tests.

Covers all Wave 19B features and Neon review regression guards:
1. Deterministic derived-arithmetic & code-in-reads verification (``ask_inspect.resolve_derived``,
   ``ask_inspect.filter_untraced``): profile-stat isolation (no CAD+USD via min/max, no
   1-row self-sum via profile.sum), signed arithmetic (credit memos), strict rounding (no
   1-cent typos or sign flips), adjacent-currency matching, strict percentage denominators
   (zero hallucinated % on 30-row tables), package-tool sibling currency awareness, strict
   free-text boundaries (no hyphenated-code negatives), multi-currency bare-$ guard, and
   hard < 15 ms latency cap on 250x15 worst-case tables.
2. Actionable cover-flag filtering (``ask_cover.actionable_flags``): incomplete/next_offset
   precedence, factual-why guard on wording/phrasing, unmentioned narrowing-filter guard.
3. Strict ``only_measures`` skip-cover vs ``measures_grounded`` background deferral (never
   stamping ``checked`` on unverified helper SQL) + non-empty ``single_package_only`` check.
4. Bounded repair timeouts in ``ask_round`` with read-only fallback checks on timeout (never
   skipping checks or leaving a stale ``checked`` verdict) and bounded ``STANDALONE_RETRY``.
5. Per-spec cancellation in ``ask_check_parallel.CheckPreparation`` preventing orphaned cold
   CLI fallbacks on ``prepare_after_rewrite`` / mismatch / ``close``.
6. System prompt budget (``<= 35,800`` chars).
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from operator_api import (
    ask_check,
    ask_check_parallel as acp,
    ask_cover as ac,
    ask_inspect,
    ask_refs,
    ask_round,
    simple_ask as sa,
)
from operator_api.tests.test_ask_inspect import NOV, NOV_ROWS, Reader, _event as _measure_event


@dataclass
class _Run:
    final_text: str
    events: list = field(default_factory=list)
    usage: dict = field(default_factory=dict)


def _sql_event(cols, rows, *, rid="sql://" + "1" * 20, profile_rows=None,
               limit_hit=False, truncated=False, sql="SELECT 1", profile_cols=None,
               page=None):
    args = {"sql": sql}
    if page is not None:
        args["page"] = page
    return {
        "type": "tool_call",
        "name": "plx.sql",
        "arguments": args,
        "result": json.dumps({
            "result": rid,
            "columns": list(cols),
            "rows": [{"cite": f"{rid}#row={i}", "cells": r} for i, r in enumerate(rows)],
            "row_count": len(rows),
            "truncated": truncated,
            "profile": {
                "rows": profile_rows if profile_rows is not None else len(rows),
                "limit_hit": limit_hit,
                "columns": profile_cols or [],
            },
        }),
    }


class DerivedArithmeticAndCodeTracingTests(unittest.TestCase):
    def test_sum_of_two_verified_same_currency_rows_and_bounded_code_prefix(self):
        """Reproduces ask-eval-973: 35,312.96 = 17,897.06 + 17,415.90 (USD) and
        PO-00213 inside 'PO-00213-PLX-BM-B' must both resolve as TRACED."""
        sup_inv = _sql_event(
            ["supplier", "document_number", "original_amount", "original_amount_currency"],
            [
                ["Robertet", "5107351", "17897.06", "USD"],
                ["Robertet", "5111275", "17415.90", "USD"],
                ["Robertet", "5111618", "22672.05", "USD"],
            ],
            rid="sql://" + "a" * 20,
        )
        sales_inv = _sql_event(
            ["invoice_number", "customer_po", "total", "total_currency"],
            [["IN1000177703", "PO-00213-PLX-BM-B", "12621.54", "CAD"]],
            rid="sql://" + "b" * 20,
        )
        answer = (
            "Sidia's earlier PO is PO-00213. Petra paid Robertet USD 17,897.06 and "
            "USD 17,415.90, which makes USD 35,312.96 in total."
        )
        raw = ask_refs.render(answer, [sup_inv, sales_inv])
        self.assertIn("PO-00213", raw.untraced)
        self.assertIn("35,312.96", raw.untraced)

        filtered = ask_inspect.filter_untraced(raw, [sup_inv, sales_inv])
        self.assertEqual(filtered.untraced, [])
        self.assertTrue(any("35,312.96" in w for w in filtered.working))
        self.assertTrue(any("PO-00213" in w for w in filtered.working))

    def test_difference_of_two_verified_figures_eliminates_po5482_rewrite(self):
        """Reproduces PO5482: 1,712 = 1,780 (profile.rows) - 68 (rows shown) must be TRACED
        so repair_for returns None instead of triggering a 51.7 s full rewrite."""
        att_ev = _sql_event(
            ["name", "mailbox"],
            [[f"f{i}.pdf", "mb1"] for i in range(68)],
            rid="sql://" + "c" * 20,
            profile_rows=1780,
        )
        answer = "Only 68 of 1,780 attachments were listed; the remaining 1,712 were not opened."
        got = ask_inspect.filter_untraced(ask_refs.render(answer, [att_ev]), [att_ev])
        self.assertEqual(got.untraced, [])
        self.assertIsNone(sa.repair_for([])(_Run(answer, events=[att_ev])))

    def test_sum_of_four_rows_percentage_of_total_same_row_ratio_and_unicode_dash(self):
        ev = _sql_event(
            ["item_code", "amount", "amount_currency", "qty"],
            [
                ["R-1271", "100.10", "USD", "20"],
                ["R-1272", "200.20", "USD", "30"],
                ["R-1273", "300.30", "USD", "50"],
                ["R-1274", "400.40", "USD", "100"],
            ],
            rid="sql://" + "d" * 20,
        )
        mail = {
            "type": "tool_call",
            "name": "plx.open",
            "arguments": {"citation": "graph-mail://m/1"},
            "result": json.dumps({"text": "Stork invoiced $650.00 and $675.00 for Concord."}),
        }
        # 1,001.00 = sum of 4 USD rows; 25.0% = 50 / 200 (col_sum); 5.01 = 100.10 / 20 (same row)
        # 1,325 = 650 + 675 (single-currency session); R\u20111271 = R-1271
        answer = (
            "Item R\u20111271 (of 4 items) totals USD 1,001.00 (qty share 25.0% of 200, "
            "unit price 5.01 USD). Stork cost $1,325 total."
        )
        got = ask_inspect.filter_untraced(ask_refs.render(answer, [ev, mail]), [ev, mail])
        self.assertEqual(got.untraced, [])

    def test_real_result_profile_cad_usd_and_one_row_self_sum_stay_untraced(self):
        """Neon Finding 1: real profile min/max/sum MUST NOT cause CAD+USD sum or 1-row
        100 -> 200 self-sum false traces."""
        cad_usd_ev = _sql_event(
            ["currency", "total"],
            [["CAD", "821661.03"], ["USD", "490964.95"]],
            rid="sql://" + "e" * 20,
            profile_cols=[{
                "column": "total",
                "min": "490964.95",
                "max": "821661.03",
                "sum": [
                    {"currency": "CAD", "sum": "821661.03"},
                    {"currency": "USD", "sum": "490964.95"},
                ],
                "distinct": 2,
                "nulls": 0,
            }],
        )
        one_row_ev = _sql_event(
            ["total"],
            [["100.00"]],
            rid="sql://" + "2" * 20,
            profile_cols=[{
                "column": "total",
                "min": "100.00",
                "max": "100.00",
                "sum": "100.00",
                "distinct": 1,
                "nulls": 0,
            }],
        )
        rem, res = ask_inspect.resolve_derived(
            ["1,312,625.98", "200.00"],
            [cad_usd_ev, one_row_ev],
            answer_text="Total 1,312,625.98 and 200.00.",
        )
        self.assertEqual(res, [])
        self.assertEqual(rem, ["1,312,625.98", "200.00"])

    def test_package_sibling_currency_and_free_text_boundaries_and_multi_ccy_guard(self):
        """Neon Finding 1: package dicts keep sibling CAD/USD apart, hyphenated codes never
        inject negative numbers, and multi-currency sessions never sum bare '$' free text."""
        pkg = {
            "type": "tool_call",
            "name": "plx.purchase_order_package",
            "arguments": {"po": "PO-10001"},
            "result": json.dumps({
                "po_count": 1,
                "purchase_orders": [{"po_number": "PO-10001"}],
                "supplier_invoices": [
                    {"original_amount": 500.00, "original_amount_currency": "CAD"},
                    {"original_amount": 400.00, "original_amount_currency": "USD"},
                ],
            }),
        }
        mail = {
            "type": "tool_call",
            "name": "plx.open",
            "arguments": {"citation": "graph-mail://m/2"},
            "result": json.dumps({
                "text": "See PO-10001 and ITEM-1234. Bare quotes: $100 and $200."
            }),
        }
        # 900.00 = CAD 500 + USD 400 (FORBIDDEN); 300 = $100+$200 in multi-ccy session (FORBIDDEN);
        # -1234 from ITEM-1234 (FORBIDDEN)
        rem, res = ask_inspect.resolve_derived(
            ["900.00", "300", "-1234", "1234"],
            [pkg, mail],
            answer_text="Total 900.00, 300, -1234, 1234.",
        )
        self.assertEqual(res, [])
        self.assertEqual(rem, ["900.00", "300", "-1234", "1234"])

    def test_credit_memo_signed_arithmetic_no_1cent_typos_no_sign_flips_and_ccy_label(self):
        """Neon Finding 2: mixed-sign [+1000, -250] traces net 750.00 and NEVER 1,250.00;
        1-cent typo 100.00->100.01 and sign flip -417.00->+417.00 stay untraced; >2-dec
        rounding 1234.5678->1,234.57 traces; CAD-labeled token never matches USD pool."""
        ev = _sql_event(
            ["amount", "amount_currency"],
            [
                ["1000.00", "USD"],
                ["-250.00", "USD"],
                ["100.00", "USD"],
                ["-417.00", "USD"],
                ["1234.5678", "USD"],
                ["10.00", "CAD"],
            ],
            rid="sql://" + "9" * 20,
        )
        # Signed net 1000 + (-250) = 750.00 and true 4-dec rounding 1234.5678 -> 1,234.57 trace
        rem_ok, res_ok = ask_inspect.resolve_derived(
            ["750.00", "1,234.57"],
            [ev],
            answer_text="Net USD 750.00 and rounded USD 1,234.57.",
        )
        self.assertEqual(rem_ok, [])
        self.assertEqual(set(res_ok), {"750.00", "1,234.57"})

        # Mixed-sign abs sum 1,250.00, 1-cent typo 100.01, sign flip +417.00, and wrong-ccy CAD 750.00
        rem_bad, res_bad = ask_inspect.resolve_derived(
            ["1,250.00", "100.01", "417.00", "750.00"],
            [ev],
            answer_text="Bad USD 1,250.00, typo USD 100.01, flipped USD 417.00, wrong CAD 750.00.",
        )
        self.assertEqual(res_bad, [])
        self.assertEqual(rem_bad, ["1,250.00", "100.01", "417.00", "750.00"])

    def test_30_row_table_blocks_hallucinated_percentages_but_traces_real_share_of_total(self):
        """Neon Finding 2: 30-row table must trace 0/6 hallucinated percentages (both decimal
        and integer-% that could match raw qty sums/diffs) while tracing a genuine share."""
        rows = [[f"C{i}", str(100 + i * 37)] for i in range(30)]
        ev = _sql_event(["customer", "amount"], rows, rid="sql://" + "8" * 20)
        col_sum = sum(100 + i * 37 for i in range(30))  # 19,095
        real_pct = f"{100.0 * (100 + 29 * 37) / col_sum:.1f}"  # 1173 / 19095 = 6.1%
        hallucinated = ["14.7", "33.3", "41.2", "58.9", "72.4", "86.1"]
        ans = " ".join(f"{p}%" for p in [*hallucinated, real_pct])
        rem, res = ask_inspect.resolve_derived([*hallucinated, real_pct], [ev], answer_text=ans)
        self.assertEqual(res, [real_pct])
        self.assertEqual(rem, hallucinated)

        # Integer-% tokens must NEVER match raw qty sums/diffs (e.g. 5+8=13, 32-5=27)
        qty_rows = [[f"I{i}", str(5 + i * 3)] for i in range(30)]
        qty_ev = _sql_event(["item", "qty"], qty_rows, rid="sql://" + "b" * 20)
        int_halluc = ["13", "27", "41", "63", "79", "88"]
        qty_ans = " ".join(f"{p}%" for p in int_halluc)
        rem2, res2 = ask_inspect.resolve_derived(int_halluc, [qty_ev], answer_text=qty_ans)
        self.assertEqual(res2, [])
        self.assertEqual(rem2, int_halluc)

    def test_worst_case_250x15_table_stays_under_15ms_and_streamed_memoizes(self):
        """Neon Finding 3: 250x15 numeric table with 10 untraced tokens must finish < 15 ms
        (was 897 ms), and Streamed._held_back memoizes repeated flush ticks."""
        cols = [f"m{c}" for c in range(15)]
        rows = [[f"{(r + 1) * (c + 1) * 1.13:.2f}" for c in range(15)] for r in range(250)]
        ev = _sql_event(cols, rows, rid="sql://" + "6" * 20)
        untraced = [f"{900000 + i * 137:.2f}" for i in range(10)]
        t0 = time.perf_counter()
        rem, _res = ask_inspect.resolve_derived(untraced, [ev], answer_text=" ".join(untraced))
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(len(rem), 10)
        self.assertLess(elapsed_ms, 15.0, f"expected < 15 ms, got {elapsed_ms:.2f} ms")

        # Streamed._held_back memoizes resolve_derived across repeated flushes with unchanged untraced
        small_ev = _sql_event(["total"], [["100.00"], ["200.00"]], rid="sql://" + "5" * 20)
        stream = sa.Streamed(lambda k, d: None, [])
        with mock.patch.object(ask_inspect, "resolve_derived", wraps=ask_inspect.resolve_derived) as spy:
            r1 = stream._held_back("Total is 300.00.", [small_ev])
            r2 = stream._held_back("Total is 300.00 and still going.", [small_ev])
            self.assertIsNotNone(r1)
            self.assertIsNotNone(r2)
            self.assertEqual(spy.call_count, 1)

    def test_saved_eval_973_and_po5482_traces_zero_false_untraced(self):
        """Replay a saved ask-eval-973 trace when PLX_ASK_EVAL_REPLAY_973 is set."""
        raw_path = os.environ.get("PLX_ASK_EVAL_REPLAY_973", "").strip()
        p973 = Path(raw_path) if raw_path else None
        if p973 is not None and p973.is_file():
            detail = json.loads(json.loads(p973.read_text(encoding="utf-8"))["detail"])
            events = []
            for idx, t in enumerate(detail.get("cited") or []):
                about = t.get("about") or ""
                cols = t.get("columns") or []
                rows = t.get("rows") or []
                if "mail, Teams" in about:
                    events.append({
                        "type": "tool_call", "name": "plx.search", "arguments": {"query": "q"},
                        "result": {"documents": [dict(zip(cols, r)) for r in rows]},
                    })
                else:
                    rid = t.get("result") or f"sql://{idx:020x}"
                    events.append({
                        "type": "tool_call", "name": "plx.sql", "arguments": {"sql": "SELECT 1"},
                        "result": {
                            "result": rid, "columns": cols, "row_count": len(rows),
                            "profile": {"rows": len(rows), "limit_hit": False, "columns": []},
                            "rows": [{"cite": f"{rid}#row={i}", "cells": r} for i, r in enumerate(rows)],
                        },
                    })
            rem, res = ask_inspect.resolve_derived(
                detail["untraced"], events, [detail["question"]],
                answer_text=detail["direct_answer"],
            )
            self.assertEqual(rem, [], f"expected 0 false untraced on 973, got {rem}")
            self.assertEqual(set(res), {"PO-00213", "35,312.96"})
        else:
            # Self-contained regression check matching the same derived sum + code pattern.
            ev = _sql_event(
                ["po_number", "amount", "currency"],
                [["PO-00213", "15000.00", "USD"], ["PO-00213", "20312.96", "USD"]],
                rid="sql://eval973fixture",
            )
            rem, res = ask_inspect.resolve_derived(
                ["PO-00213", "35,312.96"], [ev], ["Summarize PO-00213"],
                answer_text="PO-00213 totals $35,312.96 USD.",
            )
            self.assertEqual(rem, [])
            self.assertEqual(set(res), {"PO-00213", "35,312.96"})


class ActionableCoverFlagsAndMeasureFastPathTests(unittest.TestCase):
    def test_actionable_flags_guards_incomplete_factual_why_and_narrowing_filters(self):
        """Neon Finding 4: incomplete/next_offset keeps ALL flags even with nitpick wording;
        wording+factual defect is KEPT; Kind A hedged claim omitting a date filter is KEPT."""
        clean_search = {
            "type": "tool_call",
            "name": "plx.search",
            "arguments": {"query": "Petra"},
            "result": json.dumps({
                "documents": [{"title": "a"}],
                "completeness": {"complete": True, "truncated": False},
            }),
        }
        dated_search = {
            "type": "tool_call",
            "name": "plx.search",
            "arguments": {"query": "Petra", "since": "2026-11-01"},
            "result": json.dumps({
                "documents": [{"title": "a"}],
                "completeness": {"complete": True, "truncated": False},
            }),
        }
        paged_work = {
            "type": "tool_call",
            "name": "plx.my_open_work",
            "arguments": {},
            "result": json.dumps({"matters": [{}], "next_offset": 40}),
        }
        # 1. Pure style nitpick on clean search -> DROPPED
        pure_nit = {"kind": "C", "sentence": "Revenue is 100.", "why": "stylistic preference", "would_settle": ""}
        self.assertEqual(ac.actionable_flags([pure_nit], [clean_search]), [])
        # 2. Same style nitpick when next_offset is present (incomplete!) -> KEPT
        self.assertEqual(len(ac.actionable_flags([pure_nit], [paged_work])), 1)
        # 3. "wording" combined with factual exclusion -> KEPT
        factual_wording = {
            "kind": "C",
            "sentence": "We have 7 open orders.",
            "why": "imprecise phrasing: leaves out cancelled orders from the filter",
            "would_settle": "recount",
        }
        self.assertEqual(len(ac.actionable_flags([factual_wording], [clean_search])), 1)
        # 4. Hedged Kind A on unfiltered search -> DROPPED
        hedged = {
            "kind": "A",
            "sentence": "No mail, Teams message or file I could find mentions that tier.",
            "why": "search was keyword-based",
            "would_settle": "",
        }
        self.assertEqual(ac.actionable_flags([hedged], [clean_search]), [])
        # 5. Same hedged Kind A omitting date bound from dated_search -> KEPT
        self.assertEqual(len(ac.actionable_flags([hedged], [dated_search])), 1)
        # 6. Hedged Kind A that DOES state the date bound -> DROPPED
        hedged_dated = {
            "kind": "A",
            "sentence": "No mail I could find since Nov 1 mentions that tier.",
            "why": "search was keyword-based",
            "would_settle": "",
        }
        self.assertEqual(ac.actionable_flags([hedged_dated], [dated_search]), [])

    def test_measures_grounded_defers_to_background_never_stamping_checked_on_helper_sql(self):
        """Neon Finding 5: measure + clean helper SQL defers to background cover (Verdict
        'not_checked', 0 sync wait) rather than falsely stamping 'checked'; only_measures
        keeps the strict skip-cover 'checked' path; paginated limit_hit disables fast path."""
        measure_ev = _measure_event(NOV, *NOV_ROWS)
        extra_sql = _sql_event(
            ["currency", "pilot_invoices"],
            [["CAD", "0"], ["USD", "0"]],
            rid="sql://" + "3" * 20,
            sql="SELECT currency, count(*) FROM sales_invoices GROUP BY 1",
        )
        self.assertTrue(ask_inspect.measures_grounded([measure_ev, extra_sql]))
        # Paginated limit_hit must disable measures_grounded
        paged_limit = _sql_event(["x"], [["1"]], limit_hit=True, page="sql://" + "3" * 20)
        self.assertFalse(ask_inspect.measures_grounded([measure_ev, paged_limit]))

        bg_calls = []
        asker = SimpleNamespace(_cover_call=lambda p: bg_calls.append(p) or '{"flags": []}')
        reader = Reader([
            ["CAD", "821661.03", "821661.03", "1202", "278", "0", "0", "1"],
            ["USD", "490964.95", "490964.95", "121", "48", "0", "0", "1"],
        ])
        host = SimpleNamespace(call=lambda _tool, args: reader(args["sql"]))
        checking = sa.Checking(asker, "What were our sales last month?", lambda k, d: None)
        ran = _Run(
            "In November 2026 we invoiced 821,661.03 CAD and 490,964.95 USD. "
            "No November invoices were Business Central pilot invoices.",
            events=[measure_ev, extra_sql],
            usage={"subtype": "success"},
        )
        with mock.patch.dict("os.environ", {ask_check.ENABLE_ENV: "cover", ac.MODE_ENV: "smart"}):
            repair = checking.hook(ran, host)
        self.assertIsNone(repair)
        self.assertEqual(checking.inspection.status, "agrees")
        # Deferred to background: never falsely stamped "checked" before cover ran!
        self.assertEqual(checking.verdict.status, "not_checked")
        self.assertIsNotNone(checking.shadow)
        checking.shadow.join(timeout=2.0)
        self.assertEqual(len(bg_calls), 1)

        # Pure only_measures still skips cover with Verdict("checked")
        checking_pure = sa.Checking(asker, "Sales?", lambda k, d: None)
        ran_pure = _Run("In November 2026 we invoiced 821,661.03 CAD and 490,964.95 USD.",
                        events=[measure_ev], usage={"subtype": "success"})
        with mock.patch.dict("os.environ", {ask_check.ENABLE_ENV: "cover", ac.MODE_ENV: "smart"}):
            repair_pure = checking_pure.hook(ran_pure, host)
        self.assertIsNone(repair_pure)
        self.assertEqual(checking_pure.verdict.status, "checked")
        self.assertEqual(len(bg_calls), 1)


class SingleStepLegsBypassAndTimeoutSafetyTests(unittest.TestCase):
    def test_single_package_only_rejects_empty_results(self):
        empty_pkg = {
            "type": "tool_call",
            "name": "plx.purchase_order_package",
            "arguments": {"po": "PO9999"},
            "result": json.dumps({"po_count": 0, "purchase_orders": []}),
        }
        good_pkg = {
            "type": "tool_call",
            "name": "plx.purchase_order_package",
            "arguments": {"po": "PO5482"},
            "result": json.dumps({"po_count": 1, "purchase_orders": [{"po_number": "PO5482"}]}),
        }
        self.assertFalse(ask_inspect.single_package_only([empty_pkg]))
        self.assertTrue(ask_inspect.single_package_only([good_pkg]))
        # Empty package still enforces NO_LEGS; non-empty single package bypasses it
        self.assertIsInstance(
            sa.repair_for([], legs=True)(_Run("No PO found.", events=[empty_pkg])),
            ask_round.Rewrite,
        )
        self.assertIsNone(
            sa.repair_for([], legs=True)(_Run("PO5482 is closed.", events=[good_pkg]))
        )

    def test_rewrite_and_patch_timeouts_still_run_readonly_checks_and_never_leave_stale_verdict(self):
        """Neon Finding 6: when _rewrite or _patched times out and closes the session,
        ask_round.after still runs read-only check(..., send=False) / fresh=True so checks
        are never skipped and beside verdicts are never left stale."""
        closed = threading.Event()

        class HungClosingSession:
            alive = True

            def __init__(self):
                def _close():
                    self.alive = False
                    closed.set()
                self.state = {"process": SimpleNamespace(close=_close)}

            def turn(self, prompt, on_line, cancel):
                closed.wait(timeout=2.0)
                if cancel is not None and cancel.is_set():
                    raise RuntimeError("timed out")
                return _Run("late")

            def close(self):
                self.alive = False

        # 1. Hung Rewrite kills session -> read-only check(send=False) STILL runs!
        check_calls = []

        def fake_check(ran, host, send=True, known=(), fresh=False):
            check_calls.append({"send": send, "known": known, "fresh": fresh})
            return None

        with mock.patch.dict("os.environ", {ask_round.REWRITE_REPAIR_SECONDS_ENV: "0.05"}):
            ran = ask_round.after(
                _Run("Original answer.", usage={"subtype": "success"}),
                HungClosingSession(),
                redo=lambda r: ask_round.Rewrite("redo", ask_round.replaced, ["parts"]),
                check=fake_check,
            )
        self.assertTrue(ran.usage.get("figure_repair_timeout"))
        self.assertEqual(check_calls, [{"send": False, "known": (), "fresh": False}])

        # 2. Hung Patching kills session leaving figure '350' -> fresh read-only check runs!
        closed.clear()
        check_calls.clear()
        sql_ev = _sql_event(["total"], [["100.0"], ["200.0"]], rid="sql://" + "4" * 20)
        with mock.patch.dict("os.environ", {ask_round.PATCH_REPAIR_SECONDS_ENV: "0.05"}):
            ran2 = ask_round.after(
                _Run("Revenue is 350 CAD.", events=[sql_ev], usage={"subtype": "success"}),
                HungClosingSession(),
                redo=sa.repair_for([]),
                check=fake_check,
            )
        self.assertTrue(ran2.usage.get("patch_timeout"))
        self.assertEqual(len(check_calls), 2)
        self.assertEqual(check_calls[1], {"send": False, "known": (), "fresh": True})


class SpeculativeCancelAndNoOrphanFallbackTests(unittest.TestCase):
    def test_prepare_after_rewrite_cancels_speculative_without_spawning_cold_fallback(self):
        """Neon Finding 7: prepare_after_rewrite() sets spec.cancel_ev BEFORE closing the
        standby process, so WarmCoverProcess.call returns None and NEVER invokes call_for."""
        sleeper_argv = [
            sys.executable, "-c",
            "import sys, time; sys.stdin.readline(); time.sleep(30)",
        ]
        warm = acp.WarmCoverProcess(argv_override=sleeper_argv, seconds=10.0)
        self.assertTrue(warm.start())

        fallback_calls = []
        ev = _sql_event(["n"], [["1"]], limit_hit=True)
        prep = acp.CheckPreparation(SimpleNamespace(), "q?", has_redo=False)
        prep._warm = warm
        prep._warm_started = True
        try:
            with mock.patch.dict("os.environ", {ask_check.ENABLE_ENV: "cover", ac.MODE_ENV: "always"}), \
                    mock.patch.object(ac, "call_for",
                                      side_effect=lambda _a: (lambda p: fallback_calls.append(p) or '{"flags": []}')):
                prep.observe_events([ev])
                prep.observe_line({"type": "assistant", "message": {"content": [
                    {"type": "text", "text": "Only 1 exists."}
                ]}})
                spec = prep._spec
                self.assertIsNotNone(spec)
                time.sleep(0.08)  # let speculative thread enter WarmCoverProcess.call
                prep.prepare_after_rewrite()
                spec.future.result(timeout=2.0)
        finally:
            prep.close()

        self.assertEqual(fallback_calls, [], "cancelled speculative cover must never spawn cold fallback")

    def test_system_prompt_stays_within_budget_and_item_words_preserve_working(self):
        prompt = sa.system_prompt()
        self.assertLessEqual(len(prompt), 35_800)
        self.assertLessEqual(len(prompt), sa.PROMPT_MOST)
        # Unused dead helper removed from ask_check
        self.assertFalse(hasattr(ask_check, "hard_contradictions"))


if __name__ == "__main__":
    unittest.main()
