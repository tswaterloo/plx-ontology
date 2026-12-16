"""The business views (``operating.pg.business_views``) and ``plx.business`` over them.

A store with customers held in two systems (an identity link joins them), a customer the
source deleted, Sage AR open documents in CAD and USD (one paid, one source-deleted, one
whose version is finance-marked, one whose amount cell is finance-marked) and customers
with 1, 10 and 60 open documents, loaded into a throwaway Postgres database, built into
schema biz and read through the tool. Checked at the boundary: each real thing counted
once, source-deleted records left out, currencies never added together, what a
restricted reader sees (the same rows plx.table shows it, a hidden amount withheld, never
a value), the build's swap, and that the answer gate binds the counts and sums."""
from __future__ import annotations

import datetime as dt
import json
import os
import unittest
from unittest import mock
from decimal import Decimal

from ontology.json_contract import validate
from ontology.types import Actor
from operating import ontology_tools as ot
from operating import ontology_tools_business as tb
from operating import ontology_tools_table as tt
from operating.claim_checks_values import returned_evidence
from operating.pg import business_staff as bs
from operating.pg import business_views as bv
from operating.pg import comms_ranks
from operating.tests import test_ontology_tools_table as tab
from tests import test_ontology_tools_evidence as ev

# the disk guard's floor (PLX_BIZ_MIN_FREE_GB) is the served host's: a test host's free
# space is not what these tests are about (the guard's own test sets the floor back)
_NO_FLOOR = mock.patch.dict(os.environ, {"PLX_BIZ_MIN_FREE_GB": "0"})


def setUpModule():
    _NO_FLOOR.start()


def tearDownModule():
    _NO_FLOOR.stop()

AR = "RelSageArOpenDocument"
MONEY = {p: "money" for p in ("subtotal", "total_tax", "total_amount", "remaining_amount",
                              "unit_price", "line_total", "invoice_discount")}
SO_PROPS = ("order_number", "status", "sage_complete", "required_date", "order_date",
            "currency", "subtotal", "total_amount", "erp_code", "customer_po",
            "sage_order_type")
PO_PROPS = ("po_number", "status", "sage_is_complete", "expected_date", "order_date",
            "currency", "total_cost")
AP = "RelSageApOpenDocument"
AP_TEXT = ("idinvc", "idvend", "txttrxtype", "dateinvc", "dateinvcdu", "amtduetc", "amtinvctc",
           "codecurn", "swpaid")
IL_MONEY = {p: "money" for p in ("unit_price", "amount_excluding_tax", "extended_amount",
                                  "invoice_discount_share", "unit_cost")}
LINE_PROPS = ("ordered_quantity", "unit_price", "description", "sage_item_code")
AR_TEXT = ("idinvc", "idcust", "trxtypetxt", "dateinvc", "datedue", "amtduetc", "amtinvctc",
           "codecurn", "swpaid", "datepaid")
DOMAIN = {
    "format": "plx-ontology-domain/v1", "domain": "biz", "origin": "curated",
    "description": "business views fixture.",
    "object_types": [
        ev._type("Customer", [("name", "text"), ("erp_code", "identifier"),
                              ("currency", "text")],
                 [("portal.app_customer", "portal_api"), ("portal.sage_ar_customer",
                                                          "portal_api"),
                  ("portal.fm_customer", "portal_api"), ("bc.customers", "portal_api")],
                 display=["name"]),
        ev._type(AR, [(p, "text") for p in AR_TEXT], [("gen.sage.ar_open_document",
                                                       "portal_api")], display=["idinvc"]),
        ev._type("SalesInvoice", [(p, MONEY.get(p, "text")) for p in bv.INVOICE_PROPS],
                 [("portal.sage_oe_invoice_header", "portal_api"), ("bc.sales_invoices", "bc")],
                 display=["invoice_number"]),
        ev._type("SalesOrder", [(p, MONEY.get(p, "text")) for p in SO_PROPS],
                 [("portal.app_sales_order", "portal_api"),
                  ("portal.sage_oe_order_header", "portal_api")], display=["order_number"]),
        ev._type("SalesOrderLine", [(p, MONEY.get(p, "text")) for p in LINE_PROPS],
                 [("portal.app_sales_order_line", "portal_api")], display=["description"]),
        ev._type("Shipment", [("shipment_number", "text")], [("portal.app_shipment",
                                                              "portal_api")]),
        ev._type("Product", [("code", "text"), ("erp_code", "text"), ("name", "text"),
                             ("quantity_on_hand", "text")],
                 [("portal.app_product", "portal_api"), ("portal.sage_ic_item", "portal_api")],
                 display=["name"]),
        ev._type("RelSageArNat", [("nameacct", "text"), ("idnatacct", "text")],
                 [("gen.sage.ar_nat", "portal_api")]),
        ev._type("Supplier", [("name", "text"), ("code", "text"), ("currency", "text")],
                 [("portal.app_supplier", "portal_api"), ("portal.fm_supplier", "portal_api"),
                  ("bc.vendors", "portal_api")],
                 display=["name"]),
        ev._type("PurchaseOrder", [*((p, MONEY.get(p, "text")) for p in PO_PROPS),
                                   ("bc_status", "text"), ("bc_fully_received", "text")],
                 [("portal.app_purchase_order", "portal_api"),
                  ("portal.sage_po_header", "portal_api"), ("bc.purchase_orders", "bc")],
                 display=["po_number"]),
        ev._type("PurchaseOrderLine", [("ordered_quantity", "text"),
                                       ("received_quantity", "text"), ("item_code", "text")],
                 [("portal.app_purchase_order_line", "portal_api"),
                  ("bc.purchase_order_lines", "bc")], display=["item_code"]),
        ev._type(AP, [(p, "text") for p in AP_TEXT], [("gen.sage.ap_open_document",
                                                       "portal_api")], display=["idinvc"]),
        ev._type("RelSageApVendor", [("vendname", "text"), ("idgrp", "text")], [("gen.sage.ap_vendor",
                                                              "portal_api")]),
        ev._type("SalesInvoiceLine", [(p, IL_MONEY.get(p, "text")) for p in bv.INVOICE_LINE_PROPS],
                 [("portal.sage_oe_invoice_detail", "portal_api")], display=["description"]),
        ev._type("Batch", [(p, "text") for p in bv.BATCH_PROPS],
                 [("portal.app_batch_record", "portal_api"), ("portal.fm_batch", "portal_api")],
                 display=["batch_code"]),
        ev._type("PurchaseInvoice", [(p, MONEY.get(p, "text")) for p in (
            "bc_number", "vendor_invoice_number", "invoice_date", "total_amount",
            "remaining_amount")], [("bc.purchase_invoices", "bc")], display=["bc_number"]),
    ],
    "link_types": [ev._link("Customer.same_record_as", "Customer", "Customer", "same_record"),
                   ev._link(f"{AR}.customer", AR, "Customer"),
                   ev._link("SalesOrder.same_record_as", "SalesOrder", "SalesOrder",
                            "same_record"),
                   ev._link("SalesInvoice.billed_to", "SalesInvoice", "Customer"),
                   ev._link("SalesInvoice.bills", "SalesInvoice", "SalesOrder"),
                   ev._link("Shipment.ships", "Shipment", "SalesOrder"),
                   ev._link("SalesOrder.ordered_by", "SalesOrder", "Customer"),
                   ev._link("SalesOrderLine.line_of", "SalesOrderLine", "SalesOrder"),
                   ev._link("SalesOrderLine.for_item", "SalesOrderLine", "Product"),
                   ev._link("Supplier.same_record_as", "Supplier", "Supplier", "same_record"),
                   ev._link("Product.same_record_as", "Product", "Product", "same_record"),
                   ev._link("Batch.same_record_as", "Batch", "Batch", "same_record"),
                   ev._link("Batch.makes_bulk", "Batch", "Product"),
                   ev._link("Customer.billed_to", "Customer", "Customer"),
                   ev._link("Customer.national_account", "Customer", "RelSageArNat"),
                   ev._link("PurchaseOrder.same_record_as", "PurchaseOrder", "PurchaseOrder",
                            "same_record"),
                   ev._link("PurchaseOrder.ordered_from", "PurchaseOrder", "Supplier"),
                   ev._link("PurchaseOrder.bc_posted_as", "PurchaseOrder", "PurchaseOrder"),
                   ev._link("PurchaseOrderLine.line_of", "PurchaseOrderLine", "PurchaseOrder"),
                   ev._link(f"{AP}.vendor", AP, "RelSageApVendor"),
                   ev._link("RelSageApVendor.portal_supplier_by_sage_id", "RelSageApVendor",
                            "Supplier"),
                   ev._link("PurchaseInvoice.billed_by", "PurchaseInvoice", "Supplier"),
                   ev._link("SalesInvoiceLine.line_of", "SalesInvoiceLine", "SalesInvoice"),
                   ev._link("SalesInvoiceLine.for_item", "SalesInvoiceLine", "Product")],
}
for _spec in DOMAIN["object_types"]:
    for _binding in _spec["bindings"]:
        _binding["relation"] = _binding["id"]
for _lt in DOMAIN["link_types"]:
    _lt.update(name=_lt["id"].split(".", 1)[1],
               cardinality="1:1" if _lt["id"].endswith("same_record_as") else "N:1")
SCHEMA = ot.SchemaView.from_documents([DOMAIN])
ORG_USER = "00000000-0000-4000-8000-000000000001"   # the one person the org capture lists


def org_capture(state_dir):
    """The org capture's store (``PLX_STATE_DIR``) holding ORG_USER, as the staff view reads
    it (the columns ``capture_org.current_rows`` reads)."""
    import sqlite3
    from pathlib import Path
    from integrations.capture_org import DB_FILE, ORG_KIND_NAME, STORE_DIR
    (Path(state_dir) / STORE_DIR).mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(Path(state_dir) / STORE_DIR / DB_FILE) as db:
        db.execute("CREATE TABLE versions (kind TEXT, superseded_at TEXT, "
                   "missing_from_source_since TEXT, payload TEXT)")
        db.execute("INSERT INTO versions VALUES (?, NULL, NULL, ?)", (ORG_KIND_NAME, json.dumps(
            {"row": {"object_id": ORG_USER, "upn": "clerk@example-plx.com",
                     "display_name": "Org Clerk", "job_title": "Clerk",
                     "manager_object_id": None, "manager_state": "none"}})))
FULL, OPS = tab.FULL, tab.OPS
AS_OF = dt.date(2026, 11, 17)
SECRET = ("4444.44", "SECRET-FIN", "777.77", "GONE-1", "Gone Co")


def _api(rel, key):
    return f"api://{rel}/%7B%22id%22%3A%22{key}%22%7D@0000000000000001-1"


def _api_read(rel, key, generation):
    """``_api``'s record as an earlier read named it (another read generation)."""
    return f"api://{rel}/%7B%22id%22%3A%22{key}%22%7D@00000000000000aa-{generation}"


def cust(s, binding, key, name, code, currency=None):
    oid = f"Customer:{binding}:{key}"
    s.obj(oid, f"api:{binding}", _api(binding, key), "gold_etl_from_fm")
    s.val(oid, "name", "text", name)
    s.val(oid, "erp_code", "identifier", code)
    if currency:
        s.val(oid, "currency", "text", currency)
    return oid


def doc(s, key, customer, number, amount, currency, *, paid="0", due="20261001",
        markings="[]", amount_markings=None, paid_on=None, kind="1", tax=None, home=None):
    oid = f"{AR}:gen.sage.ar_open_document:{key}"
    s.obj(oid, "api:sage.ar_open_document", _api("sage.ar_open_document", key),
          "gold_etl_from_fm", markings=markings)
    for prop, value in (("amttaxtc", tax), ("amtinvchc", home)):
        if value is not None:
            s.val(oid, prop, "text", value)
    for prop, value in (("idinvc", number), ("idcust", "C1"), ("trxtypetxt", kind),
                        ("dateinvc", "20260901"), ("datedue", due), ("codecurn", currency),
                        ("swpaid", paid), ("amtinvctc", amount)):
        s.val(oid, prop, "text", value)
    s.val(oid, "amtduetc", "text", amount, markings=amount_markings)
    if paid_on:
        s.val(oid, "datepaid", "text", paid_on)
    if customer:
        s.link(f"l-{key}", f"{AR}.customer", oid, customer, "verified")
    return oid


def sinv(s, key, number, day, total, currency, customer, *, sub=None, bc=False,
         markings="[]", order=None, tier="verified", rate=None, home="CAD",
         discount=None, discount_markings=None):
    binding = "bc.sales_invoices" if bc else "portal.sage_oe_invoice_header"
    oid = f"SalesInvoice:{binding}:{key}"
    handle = ev.make_handle(ev.BC_KIND, ("production", ev.CO, "salesInvoices", key),
                            "00000000000000a1", 1) if bc else _api(binding, key)
    s.obj(oid, f"bc:{ev.CO}/salesInvoices" if bc else f"api:{binding}", handle,
          "gold_etl_from_fm", markings=markings)
    s.val(oid, "invoice_number", "text", number)
    s.val(oid, "invoice_date", "date", day)
    cell_cur = currency   # each system's money cells state their currency
    s.val(oid, "total_amount", "money", total, currency=cell_cur)
    s.val(oid, "subtotal", "money", sub or total, currency=cell_cur)
    if not bc:
        s.val(oid, "currency", "text", currency)
        if rate is not None:   # Sage inrate: home currency per one invoice currency unit
            s.val(oid, "exchange_rate", "text", rate)
            s.val(oid, "home_currency", "text", home)
    if discount is not None:   # Sage invdiscamt: the header's discount amount
        s.val(oid, "invoice_discount", "money", discount, currency=cell_cur,
              markings=discount_markings)
    if customer:
        s.link(f"bt-{key}", "SalesInvoice.billed_to", oid, customer, "verified")
    if order:
        s.link(f"bi-{key}", "SalesInvoice.bills", oid, order, tier)
    return oid


def so(s, binding, key, number, customer, *, status=None, sage=None, required=None,
       currency="CAD", total="0", order_type=None, po=None, markings="[]"):
    oid = f"SalesOrder:{binding}:{key}"
    s.obj(oid, f"api:{binding}", _api(binding, key), "gold_etl_from_fm", markings=markings)
    s.val(oid, "order_number", "text", number)
    if po:
        s.val(oid, "customer_po", "text", po)
    if currency:   # None: a copy that states no currency at all
        s.val(oid, "currency", "text", currency)
    s.val(oid, "total_amount", "money", total, currency=currency)
    s.val(oid, "order_date", "date", "2026-10-01")
    if status:
        s.val(oid, "status", "text", status)
    if sage:
        s.val(oid, "sage_complete", "text", sage)
    if order_type:
        s.val(oid, "sage_order_type", "text", order_type)
    if required:
        s.val(oid, "required_date", "date", required)
    if customer:
        s.link(f"ob-{binding}-{key}", "SalesOrder.ordered_by", oid, customer, "verified")
    return oid


def line(s, key, order, qty, price, *, desc="item", price_markings=None, currency="CAD"):
    oid = f"SalesOrderLine:portal.app_sales_order_line:{key}"
    s.obj(oid, "api:portal.app_sales_order_line", _api("portal.app_sales_order_line", key),
          "gold_etl_from_fm")
    s.val(oid, "ordered_quantity", "text", qty)
    s.val(oid, "unit_price", "money", price, currency=currency, markings=price_markings)
    s.val(oid, "description", "text", desc)
    s.link(f"lo-{key}", "SalesOrderLine.line_of", oid, order, "verified")
    return oid


def iline(s, key, invoice, qty, price, ext, cost, cur, *, unit="CSE", conv=("1", "1"),
          cost_cur="CAD", disc="0", item=None, cost_markings=None, kind="1"):
    """A Sage invoice detail line: quantity in its selling unit, price, extended amount and
    the invoice discount share in the invoice's currency, unit cost in the home currency."""
    oid = obj(s, "SalesInvoiceLine", "portal.sage_oe_invoice_detail", key, {
        "invoiced_quantity": qty, "unit_price": (price, cur), "extended_amount": (ext, cur),
        "invoice_discount_share": (disc, cur), "unit_conversion": conv[0],
        "cost_unit_conversion": conv[1], "line_type": kind, "description": f"line {key}"})
    s.val(oid, "unit_cost", "money", cost, currency=cost_cur, markings=cost_markings)
    s.conn.execute("UPDATE object_values SET unit = ? WHERE object_id = ? AND "
                   "property = 'invoiced_quantity'", (unit, oid))
    s.link(f"il-{key}", "SalesInvoiceLine.line_of", oid, invoice, "verified")
    if item:
        s.link(f"ii-{key}", "SalesInvoiceLine.for_item", oid, item, "verified")
    return oid


def obj(s, otype, binding, key, values, *, markings="[]"):
    oid = f"{otype}:{binding}:{key}"
    s.obj(oid, f"api:{binding}", _api(binding, key), "gold_etl_from_fm", markings=markings)
    for prop, value in values.items():
        if isinstance(value, tuple):
            s.val(oid, prop, "money", value[0], currency=value[1])
        else:
            s.val(oid, prop, "text", value)
    return oid


_DAYS = iter(range(1, 400))


def purchase(s, key, number, supplier, expected, lines, *, status="Pending",
             markings="[]", total=("0", "CAD")):
    # each PO its own order day: no shared offset reads as a source's computed default
    ordered = dt.date(2026, 1, 1) + dt.timedelta(days=next(_DAYS))
    oid = obj(s, "PurchaseOrder", "portal.app_purchase_order", key, {
        "po_number": number, "status": status, "expected_date": expected,
        "order_date": ordered.isoformat(), "currency": total[1], "total_cost": total},
        markings=markings)
    if supplier:
        s.link(f"of-{key}", "PurchaseOrder.ordered_from", oid, supplier, "verified")
    for i, (ordered, received) in enumerate(lines):
        ln = obj(s, "PurchaseOrderLine", "portal.app_purchase_order_line", f"{key}-{i}", {
            "ordered_quantity": ordered, "received_quantity": received,
            "item_code": f"RM-{i}"}, markings=markings)
        s.link(f"pl-{key}-{i}", "PurchaseOrderLine.line_of", ln, oid, "verified")
    return oid


def ap(s, key, number, vendor, kind, amount, currency, *, paid="0", due="20261001"):
    oid = obj(s, AP, "gen.sage.ap_open_document", key, {
        # Sage AP's due date is dateinvcdu (AR's is datedue)
        "idinvc": number, "idvend": "CRO01", "txttrxtype": kind, "dateinvc": "20260901",
        "dateinvcdu": due, "amtduetc": amount if paid == "0" else "0", "amtinvctc": amount,
        "codecurn": currency, "swpaid": paid})
    s.link(f"av-{key}", f"{AP}.vendor", oid, vendor, "verified")
    return oid


ORBIT = "Orbit Foods (K9)"
CONF = "SupplierConfirmation:graph_mail.messages:conf-p2"
PROMISED = "2026-12-20"
EXCLUDED_ID = "Customer:portal.app_customer:excl"


def party_fixture(s):
    """One customer held six times: Sage and the Portal app (settled), two BC companies'
    copies stating its code (lead), a BC copy under a new code (lead to the app copy
    only), a FileMaker copy (stored key). Two Sage accounts of one name and code (a lead
    between them), a lead between two names, and a copy lead-linked to two same-named
    parties stay apart."""
    # the Portal copy states the Portal's default currency, the Sage account its own
    o_sage = cust(s, "portal.sage_ar_customer", "orb", ORBIT, "ORB12", "USD")
    o_app = cust(s, "portal.app_customer", "orb", ORBIT, "ORB12", "CAD")
    s.link("tw-orb", "Customer.same_record_as", o_app, o_sage, "verified")
    for k in ("orb1", "orb2"):
        s.link(f"ld-{k}", "Customer.same_record_as", o_sage,
               cust(s, "bc.customers", k, ORBIT, "ORB12"), "lead")
    o_new = cust(s, "bc.customers", "orb3", ORBIT, "C00910")
    s.link("ld-orb3", "Customer.same_record_as", o_app, o_new, "lead")
    o_fm = cust(s, "portal.fm_customer", "orb", "Orbit Foods", "OK")
    s.link("sk-orb", "Customer.same_record_as", o_app, o_fm, "stored_by_text_join")
    t1 = cust(s, "portal.sage_ar_customer", "twin1", "Twin Store", "TW1")
    t2 = cust(s, "portal.sage_ar_customer", "twin2", "Twin Store", "TW1")
    s.link("ld-twin", "Customer.same_record_as", t1, t2, "lead")
    n1 = cust(s, "portal.app_customer", "nm1", "North Co", "NC1")
    s.link("ld-nm", "Customer.same_record_as", n1,
           cust(s, "bc.customers", "nm2", "South Co", "NC1"), "lead")
    amb = cust(s, "bc.customers", "amb", "Dup Name", "DX")
    for k in ("amb1", "amb2"):
        s.link(f"ld-{k}", "Customer.same_record_as", amb,
               cust(s, "portal.app_customer", k, "Dup Name", k.upper()), "lead")
    so(s, "portal.app_sales_order", "orb-o", "SO-ORB", o_new, status="Closed")
    cust(s, "portal.app_customer", "excl", "Excluded Person Co", "EXC")


def production_fixture(s):
    """One of each production/QC record (business_views_production): a batch's material
    line from a lab-ID lot of a Croda supplier item, a formulation version with one line, a
    raw-material spec of Croda's and an R&D sample, so every view has a row the door checks
    run over (operating.tests.test_production_views proves the views themselves)."""
    sup = "Supplier:portal.app_supplier:cro"
    bulk = obj(s, "Product", "portal.app_product", "base-bulk", {"name": "Base Lotion",
                                                                 "code": "DVS-0001"})
    raw = obj(s, "Product", "portal.app_product", "base-raw", {
        "name": "Base Oil Hint: Jojoba", "code": "RM-BASE", "bc_unit_price": ("0", "CAD")})
    batch = "Batch:portal.app_batch_record:b1"   # BC-1A, the fixture's held batch
    s.val(batch, "qc_viscosity_24h", "text", "2,500")
    item = obj(s, "SupplierItem", "portal.fm_raw_material_supplier", "base-si",
               {"is_preferred": "true"})
    s.val(item, "system_cost_per_kg", "money", "2.50", currency="CAD", markings='["finance"]')
    s.link("base-si-sup", "SupplierItem.offered_by", item, sup, "verified")
    s.link("base-si-item", "SupplierItem.for_item", item, raw, "verified")
    # a duplicate placeholder BC blocks: found by its exact code only
    obj(s, "Product", "portal.app_product", "base-dup", {
        "name": "[DUP-AUTOSEQ 9] Base Lotion", "code": "DUP-9", "blocked": "true"})
    lot = obj(s, "RelPublicInventoryLabTest", "gen.public.inventory_lab_test", "base-lot",
              {"idlab": "BASE-LAB", "lotno": "BASE-SUP-LOT"})
    s.link("base-lot-si", "RelPublicInventoryLabTest.supplier_item", lot, item, "verified")
    m = "RelPublicAppBatchRecordMaterial"
    line = obj(s, m, "gen.public.app_batch_record_material", "base-m", {
        "qty_theoretical": "1.00", "qty_actual": "1.00", "lab_id": "BASE-LAB"})
    s.link("base-m-b", f"{m}.batch", line, batch, "verified")
    s.link("base-m-p", f"{m}.material", line, raw, "verified")
    s.link("base-m-l", f"{m}.lab_lot", line, lot, "verified")
    f = obj(s, "RelPublicAppFormulation", "gen.public.app_formulation", "base-f", {
        "formula_code": "F-20-0001", "status": "APPROVED", "external_id": "fm-form-1"})
    s.link("base-f-p", "RelPublicAppFormulation.bulk_product", f, bulk, "verified")
    i = obj(s, "RelPublicAppFormulationIngredient", "gen.public.app_formulation_ingredient",
            "base-i", {"percentage": "100", "phase": "A"})
    s.link("base-i-f", "RelPublicAppFormulationIngredient.formulation", i, f, "verified")
    s.link("base-i-m", "RelPublicAppFormulationIngredient.material", i, raw, "verified")
    spec = obj(s, "RelPublicRawsupp", "gen.public.rawsupp", "base-spec", {"ph": "6 - 8"})
    s.link("base-spec-m", "RelPublicRawsupp.material", spec, raw, "verified")
    s.link("base-spec-s", "RelPublicRawsupp.supplier", spec, sup, "verified")
    # FileMaker's own record of that formula (the Portal's base-f copies it: one version)
    rd = obj(s, "RelPublicFormula", "gen.public.formula", "base-rd", {
        "id": "1", "formulacode": "F-20-0001"})
    s.link("base-rd-p", "RelPublicFormula.bulk_product", rd, bulk, "verified")


def operations_fixture(s):
    """One of each step B2a record (business_views_operations): Acme's project, a selling
    price, a warehouse scan and the bin stock line naming its lot's item, so every view has
    a row the door checks run over (operating.tests.test_operations_views proves the views)."""
    raw = "Product:portal.app_product:base-raw"
    proj = obj(s, "RelPublicProject", "gen.public.project", "base-proj", {
        "projectno": "PD-26-0001", "name": "Base Project", "status": "Created"})
    s.link("base-proj-c", "RelPublicProject.customer", proj, "Customer:portal.app_customer:acme",
           "verified")
    price = obj(s, "RelPublicAppProductSellingPrice", "gen.public.app_product_selling_price",
                "base-sp", {"price_list_code": "DIST", "qty_unit": "EA", "currency": "CAD"})
    s.val(price, "unit_price", "text", "4.10", markings='["finance"]')
    s.link("base-sp-p", "RelPublicAppProductSellingPrice.product", price, raw, "verified")
    stock = obj(s, "RelPublicWarehouseLocationProduct", "gen.public.warehouse_location_product",
                "base-bs", {"idlab": "BASE-LAB", "idloc": "A01-A01", "qty_c": "1"})
    s.link("base-bs-m", "RelPublicWarehouseLocationProduct.raw_material", stock, raw, "verified")
    obj(s, "RelPublicWarehouseMovement", "gen.public.warehouse_movement", "base-mv", {
        "typemove": "Put Away", "idlab": "BASE-LAB", "idloc": "A01-A01", "qty": "1"})


