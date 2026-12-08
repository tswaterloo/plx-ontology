"""The answer's ledger (``operator_api.ask_ledger``): the Ask's session lists, before its
prose, each part the question asks for and the facts its reads found for it; the host takes
the block out of the answer (and the stream) and, with no model call and nothing sent back,
says in the answer's check what was found but not stated and any form the ledger recorded
that the answer does not keep. No ledger, or a broken one: the answer goes out as written
and the check says coverage was not recorded. Synthetic fixtures and injected transports
only."""
from __future__ import annotations

import json
import re
import unittest
from types import SimpleNamespace

from operator_api import ask_ledger as al
from operator_api import simple_ask as sa
from operating.agent_session import AgentRun

RID = "sql://0123456789abcdef0123"


def sql(rows, columns, rid=RID):
    return {"type": "tool_call", "name": "plx.sql", "is_error": False,
            "arguments": {"sql": "SELECT 1"},
            "result": {"result": rid, "columns": list(columns),
                       "rows": [{"cite": f"{rid}#row={i}", "cells": c}
                                for i, c in enumerate(rows)],
                       "as_of": "2026-11-17T22:00:00+00:00"}}


TOTALS = sql([["CAD", "703058.44", "120"], ["USD", "701688.25", "98"]],
             ("currency", "total", "n"))


def ledger(parts, form=None):
    body = {"asked": parts, **({"form": form} if form is not None else {})}
    return "```ledger\n" + json.dumps(body, indent=1) + "\n```\n\n"


def ask(reply, events=(TOTALS,), question="October totals by currency?"):
    """One Ask through ``simple_ask.run`` on an injected session that replies ``reply``."""
    class Agent:
        def run(self, prompt, host):
            return AgentRun(events=[dict(e) for e in events], final_text=reply,
                            usage={"subtype": "success"})
    asker = SimpleNamespace(_host_for=lambda s: SimpleNamespace(close=lambda: None),
                            _agent_for=lambda on: Agent())
    return sa.run(asker, object(), question, [])


class ParseTest(unittest.TestCase):
    def test_a_ledger_is_read_and_taken_out_of_the_answer(self):
        text = ledger([{"part": "the CAD total", "found": ["{{%s#row=0.total}}" % RID]},
                       {"part": "who signed off", "found": [],
                        "not_found": "no approval in the mail read"}],
                      {"says": "short", "most_words": 80, "table": True}) + "It was big."
        out, got = al.take(text)
        self.assertEqual(out, "It was big.")
        self.assertEqual(got.status, al.RECORDED)
        self.assertEqual([(p.part, p.found, p.not_found) for p in got.parts],
                         [("the CAD total", ["{{%s#row=0.total}}" % RID], None),
                          ("who signed off", [], "no approval in the mail read")])
        self.assertEqual((got.form.says, got.form.most_words, got.form.table, got.form.file),
                         ("short", 80, True, False))
        # on one line, after the prose too, and two blocks: every one is taken and read
        one = ('Intro.\n```ledger {"asked":[{"part":"a","found":["1"]}]}```\nBody.\n'
               '```ledger\n{"asked":[{"part":"b","found":[2]}]}\n```')
        out, got = al.take(one)
        self.assertEqual(out, "Intro.\nBody.")
        self.assertEqual([(p.part, p.found) for p in got.parts], [("a", ["1"]), ("b", ["2"])])

    def test_a_missing_or_broken_ledger_says_not_recorded(self):
        prose = "It was 703,058.44 CAD."
        out, got = al.take(prose)
        self.assertEqual((out, got.status), (prose, al.NOT_RECORDED))
        cases = {
            # JSON that reads but is no ledger (a fact that is no value, nothing asked):
            # the JSON is certainly the ledger's, so it goes
            ledger([{"part": "a", "found": [{"x": 1}]}]) + prose: (al.UNREADABLE, prose),
            ledger([]) + prose: (al.UNREADABLE, prose),
            # left open: its JSON reads, and the words after it stay
            "```ledger\n" + json.dumps({"asked": [{"part": "a", "found": ["x"]}]})
            + "\n\n" + prose: (al.RECORDED, prose),
        }
        for text in ("```ledger\n{\"asked\": [ {\"part\": \"a\",}\n```\n\n" + prose,
                     "```ledger\n{\"asked\": [ {\"part\":\n\n" + prose):
            cases[text] = (al.UNREADABLE, text)   # JSON that does not read: kept as written
        for text, (status, kept) in cases.items():
            out, got = al.take(text)
            self.assertEqual(out, kept, text)
            self.assertEqual(got.status, status, text)
            covered = al.check(got, answer=out, said=out, events=[TOTALS])
            if status != al.RECORDED:
                self.assertTrue(covered.line.startswith("Coverage not recorded"), covered.line)
                self.assertEqual(covered.payload()["not_stated"], [])
        self.assertEqual(al.check(al.take(prose)[1], answer=prose, said=prose,
                                  events=[TOTALS]).line,
                         "Coverage not recorded: the answer listed no parts of the question "
                         "to check.")


