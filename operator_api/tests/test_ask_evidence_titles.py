"""An answer's sources name the record itself and never a machine file (12-05 review).

* A lot row (``lot_number``, ``item_code``) is "Lot <its number> · <item>": never titled by
  its item's code; a blank or placeholder lot number says "Lot of <item>".
* A file a system keeps for itself (in a cache or hidden folder, a database, log or temp
  file) is never listed, judged by its FILE NAME and folder (``file_places``, else what the
  read carried), never by its display title; it is counted (``left_out``) so the panel says
  so. Business xml/json/numbered files stay sources (12-05 review: 95 record-linked shipment
  xml attachments and 1,286 SharePoint xml/json files would have vanished).

SYNTHETIC events and handles (the shapes ``plx.sql`` returns). Evidence label:
``isolated-fixture``.
"""
from __future__ import annotations

import json
import unittest

from operator_api import ask_evidence

RID = "sql://" + "e8" * 10
FILES = "sql://" + "f1" * 10
LOT = "api://public.receipt_raw_material/%7B%22id%22%3A12491%7D@5a1c-131078"
BLANK = "api://public.receipt_raw_material/%7B%22id%22%3A12389%7D@5a1c-44969"
BATCH = "api://public.app_batch_record/%7B%22id%22%3A%22cmuw%22%7D@5a1c-21981"
CACHE = "sharepoint://drive1/ITEMCACHE@%22%7B72AA%7D%2C2%22"
COA = "sharepoint://drive1/ITEMCOA@%22%7B11BB%7D%2C3%22"


def _events() -> list[dict]:
    return [
        {"name": "plx.sql", "result": json.dumps({
            "result": RID, "views": ["lots"],
            "columns": ["handle", "lot_number", "item_code", "qc_status"],
            "rows": [{"cite": f"{RID}#row=0", "cells": [LOT, "14780-14781", "R-0433", "Quarantine"]},
                     {"cite": f"{RID}#row=1", "cells": [BLANK, "N", "R-0322", "Quarantine"]},
                     {"cite": f"{RID}#row=2", "cells": [BATCH, None, "R-0433", "Allocated"]}]})},
        {"name": "plx.sql", "result": json.dumps({
            "result": FILES, "views": ["sharepoint_files"],
            "columns": ["handle", "name", "modified_at"],
            "rows": [{"cite": f"{FILES}#row=0", "cells": [CACHE, "2516a1ec-b1b5.txt", "2026-11-27"]},
                     {"cite": f"{FILES}#row=1", "cells": [COA, "R-0433 COA 14780.pdf", "2026-11-30"]}]})},
    ]


TEXT = ("Lot 14780-14781 of R-0433 is quarantined {{%s#row=0}}; R-0322 has one too {{%s#row=1}}. "
        "Files: {{%s#row=0}} {{%s#row=1}}" % (RID, RID, FILES, FILES))


def _items(places=None, left=None) -> list[dict]:
    return ask_evidence.evidence_items(
        _events(), answer_text=TEXT, answer=ask_evidence.Answered(TEXT, TEXT),
        file_places=places, left_out=left)


class SourcesNameTheRecordItself(unittest.TestCase):
    def test_a_lot_is_titled_by_its_own_number_with_its_item_as_context(self):
        by = {it["handle"]: it["title"] for it in _items()}
        self.assertEqual(by.get(LOT), "Lot 14780-14781 · R-0433")
        self.assertEqual(by.get(BLANK), "Lot of R-0322")

    def test_a_machine_file_is_never_a_source_by_its_folder(self):
        places = lambda handles: {CACHE: ("2516a1ec-b1b5.txt", "/WebPartCache"),  # noqa: E731
                                  COA: ("R-0433 COA 14780.pdf", "/Shared Documents/QC")}
        left: dict = {}
        handles = [it["handle"] for it in _items(places, left)]
        self.assertNotIn(CACHE, handles)
        self.assertIn(COA, handles)
        self.assertEqual(left, {CACHE: "cache"})
        self.assertEqual(ask_evidence.sources_left_out(left), {"count": 1, "kinds": ["cache"]})

    def test_a_folder_lookup_that_fails_leaves_what_the_read_carried_to_decide(self):
        def broken(_handles):
            raise RuntimeError("no database")
        with self.assertLogs("operator_api.ask_evidence", level="WARNING"):
            handles = [it["handle"] for it in _items(broken)]
        self.assertIn(COA, handles)     # its name says nothing of a cache: kept, logged
        self.assertIn(CACHE, handles)   # no folder known: never hidden on a guess


