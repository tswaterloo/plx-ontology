"""Stock over time: the business views over the inventory relations step C serves (FileMaker's
inventory ledgers and monthly counts, the Portal's warehouse lots and their moves, Sage's
inventory history and item stock by location).

Registered by ``operating.pg.business_views`` after the operations views (import
``business_views``, never this module first). Rows are read from the generated row types
(``Rel*``) and the links ``ontology/schema/overrides/business.json`` declares for them; the
rules of every view hold: one row per record, each value cited to the record it came from,
the door decides who reads a row or a column (Sage's extended costs are finance-marked, unit
and standard costs carry the staff supply-cost marking).

What the sources state is kept as they state it, measured on the 2026-12-05 mirror:
FileMaker's 'amt' columns are quantities of material, and ``amtonhand_c`` is a move's signed
effect on stock on hand (Received +, Used and Adjustment/Subtraction -, Adjustment/Addition
+; allocation and commitment lines move no stock and state none); the Portal's and Sage's
quantities are signed the same way (PICK -, PUT_AWAY +; Sage order entry shipments -,
purchase receipts +). FileMaker states a unit on its raw material moves only (29%), and
Sage's transaction types are codes it names no meaning for here: both are shown as stated."""

from __future__ import annotations

import datetime as dt
from typing import Iterator, Mapping, Sequence

from operating.pg.business_views import (
    Reader, Rec, Row, Thing, _text, fill, money, pick, to_date, view)
from operating.pg.business_views_contract import RECORD_GRAIN, inferred_currency
from operating.pg.business_views_links import set_col_handle
from operating.pg.business_views_production import _join, _number, _one, _product, _thing_of
from operating.pg.business_views_stock import (
    PORTAL_LOT, expiry_is_placeholder, RAW_MONTH, RAW_MOVE, SAGE_MOVE, SAGE_STOCK, TRADE_MONTH, PACK_MONTH,
    BULK_MONTH, FP_MONTH, stock_unit, to_stock_unit, unit_factors)
from operating.pg.business_views_supply import product_things, supplier_things

PACK_MOVE, BULK_MOVE, FP_MOVE = ("RelPublicPackagingInventoryItem", "RelPublicBulkInventoryItem",
                                 "RelPublicFinishedProductInventoryItem")
LOT_MOVE = "RelPublicAppInventoryTransaction"
BIN, BULK_LOT = "RelPublicAppBinLocation", "RelPublicBulkInventoryLabId"

# FileMaker ledger: (type, ledger name, category, item link, the move's name, its order links)
FM_LEDGERS = (
    (RAW_MOVE, "FileMaker raw materials", "Raw", "raw_material", "type_u", ("batch",)),
    (PACK_MOVE, "FileMaker packaging", "Pack", "packaging", "type_c", ("assembly_order",)),
    (BULK_MOVE, "FileMaker bulk", "Bulk", "bulk_product", "type_c", ("batch", "assembly_order")),
    (FP_MOVE, "FileMaker finished products", "FP", "finished_product", "type_c",
     ("assembly_order",)),
)
# (view column, FileMaker column) of a ledger line's quantities
FM_QUANTITIES = (("on_hand_change", "amtonhand_c"), ("used", "amtactual"),
                 ("received", "amtreceived"), ("produced", "amtproduced"),
                 ("adjusted", "amtadjusted"), ("committed", "amtcommitted"),
                 ("allocated", "amtallocated"))
FM_MOVE_PROPS = ("datecreated", "units", "idlab", "adjustmentreason", "auditcreator",
                 *(p for _c, p in FM_QUANTITIES))

QTY_DOC = "as the source states it, in the item's unit (FileMaker states no unit on most lines)"