J = json.dumps({"asked": [{"part": "p", "found": ["x"]}]})
B = '{"asked": [ {"part":'
# the reviews' repros: (written, the answer's text) for ledgers whose JSON reads; a ledger
# whose JSON does not read is kept byte for byte (its text, ends trimmed, as every answer)
READABLE = [
    ("```ledger\n" + J + "\nThe answer is 5.\n```sql\nq\n```\nafter",
     "The answer is 5.\n```sql\nq\n```\nafter"),
    ("```ledger\n" + J + " The answer is 5.\n```", "The answer is 5.\n```"),
    ("```ledger\n" + J + "\n```\n\nThe answer is 5.", "The answer is 5."),
    ("Intro words.\n```ledger\n" + J + "\n```\nRest words.", "Intro words.\nRest words."),
    ("The answer is 5.\n\n```ledger\n" + J + "\n```", "The answer is 5."),
    ("The answer is 5.\n\n```ledger\n" + J, "The answer is 5."),
    ("```ledger\n" + J + '\n{"total": 5} is the figure.\nMore',
     '{"total": 5} is the figure.\nMore'),
    ('```ledger\n{"asked":[{"part":"a } ] ``` b","found":["x"]}]}\n```\nAns 5', "Ans 5"),
    ("```ledger\r\n" + J + "\r\n```\r\n\r\nAnswer 5.\r\n", "Answer 5."),
    ("```ledger  \n" + J + "\n```  \nAnswer 5.", "Answer 5."),
    ("```LEDGER\n" + J + "\n```\nAnswer 5.", "Answer 5."),
    ("```ledger " + J + "```\nAns", "Ans"),
    ("```ledger\n" + J + "\n```\nSee:\n```json\n{\"a\":1}\n```\nend",
     "See:\n```json\n{\"a\":1}\n```\nend"),
]
UNREADABLE = [
    "```ledger\n" + B + "\nThe answer is 5.",
    "```ledger\n{'asked':[]}\nAnswer 5.\n\nMore.",
    "```ledger\n{bad\n\nThe answer is 5.\n```sql\nx\n```",
    "```ledger\n{bad json\nThe answer is 5.\n```\nTail",
    "Answer is 5.\n```ledger\nnot json\n```",
    "```ledger\n" + B + "\n[1] The first point.",
    "```ledger\n" + B + '\n"Acme" owes 5.\n\nMore.',
    "```ledger\n" + B + "\n[Source: ERP] Total is 5.\n\nMore.",
    "```ledger\n" + B + "\n5\nbecause",
    "```ledger\n" + B + "\n{Acme} owes 5.\n\nMore.",
    "```ledger\n" + B + "\n1, 2, 3 were late.\n\nMore",
    "```ledger\n" + B + "\ntrue,\nsomething",
    "```ledger {bad The answer is 5.\n\nMore",
    '```ledger\n{"asked":[{"part":"abc\nAnswer is 5.\n\nMore',
    "```ledger\r\n" + B + "\r\n\r\nAnswer 5.\r\n",
    "```ledger\n" + J.replace('"x"]', '"x",]') + "\n```\nAnswer 5.",
]


