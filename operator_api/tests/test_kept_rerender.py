"""A kept Ask answer printed again by the current host code when it is reopened
(``ask_rerender``): the raw text is kept with the answer (never its ledger), a reopen prints it
from the rows the answer kept (no read), equal to what the live path prints for the same raw
text and rows, with the same placeholders; an answer kept before this, a re-render that fails
and a reader who lost access read as they did before.

SYNTHETIC rows only. Evidence label: ``isolated-fixture``.
"""
from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from unittest import mock

from operating.agent_session import AgentRun
from operator_api import ask_refs as r
from operator_api import ask_rerender as rr
from operator_api import ask_show as show
from operator_api import simple_ask as sa
from operator_api import work_log as wl
from operator_api.tests.test_ask_show import AGAIN, C, CARD, LINES, PART, ROWS, TODAY
from operator_api.tests.test_work_log import Guard, ask, client_for
from operator_api.mock import MockBackend

LEDGER = ('```ledger\n{"asked": [{"part": "late lines", "found": '
          '["{{count(sql://cccccc)}}"]}]}\n```\n\n')
NOT_READ = AssertionError("a reopen reads nothing")


class Agent:
    """A session that read ``events`` and replied ``text``."""

    def __init__(self, text, events):
        self.text, self.events = text, events

    def run(self, prompt, host):
        return AgentRun(events=[dict(e) for e in self.events], final_text=self.text,
                        usage={"subtype": "success"})


def live(text, events, question="late lines?"):
    """(the run, its answer payload, the record noted for keeping) of the live path."""
    asker = SimpleNamespace(_host_for=lambda s: SimpleNamespace(),
                            _agent_for=lambda on: Agent(text, events))
    with mock.patch.object(sa, "warm_enabled", lambda: False):
        ran = sa.run(asker, object(), question)
    payload = sa.answer_payload(ran, question, "c-rr", 10, "b" * 24)
    return ran, payload, rr.take(payload.answer_id)


def blocks_of(payload):
    return [b.model_dump(mode="json") for b in payload.blocks]


class KeptRaw(unittest.TestCase):
    def test_the_raw_text_is_kept_without_its_ledger_and_never_in_memory(self):
        said = LEDGER + "There are {{count(sql://cccccc)}} lines: {{table(sql://cccccc)}}"
        _ran, payload, kept = live(said, [ROWS])
        self.assertEqual(kept["text"], "There are {{count(sql://cccccc)}} lines: "
                                       "{{table(sql://cccccc)}}")
        text = rr.checked(kept, payload)
        self.assertIsNotNone(text)
        for gone in ("```ledger", '"asked"', "late lines"):
            self.assertNotIn(gone, text)
        # the result its references name, as the session got it (the rows the answer read)
        self.assertEqual([e["result"]["result"] for e in kept["results"]], [C])
        self.assertEqual(kept["results"][0]["result"]["rows"], json.loads(ROWS["result"])["rows"])
        # kept beside the answer in the work log, never told to memory
        store = wl.WorkLog(None, guard=lambda: Guard())
        notes = wl.Notes(store, lambda _r: None)
        notes.memory = mock.Mock()
        reader = SimpleNamespace(key="plx:staff:ana", display_name="Ana", email="ana@plx.example",
                                 session=SimpleNamespace(canary=False, service=None))
        with mock.patch.object(wl, "MACHINE_ASK", SimpleNamespace(get=lambda: True)):
            notes.ask(reader, payload, raw=text)
        detail = store.ask_detail(reader.key, payload.answer_id)
        self.assertEqual(detail["_raw"], text)
        told = notes.memory.observe.call_args.args
        self.assertEqual(told[0], "answer")
        self.assertNotIn("_raw", told[2])
        self.assertNotIn("{{", json.dumps(told[2]))

    def test_an_answer_too_large_with_its_raw_drops_the_raw_before_any_cited_row(self):
        rows = [{"n": i, "v": "x" * 500} for i in range(2500)]
        detail = {"direct_answer": "a", "cited": [{"handle": "sql://t", "rows": rows}]}
        self.assertLess(len(json.dumps(detail)), wl.MAX_DETAIL)
        kept = json.loads(wl._kept_detail({**detail, "_raw": {"text": "a", "rows": rows}}))
        self.assertNotIn("_raw", kept)
        self.assertEqual(len(kept["cited"][0]["rows"]), 2500)
        small = json.loads(wl._kept_detail({"direct_answer": "a", "_raw": {"text": "a"}}))
        self.assertIn("_raw", small)

    def test_a_text_changed_after_its_render_keeps_no_raw(self):
        _ran, payload, kept = live("{{count(sql://cccccc)}} lines.", [ROWS])
        changed = payload.model_copy(update={"direct_answer": "I couldn't save that. "
                                                               + payload.direct_answer})
        with self.assertLogs("operator_api.ask_rerender", "INFO"):
            self.assertIsNone(rr.checked(kept, changed))
        self.assertIsNone(rr.checked(None, payload))


