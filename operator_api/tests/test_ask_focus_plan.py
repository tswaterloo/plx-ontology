"""Start on focus (A3 / S3) and streamed plan from tool calls (S5): warming a session on
Ask-box focus without any model call, immediate first-words plan at 0 ms, combined
plain-English plan line for multi-call turns, and immediate first-sentence streaming."""
from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from unittest import mock

from operating.agent_session import AgentRun
from operator_api import simple_ask as sa


class StepWordsTest(unittest.TestCase):
    """Owner 12-15: the steps read as canned host labels ("Checking the business records",
    "That read failed", "44 rows"). The MODEL decides each step's words: what it said the call
    is for (``agent_session.INTENT_ARG``); the host adds none of its own."""

    def _run(self, content):
        msg = {"type": "assistant", "message": {"content": content}}

        class Agent:
            def __init__(self, on_line):
                self.on_line = on_line

            def run(self, prompt, host):
                self.on_line(json.dumps(msg))
                return AgentRun(events=[], final_text="Done.", usage={"subtype": "success"})

        emitted = []
        asker = SimpleNamespace(_host_for=lambda s: SimpleNamespace(),
                                _agent_for=lambda on: Agent(on))
        with mock.patch.object(sa, "warm_enabled", lambda: False):
            sa.run(asker, object(), "q", emit=lambda k, d: emitted.append((k, d)))
        return [d for k, d in emitted if k == "call"]

    def test_each_call_of_a_turn_is_its_own_step_in_the_models_words(self):
        uid = "a3b3038e-336f-f111-8070-002248ae586a"
        calls = self._run([
            {"type": "tool_use", "id": "u1", "name": "mcp__plx__plx_sql",
             "input": {"record": "PO100523", "intent": "Opening  PO100523 to see its\nship date"}},
            {"type": "tool_use", "id": "u2", "name": "mcp__plx__plx_search",
             "input": {"query": "Croda", "intent": f"Looking for Croda's mail about \"{uid}\""}},
            # a call the model said nothing about: no step is made up for it
            {"type": "tool_use", "id": "u3", "name": "mcp__plx__plx_sql", "input": {"sql": "SELECT 1"}},
        ])
        self.assertEqual([(c["tool"], c["intent"]) for c in calls], [
            ("plx.sql", "Opening PO100523 to see its ship date"),
            ("plx.search", "Looking for Croda's mail about that record"),
            ("plx.sql", None)])
        self.assertTrue(all("plan" not in c and "batched" not in c for c in calls))


class StreamedPlanAndSentenceTest(unittest.TestCase):
    def test_first_sentence_streams_immediately_even_when_split_inside_a_delta(self):
        emitted = []
        # the number is the person's own (asked): a figure no result or question holds is
        # held back until the answer is gated (test_simple_ask StreamTest)
        s = sa.Streamed(lambda k, d: emitted.append((k, d)), asked=["is PO 100523 open?"])
        # simulate a recent flush so only sentence-boundary detection can trigger flush
        s.at = 1e18
        s.line("", {"type": "stream_event", "event": {
            "type": "content_block_delta",
            "delta": {"type": "text_delta", "text": "PO 100523 is open. Next detail"}}})
        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0][0], "text")
        self.assertIn("PO 100523 is open.", emitted[0][1]["text"])


class WarmStatusTest(unittest.TestCase):
    def test_warm_status_starts_background_session_and_reports_ready_state(self):
        warm = sa.WarmSessions()
        old = sa.WARM
        sa.WARM = warm
        try:
            class FakeSession:
                alive = True

                def close(self):
                    pass

            asker = SimpleNamespace(
                serves=lambda s: True,
                _reader_key=lambda s: "reader-focus",
                _start_digest=lambda s: "start-1",
                _host_for=lambda s: SimpleNamespace(close=lambda: None),
                _agent_for=lambda on=None: SimpleNamespace(
                    open_session=lambda h, prestart=False: FakeSession()),
            )
            backend = SimpleNamespace(agent_ask=asker)
            reader = SimpleNamespace(session=SimpleNamespace(canary=False))
            # prepare synchronously once to verify ready=True reporting
            self.assertTrue(warm.prepare(asker, reader.session, wait=True))
            status = sa.warm_status(backend, reader)
            self.assertTrue(status["ready"])
            self.assertFalse(status["warming"])
        finally:
            sa.WARM = old
            warm.close_all()


if __name__ == "__main__":
    unittest.main()
