"""The answer's sources list: each source says which sentences of the answer it backs and
where it was read (``ask_backs``, run by ``ask_queries.present`` on every answer given and
every kept turn reopened). Shapes as the 12-05 QC-lots answer kept them."""
from __future__ import annotations

import time
import unittest
from unittest import mock

from operator_api import ask_queries as aq

LOTS = "sql://" + "ac" * 10
STOCK = "sql://" + "d6" * 10
MAIL = "graph-mail://box/AAkALgAA"

TEXT = (
    "62 raw material lots are blocked right now: 46 in quarantine and 16 rejected.\n\n"
    "| Material | Short |\n|---|---|\n| R-0433 SLES | -640.6 kg |\n\n"
    "Decision pending: aloe vera powder R-0011 (PO 5563).\n\n"
    "Nothing else was scheduled for Nov–Dec 2026.\n\n"
    "Lavender fragrance T-7866 is held too."
)


def _answer(evidence: list[dict]) -> dict:
    return {
        "direct_answer": TEXT,
        "cited": [
            {"about": "lots", "result": LOTS, "records": 2, "as_of": "2026-12-05T11:12:40+00:00",
             "columns": ["qc_status", "n", "newest"],
             "rows": [["Quarantine", "46", "2026-12-04"], ["Rejected", "16", "2026-11-30"]]},
            {"about": "stock", "result": STOCK, "records": 2, "as_of": "2026-12-05T09:23:13+00:00",
             "columns": ["item_code", "material", "on_hand"],
             "rows": [["R-0433", "Sodium Laureth Sulfate", "-640.613"],
                      ["R-0011", "Aloe vera powder", "71.9"]]},
            {"about": "mail, Teams and documents", "records": 1,
             "columns": ["citation", "kind", "title", "snippet"],
             "rows": [[MAIL, "Email", "Re: aloe", "Discrepancy on PO#5563 lot, see 02 December 2026"]]},
        ],
        "evidence": evidence,
    }


def _tf(backs: list[dict]) -> list[dict]:
    """A source's backs as text and figures (the raw sentence is checked on its own)."""
    return [{"text": b["text"], "figures": b["figures"]} for b in backs]


def _item(handle: str, title: str, system: str = "Portal") -> dict:
    return {"handle": handle, "system": system, "kind": "Record", "title": title}