class SafetyTest(unittest.TestCase):
    """Owner's "don't drop": only JSON that reads is ever removed; a ledger whose JSON does
    not read stays exactly as written (a visible fragment, never a lost answer)."""

    def test_only_a_readable_ledger_is_removed_and_the_prose_survives(self):
        for text, kept in READABLE:
            out, got = al.take(text)
            self.assertEqual(out, kept, text)
            self.assertEqual(got.status, al.RECORDED, text)
        for text in UNREADABLE:
            with self.assertLogs("operator_api.ask", "WARNING"):
                out, got = al.take(text)
            self.assertEqual(out, text.strip(), text)
            self.assertEqual(got.status, al.UNREADABLE, text)
            self.assertEqual(al.check(got, answer=out, said=out, events=[]).line,
                             "Coverage not recorded: the answer's list of the question's "
                             "parts could not be read.")
        # a ledger inside another fenced block is that block's text: left alone
        shown = "How to write one:\n```md\n```ledger\n" + J + "\n```\n```\nend prose"
        self.assertEqual(al.take(shown), (shown, al.Ledger(al.NOT_RECORDED)))

    def test_the_stream_shows_what_take_leaves_and_never_a_readable_ledger(self):
        for text, readable in [(t, True) for t, _ in READABLE] + [(t, False) for t in UNREADABLE]:
            final = al.take(text)[0]
            for i in range(1, len(text) + 1):
                shown = al.unshown(text[:i])
                # never more than the final text holds, and never a readable ledger's JSON
                self.assertTrue(final.startswith(shown.strip()), (text[:i], shown))
                if readable:
                    self.assertNotIn('"asked"', shown, text[:i])
            # the words all written: exactly what take leaves
            self.assertEqual(al.unshown(text, ended=True), final, text)
        # prose after an unclosed readable ledger streams as soon as it is prose
        self.assertEqual(al.unshown("```ledger\n" + J + "\nThe answer is 5."),
                         "The answer is 5.")
        self.assertEqual(al.unshown("```ledger\n" + J + "\n``"), "")

    def test_the_stream_never_shows_the_ledger(self):
        shown = []
        stream = sa.Streamed(lambda kind, data: shown.append((kind, data["text"])), [])
        start = {"type": "stream_event", "event": {"type": "message_start"}}
        tool = {"type": "stream_event", "event": {"type": "content_block_start",
                                                  "content_block": {"type": "tool_use"}}}

        def delta(text):
            return {"type": "stream_event", "event": {"type": "content_block_delta",
                                                      "delta": {"type": "text_delta",
                                                                "text": text}}}
        block = ledger([{"part": "the CAD total", "found": ["703,058.44 CAD"]}])
        # the ledger written chunk by chunk, a note before a call, then the prose
        pieces = [block[i:i + 7] for i in range(0, len(block), 7)]
        call = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "mcp__plx__plx_sql", "input": {}}]}}
        back = {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1",
             "content": json.dumps(TOTALS["result"])}]}}
        messages = [start, delta("Checking the totals.\n"), *map(delta, pieces), tool, call,
                    back, start, *map(delta, pieces), delta("It was 703,058.44 CAD.\n")]
        for message in messages:
            stream.line(json.dumps(message), message)
        stream.flush(ended=True)
        for kind, text in shown:
            for raw in ("`", "ledger", "asked", "found", "{"):
                self.assertNotIn(raw, text, (kind, text))
        self.assertEqual([t for k, t in shown if k == "note"], ["Checking the totals."])
        self.assertEqual([t for k, t in shown if k == "text"][-1].strip(),
                         "It was 703,058.44 CAD.")


