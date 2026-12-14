"""The Ask holds no definitions of its own (owner 12-08: "remove any hardcoded definition";
owner 12-09: the model decides what "late", "revenue" or "margin" mean from the evidence and
states its assumptions): its prompt and its read tool carry no definition line, measure list,
convention or way into the measures catalogue. The clarify and gap blocks it may print are
still offered and taken out. Synthetic fixtures only."""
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

    def test_no_measure_reaches_the_model_and_it_states_its_assumptions(self) -> None:
        """12-09 owner: the late-PO tile answered "That's Purchasing's late-PO count" from
        the catalogue's fixed definition. Nothing the model is given names the catalogue: not
        the prompt (Ask, draft or tile), not plx.sql's description or arguments, not a view's
        listing; it is asked for the assumptions its answer rests on instead."""
        from operating import ontology_tools_sql as sqlt
        from operator_api import tile_presentation
        from operator_api.ask_blocks import ASSUMPTIONS_LINE
        told = [sa.system_prompt(), sa.system_prompt(blocks=False), sa.DATA,
                "\n".join(tile_presentation.PROMPT_LINES), sqlt.DESCRIPTION,
                json.dumps(sqlt.INPUT_SCHEMA), json.dumps(sqlt.RULES)]
        # a measure id that is also a view's column name (open_orders) is the column
        columns = {c for v in sqlt._dictionary().values() for c in v["columns"]}
        for text in told:
            self.assertNotIn('"measure"', text)
            self.assertNotIn("measures", text.lower().replace("unit of measure", ""))
            for m in measures.measures().values():
                for word in (m["id"], f"{m.get('owner')}'s", m.get("definition") or "x" * 9):
                    if ("_" in word and word not in columns) or "'s" in word \
                            or len(word) > 40:
                        self.assertNotIn(word, text, m["id"])
        self.assertIn(ASSUMPTIONS_LINE, sa.system_prompt())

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
