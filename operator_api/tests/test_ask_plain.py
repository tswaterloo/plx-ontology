"""People never see a statement or a statement's machine wording under an answer (owner
12-09): the answer the app is sent (``ask_plain.for_person``) carries the session's own words
for how each read got its figures, and the kept answer still holds every statement for
reopen, audit and the Advanced statement page. Evidence: isolated-fixture."""
from __future__ import annotations

import json
import unittest

from operator_api import ask_plain
from operator_api import models as m
from operator_api import simple_ask as sa

STATEMENT = ("SELECT supplier, sum(amount) AS spend FROM supplier_invoices "
             "WHERE record_class = 'real' AND is_test IS NOT TRUE GROUP BY supplier")
WORDS = "Supplier bills in Sage dated this year, test bills left out, totalled per supplier."
RID = "sql://0123456789abcdef0123"


def sql_event(**arguments):
    return {"type": "tool_call", "name": "plx.sql", "is_error": False,
            "arguments": {"sql": STATEMENT, **arguments},
            "result": {"result": RID, "columns": ["supplier", "spend"], "views":
                       ["supplier_invoices"], "row_count": 2,
                       "rows": [{"cite": f"{RID}#row={i}", "cells": c} for i, c in
                                enumerate([["Azelis", "1200.00"], ["Univar", "800.00"]])],
                       "as_of": "2026-12-09T17:00:00+00:00"}}


def payload(*events):
    ran = sa.SimpleRun(text="Azelis billed 1,200.00.", agent_text="Azelis billed 1,200.00.",
                       unverified=[], events=list(events), seconds=1.0, stopped=False,
                       failure=None)
    got = sa.answer_payload(ran, "q", "c", 1, "a" * 24)
    # what the kept answer carried before this change: a statement-worded card and checker lines
    card = m.EvidenceItem(handle=RID, system="Query", kind="Calculation",
                          title="Computed from supplier invoices (2 rows)",
                          excerpt="Supplier invoices, true when a test rule marks the records "
                                  "left out.", opened=True, why="Opened while answering")
    return got.model_copy(update={
        "evidence": [card], "working": [f"{RID}#row=0.spend = 1,200.00, from the statement "
                                        + STATEMENT],
        "inspect": m.AnswerInspect(status="partial", plain="Checked: 1 figure not found.",
                                   not_found=["680"])})


class PersonView(unittest.TestCase):
    def test_the_person_reads_the_sessions_words_and_never_the_statement(self):
        kept = payload(sql_event(about=WORDS))
        self.assertEqual(kept.cited[0].query, STATEMENT)          # kept as it was
        shown = ask_plain.for_person(kept)
        sent = json.dumps(shown.model_dump(mode="json"))
        for leak in ("SELECT", "record_class", "is_test", "test rule"):
            self.assertNotIn(leak, sent, leak)
        table = shown.cited[0]
        self.assertIsNone(table.query)
        self.assertEqual(table.about, WORDS)
        self.assertEqual(table.work.views, ["supplier_invoices"])
        self.assertEqual((table.work.filters, table.work.said, table.work.parts), ([], [], []))
        self.assertEqual(shown.evidence[0].excerpt, WORDS)
        # no checker verdicts reach the person (owner 12-08 and 12-09: "680" line)
        self.assertIsNone(shown.inspect)
        self.assertEqual(shown.working, [])
        # the kept answer is not changed by what is shown
        self.assertEqual(kept.cited[0].query, STATEMENT)
        self.assertEqual(kept.inspect.not_found, ["680"])

    def test_with_no_words_given_nothing_is_written_for_it(self):
        shown = ask_plain.for_person(payload(sql_event()))
        self.assertEqual(shown.cited[0].about, "supplier invoices")
        self.assertIsNone(shown.evidence[0].excerpt)
        self.assertNotIn("SELECT", json.dumps(shown.model_dump(mode="json")))

    def test_a_kept_turn_reopened_is_shown_the_same_way(self):
        turn = payload(sql_event(about=WORDS)).model_dump(mode="json")
        ask_plain.for_person(turn)
        self.assertNotIn("SELECT", json.dumps(turn))
        self.assertEqual(turn["cited"][0]["about"], WORDS)
        self.assertIsNone(turn["inspect"])
        self.assertIsNone(ask_plain.for_person(None))


if __name__ == "__main__":
    unittest.main()
