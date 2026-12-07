"""One definition of stock on hand, of a lot's remaining quantity and of a unit conversion,
for every business view that states them (``stock``, ``products``, ``lots``,
``stock_history``, ``item_stock_by_location``).

What the sources state, measured on the 2026-12-05 mirror and kept as they state it:

* Sage (the system of record for what it holds): ``ic_item_location.qtyonhand`` per location,
  in the item's stocking unit (the Sage item master's ``stockunit``, ``Product.uom`` of the
  Sage copy), last changed on ``audtdate``. Sage's inventory history (``ic_hist``) states each
  move in the unit it was entered in (receipts in each, shipments in case), so a sum over its
  lines is a sum of different units until each line is restated in the stocking unit with the
  item's own unit conversions (``ItemUnitOfMeasure``: Sage ICUNIT, "the only source a
  Workbench unit conversion for that item may cite"). A line whose unit is blank, or that has
  no conversion, is left unconverted (NULL), never read as the stocking unit.
* FileMaker: a month-start count per item (``stock_monthly``), in the item's unit; the latest
  month is the count.
* The Portal warehouse: a quantity per lot (``lot_stock``), filled from Sage and FileMaker
  since 2026-07, in each lot's unit; the lots of an item are added only within one unit.
* Business Central's item card carries an on-hand figure, but BC is the pilot system and is not
  the system of record: on 2026-12-05 it states 0 for 581 of the 816 items Sage holds stock of,
  and the same 0 for every item it never held. A BC figure is therefore never read as stock.

An item no source states has no quantity (NULL), never 0. A negative quantity is kept as
stated and flagged. Units are never mixed: the one unit a source states, else the mix is said
and nothing is added.

A lot's remaining quantity is the net of the FileMaker raw-material ledger's moves of that lab
ID (received +, used -, adjusted by their sign; ``stock_history``), when every move of the lab
ID names the lot's item; the ledger of packaging and bulk lots carries no lab ID, so those lots
state none."""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Iterator, Mapping

from operating.pg import business_views as _bv
from operating.pg.business_views import Cell, Reader, Rec, Row, Thing, _text, to_date, to_decimal
from operating.pg.business_views_production import _one

SAGE_STOCK, SAGE_MOVE, UNIT_TYPE = "RelSageIcItemLocation", "RelSageIcHist", "ItemUnitOfMeasure"
PORTAL_LOT = "RelPublicAppInventoryLot"
RAW_MOVE = "RelPublicInventoryItem"
RAW_MONTH, TRADE_MONTH = "RelPublicInventoryRaw", "RelPublicInventoryTrade"
PACK_MONTH, BULK_MONTH, FP_MONTH = ("RelPublicPackagingInventory", "RelPublicBulkInventory",
                                    "RelPublicFinishedProductInventory")
# FileMaker's count of the item as a whole (not per supplier item): (type, link to the item)
FM_COUNTS = ((RAW_MONTH, "raw_material"), (PACK_MONTH, "packaging"),
             (BULK_MONTH, "bulk_product"), (FP_MONTH, "finished_product"))

STATED, NEGATIVE, MIXED, NOT_STATED = "stated", "negative", "mixed_units", "not_stated"
# reason codes said in words by ``unjudged_words.SENTENCES``
NO_SOURCE, NEGATIVE_AS_STATED, UNITS_DIFFER, UNIT_NOT_STATED = (
    "no_source_states_stock", "negative_as_stated", "units_differ", "unit_not_stated")

# An expiry further than this from the day is not a shelf life: the source's "does not expire"
# date. Measured on the 2026-12-05 mirror: three distinct far dates, all in 2099 (2099-01-01 on
# 76 lots, two others on one each); every other expiry is on or before 2035-11-30 and the
# longest receipt-to-expiry on a real lot is 10.5 years. A rule from the data alone does not
# hold: "a date many lots share" misses the two single 2099 dates, and a gap in the sorted dates
# misjudges a store of few lots (one real expiry after a quiet year reads as a placeholder). So
# one bound is kept, at about three times the longest real shelf life.
EXPIRY_HORIZON_YEARS = 30


def unit_of(raw: object) -> str | None:
    """A unit as the item reads it: trimmed, upper case (None when blank)."""
    text = _text(raw)
    return text.upper() if text else None