class SourcesBack(unittest.TestCase):

    def test_each_source_backs_its_sentences_and_says_where_it_was_read(self):
        got = aq.present(_answer([
            _item(LOTS, "Computed from lots (2 rows)", "Query"),
            _item("api://public.receipt_raw_material/1", "Lot R-0433"),
            _item(MAIL, "Re: aloe", "Email"),
            _item("api://public.app_batch_record/9", "Portal batch BC-26327D"),
        ]))
        lots, lot, mail, batch = got["evidence"]
        # a query result: the sentence whose figures its rows hold (46, 16, and 62 as the
        # total of their column), never the sentence whose only match is a date's year (2026)
        self.assertEqual(lots["read_in"], [0])
        self.assertEqual([b["figures"] for b in lots["backs"]], [["62", "46", "16"]])
        self.assertTrue(lots["backs"][0]["text"].startswith("62 raw material lots"))
        # a record: only the sentence naming it, with what its row holds there (rounded to
        # the places printed: -640.613 as -640.6), a table row said as its cells
        self.assertEqual(lot["read_in"], [1])
        self.assertEqual(_tf(lot["backs"]), [{"text": "R-0433 SLES · -640.6 kg",
                                         "figures": ["R-0433", "-640.6"]}])
        # the sentence as the answer's text writes it, for the app to mark with the number
        self.assertEqual(lot["backs"][0]["sentence"], "| R-0433 SLES | -640.6 kg |")
        self.assertIn(lot["backs"][0]["sentence"], TEXT)
        # a search hit: its own row (by citation) is where it was read; it shares only the
        # number 5563 with the sentence and names none of its records, so backs nothing
        self.assertEqual(mail["read_in"], [2])
        self.assertEqual(mail["backs"], [])
        # read by no result the answer kept and named nowhere: nothing claimed for it
        self.assertEqual((batch["backs"], batch["read_in"]), ([], []))

    def test_a_sentence_goes_to_the_result_holding_most_of_its_figures(self):
        # 12-05 QC answer: the lots summary held 150 (expired lots) by chance; the batches
        # result held both 59 and 150 of "Only 59 of the 150 unmade batches"
        ans = _answer([_item(LOTS, "Computed from lots", "Query"),
                       _item("sql://" + "f0" * 10, "Computed from batches", "Query")])
        ans["direct_answer"] += "\n\nOnly 59 of the 150 unmade batches have a formula."
        ans["cited"][0]["rows"].append(["Expired", "150", "2025-09-29"])
        ans["cited"].append({"about": "batches", "result": "sql://" + "f0" * 10, "records": 1,
                             "columns": ["unmade", "with_formula"], "rows": [["150", "59"]]})
        lots, batches = aq.present(ans)["evidence"]
        self.assertNotIn("Only 59", " ".join(b["text"] for b in lots["backs"]))
        self.assertEqual(_tf(batches["backs"]), [{"text": "Only 59 of the 150 unmade batches have "
                                                     "a formula.", "figures": ["59", "150"]}])

    def test_a_one_row_result_never_backs_a_one_by_its_row_count(self):
        # 12-09 supplier answer: a 1-row lots read (6.44 KG) backed "1% salicylic acid" and
        # "about 1 kg per litre" by its row count; its 6.44 still backs its own sentence
        ans = _answer([_item("sql://" + "e1" * 10, "Computed from lots (1 row)", "Query")])
        ans["direct_answer"] += ("\n\nTheir formulas use 0.5% and 1% salicylic acid.\n\n"
                                 "We have 6.44 kg in one lot.")
        ans["cited"].append({"about": "lots", "result": "sql://" + "e1" * 10, "records": 1,
                             "columns": ["kind", "qty", "unit"], "rows": [["lot", "6.44", "KG"]]})
        (lots,) = aq.present(ans)["evidence"]
        self.assertEqual([b["figures"] for b in lots["backs"]], [["6.44"]])

    def test_a_record_marks_its_own_number_never_another_records_in_its_row(self):
        # 12-05 order-risk answer: OR1000154221's rows also hold the 7 other orders' numbers
        ans = _answer([_item("api://public.sales_order/1", "Portal sales order SO-1001")])
        ans["direct_answer"] = "Orders SO-1001 and SO-1002 are short 12 cases."
        ans["cited"].append({"about": "orders", "records": 1, "columns": ["order", "with", "short"],
                             "rows": [["SO-1001", "SO-1002", "12"]]})
        (order,) = aq.present(ans)["evidence"]
        self.assertEqual(order["backs"][0]["figures"], ["SO-1001", "12"])

    def test_a_table_row_is_quoted_as_the_cells_the_source_backs(self):
        ans = _answer([_item("api://public.receipt_raw_material/1", "Lot R-0433")])
        ans["direct_answer"] = ("| Material | Lots | Short | Orders |\n|---|---|---|---|\n"
                                "| R-0433 SLES | 14780-14781 | -640.6 kg | OR1000154065, OR1000154145 |")
        (lot,) = aq.present(ans)["evidence"]
        self.assertEqual(_tf(lot["backs"]), [{"text": "R-0433 SLES \u00b7 -640.6 kg",
                                         "figures": ["R-0433", "-640.6"]}])

    def test_email_threads_are_read_once_through_the_readers_door(self):
        from operator_api import ask_backs
        a1 = {"evidence": [{"handle": "graph-mail://m/1", "system": "Email"},
                           {"handle": "api://public.lot/1", "system": "Portal"}]}
        a2 = {"evidence": [{"handle": "graph-mail://m/2", "system": "Email"},
                           {"handle": "graph-mail://m/3", "system": "Email"}]}
        got = {"columns": ["handle", "thread", "message_id"],
               "rows": [{"cells": ["graph-mail://m/1", "conv-A", "<1@x>"]},
                        {"cells": ["graph-mail://m/2", "conv-A", "<2@x>"]},
                        {"cells": ["graph-mail://m/3", None, "<3@x>"]}]}
        with mock.patch("operator_api.insights.read_sql", return_value=got) as read:
            ask_backs.threads("backend", "reader", [a1, a2])
        read.assert_called_once()
        self.assertEqual(read.call_args[0][:2], ("backend", "reader"))
        self.assertIn("FROM emails WHERE handle IN", read.call_args[0][2])
        self.assertEqual([it.get("thread") for it in a1["evidence"] + a2["evidence"]],
                         ["conv-A", None, "conv-A", "<3@x>"])
        # a read that fails leaves every message on its own, said in the log
        a3 = {"evidence": [{"handle": "graph-mail://m/'4", "system": "Email"}]}
        with mock.patch("operator_api.insights.read_sql", side_effect=RuntimeError("door")), \
                self.assertLogs("operator_api.ask_backs", "WARNING"):
            ask_backs.threads("backend", "reader", [a3])
        self.assertNotIn("thread", a3["evidence"][0])

    def test_a_message_never_takes_a_figure_a_result_holds(self):
        # 12-05 order-risk answer: a status email's text held 6, 2 and 5,000 by chance and
        # outranked the query results that read them
        ans = _answer([_item(LOTS, "Computed from lots", "Query"), _item(MAIL, "Re: aloe", "Email")])
        ans["cited"][2]["rows"][0][3] = "46 cartons left, 7 more, lot R-0011 on PO#5563"
        ans["direct_answer"] += "\n\n7 more cartons are due."
        lots, mail = aq.present(ans)["evidence"]
        self.assertEqual([b["figures"] for b in lots["backs"]], [["62", "46", "16"]])
        # it names R-0011 (and holds 5563 there); "7 more cartons" names no record it holds
        self.assertEqual([b["figures"] for b in mail["backs"]], [["R-0011", "5563"]])

    def test_each_source_lists_its_own_facts_the_answer_uses(self):
        ans = _answer([_item(LOTS, "Computed from lots", "Query"),
                       _item("api://public.receipt_raw_material/1", "Lot R-0433")])
        ans["cited"][1]["columns"].append("unit")
        for r in ans["cited"][1]["rows"]:
            r.append("KG")
        lots, lot = aq.present(ans)["evidence"]
        # a grouped result: each figure named by its row
        self.assertEqual([(f["label"], f["value"]) for f in lots["facts"]],
                         [("Quarantine", "46"), ("Rejected", "16")])
        # a record: the figure as the answer writes it, with the unit the answer writes after
        # it when the row holds that unit; never its own number (the title says it)
        self.assertEqual(lot["facts"], [{"column": "on_hand", "value": "-640.6 kg",
                                         "figure": True, "label": "", "phrase": None}])

    def test_a_made_up_column_is_named_by_the_answer_or_left_out_and_zeros_need_saying(self):
        # 12-05 order-risk answer: "Open due 2w", "Dvs5004 cases" and five coincidental zeros
        ans = _answer([_item("sql://" + "5a" * 10, "Computed from sales orders", "Query")])
        ans["direct_answer"] = ("None of the 579 open orders falls in it; 469 have no required "
                                "date, and 94 are already past due. Stock on hand is 0 for 3.")
        ans["cited"].append({"about": "sales orders", "result": "sql://" + "5a" * 10, "records": 1,
                             "work": {"views": ["sales_orders"]},
                             "columns": ["open_orders", "open_undated", "open_past",
                                         "open_due_2w", "status", "on_hand"],
                             "rows": [["579", "469", "94", "0", "open", "0"]]})
        (orders,) = aq.present(ans)["evidence"]
        said = [f["phrase"] or f["column"] for f in orders["facts"]]
        # every figure the answer names in its own words; the zero only where the answer says
        # what is zero, once (a second zero cell, "open due 2w", is not shown)
        self.assertEqual(said, ["None of the 579 open orders falls in it", "469 have no required date",
                                "94 are already past due", "Stock on hand is 0 for 3", "status"])
        self.assertNotIn("open_due_2w", [f["column"] for f in orders["facts"]])

    def test_a_kept_title_retains_the_original_record_and_system(self):
        for system in ("Portal", "Sage"):
            title = f"{system} oe order header W1000005571 · Calgary"
            ans = _answer([_item(f"api://{system.lower()}.oe_order_header/1", title, system)])
            self.assertEqual(aq.present(ans)["evidence"][0]["title"], title)

    def test_a_figure_no_source_holds_is_claimed_by_none(self):
        got = aq.present(_answer([_item(LOTS, "Computed from lots", "Query"),
                                  _item(STOCK, "Computed from stock", "Query")]))
        claimed = {f for it in got["evidence"] for b in it["backs"] for f in b["figures"]}
        self.assertNotIn("T-7866", claimed)
        self.assertNotIn("2026", claimed)

    def test_a_list_item_marker_is_never_a_backed_sentence(self):
        """12-09 walk: "1." of a numbered list was split off as a sentence holding the
        figure 1, backed by every source holding a 1, and the app marked it inside
        "the 1.25 rate". The list's items are the sentences; their markers are syntax."""
        from operator_api import ask_backs
        text = ("Here is the memo.\n\n1. Fhernandosh is down 11.3% to 1,226,842.47 CAD.\n"
                "2) Thames rose 184.3%.\n- 3 bills came late.\n\n"
                "USD bills are converted at the 1.25 rate.")
        self.assertEqual([s[4] for s in ask_backs._sentences(text)],
                         ["Fhernandosh is down 11.3% to 1,226,842.47 CAD.",
                          "2) Thames rose 184.3%.", "- 3 bills came late.",
                          "USD bills are converted at the 1.25 rate."])

    def test_unexpected_shapes_fail_closed(self):
        odd = _answer([{"handle": None, "title": None}, _item(LOTS, "x", "Query")])
        odd["cited"].append({"columns": None, "rows": None})
        odd["cited"].append("not a table")
        got = aq.present(odd)
        for it in got["evidence"]:
            # either worked out or left without a trail; never a claim from a broken table
            self.assertTrue(all(isinstance(b["figures"], list) for b in it.get("backs", [])))
        none = aq.present({"direct_answer": TEXT, "evidence": [_item(LOTS, "x")]})
        self.assertEqual(none["evidence"][0]["backs"], [])

    def test_a_payload_item_gets_its_own_model(self):
        from operator_api import models as m
        item = m.EvidenceItem(handle=LOTS, system="Query", kind="Calculation", title="lots")
        ns = _answer([])
        ns["evidence"] = [item]
        aq.present(ns)
        self.assertIsInstance(item.backs[0], m.EvidenceBack)
        self.assertEqual(item.model_dump()["backs"][0]["figures"], ["62", "46", "16"])

    def test_every_source_is_worked_out_at_1_10_60(self):
        for n in (1, 10, 60):
            items = [_item("api://public.receipt_raw_material/%d" % i, "Lot R-0433")
                     for i in range(n)]
            started = time.monotonic()
            got = aq.present(_answer(items))
            self.assertLess(time.monotonic() - started, 2.0)
            self.assertEqual(len(got["evidence"]), n)
            self.assertTrue(all(it["read_in"] == [1] and len(it["backs"]) == 1
                                for it in got["evidence"]))