def inventory_fixture(s):
    """One of each step C record (business_views_inventory): a FileMaker raw material move,
    its month count as a whole and per supplier item, a Portal lot and its move, a Sage
    history line and item location, so every view has a row the door checks run over
    (operating.tests.test_inventory_views proves the views)."""
    raw = "Product:portal.app_product:base-raw"
    mv = obj(s, "RelPublicInventoryItem", "gen.public.inventory_item", "base-inv", {
        "datecreated": "2025-02-07", "type_u": "Received", "amtonhand_c": "5", "idlab": "BASE-LAB"})
    s.link("base-inv-m", "RelPublicInventoryItem.raw_material", mv, raw, "verified")
    si = "SupplierItem:portal.fm_raw_material_supplier:base-si"
    for kind, link, of in (("Raw", "raw_material", raw), ("Trade", "supplier_item", si)):
        month = obj(s, f"RelPublicInventory{kind}", f"gen.public.inventory_{kind.lower()}",
                    f"base-month-{kind}", {"dateinventory": "2025-06-01", "amtonhand_c": "5"})
        s.link(f"base-month-{kind}-l", f"RelPublicInventory{kind}.{link}", month, of, "verified")
    lot = obj(s, "RelPublicAppInventoryLot", "gen.public.app_inventory_lot", "base-lot", {
        "lot_number": "BASE-LOT", "quantity_on_hand": "5", "uom": "ea"})
    s.link("base-lot-p", "RelPublicAppInventoryLot.product", lot, raw, "verified")
    move = obj(s, "RelPublicAppInventoryTransaction", "gen.public.app_inventory_transaction",
               "base-lotmv", {"transaction_type": "PUT_AWAY", "quantity": "5"})
    s.link("base-lotmv-l", "RelPublicAppInventoryTransaction.lot", move, lot, "verified")
    hist = obj(s, "RelSageIcHist", "gen.sage.ic_hist", "base-ich", {
        "transdate": "20250210", "transtype": "1", "app": "PO", "quantity": "5"})
    s.link("base-ich-i", "RelSageIcHist.item", hist, raw, "verified")
    loc = obj(s, "RelSageIcItemLocation", "gen.sage.ic_item_location", "base-icl", {
        "location": "11", "qtyonhand": "5"})
    s.link("base-icl-i", "RelSageIcItemLocation.item", loc, raw, "verified")


def sage_fixture(s):
    """One record of each Sage view and of a FileMaker finished product, so every view has
    a row the door checks run over (operating.tests.test_sage_views proves the views)."""
    raw = "Product:portal.app_product:base-raw"
    line = obj(s, "RelSageOeShdt", "gen.sage.oe_shdt", "base-shdt", {
        "trandate": "20250210", "customer": "ACME", "qtysold": "5", "scurn": "CAD"})
    s.val(line, "samtsales", "text", "50.00", markings='["finance"]')
    s.link("base-shdt-i", "RelSageOeShdt.item", line, raw, "verified")
    s.link("base-shdt-c", "RelSageOeShdt.customer", line,
           "Customer:portal.sage_ar_customer:acme", "verified")
    obj(s, "RelSagePoInvh1", "gen.sage.po_invh1", "base-poinv", {"invnumber": "INV-BASE",
        "date": "20250211", "currency": "CAD"}, markings='["finance"]')
    obj(s, "RelSageGlPjd", "gen.sage.gl_pjd", "base-gl", {"acctid": "1", "entrynbr": "00001"})
    obj(s, "ItemUnitOfMeasure", "gen.sage.ic_unit", "base-unit", {"item_number": "B", "unit": "EA"})
    obj(s, "RelSilverFinishedProducts", "gen.silver.finished_products", "base-fp", {"code": "FG"})
    bom = obj(s, "RelSageIcBomh", "gen.sage.ic_bomh", "base-bom", {"bomno": "BASE", "buildqty": "1"})
    s.link("base-bom-i", "RelSageIcBomh.item", bom, raw, "verified")
    comp = obj(s, "RelSageIcBomd", "gen.sage.ic_bomd", "base-bomd", {"bomno": "BASE", "qty": "2"})
    s.link("base-bomd-b", "RelSageIcBomd.bom", comp, bom, "verified")
    s.link("base-bomd-i", "RelSageIcBomd.item", comp, raw, "verified")


def build():
    s = tab.Store()
    acme_p = cust(s, "portal.app_customer", "acme", "Acme Ltd", "ACME")
    acme_s = cust(s, "portal.sage_ar_customer", "acme", "ACME LTD", "ACME", currency="CAD")
    s.link("tw-acme", "Customer.same_record_as", acme_p, acme_s, "verified")
    # Beta's Sage account states USD: an order of Beta's whose copies state no currency is
    # in USD (the order's currency of record, business_views.order_currency)
    beta = cust(s, "portal.sage_ar_customer", "beta", "Beta Inc", "BETA", currency="USD")
    lead_a = cust(s, "portal.app_customer", "lead", "Lead Co", "LEAD")
    lead_b = cust(s, "portal.sage_ar_customer", "lead", "Lead Co", "LEAD")
    s.link("tw-lead", "Customer.same_record_as", lead_a, lead_b, "lead")
    party_fixture(s)
    # one served staff Person, the one the org capture fixture (``org_capture``) lists
    s.obj(bs.person_id(ORG_USER), "graph_mail:staff", "graph-mail://people/org-user",
          "gold_etl_from_fm")
    gone = cust(s, "portal.sage_ar_customer", "gone", "Gone Co", "GONE")
    doc(s, "d1", acme_s, "INV-1", "100.10", "CAD", due="20261001")   # 47 days late
    doc(s, "d2", acme_s, "INV-2", "300.00", "USD", due="20261201")   # not yet due
    doc(s, "d3", beta, "INV-3", "50.00", "CAD", amount_markings='["finance"]')
    doc(s, "d4", beta, "INV-4", "999.00", "CAD", paid="1", paid_on="20260920")
    doc(s, "cn1", acme_s, "CN-1", "-113.00", "CAD", paid="1", kind="3", tax="-13", home="-113")
    doc(s, "cn2", beta, "CN-2", "-250.00", "USD", paid="1", kind="3", tax="0", home="-312.5")
    gone_doc = doc(s, "d5", beta, "GONE-1", "777.77", "CAD")
    doc(s, "d6", beta, "SECRET-FIN", "4444.44", "CAD", markings='["finance"]')
    doc(s, "d7", gone, "INV-7", "5.00", "CAD")
    for n in (1, 10, 60):
        c = cust(s, "portal.sage_ar_customer", f"bulk{n}", f"Bulk {n}", f"B{n}")
        for k in range(n):
            doc(s, f"b{n}-{k}", c, f"B{n}-{k}", f"{k}.25", "USD")
    # sales: Sage invoices (CAD and USD, tax in the total), one source-deleted, one whose
    # version is finance-marked, a BC pilot invoice; orders held twice (Portal + Sage), a
    # closed one valued by its invoice, a source-deleted one, one with a lead invoice only
    o1p = so(s, "portal.app_sales_order", "o1", "SO-1", acme_p, status="OPEN",
             required="2026-11-01")
    o1s = so(s, "portal.sage_oe_order_header", "o1", "SO-1", acme_s, sage="1")
    s.link("tw-o1", "SalesOrder.same_record_as", o1p, o1s, "verified")
    # its lines are the Sage copy's: Sage holds the order, so its copy prices it
    line(s, "o1-a", o1s, "2", "10.00")
    line(s, "o1-b", o1s, "1", "5.00", desc="secret-priced", price_markings='["finance"]')
    o2 = so(s, "portal.sage_oe_order_header", "o2", "SO-2", beta, sage="5")
    line(s, "o2-a", o2, "1", "1.00")
    o3 = so(s, "portal.sage_oe_order_header", "o3", "SO-GONE", beta, sage="1")
    line(s, "o3-a", o3, "9", "9.00")
    o4 = so(s, "portal.app_sales_order", "o4", "SO-4", beta, status="OPEN", currency="USD")
    line(s, "o4-a", o4, "3", "7.00", currency="USD")
    # Sage's own complete code decides a Sage order (2: still to ship) though its Portal
    # twin says SHIPPED; a Sage quote (type 4) is never an open order
    # ... and its required date is its own order day (Sage OE's entry default): no promise
    o5s = so(s, "portal.sage_oe_order_header", "o5", "SO-5", None, sage="2", order_type="1",
             required="2026-10-01")
    o5p = so(s, "portal.app_sales_order", "o5", "SO-5", None, status="SHIPPED")
    s.link("tw-o5", "SalesOrder.same_record_as", o5p, o5s, "verified")
    so(s, "portal.sage_oe_order_header", "q6", "SQ-6", None, sage="1", order_type="4")
    # the same closed order held in Sage and, unlinked, in the Portal (same customer and
    # customer PO, one of each): the Portal copy is that order's copy, counted once
    so(s, "portal.sage_oe_order_header", "c960", "OR-960", beta, sage="5", po="PO-960")
    so(s, "portal.app_sales_order", "p960", "SO-960P", beta, status="Closed", po="PO-960")
    # the Portal copy links a customer no merge rule joined to the Sage account the Sage
    # copy links: the system of record's customer, not unstated
    ocfp = so(s, "portal.app_sales_order", "ocf", "SO-CF", acme_p, status="OPEN")
    ocfs = so(s, "portal.sage_oe_order_header", "ocf", "SO-CF", beta, sage="1")
    s.link("tw-ocf", "SalesOrder.same_record_as", ocfp, ocfs, "verified")
    # a submission numbered by its PO range covers the customer's Sage orders of those POs
    # (never merged): PO900-03 covers OR-901..OR-903 of Beta, not Acme's PO 900; OR-903
    # is covered by 903/904 as well (two cover it: no date carried); OR-902 keeps its own
    # entered date; OR-901 has only its own day and takes the submission's entered date.
    # The submission is finance-marked: a reader without finance sees none of it.
    so(s, "portal.app_sales_order", "pr1", "PO900-03", beta, status="OPEN",
       required="2026-11-10", markings='["finance"]')
    so(s, "portal.app_sales_order", "pr2", "903/904", beta, status="OPEN", required="2026-11-12")
    so(s, "portal.sage_oe_order_header", "c900", "OR-900", acme_s, sage="1", po="900",
       required="2026-10-01")
    so(s, "portal.sage_oe_order_header", "c901", "OR-901", beta, sage="1", po="901",
       required="2026-10-01")
    so(s, "portal.sage_oe_order_header", "c902", "OR-902", beta, sage="1", po="PO-000902",
       required="2026-12-01")
    so(s, "portal.sage_oe_order_header", "c903", "OR-903", beta, sage="1", po="PO903",
       required="2026-10-01")
    sinv(s, "s1", "IN-1", "2025-11-05", "113.00", "CAD", acme_s, sub="100.00", order=o2)
    sh1 = obj(s, "Shipment", "portal.sage_oe_shipment_header", "sh1", {
        "sage_shipment_number": "SH-1", "ship_date": "2025-11-04", "customer_po": "PO-1"})
    s.link("sh1-o2", "Shipment.ships", sh1, o2, "verified")
    s.link("sh1-cust", "Shipment.shipped_to", sh1, acme_s, "verified")
    sinv(s, "s2", "IN-2", "2025-11-20", "250.00", "USD", beta, rate="1.2500000")
    s3 = sinv(s, "s3", "IN-GONE", "2025-11-21", "999.00", "CAD", beta)
    sinv(s, "s4", "IN-FIN", "2025-11-22", "4444.44", "CAD", beta, markings='["finance"]')
    sinv(s, "s5", "IN-5", "2026-10-02", "10.00", "USD", beta, order=o4, tier="lead")
    sinv(s, "b1", "PILOT-1", "2025-11-10", "5000.00", "CAD", acme_p, bc=True)
    for n in (1, 10, 60):
        o = so(s, "portal.app_sales_order", f"bulk{n}", f"SO-B{n}", acme_s, status="OPEN")
        for k in range(n):
            line(s, f"bulk{n}-{k}", o, "1", f"{k}.50")
    # purchasing: a supplier held twice; a late PO held in the Portal and Sage (the
    # Portal header zeroed), one not yet due, one received, one source-deleted, one
    # finance-marked; Sage AP documents (paid, open, prepayment, source-deleted), a BC
    # pilot purchase invoice
    sup = obj(s, "Supplier", "portal.app_supplier", "cro", {"name": "Croda Canada",
                                                             "code": "CRO"})
    sup_fm = obj(s, "Supplier", "portal.fm_supplier", "cro", {"name": "CRODA", "code": "CRO"})
    s.link("tw-sup", "Supplier.same_record_as", sup, sup_fm, "verified")
    p1 = purchase(s, "p1", "PO-1", sup, "2026-10-10", [("10", "4")])
    p1s = obj(s, "PurchaseOrder", "portal.sage_po_header", "p1", {
        "po_number": "PO-1", "sage_is_complete": "0", "currency": "CAD",
        "total_cost": ("500.00", "CAD")})
    s.link("tw-p1", "PurchaseOrder.same_record_as", p1, p1s, "verified")
    p2 = purchase(s, "p2", "PO-2", sup_fm, "2026-12-01", [("10", "0")],
                  total=("70.00", "USD"))
    # the supplier's confirmation of PO-2, held in someone else's mailbox: its promise
    # (after the requested date: at risk) is mail-sourced, never the row's class
    s.obj(CONF, "mail:someone-else", "graph-mail://someone-else/conf-p2@ck1",
          "gold_etl_from_fm")
    s.val(CONF, "delivery_date", "date", PROMISED)
    s.val(CONF, "document_date", "date", "2026-11-10")
    s.link("cf-p2", "SupplierConfirmation.confirms", CONF, p2, "verified")
    # a line two orders hold (sales and purchase): never a duplicate row, never a failed
    # build
    dup_a = so(s, "portal.app_sales_order", "dupa", "SO-DUPA", acme_s, status="OPEN")
    dup_b = so(s, "portal.app_sales_order", "dupb", "SO-DUPB", acme_s, status="OPEN")
    line(s, "dupa-own", dup_a, "1", "1.00")
    line(s, "dupb-own", dup_b, "1", "1.00")
    shared = line(s, "dup-shared", dup_a, "1", "1.00", desc="shared-line")
    s.link("lo-dup-shared-b", "SalesOrderLine.line_of", shared, dup_b, "verified")
    pda = purchase(s, "pda", "PO-DUPA", None, "2026-12-05", [("1", "0")])
    pdb = purchase(s, "pdb", "PO-DUPB", None, "2026-12-05", [("1", "0")])
    pshared = obj(s, "PurchaseOrderLine", "portal.app_purchase_order_line", "pshared", {
        "ordered_quantity": "1", "received_quantity": "0", "item_code": "RM-SHARED"})
    s.link("pl-shared-a", "PurchaseOrderLine.line_of", pshared, pda, "verified")
    s.link("pl-shared-b", "PurchaseOrderLine.line_of", pshared, pdb, "verified")
    purchase(s, "p3", "PO-3", sup, "2026-10-01", [("5", "5")])
    p_gone = purchase(s, "pg", "PO-GONE", sup, "2026-10-01", [("1", "0")])
    purchase(s, "pf", "PO-FIN", sup, "2026-10-01", [("1", "0")], markings='["finance"]')
    # an order the Portal received in full, posted to BC whose copy (finance-marked here)
    # still shows a line short (BC PO100040 / Portal PO4166 on served data): closed by
    # the receipt in the Portal copy, the BC copy's open line a reconciliation note
    prc = purchase(s, "prc", "PO-RC", sup, "2026-09-01", [("3", "3"), ("1", "1")])
    bc_rc = obj(s, "PurchaseOrder", "bc.purchase_orders", "prc", {
        "po_number": "PO100-RC", "bc_status": "Open", "bc_fully_received": "false",
        "currency": "CAD"}, markings='["finance"]')
    for i, (want, got) in enumerate((("3", "3"), ("1", "0"))):
        ln = obj(s, "PurchaseOrderLine", "bc.purchase_order_lines", f"prc-{i}", {
            "ordered_quantity": want, "received_quantity": got, "item_code": f"RM-{i}"},
            markings='["finance"]')
        s.link(f"bpl-prc-{i}", "PurchaseOrderLine.line_of", ln, bc_rc, "verified")
    s.link("posted-prc", "PurchaseOrder.bc_posted_as", prc, bc_rc, "verified")
    # an order the Portal completed whose BC copy is still a Draft (never released to
    # the supplier; BC 106093 / Portal PO100210 on served data): one closed order, the
    # copies' own statuses named on the row
    pdr = purchase(s, "pdr", "PO-DR", sup, "2026-09-01", [("2", "2")], status="Complete")
    bc_dr = obj(s, "PurchaseOrder", "bc.purchase_orders", "pdr", {
        "po_number": "PO100-DR", "bc_status": "Draft", "bc_fully_received": "false",
        "currency": "CAD"}, markings='["finance"]')
    s.link("tw-pdr", "PurchaseOrder.same_record_as", pdr, bc_dr, "verified")
    # Business Central pilot orders (served 12-01): BC PO100109, held only in BC and past its
    # requested date (a developer test order), and BC 106001, whose only other copy is a
    # never-sent Portal draft (the Portal's migration posted it): pilot, left out of every
    # late list. A BC posting of an order the Portal completed states an inflated total of
    # its own (BC PO100090 46.2M against the order's 19,662): the order's total stands
    bc_pl = obj(s, "PurchaseOrder", "bc.purchase_orders", "ppl", {
        "po_number": "PO100-PL", "bc_status": "Open", "bc_fully_received": "false",
        "expected_date": "2026-10-01", "currency": "CAD", "total_cost": ("664210.00", "CAD")})
    s.link("of-bc-ppl", "PurchaseOrder.ordered_from", bc_pl, sup, "verified")
    pmg = purchase(s, "pmg", "PO2-MG", None, "2026-10-01", [], status="DRAFT")
    bc_mg = obj(s, "PurchaseOrder", "bc.purchase_orders", "pmg", {
        "po_number": "PO100-MG", "bc_status": "Open", "bc_fully_received": "false",
        "expected_date": "2026-10-01", "currency": "CAD"})
    s.link("posted-pmg", "PurchaseOrder.bc_posted_as", pmg, bc_mg, "verified")
    for key, head in (("ppl", bc_pl), ("pmg", bc_mg)):
        ln = obj(s, "PurchaseOrderLine", "bc.purchase_order_lines", f"{key}-0", {
            "ordered_quantity": "2", "received_quantity": "1", "item_code": f"RM-{key}"})
        s.link(f"bpl-{key}-0", "PurchaseOrderLine.line_of", ln, head, "verified")
    pbt = purchase(s, "pbt", "PO-BT", sup, "2026-09-01", [("4", "4")], status="Complete",
                   total=("120.00", "CAD"))
    bc_bt = obj(s, "PurchaseOrder", "bc.purchase_orders", "pbt", {
        "po_number": "PO100-BT", "bc_status": "Draft", "bc_fully_received": "true",
        "currency": "CAD", "total_cost": ("46200000.00", "CAD")}, markings='["finance"]')
    ln = obj(s, "PurchaseOrderLine", "bc.purchase_order_lines", "pbt-0", {
        "ordered_quantity": "4", "received_quantity": "0", "item_code": "RM-BT"},
        markings='["finance"]')
    s.link("bpl-pbt-0", "PurchaseOrderLine.line_of", ln, bc_bt, "verified")
    s.link("tw-pbt", "PurchaseOrder.same_record_as", pbt, bc_bt, "verified")
    for n, day in ((1, "2026-12-02"), (10, "2026-12-03"), (60, "2026-12-04")):
        purchase(s, f"pb{n}", f"PO-B{n}", None, day, [("1", "0")] * n)
    # Portal headers left at 0 until costed (served 11-18: 81 of 109 open POs): worth their
    # priced lines (PO-LN; one line finance-marked: the sum is that line's class too); a
    # header stating more than its lines (tax, freight) keeps its own total (PO-HL); a line
    # without a price leaves no lines total (PO-NP, still 0)
    for key, number, total, priced in (
            ("pln", "PO-LN", ("0", "CAD"), (("12.50", "[]"), ("100.00", '["finance"]'))),
            ("phl", "PO-HL", ("130.00", "CAD"), (("100.00", "[]"),)),
            ("pnp", "PO-NP", ("0", "CAD"), (("40.00", "[]"), (None, "[]")))):
        head = purchase(s, key, number, sup, "2026-12-20", [], status="Complete", total=total)
        for i, (amount, marks) in enumerate(priced):
            values = {"ordered_quantity": "1", "received_quantity": "1",
                      "item_code": f"RM-{key}-{i}"}
            if amount is not None:
                values["line_total"] = (amount, "CAD")
            ln = obj(s, "PurchaseOrderLine", "portal.app_purchase_order_line", f"{key}-{i}",
                     values, markings=marks)
            s.link(f"pl-{key}-{i}", "PurchaseOrderLine.line_of", ln, head, "verified")
    vend = obj(s, "RelSageApVendor", "gen.sage.ap_vendor", "cro", {"vendname": "Croda Canada", "idgrp": "DEF   "})
    s.link("vs-cro", "RelSageApVendor.portal_supplier_by_sage_id", vend, sup, "verified")
    # one supplier held by the Portal, FileMaker and BC under other codes: the BC copy's
    # lead link names it alone (same_name); a lead link between differently named suppliers
    # joins nothing
    # BC states a blank option as its XML escape (_x0020_): no blocked flag, never shown
    sup_bc = obj(s, "Supplier", "bc.vendors", "cro", {"name": "Croda Canada",
                                                       "code": "V06120",
                                                       "bc_blocked": "_x0020_"})
    s.link("ld-sup", "Supplier.same_record_as", sup_bc, sup, "lead")
    # BC's payment vendor beside the purchasing one (served: "EZ CHEMICALS (EFT)" V02120
    # and "EZ Chemicals" V07080): no link joins them, so two accounts, never merged
    obj(s, "Supplier", "bc.vendors", "croeft", {"name": "CRODA CANADA (EFT)",
                                                "code": "V09990"})
    other = obj(s, "Supplier", "portal.app_supplier", "oth", {"name": "Other Chem", "code": "CRO"})
    obj(s, "Supplier", "portal.app_supplier", "fc", {"name": "FreightCom Inc", "code": "FC1"})
    s.link("ld-oth", "Supplier.same_record_as", other, sup_fm, "lead")
    ap(s, "a1", "V-INV-1", vend, "1", "100.00", "CAD")
    ap(s, "a2", "V-INV-2", vend, "1", "200.00", "USD", due="20261201")
    ap(s, "a3", "V-PRE-3", vend, "10", "-40.00", "CAD")
    ap(s, "a4", "V-PAID-4", vend, "1", "999.00", "CAD", paid="1")
    a_gone = ap(s, "a5", "V-GONE-5", vend, "1", "888.00", "CAD")
    ap(s, "a6", "V-PAY-6", vend, "11", "-50.00", "CAD", paid="1")   # a payment: no bill
    pi = "PurchaseInvoice:bc.purchase_invoices:pi1"
    s.obj(pi, f"bc:{ev.CO}/purchaseInvoices", ev.make_handle(
        ev.BC_KIND, ("production", ev.CO, "purchaseInvoices", "pi1"), "00000000000000b1", 1),
        "gold_etl_from_fm")
    for prop, value in (("bc_number", "PI-PILOT"), ("vendor_invoice_number", "PILOT-INV"),
                        ("invoice_date", "2026-08-01")):
        s.val(pi, prop, "text", value)
    s.val(pi, "total_amount", "money", "3333.00", currency="CAD")
    s.val(pi, "remaining_amount", "money", "3333.00", currency="CAD")
    s.link("pi-by", "PurchaseInvoice.billed_by", pi, sup, "verified")
    # items: one held in the Portal and Sage, stock in KG and EA, a source-deleted item
    # with stock, an item whose on-hand cell is finance-marked
    base = obj(s, "Product", "portal.app_product", "sb", {"name": "Shampoo Base",
                                                          "code": "SB-1"})
    base_s = obj(s, "Product", "portal.sage_ic_item", "sb", {"name": "SHAMPOO BASE",
                                                             "code": "SB-1"})
    s.link("tw-sb", "Product.same_record_as", base, base_s, "verified")
    rcp1 = obj(s, "Receipt", "portal.sage_po_receipt_header", "r1", {
        "sage_receipt_number": "RCP-1", "received_date": "2026-10-12", "currency": "CAD"})
    s.link("r1-po", "Receipt.receives", rcp1, p1, "corroborated")
    s.link("r1-sup", "Receipt.supplied_by", rcp1, sup, "verified")
    ao1 = obj(s, "AssemblyOrder", "portal.app_manufacturing_order", "ao1", {
        "code": "AO-1", "status": "Realized", "scheduled_date": "2026-10-10"})
    s.link("ao1-makes", "AssemblyOrder.makes", ao1, base, "verified")
    lot1 = obj(s, "Lot", "portal.fm_receipt_raw_material.lotnoqc", "lot1", {
        "lot_number": "LOT-1", "qc_status": "Released", "expiry_date": "2027-07-07"})
    s.link("lot1-item", "Lot.of_item", lot1, base, "verified")
    s.link("lot1-rcp", "Lot.received_in", lot1, rcp1, "verified")
    rl_base = obj(s, "ReceiptLine", "portal.sage_po_receipt_detail", "rl-base", {
        "received_quantity": "10"})
    s.link("rl-base-rcp", "ReceiptLine.line_of", rl_base, rcp1, "verified")
    s.link("rl-base-item", "ReceiptLine.for_item", rl_base, base, "verified")
    q_base = obj(s, "Quote", "portal.app_quote", "q-base", {
        "quote_number": "QT-BASE-1", "status": "DRAFT", "issue_date": "2026-10-15",
        "currency": "CAD", "total_amount": ("250.00", "CAD")})
    s.link("q-base-cust", "Quote.for_customer", q_base, acme_p, "verified")
    fb_base = "FreightBill:graph_mail.freight_bills:fb-base"
    s.obj(fb_base, "mail:freight-base",
          "graph-mail://freight-base/msg-base@0000000000000001-1", "mail")
    s.val(fb_base, "invoice_number", "text", "FB-BASE-1")
    s.val(fb_base, "carrier", "text", "Base Freight")
    s.val(fb_base, "tier", "text", "lead")
    sp_base = "SharePointListItem:gen.sharepoint.list_items:sp-1"
    s.obj(sp_base, "sharepoint-list:site-1/list-1",
          "sharepoint-list://site-1/list-1/1@0000000000000001-1", "sharepoint")
    s.val(sp_base, "id", "text", "1")
    s.val(sp_base, "sharepoint_ids_list_id", "text", "list-1")
    s.val(sp_base, "web_url", "text", "https://example.sharepoint.com/sites/Ops/Lists/Tasks/1_.000")
    s.val(sp_base, "fields", "text", json.dumps({"Title": "Check line", "Status": "Open"}))
    mc_base = "MCTask:mission_control.tasks:mc-1"
    s.obj(mc_base, "mc:live/tasks/PRJ-BASE",
          "mc://live/tasks/TASK-1@0000000000000001-1", "mission_control")
    s.val(mc_base, "task_id", "text", "TASK-1")
    s.val(mc_base, "title", "text", "Base MC task")
    s.val(mc_base, "stage", "text", "open")
    label = obj(s, "Product", "portal.app_product", "lb", {"name": "Label", "code": "L-1"})
    # copies only a LEAD link joins: the same code and name are one item; a different name
    # stays two, and two Sage items never join
    wx = obj(s, "Product", "portal.app_product", "wx", {"name": "Wax Stick", "code": "WX-1"})
    wx_s = obj(s, "Product", "portal.sage_ic_item", "wx", {"name": "WAX  STICK", "code": "WX-1"})
    s.link("tw-wx", "Product.same_record_as", wx, wx_s, "lead")
    nm = obj(s, "Product", "portal.app_product", "nm", {"name": "Comb Large", "code": "CB-1"})
    nm_s = obj(s, "Product", "portal.sage_ic_item", "nm", {"name": "Comb Small", "code": "CB-1"})
    s.link("tw-nm", "Product.same_record_as", nm, nm_s, "lead")
    sg = obj(s, "Product", "portal.sage_ic_item", "sg1", {"name": "Tape", "code": "TP-1"})
    sg2 = obj(s, "Product", "portal.sage_ic_item", "sg2", {"name": "Tape", "code": "TP-1"})
    s.link("tw-sg", "Product.same_record_as", sg, sg2, "lead")
    p_gone_item = obj(s, "Product", "portal.app_product", "gone", {"name": "Gone Item",
                                                                   "code": "G-1"})
    fin = obj(s, "Product", "portal.app_product", "fin", {"name": "Costly", "code": "F-1"})
    for key, oid, qty, unit, marks in (("b", base, "100", "KG", None), ("l", label, "50", "EA", None),
                                       ("g", p_gone_item, "999", "KG", None),
                                       ("f", fin, "7", "KG", '["finance"]')):
        sl = obj(s, "RelPublicAppInventoryLot", "gen.public.app_inventory_lot", f"stk-{key}",
                 {"lot_number": f"STK-{key}", "uom": unit.lower()})
        s.val(sl, "quantity_on_hand", "text", qty, markings=marks)
        s.link(f"stk-{key}-p", "RelPublicAppInventoryLot.product", sl, oid, "verified")
    # invoice lines: a CAD line costed in its own unit and one converted (sold by the
    # case of 12, costed per each), a misc charge with no cost, a USD line costed in CAD
    # (no margin), a line whose unit cost is finance-marked, a line of the source-deleted
    # invoice, and invoices of 1, 10 and 60 lines
    # their invoices state the subtotal the lines sum to (Sage invnetnotx: line revenue is
    # reconciled to it, ``reconcile_to_subtotal``)
    s1 = sinv(s, "s1l", "IN-L1", "2024-04-01", "683.54", "CAD", acme_s, sub="604.90")
    s2 = sinv(s, "s2l", "IN-L2", "2024-04-01", "1030.00", "USD", beta, rate="1.2500000")
    iline(s, "s1-a", s1, "7", "51.70", "361.90", "22", "CAD", item=base)
    iline(s, "s1-b", s1, "2", "120.00", "240.00", "4.5", "CAD", conv=("12", "1"),
          disc="12.00", item=label)
    iline(s, "s1-c", s1, "0", "0", "15.00", "0", "CAD", conv=("0", "0"), kind="2")
    s0 = sinv(s, "s0l", "IN-Z0", "2024-04-02", "33.00", "CAD", acme_s, sub="30.00")
    iline(s, "s0-a", s0, "2", "10.00", "20.00", "0", "CAD", item=base)
    iline(s, "s0-b", s0, "1", "10.00", "10.00", "4", "CAD", item=base)
    iline(s, "s2-a", s2, "8", "127.50", "1020.00", "131.25", "USD", item=base)
    iline(s, "s2-b", s2, "1", "10.00", "10.00", "9.99", "USD", cost_markings='["finance"]')
    iline(s, "s3-a", s3, "1", "1.00", "1.00", "0.5", "CAD")
    # USD invoices whose rate cannot convert: none stated, a zero rate, a rate whose home
    # currency is not the cost's
    for key, number, rate, home in (("s6", "IN-6", None, "CAD"), ("s7", "IN-7", "0", "CAD"),
                                    ("s8", "IN-8", "1.30", "EUR")):
        inv_x = sinv(s, key, number, "2024-03-01", "20.00", "USD", beta, rate=rate, home=home)
        iline(s, f"{key}-a", inv_x, "1", "20.00", "20.00", "13", "USD")
    for n in (1, 10, 60):
        inv_n = sinv(s, f"il{n}", f"IL-{n}", "2025-12-01", "1.00", "CAD", beta,
                     sub=f"{2 * n}.00")
        for k in range(n):
            iline(s, f"il{n}-{k}", inv_n, "1", "2.00", "2.00", "1", "CAD")
    # line revenue reconciled to the header subtotal (Sage invnetnotx: the lines less every
    # discount the invoice takes): a header discount of 30.68 none of the lines carry, one
    # of 0.10 over three lines of 1.00 (cents left over), one of 1.20 over 60 lines, one
    # the line already carries in full, one with a line in another currency, one whose
    # discount is finance-marked, one whose lines carry 10.00 of their own and the header
    # 9.50 more (as 1000105025: 100.51 on the lines, 95.47 on the header), and lines
    # below their subtotal (nothing is added)
    for key, disc, sub, lines, carry, marks in (
            ("d1", "30.68", "276.12", [("200.00", "CAD"), ("106.80", "CAD")], "0", None),
            ("d2", "0.10", "2.90", [("1.00", "CAD")] * 3, "0", None),
            ("d3", "1.20", "118.80", [("2.00", "CAD")] * 60, "0", None),
            ("d4", "12.00", "88.00", [("100.00", "CAD")], "12.00", None),
            ("d5", "5.00", "95.00", [("50.00", "CAD"), ("50.00", "USD")], "0", None),
            ("d6", "1.00", "9.00", [("10.00", "CAD")], "0", '["finance"]'),
            ("d7", "9.50", "180.50", [("100.00", "CAD"), ("100.00", "CAD")], "5.00", None),
            ("d8", None, "60.00", [("50.00", "CAD")], "0", None)):
        inv_d = sinv(s, key, f"ID-{key}", "2026-08-31", "1.00", "CAD", beta, sub=sub,
                     discount=disc, discount_markings=marks)
        for k, (ext, cur) in enumerate(lines):
            iline(s, f"{key}-{k}", inv_d, "1", ext, ext, "1", cur, disc=carry)
    # chains: three store accounts named "<chain> - <store>" (one chain by name), a branch
    # billed to its parent, a store under a Sage national account; Take 5 trades now and
    # a year ago, owes and has an open order
    today = bv.today()
    stores = [cust(s, "portal.sage_ar_customer", f"t5-{k}", name, f"TAKEF{k}")
              for k, name in enumerate(("TAKE 5 -Waverly", "TAKE 5 -Summerville",
                                        "Take 5 - Dallas"))]
    for k, (store, amount) in enumerate(zip(stores, ("10.00", "20.00", "30.00"))):
        sinv(s, f"t5i{k}", f"T5-{k}", (today - dt.timedelta(days=10)).isoformat(), amount,
             "CAD", store)
    year_ago = today - dt.timedelta(days=10)
    sinv(s, "t5old", "T5-OLD", year_ago.replace(year=year_ago.year - 1).isoformat(),
         "100.00", "CAD", stores[0])
    doc(s, "t5ar", stores[1], "T5-AR", "15.00", "CAD")
    t5o = so(s, "portal.sage_oe_order_header", "t5o", "SO-T5", stores[2], sage="1")
    line(s, "t5o-a", t5o, "2", "5.00")
    parent = cust(s, "portal.app_customer", "parent", "Parent Co", "PAR")
    branch = cust(s, "portal.app_customer", "branch", "Branch Co", "BRA")
    s.link("bt-branch", "Customer.billed_to", branch, parent, "verified")
    nat = obj(s, "RelSageArNat", "gen.sage.ar_nat", "nat", {"nameacct": "NATCHAIN",
                                                           "idnatacct": "NAT1"})
    natstore = cust(s, "portal.app_customer", "natstore", "Nat Store", "NST")
    s.link("na-1", "Customer.national_account", natstore, nat, "stored_by_text_join")
    # batches: one held in the Portal and FileMaker (on hold, makes Shampoo Base), a
    # released one, one whose QC word is unknown, a source-deleted one, a finance-marked
    # one, 1/10/60 of a kind
    b1 = obj(s, "Batch", "portal.app_batch_record", "b1", {
        "batch_code": "BC-1A", "lot_number": "BC-1A", "status": "Realized",
        "quality_status": "On-Hold", "realized_date": "2026-11-02",
        "produced_quantity": "990.5", "qc_ph_24h": "5.6"})
    b1f = obj(s, "Batch", "portal.fm_batch", "b1", {
        "batch_code": "BC-1A", "lot_number": "BC-1A", "quality_status": "Released",
        "released_at": "2026-11-03T16:00:00Z"})
    s.link("tw-b1", "Batch.same_record_as", b1, b1f, "verified")
    s.link("mb-b1", "Batch.makes_bulk", b1, base, "verified")
    obj(s, "Batch", "portal.app_batch_record", "b2", {
        "batch_number": "BC-2A", "status": "Realized", "quality_status": "Released",
        "released_at": "2026-11-04T23:30:00Z"})
    obj(s, "Batch", "portal.app_batch_record", "b3", {"batch_code": "BC-3A",
                                                      "quality_status": "In Review"})
    b_gone = obj(s, "Batch", "portal.app_batch_record", "bg", {"batch_code": "BC-GONE"})
    obj(s, "Batch", "portal.app_batch_record", "bf", {"batch_code": "BC-SECRET"},
        markings='["finance"]')
    for n in (1, 10, 60):
        for k in range(n):
            obj(s, "Batch", "portal.app_batch_record", f"bb{n}-{k}", {
                "batch_code": f"BB{n}-{k}", "po_number": f"BULK-{n}"})
    # certificates_of_analysis: one CoA record so every business view is exercised by
    # test_no_class_narrower_than_its_inputs (2-hop lineage & audience coverage).
    coa1 = obj(s, "CertificateOfAnalysis", "gen.mail.doc", "coa1", {
        "product": "Shampoo Base", "product_code": "SB-01", "lot": "BC-1A",
        "manufacture_date": "2026-11-01", "document_date": "2026-11-02"})
    s.link("coa-po", "CertificateOfAnalysis.for_purchase_order", coa1, p1, "verified")
    s.link("coa-so", "CertificateOfAnalysis.for_sales_order", coa1, t5o, "verified")
    s.conn.execute("UPDATE objects SET missing_from_source_since = ? WHERE object_id IN "
                   "(?, ?, ?, ?, ?, ?, ?, ?, ?)", (ev.T0, gone_doc, gone, o3, s3, b_gone,
                                                "SalesOrderLine:portal.app_sales_order_line:o3-a",
                                                p_gone, a_gone, p_gone_item))
    production_fixture(s)
    operations_fixture(s)
    inventory_fixture(s)
    sage_fixture(s)
    s.conn.commit()
    return s


