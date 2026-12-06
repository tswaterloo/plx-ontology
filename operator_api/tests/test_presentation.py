"""The agent answer's words for a business reader (``operator_api.presentation``): talk
about the check removed, field paths, handles and codes relabelled, nothing added (no
figure, no fact), and a gated fact's checked phrase byte-identical. The inputs are the
replies a live smoke run showed a business user."""

from __future__ import annotations

from collections import Counter
import re
import unittest

from operator_api import presentation as p

LIVE_REPLIES = [
    ("The brief rules out four things, and the answer gate passed all four. The gate "
     "refused my claim for what it asks for first, so I've left that value null. The brief "
     "does list \"the grants map in the same shape as ontology-file-intake\" as the first "
     "item it needs back. The gate would not accept my quote for the full item, so I'm not "
     "stating it as a finding.\n\n- Nothing writes to Sage, Business Central, the NGen "
     "portals or SharePoint from this layer.\n- No second copy of invoice PDFs."),
    ("PO5455 is marked Complete, but I couldn't confirm it was received. The ingredient is "
     "Thamesurf SLES-30, not ES-2.\n\n- **Ingredient:** The PO's only line is \"Thamesurf "
     "SLES-30\" (`row.description`). The only ES-2 I found is in PO-Delivery-Window-Map.html."
     "\n- **Received:** The PO header status is \"Complete\" (`row.status`). I'm leaving "
     "them out of my answer values, so received quantity is null."),
    ("Its lateness can't be decided from what I can read.\n\n- **Status:** Business Central "
     "lists the PO as Open. The fully-received flag is false, but the answer gate wouldn't "
     "pass that flag as a claim, so it isn't cited here.\n- **Line 1:** 18 ordered and 1 "
     "received."),
    ("The Screening Process Map covers outside screening of blank bottles.\n\nI read it at "
     "original://nr-185a0c001b30#page=1 (row.content_text).\nmap_coverage: The screening "
     "process, from the blank PO back to the general ledger"),
]
LEAKS = re.compile(r"\bgate\b|\bclaims?\b|\bnull\b|row\.|://|`|\b[a-z]+_[a-z_]+\b", re.I)


def numbers(text):
    return Counter(re.findall(r"\d+(?:[.,]\d+)*", text))


class ReaderProse(unittest.TestCase):
    def test_the_live_replies_lose_every_internal_and_gain_nothing(self):
        for reply in LIVE_REPLIES:
            out, removed = p.reader_prose(reply)
            self.assertTrue(out, reply)
            self.assertIsNone(LEAKS.search(out), out)
            # only removed or relabelled: no figure that was not there, no new count
            self.assertFalse(numbers(out) - numbers(reply), out)
            # every word left was already in the reply, or is a relabel word
            relabel = {"the", "cited", "document", "record", "map", "coverage", "content",
                       "text", "description", "status", "po"}
            said = {w.lower() for w in re.findall(r"[A-Za-z]+", reply)}
            self.assertFalse({w.lower() for w in re.findall(r"[A-Za-z]+", out)}
                             - said - relabel, out)
        grants, _ = p.reader_prose(LIVE_REPLIES[0])
        self.assertIn("- No second copy of invoice PDFs.", grants)          # layout stays
        self.assertIn('"the grants map in the same shape as ontology-file-intake"', grants)
        status, removed = p.reader_prose(LIVE_REPLIES[2])
        self.assertEqual(removed, 1)
        self.assertIn("- **Line 1:** 18 ordered and 1 received.", status)
        self.assertIn("Business Central lists the PO as Open.", status)
        screening, _ = p.reader_prose(LIVE_REPLIES[3])
        self.assertIn("Map coverage: The screening process", screening)
        self.assertIn("I read it at the cited document.", screening)

    def test_a_quoted_passage_and_a_checked_value_keep_their_codes(self):
        out, _ = p.reader_prose('The file says "keep raw_data_v2 as is". Lot lot_a12 passed.',
                                values=["lot_a12"])
        self.assertEqual(out, 'The file says "keep raw_data_v2 as is". Lot lot_a12 passed.')

    def test_business_words_that_look_internal_stay(self):
        text = ("The NGen claim line stores the review comment. Q10 claims were reimbursed "
                "in full.")
        self.assertEqual(p.reader_prose(text), (text, 0))

    def test_freight_claims_and_yard_gates_are_business_and_stay(self):
        for text in ("The supplier accepted our claim for 40 damaged units.",
                     "The carrier rejected the freight claim, so no credit is due.",
                     "The container is held at the gate in Long Beach.",
                     "The gate passed the truck at 06:10.",
                     "Our warranty claim was refused by the vendor.",
                     "The clause is null and void after 2026-12-31.",
                     "The insurer passed the claim to its adjuster."):
            self.assertEqual(p.reader_prose(text), (text, 0), text)
        # the probe that flipped meaning: both sentences stay together
        pair = ("The carrier rejected the freight claim, so no credit is due. A credit note "
                "for 1,200 USD was later issued.")
        self.assertEqual(p.reader_prose(pair)[0], pair)

    def test_a_sentence_with_a_checked_phrase_or_figure_is_never_removed(self):
        text = "The answer gate passed 18 ordered. The answer gate passed it all."
        out, removed = p.reader_prose(text, values=["18"])
        self.assertEqual((out, removed), ("The answer gate passed 18 ordered.", 1))
        out, _ = p.reader_prose("The value claim says Thamesurf SLES-30.",
                                values=["Thamesurf SLES-30"])
        self.assertEqual(out, "The value claim says Thamesurf SLES-30.")

    def test_unexpected_input_reads_as_nothing(self):
        for value in (None, 7, "", "   "):
            self.assertEqual(p.reader_prose(value), ("", 0))


