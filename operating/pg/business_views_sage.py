"""Sage history, purchase invoices and bills of materials: the business views over the Sage
relations step D serves (Order Entry sales history, Purchase Order vendor invoices, Inventory
Control bills of materials).

Registered by ``operating.pg.business_views`` after the inventory views (import
``business_views``, never this module first). Rows are read from the generated row types
(``Rel*``) and the links ``ontology/schema/overrides/business.json`` declares for them (each
join measured on the mirror before it was declared); the rules of every view hold: one row per
record, each value cited to the record it came from, the door decides who reads a row or a
column (sales and cost of sales, purchase invoice amounts and taxes are finance-marked; a
bill of materials' unit costs carry the staff supply-cost marking).

Amounts are read as Sage states them: sales history in the line's source currency (its
``scurn``), a purchase invoice in its own ``currency``; an amount whose currency the record
does not state is left out, never assumed. A bill of materials states no currency, so its
costs are plain numbers.

The Sage general ledger's posted journal lines (``gl_postings``) and the Sage items' units of
measure (``unit_conversions``) are here too: facts the Ask and the measures read only from the
generic ``records`` before (contract census C9), now one row per record under the same rules
(a ledger amount in the currency the line states, its description and reference marked as Sage
marks them, a conversion Sage states as text read as a number or NULL, never 0)."""

from __future__ import annotations

import datetime as dt
from typing import Iterator

from operating.pg.business_views import (
    Reader, Row, Thing, customer_things, fill, money, party_handle, pick, to_date, view)
from operating.pg.business_views_contract import RECORD_GRAIN
from operating.pg.business_views_production import _join, _number, _one, _product, _thing_of
from operating.pg.business_views_supply import product_things
from operating.pg.record_class import bc_only, classify

SALES_HISTORY = "RelSageOeShdt"
PURCHASE_INVOICE = "RelSagePoInvh1"
BOM, BOM_LINE = "RelSageIcBomh", "RelSageIcBomd"
GL_LINE, GL_ACCOUNT = "RelSageGlPjd", "RelSageGlAccount"
UNIT = "ItemUnitOfMeasure"

# (view column, Sage column, doc) of a posted ledger line's stated text
GL_TEXT = (
    ("fiscal_year", "fiscalyr", "the Sage fiscal year"),
    ("fiscal_period", "fiscalperd", "the Sage fiscal period"),
    ("account", "acctid", "the GL account number as Sage states it"),
    ("ledger", "srceledger", "the source ledger code (GL, AR, AP, IC, OE, PO ...)"),
    ("entry_type", "srcetype", "the source type code within the ledger (CL: year-end closing)"),
    ("batch_number", "batchnbr", "the GL batch number"),
    ("entry_number", "entrynbr", "the journal entry number within the batch"),
    ("posting_sequence", "postingseq", "the posting sequence number"),
    ("description", "jnldtldesc", "the line's description (finance-marked)"),
    ("reference", "jnldtlref", "the line's reference (finance-marked)"),
)

# (view column, Sage column, doc) of a sales history line's source-currency amounts
SALES_AMOUNTS = (
    ("sales", "samtsales", "sales amount of the line (finance-marked)"),
    ("cost_of_sales", "scstsales", "cost of the goods sold (finance-marked)"),
    ("returns", "sretsales", "returns amount (finance-marked)"),
    ("discount", "samtdisc", "discount amount (finance-marked)"),
)
SALES_TEXT = (
    ("document_number", "trannum", "the Sage document number of the line"),
    ("transaction_type", "trantype", "Sage's transaction type code, as stated"),
    ("order_number", "ordnumber", "the OE order number"),
    ("shipment_number", "shinumber", "the OE shipment number"),
    ("customer_po", "ponumber", "the customer's PO number"),
    ("territory", "territory", "the sales territory code"),
    ("location", "location", "the Sage location code"),
    ("category", "category", "the Sage item category"),
)
INVOICE_AMOUNTS = (
    ("goods", "extended", "the extended amount of the invoice's lines"),
    ("tax", "taxamount", "the invoice's tax"),
    ("total", "doctotal", "the invoice's document total"),
)


