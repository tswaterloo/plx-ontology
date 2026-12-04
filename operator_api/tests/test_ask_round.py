"""The rounds after an answer (``ask_round.after``): the check runs beside the host's own
sentence turn, on the first answer, and what it lists is placed on the patched answer."""
from __future__ import annotations

import json
import threading
import unittest
from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest import mock

from operator_api import ask_check, ask_round, simple_ask as sa

RID = "sql://0123456789abcdef0123"
TOTAL = f"{{{{{RID}#row=1.total}}}}"   # resolves on SQL_EVENT
SQL_EVENT = {
    "type": "tool_call", "name": "plx.sql",
    "arguments": {"sql": "SELECT month, total FROM rev WHERE currency = 'CAD'"},
    "result": json.dumps({
        "result": RID, "columns": ["month", "total"],
        "rows": [{"cite": f"{RID}#row=0", "cells": ["2026-01", 100.0]},
                 {"cite": f"{RID}#row=1", "cells": ["2026-02", 200.0]}],
        "row_count": 2, "profile": {"rows": 2, "limit_hit": False, "columns": []}}),
}
# one figure no result holds (350) and one sentence the check lists
ANSWER = (f"Revenue for 2026 comes to 350 CAD. All {{{{count({RID})}}}} months of 2026 are "
          "complete.")
FLAG = {"flags": [{"kind": "A", "sentence": "All 2 months of 2026 are complete.",
                   "why": "only Jan and Feb are in the read",
                   "would_settle": "count distinct months in 2026"}]}


@dataclass
class Run:
    final_text: str
    events: list = field(default_factory=list)
    usage: dict = field(default_factory=dict)


class Session:
    alive = True

    def __init__(self, replies):
        self.replies, self.prompts = list(replies), []

    def turn(self, prompt, on_line, cancel):
        self.prompts.append(prompt)
        return Run(self.replies.pop(0), usage={"subtype": "success"})

    def close(self):
        self.alive = False


def checking(flags=FLAG):
    asker = SimpleNamespace(_cover_call=lambda _prompt: json.dumps(flags))
    return sa.Checking(asker, "How much revenue in 2026?", lambda kind, data: None)


def first():
    return Run(ANSWER, events=[dict(SQL_EVENT)], usage={"subtype": "success"})


class RoundTests(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict("os.environ", {ask_check.ENABLE_ENV: "cover"})
        env.start()
        self.addCleanup(env.stop)

    def test_the_check_runs_read_only_without_mutating_prose(self):
        """Wave 28A: ``ask_round.after`` never dispatches ``sentence_patch`` or
        ``cover_patch`` turns and never blocks on synchronous ``ask_cover.check``."""
        called = []
        asker = SimpleNamespace(_cover_call=lambda _prompt: called.append(1) or json.dumps(FLAG))
        check = sa.Checking(asker, "How much revenue in 2026?", lambda kind, data: None)
        session = Session([])
        ran = ask_round.after(first(), session, redo=sa.repair_for([]), check=check.hook)
        self.assertEqual(session.prompts, [])
        self.assertEqual(called, [])
        self.assertEqual(ran.final_text, ANSWER)
        self.assertIsNone(check.verdict)
        self.assertNotIn("sentence_patch", ran.usage)
        self.assertNotIn("cover_repair", ran.usage)

    def test_a_stop_skips_the_check_and_sends_nothing(self):
        stop = threading.Event()
        stop.set()
        session = Session([])
        ran = ask_round.after(first(), session, redo=sa.repair_for([]), check=checking().hook,
                              cancel=stop)
        self.assertEqual(session.prompts, [])
        self.assertEqual(ran.final_text, ANSWER)

    def test_untraced_figure_never_blocks_or_patches(self):
        """Wave 28A: untraced figures never block Ask on synchronous ``ask_cover.check``
        and never send a sentence_patch turn."""
        calm = f"Revenue for 2026 comes to 350 CAD over {{{{count({RID})}}}} months."
        prompts = []
        asker = SimpleNamespace(
            _cover_call=lambda p: prompts.append(p) or json.dumps({"flags": []}))
        check = sa.Checking(asker, "How much revenue in 2026?", lambda kind, data: None)
        session = Session([])
        ran = ask_round.after(Run(calm, events=[dict(SQL_EVENT)],
                                  usage={"subtype": "success"}),
                              session, redo=sa.repair_for([]), check=check.hook)
        self.assertEqual(session.prompts, [])
        self.assertEqual(prompts, [])
        self.assertEqual(ran.final_text, calm)
        self.assertIsNone(check.verdict)

    def test_whole_answer_prose_rewrite_is_bypassed_while_chart_redo_still_appends(self):
        """Wave 28A: non-``redone`` rewrites are bypassed, while non-mutating chart-block
        appends (``redone``) still run cleanly."""
        seen = []

        def check(ran, host):
            seen.append(ran.final_text)
            return None

        session = Session(["Should never be sent."])
        ran = ask_round.after(first(), session,
                              redo=lambda r: sa.Rewrite("read every part", lambda a, b: b, ["parts"]),
                              check=check)
        self.assertEqual(session.prompts, [])
        self.assertEqual(seen, [ANSWER])
        self.assertEqual(ran.final_text, ANSWER)

        # Chart-only redo (``redone``) still appends chart blocks without altering prose.
        chart_reply = (
            '```chart\n{"type": "bar", "title": "Rev", "result": "' + RID + '", '
            '"x": "month", "y": ["total"]}\n```'
        )
        chart_session = Session([chart_reply])
        ran_chart = ask_round.after(
            first(), chart_session,
            redo=lambda r: sa.Rewrite("redo chart", sa.redone, ["charts"]),
            check=check,
        )
        self.assertEqual(chart_session.prompts, ["redo chart"])
        self.assertTrue(ran_chart.final_text.startswith(ANSWER))
        self.assertIn("```chart", ran_chart.final_text)
        self.assertEqual(ran_chart.usage["chart_redo"], 1)

    def test_repair_for_never_returns_prose_mutation_for_untraced_or_missing_legs(self):
        """Wave 26A: ``repair_for`` never returns prose-mutating ``Patching`` or whole
        ``Rewrite(..., replaced)`` even when untraced figures or missing legs exist."""
        self.assertIsNone(sa.repair_for([], legs=True)(Run(
            f"Revenue for 2026 covers {{{{count({RID})}}}} months.", events=[dict(SQL_EVENT)],
            usage={"subtype": "success"})))
        self.assertIsNone(sa.repair_for([])(first()))

    def test_a_check_that_fails_keeps_the_answer_and_says_so(self):
        def check(ran, host):
            raise RuntimeError("down")
        session = Session([])
        with self.assertLogs("operator_api.ask", "WARNING") as logged:
            ran = ask_round.after(first(), session, redo=None, check=check)
        self.assertEqual(ran.final_text, ANSWER)
        self.assertIn("ask_check_failed", logged.output[0])


if __name__ == "__main__":
    unittest.main()
