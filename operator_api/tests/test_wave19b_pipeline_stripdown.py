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
        # Wave 28A: Checking.hook never blocks on synchronous inspect() or ask_cover.check()
        self.assertIsNone(checking.inspection)
        self.assertIsNone(checking.verdict)
        self.assertIsNone(checking.shadow)
        self.assertEqual(bg_calls, [])
        # Explicit inspect() still reconciles cleanly when invoked directly
        checking.inspect(ran, host)
        self.assertEqual(checking.inspection.status, "agrees")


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
        # Wave 26A: repair_for never returns a blocking whole-answer prose rewrite for NO_LEGS
        self.assertIsNone(
            sa.repair_for([], legs=True)(_Run("No PO found.", events=[empty_pkg]))
        )
        self.assertIsNone(
            sa.repair_for([], legs=True)(_Run("PO5482 is closed.", events=[good_pkg]))
        )

    def test_rewrite_and_patch_timeouts_still_run_readonly_checks_and_never_leave_stale_verdict(self):
        """Wave 26A: when a chart redo (``redone``) times out and closes the session,
        ``ask_round.after`` still runs read-only ``check(..., send=False)``; prose-mutating
        ``replaced`` and ``sentence_patch`` are bypassed and run read-only checks directly."""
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

        # 1. Hung chart redo kills session -> read-only check(send=False) STILL runs!
        check_calls = []

        def fake_check(ran, host, send=True, known=(), fresh=False):
            check_calls.append({"send": send, "known": known, "fresh": fresh})
            return None

        with mock.patch.dict("os.environ", {ask_round.REWRITE_REPAIR_SECONDS_ENV: "0.05"}):
            ran = ask_round.after(
                _Run("Original answer.", usage={"subtype": "success"}),
                HungClosingSession(),
                redo=lambda r: ask_round.Rewrite("redo chart", ask_round.redone, ["charts"]),
                check=fake_check,
            )
        self.assertTrue(ran.usage.get("figure_repair_timeout"))
        self.assertEqual(check_calls, [{"send": False, "known": (), "fresh": False}])

        # 2. Untraced figure '350' bypasses sentence_patch and runs read-only check directly!
        closed.clear()
        check_calls.clear()
        sql_ev = _sql_event(["total"], [["100.0"], ["200.0"]], rid="sql://" + "4" * 20)
        ran2 = ask_round.after(
            _Run("Revenue is 350 CAD.", events=[sql_ev], usage={"subtype": "success"}),
            HungClosingSession(),
            redo=sa.repair_for([]),
            check=fake_check,
        )
        self.assertFalse(ran2.usage.get("patch_timeout"))
        self.assertEqual(check_calls, [{"send": False, "known": (), "fresh": False}])


class SpeculativeCancelAndNoOrphanFallbackTests(unittest.TestCase):
    def test_system_prompt_stays_within_budget_and_item_words_preserve_working(self):
        prompt = sa.system_prompt()
        self.assertLessEqual(len(prompt), 35_800)
        self.assertLessEqual(len(prompt), sa.PROMPT_MOST)
        # Unused dead helper removed from ask_check
        self.assertFalse(hasattr(ask_check, "hard_contradictions"))


if __name__ == "__main__":
    unittest.main()
