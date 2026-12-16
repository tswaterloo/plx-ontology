"""An analyst's care, given as context and capabilities, never as a method (12-08): the
prompt says people act on these answers and figures can be checked against the systems'
books; ``plx.history`` shows earlier answers to similar questions (only what this reader may
see now); ``plx.checking`` lets the answer show at once, marked as being checked, while the
same session checks it, and the answer ends checked, corrected or said unfinished.
Injected sessions and in-memory stores only (isolated-fixture): no model is called."""

from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

from operating.agent_session import AgentRun
from operating.saved_tiles import TileStore
from operator_api import ask_answer_cache, ask_checking as ck, ask_history as ah
from operator_api import feedback as fb, simple_ask as sa, work_log as wl
from operator_api.tests.test_feedback import Guard

RID = "sql://0123456789abcdef0123"
GL = "sql://fedcba9876543210fedc"


def sql_event(rid, cells, columns=("currency", "total")):
    return {"type": "tool_call", "name": "plx.sql", "is_error": False,
            "arguments": {"sql": "SELECT 1"},
            "result": {"result": rid, "columns": list(columns),
                       "rows": [{"cite": f"{rid}#row={i}", "cells": c}
                                for i, c in enumerate(cells)],
                       "as_of": "2026-12-08T12:00:00+00:00"}}


INVOICES = sql_event(RID, [["CAD", "818123.45"]])
LEDGER = sql_event(GL, [["CAD", "1070456.78"]])


def start():
    return {"type": "stream_event", "event": {"type": "message_start"}}


def delta(text):
    return {"type": "stream_event", "event": {"type": "content_block_delta",
                                              "delta": {"type": "text_delta", "text": text}}}


def block_start(name):
    return {"type": "stream_event", "event": {"type": "content_block_start",
                                              "content_block": {"type": "tool_use",
                                                                "name": name}}}


