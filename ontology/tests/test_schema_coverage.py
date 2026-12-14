"""Catalog coverage of the curated schema, and the relations it binds, end to end.

Evidence label: ``isolated-fixture`` (synthetic captures through the real projector, the
compiled repository schema and the identifier grammar; no source is read).

* Every Portal relation the ontology refers to that the reporting API does not serve (the
  targets of the generator's unbound foreign keys, the relations pending files bind, every
  Prisma model outside the catalog, every relation a registry API route reads) has one
  declaration, generated into
  ``coverage.json`` ``not_served``: a ``not_served`` type with an upstream ask (the pending
  file's curated placeholder where one binds it). A foreign key to one names it as its
  target and stays a plain value of the served column: no served link reaches it.
* Each relation this module binds projects typed, cited values: money as Decimal text with
  its currency, quantities with the unit their row states, a Sage unit conversion read
  from Sage only, and a staging test batch's schedule never as FM bronze.
* ``plx.find`` resolves a quote by its number and an MO line (the FM AO item, the line
  of record) with citations; ``plx.around`` walks from the quote to its customer, lines
  and the sales order it converted to.
* Person (Portal users) and Lot (inventory lots) are not served: the default schema keeps
  not_served placeholders, and the pending bindings (``pending/people_lots.json``) project
  them, pii-marked and linked, once a catalog serves ``app_user``/``app_inventory_lot``.
  Person reads no secret and no phone number. Their links from served relations are the
  generator's foreign keys to the unserved relation (``schema.pending_links``), and a
  reader without the pii marking reaches no Person through them.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from ontology import identifiers, schema
from scripts import source_registry
from ontology.core import Actor
from ontology.project import CapturedRecord, build_store
from operating import ontology_tools as ot
from operating.ontology_tools_traverse import TraverseTools

T = "2026-10-01T00:00:00+00:00"
KEYS = {"sage.ic_item_uom": "_sage_pk", "sage.ic_item": "itemno"}
ROWS = {
    "public.app_customer": [{"id": "c-1", "erp_code": "C0001"}],
    "public.app_sales_order": [{"id": "so-1", "order_number": "SO100306", "customer_id": "c-1"}],
    "public.app_product": [{"id": "p-1", "code": "FIX-LOTION-200ML"}],
    "public.app_supplier": [{"id": "s-1", "code": "ACME"}],
    "public.finished_product": [{"id": 5, "codefp_c": "FIX-LOTION-200ML"}],
    "public.batch": [{"id": 3001, "namebatch_c": "BC-26005A"},
                     {"id": 9000001, "namebatch_c": "TEST-BC-26005A"}],
    "sage.ic_item": [{"itemno": "DPI-001"}],
    "public.assembly_order": [{"id": 777, "nameamo_c": "AO-26005Z"}],
    "public.assembly_order_item": [{"id": 4242, "idassem": 777, "lotno": "LOT-77-A",
                                    "qty_c": "1509"}],
    # Bound by this module.
    "public.app_quote": [{
        "id": "q-1", "quote_number": "QUO-2026-0042", "customer_id": "c-1", "project_id": "4711",
        "status": "ACCEPTED", "issue_date": "2026-09-01T00:00:00.000Z",
        "valid_until": "2026-10-01T00:00:00.000Z", "subtotal": "1234.5", "tax_amount": "160.49",
        "total_amount": "1394.99", "currency": "CAD", "created_by": "u-1",
        "custom_fields": {"convertedSalesOrderId": "so-1", "convertedSalesOrderNumber": "SO100306"}}],
    "public.app_quote_line": [{
        "id": "ql-1", "quote_id": "q-1", "description": "Lotion 200 mL", "quantity": "5000",
        "uom": "ea", "unit_price": "0.2469", "total_price": "1234.5", "fill_weight": "200",
        "custom_fields": {"productId": "p-1", "fpCode": "FIX-LOTION-200ML", "stdCost": 0.21}}],
    "public.app_purchase_requisition": [{
        "id": "pr-1", "pr_number": "UAT-PR-20260901-0001", "status": "APPROVED",
        "supplier_id": "s-1", "total_amount": "500.00", "requested_by": "u-1"}],
    "public.app_pr_line_item": [{"id": "prl-1", "purchase_requisition_id": "pr-1",
                                 "product_id": "p-1", "quantity": "100.00", "uom": "kg",
                                 "estimated_cost": "500.00"}],
    "public.app_fg_item": [{"id": "fg-1", "project_key": "4711", "code": "FIX-LOTION-200ML",
                            "state": "ACTIVE", "minted_product_id": "p-1", "fm_fp_id": "5",
                            "target_fill_g": "200", "retail_price": "12.99"}],
    "public.batch_calibration": [
        {"id": 1, "idbatch": "3001", "namebatch": "BC-26005A", "line": "L2",
         "datestart": "2026-01-05", "dateend": "2026-01-06"},
        {"id": 2, "idbatch": "9000001", "namebatch": "TEST-BC-26005A", "line": "L2"}],
    "sage.ic_item_uom": [{"_sage_pk": "DPI-001|CSE", "itemno": "DPI-001         ",
                          "unit": "CSE       ", "conversion": "24.000000"}],
}
# Columns the pending Person/Lot bindings read, as a catalog would serve them (Q3). The
# live app_user (2026-10-26 read) serves no name, email or job title; Person reads none.
PENDING_PEOPLE_LOTS = {
    "public.app_user": ["created_at", "department_id", "id", "is_active", "updated_at",
                        "user_role"],
    "public.app_inventory_lot": [
        "batch_number", "created_at", "custom_fields", "expiry_date", "id", "lot_number",
        "owner_customer_id", "ownership", "product_id", "quantity_available", "quantity_on_hand",
        "quantity_reserved", "receipt_id", "received_date", "status", "supplier_lot_number",
        "updated_at", "uom"],
}
PENDING_ROWS = {
    "public.app_user": [{"id": "u-1", "user_role": "PROCUREMENT", "is_active": True}],
    "public.app_inventory_lot": [{
        "id": "fm-wlp-9", "product_id": "p-1", "lot_number": "25123-1@A-01", "uom": "kg",
        "batch_number": "BC-26005A", "quantity_on_hand": "40", "quantity_reserved": "15.5",
        "status": "RELEASED", "custom_fields": {"aoId": 777}}],
}
QUOTE = 'Quote:portal.app_quote:{"id":"q-1"}'
LINE = 'QuoteLine:portal.app_quote_line:{"id":"ql-1"}'
PR = 'PurchaseRequisition:portal.app_purchase_requisition:{"id":"pr-1"}'
PR_LINE = 'PurchaseRequisitionLine:portal.app_pr_line_item:{"id":"prl-1"}'
FG = 'FgItem:portal.app_fg_item:{"id":"fg-1"}'
SLOT, TEST_SLOT = ('BatchSchedule:portal.fm_batch_calibration:{"id":1}',
                   'BatchSchedule:portal.fm_batch_calibration:{"id":2}')
UOM = 'ItemUnitOfMeasure:portal.sage_ic_item_uom:{"_sage_pk":"DPI-001|CSE"}'
MO_LINE = 'AssemblyOrderComponent:portal.fm_assembly_order_item:{"id":4242}'
# (relation, object, property, value, unit, currency): one row per relation bound here.
VALUES = [
    ("public.app_quote", QUOTE, "total_amount", "1394.99", None, "CAD"),
    ("public.app_quote_line", LINE, "unit_price", "0.2469", "ea", "CAD"),
    ("public.app_purchase_requisition", PR, "pr_number", "UAT-PR-20260901-0001", None, None),
    ("public.app_pr_line_item", PR_LINE, "quantity", "100.00", "kg", None),
    ("public.app_fg_item", FG, "target_fill_g", "200", "g", None),
    ("public.batch_calibration", SLOT, "line", "L2", None, None),
    ("sage.ic_item_uom", UOM, "conversion", "24.000000", None, None),
]
LINKS = [
    (QUOTE, "Quote.for_customer", 'Customer:portal.app_customer:{"id":"c-1"}'),
    (QUOTE, "Quote.converted_to", 'SalesOrder:portal.app_sales_order:{"id":"so-1"}'),
    (LINE, "QuoteLine.for_item", 'Product:portal.app_product:{"id":"p-1"}'),
    (PR, "PurchaseRequisition.for_supplier", 'Supplier:portal.app_supplier:{"id":"s-1"}'),
    (PR_LINE, "PurchaseRequisitionLine.line_of", PR),
    (FG, "FgItem.minted_as", 'Product:portal.app_product:{"id":"p-1"}'),
    (FG, "FgItem.adopts", 'Product:portal.fm_finished_product:{"id":5}'),
    (SLOT, "BatchSchedule.for_batch", 'Batch:portal.fm_batch:{"id":3001}'),
    (UOM, "ItemUnitOfMeasure.unit_of", 'Product:portal.sage_ic_item:{"itemno":"DPI-001"}'),
]


class Source:
    def __init__(self, rows):
        self.rows = rows

    def describe(self):
        return {"generation": 1, "relations": {}}

    def records(self, relations):
        return {rel: [self._record(rel, row) for row in self.rows.get(rel, [])]
                for rel in relations}

    def _record(self, rel, row):
        name = KEYS.get(rel, "id")
        key = json.dumps({name: row[name]})
        digest = hashlib.sha256(f"{rel}/{key}".encode()).hexdigest()
        return CapturedRecord("portal_api", rel, key, row, f"api://{rel}/{quote(key, safe='')}@0123456789abcdef-1",
                              "row",
                              digest, T, None, T, f"api:{rel}")


class GlAccountFormsProject(unittest.TestCase):
    """Two Sage GL accounts whose numbers meet once formatted (made-up numbers, shaped as
    Sage writes them): an account key carrying two digits past its formatted number
    (9999901000001 shows as 99999-01-0000) and the account whose own key is that formatted
    number without separators. An AR row naming the shared formatted number is ambiguous
    and links to neither at verified; a GL row naming an account key links to that one."""

    A = {"acctid": "9999901000001", "acctfmttd": "99999-01-0000"}
    B = {"acctid": "99999010000", "acctfmttd": "99999-01-0000"}
    C = {"acctid": "9999001", "acctfmttd": "99990-01"}

    def test_a_formatted_number_two_accounts_share_links_neither_firmly(self):
        global KEYS
        rows = {"sage.gl_account": [self.A, self.B, self.C],
                "sage.ar_oblj": [{"_sage_pk": "shared", "idglacct": "99999-01-0000  "},
                                 {"_sage_pk": "own", "idglacct": "99990-01"}],
                "sage.gl_je_detail": [{"_sage_pk": "j1", "acctid": "99999010000    "}]}
        held = KEYS
        KEYS = {**held, "sage.gl_account": "acctid", "sage.ar_oblj": "_sage_pk",
                "sage.gl_je_detail": "_sage_pk"}
        self.addCleanup(lambda: globals().__setitem__("KEYS", held))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "store.sqlite"
            build_store(path, schema.load_schema(), {"portal_api": Source(rows)},
                        normalizer=identifiers.normalize,
                        clock=lambda: datetime(2026, 10, 2, tzinfo=timezone.utc))
            conn = sqlite3.connect(str(path))
            self.addCleanup(conn.close)
            got = {(f.split(":", 2)[2], lt, t.split(":", 2)[2], tier) for f, lt, t, tier in
                   conn.execute("SELECT from_object, link_type, to_object, tier FROM links "
                                "WHERE link_type LIKE '%.gl_account%'")}
        acct = lambda a: json.dumps({"acctid": a["acctid"]}, separators=(",", ":"))
        shared = [g for g in got if g[0] == '{"_sage_pk":"shared"}']
        self.assertEqual({g[2] for g in shared}, {acct(self.A), acct(self.B)})
        self.assertNotIn("verified", {g[3] for g in shared})
        self.assertEqual({g[2:] for g in got if g[0] == '{"_sage_pk":"own"}'},
                         {(acct(self.C), "verified")})
        self.assertEqual({g[2:] for g in got if g[0] == '{"_sage_pk":"j1"}'},
                         {(acct(self.B), "verified")})


class Aud08QuantitiesAndLotsProject(unittest.TestCase):
    """AUD-08 (made-up AOs, shaped as FM and the Portal send them): an AO's ordered quantity
    is FM qtytotal or a Portal-native MO's quantity only when positive: a 0 or blank is a gap
    (source_condition_unmet), never a stored 0. A final quantity or lot number of 0 is no
    value. A receipt line whose supplier lot is a placeholder (N/A, NA, NONE, -, with a
    space before or after, as the lot normaliser reads it) mints no Lot."""

    ROWS = {
        "public.assembly_order": [
            {"id": 801, "nameamo_c": "AO-26101A", "qtytotal": None, "sizepieces": "120",
             "qtymanufold": "118", "finalqty": "0", "lotno": "0", "units": "EA"},
            {"id": 802, "nameamo_c": "AO-26102A", "qtytotal": "800.0", "sizepieces": "120",
             "qtymanufold": "790", "finalqty": "795", "lotno": "L-26102", "units": "EA"},
            {"id": 803, "nameamo_c": "AO-26103A", "qtytotal": "0", "sizepieces": "0",
             "qtymanufold": "90", "finalqty": None, "units": "EA"},
            {"id": 804, "nameamo_c": "AO-26104A", "qtytotal": None, "sizepieces": None,
             "qtymanufold": None, "units": "EA"}],
        "public.app_manufacturing_order": [
            {"id": "mo-1", "mo_code": "MO-AUD81", "quantity": "0", "size_pieces": "48",
             "yield_actual": "0", "uom": "EA"},
            {"id": "mo-2", "mo_code": "MO-AUD82", "quantity": "12", "size_pieces": "48",
             "uom": "EA"},
            {"id": "mo-3", "mo_code": "MO-FM-9", "quantity": "77", "size_pieces": "60",
             "uom": "EA", "custom_fields": {"fmId": "9"}}],
        "public.app_receipt_line": [{"id": "rl-1", "supplier_lot_number": "N/A"},
                                    {"id": "rl-2", "supplier_lot_number": "L-77"},
                                    {"id": "rl-3", "supplier_lot_number": " n/a "},
                                    {"id": "rl-4", "supplier_lot_number": "None "}],
        "public.receipt_raw_material": [{"id": 901, "lotnoqc": " NA"},
                                        {"id": 902, "lotnoqc": "RM-902"}],
    }

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        path = Path(tmp.name) / "store.sqlite"
        build_store(path, schema.load_schema(), {"portal_api": Source(cls.ROWS)},
                    normalizer=identifiers.normalize,
                    clock=lambda: datetime(2026, 10, 2, tzinfo=timezone.utc))
        conn = sqlite3.connect(str(path))
        cls.addClassCleanup(conn.close)
        cls.values = {}
        for oid, prop, value, unit in conn.execute(
                "SELECT object_id, property, value, unit FROM object_values WHERE property IN "
                "('ordered_quantity', 'final_quantity', 'lot_number')"):
            cls.values.setdefault((oid.split(":", 2)[2], prop), []).append((value, unit))
        cls.lots = {oid.split(":", 2)[2] for (oid,) in conn.execute(
            "SELECT object_id FROM objects WHERE object_type = 'Lot'")}

    def got(self, key, prop):
        return sorted(self.values.get((json.dumps(key, separators=(",", ":")), prop), []))

    def test_ordered_quantity_is_read_only_when_positive(self):
        self.assertEqual(self.got({"id": 801}, "ordered_quantity"), [])
        self.assertEqual(self.got({"id": 802}, "ordered_quantity"), [("800.0", "EA")])
        self.assertEqual(self.got({"id": 803}, "ordered_quantity"), [])
        self.assertEqual(self.got({"id": 804}, "ordered_quantity"), [])
        self.assertEqual(self.got({"id": "mo-1"}, "ordered_quantity"), [])
        self.assertEqual(self.got({"id": "mo-2"}, "ordered_quantity"), [("12", "EA")])
        # an FM migration copy's quantity is the expected yield, never the ordered one
        self.assertEqual(self.got({"id": "mo-3"}, "ordered_quantity"), [])

    def test_a_zero_final_quantity_or_lot_number_is_no_value(self):
        self.assertEqual(self.got({"id": 801}, "final_quantity"), [])
        self.assertEqual(self.got({"id": "mo-1"}, "final_quantity"), [])
        self.assertEqual(self.got({"id": 802}, "final_quantity"), [("795", "each")])
        self.assertEqual(self.got({"id": 801}, "lot_number"), [])
        self.assertEqual(self.got({"id": 802}, "lot_number"), [("L-26102", None)])

    def test_a_placeholder_supplier_lot_mints_no_lot(self):
        self.assertEqual(self.lots, {json.dumps({"id": "rl-2"}, separators=(",", ":")),
                                     json.dumps({"id": 902}, separators=(",", ":"))})


class Aud08CostAndRequiredDateProject(unittest.TestCase):
    """AUD-08 (made-up rows, shaped as BC and Sage send them): a BC item unit cost of 0 is a
    gap (source_condition_unmet), never a cost of 0; a positive one is read. A Sage order's
    expected ship date (oe_order_header.expdate) is its required date at authority rank 2,
    after the FM date (rank 1), so it never displaces an FM or gold date; an expdate of 0 is
    Sage's empty date (parse_zero_date), not a date."""

    PORTAL = {
        "public.order_entry": [{"id": 5001, "datereq": "2025-10-30"}],
        "sage.oe_order_header": [{"orduniq": 71, "ordnumber": "OR0000071", "expdate": 0},
                                 {"orduniq": 72, "ordnumber": "OR0000072",
                                  "expdate": 20251103}],
    }
    BC = [{"id": "bc-free", "number": "AUD-0", "unitCost": 0},
          {"id": "bc-cost", "number": "AUD-1", "unitCost": 4.2}]
    BOOK = "bc_manufacturing"

    class Portal(Source):
        def _record(self, rel, row):
            name = "orduniq" if rel == "sage.oe_order_header" else "id"
            key = json.dumps({name: row[name]})
            digest = hashlib.sha256(f"{rel}/{key}".encode()).hexdigest()
            return CapturedRecord("portal_api", rel, key, row,
                                  f"api://{rel}/{quote(key, safe='')}@0123456789abcdef-1",
                                  "row", digest, T, None, T, f"api:{rel}")

    class Bc:
        def __init__(self, rows, book):
            self.rows, self.book = rows, book

        def describe(self):
            return {"generation": 1, "relations": {}}

        def records(self, relations):
            return {rel: [CapturedRecord(
                "bc", rel, f"{self.book}/{row['id']}", row,
                f"bc://production/{self.book}/{rel}/{row['id']}@g-1", "row",
                hashlib.sha256(f"{rel}/{row['id']}".encode()).hexdigest(), T, None, T,
                f"bc:production:{self.book}:{rel}", capture_lineage=self.book)
                for row in (self.rows if rel == "items" else [])] for rel in relations}

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        path = Path(tmp.name) / "store.sqlite"
        cls.report = build_store(
            path, schema.load_schema(),
            {"portal_api": cls.Portal(cls.PORTAL), "bc": cls.Bc(cls.BC, cls.BOOK)},
            normalizer=identifiers.normalize,
            clock=lambda: datetime(2026, 10, 2, tzinfo=timezone.utc))
        conn = sqlite3.connect(str(path))
        cls.addClassCleanup(conn.close)
        cls.values = {}
        for oid, prop, value, lineage, rank in conn.execute(
                "SELECT object_id, property, value, lineage, authority_rank FROM object_values "
                "WHERE property IN ('bc_unit_cost', 'required_date')"):
            cls.values.setdefault((oid.split(":", 2)[2], prop), []).append(
                (value, lineage, rank))

    def got(self, key, prop):
        return sorted(self.values.get((json.dumps(key, separators=(",", ":")), prop), []))

    def gap(self, code, where):
        return [g for g in self.report["gaps"] if g["code"] == code and g["where"] == where]

    def test_a_zero_bc_unit_cost_is_a_gap_and_a_positive_one_is_read(self):
        self.assertEqual(self.got({"id": "bc-free"}, "bc_unit_cost"), [])
        ((value, lineage, _rank),) = self.got({"id": "bc-cost"}, "bc_unit_cost")
        self.assertEqual((float(value), lineage), (4.2, self.BOOK))
        (unmet,) = self.gap("source_condition_unmet", "Product.bc_unit_cost@bc.items")
        self.assertEqual(unmet["samples"],
                         [f"bc://production/{self.BOOK}/items/bc-free@g-1"])

    def test_sage_expdate_is_a_required_date_ranked_after_the_fm_date(self):
        self.assertEqual(self.got({"id": 5001}, "required_date"),
                         [("2025-10-30", "fm_bronze", 1)])
        self.assertEqual(self.got({"orduniq": 72}, "required_date"),
                         [("2025-11-03", "sage_bronze", 2)])

    def test_a_zero_sage_expdate_is_no_date(self):
        self.assertEqual(self.got({"orduniq": 71}, "required_date"), [])
        self.assertTrue(self.gap("parse_zero_date",
                                 "SalesOrder.required_date@portal.sage_oe_order_header"))


