"""Question bank: grading rules, the TUNE/HOLDOUT split, stratified sampling, fail-closed
generation and the miner's question detection and reply-fact rule. No database: truth reads
are replaced by canned rows."""

from __future__ import annotations

import datetime as dt
import json
import os
import random
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from evals.qbank import bank, db, mine, runner
from evals.qbank.core import Family, num, spec, split_of, stratified
from evals.qbank.grade import grade


def item(**g):
    return {"grading": spec("rule", **g)}


class GradeTest(unittest.TestCase):
    def test_numbers_dates_currency_names(self):
        it = item(numbers=[num("12345.67", "owed", currency="USD")])
        self.assertTrue(grade(it, {"text": "They owe US$12,345.67."})[0])
        self.assertTrue(grade(it, {"text": "About 12.3k USD is open."})[0])
        self.assertFalse(grade(it, {"text": "They owe 12,345.67 CAD."})[0], "a contradicting currency fails")
        self.assertFalse(grade(it, {"text": "They owe 11,000 USD."})[0])
        count = item(numbers=[num(15, "orders")])
        self.assertFalse(grade(count, {"text": "Orders placed Nov 9-15, 2026: several."})[0], "a date's digits are no figure")
        self.assertFalse(grade(count, {"text": "There are 16 orders."})[0], "small counts are exact")
        names = item(names=[["ACME-1", "Widget Blue"], "OR100"], min_names=1)
        self.assertTrue(grade(names, {"text": "It holds the widget blue item."})[0])
        self.assertFalse(grade(names, {"text": "It holds a red gadget."})[0])
        # a file named only inside its link; a "CODE = Name" truth said by either side
        doc = item(names=["Inv 82012 - 82208.pdf"], min_names=1)
        self.assertTrue(grade(doc, {"text": "In MACYS > INVOICES: https://x.sharepoint.com/"
                                            "Operations/MACYS/INVOICES/Inv%2082012%20-%2082208.pdf"})[0])
        self.assertFalse(grade(doc, {"text": "https://x.sharepoint.com/INVOICES/Inv%2082013.pdf"})[0])
        port = item(names=["USSFB = Sanford, United States"], min_names=1)
        self.assertTrue(grade(port, {"text": "It loaded at Sanford, United States (port code USSFB)."})[0])
        self.assertFalse(grade(port, {"text": "It loaded at Toronto (CAYYZ)."})[0])
        dates = item(dates=["2026-11-03"], date_tol_days=1)
        for said in ("It was on 2026-11-03.", "Placed November 4, 2026.", "3 Nov 2026", "on 11/03/2026"):
            self.assertTrue(grade(dates, {"text": said})[0], said)
        self.assertFalse(grade(dates, {"text": "Placed November 6, 2026."})[0])

    def test_cannot_zero_and_states(self):
        cant = item(cannot=True)
        self.assertTrue(grade(cant, {"text": "I couldn't find any order with that number."})[0])
        self.assertTrue(grade(cant, {"text": "...", "outcome": "not_found"})[0])
        self.assertFalse(grade(cant, {"text": "Order OR9 is closed and shipped to the customer."})[0])
        zero = {"grading": spec("none", numbers=[num(0, "owed")], zero_ok=True)}
        self.assertTrue(grade(zero, {"text": "They have no open balance."})[0])
        self.assertTrue(grade(zero, {"text": "I found no supplier invoices against that PO."})[0], "a zero truth: 'none found' is right")
        self.assertFalse(grade(zero, {"text": "They owe 4,210.00 USD."})[0])
        state = item(must_any=("closed", "shipped"))
        self.assertTrue(grade(state, {"text": "That order shipped last week."})[0])
        self.assertFalse(grade(state, {"text": "It is still being picked."})[0])
        self.assertFalse(grade(item(numbers=[num(3, "n")]), None)[0])