LINES = "sql://" + "5e" * 10


class HostTableMarks(unittest.TestCase):
    """12-05 walk: a host-printed table had its sources marked on its header cell ("Line"
    with three marks) and on every row's label. A host table is one unit: its rows back as
    rows, and their sources are marked once, at the model's sentence that introduces it."""

    @staticmethod
    def answered(text):
        from operator_api import ask_show
        table = ask_show.md_table(["Line", "Free weekdays", "Free days before 19 Dec"],
                                  [["10", "2", "19"], ["5", "8", "11"]])
        return aq.present({
            "direct_answer": text.format(table=table),
            "cited": [{"about": "lines", "result": LINES, "records": 2,
                       "columns": ["line", "free_weekdays", "free_days"],
                       "rows": [["10", "2", "19"], ["5", "8", "11"]]}],
            "evidence": [_item(LINES, "Computed from lines (2 rows)", "Query")]})

    def test_a_host_table_s_sources_are_marked_once_at_the_model_s_sentence(self):
        said = "Free days per line are in the table below."
        got = self.answered(said + "\n\n{table}")
        backs = got["evidence"][0]["backs"]
        # its rows back as rows (the panel quotes them), its header never (the host's names)
        self.assertEqual([b["figures"] for b in backs], [["10", "2", "19"], ["5", "8", "11"]])
        self.assertTrue(backs[0]["text"].startswith("10"))
        # every mark goes to the sentence that introduces the table, never to a cell
        self.assertEqual({b["sentence"] for b in backs}, {said})
        self.assertIn(said, got["direct_answer"])

    def test_a_table_with_no_words_before_it_is_marked_at_its_caption_or_not_at_all(self):
        from operator_api import ask_show
        caption = f"{ask_show.HOST_MARK} 2 of 9 rows."
        got = self.answered(caption + "\n\n{table}")
        self.assertEqual({b["sentence"] for b in got["evidence"][0]["backs"]}, {caption})
        bare = self.answered("{table}")
        backs = bare["evidence"][0]["backs"]
        self.assertEqual(len(backs), 2)
        self.assertEqual({b["sentence"] for b in backs}, {""})


