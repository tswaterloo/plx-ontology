"""What the Ask is told about Business Central pilot records (split from test_simple_ask:
its size cap)."""
from __future__ import annotations

import unittest

from operator_api import simple_ask as sa


class PilotRecordsSaidAsTheyAre(unittest.TestCase):
    """HARD20 h01/h06/h13/h17 (12-03): told that BC pilot orders were "test and migration
    orders", the Ask dismissed Croda's PO100109 (open, 141 days late, half received) as test
    data and left its lateness out. What the model is told about pilot records says only
    what the data knows (issued by no other system; never a verdict on
    which system is of record), keeps them out of counts and lists unless asked, and has a
    named one reported in full."""

    def test_the_prompt_and_every_measure_say_what_a_pilot_record_is(self):
        import re
        from operating import measures
        prompt = sa.system_prompt()
        self.assertIsNone(re.search(r"(?i)test (and|or) migration", prompt))
        # HARD20 h13/h14/h17 r7 (12-03): told a pilot order is "held only in BC", the Ask
        # said PO 106001 (source_systems bc,portal: its Portal copy a never-sent draft) was
        # held only in BC. A pilot record is what the rule knows (issued by no other system),
        # and where a row is held is its source_systems, never inferred from pilot
        # owner 12-08: the prompt carries no rule or default about pilot or test records
        # (no "one default", no "left out unless asked"): what a pilot row is comes from the
        # column's own meaning (describe) and the model decides what the question needs
        for rule in ("Every measure and list has one default", "counted in only when the "
                     "reader asks", "reported in full whatever its", "never inferred"):
            self.assertNotIn(rule, prompt)
        from operating.po_pilot import PILOT_WORDS
        po_says = [PILOT_WORDS]
        for mid, entry in measures.measures().items():
            for p in measures.parameters_of(entry):
                self.assertIsNone(re.search(r"(?i)\btest\b", str(p.get("says") or "")),
                                  (mid, p.get("id")))
                if entry.get("view") == "purchase_orders" and p.get("id") == "bc_pilot":
                    po_says.append(str(p.get("says") or ""))
        self.assertGreater(len(po_says), 1)
        # live 12-03 (0ee929a862): "2 more late POs that exist only in the Business Central
        # pilot" (106001 has a Portal copy) came from "issued by no other system" read as
        # where it is held. Every pilot text the model reads beside a PO (the measures' words,
        # the page's cell, the rules, the excluded entry's and the governed note's "say")
        # sends where it is held to source_systems and claims no "only in"
        from operating import ontology_tools_sql_governed as gov, measure_exclusions
        import inspect
        notes = [inspect.getsource(measure_exclusions.excluded), inspect.getsource(gov.governed)]
        from operating import ontology_tools_sql as sqlt
        notes.append(sqlt._dictionary()["purchase_orders"]["columns"]["pilot"])
        self.assertNotIn("held in BC", notes[-1])
        for said in [*po_says, *notes]:
            self.assertIsNone(re.search(r"(?i)held only in|(exists?|held) only in|only in "
                                        r"(BC|Business Central)", said), said[:200])
        for said in [*po_says, *notes]:
            self.assertIn("source_systems" if "Portal copy" not in said else "Portal copy",
                          said, said[:200])


if __name__ == "__main__":
    unittest.main()