# the reviewer's examples (12-05), as the reads carry them: a SharePoint row with its name and
# folder, a mail attachment with its name
SP = "sharepoint://drive2/ITEM%d@%%22%%7B%dAA%%7D%%2C1%%22"
ATT = "graph-mail://m/AAMk%d#attachment=AAM%d&sha256=" + "a" * 64
FILE_ROWS = [  # (handle, file name, folder, display title, hidden as)
    (SP % (1, 1), "Price list 2026.11", "/Sales/Price lists", "Price list 2026.11", None),
    (ATT % (2, 2), "HeaderIn_SHIP123.xml", "", "Shipment notice", None),
    (SP % (3, 3), "x.txt", "/sites/ops/WebPartCache", "x", "cache"),
    (SP % (4, 4), "quote.pdf", "/Suppliers/Cache Creek Supplies", "Quote", None),
    (SP % (5, 5), "foo.sqlite", "/Shared Documents/tools", "Product Specification v2.1", "database"),
    (SP % (6, 6), "spec.pdf", "/Shared Documents", "capture.sqlite", None),
    (SP % (7, 7), "UNIVAR OPEN LIST_1.xml", "/Shared Documents/Univar", "Univar open list", None),
    (SP % (8, 8), "sync.log", "/Cachet Products", "Sync", "log"),
    (SP % (9, 9), "a.pdf", "/Shared Documents/.thumbs", "a", "hidden"),
]


def _file_items(places=None, left=None, rows=FILE_ROWS) -> list[dict]:
    rid = "sql://" + "c4" * 10
    events = [{"name": "plx.sql", "result": json.dumps({
        "result": rid, "views": ["sharepoint_files"],
        "columns": ["handle", "name", "path", "title"],
        "rows": [{"cite": f"{rid}#row={i}", "cells": [h, n, f, t]}
                 for i, (h, n, f, t, _) in enumerate(rows)]})}]
    text = "Files: " + " ".join("{{%s#row=%d}}" % (rid, i) for i in range(len(rows)))
    return ask_evidence.evidence_items(events, answer_text=text,
                                       answer=ask_evidence.Answered(text, text),
                                       file_places=places, left_out=left)


class MachineFilesByFileNameNeverByTitle(unittest.TestCase):
    def test_the_reviewers_examples_by_what_the_read_carried(self):
        left: dict = {}
        listed = {it["handle"] for it in _file_items(left=left)}
        for h, name, folder, title, hidden in FILE_ROWS:
            with self.subTest(name=name, folder=folder, title=title):
                if hidden:
                    self.assertNotIn(h, listed)
                    self.assertEqual(left.get(h), hidden)
                else:
                    self.assertIn(h, listed)
                    self.assertNotIn(h, left)
        self.assertEqual(ask_evidence.sources_left_out(left),
                         {"count": 4, "kinds": ["cache", "database", "hidden", "log"]})

    def test_the_stored_name_and_folder_decide_over_the_read(self):
        # the read carried a title only; the stored file is a cache file (and vice versa)
        rows = [(SP % (1, 1), "", "", "Price list 2026.11", "cache"),
                (ATT % (2, 2), "", "", "HeaderIn_SHIP123.xml", None)]
        places = lambda hs: {SP % (1, 1): ("Price list 2026.11", "/WebPartCache"),  # noqa: E731
                             ATT % (2, 2): ("HeaderIn_SHIP123.xml", "")}
        left: dict = {}
        listed = {it["handle"] for it in _file_items(places, left, rows)}
        self.assertEqual(left, {SP % (1, 1): "cache"})
        self.assertIn(ATT % (2, 2), listed)

    def test_none_read_none_counted(self):
        self.assertIsNone(ask_evidence.sources_left_out({}))


class MachineFileRule(unittest.TestCase):
    """``record_evidence.machine_file``, the one rule (folders as whole names)."""

    def test_folders_and_formats(self):
        from operating.record_evidence import machine_file
        cases = {("x.txt", "/WebPartCache"): "cache", ("a.pdf", "/Lists/PersonalCacheLibrary/x"): "cache",
                 ("a.pdf", "/_cache"): "cache", ("a.xlsx", "/.sync"): "hidden",
                 ("quote.pdf", "/Cache Creek Supplies"): None, ("PO 5563.pdf", "/Cachet Products"): None,
                 ("HeaderIn_SHIP123.xml", ""): None, ("data.json", "/Sales"): None,
                 ("conf.yaml", None): None, ("Price list 2026.11", None): None,
                 ("foo.sqlite", None): "database", ("x.db", None): "database",
                 ("run.log", None): "log", ("~a.tmp", None): "temp",
                 # a folder path that ends in the file's own name is read as its folder
                 ("cache.pdf", "/Shared/cache.pdf"): None}
        for (name, folder), want in cases.items():
            with self.subTest(name=name, folder=folder):
                self.assertEqual(machine_file(name, folder), want)


if __name__ == "__main__":
    unittest.main()