if __name__ == "__main__":
    unittest.main()


class ResultOpensAtItsRows(unittest.TestCase):
    """12-05 QC answer: "62 blocked lots" opened a page of all 8,950 lots, junk keys first."""

    def test_the_link_names_the_rows_the_figures_came_from(self):
        ans = _answer([dict(_item(LOTS, "Computed from lots", "Query"),
                            open_url="/source?handle=x")])
        (lots,) = aq.present(ans)["evidence"]
        self.assertEqual(lots["open_url"],
                         "/source?handle=sql%3A%2F%2F" + "ac" * 10 + "%23rows%3D0%2C1")

    def test_the_records_kept_are_the_groups_of_those_rows(self):
        where = aq._groups_where({"grouped_by": ["1", "on_hold"]},
                                 ["qc_status", "on_hold", "n"],
                                 [["Quarantine", "True", "46"], ["Rejected", None, "16"]],
                                 ["lot_number", "qc_status", "on_hold"])
        self.assertEqual(where, "((lower(CAST(\"qc_status\" AS text)) = 'quarantine' AND "
                                "lower(CAST(\"on_hold\" AS text)) = 'true') OR "
                                "(lower(CAST(\"qc_status\" AS text)) = 'rejected' AND "
                                "\"on_hold\" IS NULL))")
        # a group by anything but the view's own columns: its records are the whole result's
        self.assertIsNone(aq._groups_where({"grouped_by": ["lower(x)"]}, ["a"], [["1"]], ["a"]))
        # a quote in a value stays a value
        self.assertIn("'o''brien'", aq._groups_where({"grouped_by": ["1"]}, ["name"],
                                                     [["O'Brien"]], ["name"]))

    def test_an_unknown_access_change_is_not_said(self):
        self.assertFalse(aq._access_changed(object(), object(), {"door_mark": None}))