class CheckTest(unittest.TestCase):
    def covered(self, text, events=(TOTALS,), **kw):
        out, got = al.take(text)
        return al.check(got, answer=out, said=out, events=list(events), **kw)

    def test_a_fact_stated_by_its_reference_value_or_words_is_covered(self):
        ref = "{{%s#row=0.total}}" % RID
        printed = sa.ask_refs.print_refs("It was %s CAD." % ref, [TOTALS], answer=True)[0]
        parts = [{"part": "the CAD total", "found": [ref]},
                 {"part": "the USD total", "found": ["701,688.25 USD"]},
                 {"part": "how it is counted", "found": ["invoices net of credit notes"]}]
        # the same reference (any spacing), the value as printed, every word of it
        answer = ("It was {{ %s#row=0.total }} CAD, and USD 701688.25 in all. Counted: "
                  "credit notes are taken off the invoices, net." % RID)
        got = al.check(al.take(ledger(parts))[1], answer=printed + " " + answer,
                       said=answer, events=[TOTALS])
        self.assertEqual((got.status, got.parts, got.facts, got.not_stated),
                         (al.RECORDED, 3, 3, []))
        self.assertEqual(got.line, "Coverage: every fact found for the 3 parts asked is stated.")

    def test_a_dropped_fact_is_listed_as_found_but_not_stated(self):
        parts = [{"part": "the CAD total", "found": ["{{%s#row=0.total}}" % RID]},
                 {"part": "the USD total", "found": ["{{%s#row=1.total}}" % RID]},
                 {"part": "the product lines", "found": ["Aurora line", "Birch line",
                                                          "Cedar line"]}]
        got = self.covered(ledger(parts) + "October was {{%s#row=0.total}} CAD. The "
                           "Aurora line and the Birch line led." % RID)
        self.assertEqual(got.not_stated, [
            "Found but not stated: 701,688.25 (part 2: the USD total).",
            "Found but not stated: Cedar line (part 3: the product lines)."])
        self.assertEqual(got.line, "Coverage: 2 of 5 facts found for the 3 parts asked are "
                                   "not stated.")
        self.assertEqual(got.log(), {"ledger": "recorded", "ledger_parts": 3,
                                     "ledger_facts": 5, "ledger_not_stated": 2,
                                     "ledger_limits": 0, "ledger_limits_not_stated": 0,
                                     "ledger_unread": 0, "ledger_form": None})

    def test_a_fact_in_a_printed_table_or_a_made_file_is_stated(self):
        parts = [{"part": "both totals", "found": ["701,688.25 USD"]},
                 {"part": "the summary file", "found": ["Prepared for the board"]}]
        made = {"type": "tool_call", "name": "mcp__plx__plx_make_document", "is_error": False,
                "arguments": {"name": "Summary", "sections": [
                    {"heading": "Totals", "text": "Prepared for the board."}]},
                "result": {"download_url": "/api/instruct/files/f_1", "name": "Summary"}}
        table = ("Printed from the records: 2 rows.\n\n| currency | total |\n|---|---|\n"
                 "| CAD | 703,058.44 |\n| USD | 701,688.25 |")
        got = self.covered(ledger(parts) + "Both totals:\n\n" + table, events=[TOTALS, made])
        self.assertEqual(got.not_stated, [])

    def test_the_form_is_measured_only_against_what_the_ledger_recorded(self):
        long = "The totals moved. " * 40   # 120 words
        parts = [{"part": "the totals", "found": ["moved"]}]
        got = self.covered(ledger(parts, {"says": "keep it short", "most_words": 50}) + long)
        self.assertEqual(got.form, ["Asked for “keep it short” (at most 50 words): "
                                    "the answer is 120 words."])
        self.assertIn(got.form[0], got.payload()["not_stated"])
        self.assertEqual(got.log()["ledger_form"], "not_kept")
        got = self.covered(ledger(parts, {"says": "as a table", "table": True}) + long)
        self.assertEqual(got.form, ["Asked for “as a table” (a table): the answer "
                                    "has none."])
        table = "\n\n| a | b |\n|---|---|\n| 1 | 2 |"
        kept = self.covered(ledger(parts, {"says": "as a table", "table": True}) + long + table)
        self.assertEqual((kept.form, kept.form_kept), ([], True))
        # the host sets no form of its own: none recorded, or one it cannot measure, is
        # never judged however long the answer
        for form in (None, {"says": "short"}):
            got = self.covered(ledger(parts, form) + "The totals moved. " * 5000)
            self.assertEqual((got.form, got.form_kept, got.not_stated), ([], None, []))

    def test_a_figure_keeps_its_sign(self):
        parts = [{"part": "the balance", "found": ["-500"]}]
        got = self.covered(ledger(parts) + "Balance 500 owed.")
        self.assertEqual(got.not_stated, ["Found but not stated: -500 (part 1: the balance)."])
        self.assertEqual(self.covered(ledger(parts) + "Balance -500.").not_stated, [])

    def test_nothing_is_capped(self):
        """No count of parts or facts and no length is limited: every part is read, every
        fact checked and every one not stated listed whole."""
        name = "part " + "x" * 5000
        parts = [{"part": f"{name} {i}", "found": [f"fact{i}k{j}" for j in range(20)]}
                 for i in range(300)]
        text = ledger(parts) + "Only fact0k0 is said."
        out, got = al.take(text)
        self.assertEqual((out, len(got.parts)), ("Only fact0k0 is said.", 300))
        covered = al.check(got, answer=out, said=out, events=[TOTALS])
        self.assertEqual((covered.facts, len(covered.not_stated)), (6000, 5999))
        self.assertIn(f"(part 300: {name} 299).", covered.not_stated[-1])
        self.assertEqual(covered.payload()["not_stated"], covered.not_stated)
        # the protocol sets no number of its own (no count, length or limit)
        self.assertIsNone(re.search(r"[0-9]", al.PROMPT_LINE))