@view("sales_history", "Every Sage Order Entry sales history line once (one shipped, invoiced "
      "or returned item on a posted document): the day, fiscal year and period, customer, "
      "item, document, order and shipment numbers, location, category, quantity sold and the "
      "sales, cost of sales, returns and discount in the line's source currency. Amounts are "
      "finance-marked. Every row carries its record_class (a test line is kept and classed "
      "test: measures leave record_class = 'test' out).",
      [("transaction_date", "date", "the day of the document"),
       ("fiscal_year", "text", "the Sage fiscal year"),
       ("fiscal_period", "text", "the Sage fiscal period"),
       ("customer", "text", "the customer (the linked Sage customer)"),
       ("customer_code", "text", "the Sage customer number, as the line states it"),
       ("customer_handle", "text", "the customer (join customers on handle)"),
       ("item", "text", "the item"),
       ("item_code", "text", "its item code"),
       ("product_handle", "text", "the item (join products on handle)"),
       *((c, "text", d) for c, _p, d in SALES_TEXT),
       ("quantity_sold", "numeric", "the quantity sold, in unit (the item's Sage stocking unit)"),
       ("unit", "text", "the item's Sage stocking unit (Sage item master stockunit, matching "
        "stock.on_hand_unit; NULL when the item has no Sage stocking unit or copies disagree)"),
       *((c, "money", d) for c, _p, d in SALES_AMOUNTS)],
      reads=(SALES_HISTORY, "Customer", "Product"), memos=("customers", "products"), version=3,
      classed=True, grain=RECORD_GRAIN)