class GradeLikeACarefulReaderTest(unittest.TestCase):
    """12-15 watch: right answers marked wrong (a count in words; a revenue total that states
    the documents it leaves out and what they come to), and wrong answers marked right (a count
    or a total found in an aside). Neither way may pass a wrong answer."""

    Q = "How many batches of that product are on hold?"

    def count(self, n):
        return {"question": self.Q, "turns": ["What product is batch B-1?", self.Q],
                "grading": spec("on hold", numbers=[num(n, "count")])}

    def test_a_count_in_words_is_a_count_of_the_asked_thing_only(self):
        self.assertTrue(grade(self.count(1), {"text": "One live Fit! Hand Soap (PT-FT500) batch is on hold: B-2. "
                                                      "Seven are marked on hold; six were cancelled."})[0])
        self.assertTrue(grade({**self.count(1), "turns": ["How many baches are on hold?"]},
                              {"text": "Only one batch is on hold."})[0], "a typo'd question still names batches")
        self.assertTrue(grade(self.count(25), {"text": "Twenty-five batches are on hold."})[0])
        for said in ("Three batches are on hold, the one you asked about included.",
                     "Three batches are on hold; one of them is new.",
                     "Three batches are on hold, a one-time hold each.",
                     "Three batches are on hold. Supplier number one shipped them.",
                     "Three batches are on hold. One hundred more were released.",
                     "Three batches are on hold. Only one supplier was late."):
            self.assertFalse(grade(self.count(1), {"text": said})[0], said)
        self.assertFalse(grade(self.count(4), {"text": "Five batches are on hold."})[0])
        self.assertFalse(grade({"grading": spec("n", numbers=[num(1, "count")])}, {"text": "One batch is on hold."})[0],
                         "with no question a word is never read as a count")

    def test_a_count_is_judged_on_the_headline_where_it_states_one(self):
        # 12-15 watch: the wrong product's batches, "None", passed a truth of 2 on a "2" further down
        said = ("**None. No live batch of Crown Shave Cream is on hold.** 121 were made.\n\n"
                "| Batch | Qty |\n|---|---|\n| B-9 | 2 |")
        self.assertFalse(grade(self.count(2), {"text": said})[0])
        self.assertFalse(grade(self.count(2), {"text": "**One live batch is on hold: B-2.** 2 more were cancelled."})[0])
        self.assertTrue(grade(self.count(2), {"text": "**2 batches are on hold: B-2 and B-3.** 6 were cancelled."})[0])
        self.assertTrue(grade(self.count(2), {"text": "Here is what I found.\n\nB-2 and B-3 are on hold, 2 in all."})[0],
                        "a headline with no count of the asked thing: the figure is read where it is")

    def total(self):
        return {"grading": spec("month", numbers=[num("713593.94", "revenue CAD", currency="CAD"),
                                                  num("567244.32", "revenue USD", currency="USD")], split_ok=True)}

    def test_a_stated_exclusion_meets_a_money_total_over_many_documents(self):
        f982 = ("In September 2026 we invoiced **CAD 458,367.42** and **USD 305,850.28** before tax, net of credit notes.\n\n"
                "| Currency | Invoices | Before tax |\n|---|---:|---:|\n| CAD | 303 | 458,367.42 |\n| USD | 28 | 305,850.28 |\n\n"
                "**Left out**\n- **Ten invoices dated 29 Sep, IN00000361-370, worth CAD 255,226.52 and USD 261,394.04.** "
                "Year-end entries reversed them.\n")
        self.assertTrue(grade(self.total(), {"text": f982})[0])
        led = ("We invoiced CAD 458,367.42 and USD 305,850.28.\n\n**Ten invoices I left out.** They are worth "
               "CAD 255,226.52 and USD 261,394.04.")
        self.assertTrue(grade(self.total(), {"text": led})[0], "a paragraph led by the exclusion")
        self.assertTrue(grade(self.total(), {"text": "CAD 713,593.94 and USD 567,244.32."})[0])
        wrong = {
            "no exclusion stated": "CAD 458,367.42 and USD 305,850.28.",
            "a tax split": "CAD 458,367.42 and USD 305,850.28; of that, tax is CAD 255,226.52 and USD 261,394.04.",
            "last month": "CAD 458,367.42 and USD 305,850.28 (last month CAD 255,226.52 and USD 261,394.04).",
            "a line list": "Totals: CAD 458,367.42 and USD 305,850.28.\n\n- Line 1: CAD 255,226.52\n- Line 2: USD 261,394.04",
            "excluded figure is the headline's pair, not the headline": "Left out: CAD 255,226.52 and USD 261,394.04. "
                                                                         "Also CAD 458,367.42 and USD 305,850.28 elsewhere.",
            "an exclusion off by cents": "CAD 458,367.42 and USD 305,850.28, excluding CAD 255,226.50 and USD 261,394.00.",
        }
        for why, said in wrong.items():
            self.assertFalse(grade(self.total(), {"text": said})[0], why)
        # a single record's amount has no scope: a stated exclusion never passes for a wrong total
        one = item(numbers=[num("1500.00", "total", currency="USD")])
        self.assertFalse(grade(one, {"text": "The total is USD 1,000.00, excluding USD 500.00 of freight."})[0])

    def test_money_stated_to_the_cent_is_the_truth_to_the_cent(self):
        # 12-08 watch: CAD 817,548.79 against 819,548.79 passed on the 1% tolerance
        cad = item(numbers=[num("819548.79", "revenue CAD", currency="CAD")])
        self.assertFalse(grade(cad, {"text": "Revenue was CAD 817,548.79."})[0])
        self.assertTrue(grade(cad, {"text": "Revenue was CAD 819,548.79."})[0])
        self.assertTrue(grade(cad, {"text": "Revenue was about CAD 820k."})[0], "a rounded figure keeps its tolerance")


