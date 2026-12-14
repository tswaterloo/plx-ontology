"""Who decides (owner 12-08): the ratchet on fixed decision rules in the answer path
(``tools/decision_rules.py``, rules file ``tools/decision-rules.json``).

The owner's framework: the MODEL decides what data means, the PERSON decides preferences, and a
fixed rule is only for permission, safety or plumbing. ``RatchetTests`` scan the real answer path
and fail on a rule the census did not list, and on a baseline that grew against origin/main.
``RuleTests`` prove on a scratch tree what each rule flags and what it leaves alone, that the two
outcome rules removed on 12-08 would be caught if they came back, and that no inline pragma hides a
finding. Evidence: isolated-fixture (scratch trees) plus the real tree.
"""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tools import decision_rules as dr  # noqa: E402


def _base_ref() -> str:
    ok = subprocess.run(["git", "rev-parse", "--verify", "-q", "origin/main"], cwd=ROOT,
                        capture_output=True)
    return "origin/main" if ok.returncode == 0 else "HEAD"


class RatchetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doc = dr.load()
        cls.found = dr.scan()

    def test_no_new_fixed_decision_rule_in_the_answer_path(self):
        new = dr.new_findings(self.found, self.doc)
        self.assertEqual([], new, "\n" + dr.explain(new))

    def test_baseline_never_grows_against_main(self):
        shown = subprocess.run(["git", "show", f"{_base_ref()}:{dr.RULES_FILE.relative_to(ROOT)}"],
                               cwd=ROOT, capture_output=True, text=True)
        if shown.returncode:
            self.skipTest("no rules file on the base ref yet (the change that adds it)")
        before = json.loads(shown.stdout)
        grown = sorted((dr.Counter(self.doc["baseline"]) - dr.Counter(before["baseline"]))
                       .elements())
        self.assertEqual([], grown, "the baseline only shrinks: a (1)/(2) rule is removed or "
                                    "converted, never added")
        # a rule the census says the model or the person decides is never re-filed as kept
        laundered = sorted({e["key"] for e in self.doc["keep"]} & set(before["baseline"]))
        self.assertEqual([], laundered, "a baseline rule moved to keep: convert it instead")

    def test_every_keep_entry_names_its_class_and_why(self):
        for entry in self.doc["keep"]:
            self.assertIn(entry["class"], dr.CLASSES)
            self.assertGreaterEqual(len(entry["why"].strip()), 20)

    def test_the_scan_covers_every_ask_module(self):
        files = dr.answer_files()
        for p in sorted((ROOT / "operator_api").glob("ask_*.py")):
            self.assertIn(f"operator_api/{p.name}", files)
        self.assertIn("operator_api/simple_ask.py", files)


class RuleTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def rules(self, src: str, rel: str = "operator_api/ask_x.py") -> list[tuple[str, str]]:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(src))
        return [(f.rule, f.text) for f in dr.scan(self.root)]

    def test_each_rule_is_flagged(self):
        got = self.rules('''
            import re
            LATE = ("late", "overdue", "behind")
            def outcome_of(ran, gaps):
                if gaps:
                    outcome = "not_found"
                status = "late" if ran.days > 0 else "on time"
                return m.Answer(outcome="partial" if ran.unverified else "answered")
            def big(x, word):
                return x.total >= 15000 or word in LATE or word in ("ship", "deliver")
            TOPIC = re.compile(r"delay|late|push")
            ''')
        self.assertEqual(sorted(r for r, _ in got),
                         ["label", "label", "label", "threshold", "word-regex", "word-set",
                          "word-set"])

    def test_plumbing_shapes_are_not_flagged(self):
        got = self.rules('''
            import re
            def f(rows, kind, ran):
                outcome = "answered"            # one fixed value, not chosen by a condition
                if len(rows) > 1 and kind in KINDS and ran.n == 0:
                    pass
                return re.compile(r"[0-9]{4}-[0-9]{2}")
            ''')
        self.assertEqual([], got)

    def test_the_two_outcome_rules_removed_12_08_are_caught_if_they_return(self):
        """Replayed against the real rules file: work log seqs 1347-1382 (gap => not_found)
        and 74 of 74 "partial" answers 12-01..08 (untraced => partial)."""
        doc = dr.load()
        src = (ROOT / "operator_api/simple_ask.py").read_text()
        back = src.replace('outcome = "partial" if ran.stopped else "answered"',
                           'outcome = "partial" if (ran.unverified or ran.stopped) else "answered"')
        back = back.replace("    if asked_back:\n        outcome = \"abstained\"\n",
                            "    if asked_back:\n        outcome = \"abstained\"\n"
                            "    elif gaps:\n        outcome = \"not_found\"\n")
        self.assertNotEqual(back, src, "the replay no longer matches simple_ask.answer_payload")
        p = self.root / "operator_api/simple_ask.py"
        p.parent.mkdir(parents=True)
        p.write_text(back)
        new = dr.new_findings(dr.scan(self.root), doc)
        self.assertEqual(sorted(f.text for f in new),
                         ["outcome = 'not_found'",
                          "outcome = 'partial' if ran.unverified or ran.stopped else 'answered'"])

    def test_an_inline_pragma_hides_nothing(self):
        got = self.rules('''
            def f(x):
                return x.share > 0.9  # guard-ok: decision-rules: it is fine
            ''')
        self.assertEqual([r for r, _ in got], ["threshold"])

    def test_a_new_ask_module_is_scanned(self):
        self.assertEqual(self.rules("def f(w):\n    return w in ('late', 'overdue')\n",
                                    "operator_api/ask_new_thing.py"),
                         [("word-set", "w in ('late', 'overdue')")])

    def test_keep_entries_need_a_class_3_and_a_reason(self):
        for bad in ({"key": "k", "class": "model", "why": "the model reads it anyway, fine"},
                    {"key": "k", "class": "plumbing", "why": "short"},
                    {"key": "k", "class": "safety", "why": "a reason long enough", "x": 1}):
            path = self.root / "rules.json"
            path.write_text(json.dumps({"note": "", "baseline": [], "keep": [bad]}))
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                dr.load(path)

    def test_a_key_is_its_text_not_its_line(self):
        a = self.rules("def f(x):\n    return x > 15\n")
        b = self.rules("\n\n\ndef f(x):\n    return x > 15\n")
        c = self.rules("def f(x):\n    return x > 16\n")
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)


if __name__ == "__main__":
    unittest.main()
