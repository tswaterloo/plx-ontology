"""The answer streams as written (no checker, owner 12-08: no figure is held back for a
trace), a half-written figure waits for its next word, and ``ask_phases`` times the words
that stay on screen."""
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
    def test_a_typed_figure_no_read_holds_streams_as_written(self):
        # 12-03 the stream held back a sentence with a figure no result held, then patched
        # it; with no checker the model's words stream as written, none held or taken back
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
            self.assertEqual(texts[-1].strip(), "October was 703,058.44 CAD. USD was "
                                                "812,000.00 in all. Both are from Sage.")
            # the half-written figure "812," never showed on its own
            self.assertFalse(any(t.rstrip().endswith("812,") for t in texts))

    def test_a_reference_that_does_not_resolve_says_so_in_place(self):
        call, back, start, stop = CALL, BACK, START, STOP
        shown = []
        stream = sa.Streamed(lambda kind, data: shown.append(data["text"]), [])
        for line, message in _lines(
                call, back, start, _delta("Totals by currency follow.\n"),
                _delta("CAD was {{sql://nowhere#row=0.total}} CAD.\n")):
            stream.line(line, message)
        self.assertEqual(shown[-1].strip(), "Totals by currency follow.\nCAD was "
                                            + sa.ask_refs.UNRESOLVED + " CAD.")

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

    def test_a_fenced_block_being_written_never_shows_raw(self):
        # 12-09 owner walk: "```items {..." showed while the block was still streaming
        call, back, start, stop = CALL, BACK, START, STOP
        shown = []
        stream = sa.Streamed(lambda kind, data: shown.append(data["text"]), [])
        with mock.patch.object(sa, "FLUSH_SECONDS", 0.0):
            for line, message in _lines(
                    call, back, start, _delta("Two things need you.\n"),
                    _delta("```items\n"), _delta('{"groups": [{"title": "Reply",\n'),
                    _delta('"items": []}]}\n'), stop):
                stream.line(line, message)
        self.assertTrue(shown)
        for text in shown:
            self.assertNotIn("```", text)
            self.assertNotIn('"groups"', text)
        self.assertEqual(shown[-1].strip(), "Two things need you.")
        from operator_api import ask_blocks
        # a closed block is left for the final render; text with no fence is as written
        closed = "A.\n```chart\n{}\n```\nB."
        self.assertEqual(ask_blocks.unclosed_cut(closed), closed)
        self.assertEqual(ask_blocks.unclosed_cut(closed + "\n```items\n{"), closed)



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

    def test_a_kept_page_shows_while_the_answer_works_and_every_call_is_timed(self):
        # 12-15: a page kept at 496 s was seen only with the answer at 558 s, its fix as a
        # second file; and ask_phases named only the calls over 5 s
        clock = iter(range(0, 100000, 1000))
        original = sa.run
        f = lambda n: "f_" + str(n).zfill(24)   # noqa: E731
        kept = lambda n, **more: json.dumps({"exit_code": 0, "kept": [{   # noqa: E731
            "file_id": f(n), "name": "growth.html", "kind": "html", "size": 34000 + n,
            "download_url": f"/api/instruct/files/{f(n)}",
            "artifact_url": f"/api/instruct/files/{f(n)}/artifact.html", **more}]})
        seen = []

        def fake_run(asker, session, question, history, emit, cancel, memory, **kw):
            emit("result", {"tool": "plx.shell", "error": False, "result": "{}"})
            emit("result", {"tool": "plx.shell", "error": False,
                            "result": [{"type": "text", "text": kept(1)}]})
            emit("result", {"tool": "plx.shell", "error": False,
                            "result": kept(2, version_of=f"file:{f(1)}")})
            emit("text", {"text": "It was 703,058.44 CAD."})
            timed = [{**OCT, "start_ms": 100 * i, "elapsed_ms": 50 + i} for i in range(3)]
            return sa.SimpleRun(text="It was 703,058.44 CAD.", agent_text="", unverified=[],
                                events=timed, seconds=1.0, stopped=False, failure=None)

        backend = SimpleNamespace(agent_ask=object(), _sessions=SessionSlots(1, available=lambda: None),
                                  _memory_turn=lambda *a: ("", None))
        backend._drain = lambda *a: AskMixin._drain(backend, *a)
        sa.run = fake_run
        try:
            with self.assertLogs("operator_api.ask", level="INFO") as logs:
                gen = sa.ask(backend, SimpleNamespace(session=None),
                             m.AskRequest(question="Make the growth page"), "c1",
                             lambda: next(clock))
                try:
                    while True:
                        seen.append(next(gen))
                except StopIteration:
                    pass
        finally:
            sa.run = original
        kinds = [k for k, _ in seen]
        shown = [p.documents for k, p in seen if k == "documents"]
        self.assertLess(kinds.index("documents"), kinds.index("token"), kinds)
        # the page at once, then its fix as version 2 of the same file, never a second one
        self.assertEqual([[d.download_url for d in docs] for docs in shown],
                         [[f"/api/instruct/files/{f(1)}"], [f"/api/instruct/files/{f(2)}"]])
        self.assertEqual([v.download_url for v in shown[1][0].versions],
                         [f"/api/instruct/files/{f(1)}"])
        phases = [json.loads(r.split(":", 2)[2])["ask_phases"] for r in logs.output
                  if '"ask_phases"' in r][0]
        self.assertIn("first_file_ms", phases)
        self.assertEqual([c[2:] for c in phases["calls"]], [[0, 50], [100, 51], [200, 52]])
        self.assertEqual({c[0] for c in phases["calls"]}, {OCT["name"]})


if __name__ == "__main__":
    unittest.main()