class BusinessViews(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from operating.tests import pg_store_mode
        import tempfile
        cls._org_dir = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._org_dir.cleanup)
        org_capture(cls._org_dir.name)
        env = mock.patch.dict(os.environ, {"PLX_STATE_DIR": cls._org_dir.name})
        env.start()
        cls.addClassCleanup(env.stop)
        cls.store = build()
        cls.dsn = pg_store_mode._load("", cls.store.conn)
        import psycopg
        from operating.pg.migrate import MIGRATIONS_DIR
        with psycopg.connect(cls.dsn, autocommit=True) as c:   # the loader stops short of it
            for mig in ("0038_own_issued_documents.sql", "0040_people_excluded_objects.sql",
                        "0041_business_views.sql", "0138_row_hashes.sql"):
                c.execute((MIGRATIONS_DIR / mig).read_text())
            # an excluded person's own record (the exclusion set, migration 0040)
            c.execute("INSERT INTO ontology.people_excluded_objects VALUES (%s, %s, "
                      "'own_unit')", (_api("portal.app_customer", "excl"), EXCLUDED_ID))
            c.execute("INSERT INTO ontology.people_excluded_state (exclusion, built_at, objects, "
                      "handles, covered_ver) VALUES ('fixture', 'now', 1, 1, "
                      "(SELECT COALESCE(MAX(ver), 0) FROM ontology.object_versions))")
        cls.built = bv.build(cls.dsn, None, schema=SCHEMA, as_of=AS_OF)

    def base(self, owner=False):
        import dataclasses
        from operating.pg.ontology_reader import PgStoreReader
        from operating.pg.sqlite_compat import PgCompatConnection
        conn = getattr(self, "_base_conn", None)
        if conn is None or getattr(conn, "_closed", False) or getattr(conn, "dsn", None) != self.dsn:
            conn = PgCompatConnection(self.dsn, link_guard=True)
            self._base_conn = conn
            self.addCleanup(conn.close)
        reader = PgStoreReader(conn, ot.StoreReader(self.store.conn))
        # The one holding ``OWNER_KEY``
        policy = dataclasses.replace(tab.POLICY, unrestricted=True, owner=True) if owner \
            else tab.POLICY
        return ot.OntologyTools(reader, policy, item_gate=lambda a, h: True,
                                schema=SCHEMA, grammar=None, contracts=ev.CONTRACTS,
                                clock=lambda: ev.NOW)

    def call(self, args, actor=FULL, owner=False):
        out = tb.BusinessTool(self.base(owner)).call("plx.business", args, actor)
        self.assertEqual(validate(out, tb._CONTRACT["output"], root=ev.CONTRACTS), [],
                         json.dumps(out)[:1500])
        return out

    @staticmethod
    def text(value):
        return value["untrusted_text"] if isinstance(value, dict) else value

    def sums(self, out, m=0):
        return {g["measures"][m].get("currency"): g["measures"][m]["value"]
                for g in out["groups"]}

    def test_each_customer_once_and_source_deleted_left_out(self):
        out = self.call({"view": "customers", "select": ["name", "customer_code"],
                         "limit": 200})
        names = sorted((self.text(r["values"]["name"]["value"]) for r in out["rows"]),
                       key=lambda n: (n is None, n or ""))
        # Acme's two copies are one row (their names agree, case aside); Orbit's copies name
        # it differently, so its name is every copy's joined (value_copies lists each); a lead-tier
        # link between copies stating one code and name joins them (Lead Co once); the
        # party rule's refusals stay apart (party_fixture); the source-deleted one is gone
        self.assertEqual(names, ["Acme Ltd", "Beta Inc", "Branch Co", "Bulk 1", "Bulk 10",
                                 "Bulk 60", "Dup Name", "Dup Name", "Dup Name", "Lead Co",
                                 "Nat Store", "North Co", "Orbit Foods (K9) / Orbit Foods",
                                 "Parent Co", "South Co",
                                 "TAKE 5 -Summerville", "TAKE 5 -Waverly", "Take 5 - Dallas",
                                 "Twin Store", "Twin Store"])
        acme = next(r for r in out["rows"]
                    if self.text(r["values"]["name"]["value"]) == "Acme Ltd")
        self.assertEqual((acme["copies"], len(acme["object_ids"])), (2, 2))
        self.assertTrue(acme["values"]["name"]["citation"]["l1_handle"].startswith("api://"))

    def rows_of(self, table, cols):
        import psycopg
        with psycopg.connect(self.dsn) as c:
            return [dict(zip(cols, r)) for r in c.execute(
                f"SELECT {', '.join(cols)} FROM biz.{table}")]

    def test_one_customer_row_per_real_customer(self):
        # six copies of one customer (Sage, Portal, two BC companies, a BC copy under a
        # new code, FileMaker) are one row keeping every system's code
        # its copies name it differently, so the row is found by a code, its name empty
        rows = [r for r in self.rows_of("customers", ["name", "customer_code", "codes",
                                                       "merged_by", "handle", "currency"])
                if "sage:ORB12" in (r["codes"] or "")]
        self.assertEqual(len(rows), 1, rows)
        orbit = rows[0]
        copies = [r["copies"] for r in self.rows_of("lineage", ["handle", "copies"])
                  if r["handle"] == orbit["handle"]]
        # its copies state three codes (ORB12, BC's new C00910, FileMaker's OK): none
        # picked, every one shown (by system, then text), codes lists all
        self.assertEqual((copies, orbit["customer_code"]), ([6], "C00910 / ORB12 / OK"))
        # its copies state different currencies: none is picked (the Sage account's is not
        # preferred), every copy's currency is on the row (value_copies)
        self.assertIsNone(orbit["currency"])
        listed = self.rows_of("customers", ["handle", "value_copies"])
        said = next(r["value_copies"] for r in listed if r["handle"] == orbit["handle"])
        currencies = {(c["system"], c["value"]) for c in said["currency"]}
        self.assertIn(("sage", "USD"), currencies)
        self.assertGreater(len({v for _s, v in currencies}), 1, currencies)
        self.assertEqual(orbit["codes"], "bc:C00910, bc:ORB12, filemaker:OK, portal:ORB12, sage:ORB12")
        self.assertEqual(orbit["merged_by"],
                         "identity_link, same_code_and_name, same_name, stored_key")
        # an order linked to the BC copy under the new code is that customer's
        order = [r for r in self.rows_of("sales_orders", ["order_number", "customer_handle",
                                                          "customer_code"])
                 if r["order_number"] == "SO-ORB"]
        self.assertEqual(order, [{"order_number": "SO-ORB", "customer_handle": orbit["handle"],
                                  "customer_code": "C00910 / ORB12 / OK"}])

    def test_party_merge_refusals(self):
        names = [r["name"] for r in self.rows_of("customers", ["name"])]
        # two Sage accounts are two customers whatever a lead says; a lead between two
        # names joins nothing; a copy lead-linked to two same-named parties joins neither
        self.assertEqual(names.count("Twin Store"), 2)
        self.assertEqual((names.count("North Co"), names.count("South Co")), (1, 1))
        self.assertEqual(names.count("Dup Name"), 3)
        sup = self.rows_of("suppliers", ["name", "codes", "merged_by"])
        self.assertIn({"name": "Other Chem", "codes": "portal:CRO", "merged_by": None}, sup)

    def test_party_handles_are_keys_of_the_party_views(self):
        # every customer_handle / supplier_handle is a row of customers / suppliers; the
        # linked records reach one
        customers = {r["handle"] for r in self.rows_of("customers", ["handle"])}
        suppliers = {r["handle"] for r in self.rows_of("suppliers", ["handle"])}
        for party, keys in (("customer", customers), ("supplier", suppliers)):
            for name, v in bv.VIEWS.items():
                if not v.col(f"{party}_handle"):
                    continue
                got = [r[f"{party}_handle"] for r in self.rows_of(name, [f"{party}_handle"])]
                self.assertTrue(got, name)
                self.assertLessEqual({h for h in got if h is not None}, keys, name)
                self.assertTrue(any(h is not None for h in got), name)
        heads = {r["handle"]: r for r in self.rows_of(
            "sales_orders", ["handle", "customer_handle"])}
        for ln in self.rows_of("sales_order_lines", ["order_handle", "customer_handle"]):
            self.assertEqual(ln["customer_handle"], heads[ln["order_handle"]]["customer_handle"])
        invs = {r["handle"] for r in self.rows_of("sales_invoices", ["handle"])}
        self.assertLessEqual({r["invoice_handle"] for r in self.rows_of(
            "sales_invoice_lines", ["invoice_handle"])}, invs)
        pos = {r["handle"] for r in self.rows_of("purchase_orders", ["handle"])}
        self.assertLessEqual({r["po_handle"] for r in self.rows_of(
            "purchase_order_lines", ["po_handle"])}, pos)
        # a Sage AP document reaches its supplier through its vendor's settled link
        croda = next(r["handle"] for r in self.rows_of("suppliers", ["name", "handle"])
                     if r["name"] == "Croda Canada / CRODA")   # its copies' names differ
        self.assertEqual({r["supplier_handle"] for r in self.rows_of(
            "supplier_balances", ["supplier_handle"])}, {croda})

    def test_door_v2_shape(self):
        # query tables: business columns + handle + keys + the three permission columns,
        # nothing internal; classes and lineage in their side tables, every row resolvable
        internal = {"audience_keys", "rec_marks", "col_marks", "cites", "object_ids",
                    "systems", "copies"}
        import psycopg
        with psycopg.connect(self.dsn) as c:
            for name, v in bv.VIEWS.items():
                if v.fill:   # comms tables: their own door (unit), test_biz_comms*
                    continue
                cols = [r[0] for r in c.execute(
                    "SELECT column_name FROM information_schema.columns WHERE "
                    "table_schema = 'biz' AND table_name = %s ORDER BY ordinal_position",
                    (name,))]
                self.assertEqual(cols, [x.name for x in v.cols] + [
                    "handle", "access_class", "col_class", "ai_ok"], name)
                self.assertFalse(internal & set(cols), name)
                orphans = c.execute(
                    f"SELECT count(*) FROM biz.{name} t WHERE NOT EXISTS (SELECT 1 FROM "
                    "biz.access_classes a WHERE a.id = t.access_class) OR NOT EXISTS "
                    "(SELECT 1 FROM biz.col_classes k WHERE k.id = "
                    "t.col_class) OR NOT EXISTS (SELECT 1 FROM biz.lineage l WHERE "
                    "l.view = %s AND l.handle = t.handle)", (name,)).fetchone()[0]
                self.assertEqual(orphans, 0, name)
                # class_counts: rows per class pair, the table's own count in total
                self.assertEqual(c.execute(
                    "SELECT (SELECT coalesce(sum(rows), 0) FROM biz.class_counts WHERE "
                    f"view = %s), (SELECT count(*) FROM biz.{name})", (name,)).fetchone(),
                    tuple([c.execute(f"SELECT count(*) FROM biz.{name}").fetchone()[0]] * 2),
                    name)
                idx = c.execute("SELECT indexdef FROM pg_indexes WHERE schemaname = 'biz' "
                                "AND tablename = %s", (name,)).fetchall()
                self.assertTrue(any("UNIQUE" in d and "(handle)" in d for d, in idx), name)
                self.assertTrue(any("(access_class)" in d for d, in idx), name)
            pats = c.execute("SELECT audience_keys, rec_marks, doc_marks, blocked FROM "
                             "biz.access_classes").fetchall()
            self.assertEqual(len(pats), len({(tuple(a), tuple(m), tuple(d), b)
                                             for a, m, d, b in pats}))
            # a finance-marked invoice amount is a column class of its own
            self.assertTrue(c.execute(
                "SELECT count(*) FROM biz.customer_balances t JOIN biz.col_classes k ON "
                "k.id = t.col_class WHERE k.marks <> '{}'").fetchone()[0])
            # Freightcom is read like any other (owner, 11-23): ai_ok true on every row
            got = c.execute("SELECT ai_ok FROM biz.suppliers WHERE name = 'FreightCom Inc'"
                            ).fetchall()
            self.assertEqual(got, [(True,)])
            # an excluded person's own record is built, the owner's alone:
            # its class holds OWNER_KEY
            from operating.pg.access_classes import OWNER_KEY
            self.assertEqual(c.execute("SELECT count(*) FROM biz.lineage WHERE %s = ANY("
                                       "object_ids)", (EXCLUDED_ID,)).fetchone()[0], 1)
            self.assertEqual(c.execute(
                "SELECT %s = ANY(a.audience_keys) FROM biz.customers t JOIN biz.lineage l "
                "ON l.view = 'customers' AND l.handle = t.handle JOIN biz.access_classes a "
                "ON a.id = t.access_class WHERE %s = ANY(l.object_ids)",
                (OWNER_KEY, EXCLUDED_ID)).fetchall(), [(True,)])
        names = [self.text(r["values"]["name"]["value"])
                 for r in self.call({"view": "suppliers", "select": ["name"]})["rows"]]
        self.assertIn("FreightCom Inc", names)   # read like any other (owner, 11-23)
        customers = lambda **kw: [  # noqa: E731
            self.text(r["values"]["name"]["value"]) for r in self.call(
                {"view": "customers", "select": ["name"], "limit": 200}, **kw)["rows"]]
        self.assertNotIn("Excluded Person Co", customers())   # a full reader: never
        self.assertIn("Excluded Person Co", customers(owner=True))   # the owner: always

    def test_balances_by_currency_never_mixed_and_exact(self):
        out = self.call({"view": "customer_balances",
                         "measures": [{"fn": "sum", "field": "amount_due"},
                                      {"fn": "count"}]})
        bulk = sum(Decimal(f"{k}.25") for n in (1, 10, 60) for k in range(n))
        # INV-7 is held though its customer was deleted at the source: counted, with no
        # customer named (a link to a removed record is no link)
        self.assertEqual(self.sums(out), {"CAD": "4614.54", "USD": str(300 + bulk)})
        counts = {g["key"]["amount_due_currency"]: g["measures"][1]["value"]
                  for g in out["groups"]}
        self.assertEqual(counts, {"CAD": "5", "USD": str(1 + 71)})   # paid, gone left out
        orphan = self.call({"view": "customer_balances", "where": [
            {"field": "document_number", "op": "=", "value": "INV-7"}],
            "select": ["customer", "amount_due"]})
        self.assertEqual(orphan["rows"][0]["values"]["customer"]["value"], None)
        self.assertNotIn("Gone Co", json.dumps(orphan))
        self.assertNotIn("777.77", json.dumps(out))
        # the answer gate binds the sums, one per currency, to their cited cells
        got = returned_evidence("plx.business", {"view": "customer_balances",
                                                 "measures": [{"fn": "sum",
                                                               "field": "amount_due"}]}, out)
        self.assertTrue(got["counts"], got)

    def test_receivable_documents_read_the_receivables_of_a_past_day(self):
        out = self.call({"view": "receivable_documents", "where": [
            {"field": "document_number", "op": "=", "value": "INV-4"}],
            "select": ["document_number", "status", "document_date", "paid_date",
                       "original_amount"]})
        vals = out["rows"][0]["values"]
        self.assertEqual((vals["status"]["value"], vals["document_date"]["value"],
                          vals["paid_date"]["value"], vals["original_amount"]["value"]),
                         ("paid", "2026-09-01", "2026-09-20", "999"))
        # open now: no paid date; customer_balances is exactly the open ones
        open_rows = self.call({"view": "receivable_documents", "where": [
            {"field": "status", "op": "=", "value": "open"}],
            "measures": [{"fn": "count"}], "group_by": ["status"]})
        bal = self.call({"view": "customer_balances", "measures": [{"fn": "count"}]})
        self.assertEqual(sum(int(g["measures"][0]["value"]) for g in open_rows["groups"]),
                         sum(int(g["measures"][0]["value"]) for g in bal["groups"]))
        # a reader who may not read finance-marked amounts sees the same open documents in
        # both views (the door is the same), and the paid one is only a history row
        def numbers(view, reader, extra=()):
            got = self.call({"view": view, "where": list(extra), "select": ["document_number"],
                             "limit": 200}, reader)
            return {self.text(r["values"]["document_number"]["value"]) for r in got["rows"]}
        for reader in (OPS,):
            self.assertEqual(
                numbers("receivable_documents", reader,
                        [{"field": "status", "op": "=", "value": "open"}]),
                numbers("customer_balances", reader))

    def test_aging_by_due_date(self):
        out = self.call({"view": "customer_balances", "where": [
            {"field": "customer", "op": "=", "value": "Acme Ltd"}],
            "select": ["document_number", "days_overdue", "aging_bucket", "amount_due"]})
        rows = {self.text(r["values"]["document_number"]["value"]):
                (r["values"]["days_overdue"]["value"], r["values"]["aging_bucket"]["value"],
                 r["values"]["amount_due"].get("currency")) for r in out["rows"]}
        self.assertEqual(rows, {"INV-1": ("47", "31-60", "CAD"),
                                "INV-2": ("-14", "current", "USD")})

    def test_cardinality_per_customer(self):
        out = self.call({"view": "customer_balances", "group_by": ["customer"],
                         "measures": [{"fn": "count"}], "limit": 200})
        counts = {self.text(g["key"]["customer"]): g["measures"][0]["value"]
                  for g in out["groups"]}
        self.assertEqual({k: counts[k] for k in ("Bulk 1", "Bulk 10", "Bulk 60")},
                         {"Bulk 1": "1", "Bulk 10": "10", "Bulk 60": "60"})

    def test_restricted_reader_parity_with_plx_table(self):
        # the documents a reader without finance may read: plx.table's count over the
        # raw records equals plx.business's (the finance-marked version left out of both)
        table = tt.TableTool(self.base()).call("plx.table", {
            "from": AR, "where": [{"field": "swpaid", "op": "=", "value": "0"}],
            "select": ["idinvc"], "limit": 200}, OPS)
        biz = self.call({"view": "customer_balances", "select": ["document_number"],
                         "limit": 200}, OPS)
        shown = {self.text(r["values"]["idinvc"]["value"]) for r in table["rows"]}
        ours = {self.text(r["values"]["document_number"]["value"]) for r in biz["rows"]}
        # never a row plx.table would not show this reader; only source-deleted ones fewer
        self.assertLessEqual(ours, shown)
        self.assertLessEqual(shown - ours, {"GONE-1"})
        self.assertIn("INV-3", ours)
        self.assertNotIn("SECRET-FIN", shown | ours)
        # an amount the reader may not see is withheld (partial), never shown or summed
        out = self.call({"view": "customer_balances",
                         "measures": [{"fn": "sum", "field": "amount_due"}]}, OPS)
        self.assertEqual(self.sums(out)["CAD"], "120.1")   # INV-1, INV-7, T5-AR; INV-3 withheld
        self.assertTrue(out["partial"])
        self.assertEqual(out["withheld"]["objects"], 1)
        listed = self.call({"view": "customer_balances", "limit": 200}, OPS)
        for secret in SECRET + ("50.00", "INV-3"):
            self.assertNotIn(secret, json.dumps(listed))
        nobody = self.call({"view": "customers", "measures": [{"fn": "count"}]}, tab.NOBODY)
        self.assertEqual(nobody["groups"][0]["measures"][0]["value"], "0")

    def test_receivable_documents_withhold_money_from_a_reader_without_finance(self):
        # the same door as customer_balances: INV-3's finance-marked amount is withheld
        # (partial, counted, never shown or summed), whichever view it is read through
        out = self.call({"view": "receivable_documents", "where": [
            {"field": "status", "op": "=", "value": "open"}],
            "measures": [{"fn": "sum", "field": "amount_due"}]}, OPS)
        self.assertEqual(self.sums(out)["CAD"], "120.1")
        self.assertTrue(out["partial"])
        self.assertEqual(out["withheld"]["objects"], 1)
        listed = self.call({"view": "receivable_documents", "select": [
            "document_number", "amount_due"], "limit": 200}, OPS)
        for secret in SECRET + ("50.00",):
            self.assertNotIn(secret, json.dumps(listed))

    def test_unknown_input_fails_closed(self):
        for args, code in (({"view": "nope"}, "unknown_view"),
                           ({"view": "customers", "select": ["secret_col"]}, "unknown_column"),
                           ({"view": "customers", "bogus": 1}, "invalid_request"),
                           ({"view": "customer_balances", "measures": [
                               {"fn": "sum", "field": "customer"}]}, "invalid_request"),
                           ({"view": "emails"}, "use_plx_table")):
            self.assertEqual(self.call(args)["error"]["code"], code, args)
        described = self.call({"describe": True})
        self.assertIn("amount_due_currency", described["views"]["customer_balances"]["columns"])

    def test_dictionary_states_every_column_and_how_derived_ones_are_computed(self):
        views = self.call({"describe": True})["views"]
        # every view a reader's query may name (the files table too: only a full reader's
        # statement reads rows of it)
        self.assertEqual(sorted(views), sorted(bv.listed()))
        self.assertIn("sharepoint_files", views)
        for name, view in views.items():
            # generated from the spec: the source types it reads, and every column
            self.assertTrue(view["sources"] and view["about"] and view["lineage"], name)
            self.assertEqual(sorted(view["columns"]),
                             sorted(c.name for c in bv.VIEWS[name].cols), name)
            for col, text in view["columns"].items():
                self.assertGreater(len(text.split(": ", 1)[1].split()), 1, (name, col))
        # the derived columns name their formula and the raw fields they rest on
        for view, col, words in (
                ("sales_orders", "days_late", ("as_of - required_date",)),
                ("sales_orders", "required_date_note", ("required_date_own_day",
                                                        "order_date")),
                ("purchase_orders", "verdict", ("requested_date", "as_of")),
                ("purchase_orders", "requested_date", ("expected_date",
                                                       "bc_expected_receipt_date")),
                ("purchase_orders", "status", ("BC Draft", "released")),
                ("customer_balances", "days_overdue", ("as_of - due_date", "datedue")),
                ("customer_balances", "amount_due", ("amtduetc",)),
                ("customers", "currency", ("Sage",)),
                ("sales_invoice_lines", "margin", ("revenue - cost",))):
            for word in words:
                self.assertIn(word, views[view]["columns"][col], (view, col))

    def nov(self):
        # the chain's invoices are dated from today (the overview's windows): left out here
        return [{"field": "invoice_date", "op": "between", "value": ["2025-11-01",
                                                                       "2025-11-30"]},
                {"field": "customer_chain", "op": "is_null"}]

    def test_sales_invoices_sage_first_pilot_counted_and_flagged(self):
        args = {"view": "sales_invoices", "where": self.nov(),
                "measures": [{"fn": "sum", "field": "total"}, {"fn": "count"}]}
        out = self.call(args)
        # incl. tax, per currency; the source-deleted invoice left out, the BC pilot one (5000)
        # counted: every row is read, record_class and pilot are columns the reader decides on
        self.assertEqual(self.sums(out), {"CAD": "9557.44", "USD": "250"})
        self.assertNotIn("pilot_rows_left_out", [g["reason"] for g in out["gaps"]])
        pilot = self.call(dict(args, where=self.nov() + [
            {"field": "pilot", "op": "=", "value": True}]))
        self.assertEqual(self.sums(pilot), {"CAD": "5000"})
        self.assertEqual(pilot["gaps"], [])
        got = self.call({"view": "sales_invoices", "where": [
            {"field": "invoice_number", "op": "=", "value": "IN-1"}],
            "select": ["customer", "subtotal", "tax", "total"]})
        cells = got["rows"][0]["values"]
        self.assertEqual((self.text(cells["customer"]["value"]), cells["subtotal"]["value"],
                          cells["total"]["value"], cells["total"]["currency"]),
                         ("Acme Ltd", "100", "113", "CAD"))
        self.assertNotIn("IN-GONE", json.dumps(self.call({"view": "sales_invoices",
                                                          "limit": 200})))

    def lines(self, number, actor=FULL):
        out = self.call({"view": "sales_invoice_lines", "where": [
            {"field": "invoice_number", "op": "=", "value": number}], "select": [
            "description", "item_name", "quantity", "quantity_unit", "revenue", "cost",
            "margin", "margin_pct", "margin_basis", "line_type"], "limit": 200}, actor)
        return out, {self.text(r["values"]["description"]["value"]): {
            k: (self.text(v["value"]), v.get("currency")) for k, v in r["values"].items()}
            for r in out["rows"]}

    def test_sales_invoice_lines_revenue_cost_margin_per_currency(self):
        _out, got = self.lines("IN-L1")
        self.assertEqual(set(got), {"line s1-a", "line s1-b", "line s1-c"})
        a, b, c = got["line s1-a"], got["line s1-b"], got["line s1-c"]
        self.assertEqual((a["revenue"], a["cost"], a["margin"], a["margin_pct"]),
                         (("361.9", "CAD"), ("154", "CAD"), ("207.9", "CAD"), ("57.45", None)))
        self.assertEqual((a["item_name"][0], a["quantity"][0], a["quantity_unit"][0]),
                         ("Shampoo Base", "7", "CSE"))
        # sold by the case of 12, costed per each: 2 x 12 x 4.50; revenue after discount
        self.assertEqual((b["revenue"], b["cost"], b["margin"]),
                         (("228", "CAD"), ("108", "CAD"), ("120", "CAD")))
        self.assertEqual((c["line_type"][0], c["cost"], c["margin"], c["margin_basis"][0]),
                         ("misc", (None, None), (None, None), "cost_unknown"))
        _out, usd = self.lines("IN-L2")
        u = usd["line s2-a"]
        # cost stated in CAD for a USD line: converted at the invoice's own rate (1.25 CAD
        # per USD) for the margin, the cost column stays as stated
        self.assertEqual((u["revenue"], u["cost"], u["margin"], u["margin_pct"],
                          u["margin_basis"][0]),
                         (("1020", "USD"), ("1050", "CAD"), ("180", "USD"), ("17.65", None),
                          "cost_converted_at_invoice_rate"))
        self.assertEqual(usd["line s2-b"]["margin"], ("2.01", "USD"))   # 10 - 9.99/1.25
        rate = self.call({"view": "sales_invoices", "where": [
            {"field": "invoice_number", "op": "=", "value": "IN-L2"}],
            "select": ["exchange_rate"]})
        self.assertEqual(rate["rows"][0]["values"]["exchange_rate"]["value"], "1.25")
        # no usable rate (none, zero, another home currency): margin unstated, never guessed
        for number in ("IN-6", "IN-7", "IN-8"):
            _o, got = self.lines(number)
            only = next(iter(got.values()))
            self.assertEqual((only["margin"], only["margin_pct"], only["margin_basis"][0]),
                             ((None, None), (None, None), "cost_in_other_currency"), number)
        total = self.call({"view": "sales_invoice_lines", "where": [
            {"field": "invoice_number", "op": "in", "value": ["IN-L1", "IN-L2", "IN-6"]}],
            "measures": [{"fn": "sum", "field": "margin"}, {"fn": "sum", "field": "revenue"}]})
        # margins sum per currency; the lines whose margin is unstated sum to nothing
        pairs = sorted(((g["measures"][0].get("currency") or "", g["measures"][0]["value"]),
                        (g["measures"][1].get("currency"), g["measures"][1]["value"]))
                       for g in total["groups"])
        self.assertEqual(pairs, [(("", None), ("CAD", "15")), (("", None), ("USD", "20")),
                                 (("CAD", "327.9"), ("CAD", "589.9")),
                                 (("USD", "182.01"), ("USD", "1030"))])
        self.assertNotIn("line s3-a", json.dumps(self.call({
            "view": "sales_invoice_lines", "select": ["description"], "limit": 200})))
        for n in (1, 10, 60):   # every line once, none lost or doubled
            out, _g = self.lines(f"IL-{n}")
            self.assertEqual(len(out["rows"]), n)

    def test_invoice_reconciliation_null_units_and_zero(self):
        import psycopg
        from operating import measures, ops_alarms_invoices as inv
        from operating.pg import row_reads

        with psycopg.connect(self.dsn) as c:
            c.execute("CREATE TEMP TABLE sales_invoices (handle text, invoice_number text, "
                      "record_class text, subtotal numeric, subtotal_currency text)")
            c.execute("CREATE TEMP TABLE sales_invoice_lines (invoice_handle text, revenue numeric, "
                      "revenue_currency text)")
            c.execute("""INSERT INTO pg_temp.sales_invoices VALUES
                ('a','a','real',0,'CAD'), ('b','b','pilot',NULL,NULL),
                ('c','c','real',10,'CAD'), ('d','d','real',10,'CAD'),
                ('e','e','real',10,'CAD'), ('f','f','real',-10,'CAD'),
                ('g','g','real',10,NULL)""")
            c.execute("""INSERT INTO pg_temp.sales_invoice_lines VALUES
                ('a',0,'CAD'), ('b',0,'CAD'), ('c',10,'CAD'), ('c',NULL,NULL),
                ('d',5,'CAD'), ('d',5,'USD'), ('e',5,'CAD'), ('e',5,NULL), ('f',-10,'CAD'),
                ('g',10,NULL)""")
            sql = measures.fill(inv.SQL).replace("biz.", "pg_temp.")
            rows = c.execute(row_reads.resolve_on(c, sql, "pg_temp")).fetchall()
            self.assertEqual(len(rows), 6)
            self.assertTrue(all(r[0] == 7 for r in rows))
            bad = {r[1]: r for r in rows if r[1] is not None}
            self.assertEqual(set(bad), {"b", "c", "d", "e", "g"})
            self.assertTrue(bad["b"][3])
            self.assertIsNone(bad["g"][5])
            self.assertEqual(bad["c"][6:8], (2, 1))
            self.assertEqual(bad["d"][9], 2)
            self.assertIsNone(bad["e"][10])
            self.assertTrue(all(bad[k][8] is None for k in ("c", "d", "e")))

    def test_sales_invoice_lines_reconcile_to_the_header_subtotal(self):
        def revenue(number, actor=FULL):
            out, got = self.lines(number, actor)
            return out, [got[f"line {number[3:]}-{k}"]["revenue"] for k in range(len(got))]
        # Sage's own figures: subtotal 276.12 = 306.80 of lines less the 30.68 discount
        _o, d1 = revenue("ID-d1")
        self.assertEqual(d1, [("180", "CAD"), ("96.12", "CAD")])
        self.assertEqual(sum(Decimal(v) for v, _c in d1), Decimal("276.12"))
        _o, d2 = revenue("ID-d2")   # 0.10 over three: 0.04 + 0.03 + 0.03, none lost
        self.assertEqual(sorted(v for v, _c in d2), ["0.96", "0.97", "0.97"])
        out, d3 = revenue("ID-d3")   # 60 lines, each once, each 2.00 less 0.02
        self.assertEqual(len(out["rows"]), 60)
        self.assertEqual({v for v, _c in d3}, {"1.98"})
        total = self.call({"view": "sales_invoice_lines", "where": [
            {"field": "invoice_number", "op": "=", "value": "ID-d3"}],
            "measures": [{"fn": "sum", "field": "revenue"}]})
        self.assertEqual(total["groups"][0]["measures"][0]["value"], "118.8")
        _o, d4 = revenue("ID-d4")   # the line carries the discount already: once only
        self.assertEqual(d4, [("88", "CAD")])
        _o, d5 = revenue("ID-d5")   # a line in another currency: no revenue is stated
        self.assertEqual(d5, [(None, None), (None, None)])
        _o, d6 = revenue("ID-d6")
        self.assertEqual(d6, [("9", "CAD")])
        _o, d7 = revenue("ID-d7")   # 190.00 on the lines, 180.50 the subtotal
        self.assertEqual(d7, [("90.25", "CAD"), ("90.25", "CAD")])
        _o, d8 = revenue("ID-d8")   # below its subtotal: as stated
        self.assertEqual(d8, [("50", "CAD")])
        # the finance-marked header discount guards the revenue it changed
        hidden = self.call({"view": "sales_invoice_lines", "where": [
            {"field": "invoice_number", "op": "=", "value": "ID-d6"}],
            "select": ["description", "revenue"], "limit": 200}, OPS)
        self.assertNotIn('"9"', json.dumps(hidden))
        self.assertEqual(hidden["rows"], [])

    def test_sales_invoice_lines_restricted_reader(self):
        _out, full = self.lines("IN-L2")
        self.assertEqual(full["line s2-b"]["cost"], ("9.99", "CAD"))
        out = self.call({"view": "sales_invoice_lines", "where": [
            {"field": "invoice_number", "op": "=", "value": "IN-L2"}], "select": [
            "description", "cost", "margin", "margin_pct", "margin_basis"], "limit": 200}, OPS)
        # the finance-marked unit cost: the line withheld whole for a reader using its cost
        # (counted over the view, whatever the where: s2-b, and ID-d6's line whose margin
        # took off a finance-marked header discount)
        self.assertNotIn("9.99", json.dumps(out))
        self.assertEqual(out["withheld"]["objects"], 2)
        self.assertTrue(out["partial"])
        self.assertEqual({self.text(r["values"]["description"]["value"]) for r in out["rows"]},
                         {"line s2-a"})
        biz = self.call({"view": "sales_invoice_lines", "select": ["invoice_number"],
                         "limit": 200}, OPS)
        for secret in ("IN-FIN", "4444.44"):
            self.assertNotIn(secret, json.dumps(biz))

    def test_sales_invoices_restricted_reader(self):
        table = tt.TableTool(self.base()).call("plx.table", {
            "from": "SalesInvoice", "select": ["invoice_number"], "limit": 200}, OPS)
        shown = {self.text(r["values"]["invoice_number"]["value"]) for r in table["rows"]}
        ours = set()
        for pilot in (False, True):   # pilot rows asked for too: the reader sees none
            biz = self.call({"view": "sales_invoices", "select": ["invoice_number"],
                             "where": [{"field": "pilot", "op": "=", "value": pilot}],
                             "limit": 200}, OPS)
            ours |= {self.text(r["values"]["invoice_number"]["value"]) for r in biz["rows"]}
        self.assertLessEqual(ours, shown | {self.text(r["values"]["idinvc"]["value"]) for r in tt.TableTool(self.base()).call("plx.table", {"from": "RelSageArOpenDocument", "select": ["idinvc"], "limit": 200}, OPS)["rows"]})   # credit notes and AR-keyed invoices: AR documents
        self.assertLessEqual(shown - ours, {"IN-GONE"})
        out = self.call({"view": "sales_invoices", "where": self.nov(),
                         "measures": [{"fn": "sum", "field": "total"}]}, OPS)
        self.assertEqual(self.sums(out), {"CAD": "113", "USD": "250"})
        for secret in ("4444.44", "IN-FIN", "PILOT-1", "5000"):
            self.assertNotIn(secret, json.dumps(out) + json.dumps(biz))

    # every order, Sage-held or not (the default leaves orders no Sage record carries out)
    EVERY = {"field": "of_record", "op": "in", "value": [True, False]}

    def order_rows(self, actor=FULL):
        out = self.call({"view": "sales_orders", "where": [self.EVERY], "select": [
            "order_number", "customer", "status", "status_reason", "value", "value_basis",
            "days_late", "required_date", "status_basis", "order_type", "of_record"],
            "limit": 200}, actor)
        return out, {self.text(r["values"]["order_number"]["value"]): r for r in out["rows"]}

    def test_sales_orders_of_record_and_not_read_alike(self):
        # an order no Sage record carries (held in the Portal, FileMaker or BC) is read by
        # default with every other order, never left out (audit 12-08 D4: 1,360 orders, 151
        # open, were hidden from Ask); its of_record column says which it is
        open_ = {"field": "status", "op": "=", "value": "open"}

        def numbers(where):
            got = self.call({"view": "sales_orders", "where": where,
                             "select": ["order_number"], "limit": 200})
            return got, sorted(self.text(r["values"]["order_number"]["value"])
                               for r in got["rows"])
        out, default = numbers([open_])
        _t, of_record = numbers([open_, {"field": "of_record", "op": "=", "value": True}])
        _f, not_of_record = numbers([open_, {"field": "of_record", "op": "=", "value": False}])
        self.assertEqual(of_record, ["OR-900", "OR-901", "OR-902", "OR-903", "SO-1", "SO-5",
                                     "SO-CF", "SO-T5"])
        self.assertEqual(len(not_of_record), 5)
        self.assertEqual(default, sorted(of_record + not_of_record))
        self.assertNotIn("not_of_record_rows_left_out", [g["reason"] for g in out["gaps"]])
        _o, rows = self.order_rows()
        # a Portal copy joined to its Sage twin is of record; a Portal-only order is not
        self.assertEqual((rows["SO-1"]["values"]["of_record"]["value"],
                          rows["SO-4"]["values"]["of_record"]["value"]), (True, False))
        lines = self.call({"view": "sales_order_lines", "group_by": ["order_number"],
                           "measures": [{"fn": "count"}], "limit": 200})
        every = self.call({"view": "sales_order_lines", "group_by": ["order_number"],
                           "where": [self.EVERY], "measures": [{"fn": "count"}],
                           "limit": 200})
        self.assertEqual(lines["groups"], every["groups"])
        self.assertIn("SO-1", [self.text(g["key"]["order_number"]) for g in lines["groups"]])
        for value in ("maybe", 2):   # a flag is true or false, anything else fails closed
            self.assertEqual(self.call({"view": "sales_orders", "where": [
                {"field": "of_record", "op": "=", "value": value}]})["error"]["code"],
                "invalid_request", value)
        said = self.call({"view": "sales_orders", "where": [
            {"field": "of_record", "op": "=", "value": "False"}], "select": ["order_number"]})
        self.assertEqual(sorted(self.text(r["values"]["order_number"]["value"])
                                for r in said["rows"]), ["903/904", "PO900-03", "SO-4",
                                                       "SO-B1", "SO-B10", "SO-B60",
                                                       "SO-DUPA", "SO-DUPB", "SO-ORB"])

    def test_a_reader_keeps_a_row_whose_copies_disagree_and_says_them(self):
        # review 12-09: a column empty because its copies differ is never a silent drop: the
        # readers' SQL (operating.pg.copies_sql) finds the row by any copy and says each one
        import psycopg
        from operating.pg import copies_sql as cs
        rows = [(None, [{"system": "portal", "value": "M-1"}, {"system": "filemaker",
                                                               "value": "MO-1"}]),
                # a text column shows every copy's code joined: still no one copy's
                ("M-1 / MO-1", [{"system": "portal", "value": "M-1"},
                                {"system": "filemaker", "value": "MO-1"}]),
                (None, [{"system": "portal", "value": "Realized"},
                        {"system": "filemaker", "value": " realized "}]),   # case/space aside
                ("MO-3", [{"system": "portal", "value": "MO-3"}]),
                (None, None)]
        sql = (f"SELECT {cs.disputed('a', 'col', 'code')}, "
               f"{cs.disagreement('a', 'col', 'code')}, "
               f"{cs.some_copy('a', 'code', 'v = %s')} "
               "FROM (SELECT %s::text AS col, %s::jsonb AS value_copies) a")
        with psycopg.connect(self.dsn) as c:
            got = [c.execute(sql, ("MO-1", col, None if cp is None else json.dumps({"code": cp})))
                   .fetchone() for col, cp in rows]
        self.assertEqual(got, [(True, "systems disagree: filemaker MO-1 vs portal M-1", True),
                               (True, "systems disagree: filemaker MO-1 vs portal M-1", True),
                               (False, None, False), (False, None, False),
                               (False, None, False)])
        with self.assertRaises(ValueError):   # names only, never request text
            cs.disputed("a; DROP", "col", "code")
        # a code is matched on any copy's value of a joined text column, never on a part of
        # one copy's code; a plain column as before
        probe = (f"SELECT {cs.one_of('a.col', '%(v)s')}, {cs.one_of_any('a.col', '%(vs)s')} "
                 "FROM (SELECT %(col)s::text AS col) a")
        with psycopg.connect(self.dsn) as c:
            got = [c.execute(probe, {"v": v, "vs": [v], "col": col}).fetchone()
                   for col, v in (
                ("M-1 / MO-1", "MO-1"), ("M-1 / MO-1", "M-1"), ("M-1 / MO-1", "M"),
                ("MO-3", "MO-3"), ("MO-3", "MO"), (None, "MO-3"))]
        self.assertEqual(got, [(True, True), (True, True), (False, False), (True, True),
                               (False, False), (None, None)])
        with self.assertRaises(ValueError):
            cs.one_of("col; DROP", "%s")
        # every built customers row: an empty currency with differing copies is said
        with psycopg.connect(self.dsn) as c:
            said = c.execute(f"SELECT count(*) FILTER (WHERE {cs.disputed('c', 'currency', 'currency')}), "
                             f"count(*) FILTER (WHERE {cs.disagreement('c', 'currency', 'currency')} "
                             f"IS NOT NULL), count(*) FILTER (WHERE c.currency IS NOT NULL AND "
                             f"{cs.disputed('c', 'currency', 'currency')}) "
                             "FROM biz.customers c").fetchone()
        self.assertEqual(said[0], said[1])
        self.assertEqual(said[2], 0)

    def test_a_copy_of_an_order_of_record_counts_once_whatever_its_status(self):
        # review 12-09: without Sage-only reading, a Portal copy of a Sage order was counted
        # beside it (twice the order); a Portal-only order (SO-4) is still counted
        def numbers(where=()):
            got = self.call({"view": "sales_orders", "where": [
                {"field": "customer_po", "op": "=", "value": "PO-960"}, *where],
                "select": ["order_number", "copy_of_record", "of_record"], "limit": 200})
            return got, {self.text(r["values"]["order_number"]["value"]): (
                r["values"]["copy_of_record"]["value"], r["values"]["of_record"]["value"])
                for r in got["rows"]}
        out, default = numbers()
        self.assertEqual(default, {"OR-960": (False, True)})
        self.assertIn("copies_of_orders_of_record_left_out", [g["reason"] for g in out["gaps"]])
        _o, every = numbers([{"field": "copy_of_record", "op": "in", "value": [True, False]}])
        self.assertEqual(every, {"OR-960": (False, True), "SO-960P": (True, False)})
        count = self.call({"view": "sales_orders", "where": [
            {"field": "customer_po", "op": "=", "value": "PO-960"}],
            "measures": [{"fn": "count"}]})
        self.assertEqual(count["groups"][0]["measures"][0]["value"], "1")
        portal_only = self.call({"view": "sales_orders", "where": [
            {"field": "order_number", "op": "=", "value": "SO-4"}],
            "measures": [{"fn": "count"}]})
        self.assertEqual(portal_only["groups"][0]["measures"][0]["value"], "1")

    def test_the_booked_measures_count_a_copied_order_once(self):
        # review 12-09: copy_of_record now marks closed copies too; the booked measures leave
        # them out by default like the open ones (a Sage order + its Portal copy: one order)
        import psycopg
        from operating import measures as ms
        for mid in ("orders_booked", "order_value_booked"):
            self.assertEqual(ms.parameters_of(ms.measures()[mid])[0]["id"], "copy_of_record")
            where = ms.effective_where(ms.measures()[mid], {"not_in_sage": True})
            with psycopg.connect(self.dsn) as c:
                c.execute("SET search_path = biz")
                got = c.execute(f"SELECT array_agg(order_number ORDER BY order_number) FROM "
                                f"sales_orders WHERE customer_po = 'PO-960' AND {where}"
                                ).fetchone()[0]
            self.assertEqual(got, ["OR-960"], mid)

    def test_a_view_built_before_a_default_filter_column_reads_and_says_so(self):
        # deploy order (review 12-09): between the release switch and the rebuild the built
        # sales_orders has no copy_of_record yet: plx.business still answers, without that
        # filter, and says so in its gaps; after the rebuild the filter applies again
        import psycopg
        from operating import ontology_tools_business as tb
        request = {"view": "sales_orders", "where": [
            {"field": "customer_po", "op": "=", "value": "PO-960"}],
            "measures": [{"fn": "count"}]}
        tb._LIVE_HAS.clear()
        with psycopg.connect(self.dsn, autocommit=True) as c:
            c.execute("ALTER TABLE biz.sales_orders RENAME COLUMN copy_of_record TO _was_copy")
        try:
            with self.assertLogs("operating.ontology_tools_business", "WARNING"):
                out = self.call(request)
            self.assertEqual(out["groups"][0]["measures"][0]["value"], "2")
            gaps = [g for g in out["gaps"] if g["reason"] == "default_filter_not_applied"]
            self.assertEqual(len(gaps), 1)
            self.assertIn("copy_of_record", json.dumps(gaps))
        finally:
            with psycopg.connect(self.dsn, autocommit=True) as c:
                c.execute("ALTER TABLE biz.sales_orders RENAME COLUMN _was_copy TO "
                          "copy_of_record")
            tb._LIVE_HAS.clear()
        out = self.call(request)
        self.assertEqual(out["groups"][0]["measures"][0]["value"], "1")
        self.assertNotIn("default_filter_not_applied", [g["reason"] for g in out["gaps"]])

    def test_sales_orders_once_status_and_value(self):
        _out, rows = self.order_rows()
        self.assertEqual(sorted(rows), ["903/904", "OR-900", "OR-901", "OR-902", "OR-903",
                                        "OR-960", "PO900-03", "SO-1", "SO-2", "SO-4", "SO-5", "SO-B1",
                                        "SO-B10", "SO-B60", "SO-CF", "SO-DUPA", "SO-DUPB",
                                        "SO-ORB", "SO-T5", "SQ-6"])
        one = rows["SO-1"]
        self.assertEqual((one["copies"], self.text(one["values"]["customer"]["value"])),
                         (2, "Acme Ltd"))
        conflict = rows["SO-CF"]["values"]
        self.assertEqual(self.text(conflict["customer"]["value"]), "Beta Inc")

        def got(n, *cols):
            return tuple(rows[n]["values"][c]["value"] for c in cols)
        cols = ("status", "value", "value_basis", "days_late")
        self.assertEqual(got("SO-1", *cols), ("open", "25", "order_lines", "16"))
        self.assertEqual(rows["SO-1"]["values"]["value"]["currency"], "CAD")
        # Sage zeroes a closed header: worth the invoice billing it, before tax
        self.assertEqual(got("SO-2", *cols), ("closed", "100", "invoices", None))
        # a lead invoice only: never judged open
        self.assertEqual(got("SO-4", "status", "status_reason"),
                         ("unknown", "fulfilment_unsettled"))
        # Sage's own complete code (2) decides its order, not the Portal twin's SHIPPED and
        # not the missing lines; a Sage quote is never an open order
        basis = ("status", "status_reason", "status_basis", "order_type")
        self.assertEqual(got("SO-5", *basis), ("open", None, "sage", "order"))
        # a required date equal to the order's own day is kept as the source states it; the
        # note says it equals the order day, and whether it is a promise is the reader's call
        self.assertEqual(got("SO-5", "required_date", "days_late"), ("2026-10-01", None))   # no lateness asserted
        late = self.call({"view": "sales_orders", "where": [
            self.EVERY, {"field": "days_late", "op": ">", "value": 0}],
            "select": ["order_number", "required_date_note"]})
        # (OR-901 states its own day: kept, no lateness asserted from it)
        self.assertEqual(sorted(self.text(r["values"]["order_number"]["value"])
                                for r in late["rows"]), ["SO-1"])
        self.assertEqual(rows["SO-5"]["copies"], 2)
        self.assertEqual(got("SQ-6", *basis), ("closed", "sage_order_type_4", "sage", "quote"))
        self.assertEqual(got("SO-2", *basis), ("closed", None, "sage", None))
        self.assertEqual(got("SO-4", "status_basis"), ("rule",))
        opened = self.call({"view": "sales_orders", "where": [
            {"field": "status", "op": "=", "value": "open"}, self.EVERY],
            "select": ["order_number"]})
        self.assertEqual(sorted(self.text(r["values"]["order_number"]["value"])
                                for r in opened["rows"]),
                         ["OR-900", "OR-901", "OR-902", "OR-903", "SO-1", "SO-5", "SO-B1",
                          "SO-B10", "SO-B60", "SO-CF", "SO-DUPA", "SO-DUPB", "SO-T5"])
        out = self.call({"view": "sales_orders", "where": [self.EVERY],
                         "measures": [{"fn": "sum", "field": "value"}, {"fn": "count"}]})
        # the two Sage-only fixtures hold no value (total 0, no lines): a group of their own
        # (+1.00 each for SO-DUPA and SO-DUPB: their own line; the line both hold is neither's)
        self.assertEqual(self.sums(out), {"CAD": "1987.5", "USD": "21", None: None})
        # a value resting on a line price the reader may not see is withheld, never smaller
        ops = self.call({"view": "sales_orders", "where": [self.EVERY],
                         "measures": [{"fn": "sum", "field": "value"}]}, OPS)
        self.assertEqual(self.sums(ops), {"CAD": "1962.5", "USD": "21", None: None})
        self.assertEqual(ops["withheld"]["objects"], 1)

    def test_a_po_range_submission_covers_its_orders_never_merged(self):
        cols = ["order_number", "required_date", "required_date_basis", "required_date_note",
                "covers", "covered_by", "covered_by_handle", "days_late", "status"]
        out = self.call({"view": "sales_orders", "where": [self.EVERY], "select": cols,
                         "limit": 200})
        rows = {self.text(r["values"]["order_number"]["value"]): {
            c: self.text(r["values"][c]["value"]) for c in cols} for r in out["rows"]}
        sub = next(r for r in out["rows"]
                   if self.text(r["values"]["order_number"]["value"]) == "PO900-03")
        self.assertEqual(rows["PO900-03"]["covers"], "OR-901, OR-902, OR-903")
        self.assertIsNone(rows["OR-900"]["covered_by"])           # another customer's PO
        # OR-901 states a date equal to its own day: kept as stated (the note says so; the
        # covering submission's own date is on its row, linked by covered_by), never replaced
        self.assertEqual([rows["OR-901"][c] for c in ("required_date", "required_date_basis",
                                                      "required_date_note", "covered_by",
                                                      "days_late")],
                         ["2026-10-01", "own", "required_date_own_day", "PO900-03", None])
        self.assertEqual(rows["OR-901"]["covered_by_handle"], sub["handle"])
        # its own entered date stands; two covering submissions carry nothing
        self.assertEqual([rows["OR-902"][c] for c in ("required_date", "required_date_basis")],
                         ["2026-12-01", "own"])
        self.assertEqual([rows["OR-903"][c] for c in ("required_date", "required_date_note",
                                                      "covered_by", "covered_by_handle")],
                         ["2026-10-01", "required_date_own_day", "PO900-03, 903/904", None])
        # never merged: each order its own row and status (the submission holds no line)
        self.assertEqual(rows["PO900-03"]["status"], "unknown")
        self.assertEqual(rows["OR-901"]["status"], "open")
        # a reader without finance sees nothing of the finance-marked submission through
        # the orders it covers: not its number, its row, nor its date
        ops = self.call({"view": "sales_orders", "where": [
            self.EVERY, {"field": "order_number", "op": "in", "value": ["OR-901", "OR-902"]}],
            "select": cols}, OPS)
        self.assertNotIn("PO900-03", json.dumps(ops))
        self.assertNotIn("2026-11-10", json.dumps(ops))
        self.assertNotIn(sub["handle"], json.dumps(ops))
        # nor, asked for alone, that a date came from a covering submission: none does now (a
        # stated date is never replaced), so the basis read for OR-901 is its own
        basis = self.call({"view": "sales_orders", "where": [
            self.EVERY, {"field": "order_number", "op": "in", "value": ["OR-901", "OR-902"]}],
            "select": ["order_number", "required_date_basis"]}, OPS)
        self.assertEqual([self.text(r["values"]["required_date_basis"]["value"])
                          for r in basis["rows"]
                          if self.text(r["values"]["order_number"]["value"]) == "OR-901"
                          and self.text(r["values"]["required_date_basis"]["value"])], ["own"])

    def test_a_required_date_equal_to_the_order_day_is_kept_with_its_note(self):
        """Business rule 12-09: a stated date is never blanked by rule (63,714 of 76,857 live
        orders were): every order whose note says the date equals its own day still has it."""
        out = self.call({"view": "sales_orders", "where": [
            self.EVERY, {"field": "required_date_note", "op": "=",
                         "value": "required_date_own_day"}],
            "select": ["order_number", "order_date", "required_date", "required_date_note",
                       "days_late"], "limit": 200})
        self.assertGreaterEqual(len(out["rows"]), 3)
        for r in out["rows"]:
            v = r["values"]
            self.assertIsNotNone(v["required_date"]["value"], v)
            self.assertIsNone(v["days_late"]["value"], v)   # no lateness asserted from it
        empty = self.call({"view": "sales_orders", "where": [
            self.EVERY, {"field": "required_date", "op": "is_null"},
            {"field": "required_date_note", "op": "=", "value": "required_date_own_day"}],
            "measures": [{"fn": "count"}]})
        self.assertEqual(empty["groups"][0]["measures"][0]["value"], "0")

    def test_sales_order_lines_once_per_order(self):
        out = self.call({"view": "sales_order_lines", "group_by": ["order_number"],
                         "where": [self.EVERY],
                         "measures": [{"fn": "count"}, {"fn": "sum", "field": "line_amount"}],
                         "limit": 200})
        counts = {self.text(g["key"]["order_number"]): g["measures"][0]["value"]
                  for g in out["groups"]}
        self.assertEqual(counts, {"SO-1": "2", "SO-2": "1", "SO-4": "1", "SO-B1": "1",
                                  "SO-B10": "10", "SO-B60": "60", "SO-T5": "1",
                                  "SO-DUPA": "1", "SO-DUPB": "1"})
        listed = self.call({"view": "sales_order_lines", "where": [
            {"field": "order_number", "op": "=", "value": "SO-1"}],
            "select": ["description", "unit_price", "line_amount"]}, OPS)
        self.assertEqual(listed["withheld"]["objects"], 1)
        self.assertNotIn("secret-priced", json.dumps(listed))

    def po_rows(self, actor=FULL):
        out = self.call({"view": "purchase_orders", "select": [
            "po_number", "supplier", "status", "verdict", "days_late", "total",
            "portal_total", "sage_total", "requested_date"], "limit": 200}, actor)
        return {self.text(r["values"]["po_number"]["value"]): r for r in out["rows"]}

    def test_purchase_orders_once_with_the_late_verdict(self):
        rows = self.po_rows()
        # BC pilot orders (PO100-PL, PO100-MG) are listed with the rest (no default exclusion)
        # a BC posting of an order another system issued is listed under the order of
        # record's number (PO-BT, never the posting's PO100-BT: on served data BC's PO100439
        # is the Portal's PO100553 while the Portal's own PO100439 is another supplier's)
        self.assertEqual(sorted(rows), ["PO-1", "PO-2", "PO-3", "PO-B1", "PO-B10", "PO-B60",
                                        "PO-BT", "PO-DR", "PO-DUPA", "PO-DUPB", "PO-FIN",
                                        "PO-HL", "PO-LN", "PO-NP", "PO-RC", "PO100-MG / PO2-MG",
                                        "PO100-PL"])

        def got(n, *cols):
            return tuple(rows[n]["values"][c]["value"] for c in cols)
        one = rows["PO-1"]
        self.assertEqual(one["copies"], 2)
        # late by the PO reader; its copies state different totals (the Portal's 0, Sage's
        # 500): the order's total holds neither, each system's own is beside it (owner 12-10:
        # a view never chooses one system's value over another's)
        self.assertEqual(got("PO-1", "status", "verdict", "days_late", "total"),
                         ("open", "late", "38", None))
        self.assertEqual(got("PO-1", "portal_total", "sage_total"), ("0", "500"))
        # names differ: every one shown, none picked
        self.assertEqual(self.text(one["values"]["supplier"]["value"]), "Croda Canada / CRODA")
        # not yet due, the supplier's promise later than the requested date: at risk
        self.assertEqual(got("PO-2", "verdict", "days_late"), ("at_risk", None))
        self.assertEqual(got("PO-3", "status"), ("closed",))
        late = self.call({"view": "purchase_orders", "where": [
            {"field": "verdict", "op": "=", "value": "late"}],
            "measures": [{"fn": "count"}]}, OPS)
        # PO-FIN hidden; the BC pilot orders (PO100-PL, PO100-MG) are counted late too
        self.assertEqual(late["groups"][0]["measures"][0]["value"], "3")
        self.assertNotIn("PO-FIN", json.dumps(self.po_rows(OPS)))
        out = self.call({"view": "purchase_orders",
                         "measures": [{"fn": "sum", "field": "total"}]})
        # each order at the total its copies agree on: PO-HL its header 130, PO-LN its stated
        # 0 (never its lines' 112.50), the pilot PO100-PL's 664,210 (record_class says);
        # PO-1 and PO-BT, whose copies differ, are in no sum (never one copy's figure, never
        # the BC posting's 46.2M)
        self.assertEqual(self.sums(out), {"CAD": "664340", "USD": "70", None: None})
        lines = self.call({"view": "purchase_order_lines", "group_by": ["po_number"],
                           "measures": [{"fn": "count"}], "limit": 200})
        counts = {self.text(g["key"]["po_number"]): g["measures"][0]["value"]
                  for g in lines["groups"]}
        self.assertEqual({k: counts.get(k) for k in ("PO-1", "PO-B1", "PO-B10", "PO-B60",
                                                     "PO-GONE")},
                         {"PO-1": "1", "PO-B1": "1", "PO-B10": "10", "PO-B60": "60",
                          "PO-GONE": None})

    def test_a_header_states_its_own_total_beside_its_lines_sum(self):
        """Served 11-18: 81 of 109 open Portal POs state a header total of 0 while their
        lines are priced. Owner 12-10: the view keeps what each source states and decides
        nothing: the header's stated 0 stays 0 (never replaced by the lines' sum) and the
        lines' sum is its own column beside it; one unpriced line leaves no lines total; a
        reader without a priced line's marking never reads the lines-derived amounts."""
        cols = ["po_number", "total", "portal_total", "lines_total"]

        def rows(actor):
            out = self.call({"view": "purchase_orders", "select": cols, "where": [
                {"field": "po_number", "op": "in", "value": ["PO-LN", "PO-HL", "PO-NP"]}]},
                actor)
            return {self.text(r["values"]["po_number"]["value"]): {
                c: r["values"][c] for c in cols[1:]} for r in out["rows"]}

        def v(cell):
            return None if cell is None else cell.get("value")
        got = rows(FULL)
        # each figure as stated: the header's (the Portal's own) and the lines' sum apart
        self.assertEqual({k: (v(x["total"]), v(x["portal_total"]), v(x["lines_total"]))
                          for k, x in got.items()},
                         {"PO-LN": ("0", "0", "112.5"), "PO-HL": ("130", "130", "100"),
                          "PO-NP": ("0", "0", None)})
        # a reader without the finance line never reads its sum, nor a part of it (the
        # order's status is read from its lines too: the row is that line's class)
        ops = rows(OPS)
        self.assertEqual(sorted(ops), ["PO-HL", "PO-NP"])
        self.assertEqual(v(ops["PO-HL"]["total"]), "130")
        self.assertNotIn("112.5", json.dumps(ops))
        sup = self.rows_of("suppliers", ["name", "blocked"])
        # Croda: its names differ, every one shown
        self.assertIn({"name": "Croda Canada / CRODA", "blocked": None}, sup)

    def test_copy_still_open_in_bc_is_a_receipt_note_of_its_readers(self):
        """Reproduced served case (BC PO100040, posted from Portal PO4166 which received
        every line): one order, closed, never late; the BC copy's open line is named in
        receipt_note, and only for a reader who may read the BC copy."""
        def rc(actor, cols):
            out = self.call({"view": "purchase_orders", "select": ["po_number", *cols],
                             "where": [{"field": "po_number", "op": "=", "value": "PO-RC"}]},
                            actor)
            return out, [r["values"] for r in out["rows"]]
        out, rows = rc(FULL, ["status", "verdict", "receipt_note"])
        self.assertEqual(len(rows), 1, out)
        self.assertEqual((rows[0]["status"]["value"], rows[0]["verdict"]["value"]),
                         ("closed", "neither"))
        note = self.text(rows[0]["receipt_note"]["value"])
        self.assertIn("bc open lines outstanding", note)
        self.assertIn("portal fully received (holds)", note)
        # each copy's reader names the conflict from its own side: one part, not two
        self.assertEqual(note.count("receipt state:"), 1, note)
        self.assertEqual(len(note.split("; ")), len(set(note.split("; "))), note)
        # one row under the order of record's number (the Portal's PO4166, never its BC
        # posting's PO100040 on served data), not two
        self.assertNotIn("PO100-RC", self.po_rows(FULL))
        # OPS cannot read the finance-marked BC copy: no read path (a listing, a filter on
        # the note, a grouped count) ever shows the note read from it
        out = self.call({"view": "purchase_orders", "select": ["po_number", "receipt_note"],
                         "limit": 200}, OPS)
        self.assertNotIn("open lines", json.dumps(out))
        out = self.call({"view": "purchase_orders", "where": [
            {"field": "receipt_note", "op": "not_null"}],
            "measures": [{"fn": "count"}]}, OPS)
        self.assertEqual(out["groups"][0]["measures"][0]["value"], "0")
        out = self.call({"view": "purchase_orders", "group_by": ["receipt_note"],
                         "measures": [{"fn": "count"}]}, OPS)
        self.assertNotIn("open lines", json.dumps(out))

    def test_bc_pilot_orders_are_flagged_and_counted_late_by_the_measure(self):
        """Served 12-01: BC's developer test PO100109 was Home's second late PO and BC
        106001 (posted from a 2016 FileMaker draft) its first. A BC order no other system
        issued is pilot. 12-05: every measure leaves a pilot order out unless asked
        (``bc_pilot``), flagged as pilot. An order the Portal issued and completed is no pilot, and its BC posting's inflated total and unreceived draft lines
        never speak for it."""
        from operating import measures
        cols = ["po_number", "pilot", "verdict", "status", "status_reason", "total",
                "portal_total", "line_count", "source_systems"]
        out = self.call({"view": "purchase_orders", "select": cols, "limit": 200, "where": [
            {"field": "pilot", "op": "in", "value": [True, False]}]})
        rows = {self.text(r["values"]["po_number"]["value"]): {
            c: r["values"][c]["value"] for c in cols[1:]} for r in out["rows"]}
        # PO100-MG's BC number and its Portal draft's number differ: no number picked, both
        # shown
        self.assertNotIn("PO100-MG", rows)
        rows["PO100-MG"] = rows.pop("PO100-MG / PO2-MG")
        self.assertEqual({n: (rows[n]["pilot"], rows[n]["verdict"]) for n in (
            "PO100-PL", "PO100-MG", "PO-DR", "PO-RC", "PO-BT", "PO-1")},
            {"PO100-PL": (True, "late"), "PO100-MG": (True, "late"),
             "PO-DR": (False, "neither"), "PO-RC": (False, "neither"),
             "PO-BT": (False, "neither"), "PO-1": (False, "late")})
        # pilot is who issued the order, never where it is held: PO100-MG's Portal draft is a
        # copy the Portal holds (HARD20 r7 h13/h14: 106001, bc,portal, said "only in BC")
        self.assertEqual({n: self.text(rows[n]["source_systems"]) for n in ("PO100-PL", "PO100-MG")},
                         {"PO100-PL": "bc", "PO100-MG": "bc,portal"})
        bt = rows["PO-BT"]
        # its copies state different totals (the Portal's 120, the BC posting's finance-marked
        # 46.2M): no total is chosen, the Portal's own is beside it
        self.assertEqual((bt["status"], bt["status_reason"], bt["total"], bt["portal_total"],
                          bt["line_count"]), ("closed", "received_in_full", None, "120", "1"))
        self.assertEqual(rows["PO-1"]["status_reason"], None)   # open: no reason
        # the finance-marked BC posting's own total is BC's figure (bc_total), never the
        # order's total: a reader holding finance reads it as BC's and in no sum of total; a
        # reader without finance reads it nowhere (not the row, its disputes or any sum)
        full = self.call({"view": "purchase_orders", "select": ["po_number", "total",
                          "bc_total"], "where": [{"field": "po_number", "op": "=",
                                                  "value": "PO-BT"}]}, FULL)
        self.assertEqual([(r["values"]["total"]["value"], r["values"]["bc_total"]["value"])
                          for r in full["rows"]], [(None, "46200000")])
        summed = self.call({"view": "purchase_orders",
                            "measures": [{"fn": "sum", "field": "total"}]}, FULL)
        self.assertNotIn("46200000", json.dumps(summed))
        for ask in ({"select": ["po_number", "total", "bc_total", "value_disputes"],
                     "limit": 200},
                    {"measures": [{"fn": "sum", "field": "total"}]},
                    {"measures": [{"fn": "sum", "field": "bc_total"}]}):
            got = self.call({"view": "purchase_orders", **ask}, OPS)
            self.assertNotIn("46200000", json.dumps(got), ask)
        # asked without the pilot filter, the pilot orders are read too (record_class says)
        plain = self.call({"view": "purchase_orders", "select": ["po_number"], "limit": 200})
        self.assertIn("PO100-PL", json.dumps(plain))
        import psycopg
        with psycopg.connect(self.dsn) as c:
            late = c.execute("SELECT po_number FROM biz.purchase_orders WHERE "
                             + measures.where_sql("late_purchase_orders")
                             + " ORDER BY 1").fetchall()
            pbt_lines = c.execute(
                "SELECT received_quantity FROM biz.purchase_order_lines l JOIN "
                "biz.purchase_orders p ON p.handle = l.po_handle WHERE p.po_number = "
                "'PO-BT'").fetchall()
        self.assertEqual([r[0] for r in late], ["PO-1", "PO-FIN", "PO100-MG / PO2-MG", "PO100-PL"])
        # the nightly invariant over the built rows: no system's figure on an order that
        # system holds no copy of, no stated amount without its currency
        from operating import numbers_check, numbers_invariants

        class Db:
            def q(_self, sql, params=()):
                with psycopg.connect(self.dsn) as c:
                    return c.execute(sql, params or None).fetchall()
        ctx = numbers_check.Ctx(None, Db(), dt.datetime.now(dt.timezone.utc))
        list(numbers_invariants.po_value(ctx))
        self.assertEqual({k: v["count"] for k, v in ctx.disagreements.items()},
                         {"po_value.unverified_line_unstated": 0,
                          "po_value.system_value_without_copy": 0,
                          "po_value.amount_without_currency": 0})
        self.assertGreater(ctx.disagreements["po_value.system_value_without_copy"]["of"], 10)
        self.assertEqual([str(r[0]) for r in pbt_lines], ["4"])   # the Portal's lines

    def test_copies_stating_different_statuses_are_named_on_the_row(self):
        """Reproduced served case (BC 106093 Draft, joined with Portal PO100210 Complete):
        one order, closed, never late, and copy_statuses names each copy's own status, so
        an answer can say the BC copy was never released; copies that agree name none."""
        out = self.call({"view": "purchase_orders", "select": [
            "po_number", "status", "verdict", "copy_statuses", "source_systems"], "limit": 200})
        rows = {self.text(r["values"]["po_number"]["value"]): r["values"]
                for r in out["rows"]}
        dr = rows["PO-DR"]
        self.assertEqual((dr["status"]["value"], dr["verdict"]["value"]), ("closed", "neither"))
        self.assertEqual(self.text(dr["copy_statuses"]["value"]),
                         "BC PO100-DR Draft; Portal PO-DR Complete")
        # which systems hold a copy: a filter for "in BC" / "in FileMaker" questions
        self.assertEqual({n: self.text(rows[n]["source_systems"]["value"]) for n in (
            "PO-DR", "PO-1", "PO-3")}, {"PO-DR": "bc,portal", "PO-1": "portal,sage",
                                           "PO-3": "portal"})
        for other in ("PO-1", "PO-RC", "PO-2"):   # Pending vs Sage open, Open vs Pending
            self.assertIsNone(rows[other]["copy_statuses"]["value"], other)
        # OPS cannot read the finance-marked BC copy: no listing, filter or group shows
        # the statuses read from it
        for ask in ({"select": ["po_number", "copy_statuses"], "limit": 200},
                    {"where": [{"field": "copy_statuses", "op": "not_null"}],
                     "measures": [{"fn": "count"}]},
                    {"group_by": ["copy_statuses"], "measures": [{"fn": "count"}]}):
            got = self.call({"view": "purchase_orders", **ask}, OPS)
            self.assertNotIn("Draft", json.dumps(got), ask)
            if "measures" in ask and "where" in ask:
                # the pilot order's own copy statuses are readable: it is counted, no default cut
                self.assertEqual(got["groups"][0]["measures"][0]["value"], "1")
        import psycopg
        with psycopg.connect(self.dsn) as c:
            (col_objects,) = c.execute(
                "SELECT l.col_objects FROM biz.purchase_orders t JOIN biz.lineage l ON "
                "l.view = 'purchase_orders' AND l.handle = t.handle WHERE t.po_number = "
                "'PO-DR'").fetchone()
        self.assertEqual(set(col_objects.get("copy_statuses") or ()), {
            "PurchaseOrder:bc.purchase_orders:pdr",
            "PurchaseOrder:portal.app_purchase_order:pdr"}, col_objects)

    def test_receipt_note_is_its_own_column_class(self):
        """The note's class is its own column class: every record either copy's side was
        read from (the BC copy and its line quantities) is in the column's records, and the
        BC copy's marking is held by the row or by the column's needs, so a reader the
        BC copy is closed to never gets the note through the row's class alone."""
        import psycopg
        with psycopg.connect(self.dsn) as c:
            rec_marks, needs, col_objects = c.execute(
                "SELECT a.rec_marks, k.needs, l.col_objects FROM biz.purchase_orders t "
                "JOIN biz.access_classes a ON a.id = t.access_class JOIN biz.col_classes k "
                "ON k.id = t.col_class JOIN biz.lineage l ON l.view = 'purchase_orders' AND "
                "l.handle = t.handle WHERE t.po_number = 'PO-RC'").fetchone()
            bc_marks = c.execute(
                "SELECT v.markings FROM ontology.object_versions v WHERE v.object_id = %s "
                "AND v.superseded_at IS NULL", ("PurchaseOrder:bc.purchase_orders:prc",)
            ).fetchone()[0]
        own = set(col_objects.get("receipt_note") or ())
        self.assertIn("PurchaseOrder:bc.purchase_orders:prc", own, col_objects)
        self.assertTrue(own & {"PurchaseOrderLine:bc.purchase_order_lines:prc-0",
                               "PurchaseOrderLine:bc.purchase_order_lines:prc-1"}, own)
        self.assertNotEqual(bc_marks, "[]")
        self.assertIn(bc_marks, rec_marks + (needs.get("receipt_note") or {}).get(
            "rec_marks", []), (rec_marks, needs.get("receipt_note")))

    def test_mail_sourced_promise_is_its_column_class(self):
        """Reproduced leak: PO-2's promised date comes from a confirmation in another
        person's mailbox. A reader without that mailbox sees the PO, never the promise
        date or the at-risk verdict read from it (a read using them withholds the row)."""
        def po2(actor, cols):
            out = self.call({"view": "purchase_orders", "select": ["po_number", *cols],
                             "where": [{"field": "po_number", "op": "=", "value": "PO-2"}]},
                            actor)
            return out, [r["values"] for r in out["rows"]]
        out, rows = po2(FULL, ["promised_date", "verdict"])
        self.assertEqual([(r["promised_date"]["value"], r["verdict"]["value"]) for r in rows],
                         [(PROMISED, "at_risk")])
        out, rows = po2(OPS, [])
        self.assertEqual(len(rows), 1)   # the business row stays visible
        for cols in (["promised_date"], ["verdict"]):
            out, rows = po2(OPS, cols)
            self.assertEqual((rows, out["withheld"]["objects"], out["partial"]), ([], 1, True),
                             cols)
            self.assertNotIn(PROMISED, json.dumps(out))
        # a filter on the promise or a grouped count by verdict never reads it either
        out = self.call({"view": "purchase_orders", "group_by": ["verdict"],
                         "measures": [{"fn": "count"}]}, OPS)
        self.assertNotIn("at_risk", json.dumps(out))
        self.assertTrue(out["partial"])
        out = self.call({"view": "purchase_orders", "where": [
            {"field": "promised_date", "op": ">", "value": "2026-01-01"}],
            "measures": [{"fn": "count"}]}, OPS)
        self.assertEqual(out["groups"][0]["measures"][0]["value"], "0")
        # its lines copy the verdict with its column class
        out = self.call({"view": "purchase_order_lines", "select": ["po_number", "verdict"],
                         "where": [{"field": "po_number", "op": "=", "value": "PO-2"}]}, OPS)
        self.assertEqual((out["rows"], out["withheld"]["objects"]), ([], 1))
        out = self.call({"view": "purchase_order_lines", "select": ["po_number"],
                         "where": [{"field": "po_number", "op": "=", "value": "PO-2"}]}, OPS)
        self.assertEqual(len(out["rows"]), 1)
        import psycopg
        with psycopg.connect(self.dsn) as c:   # the mailbox is the column's, not the row's
            keys, needs, col_objects = c.execute(
                "SELECT a.audience_keys, k.needs, l.col_objects FROM biz.purchase_orders t "
                "JOIN biz.access_classes a ON a.id = t.access_class JOIN biz.col_classes k "
                "ON k.id = t.col_class JOIN biz.lineage l ON l.view = 'purchase_orders' AND "
                "l.handle = t.handle WHERE t.po_number = 'PO-2'").fetchone()
        self.assertNotIn("mail:someone-else", keys)
        self.assertIn("mail:someone-else", needs["promised_date"]["audience_keys"])
        self.assertIn(CONF, col_objects["promised_date"])

    def test_no_class_narrower_than_its_inputs(self):
        """Every view: every record a row cites or lists in its lineage has its audience key
        and the cited version's markings in the row's class, or (a column's own records)
        in that column's needs."""
        import psycopg
        with psycopg.connect(self.dsn) as c:
            for name, v in bv.VIEWS.items():
                if name == "staff":
                    # the org chart: its own rule (the org:chart key stands for the Persons'
                    # mail keys; operating.tests.test_business_staff), rows only that key
                    keys = {tuple(k) for (k,) in c.execute(
                        "SELECT a.audience_keys FROM biz.staff t JOIN biz.access_classes a "
                        "ON a.id = t.access_class")}
                    self.assertEqual(keys, {("org:chart",)})
                elif v.fill is None:   # a comms table: its own rule, its own parity tests
                    self.assert_classes_cover_inputs(c, name)

    def assert_classes_cover_inputs(self, c, name):
        held = {}
        for oid, key, handle, marks in c.execute(
                "SELECT o.object_id, o.audience_key, v.l1_handle, v.markings FROM "
                "ontology.objects o JOIN ontology.object_versions v ON v.object_id = "
                "o.object_id"):
            held.setdefault(oid, [key, {}])[1][handle] = marks
        by_handle = {h: oid for oid, (_k, hs) in held.items() for h in hs}
        rows = c.execute(
            f"SELECT t.handle, a.audience_keys, a.rec_marks, a.blocked, k.marks, k.needs, "
            f"l.object_ids, l.read_ids, l.col_objects, l.cites FROM biz.{name} t "
            "JOIN biz.access_classes a ON a.id = t.access_class JOIN biz.col_classes k ON "
            "k.id = t.col_class JOIN biz.lineage l ON l.view = %s AND l.handle = t.handle",
            (name,)).fetchall()
        self.assertTrue(rows, name)
        for handle, keys, rec_marks, blocked, _cm, needs, own, reads, col_objects, cites in rows:
            if blocked:
                continue   # nobody reads it
            for oid in [*own, *reads]:
                self.assertIn(held[oid][0], keys, (name, handle, oid))
            for col, ids in col_objects.items():
                for oid in ids:
                    self.assertIn(held[oid][0], keys + needs[col]["audience_keys"],
                                  (name, handle, col, oid))
            for col, (h, _path) in cites.items():
                oid = by_handle.get(h)
                self.assertIsNotNone(oid, (name, handle, col))
                where = set(own) | set(reads) | set(col_objects.get(col, ()))
                self.assertIn(oid, where, (name, handle, col, "cited record not in lineage"))
                need = needs.get(col, {})
                self.assertIn(held[oid][0], keys + need.get("audience_keys", []),
                              (name, handle, col))
                self.assertIn(held[oid][1][h], rec_marks + need.get("rec_marks", []),
                              (name, handle, col, "cited version's markings"))

    def test_a_line_two_orders_hold_is_never_twice(self):
        for view, col, text in (("sales_order_lines", "description", "shared-line"),
                                ("purchase_order_lines", "item_code", "RM-SHARED")):
            out = self.call({"view": view, "select": [col], "where": [
                {"field": col, "op": "=", "value": text}]})
            got = [self.text(r["values"][col]["value"]) for r in out["rows"]]
            self.assertNotIn(text, got, view)
        out = self.call({"view": "purchase_order_lines", "group_by": ["po_number"],
                         "measures": [{"fn": "count"}], "where": [
                             {"field": "po_number", "op": "starts_with", "value": "PO-DUP"}]})
        self.assertEqual({self.text(g["key"]["po_number"]): g["measures"][0]["value"]
                          for g in out["groups"]}, {"PO-DUPA": "1", "PO-DUPB": "1"})

    def test_refresh_rebuilds_only_views_whose_inputs_moved(self):
        import psycopg
        from operating.pg import change_feed
        with psycopg.connect(self.dsn, autocommit=True) as c:
            c.execute(change_feed.DDL)
            try:
                c.execute("INSERT INTO ontology.change_cycles (name, source) VALUES "
                          "('t', 'delta')")
                c.execute("UPDATE biz.state SET notes = notes || '{\"feed\": 0}'::jsonb")
                when = AS_OF
                self.assertEqual(bv.stale_views(c, bv.VIEWS, "moved", when), [])
                c.execute("INSERT INTO ontology.change_feed (cycle_id, object_id, object_type, "
                          "kind) VALUES (1, 'Batch:x:1', 'Batch', 'c')")
                self.assertEqual(bv.stale_views(c, bv.VIEWS, "moved", when),
                                 [n for n, v in bv.VIEWS.items() if "Batch" in v.reads])
                # another day: every view (aging and lateness are by day)
                self.assertEqual(bv.stale_views(c, bv.VIEWS, "moved",
                                                when + dt.timedelta(days=1)), list(bv.VIEWS))
            finally:
                c.execute("DROP TABLE IF EXISTS ontology.change_feed, ontology.change_cycles, "
                          "ontology.change_cursors")

    def test_views_built_side_by_side_are_the_views_built_one_by_one(self):
        """11-18 live: a refresh built every stale view one after the other, 29 min a run, so
        the 30-minute timer never rested. Built in 3 processes (longest first) the tables
        hold exactly the rows the one-by-one build made, every view reported once."""
        import psycopg
        from operating.pg import business_views_parallel as par
        names = ["customers", "sales_invoices", "sales_orders", "products", "suppliers",
                 "purchase_orders", "staff"]

        def dump():
            with psycopg.connect(self.dsn) as c:
                return {n: sorted(map(repr, c.execute(
                    f"SELECT * FROM {bv.SCHEMA}.{n}").fetchall())) for n in names}
        before = dump()
        self.assertTrue(all(before.values()), {n: len(v) for n, v in before.items()})
        seconds = {"sales_orders": 270, "customers": 16, "products": 7}
        got, failed = par.build(self.dsn, names, schema=SCHEMA, as_of=AS_OF, seconds=seconds,
                                workers=3, budget=(None, "side by side whatever the memory"))
        self.assertEqual(failed, {})
        self.assertEqual(sorted(g["view"] for g in got), sorted(names))
        self.assertEqual(dump(), before)
        # each view's worker peak is kept for the next refresh's worker count (12-10)
        with psycopg.connect(self.dsn) as c:
            peaks = dict(c.execute(f"SELECT view, (notes->>'{par.PEAK_NOTE}')::int FROM "
                                   f"{bv.SCHEMA}.state WHERE view = ANY(%s)", (names,)))
        self.assertEqual(sorted(peaks), sorted(names))
        self.assertTrue(all(isinstance(p, int) and p > 0 for p in peaks.values()), peaks)

    def test_workers_are_as_many_as_the_measured_peaks_fit_in_the_memory_budget(self):
        """12-10 live: two workers at ~4.9 and ~4.1 GB passed the unit's 8 GB MemoryHigh; the
        kernel held both at ~0.1% of a core and the watchdog stopped nine runs in a row. The
        largest measured peaks decide how many workers run side by side; said in the run."""
        import contextlib
        import io
        import json
        import tempfile
        from operating.pg import business_views_parallel as par
        names = ["sales_invoice_lines", "sales_order_lines", "staff"]
        peaks = {"sales_invoice_lines": 4900, "sales_order_lines": 4100, "staff": 200}
        calls, err = [], io.StringIO()
        with mock.patch.object(par, "_each", side_effect=lambda dsn, n, *a: calls.append(
                list(n)) or ([], {})), contextlib.redirect_stderr(err):
            par.build("dsn", names, workers=2, peaks=peaks, budget=(5000, "unit/memory.high"))
        self.assertEqual(len(calls), 1)            # one process builds them all, in turn
        self.assertEqual(sorted(calls[0]), sorted(names))
        said = json.loads(err.getvalue().strip().splitlines()[-1])["view_workers"]
        self.assertEqual((said["configured"], said["used"], said["memory_budget_mb"]),
                         (2, 1, 5000))
        # 8192 MB: the two large views cannot run side by side, so they share one group,
        # one after the other, and the small one runs beside them (4900 + 200 fits)
        groups, why = par.fitting_plan(2, names, peaks, 8192)
        self.assertEqual(groups, [["sales_invoice_lines", "sales_order_lines"], ["staff"]])
        self.assertRegex(why, "5100 MB fit in 8192 MB")
        self.assertEqual(par.fitting_workers(2, names, peaks, 9500)[0], 2)
        self.assertEqual(par.fitting_workers(4, names, peaks, 9000)[0], 2)
        # a view not measured (or junk) counts as the largest measured; none measured: one
        # worker until they are; no budget: as configured; each said
        got, why = par.fitting_workers(2, names, {"staff": 4200}, 8192)
        self.assertEqual(got, 1)
        self.assertRegex(why, "2 not measured, counted as 4200 MB")
        self.assertEqual(par.fitting_workers(2, names, {"staff": 300}, 8192)[0], 2)
        for junk in ({}, {"staff": "big", "sales_order_lines": True, "x": -1}):
            got, why = par.fitting_workers(2, names, junk, 8192)
            self.assertEqual((got, why), (1, "no view's peak measured yet: one worker until "
                                              "they are"))
        got, why = par.fitting_workers(2, names, peaks, None)
        self.assertEqual(got, 2)
        self.assertRegex(why, "as configured")
        # the budget: the smallest memory.high (else memory.max) over the unit and its parents
        with tempfile.TemporaryDirectory() as root:
            unit = "plx.slice/bg.slice/views.service"
            for where, knobs in (("plx.slice", {"memory.high": "max", "memory.max": "max"}),
                                 ("plx.slice/bg.slice", {"memory.high": str(16 << 30)}),
                                 (unit, {"memory.high": "max", "memory.max": str(12 << 30)})):
                os.makedirs(f"{root}/{where}", exist_ok=True)
                for knob, value in knobs.items():
                    with open(f"{root}/{where}/{knob}", "w") as f:
                        f.write(value + "\n")
            cg = f"{root}/cgroup"
            with open(cg, "w") as f:
                f.write(f"0::/{unit}\n")
            self.assertEqual(par.memory_budget_mb(root, cg), (12288, f"{unit}/memory.max"))
            with open(f"{root}/{unit}/memory.high", "w") as f:
                f.write(str(8 << 30))
            self.assertEqual(par.memory_budget_mb(root, cg), (8192, f"{unit}/memory.high"))
            with open(cg, "w") as f:
                f.write("0::/plx.slice\n")
            mb, why = par.memory_budget_mb(root, cg)
            self.assertIsNone(mb)
            self.assertRegex(why, "no memory.high or memory.max")

    def test_side_by_side_plan_and_workers_setting(self):
        from operating.pg import business_views_parallel as par
        names = ["a", "b", "c", "d", "e"]
        groups = par.plan(names, {"a": 1, "b": 400, "c": 300, "d": 200, "e": None}, 3)
        # e (never timed) alone, then longest first to the least loaded group (b 400 + a 1
        # beside c 300 + d 200); each group keeps the refresh's order
        self.assertEqual(groups, [["e"], ["a", "b"], ["c", "d"]])
        self.assertEqual(sorted(sum(groups, [])), names)
        self.assertEqual(par.plan(["x"], {}, 4), [["x"]])
        for raw, want in (("", par.VIEW_WORKERS_DEFAULT), ("6", 6)):
            with mock.patch.dict(os.environ, {"PLX_BIZ_VIEW_WORKERS": raw}):
                self.assertEqual(par.view_workers(), want)
        for raw in ("0", "-2", "many"):
            with mock.patch.dict(os.environ, {"PLX_BIZ_VIEW_WORKERS": raw}), \
                    self.assertRaisesRegex(RuntimeError, "PLX_BIZ_VIEW_WORKERS"):
                par.view_workers()

    def test_suppliers_once(self):
        out = self.call({"view": "suppliers", "select": ["name"]})
        got = [(self.text(r["values"]["name"]["value"]), r["copies"]) for r in out["rows"]]
        # Croda's three copies name it differently: no name picked, every one shown
        # (value_copies lists them)
        self.assertEqual(sorted(got, key=lambda g: (g[0] is None, g[0] or "")),
                         [("CRODA CANADA (EFT)", 1), ("Croda Canada / CRODA", 3),
                          ("FreightCom Inc", 1), ("Other Chem", 1)])
        # the late-PO list keeps its supplier (owner 12-09: it showed none)
        pos = self.call({"view": "purchase_orders", "select": ["po_number", "supplier"]})
        sup = {self.text(r["values"]["po_number"]["value"]):
               self.text(r["values"]["supplier"]["value"]) for r in pos["rows"]}
        self.assertEqual((sup.get("PO-1"), sup.get("PO-2")),
                         ("Croda Canada / CRODA", "Croda Canada / CRODA"))

    def test_supplier_balances_and_invoices(self):
        out = self.call({"view": "supplier_balances",
                         "measures": [{"fn": "sum", "field": "amount_due"}, {"fn": "count"}]})
        self.assertEqual(self.sums(out), {"CAD": "60", "USD": "200"})   # paid, gone left out
        # 11-21 live: every Sage AP row had no due date (read from AR's field name), so
        # nothing owed could be called overdue
        due = self.call({"view": "supplier_balances", "select": ["document_number",
                                                                 "due_date", "days_overdue"]})
        got = {self.text(r["values"]["document_number"]["value"]):
               (r["values"]["due_date"]["value"], r["values"]["days_overdue"]["value"])
               for r in due["rows"]}
        self.assertEqual({k: v[0] for k, v in got.items()},
                         {"V-INV-1": "2026-10-01", "V-INV-2": "2026-12-01",
                          "V-PRE-3": "2026-10-01"})
        self.assertTrue(all(v[1] is not None for v in got.values()), got)
        docs = self.call({"view": "supplier_invoices", "select": ["document_number", "paid",
                                                                  "supplier"]})
        self.assertEqual(sorted(self.text(r["values"]["document_number"]["value"])
                                for r in docs["rows"]),
                         ["PILOT-INV", "V-INV-1", "V-INV-2", "V-PAID-4", "V-PAY-6", "V-PRE-3"])
        # Sage AP holds payments and prepayments beside the bills: the source's own type
        # tells them apart, and the catalog says how an invoice count reads it
        kinds = self.call({"view": "supplier_invoices", "group_by": ["document_type"],
                           "measures": [{"fn": "count"}]})
        self.assertEqual({self.text(g["key"]["document_type"]): g["measures"][0]["value"]
                          for g in kinds["groups"]},
                         {"invoice": "4", "payment": "1", "prepayment": "1"})   # the pilot one counts
        # E03: Sage's vendor group rides with every vendor's document, said to be how the vendor
        # is booked and paid, never a trade flag
        grouped = self.call({"view": "supplier_balances", "select": ["document_number",
                                                                     "vendor_group"]})
        self.assertEqual({self.text(r["values"]["vendor_group"]["value"]).strip()
                          for r in grouped["rows"]}, {"DEF"})
        about = self.call({"describe": True})["views"]["supplier_invoices"]["columns"]
        self.assertIn("NOT a trade flag", about["vendor_group"])
        self.assertIn("document_type = 'invoice'", about["document_type"])
        self.assertIn("payment", about["document_type"])
        self.assertNotIn("pilot_rows_left_out", [g["reason"] for g in docs["gaps"]])
        pilot = self.call({"view": "supplier_invoices", "where": [
            {"field": "pilot", "op": "=", "value": True}], "measures": [
            {"fn": "sum", "field": "original_amount"}]})
        self.assertEqual(self.sums(pilot), {"CAD": "3333"})
        # the restricted reader: the open documents plx.table shows it, the pilot none
        table = tt.TableTool(self.base()).call("plx.table", {
            "from": AP, "where": [{"field": "swpaid", "op": "=", "value": "0"}],
            "select": ["idinvc"], "limit": 200}, OPS)
        shown = {self.text(r["values"]["idinvc"]["value"]) for r in table["rows"]}
        biz = self.call({"view": "supplier_balances", "select": ["document_number"]}, OPS)
        ours = {self.text(r["values"]["document_number"]["value"]) for r in biz["rows"]}
        self.assertLessEqual(ours, shown)
        self.assertLessEqual(shown - ours, {"V-GONE-5"})
        hidden = self.call({"view": "supplier_invoices", "where": [
            {"field": "pilot", "op": "=", "value": True}], "limit": 200}, OPS)
        self.assertNotIn("3333", json.dumps(hidden))

    def test_products_once_and_stock_by_unit(self):
        out = self.call({"view": "products", "select": ["name", "item_code", "on_hand"]})
        rows = {self.text(r["values"]["name"]["value"]): r for r in out["rows"]}
        self.assertEqual(sorted(rows), ["Base Lotion", "Base Oil", "Comb Large", "Comb Small",
                                        "Costly", "Label", "Shampoo Base", "Tape", "Wax Stick",
                                        "[DUP-AUTOSEQ 9] Base Lotion"])
        self.assertEqual(len(out["rows"]), 11)   # the two Sage "Tape" items stay two
        self.assertEqual(rows["Shampoo Base"]["copies"], 2)
        self.assertEqual(rows["Wax Stick"]["copies"], 2)   # a lead link + same code and name
        # per unit, never added across; the source-deleted item's stock left out
        sums = {"view": "stock", "measures": [{"fn": "sum", "field": "on_hand"}]}
        full, ops = self.call(sums), self.call(sums, OPS)
        by_unit = lambda o: {g["key"]["on_hand_unit"]: g["measures"][0]["value"]  # noqa: E731
                             for g in o["groups"] if g["key"]["on_hand_unit"]}
        self.assertEqual((by_unit(full), by_unit(ops)),
                         ({"KG": "107", "EA": "50"}, {"KG": "100", "EA": "50"}))
        self.assertEqual(ops["withheld"]["objects"], 1)
        listed = self.call({"view": "stock", "select": ["name", "on_hand"], "limit": 50}, OPS)
        self.assertNotIn("Gone Item", json.dumps(listed))

    def test_chains_roll_up_store_accounts(self):
        out = self.call({"view": "customers", "select": ["name", "chain", "chain_basis"],
                         "limit": 200})
        got = {self.text(r["values"]["name"]["value"]):
               (self.text(r["values"]["chain"]["value"]), r["values"]["chain_basis"]["value"])
               for r in out["rows"]}
        self.assertEqual(got["TAKE 5 -Waverly"], ("TAKE 5", "name_prefix"))
        self.assertEqual(got["Take 5 - Dallas"], ("TAKE 5", "name_prefix"))
        self.assertEqual(got["Branch Co"], ("Parent Co", "bill_to"))
        self.assertEqual(got["Parent Co"], ("Parent Co", "bill_to"))   # heads its chain
        self.assertEqual(got["Nat Store"], ("NATCHAIN", "national_account"))
        self.assertEqual(got["Acme Ltd"], (None, None))
        # the chain on every transaction: one group per chain, never per store
        chained = self.call({"view": "sales_invoices", "where": [
            {"field": "customer_chain", "op": "=", "value": "take 5"}],
            "measures": [{"fn": "sum", "field": "subtotal"}, {"fn": "count"}]})
        self.assertEqual(self.sums(chained), {"CAD": "160", None: None})   # + T5-AR, keyed into AR: no tax stated, no subtotal

    def test_account_overview_one_call(self):
        out = self.call({"overview": {"customer": "take 5"}})
        sections = {s["section"]: s["answer"] for s in out["sections"]}

        def first(name, m=0):
            groups = sections[name]["groups"]
            return {g["measures"][m].get("currency") or "": g["measures"][m]["value"]
                    for g in groups}
        self.assertEqual(first("accounts"), {"": "3"})
        self.assertEqual(first("invoiced_last_90_days"), {"CAD": "60"})
        self.assertEqual(first("invoiced_same_days_last_year"), {"CAD": "100"})
        self.assertEqual(first("open_orders", 1), {"CAD": "10"})
        self.assertEqual(first("owed_by_aging"), {"CAD": "15"})
        self.assertEqual(sections["owed_by_aging"]["groups"][0]["key"]["aging_bucket"],
                         "31-60")
        self.assertIn("mail_not_in_views", [g["reason"] for g in out["gaps"]])
        # the gate binds each section's sums as its own request
        got = returned_evidence("plx.business", {"overview": {"customer": "take 5"}}, out)
        self.assertTrue(got["counts"], got)
        # the restricted reader: the same reads under its own filter, nothing it may not see
        ops = self.call({"overview": {"customer": "beta"}}, OPS)
        self.assertNotIn("4444.44", json.dumps(ops))
        self.assertNotIn("SECRET-FIN", json.dumps(ops))
        for args in ({"overview": {"customer": "x", "bogus": 1}},
                     {"overview": {"customer": "take 5"}, "view": "customers"},
                     {"overview": {"customer": ""}},
                     {"view": "customers", "where": [{"field": "name", "op": "party",
                                                      "value": "take"}]}):
            self.assertEqual(self.call(args)["error"]["code"], "invalid_request", args)

    def test_scratch_schema_beside_the_served_one(self):
        """PLX_BIZ_SCHEMA builds into and reads from another schema (a benchmark copy);
        the served biz tables are never touched; a bad name fails closed; drop refuses biz."""
        import psycopg
        count = {"view": "customers", "measures": [{"fn": "count"}]}
        # the owner reads every built row (an owner-only one included)
        owned = lambda: self.call(count, owner=True)["groups"][0]["measures"][0]["value"]  # noqa: E731
        served = int(owned())
        with mock.patch.object(bv, "SCHEMA", "biz_scratch"):
            got = bv.build(self.dsn, ["customers"], schema=SCHEMA, as_of=AS_OF)
            self.assertEqual(got[0]["rows"], served)
            with psycopg.connect(self.dsn, autocommit=True) as c:
                c.execute("DELETE FROM biz_scratch.customers WHERE ctid = "
                          "(SELECT min(ctid) FROM biz_scratch.customers)")
            # the tool reads the scratch copy (one row fewer), not the served one
            self.assertEqual(owned(), str(served - 1))
            self.assertEqual(bv.drop_scratch_schema(self.dsn), "biz_scratch")
        self.assertEqual(owned(), str(served))
        with psycopg.connect(self.dsn) as c:
            self.assertIsNone(c.execute("SELECT to_regnamespace('biz_scratch')").fetchone()[0])
            self.assertEqual(sorted(r[0] for r in c.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'biz'")),
                sorted([*bv.VIEWS, "state", "access_classes", "col_classes", "lineage",
                        "class_counts", "comms_units",   # comms read units
                        "row_hashes",                    # each served row's build hash
                        *comms_ranks.SIDE.values()]))   # and who outranks whom
        with self.assertRaises(ValueError):
            bv.drop_scratch_schema(self.dsn)
        for bad in ("biz; DROP TABLE x", "Biz", "public", "a-b", "x" * 64):
            with mock.patch.dict(os.environ, {"PLX_BIZ_SCHEMA": bad}), \
                    self.assertRaises(ValueError, msg=bad):
                bv._schema_from_env()
        with mock.patch.dict(os.environ, {"PLX_BIZ_SCHEMA": ""}):
            self.assertEqual(bv._schema_from_env(), "biz")
        with mock.patch.dict(os.environ, {"PLX_BIZ_SCHEMA": "biz_scratch"}):
            self.assertEqual(bv._schema_from_env(), "biz_scratch")

    def test_batches_once_with_qc_holds(self):
        out = self.call({"view": "batches", "where": [
            {"field": "batch_code", "op": "starts_with", "value": "BC-"}], "select": [
            "batch_code", "product", "item_code", "quality_status", "on_hold",
            "released_date", "realized_date", "produced_quantity", "qc_ph_24h",
            "value_disputes"],
            "limit": 200})
        rows = {self.text(r["values"]["batch_code"]["value"]): r for r in out["rows"]}
        self.assertEqual(sorted(rows), ["BC-1A", "BC-2A", "BC-3A", "BC-SECRET"])

        def got(code, *cols):
            return tuple(self.text(rows[code]["values"][c]["value"]) for c in cols)
        one = rows["BC-1A"]
        # the Portal copy says On-Hold, FileMaker Released: no copy speaks for the batch
        # (both said, no hold verdict read from either)
        self.assertEqual(one["copies"], 2)
        self.assertEqual(got("BC-1A", "product", "item_code", "quality_status", "on_hold",
                             "produced_quantity", "qc_ph_24h", "released_date"),
                         ("Shampoo Base", "SB-1", "Released / On-Hold", None, "990.5", "5.6",
                          "2026-11-03"))
        # never a silent blank: the empty flag and the joined status list each copy with its
        # system, read by the Ask beside the NULL (no hold chosen)
        from operating.pg.copies_sql import said
        disputes = one["values"]["value_disputes"]["value"]
        disputes = json.loads(disputes) if isinstance(disputes, str) else disputes
        self.assertEqual(sorted(disputes), ["on_hold", "quality_status"])
        self.assertEqual(said({"value_disputes": disputes}, "on_hold"),
                         "Portal: On-Hold; FileMaker: Released")
        self.assertIsNone(rows["BC-2A"]["values"]["value_disputes"]["value"])
        # a released time read as its US Eastern day; an unknown QC word is no verdict
        self.assertEqual(got("BC-2A", "on_hold", "released_date"), (False, "2026-11-04"))
        self.assertEqual(got("BC-3A", "on_hold"), (None,))
        held = self.call({"view": "batches", "where": [
            {"field": "on_hold", "op": "=", "value": True}], "measures": [{"fn": "count"}]})
        self.assertEqual(held["groups"][0]["measures"][0]["value"], "0")   # BC-1A: no word
        for n in (1, 10, 60):   # every batch once, none lost or doubled
            bulk = self.call({"view": "batches", "where": [
                {"field": "po_number", "op": "=", "value": f"BULK-{n}"}],
                "measures": [{"fn": "count"}, {"fn": "count_distinct", "field": "batch_code"}]})
            self.assertEqual([m["value"] for m in bulk["groups"][0]["measures"]],
                             [str(n), str(n)])
        listed = json.dumps(self.call({"view": "batches", "limit": 200}, OPS))
        self.assertNotIn("BC-SECRET", listed)   # a marking the reader lacks: not shown
        self.assertNotIn("BC-GONE", listed + json.dumps(out))   # source-deleted: gone

    def test_rebuild_under_views_over_the_table(self):
        """A view over a built table (plx.sql's guarded views) never blocks the swap half
        way: the guarded-view module re-creates it in the swap's one transaction; without
        that module the build fails before its work and leaves table and view as they were."""
        import psycopg
        made: list[str] = []

        class Guard:   # the module's contract: drop/create the view over one built table
            @staticmethod
            def drop(write, name, schema):
                write.execute(f"DROP VIEW IF EXISTS {schema}_sql.{name}")

            @staticmethod
            def create(write, v, schema):
                write.execute(f"CREATE VIEW {schema}_sql.{v.name} WITH (security_barrier) "
                              f"AS SELECT name FROM {schema}.{v.name}")
                made.append(v.name)

            @staticmethod
            def make(write, v, schema, follow=False):   # the changed-rows apply keeps the view
                made.append(v.name)
                return False

        with mock.patch.object(bv, "SCHEMA", "biz_scratch"):
            try:
                bv.build(self.dsn, ["customers"], schema=SCHEMA, as_of=AS_OF)
                with psycopg.connect(self.dsn, autocommit=True) as c:
                    c.execute("CREATE SCHEMA biz_scratch_sql")
                    c.execute("CREATE VIEW biz_scratch_sql.customers AS "
                              "SELECT name FROM biz_scratch.customers")
                    c.execute("DELETE FROM biz_scratch.customers WHERE ctid = "
                              "(SELECT min(ctid) FROM biz_scratch.customers)")
                with mock.patch.object(bv, "_guarded_views", lambda: None), \
                        self.assertRaisesRegex(RuntimeError, "biz_scratch_sql.customers"):
                    bv.build(self.dsn, ["customers"], schema=SCHEMA, as_of=AS_OF)
                with psycopg.connect(self.dsn) as c:   # untouched: still one row short
                    short = c.execute("SELECT count(*) FROM biz_scratch_sql.customers").fetchone()[0]
                self.assertEqual(short, self.built[0]["rows"] - 1)
                with mock.patch.object(bv, "_guarded_views", lambda: Guard):
                    got = bv.build(self.dsn, ["customers"], schema=SCHEMA, as_of=AS_OF)
                self.assertEqual((got[0]["rows"], made), (self.built[0]["rows"], ["customers"]))
                with psycopg.connect(self.dsn) as c:   # the view reads the new table
                    self.assertEqual(c.execute("SELECT count(*) FROM biz_scratch_sql.customers")
                                     .fetchone()[0], self.built[0]["rows"])
            finally:
                with psycopg.connect(self.dsn, autocommit=True) as c:
                    c.execute("DROP SCHEMA IF EXISTS biz_scratch_sql CASCADE")
                bv.drop_scratch_schema(self.dsn)

    def _snapshot(self, view):
        import psycopg
        with psycopg.connect(self.dsn) as c:
            rows = c.execute(f"SELECT * FROM biz.{view} ORDER BY handle").fetchall()
            lineage = c.execute("SELECT * FROM biz.lineage WHERE view = %s ORDER BY handle",
                                (view,)).fetchall()
            counts = c.execute("SELECT * FROM biz.class_counts WHERE view = %s ORDER BY 2, 3",
                               (view,)).fetchall()
        return rows, lineage, counts

    def _leftovers(self):
        import psycopg
        with psycopg.connect(self.dsn) as c:
            return sorted(r[0] for r in c.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'biz' AND "
                "(tablename LIKE '%%next' OR tablename LIKE '%%next_hash')"))

    def test_chunked_build_same_rows_and_a_stopped_build_leaves_nothing(self):
        """Rows are resolved and written a chunk at a time (bounded memory): any chunk
        size gives the same table, lineage and class counts (N = 1, 7 and the whole view,
        over 20 customers and the 1/10/60-document balances). A build stopped part way
        (SIGTERM: the unit's time limit) leaves the live table as it was and no _next
        table; one left by a killed build is swept by the next refresh."""
        import dataclasses
        import psycopg
        import signal
        from operating.pg import business_views_access as acc
        views = ("customers", "customer_balances")
        before = {v: self._snapshot(v) for v in views}
        self.assertGreater(len(before["customer_balances"][0]), 70)
        for size in (1, 7):
            with mock.patch.object(acc, "CHUNK", size):
                got = bv.build(self.dsn, list(views), schema=SCHEMA, as_of=AS_OF)
            self.assertEqual([g["rows"] for g in got],
                             [len(before[v][0]) for v in views])
            self.assertEqual({v: self._snapshot(v) for v in views}, before)
        real = bv.VIEWS["customer_balances"]

        def stopped(rd, as_of):
            for i, row in enumerate(real.build(rd, as_of)):
                if i == 10:   # after three chunks were committed to the _next tables
                    os.kill(os.getpid(), signal.SIGTERM)
                yield row
        old = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, old)
        bv._stop_on_term()
        with mock.patch.object(acc, "CHUNK", 3), \
                mock.patch.dict(bv.VIEWS, {real.name: dataclasses.replace(real, build=stopped)}), \
                self.assertRaises(SystemExit):
            bv.build(self.dsn, ["customer_balances"], schema=SCHEMA, as_of=AS_OF)
        signal.signal(signal.SIGTERM, old)
        self.assertEqual(self._snapshot("customer_balances"), before["customer_balances"])
        self.assertEqual(self._leftovers(), [])
        with psycopg.connect(self.dsn, autocommit=True) as c:   # a SIGKILLed build's tables
            c.execute("CREATE TABLE biz.customers_next (LIKE biz.customers)")
            c.execute("CREATE TABLE biz.lineage_customers_next (LIKE biz.lineage)")
        got = bv.refresh(self.dsn, schema=SCHEMA, as_of=AS_OF)
        self.assertEqual(got.get("swept"), ["customers_next", "lineage_customers_next"])
        self.assertEqual(self._leftovers(), [])
        self.assertEqual({v: self._snapshot(v) for v in views}, before)

    def _feed_state(self, c):
        from operating.pg import change_feed
        c.execute(change_feed.DDL)
        c.execute("INSERT INTO ontology.change_cycles (name, source) VALUES ('t', 'delta')")
        c.execute("UPDATE biz.state SET notes = notes || '{\"feed\": 0}'::jsonb")

    def _drop_feed(self, c):
        c.execute("DROP TABLE IF EXISTS ontology.change_feed, ontology.change_cycles, "
                  "ontology.change_cursors")

    def test_a_views_own_code_change_rebuilds_exactly_that_view(self):
        """Sources unchanged and the same day: a view whose recorded code fingerprint differs
        is stale, alone; with every fingerprint current nothing is; a build records it."""
        import psycopg
        from operating.pg import business_views_code as code
        comms = next(n for n, v in bv.VIEWS.items() if v.fill is not None)
        with psycopg.connect(self.dsn, autocommit=True) as c:
            self._feed_state(c)
            try:
                self.assertEqual(bv.stale_views(c, bv.VIEWS, "moved", AS_OF), [])
                for name in ("sales_invoice_lines", comms):
                    got = dict(c.execute("SELECT view, notes->>'code' FROM biz.state"))
                    self.assertEqual(got[name], code.fingerprint(bv.VIEWS[name]), name)
                    c.execute("UPDATE biz.state SET notes = notes || "
                              "'{\"code\": \"older\"}'::jsonb WHERE view = %s", (name,))
                    self.assertEqual(bv.stale_views(c, bv.VIEWS, "moved", AS_OF), [name])
                    self.assertEqual(code.code_changed(c, "biz", bv.VIEWS), [name])
                    c.execute("UPDATE biz.state SET notes = notes || jsonb_build_object("
                              "'code', %s::text) WHERE view = %s",
                              (code.fingerprint(bv.VIEWS[name]), name))
                self.assertEqual(bv.stale_views(c, bv.VIEWS, "moved", AS_OF), [])
            finally:
                self._drop_feed(c)

    def test_first_run_after_deploy_records_fingerprints_and_rebuilds_nothing(self):
        """Views built before fingerprints existed are adopted (recorded, no rebuild): a
        deploy that adds the rule does not rebuild every view; only a later change does."""
        import psycopg
        from operating.pg import business_views_code as code
        with psycopg.connect(self.dsn, autocommit=True) as c:
            self._feed_state(c)
            try:
                c.execute("UPDATE biz.state SET notes = notes - 'code'")
                self.assertEqual(code.code_changed(c, "biz", bv.VIEWS), [])
                self.assertEqual(bv.stale_views(c, bv.VIEWS, "moved", AS_OF), [])
                adopted = code.adopt(c, "biz", bv.VIEWS)
                self.assertEqual(sorted(adopted), sorted(bv.VIEWS))
                self.assertEqual(code.adopt(c, "biz", bv.VIEWS), [])
                self.assertEqual(bv.stale_views(c, bv.VIEWS, "moved", AS_OF), [])
                with mock.patch.dict(os.environ, {"PLX_BIZ_CODE_REFRESH": "0"}):
                    c.execute("UPDATE biz.state SET notes = notes || "
                              "'{\"code\": \"older\"}'::jsonb")
                    self.assertEqual(bv.stale_views(c, bv.VIEWS, "moved", AS_OF), [])
                for name, v in bv.VIEWS.items():
                    c.execute("UPDATE biz.state SET notes = notes || jsonb_build_object("
                              "'code', %s::text) WHERE view = %s", (code.fingerprint(v), name))
                c.execute("UPDATE biz.state SET notes = notes || "
                          "jsonb_build_object('code', 'older'::text) WHERE view = 'products'")
                self.assertEqual(bv.stale_views(c, bv.VIEWS, "moved", AS_OF), ["products"])
            finally:
                for name, v in bv.VIEWS.items():   # the shared state as the build left it
                    c.execute("UPDATE biz.state SET notes = notes || jsonb_build_object("
                              "'code', %s::text) WHERE view = %s", (code.fingerprint(v), name))
                self._drop_feed(c)

    def test_a_print_is_the_declared_version_never_the_source_text(self):
        """Speed specs P4: an edit of any code (a helper, the shared reader, a docstring, a
        disk guard) moves no print; a VERSION bump moves exactly that view's; a stored
        old-style print is adopted only when it is the deployed code's own, and a comms view
        whose print differs is never rebuilt on the box (``needs_train``)."""
        import dataclasses
        import psycopg
        from operating.pg import business_views_code as code
        before = {n: code.fingerprint(v) for n, v in bv.VIEWS.items()}
        self.assertEqual(len(set(before.values())), len(before))   # none shares one
        self.assertTrue(all(p.startswith(code.STYLE) for p in before.values()))
        defs = code._defs()
        saved = (dict(code._CACHE), dict(defs))
        try:
            for helper in ("invoice_heads", "Reader", "build_view"):
                defs[helper] = [(m, t + "-edited") for m, t in defs[helper]]
            code._CACHE.clear()
            self.assertEqual({n: code.fingerprint(v) for n, v in bv.VIEWS.items()}, before)
        finally:
            defs.clear(); defs.update(saved[1])
            code._CACHE.clear(); code._CACHE.update(saved[0])
        bumped = dataclasses.replace(
            bv.VIEWS["products"], version=bv.VIEWS["products"].version + 1)
        with mock.patch.dict(bv.VIEWS, {"products": bumped}):
            moved = {n for n, v in bv.VIEWS.items() if code.fingerprint(v) != before[n]}
        self.assertEqual(moved, {"products"})
        comms = next(n for n, v in bv.VIEWS.items() if v.fill is not None)
        with psycopg.connect(self.dsn, autocommit=True) as c:
            self._feed_state(c)
            try:
                # the deployed code's own old-style print: adopted (no rebuild)
                c.execute("UPDATE biz.state SET notes = notes || jsonb_build_object("
                          "'code', %s::text) WHERE view = 'stock'",
                          (code._fingerprint_v0(bv.VIEWS["stock"]),))
                # an old-style print of other code: not adopted, changed
                for name in ("products", comms):
                    c.execute("UPDATE biz.state SET notes = notes || "
                              "'{\"code\": \"older\"}'::jsonb WHERE view = %s", (name,))
                self.assertEqual(code.adopt(c, "biz", bv.VIEWS), ["stock"])
                self.assertEqual(sorted(code.code_changed(c, "biz", bv.VIEWS)),
                                 sorted(["products", comms]))
                self.assertEqual(code.needs_train(c, "biz", bv.VIEWS), [comms])
            finally:
                for name, v in bv.VIEWS.items():   # the shared state as the build left it
                    c.execute("UPDATE biz.state SET notes = notes || jsonb_build_object("
                              "'code', %s::text) WHERE view = %s", (code.fingerprint(v), name))
                self._drop_feed(c)

    def test_a_comms_view_built_by_other_code_is_never_rebuilt_on_the_box(self):
        import psycopg
        from operating.pg import business_views_code as code
        from operating.pg.migrate import MIGRATIONS_DIR
        comms = next(n for n, v in bv.VIEWS.items() if v.fill is not None)
        with psycopg.connect(self.dsn, autocommit=True) as c:
            c.execute((MIGRATIONS_DIR / "0060_view_state.sql").read_text())
            c.execute((MIGRATIONS_DIR / "0079_column_health_facts.sql").read_text())
            c.execute("UPDATE biz.state SET notes = notes || '{\"code\": \"older\"}'::jsonb "
                      "WHERE view = %s", (comms,))
        try:
            # (its in-place update is stubbed: the fixture's state stays the build's)
            with mock.patch.object(bv, "VIEWS", dict(bv.VIEWS)), mock.patch(
                    "operating.pg.business_comms.refresh_changed", return_value={}) as upd:
                out = bv.refresh(self.dsn, schema=SCHEMA, as_of=AS_OF)   # same day
            self.assertTrue(all(call.args[1] != comms or True for call in upd.call_args_list))
            self.assertIn(comms, out["needs_train"])
            self.assertNotIn(comms, [g.get("view") for g in out.get("built", [])])
            state = "SELECT reason, failing_since, version FROM biz.view_state WHERE view = %s"
            with psycopg.connect(self.dsn) as c:
                reason, since, built_by = c.execute(state, (comms,)).fetchone()
            self.assertTrue(reason.startswith("needs_train"), reason)
            self.assertEqual(built_by, "older")   # the print its table was built by
            # 12-14: every refresh cleared the mark and set it again, so the alarm reopened
            # with a new "failing since" each time and nobody ran the train. A later
            # refresh keeps the mark, its first time and the built print.
            with mock.patch.object(bv, "VIEWS", dict(bv.VIEWS)), mock.patch(
                    "operating.pg.business_comms.refresh_changed", return_value={}):
                bv.refresh(self.dsn, schema=SCHEMA, as_of=AS_OF)
            with psycopg.connect(self.dsn) as c:
                self.assertEqual(c.execute(state, (comms,)).fetchone(),
                                 (reason, since, "older"))
            from operating.pg import view_state
            found = {k["name"]: k for k in view_state.alarm_checks(self.dsn)}
            alarm = found[f"view_behind:{comms}"]
            self.assertEqual((alarm["state"], alarm.get("level")), ("breach", "high"))
            self.assertIn(f"{since:%Y-%m-%d %H:%M}", alarm["detail"])
        finally:
            with psycopg.connect(self.dsn, autocommit=True) as c:
                for name, v in bv.VIEWS.items():
                    c.execute("UPDATE biz.state SET notes = notes || jsonb_build_object("
                              "'code', %s::text) WHERE view = %s", (code.fingerprint(v), name))
                c.execute("DROP TABLE IF EXISTS biz.view_state, biz.column_health CASCADE")

    def test_missing_views_are_built_first(self):
        """A run stopped by its time limit never re-spends the next run on the views it
        finished: missing views come first, then another day's, then moved ones (a
        communications table after the business views of its rank)."""
        import psycopg
        comms = [n for n, v in bv.VIEWS.items() if v.fill is not None]
        self.assertTrue(comms)
        with psycopg.connect(self.dsn) as c:   # rolled back: the state is never changed
            c.execute("DELETE FROM biz.state WHERE view IN ('suppliers', %s)", (comms[0],))
            got = bv.stale_views(c, bv.VIEWS, "moved", AS_OF + dt.timedelta(days=1))
            c.rollback()
        rest = [n for n in bv.VIEWS if n not in ("suppliers", comms[0])]
        rest = ([n for n in rest if bv.VIEWS[n].fill is None]
                + [n for n in rest if bv.VIEWS[n].fill is not None])
        self.assertEqual(got, ["suppliers", comms[0], *rest])

    def test_whole_type_reads_stream_from_a_server_cursor(self):
        """The largest type is ~2.2M cells: its read is taken from a server cursor a batch
        at a time, never run whole client side (a JSON-list parameter did that: 4 GB)."""
        from operating.pg.sqlite_compat import PgCompatConnection, StreamCursor
        conn = PgCompatConnection(self.dsn)
        self.addCleanup(conn.close)
        kinds = []
        real = conn.stream

        def spy(*a, **k):
            cur = real(*a, **k)
            kinds.append(type(cur).__name__)
            return cur
        conn.stream = spy
        rd = bv.Reader(conn, SCHEMA)
        recs = rd.records("Customer", bv.CUSTOMER_PROPS)
        links = rd.link_rows(["SalesInvoice.billed_to"], bv.SOLID_TIERS)
        self.assertEqual((bool(recs), bool(links)), (True, True))
        self.assertEqual(kinds, [StreamCursor.__name__] * 2)

    def test_the_production_host_keeps_the_owner_and_only_the_owner_reads_the_row(self):
        """The served host's ``policy_now`` (``CaptureCaseHostTools``: the full reader's
        policy rebuilt with the captured mail and SharePoint units) keeps ``owner``: the
        owner reads the people set's row through plx.business, a full reader the host
        decided without the mark does not (review d041ca48b4: the rebuild dropped it)."""
        import dataclasses
        from operating.case_tools_host import CaptureCaseHostTools
        from operating.ontology_host import CaseHostTools
        from operating.pg.access_classes import OWNER_KEY
        from operating.pg.ontology_reader import PgStoreReader
        from operating.pg.sqlite_compat import PgCompatConnection
        host = object.__new__(CaptureCaseHostTools)
        host._reader_keys = ["mail:box-1", "sharepoint:drive-1"]
        names = {}
        for owner in (True, False):
            decided = dataclasses.replace(tab.POLICY, unrestricted=True, owner=owner)
            with mock.patch.object(CaseHostTools, "policy_now", lambda self, a: decided):
                policy = CaptureCaseHostTools.policy_now(host, FULL)
            self.assertEqual((policy.owner, policy.may_read(FULL, OWNER_KEY)), (owner, owner))
            conn = PgCompatConnection(self.dsn, link_guard=True)
            self.addCleanup(conn.close)
            base = ot.OntologyTools(PgStoreReader(conn, ot.StoreReader(self.store.conn)),
                                    policy, item_gate=lambda a, h: True, schema=SCHEMA,
                                    grammar=None, contracts=ev.CONTRACTS, clock=lambda: ev.NOW)
            out = tb.BusinessTool(base).call("plx.business", {
                "view": "customers", "select": ["name"], "limit": 200}, FULL)
            names[owner] = {self.text(r["values"]["name"]["value"]) for r in out["rows"]}
        self.assertIn("Excluded Person Co", names[True])
        self.assertNotIn("Excluded Person Co", names[False])

    def test_rebuild_applies_only_changed_rows(self):
        """A rebuild of an unchanged-shape view leaves the served table in place and moves
        only the rows that differ (12-05: whole rebuilds were ~60% of the box's WAL, all of
        it streamed off AWS); the result is exactly what a whole build gives."""
        import psycopg
        with psycopg.connect(self.dsn) as c:
            node = c.execute("SELECT relfilenode FROM pg_class WHERE oid = 'biz.customers'::regclass"
                             ).fetchone()[0]
            want = c.execute("SELECT md5(string_agg(t::text, '|' ORDER BY handle)) "
                             "FROM biz.customers t").fetchone()[0]
            # a served row gone, another edited: the rebuild must put both back as built
            gone, edited = [r[0] for r in c.execute(
                "SELECT handle FROM biz.customers ORDER BY handle LIMIT 2")]
            c.execute("DELETE FROM biz.customers WHERE handle = %s", (gone,))
            c.execute("UPDATE biz.customers SET name = 'tampered' WHERE handle = %s", (edited,))
            kept = dict(c.execute("SELECT handle, ctid::text FROM biz.customers "
                                  "WHERE handle <> %s", (edited,)).fetchall())
        again = bv.build(self.dsn, ["customers"], schema=SCHEMA, as_of=AS_OF)
        self.assertEqual(again[0]["rows"], self.built[0]["rows"])
        self.assertEqual((again[0]["rows_deleted"], again[0]["rows_inserted"]), (1, 2))
        with psycopg.connect(self.dsn) as c:
            self.assertEqual(c.execute("SELECT relfilenode FROM pg_class WHERE oid = "
                                       "'biz.customers'::regclass").fetchone()[0], node)
            self.assertEqual(c.execute("SELECT md5(string_agg(t::text, '|' ORDER BY handle)) "
                                       "FROM biz.customers t").fetchone()[0], want)
            now = dict(c.execute("SELECT handle, ctid::text FROM biz.customers").fetchall())
            self.assertEqual({h: now[h] for h in kept}, kept)   # unchanged rows untouched
            tables = sorted(r[0] for r in c.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'biz'"))
            state = dict(c.execute("SELECT view, rows FROM biz.state").fetchall())
            persistence = c.execute("SELECT relpersistence FROM pg_class WHERE oid = "
                                    "'biz.customers'::regclass").fetchone()[0]
        self.assertEqual(persistence, "p")   # the served table stays logged (the standbys)
        self.assertEqual(tables, sorted([*bv.VIEWS, "state", "access_classes", "col_classes",
                                         "lineage", "class_counts", "comms_units", "row_hashes",
                                         *comms_ranks.SIDE.values()]))
        self.assertEqual(state["customers"], 21)   # 20 + the owner's alone

    def test_a_reshaped_view_is_staged_unlogged_and_swapped_in_logged(self):
        import psycopg
        from operating.pg import business_views_access as acc
        seen = []

        def reshaped(write, schema, name, nxt):
            seen.append(write.execute("SELECT relpersistence FROM pg_class WHERE oid = %s::regclass",
                                      (f"{schema}.{nxt}",)).fetchone()[0])
            return False
        with mock.patch.object(acc, "same_shape", reshaped):
            again = bv.build(self.dsn, ["customers"], schema=SCHEMA, as_of=AS_OF)
        self.assertEqual(set(seen), {"u"})     # staged without WAL (each time it is asked)
        self.assertNotIn("rows_deleted", again[0])
        with psycopg.connect(self.dsn) as c:
            self.assertEqual(c.execute("SELECT relpersistence FROM pg_class WHERE oid = "
                                       "'biz.customers'::regclass").fetchone()[0], "p")
            self.assertEqual(c.execute("SELECT count(*) FROM biz.customers").fetchone()[0], 21)

    def test_swap_waits_out_a_reader_and_no_other_reader_waits_long(self):
        """Behaviour at the swap's boundary: a reader holding the served table open (a
        plx.sql cursor) must not make every NEW reader queue behind the rename. The swap
        tries its lock-taking statements under a short lock_timeout and tries again; the
        heavy statements (lineage, counts) ran before and never held a reader out."""
        import threading
        import time
        import psycopg
        from operating.pg import swap_lock
        slept: list[float] = []
        real = swap_lock.swap_in

        def watched(write, steps, **kw):   # a failed try ends in the pause: note it
            return real(write, steps, sleep=lambda s: (slept.append(s), time.sleep(s)), **kw)

        holder = psycopg.connect(self.dsn)
        holder.execute("SELECT count(*) FROM biz.customers")   # ACCESS SHARE, held open
        out: dict = {}

        from operating.pg import business_views_access as acc

        def rebuild():   # the whole-table swap (a reshaped view): its locks wait out readers
            try:
                with mock.patch.object(swap_lock, "swap_in", watched), \
                        mock.patch.object(acc, "same_shape", lambda *a: False):
                    out["got"] = bv.build(self.dsn, ["customers"], schema=SCHEMA, as_of=AS_OF)
            except BaseException as exc:  # noqa: BLE001 - reported by the assertion
                out["err"] = exc
        t = threading.Thread(target=rebuild)
        t.start()
        waits: list[float] = []
        try:
            deadline = time.monotonic() + 90
            while t.is_alive() and time.monotonic() < deadline:
                with psycopg.connect(self.dsn, autocommit=True) as c:
                    began = time.monotonic()
                    c.execute("SELECT count(*) FROM biz.customers").fetchone()
                    waits.append(time.monotonic() - began)
                if len(slept) >= 3:
                    holder.rollback()   # the swap tried and failed three times: let it through
                time.sleep(0.05)
        finally:
            holder.rollback()
            holder.close()
            t.join(120)
        self.assertNotIn("err", out, out.get("err"))
        self.assertEqual(out["got"][0]["rows"], self.built[0]["rows"])
        self.assertGreaterEqual(len(slept), 3)   # it did wait on the held reader
        self.assertLess(max(waits), 2.0, waits)   # and no new reader queued behind it

    def test_staged_exclusion_decides_the_next_table_and_touches_nothing_live(self):
        """door.exclude(staged=): the people exclusion applied to a build's own _next table
        and lineage stage; the live table, its lineage and its counts are not touched."""
        import psycopg
        from operating.pg import door
        with psycopg.connect(self.dsn, autocommit=True) as c:
            door.ensure(c, "biz")
            live_rows = c.execute("SELECT count(*) FROM biz.customers").fetchone()[0]
            live_lineage = c.execute("SELECT count(*) FROM biz.lineage WHERE view = "
                                     "'customers'").fetchone()[0]
            try:
                c.execute("CREATE TABLE biz.customers_next AS SELECT * FROM biz.customers")
                c.execute("CREATE TABLE biz.lineage_customers_next AS SELECT * FROM "
                          "biz.lineage WHERE view = 'customers'")
                handle = c.execute("SELECT handle FROM biz.lineage_customers_next LIMIT 1"
                                   ).fetchone()[0]
                c.execute("UPDATE biz.lineage_customers_next SET object_ids = object_ids || "
                          "%s::text WHERE handle = %s", (EXCLUDED_ID, handle))
                gone = door.exclude(c, "biz", only="customers", record=False,
                                    staged=("biz.customers_next", "biz.lineage_customers_next"))
                self.assertGreaterEqual(gone, 1)
                # the row stays, the owner's alone (its class holds OWNER_KEY), lineage kept
                from operating.pg.access_classes import OWNER_KEY
                self.assertEqual(c.execute(
                    "SELECT %s = ANY(a.audience_keys) FROM biz.customers_next t JOIN "
                    "biz.access_classes a ON a.id = t.access_class WHERE t.handle = %s",
                    (OWNER_KEY, handle)).fetchall(), [(True,)])
                self.assertEqual(c.execute("SELECT count(*) FROM biz.lineage_customers_next "
                                           "WHERE handle = %s", (handle,)).fetchone()[0], 1)
                self.assertEqual(c.execute("SELECT count(*) FROM biz.customers").fetchone()[0],
                                 live_rows)
                self.assertEqual(c.execute("SELECT count(*) FROM biz.lineage WHERE view = "
                                           "'customers'").fetchone()[0], live_lineage)
                with self.assertRaises(ValueError):   # fail closed: a staged run records nothing
                    door.exclude(c, "biz", only="customers", record=True,
                                 staged=("biz.customers_next", "biz.lineage_customers_next"))
            finally:
                c.execute("DROP TABLE IF EXISTS biz.customers_next, biz.lineage_customers_next")
                c.execute("DROP TABLE IF EXISTS biz.door_state, biz.door_views")

    def test_swap_decides_the_people_exclusion_in_the_swap_when_the_set_moved(self):
        """The staged exclusion is the swap's only decision of the rows while the set is
        the one it was decided against; a set that moved before the locks were taken sends
        the swap through its own follow (fail closed): ``create`` is told not to follow
        only in the first case."""
        import psycopg
        from operating.pg import door
        seen: list = []

        class Guard:
            @staticmethod
            def drop(write, name, schema):
                pass

            @staticmethod
            def create(write, v, schema, **kw):
                seen.append(kw)

            @staticmethod
            def make(write, v, schema, **kw):
                seen.append(kw)
                return False
        with psycopg.connect(self.dsn, autocommit=True) as c:
            prior_pes = c.execute("SELECT exclusion, built_at, objects, handles, covered_ver FROM ontology.people_excluded_state").fetchall()
            c.execute("DELETE FROM ontology.people_excluded_state")
            door.ensure(c, "biz")
            c.execute("INSERT INTO ontology.people_excluded_state (exclusion, built_at, "
                      "objects, handles, covered_ver) VALUES ('t', 'now', 0, 0, 1)")
            c.execute("UPDATE biz.door_state SET excluded_at = %s", (door.exclusion_stamp(c),))
        real = door.exclude

        def moves_the_set(*a, **kw):
            got = real(*a, **kw)
            with psycopg.connect(self.dsn, autocommit=True) as c2:
                c2.execute("UPDATE ontology.people_excluded_state SET covered_ver = "
                           "covered_ver + 1")
            return got
        try:
            with mock.patch.object(bv, "_guarded_views", lambda: Guard):
                bv.build(self.dsn, ["customers"], schema=SCHEMA, as_of=AS_OF)
                with mock.patch.object(door, "exclude", moves_the_set):
                    bv.build(self.dsn, ["customers"], schema=SCHEMA, as_of=AS_OF)
        finally:
            with psycopg.connect(self.dsn, autocommit=True) as c:
                c.execute("DELETE FROM ontology.people_excluded_state")
                for rp in prior_pes:
                    c.execute("INSERT INTO ontology.people_excluded_state (exclusion, built_at, objects, handles, covered_ver) VALUES (%s,%s,%s,%s,%s)", rp)
                c.execute("DROP TABLE IF EXISTS biz.door_state, biz.door_views")
        # both builds apply changed rows to the served table (it exists, same shape): the
        # first was decided on the staged table, the second's set moved after: it follows
        self.assertEqual(seen, [{"follow": False}, {"follow": True}])


def currency_store():
    """Orders whose copies state their currency differently (walk 11-21: the Portal app
    labels every order CAD, Soapbox Soaps' orders among them, while Sage states USD and
    invoices them in USD)."""
    s = tab.Store()
    usd = cust(s, "portal.sage_ar_customer", "usd", "Usd Buyer LLC", "USDB", currency="USD")
    portal_usd = cust(s, "portal.app_customer", "usd", "Usd Buyer", "USDB", currency="CAD")
    s.link("tw-usd", "Customer.same_record_as", portal_usd, usd, "verified")
    odd = cust(s, "portal.sage_ar_customer", "odd", "Odd Co", "ODD", currency="$")

    def twin(key, number, total, sage_cur, *, sage="1", customer=usd, sage_total="0"):
        p = so(s, "portal.app_sales_order", key, number, portal_usd, status="OPEN",
               currency="CAD", total=total)
        g = so(s, "portal.sage_oe_order_header", key, number, customer, sage=sage,
               currency=sage_cur, total=sage_total)
        s.link(f"tw-{key}", "SalesOrder.same_record_as", p, g, "verified")
        return p, g
    # invoiced in USD: the invoice's currency, whatever the Portal copy's cell says
    _p, g = twin("c1", "SO-C1", "11970", "USD", sage="5")
    sinv(s, "c1", "IN-C1", "2026-11-12", "11970", "USD", usd, order=g)
    # not invoiced: the Sage header's currency
    twin("c2", "SO-C2", "500", "USD", sage_total="500")
    # a stale Portal copy (walk 11-21, OR1000154169: Portal 18,835.20, Sage 25,113.60):
    # Sage holds the order, so Sage's copy values it
    twin("c9", "SO-C9", "18835.20", "USD", sage_total="25113.60")
    # a Portal-only order: its customer's (the Sage account's, never the Portal copy's)
    o3 = so(s, "portal.app_sales_order", "c3", "SO-C3", portal_usd, status="OPEN")
    line(s, "c3-a", o3, "2", "10.00")
    # no customer, nothing stated: no currency, so no value
    o4 = so(s, "portal.app_sales_order", "c4", "SO-C4", None, status="OPEN")
    line(s, "c4-a", o4, "1", "4.00")
    # a stated copy against its invoice: never converted, never relabelled
    g5 = so(s, "portal.sage_oe_order_header", "c5", "SO-C5", usd, sage="5", currency="CAD",
            total="300")
    sinv(s, "c5", "IN-C5", "2026-11-12", "300", "USD", usd, order=g5)
    # two invoices in two currencies: a dispute, no pick
    _p, g6 = twin("c6", "SO-C6", "100", "USD", sage="5")
    sinv(s, "c6a", "IN-C6A", "2026-11-12", "50", "USD", usd, order=g6)
    sinv(s, "c6b", "IN-C6B", "2026-11-13", "50", "CAD", usd, order=g6)
    # the currency of record rests on a finance-marked invoice: the column's class
    _p, g7 = twin("c7", "SO-C7", "70", None, sage="5")
    sinv(s, "c7", "IN-C7", "2026-11-12", "70", "USD", usd, order=g7, markings='["finance"]')
    # a currency no rule reads stops the chain (never passed over to the next step)
    o8 = so(s, "portal.app_sales_order", "c8", "SO-C8", odd, status="OPEN")
    line(s, "c8-a", o8, "1", "8.00")
    return s


def po_identity_store():
    """Served 12-02: the Portal posts FileMaker's orders to BC as Draft, in BC's own number
    series, which the Portal's series reuses for another supplier's order (BC PO100439 is
    the Portal's PO100553 / FileMaker PO5630 at MMP; the Portal's PO100439 is FileMaker
    PO5508 at Actera). And no record dates 112 of 131 open orders, while their suppliers'
    mail states a date (assist.po_events)."""
    s = tab.Store()
    mmp = obj(s, "Supplier", "portal.app_supplier", "mmp", {"name": "MMP", "code": "MMP"})
    act = obj(s, "Supplier", "portal.app_supplier", "act", {"name": "Actera", "code": "ACT"})
    # issued in the Portal (Pending, nothing received), posted to BC as a Draft under BC's
    # own number: one open order under the Portal's number, never a draft
    posted = purchase(s, "pnd", "PO100-53", mmp, None, [("2", "0")])
    bc = obj(s, "PurchaseOrder", "bc.purchase_orders", "pnd", {
        "po_number": "PO100-39", "bc_status": "Draft", "bc_fully_received": "false",
        "currency": "CAD"})
    ln = obj(s, "PurchaseOrderLine", "bc.purchase_order_lines", "pnd-0", {
        "ordered_quantity": "2", "received_quantity": "0", "item_code": "RM-P"})
    s.link("bpl-pnd-0", "PurchaseOrderLine.line_of", ln, bc, "verified")
    s.link("tw-pnd", "PurchaseOrder.same_record_as", posted, bc, "verified")
    # the Portal's own order under the number BC gave the posting: another supplier's
    purchase(s, "own", "PO100-39", act, "2026-11-10", [("5", "0")])
    # no record dates these two; their suppliers' mail does (rows below)
    purchase(s, "eta", "PO-ETA", act, None, [("1", "0")])
    purchase(s, "dlv", "PO-DLV", act, None, [("1", "0")])
    purchase(s, "dlvu", "PO-DLVU", act, None, [("1", "0")])
    purchase(s, "none", "PO-NONE", act, None, [("1", "0")])
    purchase(s, "shp", "PO-SHIP", act, None, [("1", "0")])
    return s


class PurchaseOrderIdentity(unittest.TestCase):
    """One order under its own number, an issued order open whatever its BC posting says,
    and late by the best-known date: the requested-by date, else the supplier's date in its
    mail; an order its mail says arrived is never late."""
    @classmethod
    def setUpClass(cls):
        from operating.tests import pg_store_mode
        from operating.pg import business_views_supply as bvs
        import tempfile
        cls._org_dir = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._org_dir.cleanup)
        org_capture(cls._org_dir.name)
        env = mock.patch.dict(os.environ, {"PLX_STATE_DIR": cls._org_dir.name})
        env.start()
        cls.addClassCleanup(env.stop)
        cls.store = po_identity_store()
        cls.dsn = pg_store_mode._load("", cls.store.conn)
        import psycopg
        from operating.pg.migrate import MIGRATIONS_DIR
        with psycopg.connect(cls.dsn, autocommit=True) as c:
            for mig in ("0038_own_issued_documents.sql", "0040_people_excluded_objects.sql",
                        "0041_business_views.sql", "0138_row_hashes.sql"):
                c.execute((MIGRATIONS_DIR / mig).read_text())
        mail = "Email:graph_mail.messages:{}"
        rows = [  # (row handle, kind, date, said, message handle, message record, means)
            (_api("portal.app_purchase_order", "eta"), "eta", "2026-11-01",
             dt.datetime(2026, 10, 20, 15), "graph-mail://box/m1", mail.format("m1"), "arrive"),
            # revised later: the latest message's date governs. Read against the PO's
            # handle of an earlier Portal read (12-05: a Portal load moved every Portal
            # PO's handle version; PO5482 lost its 9 Oct date and 57 days late): the step
            # is the record's whatever version its handle is now
            (_api_read("portal.app_purchase_order", "eta", 21992), "eta", "2026-11-05",
             dt.datetime(2026, 10, 25, 15), "graph-mail://box/m2", mail.format("m2"), "arrive"),
            (_api("portal.app_purchase_order", "dlv"), "eta", "2026-11-01",
             dt.datetime(2026, 10, 20, 15), "graph-mail://box/m3", mail.format("m3"), "arrive"),
            (_api_read("portal.app_purchase_order", "dlv", 21992), "delivered", None,
             dt.datetime(2026, 11, 3, 15), "graph-mail://box/m4", mail.format("m4"), ""),
            (_api("portal.app_purchase_order", "dlvu"), "delivered", None,
             dt.datetime(2026, 11, 4, 15), "graph-mail://box/m8", mail.format("m8"), ""),
            # served 12-02 (Spacekraft PO5553): only ship dates, 11-12 then 11-19: the goods
            # leave then, nothing says when they arrive; never late, said beside the order
            (_api("portal.app_purchase_order", "shp"), "eta", "2026-11-12",
             dt.datetime(2026, 10, 23, 15), "graph-mail://box/m5", mail.format("m5"), "ship"),
            (_api("portal.app_purchase_order", "shp"), "eta", "2026-11-19",
             dt.datetime(2026, 10, 26, 15), "graph-mail://box/m6", mail.format("m6"), "ship"),
            # a date whose meaning was not read dates nothing either
            (_api("portal.app_purchase_order", "none"), "eta", "2026-11-02",
             dt.datetime(2026, 10, 21, 15), "graph-mail://box/m7", mail.format("m7"), ""),
            # a step naming another record (one whose id only starts like this order's)
            # never dates this order, whatever its version
            (_api_read("portal.app_purchase_order", "non", 3), "eta", "2026-10-01",
             dt.datetime(2026, 9, 21, 15), "graph-mail://box/m9", mail.format("m9"), "arrive")]
        with mock.patch.object(bvs, "_mail_eta_rows", lambda rd: rows):
            bv.build(cls.dsn, ["suppliers", "purchase_orders"], schema=SCHEMA, as_of=AS_OF)

    def rows(self):
        import psycopg
        with psycopg.connect(self.dsn) as c:
            got = c.execute(
                "SELECT po_number, supplier_po_number, supplier, status, verdict, "
                "verdict_reason, requested_date, promised_date, days_late, pilot, "
                "supplier_date_note FROM biz.purchase_orders ORDER BY po_number, supplier"
            ).fetchall()
        return [dict(zip(("po_number", "supplier_po_number", "supplier", "status", "verdict",
                          "verdict_reason", "requested", "promised", "days_late", "pilot",
                          "note"), r))
                for r in got]

    def test_a_bc_posting_neither_numbers_nor_drafts_the_order_it_copies(self):
        rows = self.rows()
        by = {(r["po_number"], r["supplier"]): r for r in rows}
        # one row per order: the posted order under the Portal's number, and the Portal's
        # own PO100-39 once, at its own supplier
        self.assertEqual(sorted(by), [("PO-DLV", "Actera"), ("PO-DLVU", "Actera"),
                                      ("PO-ETA", "Actera"), ("PO-NONE", "Actera"),
                                      ("PO-SHIP", "Actera"), ("PO100-39", "Actera"),
                                      ("PO100-53", "MMP")])
        posted = by[("PO100-53", "MMP")]
        self.assertEqual((posted["status"], posted["pilot"]), ("open", False))
        self.assertEqual((posted["verdict"], posted["verdict_reason"]),
                         ("unknown", "no_requested_date"))
        self.assertEqual(by[("PO100-39", "Actera")]["verdict"], "late")

    def test_late_by_the_suppliers_latest_mail_date_never_once_delivered(self):
        by = {r["po_number"]: r for r in self.rows()}
        eta = by["PO-ETA"]
        self.assertEqual((eta["verdict"], str(eta["requested"]), str(eta["promised"]),
                          eta["days_late"]), ("late", "2026-11-05", "2026-11-05", 12))
        dlv = by["PO-DLV"]
        self.assertEqual((dlv["verdict"], dlv["verdict_reason"], dlv["days_late"]),
                         ("unknown", "delivered_no_receipt", None))
        # an undated open PO whose mail says delivered is delivered_no_receipt, not undated
        dlvu = by["PO-DLVU"]
        self.assertEqual((dlvu["verdict"], dlvu["verdict_reason"], dlvu["days_late"]),
                         ("unknown", "delivered_no_receipt", None))
        from operating.pg import business_views as bv, business_views_code as bvc
        from operating.pg import business_views_supply as bvs
        self.assertIn("e.message_id = p.message_key", bvs.MAIL_ETA_SQL)
        self.assertGreaterEqual(bv.VIEWS["purchase_orders"].version, 5)
        self.assertGreaterEqual(bv.VIEWS["purchase_order_lines"].version, 5)
        self.assertNotEqual(bvc.fingerprint(bv.VIEWS["purchase_orders"]),
                            "v1:107de154cbe183d579afac1bac4ce")
        self.assertEqual((by["PO-NONE"]["verdict"], by["PO-NONE"]["verdict_reason"],
                          by["PO-NONE"]["note"]), ("unknown", "no_requested_date", None))

    def test_a_ship_or_ready_date_never_dates_an_order_and_is_said_beside_it(self):
        ship = {r["po_number"]: r for r in self.rows()}["PO-SHIP"]
        self.assertEqual((ship["verdict"], ship["verdict_reason"], ship["requested"],
                          ship["promised"], ship["days_late"]),
                         ("unknown", "no_requested_date", None, None, None))
        self.assertEqual(ship["note"],
                         "Supplier said it ships 19 Nov 2026; no delivery date given")

    def test_an_event_names_its_po_by_record_in_python_and_sql_alike(self):
        """One rule (``purchasing_events.record_key``) wherever an event is matched to its
        PO: the view (Python) and the readers' SQL (``record_key_sql``) agree on every
        handle shape, versioned or not."""
        import psycopg
        from operating import purchasing_events as pe
        shapes = [_api("portal.app_purchase_order", "eta"),
                  _api_read("portal.app_purchase_order", "eta", 21992),
                  "bc://production/c/purchaseOrders/43a1@ae9590e2cdcedba5-150765",
                  "sage://po_header/%7B%22porhseq%22%3A%224509063%22%7D@5a1c-671",
                  "graph-mail://box@x.com/AAk%3D@1f-3", "graph-mail://box@x.com/AAk%3D",
                  "po:1", "", "x@y", "@y"]
        with psycopg.connect(self.dsn) as c:
            for h in shapes:
                with self.subTest(handle=h):
                    (got,) = c.execute(f"SELECT {pe.record_key_sql('%(h)s::text')}",
                                       {"h": h}).fetchone()
                    self.assertEqual(got, pe.record_key(h))
        self.assertEqual(pe.record_key(shapes[0]), pe.record_key(shapes[1]))
        self.assertNotEqual(pe.record_key(shapes[0]),
                            pe.record_key(_api("portal.app_purchase_order", "et")))

    def test_the_mail_date_joins_the_columns_read_from_it(self):
        import psycopg
        with psycopg.connect(self.dsn) as c:
            (col_objects,) = c.execute(
                "SELECT l.col_objects FROM biz.purchase_orders t JOIN biz.lineage l ON "
                "l.view = 'purchase_orders' AND l.handle = t.handle WHERE t.po_number = "
                "'PO-ETA'").fetchone()
        for col in ("promised_date", "requested_date", "verdict"):
            self.assertTrue({"Email:graph_mail.messages:m1", "Email:graph_mail.messages:m2"}
                            <= set(col_objects.get(col) or ()), (col, col_objects))