class SplitAndSampleTest(unittest.TestCase):
    def test_split_is_by_instance_and_holdout_is_guarded(self):
        ids = [f"fam:{i}" for i in range(4000)]
        share = sum(split_of(i) == "holdout" for i in ids) / len(ids)
        self.assertTrue(0.17 < share < 0.23, share)
        self.assertEqual([split_of(i) for i in ids[:50]], [split_of(i) for i in ids[:50]])
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"QBANK_HOLDOUT": ""}):
            with self.assertRaises(SystemExit):
                runner.eligible("holdout", Path(d))
            with self.assertRaises(SystemExit):
                runner.eligible("all", Path(d))
            with mock.patch.dict(os.environ, {"QBANK_REPLICA": ""}), self.assertRaises(SystemExit):
                runner.main(["run", "--n", "1", "--out", d, "--api-args", "x", "--mint", "x", "--link", "x", "--conc", "6"])

    def test_sample_covers_every_stratum_without_loss_or_duplicates(self):
        rng = random.Random(0)
        items = [{"id": f"i{k}", "system": rng.choice("abcdefg") if k > 5 else "rare", "kind": rng.choice(("lookup", "count", "trap"))}
                 for k in range(3000)]
        strata = {(i["system"], i["kind"]) for i in items}
        for n in (1, 10, 60, 300):
            got = runner.sample(items, n, seed=3)
            self.assertEqual(len(got), n)
            self.assertEqual(len({i["id"] for i in got}), len(got))
            if n >= len(strata):
                self.assertEqual({(i["system"], i["kind"]) for i in got}, strata, "a rare stratum is never dropped")
        self.assertEqual(len(runner.sample(items[:20], 300, 1)), 20)
        rows = [{"k": i, "w": i} for i in range(300)]
        picked = stratified(rows, 30, random.Random(1))
        self.assertEqual(len(picked), 30)
        self.assertGreaterEqual(sum(r["w"] < 100 for r in picked), 9, "the low-activity third is sampled")


class GenerateFailsClosedTest(unittest.TestCase):
    def fam(self, asks=("Status of {order_number}?",)):
        return Family("t_status", "sales", "SalesOrder", "lookup", "POOL", "TRUTH", asks,
                      lambda rows, p: spec("s", must_any=(rows[0]["status"],)) if rows else None)

    def run_generate(self, fam, truth):
        def query(sql, params=None):
            return [{"order_number": "SO1", "w": 1}, {"order_number": "SO2", "w": 2}] if sql == "POOL" else truth(params)
        with mock.patch.object(bank, "families", return_value=[fam]), mock.patch.object(db, "query", side_effect=query):
            return bank.generate(1, 1.0, None, 2, log=lambda *_: None)

    def test_items_truth_and_stale(self):
        items = self.run_generate(self.fam(), lambda p: [{"status": "open"}] if p["order_number"] == "SO1" else [])
        by = {i["params"]["order_number"]: i for i in items}
        self.assertEqual(by["SO1"]["grading"]["must_any"], ["open"])
        self.assertTrue(by["SO2"]["stale"], "a truth that does not grade is never sampled")
        self.assertNotIn("open", json.dumps(self.fam().asks))
        # a refresh reads the family's current truth SQL, and a grade that breaks marks the item stale
        with tempfile.TemporaryDirectory() as d:
            bank.save(items, Path(d))
            fam2 = Family("t_status", "sales", "SalesOrder", "lookup", "POOL", "TRUTH2", self.fam().asks, lambda rows, p: rows[0]["gone"])
            seen = []
            with mock.patch.object(bank, "families", return_value=[fam2]), \
                    mock.patch.object(db, "query", side_effect=lambda sql, p=None: seen.append(sql) or [{"status": "open"}]):
                bank.refresh(2, Path(d), log=lambda *_: None)
            self.assertEqual(set(seen), {"TRUTH2"})
            self.assertTrue(all(i["stale"] for i in bank.all_items(Path(d))))

    def test_broken_family_and_lost_server_fail_closed(self):
        with self.assertRaises(bank.FamilyErrors):
            self.run_generate(self.fam(("Status of {no_such_slot}?",)), lambda p: [{"status": "open"}])
        def lost(p):
            raise db.TruthError("connect: OperationalError: no slot")
        with self.assertRaises(bank.FamilyErrors):
            self.run_generate(self.fam(), lost)
        with self.assertRaises(SystemExit):
            bank.generate(1, 1.0, {"no_such_family"}, 1, log=lambda *_: None)


