"""The Ask's one set of definitions: the prompt's definition lines are made from the
governed measures (``operating/conventions.json`` names the measure of each everyday term), so
the prompt cannot hold a second rule for a term. Synthetic fixtures only: no real customer,
supplier, order or item."""
from __future__ import annotations

import json
import unittest

from operating import measures
from operator_api import ask_blocks, simple_ask as sa


class Definitions(unittest.TestCase):
    def setUp(self) -> None:
        self.spec = json.loads(sa.CONVENTIONS.read_text(encoding="utf-8"))
        self.lines = sa.definition_lines()

    def test_every_term_names_a_governed_measure(self) -> None:
        held = measures.measures()
        missing = [t["measure"] for t in self.spec["terms"] if t["measure"] not in held]
        self.assertEqual(missing, [], "a term names a measure the catalogue does not hold")

    def test_a_term_line_is_made_from_its_measure(self) -> None:
        held = measures.measures()
        text = "\n".join(self.lines)
        for term in self.spec["terms"]:
            m = held[term["measure"]]
            line = next(ln for ln in self.lines if f"`{m['id']}`" in ln)
            self.assertIn(term["term"], line)
            self.assertIn(sa._first_sentence(m["definition"]), line)
            for p in measures.parameters_of(m):
                # what the measure leaves out, and what it counts in and flags, are both said
                self.assertIn(str(p["says"]).split(" (")[0], line,
                              f"{m['id']}: a stated exclusion is not said beside the term")
        for c in self.spec["conventions"]:
            self.assertIn(c["says"], text)

    def test_the_prompt_says_each_definition_once(self) -> None:
        prompt = sa.system_prompt()
        for line in self.lines:
            self.assertEqual(prompt.count(line), 1, line[:60])

    def test_the_clarify_and_gap_blocks_are_offered_and_taken_out(self) -> None:
        self.assertIn(ask_blocks.PROMPT_LINE, sa.system_prompt())
        self.assertIn("```clarify", ask_blocks.PROMPT_LINE)
        self.assertIn("```gap", ask_blocks.PROMPT_LINE)
        text = "Half the orders have no date.\n```gap\n" + json.dumps(
            {"missing": "requested date on 87 of 100 open orders", "would_live": "the buyer"}) + "\n```"
        shown, asked, gaps = ask_blocks.take(text)
        self.assertEqual(shown, "Half the orders have no date.")
        self.assertEqual(len(gaps), 1)


if __name__ == "__main__":
    unittest.main()