class SageDocumentNumbersProject(unittest.TestCase):
    """IN-10: a Sage AR or AP open document's number (IDINVC) is an identifier of its own
    kind, normalised, held with the value's markings, and found by its number; the same
    number on two customers' documents is two identifier rows (none chosen). The kinds are
    never read from text: no mention link type targets the documents."""

    def test_open_document_numbers_are_identifiers_and_no_mention_target(self):
        global KEYS
        rows = {"sage.ar_open_document": [
                    {"_sage_pk": "a1", "idcust": "CUST1", "idinvc": " in0012345  "},
                    {"_sage_pk": "a2", "idcust": "CUST2", "idinvc": "IN0012345"}],
                "sage.ap_open_document": [
                    {"_sage_pk": "p1", "idvend": "VEND1", "idinvc": "inv-7781 "}]}
        held = KEYS
        KEYS = {**held, "sage.ar_open_document": "_sage_pk", "sage.ap_open_document": "_sage_pk"}
        self.addCleanup(lambda: globals().__setitem__("KEYS", held))
        served = schema.load_schema()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "store.sqlite"
            build_store(path, served, {"portal_api": Source(rows)},
                        normalizer=identifiers.normalize,
                        clock=lambda: datetime(2026, 10, 2, tzinfo=timezone.utc))
            conn = sqlite3.connect(str(path))
            self.addCleanup(conn.close)
            got = sorted(conn.execute(
                "SELECT i.identifier_kind, i.normalized, i.raw, i.object_id, i.markings, "
                "v.value, v.markings FROM identifiers i JOIN object_values v ON "
                "v.object_id = i.object_id AND v.property = i.property AND "
                "v.field_path = i.field_path WHERE i.property = 'idinvc'"))
        self.assertEqual([(k, n, o.split(":", 2)[2]) for k, n, _r, o, *_ in got],
                         [("sage_ap_document", "INV-7781",
                           json.dumps({"_sage_pk": "p1"}, separators=(",", ":"))),
                          ("sage_ar_document", "IN0012345",
                           json.dumps({"_sage_pk": "a1"}, separators=(",", ":"))),
                          ("sage_ar_document", "IN0012345",
                           json.dumps({"_sage_pk": "a2"}, separators=(",", ":")))])
        self.assertEqual({g[2] for g in got}, {" in0012345  ", "IN0012345", "inv-7781 "})
        for _k, normalized, _r, _o, marks, value, value_marks in got:
            self.assertEqual((value, marks), (normalized, value_marks))
        targets = {lt["to"] for lt in served.link_types.values()
                   if any(b.get("kind") == "mention" for b in lt["bindings"])}
        self.assertFalse(targets & {"RelSageArOpenDocument", "RelSageApOpenDocument"})


