"""The answer streams as written, never a figure the repair after it would take back, and
``ask_phases`` times the words that stay on screen."""
from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from unittest import mock

from operator_api import models as m
from operator_api import simple_ask as sa
from operator_api.backend_ask import AskMixin
from operator_api.serving import SessionSlots
from operator_api.tests.test_simple_ask import OCT, _delta

CALL = {"type": "assistant", "message": {"content": [
    {"type": "tool_use", "id": "t1", "name": "mcp__plx__plx_sql", "input": {}}]}}
BACK = {"type": "user", "message": {"content": [
    {"type": "tool_result", "tool_use_id": "t1", "content": json.dumps(OCT["result"])}]}}
START = {"type": "stream_event", "event": {"type": "message_start"}}
STOP = {"type": "stream_event", "event": {"type": "content_block_stop"}}


def _lines(*messages):
    return [(json.dumps(x), x) for x in messages]


class StreamGateTest(unittest.TestCase):
    def test_a_figure_the_repair_would_change_is_never_streamed(self):
        # 12-03 replay: an answer streamed a typed figure no result held; the sentence
        # patch after it changed that sentence 8.6 s later, so the person saw it taken back.
        # The stream stops before the first such sentence (the repair's own sentences) and
        # never shows a figure in it; the words before it come at once, as written.
        call, back, start, stop = CALL, BACK, START, STOP
        for flush_on_time in (0.0, 3600.0):   # every delta flushes / only sentence ends
            shown = []
            stream = sa.Streamed(lambda kind, data: shown.append((kind, data["text"])), [])
            with mock.patch.object(sa, "FLUSH_SECONDS", flush_on_time):
                for line, message in _lines(
                        call, back, start, _delta("October was 703,058.44 CAD. "),
                        _delta("USD was 812,"), _delta("000.00 in all. "),
                        _delta("Both are from Sage.\n"), stop):
                    stream.line(line, message)
            texts = [t for k, t in shown if k == "text"]
            self.assertEqual(texts[0].strip(), "October was 703,058.44 CAD.")
            self.assertTrue(texts[-1].startswith("October was 703,058.44 CAD."))
            for text in texts:
                self.assertNotIn("812", text)
                self.assertNotIn("Sage", text)   # nothing past the held sentence either

    def test_a_reference_that_does_not_resolve_is_held_like_a_figure(self):
        call, back, start, stop = CALL, BACK, START, STOP
        shown = []
        stream = sa.Streamed(lambda kind, data: shown.append(data["text"]), [])
        for line, message in _lines(
                call, back, start, _delta("Totals by currency follow.\n"),
                _delta("CAD was {{sql://nowhere#row=0.total}} CAD.\n")):
            stream.line(line, message)
        self.assertTrue(shown)
        self.assertEqual(shown[-1].strip(), "Totals by currency follow.")

    def test_a_number_ending_in_a_point_waits_for_the_next_word(self):
        # "was 1." may be "was 1.5 M": never shown as 1 and then changed
        call, back, start, stop = CALL, BACK, START, STOP
        shown = []
        stream = sa.Streamed(lambda kind, data: shown.append(data["text"]), [])
        for line, message in _lines(call, back, start, _delta("CAD was 703,058."),
                                          _delta("44 CAD in all"), stop):
            stream.line(line, message)
        for text in shown:
            self.assertNotRegex(text, r"703,058\.?$")
        self.assertEqual(shown[-1].strip(), "CAD was 703,058.44 CAD in all")