class EachSourceIsItsOwnRecord(unittest.TestCase):
    """12-05 review: a lot listed as "Lot R-0433" (its item's code) and a BC product showing
    the lot's QC status. A record a result's row carries by handle is titled by its own
    number and holds only its own rows; a record no row carries is found by its number only
    in results whose rows carry no handle."""

    LOT_ROWS = "sql://" + "e8" * 10
    ITEMS = "sql://" + "d6" * 10
    LOT = "api://public.receipt_raw_material/%7B%22id%22%3A12491%7D@5a1c29f59e06162d-131078"
    BLANK = "api://public.receipt_raw_material/%7B%22id%22%3A12389%7D@5a1c29f59e06162d-44969"
    PRODUCT = "bc://production/co/items/277e@ae95-169736"
    TEXT = ("| Material | Held lot | Stock on hand |\n|---|---|---|\n"
            "| R-0433 SLES | 14780-14781, quarantined (received 30 Nov 2026) | -640.6 kg |\n\n"
            "R-0322 has a held lot too.")

    def _answer(self, lot_version: str = "@5a1c29f59e06162d-131078") -> dict:
        lot = self.LOT.split("@")[0] + lot_version
        return {
            "direct_answer": self.TEXT,
            "cited": [
                {"result": self.LOT_ROWS, "records": 2,
                 "columns": ["lot_number", "item_code", "qc_status", "received_date", "handle"],
                 "rows": [["14780-14781", "R-0433", "Quarantine", "2026-11-30", lot],
                          ["N", "R-0322", "Quarantine", "2026-11-16", self.BLANK]]},
                {"result": self.ITEMS, "records": 1,
                 "columns": ["item_code", "on_hand", "unit"],
                 "rows": [["R-0433", "-640.6", "kg"]]},
            ],
            "evidence": [
                {"handle": self.LOT, "system": "Portal", "kind": "Lot", "title": "Lot R-0433"},
                {"handle": self.BLANK, "system": "Portal", "kind": "Lot", "title": "Lot R-0322"},
                {"handle": self.PRODUCT, "system": "BC", "kind": "Product", "title": "Product R-0433"},
            ],
        }

    def test_a_lot_is_titled_by_its_own_number_and_holds_its_own_facts(self):
        got = aq.present(self._answer())
        lot, blank, product = got["evidence"]
        self.assertEqual(lot["title"], "Lot 14780-14781 · R-0433")
        facts = {f["column"]: f["value"] for f in lot["facts"]}
        self.assertEqual(facts.get("qc_status"), "Quarantine")
        self.assertNotIn("item_code", facts)          # the title says what it is of
        self.assertNotIn("on_hand", facts)            # the item's stock is the product's
        # a placeholder number ("N") is none: the lot is said as of its item, never as it
        self.assertEqual(blank["title"], "Lot of R-0322")

    def test_the_product_never_takes_its_lots_cells(self):
        got = aq.present(self._answer())
        product = got["evidence"][2]
        cols = {f["column"] for f in product["facts"]}
        self.assertNotIn("qc_status", cols)
        self.assertNotIn("received_date", cols)
        self.assertEqual(product["read_in"], [1])     # the item's own row only
        self.assertIn("on_hand", cols)

    def test_distinct_source_fragments_and_opaque_suffixes_keep_their_own_rows(self):
        version = "@0123456789abcdef-1"
        for first, second in (
            ("graph-mail://box/m@v#attachment=a", "graph-mail://box/m@v#attachment=b"),
            ("graph-mail://box/m@v", "graph-mail://box/m@v#attachment=a"),
            ("graph-mail://box/m@old", "graph-mail://box/m@new"),
            ("graph-mail://people/person/a@one.invalid", "graph-mail://people/person/a@two.invalid"),
            ("sharepoint://drive/file@x#page=1", "sharepoint://drive/file@x#page=2"),
            ("api://a/b@5a1c-1", "api://a/b@5a1c-2"),
            ("api://a/b" + version + "#amount", "api://a/b" + version + "#tax"),
        ):
            with self.subTest(first=first):
                answer = {"direct_answer": "Two sources.",
                          "evidence": [_item(first, "First"), _item(second, "Second")],
                          "cited": [{"columns": ["citation"], "rows": [[h]]}
                                    for h in (first, second)]}
                got = aq.present(answer)
                self.assertEqual([item["read_in"] for item in got["evidence"]], [[0], [1]])
                self.assertEqual(got["direct_answer"], "Two sources.")


    def test_exact_primary_wins_across_reads_with_all_its_rows_and_reopens(self):
        from copy import deepcopy
        a = self._answer()
        stale = deepcopy(a["cited"][0])
        stale["rows"][0][0] = "34567-34568"
        stale["rows"][0][-1] = self.LOT.partition("@")[0] + "@0123456789abcdef-1"
        stale["rows"][0][2] = "Earlier"
        extra = deepcopy(a["cited"][0])
        extra["rows"] = [[*extra["rows"][0]], [*extra["rows"][0]]]
        a["cited"] = [stale, a["cited"][0], extra]
        got = aq.present(a)
        lot = got["evidence"][0]
        self.assertEqual(lot["title"], "Lot 14780-14781 · R-0433")
        self.assertEqual(lot["read_in"], [1, 2])
        self.assertNotIn("Earlier", [f["value"] for f in lot["facts"]])
        before = deepcopy(got["evidence"])
        self.assertEqual(aq.present(got)["evidence"], before)

    def test_ambiguous_versions_never_fall_back_to_title_or_first_result(self):
        from copy import deepcopy
        a = self._answer(lot_version="@0123456789abcdef-1")
        second = deepcopy(a["cited"][0])
        second["rows"][0][-1] = self.LOT.partition("@")[0] + "@0123456789abcdef-2"
        a["cited"].append(second)
        lot = aq.present(a)["evidence"][0]
        self.assertEqual(lot["title"], "Lot R-0433")
        self.assertEqual((lot["read_in"], lot["facts"], lot["backs"]), ([], [], []))

    def test_primary_only_duplicates_and_no_prose_identity(self):
        for cols, row in (
            (["handle", "file_handle", "notes"], [self.BLANK, self.LOT, self.LOT]),
            (["handle", "citation"], [None, self.LOT]),
            (["handle", "HANDLE"], [self.LOT, self.BLANK]),
            (["handle", "handle"], [self.LOT, self.LOT]),
            (["notes"], [self.LOT]),
        ):
            with self.subTest(cols=cols):
                a = {"direct_answer": "Read.", "cited": [{"columns": cols, "rows": [row]}],
                     "evidence": [_item(self.LOT, "Source")]}
                self.assertEqual(aq.present(a)["evidence"][0]["read_in"], [])

    def test_single_spelling_matches_all_lines_but_never_a_different_fragment(self):
        from operator_api.ask_backs import _Rows, _citing
        base = "api://a/item@name"
        rows = _Rows({"columns": ["handle"], "rows": [
            [base + "@0123456789abcdef-1#amount"], [base + "@0123456789abcdef-1#amount"],
            [base + "@0123456789abcdef-1#tax"], [base + "@0123456789abcdef-1"]]})
        self.assertEqual(_citing([rows], base + "@fedcba9876543210-2#amount"), {0: [0, 1]})

    def test_file_search_and_saved_sql_row_remain_separate(self):
        file = "sharepoint://drive/item@tag#page=2"
        saved = LOTS + "#saved=1.9." + "a"*64
        a = _answer([_item(file, "File", "File"), _item(saved, "Saved", "Query")])
        a["cited"].append({"columns": ["file_handle", "note"], "rows": [[file, saved]]})
        file_item, sql = aq.present(a)["evidence"]
        self.assertEqual(file_item["read_in"], [3])
        self.assertEqual(sql["read_in"], [0])
        self.assertEqual([b["figures"] for b in sql["backs"]], [["16"]])

    def test_real_search_union_selects_per_hit_and_reopens(self):
        from copy import deepcopy
        from operator_api import simple_ask
        a, b, c, d = (f"sharepoint://drive/{n}@tag" for n in "abcd")
        web = "https://example.invalid/file"
        sql_slots = []
        tables, _ = simple_ask._cited([
            {"name": "plx.search", "result": {"documents": [
                {"citation": a, "handle": d}, {"file_handle": b}, {"url": web}]}},
            {"name": "plx.search", "result": {"documents": [
                {"handle": c}, {"citation": b}]}},
            {"name": "plx.sql", "result": {"columns": ["handle", "citation"],
                                           "rows": [{"cells": [d, a]}]}},
        ], sql_tables=sql_slots)
        self.assertEqual(sql_slots, [2])
        answer = {"direct_answer": "Read.", "cited": tables, "_sql_tables": sql_slots,
                  "evidence": [_item(h, "File", "File") for h in (a, b, c, d, web)]}
        got = aq.present(answer)
        self.assertEqual([it["read_in"] for it in got["evidence"]], [[0], [0, 1], [1], [2], [0]])
        before = deepcopy(got["evidence"])
        self.assertEqual(aq.present(deepcopy(got))["evidence"], before)

    def test_declared_aliases_do_not_rejoin_an_unrelated_code(self):
        from operator_api import simple_ask
        for field, handle in (
            ("record_handle", self.LOT), ("document_handle", "sharepoint://d/a@one"),
            ("attachment_handle", "graph-mail://box/m@tag#attachment=item"),
            ("web_url", "https://example.invalid/file"),
        ):
            with self.subTest(field=field):
                slots = []
                tables, _ = simple_ask._cited([
                    {"name": "plx.sql", "result": {"columns": [field, "item_code", "on_hand"],
                        "rows": [{"cells": [handle, "Other", "13"]},
                                 {"cells": [self.BLANK, "R-0433", "42"]}]}},
                ], sql_tables=slots)
                answer = {"direct_answer": "R-0433 has 42.", "cited": tables,
                          "_sql_tables": slots, "evidence": [_item(handle, "Item R-0433"),
                                                            _item(self.PRODUCT, "Item R-0433")]}
                own, other = aq.present(answer)["evidence"]
                self.assertEqual((own["read_in"], other["read_in"]), ([0], []))
                for it in (own, other):
                    self.assertNotIn("42", [f["value"] for f in it["facts"]])

    def test_linked_order_cannot_claim_receipt_amount(self):
        from operator_api import simple_ask
        slots = []
        tables, _ = simple_ask._cited([
            {"name": "plx.sql", "result": {"columns": ["po_handle", "receipt_amount"],
                "rows": [{"cells": [self.PRODUCT, "42"]}]}},
        ], sql_tables=slots)
        answer = {"direct_answer": "R-0433 has 42.", "cited": tables,
                  "_sql_tables": slots, "evidence": [_item(self.PRODUCT, "Order R-0433")]}
        order, = aq.present(answer)["evidence"]
        self.assertEqual(order["read_in"], [0])
        self.assertEqual((order["facts"], order["backs"]), ([], []))

    def test_search_only_uses_normalized_hit_and_never_a_secondary_order(self):
        from copy import deepcopy
        from operator_api import ask_evidence, simple_ask
        event = 'CalendarEvent:example:{"mailbox":"box","id":"a/b"}'
        canonical = "calendar-event://box/a%2Fb"
        hit = {"citation": event, "handle": self.BLANK}
        self.assertEqual(ask_evidence._extract_from_mapping(hit, from_search=True)["handle"],
                         canonical)
        slots = []
        tables, _ = simple_ask._cited([
            {"name": "plx.search", "result": {"documents": [
                hit, {"po_handle": self.PRODUCT, "snippet": "R-0433 has 42."}]}},
        ], sql_tables=slots)
        self.assertEqual(slots, [])
        answer = {"direct_answer": "R-0433 has 42.", "cited": tables, "_sql_tables": slots,
                  "evidence": [_item(canonical, "Event"), _item(self.BLANK, "Other"),
                               _item(self.PRODUCT, "Order R-0433")]}
        got = aq.present(answer)
        calendar, other, order = got["evidence"]
        self.assertEqual([calendar["read_in"], other["read_in"], order["read_in"]],
                         [[0], [], []])
        self.assertEqual(order["facts"], [])
        self.assertFalse(any("42" in b["figures"] for b in order["backs"]))
        self.assertEqual(aq.present(deepcopy(got))["evidence"], got["evidence"])

    def test_profile_alone_never_overrides_a_legacy_primary_handle(self):
        from operator_api import simple_ask
        tables, _ = simple_ask._cited([{"name": "plx.sql", "result": {
            "columns": ["handle", "citation"], "rows": [{"cells": [self.LOT, self.BLANK]}]}}])
        self.assertIsNotNone(tables[0]["profile"])
        a = {"direct_answer": "Read.", "cited": tables,
             "evidence": [_item(self.LOT, "First"), _item(self.BLANK, "Other")]}
        self.assertEqual([it["read_in"] for it in aq.present(a)["evidence"]], [[0], []])

    def test_another_version_of_the_record_is_the_same_record(self):
        got = aq.present(self._answer(lot_version="@5a1c29f59e06162d-999999"))
        self.assertEqual(got["evidence"][0]["title"], "Lot 14780-14781 · R-0433")
        self.assertEqual(got["evidence"][0]["read_in"], [0])

    def test_a_kept_source_is_never_judged_by_its_title(self):
        # 12-05 review: a kept turn's sources carry only a display title, and a title never
        # says a file is a machine file ("Price list 2026.11" is a business file); the count
        # of machine files judged when it was answered stays with it
        a = self._answer()
        a["evidence"].append({"handle": "sharepoint://d/i@1", "system": "File", "kind": "SharePoint file",
                              "title": "Price list 2026.11"})
        a["evidence"].append({"handle": "sharepoint://d/j@1", "system": "File", "kind": "SharePoint file",
                              "title": "Product Specification v2.1"})
        a["sources_left_out"] = {"count": 2, "kinds": ["cache", "log"]}
        got = aq.present(a)
        titles = [e["title"] for e in got["evidence"]]
        self.assertIn("Price list 2026.11", titles)
        self.assertIn("Product Specification v2.1", titles)
        self.assertEqual(got["sources_left_out"], {"count": 2, "kinds": ["cache", "log"]})