def _orders(rd: Reader) -> tuple[dict[str, Rec], dict[str, Thing], dict[str, Rec], dict[str, Thing]]:
    """The batches and assembly orders a move names, with their clusters."""
    def make():
        batches = rd.records("Batch", ("batch_code", "batch_number"), include_empty=True)
        aos = rd.records("AssemblyOrder", ("code", "ao_code", "mo_code"), include_empty=True)
        return (batches, {r.object_id: t for t in rd.clusters("Batch", batches) for r in t.members},
                aos, {r.object_id: t for t in rd.clusters("AssemblyOrder", aos)
                      for r in t.members})
    return rd.memo("stock_orders", make)


NO_ORDER = {"order_reference": None, "batch_handle": None, "assembly_order_handle": None}


def _order(row: Row, rd: Reader, links: Mapping[str, Mapping[str, tuple[str, str]]],
           oid: str) -> None:
    """``order_reference`` and the one of ``batch_handle`` / ``assembly_order_handle`` the move
    was for: a FileMaker move names a production batch or an assembly order, each its own
    link (none when it names none, or two)."""
    batches, bthings, aos, athings = _orders(rd)
    found = [(name, got[oid]) for name, got in links.items() if oid in got]
    if len(found) != 1:
        row.values.update(NO_ORDER)
        return
    name, (o_oid, marks) = found[0]
    things, props = ((bthings, ("batch_code", "batch_number")) if name == "batch"
                     else (athings, ("code", "ao_code", "mo_code")))
    order = _thing_of(things, o_oid)
    _join(row, order, marks)
    row.values.update(NO_ORDER)
    if order is None:
        return
    for prop in props:
        if fill(row, order, "order_reference", prop) is not None:
            break
    set_col_handle(row, "batch_handle" if name == "batch" else "assembly_order_handle", order)


HISTORY_COLS = [
    ("moved_date", "date", "the day of the move"),
    ("ledger", "text", "which ledger states it: FileMaker raw materials, FileMaker packaging, "
     "FileMaker bulk, FileMaker finished products, Portal lots or Sage inventory history"),
    ("category", "text", "Raw, Pack, Bulk or FP for FileMaker's ledgers; none for the others"),
    ("movement", "text", "the move as the source names it: FileMaker's type (Received, "
     "Used-Remove from OnHand, Committed, Allocated, Adjustment/Addition, Shipped, Produced, "
     "...), the Portal's transaction type (PUT_AWAY, PICK, ADJUSTMENT, RECEIPT, TRANSFER) or "
     "Sage's transaction type code with its application (OE, PO, IC)"),
    ("item", "text", "the item moved"),
    ("item_code", "text", "its item code"),
    ("product_handle", "text", "the item (join products on handle)"),
    ("lot", "text", "the lot when the source names one: FileMaker's raw lab ID, the bulk lot "
     "(batch code), the Portal lot number"),
    ("on_hand_change", "numeric", "the move's signed effect on stock on hand " + QTY_DOC +
     "; none on a line that moves no stock (an allocation or commitment)"),
    ("used", "numeric", "FileMaker: the quantity used"),
    ("received", "numeric", "FileMaker: the quantity received"),
    ("produced", "numeric", "FileMaker: the finished quantity produced"),
    ("adjusted", "numeric", "FileMaker: the quantity of an adjustment (its sign is "
     "FileMaker's; on_hand_change says which way stock moved)"),
    ("committed", "numeric", "FileMaker: the quantity committed to a batch or order"),
    ("allocated", "numeric", "FileMaker: the quantity allocated to a batch or order"),
    ("unit", "text", "the unit when the source states one (FileMaker raw materials: kg on "
     "29% of lines; the Portal's and Sage's units)"),
    ("order_reference", "text", "the batch code or assembly order code the move was for "
     "(FileMaker), the Portal's reference (type: id), or Sage's document number (a sales "
     "order, purchase order or receipt: no handle, the number only)"),
    ("batch_handle", "text", "the production batch a FileMaker move was for (join batches "
     "on handle); none for a move naming an assembly order, none or two"),
    ("assembly_order_handle", "text", "the assembly order a FileMaker move was for (join "
     "assembly_orders on handle); none for a move naming a batch, none or two"),
    ("bin", "text", "the Portal bin it moved from or in"),
    ("reason", "text", "the adjustment reason (FileMaker) or the note (Portal)"),
    ("recorded_by", "text", "who or which job recorded the move"),
    ("location", "text", "Sage's location code of the move (Sage inventory history only)"),
    ("stock_unit", "text", "Sage's stocking unit of the item (its item master's unit; Sage "
     "inventory history only)"),
    ("on_hand_change_stock_unit", "numeric", "on_hand_change restated in stock_unit with the "
     "item's own Sage unit conversions (Sage inventory history only); NULL when the line's unit "
     "is blank or Sage states no conversion of it for the item: never read as the stocking "
     "unit. Summed per item it is the item's on hand to reconcile with "
     "item_stock_by_location.on_hand"),
]