class LiveEquality(unittest.TestCase):
    """The re-render is the live render: the same raw text and rows print the same text,
    a table read again and a record card from the blocks the answer printed (no read)."""

    SAID = (LEDGER + "Line {{sql://a1b2c3[po_number=PO100001, line=2].ordered_qty}} is due; "
            "it was asked {{days(sql://a1b2c3#row=0.requested_date, today)}} days ago. "
            "The late ones are in {{table(sql://a1b2c3; po_number, customer, days_late)}} "
            "and the open POs {{table(sql://cccccc; po_number, total)}}.\n\n"
            "The second: {{record(sql://cccccc[po_number=P2])}}\n\nThat is all.")

    def test_the_re_render_equals_the_live_print_and_its_placeholders(self):
        with mock.patch.object(show.Blocks, "refusal", lambda self: None), \
                mock.patch("operator_api.insights.read_sql", return_value=AGAIN), \
                mock.patch.object(show.Blocks, "_read_card", lambda self, h: CARD):
            ran, payload, kept = live(self.SAID, [LINES, PART])
        self.assertEqual(ran.text.strip(), payload.direct_answer)
        self.assertIn("read again just now", payload.direct_answer)
        self.assertIn("| Purchase order | P2 |", payload.direct_answer)
        kept = json.loads(rr.checked(kept, payload))
        with mock.patch("operator_api.insights.read_sql", side_effect=NOT_READ), \
                mock.patch("operator_api.record_summary.summary", side_effect=NOT_READ):
            again, bad = rr.printed(kept, blocks_of(payload))
        self.assertEqual(bad, [])
        self.assertEqual(again, payload.direct_answer)
        self.assertEqual(show.placeholders(again), show.placeholders(payload.direct_answer))
        # the day it was printed on is the one read again (``days(..., today)``)
        later = dict(kept, today="2027-01-05")
        self.assertNotEqual(rr.printed(later, blocks_of(payload))[0], again)

    def test_each_block_s_markdown_is_its_payload_s(self):
        printer = show.Blocks()
        got = r.render("{{table(sql://cccccc; po_number, supplier)}} and "
                       "{{table(sql://cccccc[po_number=PO777777]; supplier)}}", [ROWS],
                       today=TODAY, blocks=printer)
        for (md, payload) in [printer._done[k] for k in printer.printed()]:
            self.assertEqual(show.markdown(payload), md)
        self.assertEqual(len(got.blocks), 2)


