import tempfile
import unittest
from pathlib import Path

from operating import assist_display as d


class CopyRules(unittest.TestCase):
    def test_clean_text_passes(self):
        ok = {"title": "Choose the Workbench key model", "why": "Ricardo can't start until you pick. Alex hasn't replied.",
              "choices": [{"label": "Agree with Ricardo's suggestion", "consequence": "He starts building."}]}
        self.assertEqual(d.problems(ok), [])

    def test_machine_text_fails(self):
        bad = {"title": "Ricardo's 26 Nov Workbench decisions (one key per person) are still open today",
               "why": "3 parts ready.", "choices": [{"label": "Open https://claude.ai/x", "consequence": ""}]}
        got = d.problems(bad)
        for rule in ("title too long", "title has a date or bracket", "internal word", "raw address"):
            self.assertIn(rule, got)

    def test_fallback_never_uses_the_raw_title(self):
        facts = {"key": "item:1", "kind": "reply", "who": "Rishi Kumar", "text": "https://claude.ai/artifact/x"}
        out = d.rules(facts)
        self.assertEqual(out["title"], "Reply to Rishi")
        self.assertEqual(d.problems(out), ["no choices"] if not out["choices"] else [])

    def test_bad_model_answer_falls_back_and_is_cached(self):
        calls = []
        def model(prompt):
            calls.append(prompt)
            return '{"items": [{"key": "item:1", "title": "See https://x.y", "why": "", "choices": []}]}'
        store = d.Store(Path(tempfile.mkdtemp()) / "s.sqlite")
        facts = [{"key": "item:1", "kind": "reply", "who": "Rishi"}]
        first = d.write(facts, store, model)
        self.assertEqual(first["item:1"]["source"], "rules")
        d.write(facts, store, model)
        self.assertEqual(len(calls), 4)   # a rule-breaking answer is never kept: tried again next read


if __name__ == "__main__":
    unittest.main()
