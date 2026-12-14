"""The notebook facts that replace the measures catalogue's fixed exclusions (12-09 owner: the
model decides what a term means; useful knowledge stays as self-checking, evidence-backed
facts, never formulas): ``operating/notebook_seeds/meaning-facts-1209.json`` loads through the
notebook's own seed, each fact carries exactly one check the nightly re-check can run (one
SELECT plx.sql's checker passes, over real view columns, naming only the columns it reads so
its markings are decided per column), and each starts unconfirmed with unknown markings (full
readers only until the first re-check decides them). Evidence: isolated-fixture."""
from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path

from operating import ontology_tools_sql as sqlt
from operator_api import notebook as nb, notebook_recheck as rc

SEED = Path(__file__).resolve().parents[2] / "operating" / "notebook_seeds" / "meaning-facts-1209.json"


class MeaningFacts(unittest.TestCase):
    def setUp(self):
        self.entries = json.loads(SEED.read_text(encoding="utf-8"))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = nb.NotebookStore(Path(tmp.name) / "notebook")

    def test_each_fact_seeds_once_unconfirmed_with_unknown_markings_and_one_check(self):
        self.assertEqual(self.store.seed(self.entries, "test"),
                         {"made": len(self.entries), "updated": 0})
        self.assertEqual(self.store.seed(self.entries, "test"),
                         {"made": 0, "updated": len(self.entries)})   # idempotent by key
        notes = [n for n in self.store.all() if n.get("source") == "seed"]
        self.assertEqual(len(notes), len(self.entries))
        for note in notes:
            self.assertEqual(note["status"], "unconfirmed", note["text"][:60])
            self.assertIsNone(note["markings"], note["text"][:60])   # unknown: every marking
            self.assertFalse(rc._many_checks(note))
            self.assertTrue(rc.check_of(note))

    def test_each_check_is_one_statement_over_real_columns_naming_only_what_it_reads(self):
        views = sqlt._dictionary()
        for e in self.entries:
            (query,) = [x["query"] for x in e["evidence"] if x.get("kind") == rc.CHECK_KIND]
            sqlt.check(query, allowed_schema="")
            self.assertRegex(query, r"\bAS holds\b.*\bAS found\b")
            read = re.findall(r"\bFROM ([a-z_]+)", query)
            self.assertEqual(len(read), 1, query)
            columns = set(views[read[0]]["columns"])
            bare = re.sub(r"'(?:[^']|'')*'", " ", query)
            words = set(re.findall(r"\b([a-z][a-z_]*_[a-z_]+|of_record|record_class)\b", bare))
            words -= {"bool_and", read[0]}
            self.assertLessEqual(words, columns, (e["key"], words - columns))
            self.assertTrue(rc._names_only_columns(bare.lower(), [read[0]]), e["key"])

    def test_a_fact_says_what_the_data_holds_and_no_rule_about_what_to_count(self):
        for e in self.entries:
            for rule in ("leave out", "left out", "exclude", "count only", "never count",
                         "late", "measure"):
                self.assertNotIn(rule, e["text"].lower(), (e["key"], rule))


if __name__ == "__main__":
    unittest.main()