def _qty(cell: Cell | None) -> Decimal | None:
    if cell is None:
        return None
    return to_decimal(cell.num if cell.num is not None else cell.value)


# --------------------------------------------------------------------------- units

def _is_sage_origin(cell: Cell, rec: Rec) -> bool:
    """Whether ``cell`` or ``rec`` originated from Sage (including Portal ETL copies of Sage
    items whose ``uom`` carries Sage's ``stockunit``, e.g. ``gold_etl_from_sage``)."""
    from operating.source_precedence import ORIGIN
    if cell.lineage and ORIGIN.get(cell.lineage) == "sage_bronze":
        return True
    return any(ORIGIN.get(lin) == "sage_bronze" for lin in rec.lineages)


def _unit_matches(thing: Thing, *, sage: bool) -> list[tuple[str, Cell, Rec]]:
    """Every (unit, cell, record) stated on ``thing``'s copies from Sage (``sage=True``) or
    from non-Sage, non-BC systems (``sage=False``: Portal/FileMaker; BC is pilot and Portal
    ETL copies of Sage items are excluded so Sage ``stockunit`` never overrides FM/Portal)."""
    out: list[tuple[str, Cell, Rec]] = []
    for rec in thing.members:
        sys_ = _bv.system_of(rec.binding)
        if sage:
            if sys_ != "sage":
                continue
        elif sys_ in ("sage", "bc"):
            continue
        cell = rec.cell("uom")
        if cell is None:
            continue
        if not sage and _is_sage_origin(cell, rec):
            continue
        unit = unit_of(cell.value)
        if unit:
            out.append((unit, cell, rec))
    return out


def _one_unit(matches: list[tuple[str, Cell, Rec]]) -> tuple[str | None, Cell | None, Rec | None]:
    if not matches or len({u for u, _c, _r in matches}) != 1:
        return None, None, None
    return matches[0]


def stock_unit(thing: Thing) -> tuple[str | None, Cell | None, Rec | None]:
    """The stocking unit Sage's item master states for the item (``Product.uom`` of its Sage
    copy), with the cell it was read from. None when Sage copies disagree on the unit."""
    return _one_unit(_unit_matches(thing, sage=True))


def fm_unit(thing: Thing) -> tuple[str | None, Cell | None, Rec | None]:
    """The unit of measure a FileMaker/Portal view uses for the item (``Product.uom`` of
    non-Sage copies, never a Sage copy whose stocking unit can be cases while FileMaker counts
    each/kg). None when non-Sage copies disagree on the unit."""
    return _one_unit(_unit_matches(thing, sage=False))


def fill_item_unit(row: Row, thing: Thing | None, column: str, *, sage: bool) -> str | None:
    """Fill ``column`` on ``row`` from ``thing``'s Sage (``sage=True``) or FileMaker/Portal
    (``sage=False``) ``uom`` copies, unioning cell markings across every inspected copy (even
    when copies disagree, so restricted copies never leak a conflict signal). Sets None when
    no copy states one or copies disagree."""
    if thing is None:
        row.values[column] = None
        return None
    matches = _unit_matches(thing, sage=sage)
    if not matches:
        row.values[column] = None
        return None
    unit, cell, rec = _one_unit(matches)
    if unit is None or cell is None or rec is None:
        row.values[column] = None
        for _u, mcell, mrec in matches:
            row.mark(column, mcell.marks)
            row.used(mrec, mcell)
        return None
    row.read(cell, column, unit, rec=rec)
    for _u, mcell, mrec in matches[1:]:
        row.mark(column, mcell.marks)
        row.used(mrec, mcell)
    return unit


def unit_factors(rd: Reader) -> dict[tuple[str, str], tuple[Decimal, Rec, Cell] | None]:
    """(Sage item number, unit) -> (stocking units in one of that unit, its record, its cell).
    A pair Sage states twice with two conversions is None: never one picked."""
    def make() -> dict[tuple[str, str], tuple[Decimal, Rec, Cell] | None]:
        out: dict[tuple[str, str], tuple[Decimal, Rec, Cell] | None] = {}
        for rec in rd.records(UNIT_TYPE, ("item_number", "unit", "conversion")).values():
            item_cell, unit_cell, conv_cell = rec.cell("item_number"), rec.cell("unit"), \
                rec.cell("conversion")
            item = _text(item_cell.value) if item_cell is not None else None
            unit = unit_of(unit_cell.value) if unit_cell is not None else None
            conv = _qty(conv_cell)
            if not item or not unit or conv_cell is None or conv is None or conv <= 0:
                continue
            key = (item, unit)
            if key in out and (out[key] is None or out[key][0] != conv):
                out[key] = None
            else:
                out[key] = (conv, rec, conv_cell)
        return out
    return rd.memo("unit_factors", make)