class GapWords(unittest.TestCase):
    def test_codes_and_handles_in_a_gap_read_as_words(self):
        self.assertEqual(p.plain_words("bc"), "Business Central")
        self.assertEqual(p.plain_words("graph mail"), "email")
        self.assertEqual(p.plain_words("original://nr-185a0c001b30"), "the cited document")
        self.assertEqual(p.plain_words("row.received_quantity"), "received quantity")
        self.assertEqual(p.plain_words("supplier confirmation"), "supplier confirmation")
        self.assertEqual(p.plain_words("PurchaseOrder.expected date"), "PO expected date")
        self.assertEqual(p.plain_words("PurchaseOrderLine.received quantity"),
                         "PO line received quantity")
        self.assertEqual(p.plain_words(None), "")


class FactText(unittest.TestCase):
    def test_field_names_keep_their_trade_acronyms(self):
        self.assertEqual(p.field_label("qc_status"), "QC status")
        self.assertEqual(p.field_label("bc_gst_amount"), "GST amount (BC)")
        self.assertEqual(p.field_label("lotText"), "Lot text")
        # a day and month in a name read as the app writes a day, either way round
        self.assertEqual(p.field_label("free_days_before_19dec"), "Free days before 19 Dec")
        self.assertEqual(p.field_label("booked_dec07"), "Booked 7 Dec")
        self.assertEqual(p.field_label("wk_dec14"), "Wk 14 Dec")
        self.assertEqual(p.field_label("from_21sept"), "From 21 Sep")
        # a month alone, a code, a day that is no day and a week count stay as they were
        for name, said in (("dec_total", "Dec total"), ("hist_4wk", "Hist 4wk"),
                           ("mar40_code", "Mar40 code"), ("q1_sales", "Q1 sales"),
                           ("may_orders", "May orders"), ("item_sku", "Item SKU")):
            self.assertEqual(p.field_label(name), said, name)

    def claim(self, label, phrase, field, citation, role=None):
        value = {"citation": citation, "field": field, "value": phrase}
        if role:
            value["role"] = role
        return {"text": f"{label}: {phrase}", "phrase": phrase, "citations": [citation],
                "value_claims": [value]}

    def test_labels_become_words_and_the_checked_phrase_stays_byte_identical(self):
        line = "api://public.app_purchase_order_line/%7B%22id%22%3A%22x%22%7D@g-1"
        bc_po = "bc://production/fbd2/purchaseOrders/a3b3@g-2"
        cases = [
            (self.claim("description", "Thamesurf SLES-30", "row.description", line),
             "PO line description: Thamesurf SLES-30"),
            (self.claim("text", "No second copy of invoice PDFs.", "text",
                        "original://co-81d7ee151c6e#page=3"),
             "No second copy of invoice PDFs."),
            (self.claim("status", "Complete", "row.status", bc_po), "PO status: Complete"),
            (self.claim("map_coverage", "The screening process", "text",
                        "original://nr-185a0c001b30#page=1"),
             "Map coverage: The screening process"),
            (self.claim("BC status", "Open", "row.status", bc_po, role="bc_status"),
             "BC status: Open"),
            (self.claim("ordered", "18 (recorded as \"18.00\")", "row.quantity", bc_po,
                        role="ordered_quantity"), "Ordered: 18 (recorded as \"18.00\")"),
            (self.claim("cost_amount_actual", "12 CAD", "cost_amount_actual",
                        "bc://production/fbd2/itemLedgerEntries/e1@g-3"),
             "Item ledger entry cost amount actual: 12 CAD"),
        ]
        # several records' same field: the claim's own name says whose it is
        task = "mc://live/tasks/TASK-3233@7e3f6f53ea5c2690-1"
        cases += [({**self.claim("stage", "merged", "row.stage", task),
                    "name": "task_3233_stage"}, "Task 3233 stage: merged"),
                  # a day the claim's name spells stays a day (dev 11-10, G-0110)
                  (self.claim("sage_sales_orders_on_or_before_2020_09_16", "20980", "",
                              "api://sage.oe_order_header/%7B%22orduniq%22%3A%221%22%7D@g-4"),
                   "Sage sales orders on or before 2020-09-16: 20980"),
                  (self.claim("orders_2024_13_40", "3", "",
                              "api://sage.oe_order_header/%7B%22orduniq%22%3A%221%22%7D@g-4"),
                   "Orders 2024 13 40: 3"),
                  ({**self.claim("stage", "merged", "row.stage", task), "name": "c1"},
                   "Stage: merged")]
        for claim, want in cases:
            got = p.fact_text(claim["text"], claim)
            self.assertEqual(got, want)
            self.assertTrue(got.endswith(claim["phrase"]))

    def test_a_line_that_is_not_label_and_phrase_is_left_as_it_is(self):
        claim = {"phrase": "Open", "value_claims": []}
        for text in ("The order is Open now", "", None):
            self.assertEqual(p.fact_text(text, claim), text)
        self.assertEqual(p.fact_text("status: Open", {"phrase": None}), "status: Open")