class UnservedRelations(unittest.TestCase):
    def test_every_unserved_relation_has_one_not_served_declaration_with_an_ask(self):
        catalog = schema.load_catalog()
        served = schema.load_schema(catalog=catalog)
        coverage = json.loads(schema.COVERAGE_PATH.read_text(encoding="utf-8"))
        declared = coverage["not_served"]
        prisma = json.loads((schema.META_DIR / "portal_prisma.json").read_text(encoding="utf-8"))
        report = schema.pending_report(catalog)
        # A pending relation the catalog serves is no not_served declaration: it waits for
        # its type's promotion into domains/: public.app_user, served live since 2026-10-26
        # (pii-marked RelPublicAppUser; the pending Person waits for promotion).
        # app_bc_entity_map was promoted into domains/bc_entity_map.json on 2026-10-27.
        self.assertEqual({e["relation"] for e in report if e["served"]},
                         {"public.app_user"})
        pending = {e["relation"]: e["file"] for e in report if not e["served"]}
        targets = {fk["to"]: fk.get("target_type")
                   for fk in coverage["prisma_relations_not_bound"]
                   if fk["reason"] == "target relation not served"}
        route_reads = {relation for e in json.loads(source_registry.REGISTRY_PATH.read_text(
                       encoding="utf-8"))["entries"] if e["kind"] == "api_route"
                       for relation in e.get("relations", ())} - set(catalog.served())
        self.assertEqual(set(declared), set(targets) | set(pending) | route_reads |
                         set(coverage["excluded_relations"]) |
                         {"public." + m["table"] for m in prisma["other_models"].values()
                          if "public." + m["table"] not in catalog.served()})
        self.assertEqual(set(declared) & set(catalog.served()), set())
        self.assertEqual({rel: declared[rel]["object_type"] for rel in targets}, targets)
        self.assertEqual({rel: declared[rel]["declared_by"] for rel in pending}, pending)
        # served now (app_user since 2026-10-26; the lot and warehouse relations bound as
        # generated types 12-06): no not_served declaration
        for now_served in ("public.app_user", "public.app_inventory_lot", "public.app_warehouse"):
            self.assertNotIn(now_served, declared)
        types = {entry["object_type"] for entry in declared.values()}
        self.assertEqual(len(types), len(declared))   # one declaration per relation
        for tid in types:
            spec = served.object_types[tid]
            self.assertEqual((spec["availability"]["state"], spec["bindings"]),
                             ("not_served", []), tid)
            self.assertRegex(spec["availability"]["upstream_ask"], r"^Q\d+$")
        # The referencing columns stay plain values: no served link reaches a not_served type.
        self.assertEqual({lid for lid, link in served.link_types.items()
                          if {link["from"], link["to"]} & types}, set())


