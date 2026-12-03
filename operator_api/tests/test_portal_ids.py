"""A cited Portal record opens the live Portal by an id both Portal databases hold.

The live Portal and the copy read here are two databases: a gold row's own id is the copy's,
so a page opens by the FileMaker id the gold row carries (a Portal purchase order's
``fm_generated_po_id``) or by its FileMaker twin (the one FileMaker batch with the batch
record's code). Those ids are read from the ontology by the record's handle
(``portal_ids.read``) on a throwaway database built with the served tables' columns; the
reasons a row gets no link (no shared id, a code two FileMaker rows hold, a failed read) are
said, never a guessed page.

SYNTHETIC rows. Evidence label: ``isolated-fixture``.
"""
from __future__ import annotations

import json
import unittest
from urllib.parse import quote

from operating.pg import scratch_db
from operator_api import ask_evidence, portal_ids, source_links

scratch_db.use_test_cluster()

ENV = {"PLX_PORTAL_WEB_URL": "https://portal.example"}
PAGES = {
    "app_purchase_order": {"path": "/mrp/purchase-orders/{value}", "field": "fm_generated_po_id",
                           "binding": "portal.app_purchase_order"},
    "app_batch_record": {"path": "/mrp/batching/{value}", "binding": "portal.app_batch_record",
                         "twin": {"binding": "portal.fm_batch", "own": "batch_code",
                                  "theirs": "batch_code"}},
    "batch": {"path": "/mrp/batching/{value}", "key": "id"},
}
CONFIG = {"systems": {"portal": {"base_env": "PLX_PORTAL_WEB_URL", "pages": PAGES}}}


def handle(table: str, key: dict) -> str:
    return f"api://public.{table}/{quote(json.dumps(key, separators=(',', ':')), safe='')}@v1-1"


def oid(kind: str, binding: str, key: dict) -> str:
    return f"{kind}:{binding}:{json.dumps(key, separators=(',', ':'))}"


PO_FM = handle("app_purchase_order", {"id": "cmpo1"})        # carries its FileMaker id
PO_NATIVE = handle("app_purchase_order", {"id": "cmpo2"})    # raised in the Portal: none
BR_ONE = handle("app_batch_record", {"id": "cmbr1"})         # one FileMaker batch has its code
BR_TWO = handle("app_batch_record", {"id": "cmbr2"})         # two FileMaker rows have its code
BR_NONE = handle("app_batch_record", {"id": "cmbr3"})        # no FileMaker batch has it
BR_GONE = handle("app_batch_record", {"id": "cmbr9"})        # not in the ontology at all