if __name__ == "__main__":
    unittest.main()


class FollowUps(unittest.TestCase):
    """What to ask next: only from the answer's own records, gaps and conflicts as shown
    to its reader; never a figure the answer does not name, never the question again."""

    @staticmethod
    def answer(subjects=(), not_found=(), conflicts=(), direct="", facts=(), hidden=None):
        from operator_api import models as m
        src = m.Source(system="BC", handle="bc://x/1", label="Record")
        return m.AnswerPayload(
            answer_id="a", question="q", outcome="partial", direct_answer=direct,
            facts=[m.Fact(text=t, sources=[src]) for t in facts],
            not_found=[m.NotFound(what=w, where_it_would_live=where) for w, where in not_found],
            hidden=hidden or m.Hidden(count=0, by_owner=[]),
            conflicts=[m.Conflict(field=f, values=[
                m.ConflictValue(value="a", source=src, trusted=False, why=""),
                m.ConflictValue(value="b", source=src, trusted=False, why="")])
                for f in conflicts],
            freshness=m.Freshness(as_of=None),
            subjects=[m.ObjectRef(object_id=f"{t}:{i}", type=t, label=label, open_url="/o")
                      for i, (t, label) in enumerate(subjects)],
            conversation_id="c", latency_ms=1)

    def test_records_gaps_and_conflicts_become_questions_without_repeating_the_answer(self):
        got = p.follow_ups("is po 4471 late", self.answer(
            subjects=[("PurchaseOrder", "4471"), ("Vendor", "Acme Resins Ltd")],
            not_found=[("Vendor confirmation of the ship date", "vendor mail")],
            direct="PO 4471 is late; ask Purchasing."))
        self.assertEqual(got, ["Who can confirm the vendor confirmation of the ship date "
                               "for PO 4471?", "What changed on PO 4471 recently?",
                               "What's still open with Acme Resins Ltd?"])
        got = p.follow_ups("what is the status of po 4471", self.answer(
            subjects=[("PurchaseOrder", "po 4471")], conflicts=["status"]))
        self.assertEqual(got[0], "Which system is right about the status of PO 4471?")
        self.assertLessEqual(len(got), p.MAX_FOLLOW_UPS)

    def test_ask_next_is_a_real_question_about_the_answers_records_or_none(self):
        # owner walk F1: a gap of an answer showing no record, worded as the question
        got = p.follow_ups("show me the latest emails from customers", self.answer(
            not_found=[("Email: latest messages from customers", "mail")]))
        self.assertEqual(got, [])
        got = p.follow_ups("show me the latest emails from customers", self.answer(
            subjects=[("Email", "Re: Fwd: PO 4471 ship date and the COA"),
                      ("Customer", "Acme Foods")],
            not_found=[("Email: latest messages from customers", "mail")]))
        self.assertEqual(got, ["What's still open with Acme Foods?",
                               "Who is our contact at Acme Foods?"])

    def test_nothing_unknown_or_unshown_becomes_a_question(self):
        from operator_api import models as m
        hidden = m.Hidden(count=2, by_owner=[m.HiddenOwner(owner_or_team="SECRET-TEAM",
                                                           count=2, named=True)])
        got = p.follow_ups("q", self.answer(
            subjects=[("PurchaseOrderLine", "line 1"), ("ItemMapping", "map"),
                      ("PurchaseOrder", "PurchaseOrder:bc.purchase_orders:{x}")],
            # a gap's generic words, a source's state and a figure no subject names
            not_found=[("A value the question asks for", "x"), ("Ship date", "source stale"),
                       ("Invoice of 18,901.08", "mail")],
            hidden=hidden))
        self.assertEqual(got, [])
        self.assertEqual(p.follow_ups("q", self.answer()), [])
        # an unknown record type still asks only generic, figure-free questions
        got = p.follow_ups("q", self.answer(subjects=[("Gizmo", "Blue gizmo")]))
        self.assertEqual(got, ["What's the latest on Blue gizmo?", "Who owns Blue gizmo?"])

    def test_the_reader_s_own_question_is_never_offered_back(self):
        got = p.follow_ups("Who should I chase about PO 4471?", self.answer(
            subjects=[("PurchaseOrder", "4471")]))
        self.assertNotIn("Who should I chase about PO 4471?", got)
        self.assertTrue(got)

    def test_any_number_of_records_gives_at_most_three_distinct_questions(self):
        for n in (1, 10, 60):
            got = p.follow_ups("q", self.answer(
                subjects=[("PurchaseOrder", str(1000 + i)) for i in range(n)],
                not_found=[(f"Receipt for PO {1000 + i}", "BC") for i in range(n)]))
            self.assertTrue(1 <= len(got) <= p.MAX_FOLLOW_UPS, (n, got))
            self.assertEqual(len(set(got)), len(got))
            self.assertTrue(all(q.endswith("?") for q in got))


