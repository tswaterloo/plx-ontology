"""Why / Options and Also found (``operator_api.ask_extras``): printed under the answer from
the session's own ledger, with no model call and nothing sent back. Synthetic fixtures and
injected transports only."""
from __future__ import annotations

import json
import unittest
from types import SimpleNamespace

from operator_api import ask_extras as ex
from operator_api import ask_ledger as al
from operator_api import simple_ask as sa
from operator_api.tests.test_ask_ledger import RID, TOTALS, ask, ledger
from operating.agent_session import AgentRun

CAD = "{{%s#row=0.total}}" % RID
USD = "{{%s#row=1.total}}" % RID
ANSWER = "October was %s CAD." % CAD


def part(name, *found, limits=()):
    return {"part": name, "found": list(found), "limits": list(limits)}


def reply(parts, decision=None):
    body = {"asked": parts, **({"decision": decision} if decision is not None else {})}
    return "```ledger\n" + json.dumps(body) + "\n```\n\n" + ANSWER


class DecisionParseTest(unittest.TestCase):
    def test_a_ledger_with_and_without_a_decision_reads(self):
        parts = [part("total", CAD)]
        none = al.take(reply(parts))[1]
        self.assertEqual((none.status, none.decision, none.decision_unread), (al.RECORDED, None, 0))
        dec = {"basis": [CAD, "USD is smaller"],
               "options": [{"option": "Pay CAD first", "tradeoff": "Delays USD", "figures": [USD]},
                           {"option": "Split"}]}
        got = al.take(reply(parts, dec))[1]
        self.assertEqual(got.decision.basis, [CAD, "USD is smaller"])
        self.assertEqual([(o.option, o.tradeoff, o.figures) for o in got.decision.options],
                         [("Pay CAD first", "Delays USD", [USD]), ("Split", "", [])])
        # the block is taken out of the answer either way
        self.assertEqual(al.take(reply(parts, dec))[0], ANSWER)

    def test_a_decision_that_does_not_read_is_counted_and_never_unreads_the_ledger(self):
        got = al.take(reply([part("total", CAD)], {"basis": [{"x": 1}], "options": []}))[1]
        self.assertEqual((got.status, got.decision, got.decision_unread), (al.RECORDED, None, 1))
        got = al.take(reply([part("total", CAD)], {"options": [{"tradeoff": "no name"}]}))[1]
        self.assertEqual((got.decision, got.decision_unread), (None, 1))

    def test_the_prompt_asks_for_a_decision_only_on_a_choice_and_stays_one_line(self):
        self.assertIn('"decision"', al.PROMPT_LINE)
        self.assertIn("what to do or choose", al.PROMPT_LINE)
        self.assertIn("each option is named as the answer will name it", al.PROMPT_LINE)
        self.assertNotIn("\n", al.PROMPT_LINE)


FACTS = ["Aurora ships Monday", "Birch waits Tuesday", "Cedar stalls Wednesday",
         "Dune pauses Thursday", "Elm resumes Friday", "Fir ends Saturday",
         "Gum starts Sunday"]