class PortalIdsRead(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        import psycopg
        cls.name, cls.dsn = scratch_db.create_db()
        objects = [
            (oid("PurchaseOrder", "portal.app_purchase_order", {"id": "cmpo1"}), "portal.app_purchase_order", '{"id":"cmpo1"}'),
            (oid("PurchaseOrder", "portal.app_purchase_order", {"id": "cmpo2"}), "portal.app_purchase_order", '{"id":"cmpo2"}'),
            (oid("Batch", "portal.app_batch_record", {"id": "cmbr1"}), "portal.app_batch_record", '{"id":"cmbr1"}'),
            (oid("Batch", "portal.app_batch_record", {"id": "cmbr2"}), "portal.app_batch_record", '{"id":"cmbr2"}'),
            (oid("Batch", "portal.app_batch_record", {"id": "cmbr3"}), "portal.app_batch_record", '{"id":"cmbr3"}'),
        ]
        values = [
            (objects[0][0], "fm_generated_po_id", "5199", None),
            (objects[0][0], "fm_generated_po_id", "4000", "2026-01-01"),   # superseded: not it
            (objects[1][0], "po_number", "PO100200", None),
            (objects[2][0], "batch_code", "BC-1A", None),
            (objects[3][0], "batch_code", "BC-2B", None),
            (objects[4][0], "batch_code", "BC-3C", None),
        ]
        idents = [
            ("batch_code", "BC-1A", oid("Batch", "portal.fm_batch", {"id": 11732}), None),
            # the same code on another binding's row is not the twin
            ("batch_code", "BC-1A", oid("BatchSchedule", "portal.fm_batch_calibration", {"id": 9}), None),
            ("batch_code", "BC-2B", oid("Batch", "portal.fm_batch", {"id": 21}), None),
            ("batch_code", "BC-2B", oid("Batch", "portal.fm_batch", {"id": 22}), None),
            # a superseded FileMaker row once held BC-3C: not current, not a twin
            ("batch_code", "BC-3C", oid("Batch", "portal.fm_batch", {"id": 31}), "2026-01-01"),
        ]
        with psycopg.connect(cls.dsn, autocommit=True) as pg:
            pg.execute("CREATE SCHEMA ontology")
            pg.execute("CREATE TABLE ontology.objects (object_id text PRIMARY KEY, binding_id text, "
                       "native_key text)")
            pg.execute("CREATE TABLE ontology.object_values (object_id text, property text, "
                       "value text, superseded_at text)")
            pg.execute("CREATE TABLE ontology.identifiers (identifier_kind text, normalized text, "
                       "object_id text, property text, superseded_at text)")
            with pg.cursor() as cur:
                cur.executemany("INSERT INTO ontology.objects VALUES (%s, %s, %s)", objects)
                cur.executemany("INSERT INTO ontology.object_values VALUES (%s, %s, %s, %s)", values)
                cur.executemany("INSERT INTO ontology.identifiers VALUES (%s, %s, %s, NULL, %s)",
                                idents)

    @classmethod
    def tearDownClass(cls) -> None:
        scratch_db.drop_db(cls.name)

    def read(self, handles):
        import psycopg
        with psycopg.connect(self.dsn) as pg:
            return portal_ids.read(pg, portal_ids.needs(handles, PAGES))

    def link(self, h, fields):
        return source_links.portal_page(h, fields, ENV, CONFIG)

    def test_each_gold_row_opens_by_the_id_both_databases_hold_or_says_why_not(self) -> None:
        keyed = handle("batch", {"id": 10829})
        got = self.read([PO_FM, PO_NATIVE, BR_ONE, BR_TWO, BR_NONE, BR_GONE, keyed])
        self.assertEqual(self.link(PO_FM, got.get(PO_FM))[0],
                         "https://portal.example/mrp/purchase-orders/5199")
        self.assertEqual(self.link(BR_ONE, got.get(BR_ONE))[0],
                         "https://portal.example/mrp/batching/11732")
        # a FileMaker row's own key needs no read
        self.assertNotIn(keyed, got)
        self.assertEqual(self.link(keyed, {})[0], "https://portal.example/mrp/batching/10829")
        for h in (PO_NATIVE, BR_TWO, BR_NONE, BR_GONE):
            with self.subTest(h=h):
                url, why = self.link(h, got.get(h))
                self.assertIsNone(url)
                self.assertIn("no id the live Portal shares", why)

    def test_cardinality_every_cited_row_is_read_once_none_lost(self) -> None:
        for n in (1, 10, 60):
            with self.subTest(n=n):
                hs = [PO_FM, BR_ONE] * n
                got = self.read(hs)
                self.assertEqual(set(got), {PO_FM, BR_ONE})

    def test_a_failed_read_says_so_never_no_shared_id(self) -> None:
        items = [{"handle": BR_ONE, "_fields": {}}, {"handle": "graph-mail://m/1", "_fields": {}}]
        ask_evidence.fill_portal_ids(items, lambda hs: None)
        self.assertTrue(items[0]["_fields"][portal_ids.UNREAD])
        self.assertNotIn(portal_ids.UNREAD, items[1]["_fields"])
        url, why = self.link(BR_ONE, items[0]["_fields"])
        self.assertIsNone(url)
        self.assertIn("could not be read just now", why)

    def test_unknown_handles_and_tables_fail_closed(self) -> None:
        for bad in ("api://public.app_batch_record/%7Bnot-json@v1", "api://public.app_batch_record/@v1",
                    handle("app_customer", {"id": "x"}), "graph-mail://m/1", "api://sage.x/%7B%7D@v1"):
            with self.subTest(bad=bad):
                self.assertEqual(portal_ids.needs([bad], PAGES), {})


if __name__ == "__main__":
    unittest.main()
