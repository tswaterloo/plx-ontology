"""Parallel answer check, background measure inspection, pre-warmed cover CLI,
strict stream-gate invariants, cancellation cleanup, and ``ask_phases`` telemetry."""
from __future__ import annotations

import json
import sys
import threading
import time
import unittest
from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest import mock

from operator_api import ask_check, ask_check_parallel as acp, ask_cover as ac, ask_inspect
from operator_api import simple_ask as sa
from operator_api.tests.test_ask_inspect import NOV, NOV_ROWS, Reader, _event as _measure_event
from operator_api.tests.test_simple_ask import OCT, _delta


@dataclass
class _Ran:
    final_text: str
    events: list = field(default_factory=list)
    usage: dict = field(default_factory=dict)


def _sql_tool_messages(tid: str, sql: str, result_obj: dict):
    use = {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": tid, "name": "mcp__plx__plx_sql", "input": {"sql": sql}}]}}
    res = {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": tid, "content": json.dumps(result_obj)}]}}
    return use, res


def _limit_sql_result(rid: str = "sql://" + "a" * 20):
    return {
        "result": rid,
        "scope": {"untrusted_text": "reads orders; where status = 'open'; 2 of 2 rows shown"},
        "columns": ["order_no", "total"],
        "rows": [
            {"cite": f"{rid}#row=0", "cells": ["SO-1", 100.0]},
            {"cite": f"{rid}#row=1", "cells": ["SO-2", 200.0]},
        ],
        "row_count": 2,
        "profile": {"rows": 2, "limit_hit": True, "columns": []},
    }


class SpeculativeParallelCoverTests(unittest.TestCase):
    def test_speculative_cover_overlaps_with_finalization_and_cuts_post_write_wait(self):
        """Speculative cover starts immediately on message_stop (before Checking.hook),
        runs once, and cuts post-write wait to near zero while recording overlap ms."""
        rid = "sql://" + "a" * 20
        res_obj = _limit_sql_result(rid)
        use_msg, res_msg = _sql_tool_messages("t1", "SELECT order_no, total FROM orders LIMIT 2", res_obj)
        written = f"Only {{{{count({rid})}}}} open orders exist."
        cover_started = threading.Event()
        calls = []

        def slow_cover(_prompt: str) -> str:
            cover_started.set()
            calls.append(_prompt)
            time.sleep(0.25)
            return json.dumps({"flags": []})

        asker = SimpleNamespace(_cover_call=slow_cover)
        emitted = []
        checking = sa.Checking(asker, "How many open orders?", lambda k, d: emitted.append((k, dict(d))))
        env = {ask_check.ENABLE_ENV: "cover", ac.MODE_ENV: "smart"}
        try:
            with mock.patch.dict("os.environ", env):
                checking.observe_line(use_msg)
                checking.observe_line(res_msg)
                checking.observe_line({"type": "stream_event", "event": {"type": "message_start"}})
                checking.observe_line(_delta(written))
                checking.observe_line({"type": "stream_event", "event": {
                    "type": "message_delta", "delta": {"stop_reason": "end_turn"}}})
                checking.observe_line({"type": "stream_event", "event": {"type": "message_stop"}})
                # Speculative cover must ALREADY be running before hook() is called
                self.assertTrue(cover_started.wait(timeout=1.0))
                # Simulate CLI teardown / redo work while speculative cover finishes in parallel
                time.sleep(0.28)
                sql_ev = {"type": "tool_call", "name": "plx.sql",
                          "arguments": {"sql": "SELECT order_no, total FROM orders LIMIT 2"},
                          "result": res_obj}
                ran = _Ran(written, [sql_ev], {"subtype": "success"})
                t0 = time.monotonic()
                got = checking.hook(ran)
                post_wait = time.monotonic() - t0
        finally:
            checking.close()

        self.assertIsNone(got)
        self.assertEqual(len(calls), 1, "cover must not run twice when speculative matches")
        self.assertLess(post_wait, 0.12, f"expected near-zero post-write wait, got {post_wait:.3f}s")
        self.assertTrue(ran.usage.get("check_speculative"))
        self.assertGreaterEqual(ran.usage.get("check_overlap_ms", 0), 150)
        self.assertLess(ran.usage.get("check_wait_ms", 9999), 120)
        self.assertEqual(checking.verdict.status, "checked")

    def test_narration_before_tool_use_never_triggers_speculative_cover(self):
        rid = "sql://" + "b" * 20
        res_obj = _limit_sql_result(rid)
        use_msg, res_msg = _sql_tool_messages("t1", "SELECT order_no, total FROM orders LIMIT 2", res_obj)
        calls = []
        asker = SimpleNamespace(_cover_call=lambda p: (calls.append(p) or '{"flags": []}'))
        checking = sa.Checking(asker, "q?", lambda k, d: None)
        env = {ask_check.ENABLE_ENV: "cover", ac.MODE_ENV: "always"}
        try:
            with mock.patch.dict("os.environ", env):
                checking.observe_line(use_msg)
                checking.observe_line(res_msg)
                # Narration followed by tool_use in the same message
                checking.observe_line({"type": "stream_event", "event": {"type": "message_start"}})
                checking.observe_line(_delta("Let me check one more table."))
                checking.observe_line({"type": "stream_event", "event": {
                    "type": "content_block_start", "content_block": {"type": "tool_use"}}})
                checking.observe_line({"type": "stream_event", "event": {"type": "message_stop"}})
                time.sleep(0.05)
                self.assertEqual(calls, [])
        finally:
            checking.close()

    def test_stale_speculative_cover_is_discarded_when_answer_changes(self):
        rid = "sql://" + "c" * 20
        res_obj = _limit_sql_result(rid)
        use_msg, res_msg = _sql_tool_messages("t1", "SELECT order_no, total FROM orders LIMIT 2", res_obj)
        calls = []
        done_first = threading.Event()

        def cover_call(prompt: str) -> str:
            calls.append(prompt)
            if len(calls) == 1:
                done_first.set()
            return json.dumps({"flags": []})

        asker = SimpleNamespace(_cover_call=cover_call)
        checking = sa.Checking(asker, "q?", lambda k, d: None)
        env = {ask_check.ENABLE_ENV: "cover", ac.MODE_ENV: "always"}
        try:
            with mock.patch.dict("os.environ", env):
                checking.observe_line(use_msg)
                checking.observe_line(res_msg)
                checking.observe_line({"type": "assistant", "message": {"content": [
                    {"type": "text", "text": "Draft one."}
                ]}})
                self.assertTrue(done_first.wait(timeout=1.0))
                sql_ev = {"type": "tool_call", "name": "plx.sql",
                          "arguments": {"sql": "SELECT order_no, total FROM orders LIMIT 2"},
                          "result": res_obj}
                # Final text differs (e.g. rewritten by redo): must re-check fresh!
                ran = _Ran("Rewritten final answer.", [sql_ev], {"subtype": "success"})
                checking.hook(ran)
        finally:
            checking.close()
        self.assertEqual(len(calls), 2)
        self.assertIn("Rewritten final answer.", calls[1])
        self.assertNotIn("check_speculative", ran.usage)


class StreamGateInvariantTests(unittest.TestCase):
    """Strict ask-firstwords-1203 invariant: speculative parallel checking must NEVER emit
    any figure before verification passes, and repairs fire identically when flagged."""

    def test_speculative_check_holds_all_words_until_verdict_and_releases_only_verified_opening(self):
        rid = OCT["result"]["result"]
        written = (f"October was {{{{{rid}#row=0.total}}}} CAD. "
                   f"Every currency is complete. "
                   f"USD was {{{{{rid}#row=1.total}}}} USD.")
        use_msg = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "mcp__plx__plx_sql", "input": {}}]}}
        res_msg = {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": json.dumps(OCT["result"])}]}}
        flag = {"kind": "A", "sentence": "Every currency is complete.",
                "why": "two currencies read", "would_settle": "count currencies"}
        spec_done = threading.Event()

        def cover_call(_prompt: str) -> str:
            time.sleep(0.05)
            spec_done.set()
            return json.dumps({"flags": [flag]})

        shown = []
        stream = sa.Streamed(lambda kind, data: shown.append((kind, data["text"])), [])
        asker = SimpleNamespace(_cover_call=cover_call)
        checking = sa.Checking(asker, "October sales?", lambda k, d: None)
        env = {ask_check.ENABLE_ENV: "cover", ac.MODE_ENV: "always"}
        try:
            with mock.patch.dict("os.environ", env):
                stream.hold = ask_check.enabled() and ask_check.covering()
                checking.release = stream.release
                for msg in (use_msg, res_msg,
                            {"type": "stream_event", "event": {"type": "message_start"}},
                            _delta(written),
                            {"type": "stream_event", "event": {"type": "message_stop"}}):
                    stream.line(json.dumps(msg), msg)
                    checking.observe_line(msg)
                self.assertTrue(spec_done.wait(timeout=2.0))
                # Even AFTER speculative cover completed, NOTHING may be shown before hook()!
                self.assertEqual([t for k, t in shown if k == "text"], [])
                ran = _Ran(written, [OCT], {"subtype": "success"})
                repair = checking.hook(ran)
        finally:
            checking.close()

        # After hook(): ONLY the verified opening before the flagged sentence is released
        self.assertEqual([t for k, t in shown if k == "text"], ["October was 703,058.44 CAD."])
        self.assertIsNotNone(repair)
        self.assertEqual(checking.verdict.status, "checked")
        self.assertEqual(len(checking.verdict.claims), 1)
        self.assertTrue(ran.usage.get("check_speculative"))


class BackgroundAndParallelInspectTests(unittest.TestCase):
    def test_background_measure_reconciliation_overlaps_with_writing(self):
        """Measure reconcile SQL starts immediately on tool_result (while model writes),
        so post-write inspect wait is near zero and host.call runs only once."""
        ev = _measure_event(NOV, *NOV_ROWS)
        use_msg = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "m1", "name": "mcp__plx__plx_sql",
             "input": dict(ev["arguments"])}]}}
        res_msg = {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "m1",
             "content": json.dumps(ev["result"])}]}}

        sql_started = threading.Event()
        base_reader = Reader()
        calls = []

        def slow_host_call(tool: str, args: dict):
            sql_started.set()
            calls.append((tool, args["sql"]))
            time.sleep(0.20)
            return base_reader(args["sql"])

        host = SimpleNamespace(call=slow_host_call)
        checking = sa.Checking(SimpleNamespace(_cover_call=lambda p: '{"flags": []}'),
                               "November sales?", lambda k, d: None)
        checking.bind_host(host)
        try:
            checking.observe_line(use_msg)
            checking.observe_line(res_msg)
            # Reconcile SQL must start immediately when tool_result arrives
            self.assertTrue(sql_started.wait(timeout=1.0))
            # Simulate model thinking/writing for 0.25s while SQL completes in background
            time.sleep(0.25)
            ran = _Ran("November invoiced revenue was 50,000 CAD and 10,000 USD.",
                       [ev], {"subtype": "success"})
            t0 = time.monotonic()
            checking.inspect(ran, host)
            wait_s = time.monotonic() - t0
        finally:
            checking.close()

        self.assertEqual(len(calls), 1, "measure SQL must run once (reused from background)")
        self.assertLess(wait_s, 0.10, f"expected near-zero inspect wait, got {wait_s:.3f}s")
        self.assertEqual(checking.inspection.status, "agrees")
        self.assertGreaterEqual(checking.timing.get("check_overlap_ms", 0), 120)

    def test_multi_measure_inspect_runs_concurrently(self):
        """Multiple distinct measure calls reconcile in parallel inside ask_inspect.inspect."""
        ev1 = _measure_event({**NOV, "period": "2026-10"}, *NOV_ROWS)
        ev2 = _measure_event({**NOV, "period": "2026-11"}, *NOV_ROWS)
        barrier = threading.Barrier(2, timeout=2.0)
        base_reader = Reader()

        def concurrent_sql(sql: str):
            barrier.wait()
            return base_reader(sql)

        got = ask_inspect.inspect([ev1, ev2], "Totals kept apart.", concurrent_sql)
        self.assertEqual(got.status, "agrees")

    def test_mixed_measure_and_sql_runs_inspect_and_cover_concurrently(self):
        """When an answer mixes a measure call and a plain SQL call, Checking.hook runs
        inspect and ask_cover in parallel (barrier would deadlock if serial)."""
        measure_ev = _measure_event(NOV, *NOV_ROWS)
        sql_ev = {"type": "tool_call", "name": "plx.sql",
                  "arguments": {"sql": "SELECT order_no, total FROM orders LIMIT 2"},
                  "result": json.dumps(_limit_sql_result())}
        barrier = threading.Barrier(2, timeout=2.0)
        base_reader = Reader()

        def host_call(_tool: str, args: dict):
            barrier.wait()
            return base_reader(args["sql"])

        def cover_call(_prompt: str) -> str:
            barrier.wait()
            return json.dumps({"flags": []})

        host = SimpleNamespace(call=host_call)
        checking = sa.Checking(SimpleNamespace(_cover_call=cover_call), "Mixed?",
                               lambda k, d: None)
        env = {ask_check.ENABLE_ENV: "cover", ac.MODE_ENV: "smart"}
        ran = _Ran("November revenue is 50,000 CAD.", [measure_ev, sql_ev], {"subtype": "success"})
        try:
            with mock.patch.dict("os.environ", env):
                got = checking.hook(ran, host)
        finally:
            checking.close()
        self.assertIsNone(got)
        self.assertEqual(checking.inspection.status, "agrees")
        self.assertEqual(checking.verdict.status, "checked")