class ReplayShapeTest(unittest.TestCase):
    """The shape of a held answer that missed (a casual question in several parts that
    asked for a short answer; the late order's status, date and lines read but not said, the
    other orders' missing dates read but not said, and a long answer): synthetic content in
    that structure. The check finds each dropped item and the form not kept."""

    def test_the_check_finds_each_dropped_item(self):
        orders = sql([["PO-T0001", "Open", "2026-07-15", "2", "2", "12,500.00"],
                      ["PO-T0002", "Open", None, "1", "0", "800.00"]],
                     ("po", "status", "requested", "lines", "half_received", "total"),
                     rid="sql://aaaaaaaaaaaaaaaaaaaa")
        mail = sql([["2026-11-10", "complaint about a delay"], ["2026-12-01", "routine"]],
                   ("sent", "subject"), rid="sql://bbbbbbbbbbbbbbbbbbbb")
        r, m = "sql://aaaaaaaaaaaaaaaaaaaa", "sql://bbbbbbbbbbbbbbbbbbbb"
        parts = [
            {"part": "orders stuck: the late one, its status, requested date, lines and total",
             "found": ["{{%s#row=0.po}}" % r, "{{%s#row=0.status}}" % r,
                       "{{%s#row=0.requested}}" % r,
                       "both lines half received", "{{%s#row=0.total}}" % r]},
            {"part": "the other open orders", "found": ["no requested date"]},
            {"part": "mail lately", "found": ["{{%s#row=0.subject}}" % m]},
            {"part": "chat lately", "found": [], "not_found": "no chat source was read"}]
        prose = ("{{%s#row=0.po}} is the late one, at {{%s#row=0.total}}. "
                 "Mail: a {{%s#row=0.subject}} came in. " % (r, r, m)) + "More detail. " * 120
        reply = ledger(parts, {"says": "keep it short", "most_words": 120}) + prose
        ran = ask(reply, events=(orders, mail), question="the supplier lately? keep it short")
        self.assertNotIn("ledger", ran.text)
        self.assertNotIn("half received", ran.text)
        # each dropped fact is printed under the answer (``ask_extras``), so the panel keeps
        # the form not kept and says how many are listed
        date = sa.ask_refs.print_refs("{{%s#row=0.requested}}" % r, [orders], answer=True)[0]
        self.assertEqual(ran.extras["also_found"],
                         ["Open", date, "both lines half received", "no requested date"])
        found = ran.inspect["not_stated"]
        self.assertRegex(found[0], r"^Asked for “keep it short” \(at most 120 "
                                   r"words\): the answer is [0-9,]+ words\.$")
        self.assertEqual(found[1:], ["Also found lists 4 facts found but not stated in the "
                                     "answer."])