def to_stock_unit(quantity: Decimal | None, unit: object, item_number: str | None,
                  stocking: str | None, factors: Mapping[tuple[str, str], object]
                  ) -> tuple[Decimal | None, tuple[Decimal, Rec, Cell] | None]:
    """``quantity`` stated in ``unit`` as stocking units, and the conversion used (None for a
    quantity already in the stocking unit); (None, None) when the unit is blank, the item has
    no stocking unit or Sage states no one conversion for the pair."""
    given = unit_of(unit)
    if quantity is None or given is None or stocking is None:
        return None, None
    if given == stocking:
        return quantity, None
    got = factors.get((item_number or "", given))
    return (quantity * got[0], got) if got else (None, None)


# --------------------------------------------------------------------------- stock on hand

@dataclass
class Statement:
    """What one source states of an item's stock on hand."""
    source: str                                  # sage | filemaker | portal
    value: Decimal | None                        # None: its lots state different units
    unit: str | None
    as_of: dt.date | None                        # the source's own day for the figure
    lines: list[tuple[Rec, Cell, str | None]]    # every record the figure is added from
    as_of_cell: tuple[Rec, Cell] | None = None
    unit_cell: tuple[Rec, Cell] | None = None
    units: tuple[str, ...] = ()                  # the units of a mixed statement

    @property
    def status(self) -> str:
        if self.value is None:
            return MIXED
        return NEGATIVE if self.value < 0 else STATED

    @property
    def reason(self) -> str | None:
        if self.value is None:
            return UNITS_DIFFER
        if self.value < 0:
            return NEGATIVE_AS_STATED
        return None if self.unit else UNIT_NOT_STATED


def _by_thing(rd: Reader, type_: str, link: str, props: tuple[str, ...], products: Mapping,
              pthings: Mapping[str, Thing]) -> Iterator[tuple[Thing, Rec, str | None]]:
    """Every record of ``type_`` with the one item it names (a record naming none or two is
    left out: never one picked)."""
    recs = rd.records(type_, props, include_empty=True)
    if not recs:
        return
    of_item = _one(rd, f"{type_}.{link}", recs, products)
    for oid in sorted(recs):
        p_oid, marks = of_item.get(oid, (None, None))
        thing = pthings.get(p_oid) if p_oid else None
        if thing is not None:
            yield thing, recs[oid], marks


def _latest(rec_day: list[tuple[dt.date | None, Rec, Cell | None]]) -> dt.date | None:
    days = [d for d, _r, _c in rec_day if d is not None]
    return max(days) if days else None


def _sage(rd: Reader, products: Mapping, pthings: Mapping[str, Thing]) -> dict[str, Statement]:
    groups: dict[str, list[tuple[Thing, Rec, str | None]]] = defaultdict(list)
    for thing, rec, marks in _by_thing(rd, SAGE_STOCK, "item", ("qtyonhand", "audtdate"),
                                       products, pthings):
        groups[thing.rep.object_id].append((thing, rec, marks))
    out: dict[str, Statement] = {}
    for key, group in groups.items():
        thing = group[0][0]
        lines, days, total = [], [], Decimal(0)
        for _t, rec, marks in group:
            cell = rec.cell("qtyonhand")
            qty = _qty(cell)
            if qty is None or cell is None:
                lines = []
                break
            total += qty
            lines.append((rec, cell, marks))
            day_cell = rec.cell("audtdate")
            days.append((to_date(day_cell.value) if day_cell is not None else None, rec, day_cell))
        if not lines:
            continue          # a location states no readable quantity: the item's sum is not stated
        unit, ucell, urec = stock_unit(thing)
        best = max((d for d in days if d[0] is not None), key=lambda d: (d[0], d[1].object_id),
                   default=None)
        out[key] = Statement("sage", total, unit, _latest(days), lines,
                             (best[1], best[2]) if best else None,
                             (urec, ucell) if ucell is not None else None)
    return out


