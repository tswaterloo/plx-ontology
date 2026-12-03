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

    def test_the_check_runs_beside_the_hosts_turn_and_its_sentence_follows(self):
        """The check's call is under way while the host's turn runs (it waits here until
        that turn has started: run one after the other, this test would hang, not pass);
        its sentence then goes back as its own turn, on the patched answer."""
        host_turn = threading.Event()
        checked_while_patching = []

        def cover_call(_prompt):
            checked_while_patching.append(host_turn.wait(5))
            return json.dumps(FLAG)

        class Patching(Session):
            def turn(self, prompt, on_line, cancel):
                if not self.prompts:
                    host_turn.set()
                return super().turn(prompt, on_line, cancel)

        session = Patching([f"1. Revenue for 2026 comes to {TOTAL} CAD.",
                            f"1. Revenue covers {{{{count({RID})}}}} months of 2026."])
        check = sa.Checking(SimpleNamespace(_cover_call=cover_call), "How much revenue in 2026?",
                            lambda kind, data: None)
        ran = ask_round.after(first(), session, redo=sa.repair_for([]), check=check.hook)
        self.assertEqual(checked_while_patching, [True])
        self.assertEqual(len(session.prompts), 2)
        self.assertIn("350 is typed and no result you got holds it exactly", session.prompts[0])
        self.assertNotIn("only Jan and Feb", session.prompts[0])
        self.assertIn('"All {{count(', session.prompts[1])
        self.assertIn("only Jan and Feb are in the read", session.prompts[1])
        self.assertIn(f"comes to {TOTAL} CAD.", ran.final_text)
        self.assertIn(f"Revenue covers {{{{count({RID})}}}} months", ran.final_text)
        self.assertNotIn("350", ran.final_text)
        self.assertEqual(ran.usage["sentence_patch"]["replaced"], 1)
        self.assertEqual(ran.usage["cover_repair"], "patched")
        self.assertIn("patch_seconds", ran.usage)
        self.assertIn("cover_repair_seconds", ran.usage)

    def test_a_stop_during_the_hosts_turn_joins_the_check_and_sends_nothing_more(self):
        stop = threading.Event()

        class Stopped(Session):
            def turn(self, prompt, on_line, cancel):
                stop.set()   # the person pressed Stop while the host's turn ran
                return super().turn(prompt, on_line, cancel)

        session = Stopped([f"1. Revenue for 2026 comes to {TOTAL} CAD."])
        ran = ask_round.after(first(), session, redo=sa.repair_for([]), check=checking().hook,
                              cancel=stop)
        self.assertEqual(len(session.prompts), 1)   # the check's turn is not sent
        self.assertFalse([t for t in threading.enumerate() if t.name == "ask-check-beside"])
        self.assertIn(TOTAL, ran.final_text)

    def _left_standing(self, session):
        """A calm answer whose only risk is the typed 350: the beside check, told the patch
        fixes it, does not hold the answer. The patch below leaves 350 standing, so the
        patched answer must be checked before it is shown, with 350 named to the check."""
        calm = f"Revenue for 2026 comes to 350 CAD over {{{{count({RID})}}}} months."
        prompts = []
        asker = SimpleNamespace(
            _cover_call=lambda p: prompts.append(p) or json.dumps({"flags": []}))
        check = sa.Checking(asker, "How much revenue in 2026?", lambda kind, data: None)
        with self.assertLogs("operator_api.ask", "INFO") as logged:
            ran = ask_round.after(Run(calm, events=[dict(SQL_EVENT)],
                                      usage={"subtype": "success"}),
                                  session, redo=sa.repair_for([]), check=check.hook)
        if check.shadow is not None:
            check.shadow.join(5)
        self.assertIn("350", ran.final_text)
        self.assertEqual(check.verdict.status, "checked")   # before it was shown, not after
        self.assertTrue(any("UNTRACED FIGURES" in p and "350" in p for p in prompts))
        self.assertTrue(any("checked_again" in line for line in logged.output))
        return ran

    def test_a_figure_the_patch_left_unanswered_is_checked_before_the_answer_shows(self):
        self._left_standing(Session(["Nothing to change."]))

    def test_a_patch_turn_that_fails_is_checked_before_the_answer_shows(self):
        class Failing(Session):
            def turn(self, prompt, on_line, cancel):
                self.prompts.append(prompt)
                raise RuntimeError("session lost")
        ran = self._left_standing(Failing([]))
        self.assertEqual(ran.usage["figure_repair_error"], "RuntimeError")

    def test_a_patch_turn_that_times_out_is_checked_before_the_answer_shows(self):
        class TimedOut(Session):
            def turn(self, prompt, on_line, cancel):
                self.prompts.append(prompt)
                return Run("", usage={"subtype": "timeout"})
        self._left_standing(TimedOut([]))

    def test_a_flagged_sentence_the_host_rewrote_is_found_where_it_now_stands(self):
        """The check quoted the first answer; the host's patch changed that sentence's
        figure, so the check's sentence is the patched one (from the patch's own record)."""
        flags = {"flags": [{"kind": "C", "sentence": "Revenue for 2026 comes to 350 CAD.",
                            "why": "the total leaves out March", "would_settle": ""}]}
        session = Session([f"1. Revenue for 2026 comes to {TOTAL} CAD.",
                           f"1. Revenue for Jan and Feb 2026 comes to {TOTAL} CAD."])
        ran = ask_round.after(first(), session, redo=sa.repair_for([]),
                              check=checking(flags).hook)
        self.assertEqual(len(session.prompts), 2)
        self.assertIn('"Revenue for 2026 comes to {{', session.prompts[1])
        self.assertIn("the total leaves out March", session.prompts[1])
        self.assertIn(f"Jan and Feb 2026 comes to {TOTAL}", ran.final_text)
        self.assertEqual(ran.usage["cover_repair"], "patched")

    def test_a_check_sentence_whose_reference_does_not_resolve_stays_as_written(self):
        session = Session([f"1. Revenue for 2026 comes to {TOTAL} CAD.",
                           "1. Revenue covers {{count(sql://deadbeefdeadbeefdead)}} months."])
        ran = ask_round.after(first(), session, redo=sa.repair_for([]), check=checking().hook)
        self.assertIn(f"All {{{{count({RID})}}}} months of 2026 are complete.", ran.final_text)
        self.assertNotIn("deadbeef", ran.final_text)
        self.assertEqual(ran.usage["cover_repair"], "rejected_bad_refs")

    def test_the_check_does_not_wait_on_figures_the_host_sends_back(self):
        """Only untraced figures made the check run before the answer was shown; with the
        host's patch carrying them, the check runs after it is shown, as it did on the
        patched text."""
        calm = f"Revenue for 2026 comes to 350 CAD over {{{{count({RID})}}}} months."
        calls = []
        asker = SimpleNamespace(_cover_call=lambda p: calls.append(p) or json.dumps({"flags": []}))
        check = sa.Checking(asker, "How much revenue in 2026?", lambda kind, data: None)
        session = Session([f"1. Revenue for 2026 comes to {TOTAL} CAD "
                           f"over {{{{count({RID})}}}} months."])
        ran = ask_round.after(Run(calm, events=[dict(SQL_EVENT)], usage={"subtype": "success"}),
                              session, redo=sa.repair_for([]), check=check.hook)
        self.assertEqual(len(session.prompts), 1)
        self.assertEqual(check.verdict.status, "not_checked")   # said: checked after it is shown
        self.assertIn(TOTAL, ran.final_text)
        check.shadow.join(5)
        self.assertEqual(len(calls), 1)

    def test_a_whole_rewrite_goes_first_and_the_check_reads_what_it_wrote(self):
        seen = []

        def check(ran, host):
            seen.append(ran.final_text)
            return None
        session = Session(["The rewritten answer."])
        ran = ask_round.after(first(), session,
                              redo=lambda r: sa.Rewrite("read every part", sa.replaced, ["parts"]),
                              check=check)
        self.assertEqual(session.prompts, ["read every part"])
        self.assertEqual(seen, ["The rewritten answer."])
        self.assertEqual(ran.final_text, "The rewritten answer.")
        self.assertEqual(ran.usage["figure_repair_why"], ["parts"])
        self.assertIn("rewrite_seconds", ran.usage)

    def test_the_host_says_why_a_whole_answer_goes_back(self):
        """A session that read without declaring the question's parts sends the whole
        answer back, and the round says why (``figure_repair_why``) for the log line."""
        got = sa.repair_for([], legs=True)(Run(
            f"Revenue for 2026 covers {{{{count({RID})}}}} months.", events=[dict(SQL_EVENT)],
            usage={"subtype": "success"}))
        self.assertIsInstance(got, ask_round.Rewrite)
        self.assertEqual(got.why, ["parts"])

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