class XmlEscapes(unittest.TestCase):
    def test_an_escaped_pair_is_one_character_and_a_lone_surrogate_is_never_shown(self):
        """API-015: ``_xD83D__xDE00_`` is one emoji; a lone surrogate (which no encoder
        accepts) reads as the replacement character, so the response always encodes."""
        self.assertEqual(p.shown_words("Ship_x0020_date _xD83D__xDE00_ ok"),
                         "Ship date \U0001F600 ok")
        for text in ("a _xD83D_ b", "a _xDE00_ b", "a _xDE00__xD83D_ b"):
            out = p.shown_words(text)
            out.encode("utf-8")   # raises on a lone surrogate
            self.assertNotIn("_x", out)
            self.assertIn("\ufffd", out)


class FloatNoise(unittest.TestCase):
    def test_a_float_s_noise_reads_as_its_figure_and_a_real_precision_stays(self):
        from operator_api import models as m
        self.assertEqual(p.shown_words("billed at 116.25000000000001 per KG, net "
                                       "18.599999999999998; 0.30000000000000004"),
                         "billed at 116.25 per KG, net 18.6; 0.3")
        for kept in ("pi 3.14159265358", "id 1.2345678.9", "SKU-116.25000000000001x",
                     "116.25"):
            self.assertEqual(p.shown_words(kept), kept)
        fact = m.Fact(text="Unit cost: 116.25000000000001",
                      sources=[m.Source(system="BC", handle="bc://x/1", label="PO line",
                                        fields={"directUnitCost": "116.25000000000001"})])
        shown = p.polished(fact)
        # the sentence reads rounded; the cited source stays exactly as the record holds it
        self.assertEqual((shown.text, shown.sources[0].fields["directUnitCost"],
                          shown.sources[0].handle),
                         ("Unit cost: 116.25", "116.25000000000001", "bc://x/1"))


    def test_a_real_figure_with_many_places_is_never_rounded(self):
        # WEB-003/API-014: a magnitude tolerance turned 100000000.1234567 into 100000000.1,
        # and a 29-digit figure raised InvalidOperation out of the cleanup
        for kept in ("total 100000000.1234567 CAD", "rate 1234.5678901",
                     "qty 12345678901234567890.123456789 kg", "0.12345678901234",
                     "x 99999999999999999999999999999.12345678"):
            self.assertEqual(p.shown_words(kept), kept)
        self.assertEqual(p.shown_words("-2.0000000000000004 and 1e5"), "-2 and 1e5")