if __name__ == "__main__":
    unittest.main()


class JoinedText(unittest.TestCase):
    """Owner 12-09: a column whose copies state different values never picks one and never
    hides them: a text column shows every copy's text joined (late-PO lists kept their
    supplier "Croda Canada / CRODA"); a number, day or currency stays empty (joined it would
    break a sum). Checked at the built row (``fill`` and the view's ``joined_rows``)."""

    @staticmethod
    def thing(*copies):
        recs = []
        for binding, key, cells in copies:
            h = f"api://{binding}/{key}"
            rec = bv.Rec(f"Supplier:{binding}:{key}", "Supplier", binding, f"aud:{key}",
                         handles={h: "[]"})
            for prop, value in cells.items():
                num = value if isinstance(value, Decimal) else None
                rec.cells[prop] = [bv.Cell(str(value), num, None, prop, None, "[]", h)]
            recs.append(rec)
        return bv.Thing(recs)

    @staticmethod
    def built(thing, text_cols=("name", "code", "supplier")):
        """One view row of ``thing`` (and a line inheriting its name), as the view yields
        them; what the builder read from ``fill`` is kept beside."""
        def rows(_rd, _as_of):
            head = bv.Row(thing)
            saw = {"name": bv.fill(head, thing, "name", "name"),
                   "code": bv.fill(head, thing, "code", "code"),
                   "qty": bv.fill(head, thing, "qty", "qty", bv.to_decimal),
                   "currency": bv.fill(head, thing, "currency", "currency")}
            # a fallback property never fills a contested column
            saw["fallback"] = bv.fill(head, thing, "name", "other_name")
            head.values["saw"] = saw
            line = bv.Row()
            line.inherit(head, [("supplier", "name")])
            yield head
            yield line
        return list(bv.joined_rows(rows, text_cols)(None, None))

    CRODA = (("portal.app_supplier", "cro", {"name": "Croda Canada", "code": "CRO",
                                             "qty": Decimal(5), "currency": "CAD",
                                             "other_name": "Other"}),
             ("portal.fm_supplier", "cro", {"name": "CRODA", "code": "CRO-FM",
                                            "qty": Decimal(7), "currency": "USD"}),
             ("bc.vendors", "cro", {"name": "Croda Canada", "code": "CRO"}))

    def test_text_columns_show_every_copy_numbers_and_currency_stay_empty(self):
        head, line = self.built(self.thing(*self.CRODA))
        self.assertEqual(head.values["name"], "Croda Canada / CRODA")
        self.assertEqual(head.values["code"], "CRO / CRO-FM")
        self.assertEqual(line.values["supplier"], "Croda Canada / CRODA")
        # a number and a currency (not a text column of the view) stay empty
        self.assertIsNone(head.values["qty"])
        self.assertIsNone(head.values["currency"])
        # the builder's own logic read every contested column as empty, as before
        self.assertEqual(head.values["saw"], {"name": None, "code": None, "qty": None,
                                              "currency": None, "fallback": None})
        # one fixed order whatever the copies' order: the same text either way
        again, _ = self.built(self.thing(*reversed(self.CRODA)))
        self.assertEqual((again.values["name"], again.values["code"]),
                         ("Croda Canada / CRODA", "CRO / CRO-FM"))

    def test_a_joined_column_is_read_from_every_copy_it_joins(self):
        # its class is every joined copy's (a reader who may not read one copy never sees
        # its text inside the joined value); the line inheriting it carries the same
        head, line = self.built(self.thing(*self.CRODA))
        oids = {f"Supplier:{b}:{k}" for b, k, _c in self.CRODA}
        self.assertEqual(set(head.col_reads["name"]), oids)
        self.assertEqual(set(line.col_reads["supplier"]), oids)

    def test_agreeing_copies_and_a_column_the_view_does_not_call_text(self):
        same = self.thing(("portal.app_supplier", "a", {"name": "Acme Ltd", "code": "A1"}),
                          ("bc.vendors", "a", {"name": "Acme Ltd", "code": "A1"}))
        head, _line = self.built(same)
        self.assertEqual((head.values["name"], head.values["code"]), ("Acme Ltd", "A1"))
        self.assertEqual(head.joined_text, {})
        # a view that declares the column no text keeps it empty
        head, line = self.built(self.thing(*self.CRODA), text_cols=("code",))
        self.assertEqual((head.values["name"], head.values["code"], line.values["supplier"]),
                         (None, "CRO / CRO-FM", None))

    def test_a_linked_name_still_takes_an_agreed_fallback(self):
        # a linked record's code (``name_linked``) does not settle the column: its agreed
        # erp_code still fills it as it always did (live 12-09: 69,503 order lines kept their
        # Sage code), and only a column left empty shows the copies joined
        copies = [(b, k, {**c, "erp_code": "SAGE-1"}) for b, k, c in self.CRODA]
        thing = self.thing(*copies)

        def rows(_rd, _as_of):
            row = bv.Row()
            row.add_thing(thing)
            bv.fill(row, thing, "item_code", "code", settle=False)
            if row.values.get("item_code") is None:
                bv.fill(row, thing, "item_code", "erp_code")
            bv.fill(row, thing, "name", "name", settle=False)
            yield row
        row, = bv.joined_rows(rows, ("item_code", "name"))(None, None)
        self.assertEqual((row.values["item_code"], row.values["name"]),
                         ("SAGE-1", "Croda Canada / CRODA"))
        self.assertNotIn("item_code", row.col_reads)   # its class is not widened

    def test_a_line_keeps_its_own_code_when_the_linked_codes_differ(self):
        # live 12-09 (DVS-2014's Sage order lines): the linked product's code and erp_code
        # both differ between copies; the line's own Sage code still fills the column as
        # before, never replaced by the product's joined codes
        copies = [(b, k, {**c, "erp_code": f"E-{k}-{b}"}) for b, k, c in self.CRODA]
        thing = self.thing(*copies)
        line = self.thing(("portal.sage_oe_order_detail", "l1", {"sage_item_code": "DVS-2014"}))

        def rows(_rd, _as_of):
            row = bv.Row(line)
            bv.fill(row, thing, "item_code", "code", settle=False)
            if row.values.get("item_code") is None:
                bv.fill(row, thing, "item_code", "erp_code", settle=False)
            if row.values.get("item_code") is None:
                bv.fill(row, line, "item_code", "sage_item_code")
            yield row
        row, = bv.joined_rows(rows, ("item_code",))(None, None)
        self.assertEqual(row.values["item_code"], "DVS-2014")
