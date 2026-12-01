"""One-sentence patch of an answer (operator_api.ask_patch)."""
import unittest

from operator_api import ask_patch as ap


class PatchTests(unittest.TestCase):
    TEXT = "Yes, it was paid. Total 12.5 CAD for 3 orders.\n\n| a | b |\n| 1. x | 2 |\nLast line here."

    def test_sentences_are_layout_only_and_a_decimal_or_table_row_is_not_split(self):
        got = [self.TEXT[a:b] for a, b in ap.spans(self.TEXT)]
        self.assertEqual(got, ["Yes, it was paid.", "Total 12.5 CAD for 3 orders.",
                               "| a | b |", "| 1. x | 2 |", "Last line here."])

    def test_only_the_named_sentences_change_and_unanswered_ones_are_counted(self):
        a = ap.sentence_with(self.TEXT, "Yes, it")
        b = ap.sentence_with(self.TEXT, "12.5")
        patches = [ap.Patch(*a, self.TEXT[slice(*a)], "w"), ap.Patch(*b, self.TEXT[slice(*b)], "w")]
        done = ap.apply(self.TEXT, patches, "1. It is paid by message only.\n")
        self.assertEqual(done.text, self.TEXT.replace("Yes, it was paid.", "It is paid by message only."))
        self.assertEqual((done.replaced, done.kept), (1, [2]))
        self.assertEqual(done.changes, [{"n": 1, "was": "Yes, it was paid.",
                                         "now": "It is paid by message only."}])
        done = ap.apply(self.TEXT, patches, "1. stands\n2. drop")
        self.assertEqual((done.stood, done.dropped), (1, 1))
        self.assertNotIn("12.5", done.text)
        self.assertIn("Yes, it was paid.", done.text)

    def test_a_reply_with_no_numbers_changes_nothing(self):
        a = ap.sentence_with(self.TEXT, "Last")
        done = ap.apply(self.TEXT, [ap.Patch(*a, "x", "w")], "Here is a whole new answer.")
        self.assertEqual((done.text, done.kept), (self.TEXT, [1]))

    def test_a_flag_quoting_its_sentence_with_other_spacing_is_found(self):
        got = ap.find(self.TEXT, "Total  12.5 CAD for   3 orders.")
        self.assertEqual(self.TEXT[slice(*got)], "Total 12.5 CAD for 3 orders.")

    def test_multi_sentence_quote_covers_all_consecutive_sentences(self):
        text = "First claim is broad. Second claim repeats it. Third stays."
        got = ap.find(text, "First claim is broad. Second claim repeats it.")
        self.assertEqual(text[slice(*got)], "First claim is broad. Second claim repeats it.")

    def test_apply_preserves_leading_bullet_and_deduplicates_adjacent_neighbor(self):
        text = (
            "   - The old account is blocked.\n"
            "   - Recent orders sit on PHIL02.\n"
            "- **Everything else was noise.** Rest was pitches. No Teams messages were recorded for 29 Nov.\n"
            "Most emails go to AP (ap@example.com). Most of these emails go to AP (ap@example.com)."
        )
        p1 = ap.find(text, "   - Recent orders sit on PHIL02.")
        p2 = ap.find(text, "- **Everything else was noise.** Rest was pitches.")
        p3 = ap.find(text, "Most emails go to AP (ap@example.com).")
        patches = [
            ap.Patch(*p1, text[slice(*p1)], "w"),
            ap.Patch(*p2, text[slice(*p2)], "w"),
            ap.Patch(*p3, text[slice(*p3)], "w"),
        ]
        reply = (
            "1. Recent orders I read sit on PHIL02.\n"
            "2. Everything else in non-bulk mail was pitches, and no Teams messages were recorded for 29 Nov.\n"
            "3. Most emails go to AP (ap@example.com)."
        )
        done = ap.apply(text, patches, reply)
        self.assertIn("   - Recent orders I read sit on PHIL02.", done.text)
        self.assertIn("- Everything else in non-bulk mail was pitches, and no Teams messages were recorded for 29 Nov.", done.text)
        self.assertEqual(done.text.count("no Teams messages were recorded for 29 Nov."), 1)
        self.assertEqual(done.text.lower().count("ap@example.com"), 1)


if __name__ == "__main__":
    unittest.main()
