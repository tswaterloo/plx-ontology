"""An answer's chain of custody: every statement it takes from a message, chat or file
carries that original into Evidence, and a number two records share never pulls in the
other one.

Reproduces the 12-03 live answer "What did Croda last say about PO100109 and when do we get
it?": its mail statements (read as plx.sql rows of the emails view) were not in Evidence, and
PO100109 is both a BC PO (Croda Canada Ltd) and a Portal PO (Charles Tennant & Co).

* A source mark (``{{<ref>}}`` after a statement) prints nothing, is never a reference to
  repair, and lists the message it names as the source of that statement, with its link.
* A mark naming nothing the session read lists nothing (fail closed).
* A record whose number a record of another party holds too is in Evidence only when the
  answer names its party (or marks/references it); each kept one says the other exists. A
  record of that PO (its receipt, carrying the PO's number and party) follows its PO.

SYNTHETIC events and handles (the shapes the tools return). Evidence label:
``isolated-fixture``.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from operating import open_refs
from operator_api import ask_evidence, ask_refs
from operator_api.tests.test_ask_evidence_and_links import _make_capture_stores

MAIL = "graph-mail://mbx-1/MSG001@v1"                       # in the capture store: links
MAIL2 = ("graph-mail://ea0fa97c-d9d1-4f5b-b7f8-472ba4f48025/AAkALgAAAAAAHYQDEapmEc2byACqAC"
         "-EWg0AXy1ZZZ@v2")
BC_PO = ("bc://production/fbd2ba74-f148-f111-b476-7ced8db443c4/purchaseOrders/"
         "367943b1-b97f-f111-8070-70a8a50a3146@v1")
PORTAL_PO = "api://public.app_purchase_order/%7B%22id%22%3A%22cmunelin7d84f3f86e0%22%7D@v1"
RECEIPT = "api://public.receipt/%7B%22id%22%3A3761%7D@v1"
RID_MAIL = "sql://" + "a" * 20
RID_PO = "sql://" + "b" * 20
RID_OTHER = "sql://" + "d" * 20


def events(mail_rows: int = 2):
    mails = [[f"2026-11-{26 - i:02d}T15:48:01+00:00", f"Prop 65 statement {i}",
              "shannon@croda.com", f"Attached the Prop 65 statement {i}.",
              MAIL if i == 0 else f"{MAIL2[:-3]}{i:04d}@v2"] for i in range(mail_rows)]
    return [
        # the other party's PO with the same number, and its receipt (rows of their views)
        {"name": "plx.sql", "result": json.dumps({
            "result": RID_OTHER, "views": ["purchase_orders", "receipts"],
            "columns": ["handle", "po_number", "supplier", "order_date"],
            "rows": [{"cite": f"{RID_OTHER}#row=0",
                      "cells": [PORTAL_PO, "PO100109", "Charles Tennant & Co", "2026-05-14"]},
                     {"cite": f"{RID_OTHER}#row=1",
                      "cells": [RECEIPT, "PO100109", "Charles Tennant & Co", "2026-07-06"]}]})},
        {"name": "plx.sql", "result": json.dumps({
            "result": RID_PO, "views": ["purchase_orders"],
            "columns": ["handle", "po_number", "supplier", "order_date"],
            "rows": [{"cite": f"{RID_PO}#row=0",
                      "cells": [BC_PO, "PO100109", "Croda Canada Ltd", "2026-07-14"]}]})},
        {"name": "plx.sql", "result": json.dumps({
            "result": RID_MAIL, "views": ["emails"],
            "columns": ["received_at", "subject", "sender", "said", "handle"],
            "rows": [{"cite": f"{RID_MAIL}#row={i}", "cells": r} for i, r in enumerate(mails)]})},
    ]


def items_for(written: str, evs=None, state=None):
    evs = events() if evs is None else evs
    shown = ask_refs.print_refs(written, evs)[0]
    return ask_evidence.evidence_items(
        evs, state_dir=state, answer_text=shown,
        answer=ask_evidence.Answered(written, shown))


class SourceMarks(unittest.TestCase):
    def test_a_mark_prints_nothing_and_is_never_a_reference_to_repair(self) -> None:
        ref = open_refs.short(MAIL2)
        written = (f"Shannon sent the statement {{{{{ref}}}}}. "
                   f"Two more came {{{{{ref}, {RID_MAIL}#row=0}}}} since.")
        text, bad = ask_refs.print_refs(written, events())
        self.assertEqual(text, "Shannon sent the statement. Two more came since.")
        self.assertEqual(bad, [])
        rendered = ask_refs.render(written, events())
        self.assertEqual(ask_refs.patches(written, rendered, events()), [])
        self.assertEqual((rendered.bad, rendered.untraced), ([], []))

    def test_every_marked_message_is_in_evidence_as_the_source_of_its_statement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            _make_capture_stores(state)
            written = ("PO100109 (Croda Canada Ltd) has no Croda date. "
                       f"26 Nov: Shannon sent the Prop 65 statement {{{{{open_refs.short(MAIL2[:-3] + '0001@v2')}}}}}. "
                       f"She sent another on 25 Nov {{{{{RID_MAIL}#row=0}}}}.")
            got = items_for(written, events(mail_rows=2), state)
        by = {it["handle"]: it for it in got}
        self.assertIn(MAIL, by)              # the row mark
        self.assertIn(MAIL2[:-3] + "0001@v2", by)   # the ref mark
        self.assertTrue(by[MAIL]["why"].startswith("Source of: “She sent another on 25 Nov"))
        self.assertEqual(by[MAIL]["external_label"], "Open in Outlook")
        self.assertIn("26 Nov: Shannon sent the Prop 65 statement",
                      by[MAIL2[:-3] + "0001@v2"]["why"])
        # the sources of statements come first
        self.assertEqual({got[0]["handle"], got[1]["handle"]}, {MAIL, MAIL2[:-3] + "0001@v2"})

    def test_a_mark_naming_nothing_read_lists_nothing(self) -> None:
        unseen = "graph-mail://zz/never-shown-to-this-session-0000000000000000000000@v1"
        for mark in (open_refs.short(unseen), unseen, f"{RID_MAIL}#row=99",
                     "sql://" + "c" * 20 + "#row=0"):
            with self.subTest(mark=mark):
                got = items_for(f"Croda said so {{{{{mark}}}}}.")
                self.assertNotIn(unseen, {it["handle"] for it in got})
                self.assertFalse(any(str(it["why"]).startswith("Source of") for it in got))

    def test_cardinality_each_marked_message_once_none_lost(self) -> None:
        for n in (1, 10, 60):
            with self.subTest(n=n):
                evs = events(mail_rows=n)
                marks = " ".join(f"Line {i} {{{{{RID_MAIL}#row={i}}}}}." for i in range(n))
                got = items_for(marks + f" Again {{{{{RID_MAIL}#row=0}}}}.", evs)
                sources = [it for it in got if str(it["why"]).startswith("Source of")]
                self.assertEqual(len(sources), n)
                self.assertEqual(len({it["handle"] for it in sources}), n)


class SharedNumbers(unittest.TestCase):
    def test_the_other_partys_record_with_the_same_number_is_not_the_answers(self) -> None:
        got = items_for("PO100109 (Croda Canada Ltd) was ordered on 14 Jul 2026; Croda "
                        f"gave no date {{{{{RID_PO}#row=0}}}}.")
        handles = {it["handle"] for it in got}
        self.assertNotIn(PORTAL_PO, handles)
        self.assertNotIn(RECEIPT, handles)      # the other PO's receipt goes with it
        self.assertIn(BC_PO, handles)

    def test_both_named_both_kept_each_saying_the_other_exists(self) -> None:
        got = items_for("PO100109 is Croda's. There's also a separate PO100109 from Charles "
                        "Tennant & Co, fully received on 6 Jul 2026.")
        by = {it["handle"]: it for it in got}
        self.assertIn("PO100109 · Charles Tennant & Co", by[BC_PO]["why"])
        self.assertIn("PO100109 · Croda Canada Ltd", by[PORTAL_PO]["why"])
        self.assertIn("PO100109 · Croda Canada Ltd", by[RECEIPT]["why"])

    def test_a_number_one_record_holds_still_names_it(self) -> None:
        evs = events()[1:]          # only the BC PO carries PO100109
        got = items_for("PO100109 was ordered on 14 Jul 2026.", evs)
        self.assertIn(BC_PO, {it["handle"] for it in got})
        self.assertNotIn("different record", " ".join(str(it["why"]) for it in got))

    def test_one_suppliers_names_in_two_systems_are_not_two_parties(self) -> None:
        evs = events()
        other = json.loads(evs[0]["result"])
        for row in other["rows"]:
            row["cells"][2] = "Croda Inc."
        evs[0] = {**evs[0], "result": json.dumps(other)}
        got = items_for("Croda's PO100109 is open.", evs)
        handles = {it["handle"] for it in got}
        self.assertTrue({BC_PO, PORTAL_PO, RECEIPT} <= handles)
        self.assertNotIn("different record", " ".join(str(it["why"]) for it in got))


if __name__ == "__main__":
    unittest.main()