class Reopened(unittest.TestCase):
    SAID = ("The late ones are {{table(sql://cccccc; po_number, supplier)}} and the first is "
            "{{sql://cccccc[po_number=PO100001].supplier}}.")

    def setUp(self):
        self.backend = MockBackend()
        self.backend.work_log = wl.WorkLog(None, guard=lambda: Guard())
        self.ana = client_for(self.backend, "staff:ana")

    def asked(self, said, events, *, after=None):
        """One answer through the app: the mock's answer carrying the live path's text and
        blocks (``after``: a step that changes the payload after it is printed)."""
        original = self.backend.ask

        def answered(reader, request):
            for event, payload in original(reader, request):
                if event == "answer":
                    asker = SimpleNamespace(_host_for=lambda s: SimpleNamespace(),
                                            _agent_for=lambda on: Agent(said, events))
                    with mock.patch.object(sa, "warm_enabled", lambda: False):
                        ran = sa.run(asker, object(), request.question)
                    got = sa.answer_payload(ran, request.question, payload.conversation_id,
                                            10, payload.answer_id)
                    payload = payload.model_copy(update={
                        "direct_answer": got.direct_answer, "blocks": got.blocks})
                    payload = after(payload) if after else payload
                yield event, payload
        with mock.patch.object(self.backend, "ask", answered):
            return ask(self.ana, "which lines are late")

    def turn(self, first, withheld=None):
        thread = f"/api/work-log/threads/ask:{first['conversation_id']}"
        with mock.patch.object(self.backend, "ask_withheld",
                               lambda *_a, **_k: withheld), \
                mock.patch("operator_api.insights.read_sql", side_effect=NOT_READ), \
                mock.patch("operator_api.record_summary.summary", side_effect=NOT_READ):
            got = self.ana.get(thread)
            self.assertIn("resume", got.json(), (got.status_code, got.text[:3000]))
            return got.json()["resume"]["turns"][0]

    def test_a_reopen_prints_with_the_current_code_from_the_kept_rows(self):
        # the host of then printed a table referenced mid-sentence where it stood, splitting
        # the sentence; the host now says "the table below" and prints it after the paragraph
        with mock.patch.object(r, "_in_sentence", lambda after: False):
            first = self.asked(self.SAID, [ROWS])
        old = first["direct_answer"]
        self.assertNotIn(r.BLOCK_POINTER["table"], old)
        self.assertTrue(old.startswith("The late ones are\n\n"), old)
        turn = self.turn(first)
        now = turn["answer"]["direct_answer"]
        self.assertTrue(now.startswith("The late ones are the table below and the first is "
                                       "Zeta.\n\n"), now)
        self.assertIn("| PO777777 | Quill Ltd |", now)
        # what the live path prints now for the same raw text and rows
        live_now = r.render(self.SAID, [ROWS], today=TODAY, blocks=show.Blocks()).text.strip()
        self.assertEqual(now, live_now)
        self.assertEqual(show.placeholders(now), show.placeholders(live_now))
        # the raw text is never shown
        self.assertNotIn("_raw", turn["answer"])
        self.assertNotIn("{{", json.dumps(turn))

    def test_an_answer_kept_without_raw_text_shows_its_old_print(self):
        first = ask(self.ana, "which lines are late")      # the mock's own answer: no raw
        self.assertEqual(self.turn(first)["answer"]["direct_answer"], first["direct_answer"])
        # nor one whose text a later step changed (not kept: it would not print again)
        changed = self.asked(self.SAID, [ROWS], after=lambda p: p.model_copy(update={
            "direct_answer": "Noted. " + p.direct_answer}))
        self.assertEqual(self.turn(changed)["answer"]["direct_answer"],
                         changed["direct_answer"])

    def test_a_re_render_that_fails_falls_back_to_the_old_print(self):
        with mock.patch.object(r, "_in_sentence", lambda after: False):
            first = self.asked(self.SAID, [ROWS])
        with mock.patch.object(rr, "printed", side_effect=RuntimeError("broken")), \
                self.assertLogs("operator_api.ask_rerender", "WARNING") as logs:
            turn = self.turn(first)
        self.assertEqual(turn["answer"]["direct_answer"], first["direct_answer"])
        self.assertNotIn("_raw", turn["answer"])
        self.assertIn("fallback", logs.output[0])

    def test_a_reader_who_lost_access_gets_the_reopen_path_s_withholding(self):
        from operator_api import ask_reopen as ar
        first = self.asked(self.SAID, [ROWS])
        with mock.patch.object(rr, "reopened", side_effect=AssertionError("not opened")):
            turn = self.turn(first, withheld="withheld")
        self.assertEqual((turn["answer"], turn["withheld"]), (None, ar.SOURCE_CLOSED))
        self.assertNotIn("Zeta", json.dumps(turn))
        self.assertNotIn("{{", json.dumps(turn))


class ReopenedUnit(unittest.TestCase):
    """``reopened`` on a kept answer: printed again, or as it was (logged), never raising."""

    def kept(self, said, events):
        _ran, payload, kept = live(said, events)
        answer = {**payload.model_dump(mode="json"), rr.KEY: rr.checked(kept, payload)}
        self.assertIsNotNone(answer[rr.KEY])
        return answer, payload

    def test_reopening_keeps_the_authored_identifier_beside_a_printed_count(self):
        answer, payload = self.kept("SIGNAL_BAND: {{count(sql://cccccc)}} rows.", [ROWS])
        self.assertEqual(payload.direct_answer, "SIGNAL_BAND: 2 rows.")
        answer["direct_answer"] = "old print"  # a fallback must not pass this check
        rr.reopened(answer)
        self.assertEqual(answer["direct_answer"], "SIGNAL_BAND: 2 rows.")
        self.assertNotIn(rr.KEY, answer)

    def test_a_reference_that_no_longer_resolves_or_a_broken_record_falls_back(self):
        answer, payload = self.kept("{{count(sql://cccccc)}} lines.", [ROWS])
        record = json.loads(answer[rr.KEY])
        for name, raw in (("no result", json.dumps({**record, "results": []})),
                          ("not json", "{"), ("other version", json.dumps({**record, "v": 0}))):
            with self.subTest(name):
                got = {**answer, "direct_answer": "as printed", rr.KEY: raw}
                with self.assertLogs("operator_api.ask_rerender", "WARNING"):
                    rr.reopened(got)
                self.assertEqual(got["direct_answer"], "as printed")
                self.assertNotIn(rr.KEY, got)

    def test_placeholders_of_a_re_rendered_answer_are_the_live_ones(self):
        said = "Late: {{table(sql://cccccc; po_number, supplier)}} Start with PO100001."
        answer, payload = self.kept(said, [ROWS])
        rr.reopened(answer)
        self.assertEqual(answer["direct_answer"], payload.direct_answer)
        self.assertEqual(show.placeholders(answer["direct_answer"]),
                         f"Late:\n\n[{show.HOST_MARK} all 2 rows]\n\nStart with PO100001.")


if __name__ == "__main__":
    unittest.main()
