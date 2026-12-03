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


class RepeatTests(unittest.TestCase):
    """12-03 (live answer e2de1390): the patched answer said "A1 American is still 'working
    on' payment ..." twice in its first paragraph: the reply for one sentence restated the
    sentence BEFORE it, which only the next one was compared with."""
    STALE = ('A1 American is still "working on" payment after being chased three more times '
             'in the last two weeks, and most of the others are writing about shipments.')
    TEXT = ("A1 American owes us 396,553.38. Of the ten customers, only Sahajan and Gleamin "
            "gave a payment date. " + STALE + " Sahajan pays on 4 Dec.\n\nThe table follows.")
    REPLY = ("1. Sahajan's payment is due in our bank on 4 Dec, and Gleamin says it will pay "
             'this week. A1 American is still "working on" payment after being chased three '
             "more times in the last two weeks. Most of the others are only writing to us "
             "about shipments.")

    def patch(self, text, needle):
        span = ap.sentence_with(text, needle)
        return ap.Patch(*span, text[slice(*span)], "why")

    def test_the_sentence_before_a_patch_that_the_reply_restates_goes(self):
        done = ap.apply(self.TEXT, [self.patch(self.TEXT, "Sahajan pays")], self.REPLY)
        self.assertEqual(done.text.count("A1 American is still"), 1)
        self.assertNotIn(self.STALE, done.text)
        self.assertEqual(done.restated, 1)
        self.assertIn("Of the ten customers, only Sahajan and Gleamin gave a payment date. "
                      "Sahajan's payment is due", done.text)
        self.assertTrue(done.text.endswith("\n\nThe table follows."))
        self.assertEqual(ap.repeated(done.text), [])

    def test_a_neighbour_with_another_figure_stays(self):
        text = "PO 123 is late by 5 days. PO 124 is fine."
        done = ap.apply(text, [self.patch(text, "PO 124")], "1. PO 124 is late by 5 days.")
        self.assertEqual(done.text, "PO 123 is late by 5 days. PO 124 is late by 5 days.")
        self.assertEqual(done.restated, 0)

    def test_no_answer_ships_a_sentence_twice(self):
        text = ("A1 American is still working on payment. Gleamin pays this week. "
                "A1 American is still  working on payment!\n\n| a | b |\n| a | b |\nYes. Yes.")
        out, n = ap.without_repeats(text)
        self.assertEqual(n, 1)
        self.assertEqual(out, "A1 American is still working on payment. Gleamin pays this "
                              "week.\n\n| a | b |\n| a | b |\nYes. Yes.")
        self.assertEqual(ap.without_repeats(out), (out, 0))

    def test_the_same_sentence_under_another_heading_is_another_fact_and_stays(self):
        text = ("### Ross\nNo emails were found in this period.\n\n"
                "### Jesse\nNo emails were found in this period.\n")
        self.assertEqual(ap.without_repeats(text), (text, 0))
        bullets = "- No emails were found in this period.\n- No emails were found in this period."
        self.assertEqual(ap.without_repeats(bullets), (bullets, 0))

    def test_a_neighbour_about_another_name_stays(self):
        text = "Acme shipped the order on time last week. Beta is late."
        done = ap.apply(text, [self.patch(text, "Beta is")],
                        "1. Beta shipped the order on time last week.")
        self.assertEqual(done.text, "Acme shipped the order on time last week. "
                                    "Beta shipped the order on time last week.")
        self.assertEqual(done.restated, 0)
        self.assertFalse(ap._restated("Acme shipped the order on time last week.",
                                      ["Beta shipped the order on time last week."]))


    def test_adjacent_short_sentence_duplicate_on_same_line_is_removed(self):
        # 12-03 live Dandylion check: answer opened "Mostly, yes. Mostly, yes."
        self.assertEqual(ap.without_repeats("Mostly, yes. Mostly, yes."), ("Mostly, yes.", 1))
        self.assertEqual(
            ap.without_repeats("Mostly, yes. Mostly, yes. Most shipments arrived on time."),
            ("Mostly, yes. Most shipments arrived on time.", 1),
        )
        self.assertEqual(
            ap.without_repeats("Mostly, yes. Mostly, yes. Mostly, yes."),
            ("Mostly, yes.", 2),
        )
        # Non-adjacent short (<4 words) sentences and different-line repeats stay
        non_adj = "Mostly, yes. Details below. Mostly, yes."
        self.assertEqual(ap.without_repeats(non_adj), (non_adj, 0))
        two_lines = "Mostly, yes.\nMostly, yes."
        self.assertEqual(ap.without_repeats(two_lines), (two_lines, 0))
        # Single-word sentences stay
        self.assertEqual(ap.without_repeats("Yes. Yes."), ("Yes. Yes.", 0))


if __name__ == "__main__":
    unittest.main()