def _filemaker(rd: Reader, products: Mapping, pthings: Mapping[str, Thing]) -> dict[str, Statement]:
    latest: dict[str, tuple[dt.date, list[tuple[Thing, Rec, str | None]]]] = {}
    for type_, link in FM_COUNTS:
        for thing, rec, marks in _by_thing(rd, type_, link, ("dateinventory", "amtonhand_c"),
                                           products, pthings):
            day_cell = rec.cell("dateinventory")
            day = to_date(day_cell.value) if day_cell is not None else None
            if day is None:
                continue
            held = latest.get(thing.rep.object_id)
            if held is None or day > held[0]:
                latest[thing.rep.object_id] = (day, [(thing, rec, marks)])
            elif day == held[0]:
                held[1].append((thing, rec, marks))
    out: dict[str, Statement] = {}
    for key, (day, group) in latest.items():
        thing = group[0][0]
        values = {_qty(rec.cell("amtonhand_c")) for _t, rec, _m in group}
        if len(values) != 1 or None in values:
            continue          # the month's line states none, or two lines differ: not stated
        rec, marks = group[0][1], group[0][2]
        cell = rec.cell("amtonhand_c")
        uom_cell = next(((r.cell("uom"), r) for r in thing.members
                         if r.cell("uom") is not None and unit_of(r.cell("uom").value)), None)
        out[key] = Statement(
            "filemaker", values.pop(), unit_of(uom_cell[0].value) if uom_cell else None, day,
            [(rec, cell, marks)], (rec, rec.cell("dateinventory")),
            (uom_cell[1], uom_cell[0]) if uom_cell else None)
    return out


def _portal(rd: Reader, products: Mapping, pthings: Mapping[str, Thing]) -> dict[str, Statement]:
    groups: dict[str, list[tuple[Thing, Rec, str | None]]] = defaultdict(list)
    for thing, rec, marks in _by_thing(rd, PORTAL_LOT, "product",
                                       ("quantity_on_hand", "uom", "updated_at"),
                                       products, pthings):
        groups[thing.rep.object_id].append((thing, rec, marks))
    out: dict[str, Statement] = {}
    for key, group in groups.items():
        per_unit: dict[str | None, Decimal] = defaultdict(Decimal)
        lines, days = [], []
        for _t, rec, marks in group:
            cell = rec.cell("quantity_on_hand")
            qty = _qty(cell)
            if qty is None or cell is None:
                lines = []
                break
            unit_cell = rec.cell("uom")
            per_unit[unit_of(unit_cell.value) if unit_cell is not None else None] += qty
            lines.append((rec, cell, marks))
            day_cell = rec.cell("updated_at")
            days.append((to_date(day_cell.value) if day_cell is not None else None, rec, day_cell))
        if not lines:
            continue
        best = max((d for d in days if d[0] is not None), key=lambda d: (d[0], d[1].object_id),
                   default=None)
        units = tuple(sorted(u or "no unit" for u in per_unit))
        one = len(per_unit) == 1
        out[key] = Statement("portal", next(iter(per_unit.values())) if one else None,
                             next(iter(per_unit)) if one else None, _latest(days), lines,
                             (best[1], best[2]) if best else None, None, units)
    return out


# the order the sources speak in: Sage (the system of record for what it holds), then
# FileMaker (which the Portal's warehouse is filled from), then the Portal's lots
SOURCES = (_sage, _filemaker, _portal)


def stock_statements(rd: Reader) -> dict[str, Statement]:
    """Product thing (its representative record id) -> the one statement of its stock on hand:
    the first source in ``SOURCES`` that states it. An item no source states is absent."""
    def make() -> dict[str, Statement]:
        from operating.pg.business_views_supply import product_things
        products, pthings = product_things(rd)
        out: dict[str, Statement] = {}
        for source in SOURCES:
            for key, statement in source(rd, products, pthings).items():
                out.setdefault(key, statement)
        return out
    return rd.memo("stock_statements", make)