class PeriodNoticeTest(unittest.TestCase):
    """An answer to a question about a period the data does not reach says so in one short
    note (after the answer, once per conversation: ``WorkspaceBackend._first_notice``),
    naming a lagging source only where it bears on the answer."""

    def test_period_past_the_data_or_a_lagging_source_is_said(self):
        from datetime import datetime, timezone
        from operator_api import models as m
        from operator_api.presentation import period_notice
        now = datetime(2026, 11, 5, 22, 0, tzinfo=timezone.utc)
        fresh = m.Freshness(as_of="2026-11-05T20:34:00Z", sources=[
            m.FreshnessSource(system="Email", as_of="2026-11-05T20:34:00Z"),
            m.FreshnessSource(system="Teams", as_of="2026-10-30T02:18:00Z")])
        self.assertEqual(period_notice("What did the supplier send today?", fresh, now),
                         "Note: the data runs to 5 Nov, 3:34 p.m. (some records last read: Teams 29 Oct).")
        self.assertEqual(period_notice("What was invoiced last month?", fresh, now),
                         "Note: Some records last read: Teams 29 Oct.")
        # A settled answer citing only mail: Teams lagging does not bear on it.
        self.assertEqual(period_notice("What did the supplier send today?", fresh, now,
                                       cited={"Email"}),
                         "Note: the data runs to 5 Nov, 3:34 p.m.")
        self.assertIsNone(period_notice("What was invoiced last month?", fresh, now,
                                        cited={"Email"}))
        # Not settled: what is missing may be in the lagging source, so it is named.
        self.assertEqual(period_notice("What was invoiced last month?", fresh, now,
                                       cited={"Email"}, settled=False),
                         "Note: Some records last read: Teams 29 Oct.")
        # Sources read to about the data's own cut-off are not listed beside it, however
        # far that cut-off is from the period's end: only one lagging the rest.
        stale = m.Freshness(as_of="2026-11-04T06:51:00Z", sources=[
            m.FreshnessSource(system="Email", as_of="2026-11-04T06:46:00Z"),
            m.FreshnessSource(system="BC", as_of="2026-11-04T06:51:00Z"),
            m.FreshnessSource(system="Teams", as_of="2026-10-30T02:18:00Z")])
        self.assertEqual(period_notice("What came in this week?", stale, now),
                         "Note: the data runs to 4 Nov, 1:51 a.m. (some records last read: Teams 29 Oct).")
        self.assertIsNone(period_notice("Who buys for the customer?", fresh, now))
        self.assertIsNone(period_notice("What is due next week?", fresh, now))  # not read
        current = m.Freshness(as_of="2026-11-05T21:55:00Z", sources=[
            m.FreshnessSource(system="Email", as_of="2026-11-05T21:55:00Z")])
        self.assertIsNone(period_notice("What came in today?", current, now))


class SourceWording(unittest.TestCase):
    def test_a_sources_paren_plural_and_spaced_percent_read_plainly(self):
        # the 11-21 walk: "1 open order(s) affected", "paid 23 % of cost"
        self.assertEqual(p.shown_words("Lot BC-1 is Rejected; 1 open order(s) affected."),
                         "Lot BC-1 is Rejected; 1 open order affected.")
        self.assertEqual(p.shown_words("3 open order(s) affected; batch(s) held"),
                         "3 open orders affected; batches held")
        self.assertEqual(p.shown_words("BE FIT NOW paid 23 % of cost"), "BE FIT NOW paid 23% of cost")
        for kept in ("23 %d", "a 100% match", "Order(S)", "see (s) below"):
            self.assertEqual(p.shown_words(kept), kept)