class BoundRelationsProject(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = schema.load_schema()
        cls.temp = tempfile.TemporaryDirectory()
        path = Path(cls.temp.name) / "store.sqlite"
        cls.report = build_store(path, cls.schema, {"portal_api": Source(ROWS)},
                                 normalizer=identifiers.normalize,
                                 clock=lambda: datetime(2026, 10, 2, tzinfo=timezone.utc))
        cls.conn = sqlite3.connect(str(path), check_same_thread=False)
        cls.tools = ot.OntologyTools(
            ot.StoreReader(cls.conn), ot.ReadPolicy(tenant="plx", audiences={"api:*": {"ops"}}),
            schema=ot.SchemaView.from_compiled(cls.schema), grammar=identifiers,
            item_gate=lambda actor, handle: True)
        cls.traverse = TraverseTools(cls.tools)
        cls.actor = Actor("plx", frozenset({"ops", "finance"}))

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()
        cls.temp.cleanup()

    def call(self, tool, **arguments):
        tools = self.traverse if tool == "plx.around" else self.tools
        out = tools.call(tool, arguments, self.actor)
        self.assertNotIn("error", out, out)
        return out

    def test_each_bound_relation_projects_typed_cited_values(self):
        for relation, object_id, prop, value, unit, currency in VALUES:
            with self.subTest(relation=relation):
                row = self.conn.execute(
                    "SELECT value, unit, currency, l1_handle FROM object_values "
                    "WHERE object_id = ? AND property = ?", (object_id, prop)).fetchone()
                self.assertIsNotNone(row, (object_id, prop))
                self.assertEqual(row[:3], (value, unit, currency))
                self.assertTrue(row[3].startswith(f"api://{relation}/"), row[3])

    def test_declared_links_are_verified(self):
        for frm, link_type, to in LINKS:
            with self.subTest(link=link_type):
                tiers = [r[0] for r in self.conn.execute(
                    "SELECT tier FROM links WHERE from_object = ? AND link_type = ? AND to_object = ?",
                    (frm, link_type, to))]
                self.assertEqual(tiers, ["verified"])

    def test_a_staging_test_batch_slot_is_never_fm_bronze(self):
        lineage = dict(self.conn.execute(
            "SELECT object_id, lineage FROM object_versions WHERE object_id IN (?, ?)",
            (SLOT, TEST_SLOT)))
        self.assertEqual(lineage, {SLOT: "fm_bronze", TEST_SLOT: "gold_native_staging"})

    def test_find_resolves_a_quote_and_an_mo_line_with_citations(self):
        quote = self.call("plx.find", query="quo-2026-0042")
        self.assertEqual(quote["status"], "found", quote)
        (candidate,) = quote["candidates"]
        self.assertEqual((candidate["object"]["object_id"], candidate["reason"]),
                         (QUOTE, "exact_identifier"))
        self.assertTrue(candidate["matched"]["raw"]["origin"]["citation"].startswith(
            "api://public.app_quote/"))
        line = self.call("plx.find", object_type="AssemblyOrderComponent",
                         filters=[{"property": "lot_number", "op": "eq", "value": "LOT-77-A"}])
        self.assertEqual(line["status"], "found", line)
        self.assertEqual([c["object"]["object_id"] for c in line["candidates"]], [MO_LINE])

    def test_around_walks_from_the_quote_to_its_order_and_lines(self):
        for link_type, direction, expected, tier in (
                ("Quote.converted_to", "forward",
                 'SalesOrder:portal.app_sales_order:{"id":"so-1"}', "lead"),
                ("QuoteLine.line_of", "reverse", LINE, "verified")):
            with self.subTest(link=link_type):
                # Portal-native quotes are never authority (R1): their values never win and
                # a link joining them to other records reads as a lead; the Portal's own
                # foreign key from a quote's line to its quote is that key, a link.
                out = self.call("plx.around", **{"from": QUOTE, "tier_floor": "lead", "path": [
                    {"link_type": link_type, "direction": direction}]})
                # A record reached only by a lead is listed apart as possibly related,
                # never in the answer's objects (ae3cfbfc91).
                held = out.get("possibly_related", {}) if tier == "lead" else out
                if tier == "lead":
                    self.assertEqual((out["objects"], out["edges"]), ([], []))
                self.assertEqual([o["object_id"] for o in held["objects"]], [expected])
                (edge,) = held["edges"]
                self.assertEqual(edge["tier"], tier)
                (reached,) = held["objects"]
                self.assertTrue(reached["display"]["origin"]["citation"].startswith("api://"))



class PendingPeopleAndLots(unittest.TestCase):
    LOT = 'InventoryLot:portal.app_inventory_lot:{"id":"fm-wlp-9"}'
    PERSON = 'PortalUser:portal.app_user:{"id":"u-1"}'

    PII_READER, OPS_READER = Actor("plx", frozenset({"ops", "hr"})), Actor("plx", frozenset({"ops"}))

    @classmethod
    def setUpClass(cls):
        cls.served = schema.load_schema(catalog=schema.load_catalog())
        # Catalog conformance of the pending columns (PENDING_PEOPLE_LOTS) is checked where
        # every pending file loads against a catalog serving them: test_bc_mapping.
        cls.schema = schema.load_schema(include_pending=True)
        cls.temp = tempfile.TemporaryDirectory()
        path = Path(cls.temp.name) / "store.sqlite"
        build_store(path, cls.schema, {"portal_api": Source({**ROWS, **PENDING_ROWS})},
                    normalizer=identifiers.normalize,
                    clock=lambda: datetime(2026, 10, 2, tzinfo=timezone.utc))
        cls.conn = sqlite3.connect(str(path), check_same_thread=False)
        cls.tools = ot.OntologyTools(
            ot.StoreReader(cls.conn), ot.ReadPolicy(tenant="plx", audiences={"api:*": {"ops"}},
                                               markings={"pii": frozenset({"hr"})}),
            schema=ot.SchemaView.from_compiled(cls.schema), grammar=identifiers,
            item_gate=lambda actor, handle: True)
        cls.traverse = TraverseTools(cls.tools)

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()
        cls.temp.cleanup()

    def test_person_binds_no_secret_and_no_phone(self):
        (binding,) = self.schema.object_types["PortalUser"]["bindings"]
        read = set(binding["key"]) | {src["path"].split(".", 1)[0]
                                      for p in self.schema.object_types["PortalUser"]["properties"]
                                      for src in p["sources"]}
        self.assertTrue(read)
        self.assertEqual({c for c in read
                          if re.search(r"password|secret|token|phone|hash|otp", c, re.I)}, set())
        # Only columns the live catalog serves (2026-10-26: no name, email or job title).
        served = set(schema.load_catalog().relations["public.app_user"].columns)
        self.assertEqual(read - served, set())
        self.assertEqual(set(PENDING_PEOPLE_LOTS["public.app_user"]) - served, set())

    def test_links_to_person_and_lot_are_the_generators_unserved_foreign_keys(self):
        coverage = json.loads(schema.COVERAGE_PATH.read_text(encoding="utf-8"))
        owners = self.schema.portal_bindings()
        expected = {}
        for fk in coverage["prisma_relations_not_bound"]:
            to = {"public.app_user": "PortalUser", "public.app_inventory_lot": "InventoryLot"}.get(fk["to"])
            if to is None:
                continue
            self.assertIn("link", fk, fk)   # every such key's from columns are served
            for from_tid, binding in owners[fk["from"]]:
                expected[f"{from_tid}.{fk['link']['name']}"] = (
                    from_tid, to, binding["id"], fk["link"]["pairs"])
        derived = {lid: (link["from"], link["to"], link["bindings"][0]["from_binding"],
                         link["bindings"][0]["pairs"])
                   for lid, link in self.schema.link_types.items()
                   if link["to"] in ("PortalUser", "InventoryLot") and link["bindings"][0]["kind"] == "fk"}
        self.assertEqual(derived, expected)
        # public.app_user is served live since 2026-10-26: no foreign key to it is "not bound"
        # any more, so the pending Person has no derived link (it was 19 FKs, TASK-3355 added
        # app_approval_record.approved_by). Each key a generated raw type holds is now a
        # verified link to the pii-marked RelPublicAppUser; the keys of curated types wait for
        # the Person promotion.
        self.assertEqual(len([v for v in expected.values() if v[1] == "PortalUser"]), 0)
        self.assertNotIn("public.app_user", {fk["to"] for fk in coverage["prisma_relations_not_bound"]})
        link = self.served.link_types["RelPublicAppApprovalRecord.approved_by"]
        self.assertEqual((link["to"], link["bindings"][0]["kind"], link["bindings"][0]["tier_ceiling"]),
                         ("RelPublicAppUser", "fk", "verified"))
        self.assertFalse({lid for lid in derived} & set(self.served.link_types))

    def test_served_schema_keeps_not_served_placeholders(self):
        for tid in ("PortalUser", "InventoryLot"):
            placeholder = self.served.object_types[tid]
            self.assertEqual((placeholder["availability"]["state"], placeholder["bindings"]),
                             ("not_served", []))
        self.assertEqual(self.served.object_types["PortalUser"]["markings"], ["pii"])

    def test_a_lot_is_the_served_generated_record_linked_to_its_product(self):
        # The pending InventoryLot binding is retired (12-10): public.app_inventory_lot is
        # served and bound as the generated RelPublicAppInventoryLot (12-06), which keeps the
        # lot row once, with its product link, even with the pending files loaded. A curated
        # InventoryLot (lot-number identity, batch and assembly links) over the served relation
        # is a schema change for a migration.
        gen = 'RelPublicAppInventoryLot:gen.public.app_inventory_lot:{"id":"fm-wlp-9"}'
        held = [r[0] for r in self.conn.execute(
            "SELECT object_id FROM objects WHERE object_id LIKE '%app_inventory_lot%'")]
        self.assertEqual(held, [gen])
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM objects WHERE object_id = ?", (self.LOT,)).fetchone())
        linked = dict(self.conn.execute(
            "SELECT link_type, to_object FROM links WHERE from_object = ?", (gen,)))
        self.assertEqual(linked, {
            "RelPublicAppInventoryLot.product": 'Product:portal.app_product:{"id":"p-1"}'})
        read = self.tools.call("plx.object", {"object_id": gen}, self.OPS_READER)
        self.assertNotIn("error", read, read)

    def test_a_person_is_pii_marked_and_withheld_without_the_marking(self):
        # public.app_user is served live since 2026-10-26 (a reduced column set), so the
        # foreign keys to it are no longer "not bound": the pending Person has no derived
        # link here (it had Quote.created_by_user and PurchaseRequisition.requester). The
        # marking still withholds it from a reader without it, by find and by object.
        links = dict(self.conn.execute(
            "SELECT link_type, from_object FROM links WHERE to_object = ?", (self.PERSON,)))
        self.assertEqual(links, {})
        query = {"object_type": "PortalUser",
                 "filters": [{"property": "user_role", "op": "eq", "value": "PROCUREMENT"}]}
        allowed = self.tools.call("plx.find", query, self.PII_READER)
        self.assertEqual([c["object"]["object_id"] for c in allowed["candidates"]], [self.PERSON])
        denied = self.tools.call("plx.find", query, self.OPS_READER)
        self.assertEqual(denied.get("candidates", []), [])
        for reader, reached in ((self.PII_READER, True), (self.OPS_READER, False)):
            with self.subTest(reader=sorted(reader.principals)):
                read = self.tools.call("plx.object", {"object_id": self.PERSON}, reader)
                self.assertEqual("error" in read, not reached, read)


class ServedPeopleAccessIsPiiMarked(unittest.TestCase):
    """Every relation of the catalog's people-access domain (users, departments, access
    grants, elevations) is a generated type that only a reader holding ``pii`` reaches."""
    PII_READER, OPS_READER = Actor("plx", frozenset({"ops", "hr"})), Actor("plx", frozenset({"ops"}))

    @classmethod
    def setUpClass(cls):
        catalog = schema.load_catalog()
        cls.schema = schema.load_schema(catalog=catalog)
        cls.relations = sorted(n for n, r in catalog.relations.items()
                               if r.domain == "people-access")
        rows = {"public.app_user": [{"id": "u-9", "user_role": "PROCUREMENT", "is_active": "true"}],
                "public.app_department": [{"id": "d-9", "name": "Quality", "code": "QA"}],
                "public.app_approval_record": [{"id": "ar-9", "approved_by_id": "u-9",
                                                "record_type": "QUOTE", "file_name": "spec.pdf"}]}
        cls.temp = tempfile.TemporaryDirectory()
        path = Path(cls.temp.name) / "store.sqlite"
        build_store(path, cls.schema, {"portal_api": Source(rows)}, normalizer=identifiers.normalize,
                    clock=lambda: datetime(2026, 10, 26, tzinfo=timezone.utc))
        cls.conn = sqlite3.connect(str(path), check_same_thread=False)
        cls.tools = ot.OntologyTools(
            ot.StoreReader(cls.conn), ot.ReadPolicy(tenant="plx", audiences={"api:*": {"ops"}},
                                               markings={"pii": frozenset({"hr"})}),
            schema=ot.SchemaView.from_compiled(cls.schema), grammar=identifiers,
            item_gate=lambda actor, handle: True)
        cls.traverse = TraverseTools(cls.tools)

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()
        cls.temp.cleanup()

    def test_the_eight_people_access_relations_are_served_and_pii_marked(self):
        self.assertEqual(len(self.relations), 8)
        for name in self.relations:
            with self.subTest(relation=name):
                (tid,) = [t for t, spec in self.schema.object_types.items()
                          if any(b["relation"] == name for b in spec["bindings"])]
                self.assertEqual(self.schema.object_types[tid]["markings"], ["pii"])

    def test_a_reader_without_pii_finds_and_reads_none_of_them(self):
        for tid, prop, value in (("RelPublicAppUser", "user_role", "PROCUREMENT"),
                                 ("RelPublicAppDepartment", "code", "QA")):
            stored = [r[0] for r in self.conn.execute(
                "SELECT object_id FROM object_versions WHERE object_id LIKE ?", (tid + ":%",))]
            self.assertEqual(len(stored), 1, (tid, stored))
            with self.subTest(type=tid):
                query = {"object_type": tid,
                         "filters": [{"property": prop, "op": "eq", "value": value}]}
                found = self.tools.call("plx.find", query, self.PII_READER)
                self.assertEqual([c["object"]["object_id"] for c in found.get("candidates", [])], stored)
                self.assertEqual(self.tools.call("plx.find", query, self.OPS_READER).get("candidates", []), [])
                self.assertIn("error", self.tools.call("plx.object", {"object_id": stored[0]}, self.OPS_READER))
                self.assertNotIn("error", self.tools.call("plx.object", {"object_id": stored[0]}, self.PII_READER))

    def test_a_reader_without_pii_neither_traverses_to_nor_text_finds_them(self):
        # The verified key approved_by_id links the (unmarked) approval record to the user;
        # a free-text query reaches the department by its name.
        (user,) = [r[0] for r in self.conn.execute(
            "SELECT object_id FROM object_versions WHERE object_id LIKE 'RelPublicAppUser:%'")]
        (record,) = [r[0] for r in self.conn.execute(
            "SELECT object_id FROM object_versions WHERE object_id LIKE 'RelPublicAppApprovalRecord:%'")]
        (dept,) = [r[0] for r in self.conn.execute(
            "SELECT object_id FROM object_versions WHERE object_id LIKE 'RelPublicAppDepartment:%'")]
        for reader, reached in ((self.PII_READER, True), (self.OPS_READER, False)):
            with self.subTest(reader=sorted(reader.principals)):
                around = self.traverse.call("plx.around", {
                    "from": record, "tier_floor": "lead",
                    "path": [{"link_type": "RelPublicAppApprovalRecord.approved_by",
                              "direction": "forward"}]}, reader)
                self.assertNotIn("error", around, around)
                self.assertEqual([o["object_id"] for o in around["objects"]],
                                 [user] if reached else [])
                if not reached:
                    self.assertNotIn(user, json.dumps(around))
                found = self.tools.call("plx.find", {"query": "Quality"}, reader)
                ids = [c["object"]["object_id"] for c in found.get("candidates", [])]
                self.assertEqual(dept in ids, reached, found)
                if not reached:
                    self.assertNotIn(dept, json.dumps(found))


if __name__ == "__main__":
    unittest.main()