@view("stock_history", "Every recorded stock movement once, over time: FileMaker's inventory "
      "ledgers of raw materials, packaging, bulk and finished products (receipts, use in "
      "batches and assembly orders, adjustments, shipments, commitments and allocations, "
      "2016 on), the Portal's warehouse lot moves (since 2026-07) and Sage's inventory "
      "history: the day, the item and lot, the move, its signed effect on stock on hand and "
      "the production batch or assembly order it was for. Stock on hand at a day is the sum of on_hand_change up to it "
      "within one ledger; stock_monthly states FileMaker's own month-start counts.",
      HISTORY_COLS,
      reads=(RAW_MOVE, PACK_MOVE, BULK_MOVE, FP_MOVE, LOT_MOVE, PORTAL_LOT, BIN, BULK_LOT,
             SAGE_MOVE, "Product", "Batch", "AssemblyOrder", "ItemUnitOfMeasure"),
      memos=("products", "unit_factors"), version=4, grain=RECORD_GRAIN)
def _stock_history(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    products, pthings = product_things(rd)
    yield from _fm_moves(rd, products, pthings)
    yield from _portal_moves(rd, products, pthings)
    yield from _sage_moves(rd, products, pthings)


def _fm_moves(rd: Reader, products: Mapping[str, Rec],
              pthings: Mapping[str, Thing]) -> Iterator[Row]:
    for type_, ledger, category, item_link, move_prop, order_links in FM_LEDGERS:
        recs = rd.records(type_, (*FM_MOVE_PROPS, move_prop), include_empty=True)
        if not recs:
            continue
        of_item = _one(rd, f"{type_}.{item_link}", recs, products)
        batches, _bt, aos, _at = _orders(rd)
        orders = {name: _one(rd, f"{type_}.{name}", recs,
                             batches if name == "batch" else aos) for name in order_links}
        bulk_lots: dict[str, tuple[str, str]] = {}
        lot_recs: Mapping[str, Rec] = {}
        if type_ == BULK_MOVE:
            lot_recs = rd.records(BULK_LOT, ("lotno",), include_empty=True)
            bulk_lots = _one(rd, f"{type_}.bulk_lot", recs, lot_recs)
        for oid, rec in recs.items():
            line = Thing([rec])
            row = Row(line)
            fill(row, line, "moved_date", "datecreated", to_date)
            row.values["ledger"], row.values["category"] = ledger, category
            fill(row, line, "movement", move_prop)
            p_oid, p_marks = of_item.get(oid, (None, None))
            product = _thing_of(pthings, p_oid)
            _join(row, product, p_marks)
            _product(row, product, "item", "item_code", "product_handle")
            if type_ == BULK_MOVE:
                l_oid, l_marks = bulk_lots.get(oid, (None, None))
                lot = lot_recs.get(l_oid) if l_oid else None
                if lot is not None:
                    lot_thing = Thing([lot])
                    _join(row, lot_thing, l_marks)
                    fill(row, lot_thing, "lot", "lotno")
                else:
                    row.values["lot"] = None
            else:
                fill(row, line, "lot", "idlab")
            for column, prop in FM_QUANTITIES:
                _number(row, line, column, prop)
            fill(row, line, "unit", "units")
            _order(row, rd, orders, oid)
            row.values["bin"] = None
            fill(row, line, "reason", "adjustmentreason")
            fill(row, line, "recorded_by", "auditcreator")
            row.values.update(location=None, stock_unit=None, on_hand_change_stock_unit=None)
            yield row


def _portal_moves(rd: Reader, products: Mapping[str, Rec],
                  pthings: Mapping[str, Thing]) -> Iterator[Row]:
    recs = rd.records(LOT_MOVE, ("created_at", "transaction_type", "quantity", "uom",
                                 "reference_type", "reference_id", "notes", "performed_by"),
                      include_empty=True)
    if not recs:
        return
    lots = rd.records(PORTAL_LOT, ("lot_number",), include_empty=True)
    bins = rd.records(BIN, ("code",), include_empty=True)
    of_lot = _one(rd, f"{LOT_MOVE}.lot", recs, lots)
    of_bin = _one(rd, f"{LOT_MOVE}.bin", recs, bins)
    lot_product = _one(rd, f"{PORTAL_LOT}.product", lots, products)
    for oid, rec in recs.items():
        line = Thing([rec])
        row = Row(line)
        fill(row, line, "moved_date", "created_at", to_date)
        row.values["ledger"], row.values["category"] = "Portal lots", None
        fill(row, line, "movement", "transaction_type")
        l_oid, l_marks = of_lot.get(oid, (None, None))
        lot = Thing([lots[l_oid]]) if l_oid in lots else None
        product = None
        if lot is not None:
            _join(row, lot, l_marks)
            fill(row, lot, "lot", "lot_number")
            p_oid, p_marks = lot_product.get(l_oid, (None, None))
            product = _thing_of(pthings, p_oid)
            _join(row, product, p_marks)
        else:
            row.values["lot"] = None
        _product(row, product, "item", "item_code", "product_handle")
        _number(row, line, "on_hand_change", "quantity")
        for column, _p in FM_QUANTITIES[1:]:
            row.values[column] = None
        fill(row, line, "unit", "uom")
        kind = fill(row, line, "order_reference", "reference_type")
        ref = rec.cell("reference_id")
        if kind and ref is not None and ref.value not in (None, ""):
            row.values["order_reference"] = f"{kind}: {ref.value}"
        row.values.update(batch_handle=None, assembly_order_handle=None)
        b_oid, b_marks = of_bin.get(oid, (None, None))
        if b_oid in bins:
            bin_thing = Thing([bins[b_oid]])
            _join(row, bin_thing, b_marks)
            fill(row, bin_thing, "bin", "code")
        else:
            row.values["bin"] = None
        fill(row, line, "reason", "notes")
        fill(row, line, "recorded_by", "performed_by")
        row.values.update(location=None, stock_unit=None, on_hand_change_stock_unit=None)
        yield row


def _restate(row: Row, line: Thing, product: Thing | None, factors: Mapping) -> None:
    """``stock_unit`` and the move restated in it (``stock.to_stock_unit``), each cited to the
    record it is read from: the item master's unit, the line's own quantity, Sage's conversion."""
    row.values["stock_unit"] = row.values["on_hand_change_stock_unit"] = None
    stocking, ucell, urec = stock_unit(product) if product is not None else (None, None, None)
    if ucell is not None:
        row.read(ucell, "stock_unit", stocking, rec=urec)
        row.read_record(urec.object_id, ucell.handle, column="stock_unit")
    rec = line.rep
    item, unit, qty = rec.cell("itemno"), row.values.get("unit"), row.values.get("on_hand_change")
    got, factor = to_stock_unit(qty, unit, _text(item.value) if item is not None else None,
                                stocking, factors)
    if got is None:
        return
    row.values["on_hand_change_stock_unit"] = got
    row.derive("on_hand_change_stock_unit", row, "on_hand_change")
    if "on_hand_change" in row.cites:
        row.cites["on_hand_change_stock_unit"] = row.cites["on_hand_change"]
    if factor is not None:
        row.read_record(factor[1].object_id, factor[2].handle, column="on_hand_change_stock_unit")


def _sage_moves(rd: Reader, products: Mapping[str, Rec],
                pthings: Mapping[str, Thing]) -> Iterator[Row]:
    recs = rd.records(SAGE_MOVE, ("transdate", "transtype", "app", "quantity", "unit",
                                  "docnum", "audtuser", "itemno", "location"),
                      include_empty=True)
    if not recs:
        return
    factors = unit_factors(rd)
    of_item = _one(rd, f"{SAGE_MOVE}.item", recs, products)
    for oid, rec in recs.items():
        line = Thing([rec])
        row = Row(line)
        fill(row, line, "moved_date", "transdate", to_date)
        row.values["ledger"], row.values["category"] = "Sage inventory history", None
        code = fill(row, line, "movement", "transtype")
        app = rec.cell("app")
        if code and app is not None and app.value not in (None, ""):
            row.values["movement"] = f"{str(app.value).strip()} {code}"
        p_oid, p_marks = of_item.get(oid, (None, None))
        product = _thing_of(pthings, p_oid)
        _join(row, product, p_marks)
        _product(row, product, "item", "item_code", "product_handle")
        row.values["lot"] = None
        _number(row, line, "on_hand_change", "quantity")
        for column, _p in FM_QUANTITIES[1:]:
            row.values[column] = None
        fill(row, line, "unit", "unit")
        fill(row, line, "order_reference", "docnum")
        row.values.update(batch_handle=None, assembly_order_handle=None, bin=None, reason=None)
        fill(row, line, "recorded_by", "audtuser")
        fill(row, line, "location", "location")
        _restate(row, line, product, factors)
        yield row


# FileMaker monthly count: (type, category, link to the item, its link names a supplier item)
FM_MONTHS = (
    (RAW_MONTH, "Raw", "raw_material", False),
    (TRADE_MONTH, "Raw", "supplier_item", True),
    (PACK_MONTH, "Pack", "packaging", False),
    (BULK_MONTH, "Bulk", "bulk_product", False),
    (FP_MONTH, "FP", "finished_product", False),
)
MONTH_QUANTITIES = (("on_hand", "amtonhand_c"), ("allocated", "amtallocated_c"),
                    ("committed", "amtcommitted_c"), ("free", "amtfree_c"),
                    ("on_order", "amtordered_c"), ("expired", "amtexpired_c"),
                    ("received", "amtreceived_c"), ("used", "amtactual_c"),
                    ("adjusted", "amtadjusted_c"), ("produced", "amtproduced_c"))


def _monthly_supplier(row: Row, item: Thing, supplier: Thing | None,
                      marks: str | None) -> None:
    """A per-supplier line's supplier item number and the supplier offering it (each from its
    own record, cited)."""
    fill(row, item, "supplier_item_number", "supplier_item_number")
    if supplier is None:
        return
    _join(row, supplier, marks)
    fill(row, supplier, "supplier", "name")
    set_col_handle(row, "supplier_handle", supplier)


@view("stock_monthly", "FileMaker's month-by-month inventory counts once per item and month, "
      "and per supplier item of a raw material (written on the first of each month by "
      "FileMaker's server script; raw materials, raw materials per supplier item, packaging, "
      "bulk and finished products): what was on hand, allocated, committed, free, on order and "
      "expired that month, and what was received, used, adjusted and produced in it. A raw "
      "material is counted as a whole and once per supplier item: never add the two "
      "(per_supplier_item says which). FileMaker states no unit on the monthly line itself, so "
      "unit carries the linked item's FileMaker/Portal unit (NULL when unstated); its on order "
      "0 states no figure (NULL).",
      [("month", "date", "the month (its first day)"),
       ("category", "text", "Raw, Pack, Bulk or FP"),
       ("per_supplier_item", "boolean", "true: the line counts one supplier's item of a raw "
        "material (FileMaker's inventory_trade); false: the item as a whole"),
       ("item", "text", "the item counted"),
       ("item_code", "text", "its item code"),
       ("product_handle", "text", "the item (join products on handle)"),
       ("supplier", "text", "the supplier of the supplier item a per-supplier line counts "
        "(the supplier item's offered_by); empty on an item's whole count"),
       ("supplier_handle", "text", "that supplier (join suppliers on handle)"),
       ("supplier_item_number", "text", "the supplier item's own number, when it states one"),
       *((c, "numeric", f"FileMaker's {c.replace('_', ' ')} quantity of the month, in unit")
         for c, _p in MONTH_QUANTITIES),
       ("unit", "text", "the item's FileMaker/Portal unit of measure (KG for raw/bulk, EA for "
        "packaging/finished goods; NULL when unstated or non-Sage copies disagree)"),
       ("status", "text", "FileMaker's status of the line (Available, Conflict, ...)")],
      reads=(RAW_MONTH, TRADE_MONTH, PACK_MONTH, BULK_MONTH, FP_MONTH, "SupplierItem", "Product",
             "Supplier"),
      memos=("products", "suppliers"), version=4,
      grain=("month", "category", "product_handle", "supplier_handle", "supplier_item_number"))
def _stock_monthly(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    from operating.pg.business_views_stock import fill_item_unit
    products, pthings = product_things(rd)
    items: dict[str, Rec] = {}
    item_supplier: dict[str, tuple[str, str]] = {}
    sthings: dict[str, Thing] = {}
    for type_, category, item_link, via_supplier in FM_MONTHS:
        recs = rd.records(type_, ("dateinventory", "status_c",
                                  *(p for _c, p in MONTH_QUANTITIES)), include_empty=True)
        if not recs:
            continue
        of_supplier_item: dict[str, tuple[str, str]] = {}
        if via_supplier:
            if not items:
                items = rd.records("SupplierItem", ("supplier_item_number",),
                                   include_empty=True)
            of_supplier_item = _one(rd, f"{type_}.{item_link}", recs, items)
            counted = {i: items[i] for i, _ in of_supplier_item.values() if i in items}
            item_product = _one(rd, "SupplierItem.for_item", counted, products)
            srecs, sthings = supplier_things(rd)
            item_supplier = _one(rd, "SupplierItem.offered_by", counted, srecs)
            of_item = {oid: item_product[s] for oid, (s, _m) in of_supplier_item.items()
                       if s in item_product}
        else:
            of_item = _one(rd, f"{type_}.{item_link}", recs, products)
        for oid, rec in recs.items():
            line = Thing([rec])
            row = Row(line)
            fill(row, line, "month", "dateinventory", to_date)
            row.values["category"], row.values["per_supplier_item"] = category, via_supplier
            row.values.update(supplier=None, supplier_handle=None, supplier_item_number=None)
            p_oid, p_marks = of_item.get(oid, (None, None))
            product = _thing_of(pthings, p_oid)
            _join(row, product, p_marks)
            s_oid, s_marks = of_supplier_item.get(oid, (None, None))
            if s_oid in items:
                item = Thing([items[s_oid]])
                _join(row, item, s_marks)
                sup_oid, sup_marks = item_supplier.get(s_oid, (None, None))
                _monthly_supplier(row, item, _thing_of(sthings, sup_oid), sup_marks)
            _product(row, product, "item", "item_code", "product_handle")
            for column, prop in MONTH_QUANTITIES:
                _number(row, line, column, prop)
            fill_item_unit(row, product, "unit", sage=False)
            fill(row, line, "status", "status_c")
            yield row


@view("lot_stock", "Every Portal warehouse lot once, as the Portal holds it now (its "
      "warehouse module, filled from Sage and FileMaker since 2026-07): the lot, its product, "
      "the bin, quantity on hand, available and reserved in its unit, status, ownership, "
      "supplier lot, batch and expiry.",
      [("lot", "text", "the lot number"),
       ("item", "text", "the product of the lot"),
       ("item_code", "text", "its item code"),
       ("product_handle", "text", "the product (join products on handle)"),
       ("bin", "text", "the bin the lot is in, when placed"),
       ("on_hand", "numeric", "quantity on hand, in unit"),
       ("available", "numeric", "quantity available, in unit"),
       ("reserved", "numeric", "quantity reserved, in unit"),
       ("unit", "text", "the lot's unit (ea, cse, kg, ...)"),
       ("status", "text", "the lot's status (RELEASED, QUARANTINE, ...)"),
       ("ownership", "text", "whose stock it is (PETRA, ...)"),
       ("supplier_lot", "text", "the supplier's lot number, when stated"),
       ("batch_number", "text", "the batch number, when stated"),
       ("expiry_date", "date", "the expiry date, when stated (a date over 30 years away is a \"does not "
        "expire\" placeholder and reads as none)"),
       ("received_date", "date", "the day it was received, when stated"),
       ("last_changed_date", "date", "the day the Portal last changed the lot")],
      reads=(PORTAL_LOT, BIN, "Product"), memos=("products",), version=3, grain=("lot",))
def _lot_stock(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    recs = rd.records(PORTAL_LOT, ("lot_number", "quantity_on_hand", "quantity_available",
                                   "quantity_reserved", "uom", "status", "ownership",
                                   "supplier_lot_number", "batch_number", "expiry_date",
                                   "received_date", "updated_at"), include_empty=True)
    if not recs:
        return
    products, pthings = product_things(rd)
    bins = rd.records(BIN, ("code",), include_empty=True)
    of_product = _one(rd, f"{PORTAL_LOT}.product", recs, products)
    of_bin = _one(rd, f"{PORTAL_LOT}.bin", recs, bins)
    for oid, rec in recs.items():
        lot = Thing([rec])
        row = Row(lot)
        fill(row, lot, "lot", "lot_number")
        p_oid, p_marks = of_product.get(oid, (None, None))
        product = _thing_of(pthings, p_oid)
        _join(row, product, p_marks)
        _product(row, product, "item", "item_code", "product_handle")
        b_oid, b_marks = of_bin.get(oid, (None, None))
        if b_oid in bins:
            bin_thing = Thing([bins[b_oid]])
            _join(row, bin_thing, b_marks)
            fill(row, bin_thing, "bin", "code")
        else:
            row.values["bin"] = None
        for column, prop in (("on_hand", "quantity_on_hand"), ("available", "quantity_available"),
                             ("reserved", "quantity_reserved")):
            _number(row, lot, column, prop)
        for column, prop in (("unit", "uom"), ("status", "status"), ("ownership", "ownership"),
                             ("supplier_lot", "supplier_lot_number"),
                             ("batch_number", "batch_number")):
            fill(row, lot, column, prop)
        for column, prop in (("expiry_date", "expiry_date"), ("received_date", "received_date"),
                             ("last_changed_date", "updated_at")):
            fill(row, lot, column, prop, to_date)
        if expiry_is_placeholder(row.values.get("expiry_date"), as_of):
            row.values["expiry_date"] = None     # a "does not expire" date is no expiry
        yield row


SAGE_STOCK_NUMBERS: Sequence[tuple[str, str, str]] = (
    ("on_hand", "qtyonhand", "quantity on hand at the location"),
    ("on_order", "qtyonorder", "quantity on purchase orders for the location"),
    ("on_sales_orders", "qtysalordr", "quantity on sales orders from the location"),
    ("committed", "qtycommit", "quantity committed: NULL (Sage's field is a default 0 on "
     "every location here, never filled: a declared blank)"),
    ("standard_unit_cost", "stdcost", "the standard unit cost (supply-cost marking; Sage's "
     "home currency, per costing unit); NULL where Sage states 0, its unset default"),
    ("recent_unit_cost", "recentcost", "the most recent unit cost (supply-cost marking)"),
    ("last_unit_cost", "lastcost", "the last unit cost (supply-cost marking)"),
    ("total_cost", "totalcost", "the total cost of the stock at the location (finance-marked: "
     "an inventory value)"),
)


# the money columns of an item location: Sage states them in its home currency
# (``business_views_contract.CURRENCIES``); a standard cost of 0 is no cost (``BLANKS``)
SAGE_COSTS = frozenset({"standard_unit_cost", "recent_unit_cost", "last_unit_cost",
                        "total_cost"})


@view("item_stock_by_location", "Every Sage item at each Sage location once (Sage's item "
      "location records: where finished-goods stock is counted): quantity on hand, on order, "
      "on sales orders and committed, the last receipt, shipment and use dates, and the unit, "
      "recent, last and standard costs there (their currency is inferred: Sage's home currency, "
      "see cost_currency_basis).",
      [("item", "text", "the item"),
       ("item_code", "text", "its item code"),
       ("product_handle", "text", "the item (join products on handle)"),
       ("location", "text", "the Sage location code (11 manufacturing, 15 distribution, ...)"),
       *((c, "money" if c in SAGE_COSTS else "numeric", d) for c, _p, d in SAGE_STOCK_NUMBERS),
       ("unit", "text", "the stocking unit on_hand, on_order, on_sales_orders and committed are "
        "in (Sage's item master unit)"),
       ("cost_unit", "text", "the unit the costs are per"),
       ("cost_currency_basis", "text", "inferred_home_currency when the cost currencies are "
        "inferred, not stated: the Sage item location record has no currency field, so the "
        "currency is Sage's home currency as its invoice lines state their cost; NULL when no "
        "cost is stated"),
       ("changed_date", "date", "the day Sage last changed this record: the day the quantities "
        "are stated as of"),
       ("last_receipt_date", "date", "the day of the last receipt"),
       ("last_shipment_date", "date", "the day of the last shipment"),
       ("last_used_date", "date", "the day the item was last used")],
      reads=(SAGE_STOCK, "Product"), memos=("products",), version=4,
      grain=("item_code", "location"))
def _item_stock_by_location(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    recs = rd.records(SAGE_STOCK, ("location", "costunit", "lastrcptdt", "lastshipdt",
                                   "lastused", "audtdate", *(p for _c, p, _d in SAGE_STOCK_NUMBERS)),
                      include_empty=True)
    if not recs:
        return
    products, pthings = product_things(rd)
    of_item = _one(rd, f"{SAGE_STOCK}.item", recs, products)
    for oid, rec in recs.items():
        stock = Thing([rec])
        row = Row(stock)
        p_oid, p_marks = of_item.get(oid, (None, None))
        product = _thing_of(pthings, p_oid)
        _join(row, product, p_marks)
        _product(row, product, "item", "item_code", "product_handle")
        fill(row, stock, "location", "location")
        row.values["cost_currency_basis"] = None
        for column, prop, _d in SAGE_STOCK_NUMBERS:
            if column in SAGE_COSTS:
                cell, crec = pick(stock, prop)
                money(row, column, cell, crec)
                rule = inferred_currency(crec.binding, cell) if crec is not None else None
                if rule is not None and row.values.get(column + "_currency"):
                    row.values["cost_currency_basis"] = rule.basis
            else:
                _number(row, stock, column, prop)
        fill(row, stock, "cost_unit", "costunit")
        stocking, ucell, urec = stock_unit(product) if product is not None else (None, None, None)
        row.read(ucell, "unit", stocking, rec=urec)
        if urec is not None:
            row.read_record(urec.object_id, ucell.handle, column="unit")
        fill(row, stock, "changed_date", "audtdate", to_date)
        for column, prop in (("last_receipt_date", "lastrcptdt"),
                             ("last_shipment_date", "lastshipdt"), ("last_used_date", "lastused")):
            fill(row, stock, column, prop, to_date)
        yield row


__all__ = ("RAW_MOVE", "PACK_MOVE", "BULK_MOVE", "FP_MOVE", "LOT_MOVE", "PORTAL_LOT", "SAGE_MOVE",
           "SAGE_STOCK")