def fill_on_hand(row: Row, statement: Statement | None, *, full: bool = True) -> None:
    """``on_hand`` and ``on_hand_unit`` of ``row`` from the item's statement; ``full`` also
    the source, its own day for the figure, the state and its reason. Every record the figure
    is added from is cited (the first by its cell, the others into the column's permission)."""
    if statement is None:
        row.values["on_hand"] = row.values["on_hand_unit"] = None
        if full:
            row.values.update(stock_source=None, as_of=None, status=NOT_STATED,
                              status_reason=NO_SOURCE)
        return
    value = statement.value
    for i, (rec, cell, marks) in enumerate(statement.lines):
        if i == 0 and value is not None:
            row.read(cell, "on_hand", value, rec=rec)
        row.read_record(rec.object_id, cell.handle, column="on_hand")   # in the lineage
        if marks:
            row.col_link_marks["on_hand"].add(marks)
    if value is None:
        row.values["on_hand"] = None
    unit = statement.unit if value is not None else (
        "mixed: " + ", ".join(statement.units))
    if statement.unit_cell is not None and value is not None:
        row.read(statement.unit_cell[1], "on_hand_unit", unit, rec=statement.unit_cell[0])
        row.read_record(statement.unit_cell[0].object_id, statement.unit_cell[1].handle,
                        column="on_hand_unit")
    else:
        row.values["on_hand_unit"] = unit
        row.derive("on_hand_unit", row, "on_hand")
    if not full:
        return
    row.values["stock_source"] = statement.source
    row.derive("stock_source", row, "on_hand")
    if statement.as_of_cell is not None and statement.as_of is not None:
        row.read(statement.as_of_cell[1], "as_of", statement.as_of, rec=statement.as_of_cell[0])
        row.read_record(statement.as_of_cell[0].object_id, statement.as_of_cell[1].handle,
                        column="as_of")
    else:
        row.values["as_of"] = statement.as_of
    row.values["status"], row.values["status_reason"] = statement.status, statement.reason
    # the state and its reason are read from the quantity (its sign, its being stated) and
    # the reason from the unit: a reader who may not read those cells may not learn them here
    row.derive("status", row, "on_hand")
    row.derive("status_reason", row, "on_hand")
    row.derive("status_reason", row, "on_hand_unit")


# --------------------------------------------------------------------------- lots

@dataclass
class LotLedger:
    """The raw-material ledger's moves of one lab ID that name one item."""
    total: Decimal = field(default_factory=lambda: Decimal(0))
    units: set[str] = field(default_factory=set)
    unstated: int = 0       # moves that state no unit: in the item's own unit
    lines: list[tuple[Rec, Cell]] = field(default_factory=list)


def lot_ledgers(rd: Reader) -> dict[tuple[str, str | None], LotLedger]:
    """(lab ID, the item's representative record id) -> the net of its ledger moves. A move
    naming no single item is held under item ``None``: a lot whose lab ID has one is
    incomplete and states no remaining quantity."""
    def make() -> dict[tuple[str, str | None], LotLedger]:
        from operating.pg.business_views_supply import product_things
        products, pthings = product_things(rd)
        recs = rd.records(RAW_MOVE, ("idlab", "amtonhand_c", "units"))
        of_item = _one(rd, f"{RAW_MOVE}.raw_material", recs, products)
        out: dict[tuple[str, str | None], LotLedger] = {}
        for oid in sorted(recs):
            rec = recs[oid]
            lab_cell, qty_cell = rec.cell("idlab"), rec.cell("amtonhand_c")
            lab = _text(lab_cell.value) if lab_cell is not None else None
            qty = _qty(qty_cell)
            if not lab or qty is None or qty_cell is None:
                continue
            p_oid = of_item.get(oid, (None, None))[0]
            thing = pthings.get(p_oid) if p_oid else None
            ledger = out.setdefault((lab, thing.rep.object_id if thing else None), LotLedger())
            ledger.total += qty
            unit_cell = rec.cell("units")
            unit = unit_of(unit_cell.value) if unit_cell is not None else None
            if unit:
                ledger.units.add(unit)
            else:
                ledger.unstated += 1
            ledger.lines.append((rec, qty_cell))
        return out
    return rd.memo("lot_ledgers", make)