def use(uid, name, args):
    return {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": uid, "name": name, "input": args}]}}


def result(uid, value):
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": uid, "content": json.dumps(value)}]}}


def read(uid, event):
    """One plx.sql read as the stream carries it: the call, then its result."""
    return [block_start("mcp__plx__plx_sql"), use(uid, "mcp__plx__plx_sql", event["arguments"]),
            result(uid, event["result"])]


def check(uid, args):
    # the tool's own result: the gate takes the model's step line off before the tool
    # (``agent_session.without_intent``); the stream carries the call as the model wrote it
    return [block_start("mcp__plx__plx_checking"), use(uid, "mcp__plx__plx_checking", args),
            result(uid, ck.call({k: v for k, v in args.items() if k != "intent"}))]


class Session:
    """A Claude Code session stand-in: it streams ``lines`` through the run's ``on_line``
    and ends with ``final`` as its last message."""

    def __init__(self, on_line, lines, events, final, subtype="success"):
        self.local_tools: dict = {}
        self.on_line, self.lines, self.events, self.final = on_line, lines, events, final
        self.subtype = subtype

    def run(self, prompt, host):
        for message in self.lines:
            self.on_line(json.dumps(message))
        return AgentRun(events=list(self.events), final_text=self.final,
                        usage={"subtype": self.subtype})


def run_with(lines, events, final, subtype="success"):
    shown: list = []
    asker = SimpleNamespace(_host_for=lambda s: SimpleNamespace(close=lambda: None),
                            _agent_for=lambda on: Session(on, lines, events, final, subtype))
    with mock.patch.object(sa, "FLUSH_SECONDS", 0.0):
        ran = sa.run(asker, object(), "What was revenue in November?", [],
                     emit=lambda kind, data: shown.append((kind, dict(data))),
                     tools=[ck.tool()], cache=None)
    return ran, shown


ANSWER = "November revenue was {{%s#row=0.total}} CAD." % RID
CHECK_EVENT = {"type": "tool_call", "name": "plx.checking", "is_error": False,
               "result": {"ok": True}}


class QuickThenChecked(unittest.TestCase):
    def test_the_answer_shows_at_once_marked_checking_and_ends_checked(self):
        lines = [start(), *read("t1", INVOICES), start(), delta(ANSWER),
                 *check("t2", {"against": "Sage GL sales"}),
                 start(), delta("Reading the GL to compare."), *read("t3", LEDGER),
                 start(), delta("The GL shows a higher figure; the gap is credit notes."),
                 *check("t4", {"against": "Sage GL sales", "holds": True}),
                 start(), delta("The GL agrees once credit notes are netted.")]
        events = [INVOICES, {**CHECK_EVENT, "arguments": {"against": "Sage GL sales"}},
                  LEDGER, {**CHECK_EVENT, "arguments": {"against": "Sage GL sales",
                                                        "holds": True}}]
        ran, shown = run_with(lines, events, "The GL agrees once credit notes are netted.")
        kinds = [k for k, _ in shown]
        first = kinds.index("checking")
        # the answer the session had, printed, the moment it started checking
        self.assertEqual(shown[first][1], {"text": "November revenue was 818,123.45 CAD.",
                                           "against": "Sage GL sales"})
        # the checking reads' narration never replaced it on screen
        for kind, data in shown[first + 1:]:
            if kind == "text":
                # the answer while it is checked; once held, the last message replaces it
                self.assertIn(data["text"].split("\n")[0], (
                    "November revenue was 818,123.45 CAD.",
                    "The GL agrees once credit notes are netted."), data)
            self.assertNotIn("Reading the GL to compare", data.get("text", "")
                             if kind == "text" else "")
        # it held: the session's last message is the answer
        self.assertEqual(ran.text, "The GL agrees once credit notes are netted.")
        self.assertEqual(ran.checked, {"against": "Sage GL sales", "why": None,
                                       "state": "checked"})
        payload = sa.answer_payload(ran, "q", "c1", 5, "a" * 24)
        self.assertEqual((payload.checked.state, payload.checked.against),
                         ("checked", "Sage GL sales"))
        # a checked answer may be kept by the answer cache (plx.checking reads nothing)
        self.assertNotEqual(ask_answer_cache.extract_sources(ran)[1], "check_not_finished")
        self.assertNotEqual(ask_answer_cache.extract_sources(ran)[1],
                            "non_read_tool:plx.checking")

    def test_a_check_carrying_the_models_step_line_is_kept_through_the_stream(self):
        # 12-15 review: every tool asks the model for a step line (``agent_session.INTENT_ARG``);
        # the stream reader passed it to plx.checking, which refused "unknown argument(s):
        # intent", and every check was dropped (settle: final, unchecked)
        said = {"intent": "Checking November revenue against the GL"}
        lines = [start(), *read("t1", INVOICES), start(), delta(ANSWER),
                 *check("t2", {"against": "Sage GL sales", **said}),
                 start(), delta("Reading the GL to compare."), *read("t3", LEDGER),
                 start(), delta("The GL agrees once credit notes are netted."),
                 *check("t4", {"against": "Sage GL sales", "holds": True, **said})]
        events = [INVOICES, {**CHECK_EVENT, "arguments": {"against": "Sage GL sales"}},
                  LEDGER, {**CHECK_EVENT, "arguments": {"against": "Sage GL sales",
                                                        "holds": True}}]
        ran, shown = run_with(lines, events, "The GL agrees once credit notes are netted.")
        self.assertIn("checking", [k for k, _ in shown])
        self.assertEqual(ran.checked, {"against": "Sage GL sales", "why": None,
                                       "state": "checked"})
        # the step line reaches the progress, never a tool's arguments
        calls = [d for k, d in shown if k == "call"]
        self.assertTrue(all("intent" not in (d.get("input") or {}) for d in calls))
        self.assertIn("Checking November revenue against the GL", [d.get("intent") for d in calls])

    def test_a_progress_line_written_at_the_check_start_is_never_in_the_final_answer(self):
        # 12-09 (chats 3a8624c18ac8def3, 7884253733c5b798): the model called plx.checking in
        # a message holding only its progress line, worked on, and held; its last message
        # was the whole answer. The line was joined in front of it.
        line = "Building the file now. The ranking is checked, so next comes the workbook."
        lines = [start(), *read("t1", INVOICES), start(), delta(line),
                 *check("t2", {"against": "Sage GL sales"}), start(), *read("t3", LEDGER),
                 start(), *check("t4", {"against": "Sage GL sales", "holds": True}),
                 start(), delta(ANSWER)]
        ran, shown = run_with(lines, [INVOICES, LEDGER], ANSWER)
        self.assertEqual(ran.text, "November revenue was 818,123.45 CAD.")
        self.assertEqual(ran.checked["state"], "checked")
        self.assertNotIn("Building the file", ran.text)
        texts = [d["text"] for k, d in shown if k == "text"]
        self.assertEqual(texts[-1].strip(), "November revenue was 818,123.45 CAD.")

    def test_a_check_that_does_not_hold_replaces_the_answer_and_says_why(self):
        corrected = "November revenue was {{%s#row=0.total}} CAD on the GL." % GL
        lines = [start(), *read("t1", INVOICES), start(), delta(ANSWER),
                 *check("t2", {"against": "Sage GL sales"}), start(), *read("t3", LEDGER),
                 start(), *check("t4", {"against": "Sage GL sales", "holds": False,
                                        "why": "the invoices net out credit notes the GL "
                                               "never posted"}),
                 start(), delta(corrected)]
        ran, shown = run_with(lines, [INVOICES, LEDGER], corrected)
        self.assertEqual(ran.text, "November revenue was 1,070,456.78 CAD on the GL.")
        self.assertEqual(ran.checked["state"], "corrected")
        self.assertEqual(ran.checked["before"], "November revenue was 818,123.45 CAD.")
        self.assertIn("credit notes", ran.checked["why"])
        texts = [d["text"] for k, d in shown if k == "text"]
        self.assertEqual(texts[-1].strip(), "November revenue was 1,070,456.78 CAD on the GL.")

    def test_a_check_left_unfinished_is_said_and_never_cached(self):
        lines = [start(), *read("t1", INVOICES), start(), delta(ANSWER),
                 *check("t2", {"against": "Sage GL sales"}), start(), *read("t3", LEDGER)]
        # the session ended its turn with the check started and no result of it
        ran, _ = run_with(lines, [INVOICES, LEDGER], "")
        self.assertEqual(ran.text, "November revenue was 818,123.45 CAD.")
        self.assertEqual(ran.checked["state"], "unfinished")
        self.assertEqual(ask_answer_cache.extract_sources(ran), (None, "check_not_finished"))

    def test_arguments_out_of_contract_are_refused_and_change_nothing(self):
        for args in ({}, {"against": " "}, {"against": "GL", "holds": "yes"},
                     {"against": "GL", "holds": False}, {"against": "GL", "extra": 1},
                     {"against": "x" * (ck.MAX_AGAINST + 1)}, None):
            with self.subTest(args=args):
                self.assertFalse(ck.call(args)["ok"] if isinstance(args, dict)
                                 else ck.refused(args) is None)
        # a refused call is ignored; the last message answers as before
        self.assertEqual(ck.settle([({"against": "GL", "holds": "yes"}, "A.")], "B."),
                         ("B.", None))
        # no call: the last message, unchecked
        self.assertEqual(ck.settle([], "B."), ("B.", None))
        # a result with no start of its own is about the words it was called after
        self.assertEqual(ck.settle([({"against": "GL", "holds": True}, "A.")], ""),
                         ("A.", {"against": "GL", "why": None, "state": "checked"}))
        self.assertEqual(ck.settle([({"against": "GL", "holds": True}, "Progress.")], "B.")[0],
                         "B.")
        # did not hold and nothing rewritten: the answer stays, said as doubted with why
        text, got = ck.settle([({"against": "GL"}, "A."),
                               ({"against": "GL", "holds": False, "why": "off by 25%"}, "")],
                              "")
        self.assertEqual((text, got["state"], got["why"]), ("A.", "doubted", "off by 25%"))

    def test_the_prompt_states_care_and_the_capabilities_not_a_method(self):
        prompt = sa.system_prompt()
        self.assertIn(sa.CARE_LINE, prompt)
        self.assertIn(ah.PROMPT_LINE, prompt)
        self.assertIn(ck.PROMPT_LINE, prompt)
        self.assertIn("run at the same time", sa.TOOLS_LINE)
        # a draft, job or assistant session has neither tool, so is not told of them
        other = sa.system_prompt(blocks=False)
        self.assertNotIn(ah.PROMPT_LINE, other)
        self.assertNotIn(ck.PROMPT_LINE, other)
        self.assertIn(sa.CARE_LINE, other)
        self.assertNotIn(sa.CARE_TOOLS_LINE, other)
        self.assertIn(sa.CARE_LINE + " " + sa.CARE_TOOLS_LINE, prompt)
        names = [t.spec["name"] for t in sa.ask_tools(SimpleNamespace(), reader("staff:ana"))]
        self.assertIn(ah.NAME, names)
        self.assertIn(ck.NAME, names)


def reader(key, name="Ana", **session):
    held = {"view_as": False, "canary": False, "identities": (), "principals": (key,),
            "subject_oid": None, **session}
    return SimpleNamespace(key=key, display_name=name, email=None,
                           session=SimpleNamespace(**held))


def kept(question, text, handle="sage:oeinvh/1", answer_id=None, working=()):
    return {"answer_id": answer_id or f"a{abs(hash(question + text)) % 10 ** 12:012d}",
            "conversation_id": "c" + (answer_id or "x"), "question": question,
            "outcome": "answered", "direct_answer": text, "working": list(working),
            "cited": [{"about": "invoices", "query": "SELECT sum(total) FROM sales_invoices",
                       "records": 1, "columns": [], "rows": [],
                       "as_of": "2026-12-01T00:00:00Z"}],
            "evidence": [{"handle": handle}], "freshness": {"as_of": "2026-12-01T00:00:00Z"}}


class Backend(SimpleNamespace):
    """The decision a reopened turn uses, as the fixture's: a handle in ``closed`` is a
    source no longer open to that reader."""

    def ask_withheld(self, who, handles, *, answer=None, rechecked=None, budget=None):
        if any(h in self.closed.get(who.key, ()) for h in handles):
            return "A source of this answer is no longer open to you."
        return None


class History(unittest.TestCase):
    def setUp(self):
        guard = mock.patch.object(fb, "exclusion", lambda: Guard())
        guard.start()
        self.addCleanup(guard.stop)
        self.owner = mock.patch.object(fb, "owner_open",
                                       lambda s: getattr(s, "owner", False))
        self.owner.start()
        self.addCleanup(self.owner.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = wl.WorkLog(None, guard=lambda: Guard())
        self.addCleanup(self.log.close)
        self.backend = Backend(work_log=self.log, data_dir=Path(self.tmp.name), closed={})
        self.ana, self.ben = reader("staff:ana"), reader("staff:ben", "Ben")
        self.boss = reader("staff:owner", "Vince", owner=True)

    def keep(self, who, answer):
        seq = self.log.record(who, kind="ask", verb="asked", title=answer["question"],
                              thread=f"ask:{answer['conversation_id']}", source="ask",
                              source_id=answer["answer_id"], detail=answer,
                              once=f"ask:{answer['answer_id']}")
        self.assertIsNotNone(seq)

    def call(self, who, **args):
        return ah.tool(self.backend, who).call(args)

    def test_a_reader_sees_their_own_earlier_answers_with_figures_and_queries(self):
        self.keep(self.ana, kept("What was revenue in November?", "November revenue was "
                                 "1,070,000 CAD, up 9% on October.", answer_id="n1",
                                 working=["1,070,000 = sum(total), from invoices"]))
        self.keep(self.ana, kept("Open POs for Croda?", "Three are open.", answer_id="p1"))
        self.keep(self.ben, kept("November revenue please", "Ben's figure.", answer_id="b1"))
        got = self.call(self.ana, query="november revenue")
        self.assertTrue(got["ok"], got)
        self.assertEqual([e["question"] for e in got["earlier"]],
                         ["What was revenue in November?"])
        first = got["earlier"][0]
        # every page says what an earlier answer is: a dated finding of its own reads
        self.assertEqual(got["what_these_are"], ah.WHAT_THESE_ARE)
        self.assertEqual(first["asked_by"], "this person")
        self.assertIn("up 9% on October", first["answer"])
        self.assertEqual(first["figures_worked_out"], 1)
        # its id opens it with every figure worked out for it
        one = self.call(self.ana, id=first["id"])
        self.assertEqual([e["figures"] for e in one["earlier"]],
                         [["1,070,000 = sum(total), from invoices"]])
        self.assertEqual(first["queries"][0]["query"], "SELECT sum(total) FROM sales_invoices")
        self.assertIsNotNone(first["asked_at"])
        # another person's answers are theirs: never in ana's history, nor by their id
        self.assertNotIn("Ben's figure.", json.dumps(got))
        self.assertEqual(self.call(self.ana, id="b1")["earlier"], [])

    def test_an_answer_kept_from_a_tainted_session_taints_the_session_reading_it(self):
        # operating.taint carried across agents: the answer route keeps the mark
        # (``Notes.ask``), and a later session (the owner's) reading it is tainted by it
        from operating import taint
        notes = wl.Notes(self.log, mailbox=lambda r: None)
        notes.ask(self.ana, kept("What did the supplier ask?", "They asked for a new "
                                 "price list.", answer_id="t1"),
                  untrusted_by=["plx.open: graph-mail"])
        notes.ask(self.ana, kept("Open POs for Croda?", "Three are open.", answer_id="p1"))
        for query, tainted in (("supplier", True), ("croda", False)):
            got = self.call(self.boss, query=query)
            self.assertEqual(len(got["earlier"]), 1, got)
            later = taint.Taint(None, hosts=())
            later.observe("plx.history", {"content": [{"type": "text",
                                                       "text": json.dumps(got)}]})
            self.assertEqual(later.tainted, tainted, query)

    def test_the_owner_reads_everyones_said_with_who_asked(self):
        self.keep(self.ana, kept("Revenue in November?", "Ana's answer.", answer_id="n1"))
        self.keep(self.ben, kept("November revenue please", "Ben's answer.", answer_id="b1"))
        got = self.call(self.boss, query="november")
        self.assertEqual(sorted(e["asked_by"] for e in got["earlier"]), ["Ana", "Ben"])

    def test_an_answer_whose_source_is_closed_now_is_withheld_and_counted(self):
        self.keep(self.ana, kept("Revenue in November?", "Kept answer.", answer_id="n1",
                                 handle="sage:oeinvh/closed"))
        self.keep(self.ana, kept("Revenue in October?", "Open answer.", answer_id="o1"))
        self.backend.closed = {"staff:ana": {"sage:oeinvh/closed"}}
        got = self.call(self.ana, query="revenue")
        self.assertEqual([e["answer"] for e in got["earlier"]], ["Open answer."])
        self.assertEqual(got["withheld"], [{"why": "A source of this answer is no longer "
                                                  "open to you.", "count": 1}])
        self.assertNotIn("Kept answer.", json.dumps(got))

    def test_an_undecidable_answer_is_withheld_never_shown(self):
        self.keep(self.ana, kept("Revenue in November?", "Kept answer.", answer_id="n1"))

        def broken(*a, **k):
            raise RuntimeError("store down")
        self.backend.ask_withheld = broken
        got = self.call(self.ana, query="revenue")
        self.assertEqual(got["earlier"], [])
        self.assertEqual(got["withheld"][0]["count"], 1)

    def test_someone_elses_session_and_an_undecided_exclusion_read_nothing(self):
        self.keep(self.ana, kept("Revenue in November?", "Kept answer.", answer_id="n1"))
        viewing = reader("staff:ana", view_as=True)
        self.assertEqual(self.call(viewing, query="revenue")["error"], "not_own_session")
        canary = reader("staff:ana", canary=True)
        self.assertEqual(self.call(canary, query="revenue")["error"], "not_own_session")
        with mock.patch.object(fb, "exclusion", lambda: None):
            got = self.call(self.ana, query="revenue")
        self.assertEqual(got["error"], "undecided")
        self.assertEqual(self.call(self.ana, query="revenue", bogus=1)["error"], "refused")
        self.assertEqual(self.call(self.ana, offset=-1)["error"], "refused")

    def test_a_mention_of_an_excluded_persons_address_is_kept_in_the_session(self):
        self.keep(self.ana, kept("Who chased the November invoices?",
                                 "ok.person@plx.example chased them.", answer_id="n1"))
        tiles = TileStore(self.tmp.name)
        tiles.add("staff:ana", "Who chased invoices?", "home")
        tid = tiles.owned("staff:ana")[0]["id"]
        # seeing a tile asks nothing (owner 12-09, c2dcdabe0d): the person asks it, then the
        # run pins its answer
        self.assertTrue(tiles.ask("staff:ana", "oid-ana", tid, "Who chased invoices?",
                                  "added"))
        self.assertTrue(tiles.pin("staff:ana", tid, answer=kept("Who chased invoices?",
                                                "excluded.person@plx.example chased them.",
                                                answer_id="t1"),
                  marks=None, door_mark="d1", as_of=None))
        got = self.call(self.ana, query="chased")
        said = json.dumps(got)
        # A mention is not their data; the exclusion
        # only keeps their own mail out of tuning, eval and learning
        self.assertIn("excluded.person@plx.example", said)
        self.assertIn("ok.person@plx.example", said)
        self.assertEqual(sorted(e["source"] for e in got["earlier"]), ["chat", "tile"])

    def test_every_match_is_reachable_by_paging_once_each(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                log = wl.WorkLog(None, guard=lambda: Guard())
                self.addCleanup(log.close)
                self.backend.work_log, self.log = log, log
                for i in range(n):
                    self.keep(self.ana, kept(f"Revenue question {i}", f"Answer {i}.",
                                             answer_id=f"r{n}-{i}"))
                seen, offset, pages = [], 0, 0
                started = time.monotonic()
                while offset is not None:
                    got = self.call(self.ana, query="revenue", offset=offset)
                    self.assertTrue(got["ok"], got)
                    self.assertEqual(got["matched"], n)
                    seen += [e["answer"] for e in got["earlier"]]
                    offset, pages = got["next_offset"], pages + 1
                    self.assertLess(pages, n + 2)
                self.assertEqual(sorted(seen), sorted(f"Answer {i}." for i in range(n)))
                self.assertEqual(len(seen), len(set(seen)))
                self.assertEqual(seen[0], f"Answer {n - 1}.")   # newest first
                self.assertLess(time.monotonic() - started, 10.0)

    def test_most_words_rank_first(self):
        self.keep(self.ana, kept("Revenue in November?", "A.", answer_id="x1"))
        self.keep(self.ana, kept("Revenue in October?", "B.", answer_id="x2"))
        got = self.call(self.ana, query="november revenue")
        self.assertEqual([e["answer"] for e in got["earlier"]], ["A.", "B."])


if __name__ == "__main__":
    unittest.main()
