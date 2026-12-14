"""The model's own words in Ask are never cut at a small cap or replaced by a fixed phrase."""
import unittest

from operator_api import ask_blocks, ask_checking, ask_progress


class ModelTextWhole(unittest.TestCase):
    def test_long_gap_and_missing_where(self):
        long = "word " * 200
        self.assertEqual(ask_blocks._gap({"missing": long, "would_live": long})["what"], long.strip())
        got = ask_blocks._gap({"missing": "the billing address"})
        self.assertEqual(got["where_it_would_live"], "")
        self.assertNotIn("Workbench", str(got))

    def test_long_why_and_against_accepted_guard_refuses_visibly(self):
        self.assertIsNone(ask_checking.refused({"against": "a" * 1000, "holds": True, "why": "w" * 5000}))
        msg = ask_checking.refused({"against": "a", "holds": True, "why": "w" * 20001})
        self.assertIn("20000", msg)

    def test_long_verdict_not_cut(self):
        self.assertGreaterEqual(ask_progress.MAX_VERDICT_CHARS, 20000)
        self.assertGreaterEqual(ask_progress.MAX_STEP_CHARS, 20000)

    def test_over_guard_block_is_a_visible_note_and_logged(self):
        import json
        big = "x" * 20001
        text = "```gap\n" + json.dumps({"missing": big, "would_live": "a"}) + "\n```"
        with self.assertLogs("operator_api.ask", "WARNING"):
            _rest, _asked, gaps = ask_blocks.take(text)
        self.assertEqual(gaps, [{"what": ask_blocks.TOO_LONG_NOTE, "where_it_would_live": ""}])


if __name__ == "__main__":
    unittest.main()