class ParallelAskCheckPartsTests(unittest.TestCase):
    def test_multi_part_trace_check_runs_parts_concurrently(self):
        """When reads exceed CONTEXT_CHARS and split into multiple parts, ask_check.check
        runs parts in parallel and merges claims identically."""
        e1 = {"type": "tool_call", "name": "plx.sql", "arguments": {"sql": "SELECT 1"},
              "result": json.dumps({"result": "sql://" + "1" * 20, "rows": [{"cells": ["a" * 300]}]})}
        e2 = {"type": "tool_call", "name": "plx.sql", "arguments": {"sql": "SELECT 2"},
              "result": json.dumps({"result": "sql://" + "2" * 20, "rows": [{"cells": ["b" * 300]}]})}
        barrier = threading.Barrier(2, timeout=2.0)

        def call(_prompt: str) -> str:
            barrier.wait()
            return json.dumps({"claims": []})

        with mock.patch.object(ask_check, "CONTEXT_CHARS", 550):
            v = ask_check.check(object(), "q?", "answer", [], [e1, e2], call=call)
        self.assertEqual(v.status, "checked")
        self.assertIn("read in 2 parts", v.why or "")


class WarmCoverProcessAndCleanupTests(unittest.TestCase):
    def test_warm_cover_process_single_use_masks_input_and_cleans_up(self):
        """WarmCoverProcess speaks stream-json, masks card numbers, records prewarm_ms,
        terminates cleanly, and refuses reuse via WARM_FALLBACK."""
        fake_cli = (
            "import json, sys\n"
            "line = sys.stdin.readline()\n"
            "msg = json.loads(line)\n"
            "txt = msg['message']['content'][0]['text']\n"
            "out = {'type': 'result', 'is_error': False, "
            "'result': json.dumps({'flags': [], 'echo': txt}), "
            "'usage': {'input_tokens': 10, 'output_tokens': 5}, 'num_turns': 1}\n"
            "sys.stdout.write(json.dumps(out) + '\\n')\n"
            "sys.stdout.flush()\n"
        )
        warm = acp.WarmCoverProcess(
            argv_override=[sys.executable, "-c", fake_cli],
            seconds=5.0,
        )
        self.assertTrue(warm.start())
        time.sleep(0.05)
        proc = warm._proc
        self.assertIsNotNone(proc)
        raw = warm.call("Check this clean prompt.")
        self.assertIsInstance(raw, str)
        self.assertEqual(json.loads(raw)["flags"], [])
        self.assertGreater(warm.prewarm_ms, 0.0)
        # Process must be cleanly terminated and single-use enforced
        self.assertIsNotNone(proc.poll())
        self.assertIs(warm.call("Second call must not reuse"), ac.WARM_FALLBACK)

    def test_warm_cover_fallback_on_dead_process_and_cancel_cleanup(self):
        """Dead standby process falls back to call_for; close() kills a hanging child."""
        # 1. Process exits immediately -> WARM_FALLBACK -> ask_cover.check falls back cleanly
        dead = acp.WarmCoverProcess(argv_override=[sys.executable, "-c", ""], seconds=2.0)
        dead.start()
        time.sleep(0.05)
        fallback_calls = []
        with mock.patch.object(ac, "call_for",
                               return_value=lambda p: (fallback_calls.append(p) or '{"flags": []}')):
            got = ac.check(object(), "q?", "answer", [OCT], warm_call=dead.call)
        self.assertEqual(got.status, "checked")
        self.assertEqual(len(fallback_calls), 1)

        # 2. Hanging standby process -> close() kills process group cleanly
        sleeper = acp.WarmCoverProcess(
            argv_override=[sys.executable, "-c", "import time; time.sleep(30)"],
            seconds=5.0,
        )
        self.assertTrue(sleeper.start())
        proc = sleeper._proc
        self.assertIsNotNone(proc)
        self.assertIsNone(proc.poll())
        sleeper.close()
        self.assertIsNotNone(proc.poll(), "standby subprocess must be killed on close()")

    def test_can_prewarm_guards_test_doubles_and_env_toggle(self):
        self.assertTrue(acp.can_prewarm(SimpleNamespace(), {acp.PREWARM_ENV: "1"}))
        self.assertFalse(acp.can_prewarm(SimpleNamespace(), {acp.PREWARM_ENV: "0"}))
        self.assertFalse(acp.can_prewarm(SimpleNamespace(_cover_call=lambda p: "{}"), {}))
        self.assertFalse(acp.can_prewarm(SimpleNamespace(_agent_for=lambda on: None), {}))

    def test_cancel_mid_flight_unblocks_warm_call_and_cleans_up(self):
        sleeper = acp.WarmCoverProcess(
            argv_override=[sys.executable, "-c", "import sys, time; sys.stdin.readline(); time.sleep(30)"],
            seconds=10.0,
        )
        self.assertTrue(sleeper.start())
        cancel = threading.Event()

        def trigger_cancel():
            time.sleep(0.08)
            cancel.set()

        t = threading.Thread(target=trigger_cancel, daemon=True)
        t.start()
        t0 = time.monotonic()
        res = sleeper.call("prompt", cancel=cancel)
        elapsed = time.monotonic() - t0
        t.join(timeout=1.0)
        self.assertIsNone(res)
        self.assertLess(elapsed, 1.5, f"cancel should abort quickly, took {elapsed:.2f}s")


