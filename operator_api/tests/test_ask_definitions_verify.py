"""The Ask holds no definitions of its own (owner 12-08: "remove any hardcoded definition";
the model reasons over the data at question time): its prompt carries no definition line,
measure list or convention, and the saved measures stay reachable only as statements other
people wrote ({"measure": true}). The clarify and gap blocks it may print are still offered
and taken out. Synthetic fixtures only."""
from __future__ import annotations

import json
import unittest

from operating import measures
from operator_api import ask_blocks, simple_ask as sa


class NoDefinitions(unittest.TestCase):
    def test_the_prompt_says_no_definition_or_convention(self) -> None:
        prompt = sa.system_prompt()
        self.assertNotIn("Definitions:", prompt)
        for m in measures.measures().values():
            self.assertNotIn(f"`{m['id']}`", prompt)
        spec = json.loads((sa.Path(sa.__file__).resolve().parent.parent / "operating"
                           / "conventions.json").read_text(encoding="utf-8"))
        for c in spec["conventions"]:
            self.assertNotIn(c["says"], prompt)
        self.assertIn('{"measure": true}', sa.DATA)   # said to exist, as one reading

    def test_the_gap_block_and_asking_the_person_are_offered_and_taken_out(self) -> None:
        from operator_api import ask_person
        self.assertIn(ask_blocks.PROMPT_LINE, sa.system_prompt())
        self.assertIn("```gap", ask_blocks.PROMPT_LINE)
        # a question back is the plx.ask_person tool (the run pauses), not a block that
        # ends the turn; only the Ask, where a person waits, is told it
        self.assertNotIn("```clarify", sa.system_prompt())
        self.assertIn(ask_person.PROMPT_LINE, sa.system_prompt())
        self.assertNotIn(ask_person.PROMPT_LINE, sa.system_prompt(blocks=False))
        text = "Half the orders have no date.\n```gap\n" + json.dumps(
            {"missing": "requested date on 87 of 100 open orders", "would_live": "the buyer"}) + "\n```"
        shown, asked, gaps = ask_blocks.take(text)
        self.assertEqual(shown, "Half the orders have no date.")
        self.assertEqual(len(gaps), 1)

    def test_every_gap_is_kept(self) -> None:
        text = "x\n" + "".join("```gap\n" + json.dumps({"missing": f"field {n}"}) + "\n```\n"
                               for n in range(6))
        self.assertEqual(len(ask_blocks.take(text)[2]), 6)


if __name__ == "__main__":
    unittest.main()