class RunTest(unittest.TestCase):
    """Through ``simple_ask.run`` and the answer payload: one turn, the ledger never in the
    answer, the panel says what was dropped, the log counts it, memory never gets it."""

    def test_a_dropped_fact_reaches_the_check_and_the_log_never_the_text(self):
        parts = [{"part": "the CAD total", "found": ["{{%s#row=0.total}}" % RID]},
                 {"part": "the USD total", "found": ["{{%s#row=1.total}}" % RID]}]
        reply = ledger(parts) + "October was {{%s#row=0.total}} CAD." % RID
        with self.assertLogs("operator_api.ask", "INFO") as logs:
            ran = ask(reply)
        self.assertEqual(ran.text, "October was 703,058.44 CAD.")
        self.assertNotIn("ledger", ran.agent_text)
        self.assertEqual(ran.extras["also_found"], ["701,688.25"])
        self.assertEqual(ran.inspect["not_stated"],
                         ["Also found lists 1 fact found but not stated in the answer."])
        self.assertEqual(ran.inspect["coverage"],
                         "Coverage: 1 of 2 facts found for the 2 parts asked is not stated.")
        line = [json.loads(r.getMessage()) for r in logs.records
                if '"simple_ask"' in r.getMessage()][-1]
        self.assertEqual((line["ledger"], line["ledger_facts"], line["ledger_not_stated"]),
                         ("recorded", 2, 1))
        # counts only: never a part or a value
        self.assertNotIn("USD", json.dumps(line))
        payload = sa.answer_payload(ran, "q", "c1", 10, "a" * 24)
        self.assertEqual(payload.direct_answer, "October was 703,058.44 CAD.")
        self.assertEqual(payload.inspect.not_stated, ran.inspect["not_stated"])
        self.assertEqual(payload.inspect.coverage, ran.inspect["coverage"])

    def test_no_ledger_goes_out_as_written_and_says_coverage_not_recorded(self):
        ran = ask("It was 703,058.44 CAD.")
        self.assertEqual(ran.text, "It was 703,058.44 CAD.")
        self.assertEqual((ran.inspect["coverage"], ran.inspect["not_stated"]),
                         ("Coverage not recorded: the answer listed no parts of the question "
                          "to check.", []))
        # a ledger whose JSON does not read stays as written: nothing of the answer is lost
        ran = ask("```ledger\n{not json}\n```\n\nIt was 703,058.44 CAD.")
        self.assertTrue(ran.text.startswith("```ledger\n{not json}\n```"), ran.text)
        self.assertTrue(ran.text.endswith("It was 703,058.44 CAD."), ran.text)
        self.assertTrue(ran.inspect["coverage"].startswith("Coverage not recorded"))

    def test_a_check_that_breaks_never_breaks_the_answer_and_is_said(self):
        from unittest import mock
        reply = ledger([{"part": "the CAD total", "found": ["x"]}]) + "It was 703,058.44 CAD."
        with mock.patch.object(al, "_check", side_effect=RuntimeError("boom")), \
                self.assertLogs("operator_api.ask", "ERROR"):
            ran = ask(reply)
        self.assertEqual(ran.text, "It was 703,058.44 CAD.")
        self.assertEqual(ran.inspect["coverage"],
                         "Coverage not recorded: the check of what was asked could not run.")

    def test_the_ledger_never_reaches_memory_or_the_conversation_read_back(self):
        from operator_api import memory as mem
        parts = [{"part": "the secret-sounding part", "found": ["{{%s#row=1.total}}" % RID]}]
        ran = ask(ledger(parts) + "October was {{%s#row=0.total}} CAD." % RID)
        payload = sa.answer_payload(ran, "October?", "c1", 10, "b" * 24)
        kept = []
        store = mem.Memory(lambda: None, guard=lambda: None, sync=True, names=frozenset)
        store.log_event = lambda reader, **kw: kept.append(kw.get("text")) or len(kept)
        reader = SimpleNamespace(key="plx:staff:ann", session=SimpleNamespace(
            identities=frozenset(), subject_oid=None, view_as=False))
        store.from_answer(reader, payload.model_dump())
        turns, _ = sa._turns([SimpleNamespace(role="user", text="October?"),
                              SimpleNamespace(role="assistant", text=payload.direct_answer)])
        said = json.dumps([kept, turns, payload.direct_answer])
        self.assertIn("703,058.44", said)
        for raw in ("ledger", "secret-sounding", "701,688.25", "not stated", "```"):
            self.assertNotIn(raw, said)

    def test_only_the_asks_answer_is_asked_for_a_ledger(self):
        from operator_api import autopilot_context as ac
        self.assertIn(al.PROMPT_LINE, sa.system_prompt())
        for prompt in (sa.system_prompt(blocks=False), ac.system_prompt(),
                       ac.job_system_prompt(), ac.agent_system_prompt()):
            self.assertNotIn("```ledger", prompt)