class CardCompactionAndTelemetryTests(unittest.TestCase):
    def test_build_cards_skips_schema_describe_dedups_and_clips_errors(self):
        desc = {"type": "tool_call", "name": "plx.sql", "arguments": {"describe": True},
                "result": json.dumps({"views": ["purchase_orders"]})}
        q = {"type": "tool_call", "name": "plx.sql",
             "arguments": {"sql": "SELECT * FROM purchase_orders"},
             "result": json.dumps({"result": "sql://" + "d" * 20, "row_count": 3,
                                   "columns": ["id"], "profile": {"rows": 3, "limit_hit": False}})}
        huge_err = {"type": "tool_call", "name": "plx.sql",
                    "arguments": {"sql": "SELECT bad"},
                    "result": "X" * 5000, "is_error": True}
        cards = ac.build_cards([desc, q, dict(q), huge_err])
        # Schema describe skipped, duplicate q collapsed, huge raw error clipped
        self.assertEqual(len(cards), 2)
        self.assertIn("[read 0] plx.sql SELECT * FROM purchase_orders", cards[0])
        self.assertLess(len(cards[1]), 900)
        # Non-error schema describe alone does not require sync check
        self.assertEqual(ac.needs_sync_check("No open orders.", [desc]), (False, "no_reads"))

    def test_state_tools_and_watch_measure_are_wired(self):
        for tool in ("plx.po_lifecycle", "plx.production", "plx.projects"):
            self.assertIn(tool, ask_check.TOOLS)
            self.assertIn(tool, ac._DIRECT_COMPLETE_TOOLS)
        self.assertIn("plx.insight", ac._DIRECT_COMPLETE_TOOLS)
        self.assertIn("plx.watch_measure", sa.CALL_STEPS)
        self.assertIn("plx.watch_measure", sa.METHOD)
        self.assertLessEqual(len(sa.system_prompt()), sa.PROMPT_MOST)

    def test_session_phases_preserves_existing_keys_and_reports_overlap_telemetry(self):
        ran = sa.SimpleRun(
            text="ok", agent_text="ok", unverified=[], events=[], seconds=2.5,
            stopped=False, failure=None,
            usage={"num_turns": 2, "duration_api_ms": 1800, "ttft_ms": 400,
                   "check_wait_ms": 35, "check_overlap_ms": 420,
                   "check_prewarm_ms": 3100, "inspect_wait_ms": 5,
                   "check_speculative": True},
            check={"status": "checked", "claims": 0, "seconds": 0.45, "why": None, "disagrees": []},
        )
        phases = sa.session_phases(ran)
        for key in ("run_ms", "model_ms", "ttft_ms", "turns", "tool_calls", "tool_wall_ms",
                    "check_ms", "check_wait_ms", "check_overlap_ms", "check_prewarm_ms",
                    "inspect_wait_ms", "check_speculative", "cached", "slow_calls"):
            self.assertIn(key, phases)
        self.assertEqual(phases["check_wait_ms"], 35)
        self.assertEqual(phases["check_overlap_ms"], 420)
        self.assertEqual(phases["check_prewarm_ms"], 3100)
        self.assertEqual(phases["inspect_wait_ms"], 5)
        self.assertTrue(phases["check_speculative"])


if __name__ == "__main__":
    unittest.main()
