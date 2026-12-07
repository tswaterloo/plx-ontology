"""Projects, selling prices and the warehouse: the business views over the Portal relations
step B2a serves (FileMaker's development projects, the Portal's copy of Sage's price lists,
FileMaker's warehouse bins, scans and bin stock).

Registered by ``operating.pg.business_views`` after the production views (import
``business_views``, never this module first). Rows are read from the generated row types
(``Rel*``) and the links ``ontology/schema/overrides/business.json`` declares for them; the
rules of every view hold: one row per record, each value cited to the record it came from,
the door decides who reads a row or a column (a finance-marked price reads NULL for a reader
without it), and a text the source wrote as ``NaN`` is no value.

What the sources do not hold is not made up: a FileMaker project states no due date, no
owner beyond the person in charge (filled on 3 of 102 on the 2026-12-05 mirror) and no
blocker list (the Portal's ready-to-quote census gives every project the same six results,
so it is not served); a warehouse scan states no unit."""

from __future__ import annotations

import datetime as dt
from typing import Iterator, Mapping

from operating.pg.business_views import (
    Reader, Rec, Row, Thing, customer_things, fill, money, party_handle, pick, to_date,
    to_decimal, view)
from operating.pg.business_views_contract import RECORD_GRAIN
from operating.pg.business_views_production import _join, _number, _one, _product, _thing_of
from operating.pg.business_views_supply import product_things

PROJECT = "RelPublicProject"
SELLING_PRICE = "RelPublicAppProductSellingPrice"
MOVEMENT = "RelPublicWarehouseMovement"
BIN_STOCK = "RelPublicWarehouseLocationProduct"

# (view column, source column, doc) of the project's brief and specifications, read as text
PROJECT_TEXT = (
    ("project_number", "projectno", "FileMaker project number (PD-YY-NNNN; two numbers are "
     "held by two projects each, the name tells them apart)"),
    ("name", "name", "project name"),
    ("stage", "status", "the project's stage as FileMaker states it (Created, Pre-quote, "
     "Project Development, Quote Approved, Closed, ...)"),
    ("project_type", "type", "project type (Tech Transfer, ...), when stated"),
    ("person_in_charge", "userincharge", "the person FileMaker names in charge, when stated"),
    ("created_by", "auditcreator", "who created the project in FileMaker"),
    ("changed_by", "auditeditor", "who last changed it"),
    ("description", "description", "the project's description"),
    ("pack_type", "packtype", "packaging type of the brief"),
    ("pack_size", "packsize", "pack size of the brief"),
    ("claims", "claims", "claims the product must carry"),
    ("key_ingredients", "keyingredients", "key ingredients of the brief"),
    ("no_fly_list", "noflylist", "ingredients the customer will not accept"),
    ("retailer_standards", "stdrsretailers", "retailer standards to meet (Credo, Clean at "
     "Sephora, ...)"),
    ("benchmark", "benchmark", "benchmark product"),
    ("sample_requirements", "samplerequirments", "samples asked for"),
    ("line_trial", "linetrial", "whether a line trial is needed (Yes/No)"),
    ("spec_appearance", "specappear", "appearance specification"),
    ("spec_ph", "specph", "pH specification"),
    ("spec_viscosity", "specvis", "viscosity specification"),
    ("spec_specific_gravity", "specsg", "specific gravity specification"),
    ("spec_solids", "specsolids", "solids specification"),
)
PROJECT_NUMBERS = (
    ("moq", "moq", "minimum order quantity of the brief (NULL where the brief states 0, "
     "its unfilled default)"),
    ("case_quantity", "packmcqty", "units per master case of the brief (NULL where it states "
     "0, the brief's unfilled default)"),
    ("target_price", "targetprice", "the customer's target price per unit (finance-marked; "
     "FileMaker states no currency; NULL where it states 0 beside MOQ 0, the brief's unfilled "
     "default)"),
)