class MineTest(unittest.TestCase):
    def test_question_detection_by_form(self):
        for q in ("Has the order shipped yet?", "can you check the PO status", "When is it due", "Is there stock left"):
            self.assertTrue(mine.is_question(q), q)
        for s in ("Thanks, shipped it yesterday.", "I will check tomorrow", "We need 40 cases.", "ok?"):
            self.assertFalse(mine.is_question(s), s)

    def test_an_amount_or_a_year_is_never_a_record_number(self):
        # 12-02 watch: "$1539.35" and "coded 2024" became supplier invoices 1539 and 2024
        self.assertEqual(mine.id_tokens("153170 shipping cost was $1539.35. What's the order for the $504.41?"),
                         ["153170"])
        self.assertEqual(mine.id_tokens("am I going with the last coded 2024 price or retail?"), [])
        self.assertEqual(mine.id_tokens("a total of 1,539 on 12/05"), [])
        self.assertEqual(mine.id_tokens("PO 4847 and OR1000117943, batch BC-26142I"),
                         ["PO4847", "PO-4847", "4847", "OR1000117943", "BC-26142I"])

    def test_a_mined_question_that_names_no_record_is_not_scored(self):
        # 12-15 watch: two bank items mined before the 12-02 reader fix kept a year and an amount
        # as their record; the refresh and the watch's grading drop them by that rule, said why
        def mined(q, key, kind="ap_doc"):
            return {"id": f"mined:{key}", "source": "mined", "family": f"mined_{kind}_original_amount", "question": q,
                    "params": {"kind": kind, "field": "original_amount", "key": key},
                    "truth_sql": mine.truth_sql(kind, "original_amount")}
        rows = [{"original_amount": "3600", "original_amount_currency": "CAD"}]
        with mock.patch.object(db, "query", return_value=rows):
            year = bank.resettle(mined("am I going with the last coded 2024 price or retail?", "2024"), dt.date(2026, 12, 15), {})
            amount = bank.resettle(mined("153170 shipping cost was $1539.35. Can you post it?", "1539"), dt.date(2026, 12, 15), {})
            named = bank.resettle(mined("How much is invoice 177073 for?", "177073"), dt.date(2026, 12, 15), {})
        for it in (year, amount):
            self.assertTrue(it["stale"])
            self.assertIn("no longer names its record", it["stale_reason"])
        self.assertFalse(named["stale"])
        self.assertEqual(named["grading"]["numbers"][0]["value"], "3600")
        # a named customer: its name in the question is its record; another customer's is not
        cust = {"question": "Is Northwind Traders paid up?", "params": {"kind": "customer", "field": "ar_owed", "key": "NW1"}}
        with mock.patch.object(db, "query", return_value=[{"name": "Northwind Traders Inc", "k": "NW1"}]):
            self.assertTrue(mine.names_record(cust))
            self.assertFalse(mine.names_record({**cust, "question": "Is Contoso paid up?"}))

    def test_reply_fact_picks_the_field_never_the_reply_value(self):
        rec = {"status": "closed", "customer": "Northwind Traders", "order_date": dt.date(2026, 10, 2),
               "required_date": dt.date(2026, 10, 20), "value": 1250, "value_currency": "USD"}
        self.assertEqual(mine.reply_matches("order", rec, "It should arrive Oct 21st", False), {"required_date"})
        self.assertEqual(mine.reply_matches("order", rec, "It is $1,250 for Northwind Traders", False), {"value", "customer"})
        self.assertEqual(mine.reply_matches("order", rec, "it's closed", False), set(), "a state word counts only for a status question")
        self.assertEqual(mine.reply_matches("order", rec, "yes, closed and shipped", True), {"status"})
        self.assertIn("%(key)s", mine.truth_sql("order", "required_date"))
        self.assertNotIn("2026", mine.truth_sql("order", "required_date"))


if __name__ == "__main__":
    unittest.main()