def _sales_history(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    from operating.pg.business_views_stock import fill_item_unit
    recs = rd.records(SALES_HISTORY, ("trandate", "yr", "period", "customer", "qtysold", "scurn",
                                      *(p for _c, p, _d in SALES_TEXT),
                                      *(p for _c, p, _d in SALES_AMOUNTS)), include_empty=True)
    if not recs:
        return
    customers, cthings = customer_things(rd)
    products, pthings = product_things(rd)
    of_customer = _one(rd, f"{SALES_HISTORY}.customer", recs, customers)
    of_item = _one(rd, f"{SALES_HISTORY}.item", recs, products)
    for oid, rec in recs.items():
        line = Thing([rec])
        row = Row(line)
        fill(row, line, "transaction_date", "trandate", to_date)
        fill(row, line, "fiscal_year", "yr")
        fill(row, line, "fiscal_period", "period")
        fill(row, line, "customer_code", "customer")
        c_oid, c_marks = of_customer.get(oid, (None, None))
        customer = _thing_of(cthings, c_oid)
        _join(row, customer, c_marks)
        if customer is not None:
            for member in customer.members:
                row.read_record(member.object_id, "*")
            fill(row, customer, "customer", "name")
        else:
            row.values["customer"] = None
        party_handle(row, "customer", customer)
        p_oid, p_marks = of_item.get(oid, (None, None))
        product = _thing_of(pthings, p_oid)
        _join(row, product, p_marks)
        _product(row, product, "item", "item_code", "product_handle")
        for column, prop, _d in SALES_TEXT:
            fill(row, line, column, prop)
        classify(row, rd, pilot=bc_only(line.members),
                 labels=("document_number", "order_number", "customer_po"), parties=("customer",))
        _number(row, line, "quantity_sold", "qtysold")
        fill_item_unit(row, product, "unit", sage=True)
        currency = pick(line, "scurn")
        for column, prop, _d in SALES_AMOUNTS:
            money(row, column, *pick(line, prop), currency)
        yield row


@view("purchase_invoices", "Every Sage Purchase Order vendor invoice once: its number, date, "
      "fiscal year and period, vendor, the PO and receipt it bills, terms, description and "
      "reference, and its goods, tax and total in the invoice's currency. Purchase invoices "
      "are finance-marked. Every row carries its record_class (a test invoice is kept and "
      "classed test: measures leave record_class = 'test' out).",
      [("invoice_number", "text", "the vendor invoice number"),
       ("invoice_date", "date", "the invoice date"),
       ("posting_date", "date", "the day Sage posted it"),
       ("fiscal_year", "text", "the Sage fiscal year"),
       ("fiscal_period", "text", "the Sage fiscal period"),
       ("vendor", "text", "the vendor's name as the invoice states it"),
       ("vendor_code", "text", "the Sage vendor number"),
       ("po_number", "text", "the Sage PO number it bills"),
       ("receipt_number", "text", "the Sage receipt number it bills"),
       ("terms", "text", "the payment terms code"),
       ("description", "text", "the invoice's description"),
       ("reference", "text", "the invoice's reference"),
       *((c, "money", d) for c, _p, d in INVOICE_AMOUNTS)],
      reads=(PURCHASE_INVOICE,), version=2, classed=True, grain=("vendor_code", "invoice_number"))
def _purchase_invoices(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    text = (("invoice_number", "invnumber"), ("fiscal_year", "fiscyear"),
            ("fiscal_period", "fiscperiod"), ("vendor", "vdname"), ("vendor_code", "vdcode"),
            ("po_number", "ponumber"), ("receipt_number", "rcpnumber"), ("terms", "termscode"),
            ("description", "descriptio"), ("reference", "reference"))
    recs = rd.records(PURCHASE_INVOICE, ("date", "postdate", "currency", *(p for _c, p in text),
                                         *(p for _c, p, _d in INVOICE_AMOUNTS)),
                      include_empty=True)
    for rec in recs.values():
        inv = Thing([rec])
        row = Row(inv)
        for column, prop in text:
            fill(row, inv, column, prop)
        fill(row, inv, "invoice_date", "date", to_date)
        fill(row, inv, "posting_date", "postdate", to_date)
        classify(row, rd, pilot=bc_only(inv.members), labels=("invoice_number", "po_number"),
                 parties=("vendor",))
        currency = pick(inv, "currency")
        for column, prop, _d in INVOICE_AMOUNTS:
            money(row, column, *pick(inv, prop), currency)
        yield row


@view("bom_components", "Every component of a Sage Inventory Control bill of materials once: "
      "the item the BOM builds, the BOM number and description, its build quantity and unit, "
      "the component item, its quantity and unit per build, its unit cost and the "
      "component's own BOM. Unit costs carry the staff supply-cost marking; Sage states no "
      "currency on a BOM.",
      [("item", "text", "the item the BOM builds"),
       ("item_code", "text", "its item code"),
       ("product_handle", "text", "the built item (join products on handle)"),
       ("bom_number", "text", "the BOM number"),
       ("bom_description", "text", "the BOM's description"),
       ("build_quantity", "numeric", "the quantity one build makes"),
       ("build_unit", "text", "the unit of the build quantity"),
       ("component", "text", "the component item"),
       ("component_code", "text", "its item code"),
       ("component_handle", "text", "the component (join products on handle)"),
       ("quantity", "numeric", "the component quantity per build"),
       ("unit", "text", "the unit of the component quantity"),
       ("unit_cost", "numeric", "the component's unit cost as the BOM states it (no currency "
        "stated)"),
       ("component_bom", "text", "the component's own BOM number, when it is built too")],
      reads=(BOM_LINE, BOM, "Product"), memos=("products",), version=2,
      grain=("bom_number", "item_code", "component_code"))
def _bom_components(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    lines = rd.records(BOM_LINE, ("bomno", "qty", "unit", "unitcost", "compbomno"),
                       include_empty=True)
    if not lines:
        return
    boms = rd.records(BOM, ("bomno", "desc", "buildqty", "unit"), include_empty=True)
    products, pthings = product_things(rd)
    of_bom = _one(rd, f"{BOM_LINE}.bom", lines, boms)
    of_component = _one(rd, f"{BOM_LINE}.item", lines, products)
    of_built = _one(rd, f"{BOM}.item", boms, products)
    for oid, rec in lines.items():
        line = Thing([rec])
        row = Row(line)
        b_oid, b_marks = of_bom.get(oid, (None, None))
        bom = Thing([boms[b_oid]]) if b_oid in boms else None
        _join(row, bom, b_marks)
        if bom is not None:
            fill(row, bom, "bom_description", "desc")
            _number(row, bom, "build_quantity", "buildqty")
            fill(row, bom, "build_unit", "unit")
            p_oid, p_marks = of_built.get(b_oid, (None, None))
        else:
            row.values.update(bom_description=None, build_quantity=None, build_unit=None)
            p_oid, p_marks = None, None
        built = _thing_of(pthings, p_oid)
        _join(row, built, p_marks)
        _product(row, built, "item", "item_code", "product_handle")
        fill(row, line, "bom_number", "bomno")
        c_oid, c_marks = of_component.get(oid, (None, None))
        component = _thing_of(pthings, c_oid)
        _join(row, component, c_marks)
        _product(row, component, "component", "component_code", "component_handle")
        _number(row, line, "quantity", "qty")
        fill(row, line, "unit", "unit")
        _number(row, line, "unit_cost", "unitcost")
        fill(row, line, "component_bom", "compbomno")
        yield row


@view("gl_postings", "Every posted line of the Sage general ledger once (the GL posting "
      "journal): the journal and document dates, fiscal year and period, the account and its "
      "description, the source ledger and type, batch, entry and posting sequence, the line's "
      "description and reference, and its amount in the company (home) currency (debits "
      "positive, credits negative) beside the amount in the source currency. Across all "
      "accounts the amounts net to zero: read one account or group by account. Amounts, "
      "descriptions and references are finance-marked. Every row carries its record_class.",
      [("posted_date", "date", "the journal (posting) date of the line"),
       ("document_date", "date", "the date of the source document"),
       *((c, "text", d) for c, _p, d in GL_TEXT),
       ("account_description", "text", "the GL account's description (Sage GL account)"),
       ("amount", "money", "the amount in the company currency: debit positive, credit "
        "negative (finance-marked)"),
       ("source_amount", "money", "the amount in the source document's currency "
        "(finance-marked)")],
      reads=(GL_LINE, GL_ACCOUNT), version=1, classed=True,
      grain=RECORD_GRAIN)
def _gl_postings(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    recs = rd.records(GL_LINE, ("jrnldate", "docdate", "transamt", "hcurncode", "scurnamt",
                                "scurncode", *(p for _c, p, _d in GL_TEXT)), include_empty=True)
    if not recs:
        return
    accounts = rd.records(GL_ACCOUNT, ("acctid", "acctdesc"), include_empty=True)
    of_account = _one(rd, f"{GL_LINE}.gl_account", recs, accounts)
    for oid, rec in recs.items():
        line = Thing([rec])
        row = Row(line)
        fill(row, line, "posted_date", "jrnldate", to_date)
        fill(row, line, "document_date", "docdate", to_date)
        for column, prop, _d in GL_TEXT:
            fill(row, line, column, prop)
        a_oid, a_marks = of_account.get(oid, (None, None))
        account = Thing([accounts[a_oid]]) if a_oid in accounts else None
        _join(row, account, a_marks)
        if account is not None:
            fill(row, account, "account_description", "acctdesc")
        else:
            row.values["account_description"] = None
        classify(row, rd, pilot=bc_only(line.members),
                 labels=("batch_number", "entry_number", "reference"))
        money(row, "amount", *pick(line, "transamt"), pick(line, "hcurncode"))
        money(row, "source_amount", *pick(line, "scurnamt"), pick(line, "scurncode"))
        yield row


@view("unit_conversions", "Every unit of measure of a Sage inventory item once (Sage ICUNIT): "
      "the item, the unit and how many of the item's stocking units (eaches) one of it holds, "
      "as Sage states it (e.g. EA = 1, CSE = 24). The only source a unit conversion of a Sage "
      "item may cite; a conversion Sage states as no number is NULL, never 0. Every row "
      "carries its record_class.",
      [("item_number", "text", "the Sage item number the unit belongs to, as stated"),
       ("unit", "text", "the unit of measure, as stated"),
       ("conversion", "numeric", "stocking units in one of this unit (NULL: not stated as a "
        "number)"),
       ("item", "text", "the item (the linked product)"),
       ("item_code", "text", "its item code"),
       ("product_handle", "text", "the item (join products on handle)")],
      reads=(UNIT, "Product"), memos=("products",), version=1, classed=True,
      grain=("item_number", "unit"))
def _unit_conversions(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    recs = rd.records(UNIT, ("item_number", "unit", "conversion"), include_empty=True)
    if not recs:
        return
    products, pthings = product_things(rd)
    of_item = _one(rd, f"{UNIT}.unit_of", recs, products)
    for oid, rec in recs.items():
        thing = Thing([rec])
        row = Row(thing)
        fill(row, thing, "item_number", "item_number")
        fill(row, thing, "unit", "unit")
        _number(row, thing, "conversion", "conversion")
        p_oid, p_marks = of_item.get(oid, (None, None))
        product = _thing_of(pthings, p_oid)
        _join(row, product, p_marks)
        _product(row, product, "item", "item_code", "product_handle")
        classify(row, rd, pilot=bc_only(thing.members), labels=("item_number", "item_code"))
        yield row


__all__ = ("SALES_HISTORY", "PURCHASE_INVOICE", "BOM", "BOM_LINE", "GL_LINE", "GL_ACCOUNT",
           "UNIT")