@view("projects", "Every FileMaker product development project once: its number, customer, "
      "stage, type, the brief (packaging, MOQ, target price, claims, key ingredients, "
      "no-fly list, retailer standards, benchmark), the specifications set for it, who "
      "created it and who is in charge, and when it was created and last changed. FileMaker "
      "states no due date and no blockers for a project.",
      [*((c, "text", d) for c, _p, d in PROJECT_TEXT[:3]),
       ("customer", "text", "the customer the project is for"),
       ("customer_handle", "text", "the customer (join customers on handle)"),
       *((c, "text", d) for c, _p, d in PROJECT_TEXT[3:]),
       *((c, "numeric", d) for c, _p, d in PROJECT_NUMBERS),
       ("created_date", "date", "the day the project was created"),
       ("last_changed_date", "date", "the day it was last changed"),
       ("finished_product", "text", "the finished product the project became, when named"),
       ("finished_product_code", "text", "its item code"),
       ("finished_product_handle", "text", "that product (join products on handle)")],
      reads=(PROJECT, "Customer", "Product"), memos=("customers", "products"), version=3,
      grain=("project_number",))
def _projects(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    props = tuple(p for _c, p, _d in PROJECT_TEXT + PROJECT_NUMBERS) + (
        "audittimestampcreated", "audittimestampmodified")
    recs = rd.records(PROJECT, props, include_empty=True)
    if not recs:
        return
    customers, cthings = customer_things(rd)
    products, pthings = product_things(rd)
    of_customer = _one(rd, f"{PROJECT}.customer", recs, customers)
    of_product = _one(rd, f"{PROJECT}.finished_product", recs, products)
    for oid, rec in recs.items():
        thing = Thing([rec])
        row = Row(thing)
        for column, prop, _d in PROJECT_TEXT:
            fill(row, thing, column, prop)
        for column, prop, _d in PROJECT_NUMBERS:
            _number(row, thing, column, prop)
        fill(row, thing, "created_date", "audittimestampcreated", to_date)
        fill(row, thing, "last_changed_date", "audittimestampmodified", to_date)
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
        p_oid, p_marks = of_product.get(oid, (None, None))
        product = _thing_of(pthings, p_oid)
        _join(row, product, p_marks)
        _product(row, product, "finished_product", "finished_product_code",
                 "finished_product_handle")
        yield row


@view("selling_prices", "Every selling price of a product on a Sage price list once (the "
      "Portal's copy of Sage's price lists): the product, the price list code, the pricing "
      "unit and the unit price in the list's currency (one row per item, price list, pricing "
      "unit and currency: a list prices an item in each of its currencies). Sales prices are "
      "finance-marked.",
      [("product", "text", "the product"),
       ("item_code", "text", "its item code"),
       ("product_handle", "text", "the product (join products on handle)"),
       ("price_list", "text", "Sage price list code (BV01, DIST, BRANDS, CG01, ...)"),
       ("pricing_unit", "text", "the unit the price is per (EA, CSE, DZ, KG, ...)"),
       ("unit_price", "money", "the price per pricing unit, in the list's currency"),
       ("last_changed_date", "date", "the day the Portal last copied the price")],
      reads=(SELLING_PRICE, "Product"), memos=("products",), version=2,
      grain=("item_code", "price_list", "pricing_unit", "unit_price_currency"))
def _selling_prices(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    recs = rd.records(SELLING_PRICE, ("price_list_code", "qty_unit", "unit_price", "currency",
                                      "updated_at"), include_empty=True)
    if not recs:
        return
    products, pthings = product_things(rd)
    of_product = _one(rd, f"{SELLING_PRICE}.product", recs, products)
    for oid, rec in recs.items():
        thing = Thing([rec])
        row = Row(thing)
        fill(row, thing, "price_list", "price_list_code")
        fill(row, thing, "pricing_unit", "qty_unit")
        money(row, "unit_price", *pick(thing, "unit_price"), pick(thing, "currency"))
        fill(row, thing, "last_changed_date", "updated_at", to_date)
        p_oid, p_marks = of_product.get(oid, (None, None))
        product = _thing_of(pthings, p_oid)
        _join(row, product, p_marks)
        _product(row, product, "product", "item_code", "product_handle")
        yield row


LOT_LINKS = ("raw_material", "packaging", "bulk_product")
LOT_DOC = ("the lab-ID lot: a raw lab id (25153-7, the lab id receipt_lines and "
           "batch_materials carry), a packaging id (P-01865) or a bulk batch code (BC-..., "
           "join batches on batch_code)")


def _lot_bin_info(
    rd: Reader, products: Mapping[str, Rec]
) -> tuple[dict[str, tuple[str, str]],
           dict[str, tuple[str | None, list[tuple[str, Any, Any, Rec]]]]]:
    """From FileMaker's bin stock per lab ID:
    * ``items``: lab id -> (product id, link markings) when bin stock names exactly one item
      for the lot (raw material, packaging or bulk product); two items -> none.
    * ``units``: lab id -> (normalized unit or None on conflict, [(unit, u_cell, lab_cell,
      bin_rec), ...]) so every contributing bin row's markings (both ``uom`` and join key
      ``idlab``) attach to the ``unit`` column even on conflict."""
    def make():
        from operating.pg.business_views import _text
        from operating.pg.business_views_stock import unit_of
        recs = rd.records(BIN_STOCK, ("idlab", "uom"), include_empty=True)
        found: dict[str, set[tuple[str, str]]] = {}
        for link in LOT_LINKS:
            for oid, got in rd.linked(f"{BIN_STOCK}.{link}", recs, products).items():
                cell = recs[oid].cell("idlab")
                lab = (_text(cell.value) or "").strip() if cell is not None else ""
                if lab:
                    found.setdefault(lab, set()).update(got)
        items = {lab: next(iter(ends)) for lab, ends in found.items()
                 if len({p for p, _ in ends}) == 1}
        raw_units: dict[str, list[tuple[str, Any, Any, Rec]]] = {}
        for oid in sorted(recs):
            rec = recs[oid]
            lab_cell = rec.cell("idlab")
            lab = (_text(lab_cell.value) or "").strip() if lab_cell is not None else ""
            u_cell = rec.cell("uom")
            u = unit_of(u_cell.value) if u_cell is not None else None
            if lab and u and u_cell is not None and lab_cell is not None:
                raw_units.setdefault(lab, []).append((u, u_cell, lab_cell, rec))
        units = {
            lab: (entries[0][0] if len({u for u, _uc, _lc, _r in entries}) == 1 else None,
                  entries)
            for lab, entries in raw_units.items()
        }
        return items, units
    return rd.memo("lot_bin_info", make)


@view("stock_movements", "Every FileMaker warehouse scan once: a lab-ID lot put away into, "
      "picked from or moved between bins, and the cycle counts (move 'Cycle Count', and "
      "'Delete for Cycle Count' clearing a bin before it is counted): the lot, its item, the "
      "bin, the quantity as scanned (negative out) in its unit (from the scan when stated, else "
      "the lot's FileMaker bin-stock unit) and the day.",
      [("move_date", "date", "the day of the scan"),
       ("move", "text", "the move as FileMaker names it: Put Away, Pick, Pick and Put Away, "
        "binTransfer, Cycle Count, Delete for Cycle Count"),
       ("category", "text", "Raw, Pack, Bulk or FP"),
       ("lot", "text", LOT_DOC),
       ("bin", "text", "the bin (aisle-bay-level-bin, e.g. C07-B01)"),
       ("quantity", "numeric", "the quantity as scanned: positive in, negative out, in unit"),
       ("unit", "text", "the scan's unit (uom on the movement when stated, else the lot's "
        "FileMaker bin-stock unit when all bin rows for the lot agree; NULL otherwise)"),
       ("item", "text", "the item the lot is, from FileMaker's bin stock (one item per lot), "
        "else the item name the scan carries"),
       ("item_code", "text", "its item code"),
       ("product_handle", "text", "the item (join products on handle)"),
       ("recorded_by", "text", "the account that recorded the scan")],
      reads=(MOVEMENT, BIN_STOCK, "Product"), memos=("products", "lot_bin_info"), version=3,
      grain=RECORD_GRAIN)
def _stock_movements(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    from operating.pg.business_views_stock import unit_of
    recs = rd.records(MOVEMENT, ("audittimestampcreated", "typemove", "category", "idlab",
                                 "idloc", "qty", "uom", "itemname", "auditcreator"),
                      include_empty=True)
    if not recs:
        return
    products, pthings = product_things(rd)
    items, lot_units = _lot_bin_info(rd, products)
    for oid, rec in recs.items():
        thing = Thing([rec])
        row = Row(thing)
        fill(row, thing, "move_date", "audittimestampcreated", to_date)
        fill(row, thing, "move", "typemove")
        fill(row, thing, "category", "category")
        lab = fill(row, thing, "lot", "idlab")
        fill(row, thing, "bin", "idloc")
        _number(row, thing, "quantity", "qty")
        own_u_cell = rec.cell("uom")
        own_u = unit_of(own_u_cell.value) if own_u_cell is not None else None
        if own_u and own_u_cell is not None:
            row.read(own_u_cell, "unit", own_u, rec=rec)
        elif lab and lab.strip() in lot_units:
            unit, entries = lot_units[lab.strip()]
            row.values["unit"] = unit
            row.derive("unit", row, "lot")
            if unit is not None:
                row.cites["unit"] = [entries[0][1].handle, entries[0][1].field_path]
            for _u, ucell, lcell, brec in entries:
                row.read_cell("unit", ucell, brec.object_id)
                row.read_cell("unit", lcell, brec.object_id)
        else:
            row.values["unit"] = None
        fill(row, thing, "recorded_by", "auditcreator")
        p_oid, p_marks = items.get(lab.strip(), (None, None)) if lab else (None, None)
        product = _thing_of(pthings, p_oid)
        _join(row, product, p_marks)
        _product(row, product, "item", "item_code", "product_handle")
        if product is None:
            fill(row, thing, "item", "itemname")
        yield row


@view("bin_stock", "Every lab-ID lot FileMaker places in a bin once: the bin, the lot, its "
      "item (raw material, packaging or bulk product), the quantity there now as FileMaker "
      "counts it (0 once the lot has left the bin) and FileMaker's summary of where the lot "
      "sits.",
      [("bin", "text", "the bin (aisle-bay-level-bin)"),
       ("lot", "text", LOT_DOC),
       ("category", "text", "Raw, Pack, Bulk or FP"),
       ("item", "text", "the item the lot is"),
       ("item_code", "text", "its item code"),
       ("product_handle", "text", "the item (join products on handle)"),
       ("quantity", "numeric", "the quantity in the bin now as FileMaker counts it (no unit "
        "is stated; 0 once the lot has left)"),
       ("unit", "text", "the unit FileMaker records for the line (EA, ...), when stated"),
       ("where_summary", "text", "FileMaker's summary of where the lot sits ('1 at C11-B01')"),
       ("last_changed_date", "date", "the day the line last changed")],
      reads=(BIN_STOCK, "Product"), memos=("products",), version=2, grain=("bin", "lot"))
def _bin_stock(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    recs = rd.records(BIN_STOCK, ("idloc", "idlab", "category", "qty_c", "uom", "locqty_c",
                                  "audittimestampmodified"), include_empty=True)
    if not recs:
        return
    products, pthings = product_things(rd)
    links = {link: _one(rd, f"{BIN_STOCK}.{link}", recs, products) for link in LOT_LINKS}
    for oid, rec in recs.items():
        thing = Thing([rec])
        row = Row(thing)
        fill(row, thing, "bin", "idloc")
        fill(row, thing, "lot", "idlab")
        fill(row, thing, "category", "category")
        _number(row, thing, "quantity", "qty_c")
        fill(row, thing, "unit", "uom")
        fill(row, thing, "where_summary", "locqty_c")
        fill(row, thing, "last_changed_date", "audittimestampmodified", to_date)
        found = {link: got[oid] for link, got in links.items() if oid in got}
        product, marks = None, None
        if len({p for p, _ in found.values()}) == 1:   # two items named: none picked
            p_oid, marks = next(iter(found.values()))
            product = _thing_of(pthings, p_oid)
        _join(row, product, marks)
        _product(row, product, "item", "item_code", "product_handle")
        yield row


__all__ = ("PROJECT", "SELLING_PRICE", "MOVEMENT", "BIN_STOCK")