class AlsoFoundTest(unittest.TestCase):
    def test_unstated_facts_are_listed_stated_ones_and_paraphrases_are_not(self):
        parts = [part("total", CAD, "October was CAD"),   # stated by reference/words
                 part("usd", USD),                                  # not stated
                 part("lines", "Cedar line led the quarter", "the Cedar line led",
                      "Cedar led the line quarter", USD)]            # paraphrases, same ref
        ran = ask(reply(parts))
        self.assertEqual(ran.extras["also_found"], ["701,688.25", "Cedar line led the quarter"])
        self.assertEqual(ran.extras["also_found_more"], 0)
        # listed or repeated facts leave the panel, which says they are listed
        self.assertEqual([s for s in ran.inspect["not_stated"] if s.startswith("Found")], [])
        self.assertIn("Also found lists 2 facts found but not stated in the answer.",
                      ran.inspect["not_stated"])
        # the answer's own text is untouched
        self.assertEqual(ran.text, "October was 703,058.44 CAD.")
        self.assertEqual(ran.inspect["coverage"], "Coverage: 5 of 7 facts found for the 3 parts asked are not stated.")

    def test_the_cap_orders_by_ledger_and_counts_the_rest(self):
        ran = ask(reply([part("lines", *FACTS)]))
        self.assertEqual(ex.ALSO_FOUND_MOST, 5)
        self.assertEqual(ran.extras["also_found"], FACTS[:5])
        self.assertEqual(ran.extras["also_found_more"], 2)
        left = [s for s in ran.inspect["not_stated"] if s.startswith("Found but not stated")]
        self.assertEqual(left, [f"Found but not stated: {f} (part 1: lines)." for f in FACTS[5:]])

    def test_a_fact_that_no_longer_resolves_is_dropped_and_said(self):
        gone = "{{sql://ffffffffffffffffffff#row=0.total}}"
        ran = ask(reply([part("lines", gone, FACTS[0])]))
        self.assertEqual(ran.extras["also_found"], [FACTS[0]])
        notes = [s for s in ran.inspect["not_stated"] if "not listed under Also found" in s]
        self.assertEqual(len(notes), 1)
        self.assertIn("a reference that does not resolve", notes[0])

    def test_limits_not_stated_are_never_also_found(self):
        ran = ask(reply([part("total", CAD, limits=["the due date is empty on 125 orders"])]))
        self.assertIsNone(ran.extras)
        self.assertEqual([s for s in ran.inspect["not_stated"] if s.startswith("Limit")],
                         ["Limit found but not stated: the due date is empty on 125 orders "
                          "(part 1: total)."])

    def test_a_typed_figure_no_read_holds_is_not_listed(self):
        ran = ask(reply([part("lines", "Aurora sold 9,999.99 units", FACTS[1])]))
        self.assertEqual(ran.extras["also_found"], [FACTS[1]])
        self.assertTrue(any("9,999.99" in s and "not listed" in s for s in ran.inspect["not_stated"]))


class DecisionRenderTest(unittest.TestCase):
    PARTS = [part("total", CAD)]

    def test_bound_figures_render_and_an_unbound_number_is_dropped_and_reported(self):
        dec = {"basis": [f"The USD total is {USD}", "Saves 9,999.99 a month"],
               "options": [
                   {"option": "Pay CAD first", "tradeoff": f"USD ({USD}) waits a week",
                    "figures": [USD]},
                   {"option": "Pay USD first", "tradeoff": "Saves 8,888.88 in fees"},
                   {"option": "Pay both", "tradeoff": "About 703,058.44 CAD is due"}]}
        ran = ask(reply(self.PARTS, dec))
        self.assertEqual(ran.extras["why"], ["The USD total is 701,688.25"])
        self.assertEqual([o["option"] for o in ran.extras["options"]], ["Pay CAD first", "Pay both"])
        self.assertEqual(ran.extras["options"][0],
                         {"option": "Pay CAD first", "tradeoff": "USD (701,688.25) waits a week",
                          "figures": ["701,688.25"]})
        panel = ran.inspect["not_stated"]
        self.assertTrue(any(s.startswith("Option not shown, unbound figure") and "8,888.88" in s
                            and "Pay USD first" in s for s in panel), panel)
        self.assertTrue(any(s.startswith("Why line not shown, unbound figure") and "9,999.99" in s
                            for s in panel), panel)
        # an unbound number is never printed as one in the sections
        self.assertNotIn("8,888.88", json.dumps(ran.extras))
        self.assertNotIn("9,999.99", json.dumps(ran.extras))

    def test_what_the_answer_already_states_is_not_repeated(self):
        # the answer's own shorter table names two options with their figures and the basis
        said = (f"October was {CAD} CAD.\n\n| Option | For |\n|---|---|\n"
                f"| Pay CAD first | clears {USD} later |\n| Split the run | even |")
        dec = {"basis": [f"The CAD total is {CAD}", "Fees fall after the close"],
               "options": [
                   {"option": "Pay CAD first", "tradeoff": "USD waits a week and the supplier "
                    "is told", "figures": [USD]},
                   {"option": "Split the run", "tradeoff": "half each week"},
                   {"option": "Hold both", "tradeoff": "nothing moves", "figures": [CAD]}]}
        body = {"asked": self.PARTS, "decision": dec}
        ran = ask("```ledger\n" + json.dumps(body) + "\n```\n\n" + said)
        # the basis line by reference, two options by name and figures (a longer trade-off
        # is still the same option); only what the answer left out is printed
        self.assertEqual(ran.extras["why"], ["Fees fall after the close"])
        self.assertEqual([o["option"] for o in ran.extras["options"]], ["Hold both"])
        self.assertIn("Why and Options leave out what the answer already states: "
                      "The CAD total is 703,058.44; Pay CAD first; Split the run.",
                      ran.inspect["not_stated"])

    def test_an_option_whose_figure_the_answer_does_not_state_is_printed(self):
        dec = {"options": [{"option": "October", "tradeoff": "x", "figures": [USD]}]}
        ran = ask(reply(self.PARTS, dec))   # "October" is in the answer, the USD figure is not
        self.assertEqual([o["option"] for o in ran.extras["options"]], ["October"])

    def test_an_option_named_in_the_answer_without_its_figure_or_by_figure_alone_prints(self):
        said = f"October was {CAD} CAD. Hold both is one way."
        dec = {"options": [{"option": "Hold both", "tradeoff": "x", "figures": [USD]},
                           {"option": "Pay later", "tradeoff": "y", "figures": [CAD]}]}
        body = {"asked": self.PARTS, "decision": dec}
        ran = ask("```ledger\n" + json.dumps(body) + "\n```\n\n" + said)
        # name stated but not its figure; figure stated but not the name: both still print
        self.assertEqual([o["option"] for o in ran.extras["options"]], ["Hold both", "Pay later"])

    def test_without_the_answers_statedness_the_decision_prints_whole(self):
        dec = ex.ask_ledger.Decision(basis=["Fees fall"],
                                     options=[ex.ask_ledger.Option("Pay later")])
        out, notes = ex.Extras(), []
        ex._decision(dec, lambda t: (t, None), None, out, notes)
        self.assertEqual((out.why, [o["option"] for o in out.options], out.stated),
                         (["Fees fall"], ["Pay later"], []))

    def test_nothing_renders_without_a_decision(self):
        ran = ask(reply(self.PARTS))
        self.assertIsNone(ran.extras)
        self.assertNotIn("Options", json.dumps(ran.inspect))

    def test_a_decision_that_does_not_read_is_said(self):
        ran = ask(reply(self.PARTS, {"options": [{"tradeoff": "no name"}]}))
        self.assertIsNone(ran.extras)
        self.assertTrue(any("could not be read" in s for s in ran.inspect["not_stated"]))

    def test_every_option_dropped_leaves_no_options_section(self):
        ran = ask(reply(self.PARTS, {"options": [{"option": "Save 5,555.55"}]}))
        self.assertIsNone(ran.extras)
        self.assertTrue(any("Option not shown" in s for s in ran.inspect["not_stated"]))

    def test_an_unreadable_ledger_prints_nothing(self):
        ran = ask("```ledger\n{not json}\n```\n\n" + ANSWER)
        self.assertIsNone(ran.extras)