class CheckedFirstTest(unittest.TestCase):
    """With the covering check on, the answer's words wait for its verdict (12-03 replay:
    'Sage shows 206 supplier invoices past due' shown at 198 s, the check made it 188 at
    224 s); the opening it passes shows at once, the sentences it sends back wait for their
    repair (the gated answer)."""

    WRITTEN = ("October was {{%s#row=0.total}} CAD. Every currency is complete. "
               "USD was {{%s#row=1.total}} USD.") % (OCT["result"]["result"],
                                                     OCT["result"]["result"])

    def _run(self, flags):
        from dataclasses import dataclass, field
        from operator_api import ask_check, ask_cover

        @dataclass
        class Ran:
            final_text: str
            events: list = field(default_factory=list)
            usage: dict = field(default_factory=dict)
        shown = []
        stream = sa.Streamed(lambda kind, data: shown.append((kind, data["text"])), [])
        asker = SimpleNamespace(_cover_call=lambda _p: json.dumps({"flags": flags}))
        checking = sa.Checking(asker, "October sales?", lambda k, d: None)
        env = {ask_check.ENABLE_ENV: "cover", ask_cover.MODE_ENV: "always"}
        with mock.patch.dict("os.environ", env):
            stream.hold = ask_check.enabled() and ask_check.covering()
            checking.release = stream.release
            for line, message in _lines(CALL, BACK, START, _delta(self.WRITTEN), STOP):
                stream.line(line, message)
            before = list(shown)
            checking.hook(Ran(self.WRITTEN, [OCT], {"subtype": "success"}))
        return before, [t for k, t in shown if k == "text"]

    def test_nothing_shows_before_the_verdict_and_the_passed_opening_after_it(self):
        before, texts = self._run([{"kind": "A", "sentence": "Every currency is complete.",
                                    "why": "two currencies read", "would_settle": "count"}])
        self.assertEqual([t for k, t in before if k == "text"], [])
        # Wave 26A: read-only verification releases the full answer intact without
        # withholding or splicing flagged sentences.
        self.assertEqual(texts, [
            "October was 703,058.44 CAD. Every currency is complete. USD was 701,688.25 USD."
        ])

    def test_an_answer_the_check_passes_shows_whole_at_its_verdict(self):
        before, texts = self._run([])
        self.assertEqual([t for k, t in before if k == "text"], [])
        self.assertEqual(texts[-1].strip(),
                         "October was 703,058.44 CAD. Every currency is complete. "
                         "USD was 701,688.25 USD.")


class PhasesTest(unittest.TestCase):
    def test_ask_phases_time_the_words_that_stay_not_the_narration_before_a_read(self):
        # live 12-03: first_words_ms 1.1-3.4 s on asks whose answer came at 280-730 s, the
        # narration before a read (replaced when the next message starts) timed as words
        clock = iter(range(0, 100000, 1000))
        original = sa.run

        def fake_run(asker, session, question, history, emit, cancel, memory, **kw):
            emit("text", {"text": "Let me look at the orders."})
            emit("text", {"text": ""})             # the next message starts: replaced
            emit("text", {"text": "It was 703,058.44 CAD."})
            emit("text", {"text": "It was 703,058.44 CAD in all."})
            return sa.SimpleRun(text="It was 703,058.44 CAD.", agent_text="", unverified=[],
                                events=[OCT], seconds=1.0, stopped=False, failure=None)

        backend = SimpleNamespace(agent_ask=object(), _sessions=SessionSlots(1, available=lambda: None),
                                  _memory_turn=lambda *a: ("", None))
        backend._drain = lambda *a: AskMixin._drain(backend, *a)
        sa.run = fake_run
        try:
            with self.assertLogs("operator_api.ask", level="INFO") as logs:
                gen = sa.ask(backend, SimpleNamespace(session=None),
                             m.AskRequest(question="October?"), "c1", lambda: next(clock))
                try:
                    while True:
                        next(gen)
                except StopIteration:
                    pass
        finally:
            sa.run = original
        phases = [json.loads(r.split(":", 2)[2])["ask_phases"] for r in logs.output
                  if '"ask_phases"' in r][0]
        self.assertLess(phases["first_words_ms"], phases["answer_words_ms"])
        self.assertLess(phases["answer_words_ms"], phases["session_done_ms"])
        # timed at the answer's first words (after the clear), never the narration's
        # (the clock moves 1 s a read: the narration's own would be 1 s after first words)
        self.assertGreaterEqual(phases["answer_words_ms"] - phases["first_words_ms"], 3000)


if __name__ == "__main__":
    unittest.main()