class LimitsTest(unittest.TestCase):
    """A part's ``limits``: the gaps and bases the session met, checked as facts are."""

    PO = [{"part": "late open POs", "found": ["9 late"],
           "limits": ["125 of 142 open POs have no requested date", "header total in USD"]}]

    def covered(self, text, events=(TOTALS,)):
        out, got = al.take(text)
        return al.check(got, answer=out, said=out, events=list(events))

    def test_limits_are_read_per_part_and_a_bad_entry_never_unreads_the_ledger(self):
        _, got = al.take(ledger(self.PO) + "x")
        self.assertEqual(got.status, al.RECORDED)
        self.assertEqual(got.parts[0].limits,
                         ["125 of 142 open POs have no requested date", "header total in USD"])
        _, got = al.take(ledger([{"part": "a", "found": [], "limits": "one gap of 3"},
                                 {"part": "b", "found": ["1"], "limits": [{"x": 1}, "ok 2", None]}]))
        self.assertEqual(got.status, al.RECORDED)
        self.assertEqual([p.limits for p in got.parts], [["one gap of 3"], ["ok 2"]])

    def test_an_old_ledger_without_limits_reads_and_checks_as_before(self):
        old = [{"part": "the CAD total", "found": ["{{%s#row=0.total}}" % RID]}]
        got = self.covered(ledger(old) + "It was {{%s#row=0.total}} CAD." % RID)
        self.assertEqual((got.status, got.limits, got.limits_not_stated, got.not_stated),
                         (al.RECORDED, 0, [], []))
        self.assertEqual(got.payload()["not_stated"], [])
        self.assertEqual(got.line, "Coverage: every fact found for the 1 part asked is stated.")

    def test_a_limit_not_stated_is_flagged_and_one_stated_is_not(self):
        said = ("9 late. Only 17 open POs carry a date: 125 of 142 open POs have no requested "
                "date, so their verdict is unknown.")
        got = self.covered(ledger(self.PO) + said)
        self.assertEqual(got.limits, 2)
        self.assertEqual(got.limits_not_stated, [
            "Limit found but not stated: header total in USD (part 1: late open POs)."])
        self.assertEqual(got.payload()["not_stated"], got.limits_not_stated)
        self.assertEqual(got.log()["ledger_limits"], 2)
        self.assertEqual(got.log()["ledger_limits_not_stated"], 1)
        # the first limit's figures are the test: dropping them is flagged, with the wording kept
        got = self.covered(ledger(self.PO) + "9 are late. The totals are the header total in USD.")
        self.assertEqual(got.limits_not_stated, [
            "Limit found but not stated: 125 of 142 open POs have no requested date "
            "(part 1: late open POs)."])

    def test_limits_sit_beside_unstated_facts_and_the_form(self):
        parts = [{"part": "p", "found": ["Cedar line"], "limits": ["purchaser empty on 120 of 142"]}]
        got = self.covered(ledger(parts, {"says": "short", "most_words": 3}) + "Four words in total here.")
        self.assertEqual([s.split(":")[0] for s in got.payload()["not_stated"]],
                         ["Found but not stated", "Limit found but not stated", "Asked for \u201cshort\u201d (at most 3 words)"])

    def test_the_host_prints_no_limit_and_sends_nothing_back(self):
        reply = ledger(self.PO) + "It was 703,058.44 CAD."
        ran = ask(reply)
        self.assertEqual(ran.text, "It was 703,058.44 CAD.")
        self.assertNotIn("no requested date", json.dumps([ran.text, ran.agent_text]))
        lines = ran.inspect["not_stated"]
        # the limits stay in the panel; the fact ("9 late": a figure no read holds) is not
        # printed under the answer (``ask_extras``), and the panel says so
        self.assertEqual([s.split(":")[0] for s in lines],
                         ["Limit found but not stated", "Limit found but not stated",
                          "Fact not listed under Also found (a figure no read holds (9))"])

    def test_an_unreadable_ledger_stays_byte_for_byte(self):
        broken = "```ledger\n{\"asked\":[{\"part\":\"a\",\"limits\":[1,}\n```\n\nIt was 5."
        out, got = al.take(broken)
        self.assertEqual((out, got.status), (broken, al.UNREADABLE))

    def test_the_prompt_asks_for_limits_and_stays_one_line(self):
        self.assertIn('"limits"', al.PROMPT_LINE)
        self.assertIn("what the data could not tell", al.PROMPT_LINE)
        # a format, never a method (owner 12-08)
        self.assertNotIn("Then write the answer", al.PROMPT_LINE)
        self.assertNotIn("\n", al.PROMPT_LINE)

    def test_the_empty_cells_line_never_reaches_cited_kept_or_printed_output(self):
        from operator_api import ask_refs, ask_rerender
        plain = sql([["a", None], ["b", "7"]], ("code", "buyer"))
        said = sql([["a", None], ["b", "7"]], ("code", "buyer"))
        said["result"]["empty_cells"] = "empty: buyer 1/2"
        ref = "{{%s#row=1.buyer}}" % RID
        shown = ask_refs.print_refs("Buyer %s." % ref, [said], answer=True)[0]
        self.assertEqual(shown, ask_refs.print_refs("Buyer %s." % ref, [plain], answer=True)[0])
        self.assertNotIn("empty", shown)
        self.assertNotIn("empty_cells", ask_rerender._RESULT)
        kept = ask_refs.results([said])[RID]
        self.assertNotIn("empty", json.dumps(kept.rows, default=str))
        ran = ask(ledger([{"part": "p", "found": []}]) + "Buyer %s." % ref, events=(said,))
        self.assertNotIn("empty", ran.text)
        self.assertNotIn("empty", json.dumps(ran.blocks, default=str))


if __name__ == "__main__":
    unittest.main()