class NothingSentBackTest(unittest.TestCase):
    def test_one_model_turn_and_the_sections_never_enter_the_text_or_memory(self):
        from operator_api import memory as mem
        calls = []
        dec = {"basis": ["USD is the smaller balance"],
               "options": [{"option": "Pay CAD first", "tradeoff": "Delays USD"}]}
        text = reply([part("total", CAD), part("lines", FACTS[0])], dec)

        class Agent:
            def run(self, prompt, host):
                calls.append(prompt)
                return AgentRun(events=[dict(TOTALS)], final_text=text,
                                usage={"subtype": "success"})
        asker = SimpleNamespace(_host_for=lambda s: SimpleNamespace(close=lambda: None),
                                _agent_for=lambda on: Agent())
        ran = sa.run(asker, object(), "October totals?", [])
        self.assertEqual(len(calls), 1)
        self.assertEqual(ran.extras["also_found"], [FACTS[0]])
        self.assertEqual(ran.extras["options"][0]["option"], "Pay CAD first")
        payload = sa.answer_payload(ran, "October?", "c1", 10, "c" * 24)
        self.assertEqual(payload.extras.why, ["USD is the smaller balance"])
        kept = []
        store = mem.Memory(lambda: None, guard=lambda: None, sync=True, names=frozenset)
        store.log_event = lambda reader, **kw: kept.append(kw.get("text")) or len(kept)
        reader = SimpleNamespace(key="plx:staff:ann", session=SimpleNamespace(
            identities=frozenset(), subject_oid=None, view_as=False))
        store.from_answer(reader, payload.model_dump(exclude={"extras"}))
        turns, _ = sa._turns([SimpleNamespace(role="user", text="q"),
                              SimpleNamespace(role="assistant", text=payload.direct_answer)])
        said = json.dumps([kept, turns, payload.direct_answer, ran.text, ran.agent_text])
        for raw in ("Aurora", "Pay CAD first", "smaller balance", "Also found", "decision"):
            self.assertNotIn(raw, said)


if __name__ == "__main__":
    unittest.main()