def fill_remaining(row: Row, ledgers: Mapping[tuple[str, str | None], LotLedger],
                   lab_id: str | None, product: Thing | None) -> Decimal | None:
    """``remaining_quantity`` and its unit for a lot with a lab ID and an item. None (and said
    by the column being empty) when no ledger move names the lab ID, one names no single item,
    or the moves state different units."""
    row.values["remaining_quantity"] = row.values["remaining_unit"] = None
    if not lab_id or product is None or (lab_id, None) in ledgers:
        return None
    ledger = ledgers.get((lab_id, product.rep.object_id))
    if ledger is None:
        return None
    units = set(ledger.units)
    if ledger.unstated:
        item = next((unit_of(r.cell("uom").value) for r in product.members
                     if r.cell("uom") is not None and unit_of(r.cell("uom").value)), None)
        if item:
            units.add(item)
    if len(units) > 1:
        return None
    for i, (rec, cell) in enumerate(ledger.lines):
        if i == 0:
            row.read(cell, "remaining_quantity", ledger.total, rec=rec)
        row.read_record(rec.object_id, cell.handle, column="remaining_quantity")
    row.values["remaining_unit"] = next(iter(units)) if units else None
    row.derive("remaining_unit", row, "remaining_quantity")
    return ledger.total


# lot status: one word from QC and what is left (the words of ``lots.status``). The state is
# stored without the date: whether a released lot is past its expiry is judged when it is read
# (``record_lists.LOT_STATE_SQL``, one statement for every reader), never fixed at build day.
LOT_REJECTED, LOT_ON_HOLD, LOT_CONSUMED, LOT_EXPIRED, LOT_RELEASED = (
    "rejected", "on_hold", "consumed", "expired", "released")
FINISHED_QUANTITY_REMAINS, EXPIRY_BEFORE_RECEIPT, EXPIRY_PLACEHOLDER, QC_UNKNOWN = (
    "finished_quantity_remains", "expiry_before_receipt", "expiry_placeholder",
    "qc_status_unknown")
# FileMaker's own enumeration of ``Lot.qc_status``, as it stands on the 2026-12-05 mirror
# (Finished 5,803, Released 1,644, Expired 150, Quarantine 46, Rejected 16; 1,287 lots state
# none). A word not listed is said unknown (``QC_UNKNOWN``), never read by a fragment of it.
QC_WORDS = {"rejected": LOT_REJECTED, "quarantine": LOT_ON_HOLD, "finished": LOT_CONSUMED,
            "expired": LOT_EXPIRED, "released": LOT_RELEASED}


def qc_word(qc: str | None) -> str:
    return (qc or "").strip().lower()


def expiry_is_placeholder(expiry: dt.date | None, as_of: dt.date) -> bool:
    """An expiry beyond ``EXPIRY_HORIZON_YEARS`` of the day: not a date anyone stated as a
    shelf life, read as none."""
    try:
        horizon = as_of.replace(year=as_of.year + EXPIRY_HORIZON_YEARS)
    except ValueError:
        horizon = as_of + dt.timedelta(days=365 * EXPIRY_HORIZON_YEARS)
    return expiry is not None and expiry > horizon


def lot_status(qc: str | None, remaining: Decimal | None) -> str | None:
    """The lot's stored state. A lot QC rejects, then one QC holds (quarantine), are those
    whatever else is true; then one with nothing left (the ledger's remaining quantity, else
    QC's own "finished"); else what QC states (expired, released). None when QC states
    nothing or a word outside ``QC_WORDS``. Whether a released lot has passed its expiry is
    not decided here (read time)."""
    state = QC_WORDS.get(qc_word(qc))
    if state in (LOT_REJECTED, LOT_ON_HOLD):
        return state
    if remaining is not None and remaining <= 0:
        return LOT_CONSUMED
    return state


def lot_reason(qc: str | None, expiry: dt.date | None, received: dt.date | None,
               remaining: Decimal | None, placeholder: bool) -> str | None:
    """The data conflict or gap behind a lot's state, if any (one code, the first of: a QC
    word not in ``QC_WORDS``; QC says finished while the ledger shows quantity; an expiry
    before the receipt; an expiry placeholder read as none)."""
    word = qc_word(qc)
    if word and word not in QC_WORDS:
        return QC_UNKNOWN
    if QC_WORDS.get(word) == LOT_CONSUMED and remaining is not None and remaining > 0:
        return FINISHED_QUANTITY_REMAINS
    if expiry is not None and received is not None and expiry < received:
        return EXPIRY_BEFORE_RECEIPT
    return EXPIRY_PLACEHOLDER if placeholder else None
