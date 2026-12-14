"""The production and QC business views over the Portal relations served since 2026-12-04:
what each batch weighed of every raw material (with the lab-ID lot, supplier lot and
supplier), the formulation versions of every bulk product and their ingredient lines (each
line beside the previous version's), the material-supplier specs QC tests a received lot
against, and the R&D formula/sample records.

Registered by ``operating.pg.business_views`` after the chain views (import
``business_views``, never this module first). The rows are read from the generated row
types (``Rel*``, storage) and the curated links between them
(``ontology/schema/domains/production_quality.json``); the same rules as every view hold:
one row per real thing, each value cited to the record it came from, the door decides who
reads a row or a column (a finance-marked cost column reads NULL for a reader without it),
and a text the source wrote as ``NaN`` is no value (``business_views.MISSING_TEXT``). The
batch's own 24 h QC readings join the ``batches`` view (``BatchSheet``), not a view here."""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from decimal import Decimal
from typing import Any, Iterator, Mapping, Sequence

from operating.pg.business_views import (
    Reader, Rec, Row, Thing, _text, fill, fill_item_name, pick, to_date, to_decimal, view)
from operating.pg.business_views_contract import RECORD_GRAIN
from operating.pg.business_views_links import set_col_handle
from operating.pg.business_views_supply import (
    FM_FORMULA, FM_LINE, FORMULATION, product_things, supplier_things)

MATERIAL = "RelPublicAppBatchRecordMaterial"
LAB_LOT = "RelPublicInventoryLabTest"
SPEC = "RelPublicRawsupp"
INGREDIENT = "RelPublicAppFormulationIngredient"
RD_FORMULA = FM_FORMULA   # every FileMaker formula (public.bulk_formula serves 1,000 of them)
# a FileMaker bulk card's final formula (bulk_product.finalformula = formula.id)
FINAL_FORMULA_LINK = "Product.final_formula"
FM_FORMULA_PREFIX = "fm-form-"   # app_formulation external_id of a FileMaker formula's copy


def _one(rd: Reader, link: str, ends: Mapping[str, Rec], targets: Mapping[str, Any]
         ) -> dict[str, tuple[str, str]]:
    """from id -> (to id, link markings) where the link names exactly one held target; a
    record linked to two is left unlinked (never one picked)."""
    out = {}
    for oid, got in rd.linked(link, ends, targets).items():
        if len({to for to, _ in got}) == 1:
            out[oid] = got[0]
    return out


def _thing_of(things: Mapping[str, Thing], oid: str | None) -> Thing | None:
    return things.get(oid) if oid else None


def _join(row: Row, thing: Thing | None, marks: str | None) -> None:
    """``thing`` was read into ``row`` through a link with ``marks``."""
    if thing is None:
        return
    row.add_thing(thing)
    if marks:
        row.marks.add(marks)


def _product(row: Row, thing: Thing | None, name_col: str, code_col: str,
             handle_col: str) -> None:
    if thing is None:
        for col in (name_col, code_col, handle_col):
            row.values[col] = None
        return
    for rec in thing.members:
        row.read_record(rec.object_id, "*")
    fill_item_name(row, thing, name_col)
    if fill(row, thing, code_col, "code") is None:
        fill(row, thing, code_col, "erp_code")
    set_col_handle(row, handle_col, thing)


def _number(row: Row, thing: Thing, column: str, prop: str) -> Decimal | None:
    row.contest(column, thing, prop)
    cell, rec = pick(thing, prop)
    value = to_decimal(cell.value) if cell is not None else None
    row.read(cell if value is not None else None, column, value, rec=rec)
    return value


def _supplier_of_lot(rd: Reader, lots: Mapping[str, Rec]
                     ) -> tuple[dict[str, tuple[str, str]], dict[str, tuple[str, str]],
                                dict[str, Thing], dict[str, Thing]]:
    """lab lot -> supplier item, supplier item -> supplier, and the things of both."""
    items = rd.records("SupplierItem", ("supplier_item_number",), include_empty=True)
    item_things = {r.object_id: Thing([r]) for r in items.values()}
    lot_item = _one(rd, f"{LAB_LOT}.supplier_item", lots, items)
    srecs, sthings = supplier_things(rd)
    item_supplier = _one(rd, "SupplierItem.offered_by",
                         {i: items[i] for i, _ in lot_item.values() if i in items}, srecs)
    return lot_item, item_supplier, item_things, sthings


# --------------------------------------------------------------------------- batch materials

MATERIAL_PROPS = ("qty_theoretical", "qty_actual", "lab_id", "lot_number", "lot_in_system",
                  "created_at")
LAB_LOT_PROPS = ("idlab", "lotno", "status_c", "expdate_c", "lasttestdate")


@view("batch_materials", "Every raw-material line of every batch record once (Portal batch "
      "records): which material the batch weighed, planned (theoretical) and actual quantity "
      "and their difference, the PLX lab ID written on the line and, through that lab ID's "
      "received-lot record, the supplier's lot number and the supplier. Join batches on "
      "batch_handle = batches.handle (its 24 h QC readings), products on material_handle.",
      [("batch_code", "text", "the batch's code (batches.batch_code)"),
       ("batch_handle", "text", "the batch (join batches on handle)"),
       ("made_date", "date", "the day the batch was made (batches.realized_date)"),
       ("material", "text", "raw material name"),
       ("material_code", "text", "raw material item code"),
       ("material_handle", "text", "the raw material (join products on handle)"),
       ("planned_quantity", "numeric", "theoretical quantity the formula asks for, in kg "
        "(inferred from linked raw materials and batch totals)"),
       ("actual_quantity", "numeric", "quantity actually weighed, in kg"),
       ("variance", "numeric", "actual_quantity - planned_quantity, in kg (empty when either is)"),
       ("lab_id", "text", "the PLX lab ID written on the line, as written (a few lines carry "
        "a supplier lot or N/A there instead)"),
       ("lab_lot_found", "boolean", "true when lab_id names exactly one received-lot record "
        "(its supplier lot and supplier fill the next columns); false otherwise"),
       ("supplier_lot", "text", "the supplier's lot number of that lab ID's received lot"),
       ("lab_lot_status", "text", "that lot's inventory status as FileMaker states it"),
       ("lab_lot_expiry", "date", "that lot's expiry date"),
       ("supplier", "text", "the supplier the lot was received from (its supplier item's "
        "supplier)"),
       ("supplier_handle", "text", "the supplier (join suppliers on handle)")],
      reads=(MATERIAL, "Batch", LAB_LOT, "SupplierItem", "Supplier", "Product"),
      memos=("products", "suppliers"), version=5, head="batches", grain=RECORD_GRAIN)
def _batch_materials(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    lines = rd.records(MATERIAL, MATERIAL_PROPS, include_empty=True)
    if not lines:
        return
    batches = rd.records("Batch", ("batch_code", "batch_number", "realized_date"),
                         include_empty=True)
    batch_things = {r.object_id: t for t in rd.clusters("Batch", batches) for r in t.members}
    products, pthings = product_things(rd)
    lots = rd.records(LAB_LOT, LAB_LOT_PROPS, include_empty=True)
    lot_item, item_supplier, item_things, sthings = _supplier_of_lot(rd, lots)
    of_batch = _one(rd, f"{MATERIAL}.batch", lines, batches)
    of_material = _one(rd, f"{MATERIAL}.material", lines, products)
    of_lot = _one(rd, f"{MATERIAL}.lab_lot", lines, lots)
    for oid, rec in lines.items():
        line = Thing([rec])
        row = Row(line)
        b_oid, b_marks = of_batch.get(oid, (None, None))
        batch = _thing_of(batch_things, b_oid)
        _join(row, batch, b_marks)
        if batch is not None:
            if fill(row, batch, "batch_code", "batch_code") is None:
                fill(row, batch, "batch_code", "batch_number")
            fill(row, batch, "made_date", "realized_date", to_date)
            set_col_handle(row, "batch_handle", batch)
        else:
            row.values.update(batch_code=None, made_date=None, batch_handle=None)
        m_oid, m_marks = of_material.get(oid, (None, None))
        material = _thing_of(pthings, m_oid)
        _join(row, material, m_marks)
        _product(row, material, "material", "material_code", "material_handle")
        planned = _number(row, line, "planned_quantity", "qty_theoretical")
        actual = _number(row, line, "actual_quantity", "qty_actual")
        row.values["variance"] = actual - planned if planned is not None and actual is not None else None
        if row.values["variance"] is not None:
            row.cites["variance"] = row.cites["actual_quantity"]
            row.derive("variance", row, "planned_quantity")
            row.derive("variance", row, "actual_quantity")
        fill(row, line, "lab_id", "lab_id")
        l_oid, l_marks = of_lot.get(oid, (None, None))
        lot = Thing([lots[l_oid]]) if l_oid in lots else None
        row.values["lab_lot_found"] = lot is not None
        if lot is not None:
            _join(row, lot, l_marks)
            fill(row, lot, "supplier_lot", "lotno")
            fill(row, lot, "lab_lot_status", "status_c")
            fill(row, lot, "lab_lot_expiry", "expdate_c", to_date)
        else:
            row.values.update(supplier_lot=None, lab_lot_status=None, lab_lot_expiry=None)
        i_oid, i_marks = lot_item.get(l_oid, (None, None)) if l_oid else (None, None)
        s_oid, s_marks = item_supplier.get(i_oid, (None, None)) if i_oid else (None, None)
        supplier = _thing_of(sthings, s_oid)
        if supplier is not None:
            _join(row, item_things.get(i_oid), i_marks)
            _join(row, supplier, s_marks)
            fill(row, supplier, "supplier", "name")
            set_col_handle(row, "supplier_handle", supplier)
        else:
            row.values.update(supplier=None, supplier_handle=None)
        yield row


# --------------------------------------------------------------------------- formulations

FORMULATION_PROPS = ("formula_code", "name", "formula_version", "status", "total_percentage",
                     "external_id", "project_key", "created_at", "is_sub_assembly")
# FileMaker's own formula records (public.formula: every formula id a batch sheet names) and
# their ingredient lines (public.formula_item). The Portal holds a copy of most
# (app_formulation, external_id fm-form-<id>); a FileMaker formula no Portal record copies
# is a formulation version of its own (live 12-05: 405 of 3,725, among them the formula ids
# 3379-3820 the Nov-Dec batches name).
FM_FORMULA_PROPS = ("id", "formulacode", "formulaidno", "status", "sumpercen_c",
                    "audittimestampcreated")
# a line's share: FileMaker's final share (perctfinal_c, a fraction), not the entered one
# (perctentry): measured 12-05 over the 3,719 formulas with lines, the final shares sum to
# 100 % in 3,568 (entered: 3,281) and equal the Portal copy's lines in 2,456 of 3,318
# (entered: 2,205); perctentry is empty on 329 lines, perctfinal_c on 18
FM_SHARE = "perctfinal_c"
FM_LINE_PROPS = (FM_SHARE, "phase", "stepno")
# the version code and status property of each source's formula record
CODE_PROP = {FORMULATION: "formula_code", FM_FORMULA: "formulacode"}
# the status each source writes for a version made final and in use: the Portal APPROVED,
# FileMaker Final (FileMaker's datefinal is "the day the formula was made final"; R&D and
# Revised are not)
APPROVED = {FORMULATION: "APPROVED", FM_FORMULA: "Final"}
HUNDRED = Decimal(100)


def _fm_formula_id(external_id: str | None) -> str | None:
    """The FileMaker formula id of a Portal formulation copied from FileMaker
    (``fm-form-<id>``; the batch sheet's formula_id names the same id), else None."""
    text = _text(external_id)
    if text and text.startswith(FM_FORMULA_PREFIX) and text[len(FM_FORMULA_PREFIX):].isdigit():
        return text[len(FM_FORMULA_PREFIX):]
    return None


def _cell_text(rec: Rec, prop: str) -> str | None:
    cell = rec.cell(prop)
    return _text(cell.value) if cell is not None else None


def _fm_formulas(rd: Reader) -> tuple[dict[str, Rec], dict[str, Rec], dict[str, Rec]]:
    """(the Portal formulation records, the FileMaker formula records no Portal record
    copies, FileMaker id -> the FileMaker formula record a Portal record copies). A
    FileMaker formula the Portal copies is one version, its row the Portal record's (it
    carries ``fm_formula_id``) with the FileMaker record as its other copy: what FileMaker
    states of it (its status: Final where the Portal's copy says DRAFT) is read beside the
    Portal's (``value_copies``), never dropped."""
    def make() -> tuple[dict[str, Rec], dict[str, Rec], dict[str, Rec]]:
        portal = rd.records(FORMULATION, FORMULATION_PROPS, include_empty=True)
        copied = {fm for rec in portal.values()
                  if (fm := _fm_formula_id(_cell_text(rec, "external_id"))) is not None}
        own, twins = {}, {}
        for oid, rec in rd.records(FM_FORMULA, FM_FORMULA_PROPS, include_empty=True).items():
            fm = _cell_text(rec, "id")
            if fm in copied:
                twins.setdefault(fm, rec)
            else:
                own[oid] = rec
        return portal, own, twins
    return rd.memo("fm_formulas", make)


def version_code(rec: Rec) -> str | None:
    """A formulation version's formula number (F-YY-NNNN) as its source writes it."""
    return _cell_text(rec, CODE_PROP[rec.object_type])


def version_approved(rec: Rec) -> bool:
    """True for a version its source states final and in use (``APPROVED``)."""
    return _cell_text(rec, "status") == APPROVED[rec.object_type]


def formulation_versions(rd: Reader) -> dict[str, Any]:
    """Every formulation version once (the Portal's formulations and the FileMaker formulas
    no Portal record copies: ``recs``, record id -> record), their bulk products, and each
    version's previous version: of one bulk product's versions that state ingredient lines,
    ordered by formula number (``F-YY-NNNN``: one fixed version per number, a change takes
    the next number), the one before it, whichever source holds it. A formulation record
    with no line states no formula to compare (live 12-05: the Portal holds a line-less
    DRAFT copy beside each of DVS-5002's FileMaker versions), so it is no one's previous
    version and has none."""
    return rd.memo("formulations", lambda: _formulation_versions(rd))


def _formulation_versions(rd: Reader) -> dict[str, Any]:
    portal, own, _twins = _fm_formulas(rd)
    products, pthings = product_things(rd)
    makes = {**_one(rd, f"{FORMULATION}.bulk_product", portal, products),
             **_one(rd, f"{FM_FORMULA}.bulk_product", own, products)}
    with_lines = {f for ends in rd.linked(f"{INGREDIENT}.formulation", rd.ids(INGREDIENT),
                                          portal).values() for f, _m in ends}
    with_lines |= {f for ends in rd.linked(f"{FM_LINE}.formula", rd.ids(FM_LINE),
                                           own).values() for f, _m in ends}
    recs = {**portal, **own}
    by_product: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for oid, rec in recs.items():
        p_oid = makes.get(oid, (None,))[0]
        code = version_code(rec)
        if p_oid in pthings and code and oid in with_lines:
            by_product[pthings[p_oid].rep.object_id].append((code, oid))
    previous: dict[str, str] = {}
    for versions in by_product.values():
        versions.sort()
        for (code, oid), (prev_code, prev_oid) in zip(versions[1:], versions):
            if code != prev_code:   # one number held twice: neither is the other's prior
                previous[oid] = prev_oid
    return {"recs": recs, "makes": makes, "pthings": pthings, "previous": previous}


def formulations_by_fm_id(rd: Reader) -> dict[str, list[Rec]]:
    """FileMaker formula id -> the formulation version records holding it: the Portal
    records copied from it (``fm-form-<id>``), else the FileMaker formula itself. Reads the
    columns it needs, not ``formulation_versions`` (its product and ingredient-line links
    tripled the batches view's build: 14 s -> 48 s on sb4ec, 12-05)."""
    def make() -> dict[str, list[Rec]]:
        portal, own, _twins = _fm_formulas(rd)
        out: dict[str, list[Rec]] = defaultdict(list)
        for rec in portal.values():
            fm_id = _fm_formula_id(_cell_text(rec, "external_id"))
            if fm_id is not None:
                out[fm_id].append(rec)
        for rec in own.values():
            fm_id = _cell_text(rec, "id")
            if fm_id is not None:
                out[fm_id].append(rec)
        return dict(out)
    return rd.memo("formulations_by_fm_id", make)


def join_batch_formula(rd: Reader, row: Row) -> None:
    """The ``batches`` row's formula columns from its batch sheet's ``formula_id`` (already
    read into ``row``): the one formulation version holding that FileMaker formula id.
    ``formula_link`` says which case holds: linked; formula_not_found (no formulation
    version holds the id); ambiguous (two Portal records carry it: none is picked);
    no_formula_id (the batch states none). The formulation is read for these columns only,
    so a reader the formulation is closed to still reads the batch."""
    fm_id = row.values.get("formula_id")
    recs = formulations_by_fm_id(rd).get(fm_id, []) if fm_id is not None else []
    link = ("no_formula_id" if fm_id is None else "formula_not_found" if not recs
            else "ambiguous" if len(recs) > 1 else "linked")
    row.values.update(formula_code=None, formula_handle=None, formula_link=link)
    for column in ("formula_code", "formula_handle", "formula_link"):
        row.derive(column, row, "formula_id")
    if link != "linked":
        return
    rec = recs[0]
    set_col_handle(row, "formula_handle", Thing([rec]))
    row.read_record(rec.object_id, "*", column="formula_link")
    cell = rec.cell(CODE_PROP[rec.object_type])
    code = _text(cell.value) if cell is not None else None
    if cell is not None and code is not None:
        row.values["formula_code"] = code
        row.cites["formula_code"] = [cell.handle, cell.field_path]
        if cell.marks not in ("", "[]"):
            row.col_marks["formula_code"] = cell.marks
        row.read_record(rec.object_id, rec.handles.get(cell.handle, "*"),
                        column="formula_code")


def _percent(row: Row, thing: Thing, column: str, prop: str, scale: Decimal) -> Decimal | None:
    """A percentage column from ``prop`` times ``scale`` (FileMaker states a share as a
    fraction, 0.8451 = 84.51 %: scale 100; the Portal states the percentage: scale 1)."""
    row.contest(column, thing, prop)
    cell, rec = pick(thing, prop)
    raw = to_decimal(cell.value) if cell is not None else None
    value = raw * scale if raw is not None else None
    row.read(cell if value is not None else None, column, value, rec=rec)
    return value


@view("formulations", "Every formulation version once: the Portal's formulations and the "
      "FileMaker formulas no Portal record copies (source says which; a Portal copy of a "
      "FileMaker formula lists the FileMaker record as its other copy: value_copies holds "
      "what each states, e.g. its status; each formula number "
      "F-YY-NNNN is one fixed version of a bulk product; a change takes a new number, though "
      "FileMaker holds a few numbers on more than one formula record: version_number tells "
      "them apart), with "
      "its bulk product, status, the version before it and the FileMaker formula id batches "
      "name (the batches made to this version: batches.formula_handle = handle). Its "
      "ingredient lines: formulation_ingredients.",
      [("formula_code", "text", "formula number (F-YY-NNNN), one per version"),
       ("name", "text", "formulation name as the Portal states it (FileMaker states none)"),
       ("version_number", "text", "the version number field as stated (the Portal's version; "
        "FileMaker's formula id number): with formula_code, one per row"),
       ("status", "text", "status as the source states it: the Portal DRAFT, APPROVED or "
        "OBSOLETE; FileMaker R&D, Final or Revised"),
       ("source", "text", "Portal (a Portal formulation, a copy of a FileMaker formula when "
        "fm_formula_id is set) or FileMaker (a FileMaker formula no Portal record copies)"),
       ("total_percentage", "numeric", "the sum of its ingredient percentages as stated"),
       ("product", "text", "the bulk product it makes"),
       ("item_code", "text", "that product's item code"),
       ("product_handle", "text", "the bulk product (join products on handle)"),
       ("previous_formula_code", "text", "the version before it of the same bulk product "
        "(the next lower formula number, either source), empty for the first"),
       ("previous_handle", "text", "that version (join formulations on handle)"),
       ("fm_formula_id", "text", "the FileMaker formula id (batches.formula_id), empty for a "
        "formulation made in the Portal"),
       ("project_key", "text", "the R&D project it belongs to, as the Portal states it"),
       ("created_date", "date", "the day the record was made")],
      reads=(FORMULATION, INGREDIENT, FM_FORMULA, FM_LINE, "Product"),
      memos=("products", "formulations"), version=6,
      labels=("formula_code", "item_code", "name"), grain=("formula_code", "version_number"))
def _formulations(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    got = formulation_versions(rd)
    recs, makes, pthings, previous = got["recs"], got["makes"], got["pthings"], got["previous"]
    _portal, _own, twins = _fm_formulas(rd)
    for oid, rec in recs.items():
        # a Portal copy of a FileMaker formula: the row is the Portal record's, the FileMaker
        # record its other copy (source_systems, value_copies)
        twin = (twins.get(_fm_formula_id(_cell_text(rec, "external_id")) or "")
                if rec.object_type == FORMULATION else None)
        thing = Thing([rec, twin] if twin is not None else [rec])
        row = Row(thing)
        if rec.object_type == FM_FORMULA:
            for column, prop in (("formula_code", "formulacode"),
                                 ("version_number", "formulaidno"), ("status", "status"),
                                 ("fm_formula_id", "id")):
                fill(row, thing, column, prop)
            _percent(row, thing, "total_percentage", "sumpercen_c", HUNDRED)
            fill(row, thing, "created_date", "audittimestampcreated", to_date)
            row.values.update(name=None, project_key=None, source="FileMaker")
        else:
            for column, prop in (("formula_code", "formula_code"), ("name", "name"),
                                 ("version_number", "formula_version"), ("status", "status"),
                                 ("project_key", "project_key")):
                fill(row, thing, column, prop)
            _number(row, thing, "total_percentage", "total_percentage")
            fill(row, thing, "created_date", "created_at", to_date)
            fill(row, thing, "fm_formula_id", "external_id", _fm_formula_id)
            row.values["source"] = "Portal"
        p_oid, p_marks = makes.get(oid, (None, None))
        product = _thing_of(pthings, p_oid)
        _join(row, product, p_marks)
        _product(row, product, "product", "item_code", "product_handle")
        prev = previous.get(oid)
        if prev is not None:
            pthing = Thing([recs[prev]])
            row.add_thing(pthing)
            fill(row, pthing, "previous_formula_code", CODE_PROP[recs[prev].object_type])
            set_col_handle(row, "previous_handle", pthing)
        else:
            row.values.update(previous_formula_code=None, previous_handle=None)
        yield row


INGREDIENT_PROPS = ("phase", "percentage", "order_of_addition", "is_active", "sort_order")


def _ingredient_lines(rd: Reader, frecs: Mapping[str, Rec], products: Mapping[str, Any]
                      ) -> list[tuple[Rec, tuple[str, str] | None, tuple[str, str] | None]]:
    """Every ingredient line of a formulation version: (line, (version id, link marks),
    (material id, link marks)). A Portal line names its raw material; a FileMaker line its
    raw material or trade item (``material``) or, for a Bulk line, the semi-bulk it adds
    (``semi_bulk``); a line naming both or neither names no material."""
    out = []
    portal = rd.records(INGREDIENT, INGREDIENT_PROPS, include_empty=True)
    of_formula = _one(rd, f"{INGREDIENT}.formulation", portal, frecs)
    of_material = _one(rd, f"{INGREDIENT}.material", portal, products)
    for oid, rec in portal.items():
        out.append((rec, of_formula.get(oid), of_material.get(oid)))
    own = {oid: rec for oid, rec in frecs.items() if rec.object_type == FM_FORMULA}
    if own:
        fm = rd.records(FM_LINE, FM_LINE_PROPS, include_empty=True)
        fm_formula = _one(rd, f"{FM_LINE}.formula", fm, own)
        fm = {oid: rec for oid, rec in fm.items() if oid in fm_formula}
        raw = _one(rd, f"{FM_LINE}.material", fm, products)
        semi = _one(rd, f"{FM_LINE}.semi_bulk", fm, products)
        for oid, rec in fm.items():
            named = [m for m in (raw.get(oid), semi.get(oid)) if m is not None]
            out.append((rec, fm_formula[oid], named[0] if len(named) == 1 else None))
    return out


@view("formulation_ingredients", "Every ingredient line of every formulation version once "
      "(formulations rows of either source): the raw material, its percentage, phase and "
      "order of addition, and the same material's percentage in the version before "
      "(formulations.previous_handle): change says added (not in the previous version), "
      "changed, same, or first (no previous version). A material the previous version had "
      "and this one dropped is a line of the previous version whose material no line of "
      "this version names.",
      [("formulation_handle", "text", "the version (join formulations on handle)"),
       ("formula_code", "text", "its formula number"),
       ("material", "text", "raw material name (a FileMaker Bulk line: the semi-bulk it adds)"),
       ("material_code", "text", "raw material item code"),
       ("material_handle", "text", "the raw material (join products on handle)"),
       ("percentage", "numeric", "percentage of the formula (FileMaker states its final "
        "share as a fraction: times 100 here, 0.8451 reads 84.51)"),
       ("phase", "text", "the phase it is added in (A, B, ...; OTHER as stated)"),
       ("order_of_addition", "integer", "order of addition as stated (FileMaker: the step "
        "number)"),
       ("active", "boolean", "the line's active flag as the Portal states it (FileMaker "
        "states none)"),
       ("previous_percentage", "numeric", "the same material's percentage in the previous "
        "version (summed when it has several lines there)"),
       ("change", "text", "first, added, changed or same against the previous version")],
      reads=(INGREDIENT, FORMULATION, FM_LINE, FM_FORMULA, "Product"),
      memos=("products", "formulations"), version=6, head="formulations",
      labels=("formula_code",), grain=RECORD_GRAIN)
def _formulation_ingredients(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    got = formulation_versions(rd)
    frecs, previous = got["recs"], got["previous"]
    products, pthings = product_things(rd)
    lines = _ingredient_lines(rd, frecs, products)
    if not lines:
        return
    scale = {INGREDIENT: Decimal(1), FM_LINE: HUNDRED}
    # per version: material -> summed percentage; per version: its lines
    pct: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    lines_of: dict[str, list[str]] = defaultdict(list)
    for rec, of_f, of_m in lines:
        if of_f is None:
            continue
        lines_of[of_f[0]].append(rec.object_id)
        prop = "percentage" if rec.object_type == INGREDIENT else FM_SHARE
        cell = rec.cell(prop)
        value = to_decimal(cell.value) if cell is not None else None
        if of_m is not None and of_m[0] in pthings and value is not None:
            pct[of_f[0]][pthings[of_m[0]].rep.object_id] += value * scale[rec.object_type]
    for rec, of_f, of_m in lines:
        line = Thing([rec])
        row = Row(line)
        f_oid, f_marks = of_f if of_f is not None else (None, None)
        formulation = Thing([frecs[f_oid]]) if f_oid in frecs else None
        _join(row, formulation, f_marks)
        if formulation is not None:
            fill(row, formulation, "formula_code", CODE_PROP[frecs[f_oid].object_type])
            set_col_handle(row, "formulation_handle", formulation)
        else:
            row.values.update(formula_code=None, formulation_handle=None)
        m_oid, m_marks = of_m if of_m is not None else (None, None)
        material = _thing_of(pthings, m_oid)
        _join(row, material, m_marks)
        _product(row, material, "material", "material_code", "material_handle")
        if rec.object_type == FM_LINE:
            _percent(row, line, "percentage", FM_SHARE, HUNDRED)
            fill(row, line, "phase", "phase")
            order = _number(row, line, "order_of_addition", "stepno")
            row.values["active"] = None
        else:
            _number(row, line, "percentage", "percentage")
            fill(row, line, "phase", "phase")
            order = _number(row, line, "order_of_addition", "order_of_addition")
            fill(row, line, "active", "is_active", _flag)
        row.values["order_of_addition"] = int(order) if order is not None and order == int(order) else None
        prev = previous.get(f_oid) if f_oid else None
        mat = pthings[m_oid].rep.object_id if m_oid in pthings else None
        if prev is None or mat is None:
            row.values["previous_percentage"] = None
            row.values["change"] = "first" if f_oid and prev is None else None
        else:
            # the previous version's lines are read for this column: they join its class
            for p_line in lines_of.get(prev, ()):
                row.read_record(p_line, "*", column="previous_percentage")
                row.read_record(p_line, "*", column="change")
            before = pct[prev].get(mat)
            row.values["previous_percentage"] = before
            now = row.values.get("percentage")
            row.values["change"] = ("added" if before is None else
                                    None if now is None else
                                    "same" if pct[f_oid].get(mat) == before else "changed")
        yield row

def _flag(raw: Any) -> bool | None:
    text = (_text(raw) or "").lower()
    return True if text in ("true", "t", "1", "yes") else False if text in (
        "false", "f", "0", "no") else None


# --------------------------------------------------------------------------- material specs

SPEC_COLS = (("appearance_spec", "appearance", "appearance specification"),
             ("ph_spec", "ph", "pH specification"),
             ("specific_gravity_spec", "specificgravity", "specific gravity specification"),
             ("viscosity_spec", "viscosity", "viscosity specification"),
             ("solids_spec", "solidsspec", "solids specification"),
             ("melting_point_spec", "meltingpoint", "melting point specification"),
             ("other_1", "other1", "a further test's name"), ("other_1_spec", "other1spec", "its specification"),
             ("other_2", "other2", "a further test's name"), ("other_2_spec", "other2spec", "its specification"),
             ("other_3", "other3", "a further test's name"), ("other_3_spec", "other3spec", "its specification"),
             ("testing_notes", "testingnotes", "QC testing notes"),
             ("inci_name", "inci_name", "INCI name"), ("trade_name", "tradename", "the supplier's trade name"),
             ("status", "status", "the material-supplier record's status as stated"))


@view("raw_material_specs", "Every raw material as one supplier supplies it once (FileMaker's "
      "material-supplier records, each numbered by its part number: one supplier may supply "
      "one material under two part numbers and trade names) with the specifications QC tests "
      "a received lot of it against: appearance, pH, specific gravity, viscosity, solids, "
      "melting point and up to three further tests, as written, with the INCI and trade names.",
      [("material", "text", "raw material name"),
       ("material_code", "text", "raw material item code"),
       ("material_handle", "text", "the raw material (join products on handle)"),
       ("supplier", "text", "the supplier"),
       ("supplier_handle", "text", "the supplier (join suppliers on handle)"),
       ("part_number", "text", "FileMaker's part number of the material as this supplier "
        "supplies it (with the material and supplier, one per record)"),
       *((c, "text", d) for c, _p, d in SPEC_COLS)],
      reads=(SPEC, "Product", "Supplier"), memos=("products", "suppliers"), version=6,
      grain=("material_handle", "supplier_handle", "part_number"))
def _raw_material_specs(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    recs = rd.records(SPEC, ("part_number", *(p for _c, p, _d in SPEC_COLS)),
                      include_empty=True)
    if not recs:
        return
    products, pthings = product_things(rd)
    srecs, sthings = supplier_things(rd)
    of_material = _one(rd, f"{SPEC}.material", recs, products)
    of_supplier = _one(rd, f"{SPEC}.supplier", recs, srecs)
    for oid, rec in recs.items():
        thing = Thing([rec])
        row = Row(thing)
        m_oid, m_marks = of_material.get(oid, (None, None))
        material = _thing_of(pthings, m_oid)
        _join(row, material, m_marks)
        _product(row, material, "material", "material_code", "material_handle")
        s_oid, s_marks = of_supplier.get(oid, (None, None))
        supplier = _thing_of(sthings, s_oid)
        _join(row, supplier, s_marks)
        if supplier is not None:
            fill(row, supplier, "supplier", "name")
            set_col_handle(row, "supplier_handle", supplier)
        else:
            row.values.update(supplier=None, supplier_handle=None)
        fill(row, thing, "part_number", "part_number")
        for column, prop, _d in SPEC_COLS:
            fill(row, thing, column, prop)
        yield row


# --------------------------------------------------------------------------- R&D samples

RD_COLS = (("formula_code", "formulacode", "formula number as written"),
           ("version_number", "formulaidno", "FileMaker's id number of the formula record: it "
            "tells apart the formula records FileMaker holds under one formula number"),
           ("name", "name", "the record's name"), ("status", "status", "status as stated"),
           ("reason", "reason", "why the formula was made or revised"),
           ("project", "projectdescrp", "the project it was made for"),
           ("notes", "notes", "R&D notes"),
           ("sample_ph", "sampleph", "the sample's pH as read"),
           ("sample_ph_comment", "samplephcomm", "R&D's comment on the sample's pH"),
           ("sample_viscosity", "samplevisc", "the sample's viscosity as read"),
           ("sample_viscosity_comment", "samplevisccomm", "R&D's comment on its viscosity"),
           ("sample_solids", "samplesolids", "the sample's solids"),
           ("sample_solids_comment", "samplesolidscomm", "comment on its solids"),
           ("sample_specific_gravity", "samplesg", "the sample's specific gravity"),
           ("sample_specific_gravity_comment", "samplesgcomm", "comment on its specific gravity"),
           ("sample_appearance", "samplead", "the sample's appearance"),
           ("sample_appearance_comment", "sampleadcomm", "comment on its appearance"),
           ("sample_ph_24h", "sampleph24", "pH 24 h after making the sample"),
           ("sample_viscosity_24h", "samplevisc24", "viscosity 24 h after"),
           ("ph_spec", "phsp", "pH specification set for the formula"),
           ("viscosity_spec", "viscosp", "viscosity specification"),
           ("solids_spec", "solidsp", "solids specification"),
           ("appearance_spec", "apptextsp", "appearance specification"),
           ("fragrance_spec", "fragsp", "fragrance specification"))
RD_DATES = (("sample_date", "datesample", "the day the sample was made"),
            ("revised_date", "daterevised", "the day the formula was last revised"),
            ("final_date", "datefinal", "the day the formula was made final"))


@view("rd_samples", "Every R&D formula and sample record of FileMaker's formulas once: "
      "the formula number, the bulk product, status, why it was made, the sample's "
      "readings (pH, viscosity, solids, specific gravity, appearance, at making and 24 h "
      "after) with R&D's comments on each, the specifications set, and its dates.",
      [("product", "text", "the bulk product"),
       ("item_code", "text", "its item code"),
       ("product_handle", "text", "the bulk product (join products on handle)"),
       *((c, "text", d) for c, _p, d in RD_COLS),
       *((c, "date", d) for c, _p, d in RD_DATES)],
      reads=(RD_FORMULA, "Product"), memos=("products",), version=7,
      grain=("formula_code", "version_number"))
def _rd_samples(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    props = tuple(p for _c, p, _d in RD_COLS) + tuple(p for _c, p, _d in RD_DATES)
    recs = rd.records(RD_FORMULA, props, include_empty=True)
    if not recs:
        return
    products, pthings = product_things(rd)
    of_product = _one(rd, f"{RD_FORMULA}.bulk_product", recs, products)
    for oid, rec in recs.items():
        thing = Thing([rec])
        row = Row(thing)
        p_oid, p_marks = of_product.get(oid, (None, None))
        product = _thing_of(pthings, p_oid)
        _join(row, product, p_marks)
        _product(row, product, "product", "item_code", "product_handle")
        for column, prop, _d in RD_COLS:
            fill(row, thing, column, prop)
        for column, prop, _d in RD_DATES:
            fill(row, thing, column, prop, to_date)
        yield row


# --------------------------------------------------------------------------- finished packs

FINISHED = "RelSilverFinishedProducts"
FINISHED_TEXT = (("code", "code", "FileMaker's finished product code"),
                 ("name", "name", "the finished product's name"),
                 ("erp_code", "erp_code", "the ERP (Sage) item code it carries, as stated"),
                 ("size", "size", "the pack size as written"),
                 ("status", "status", "FileMaker's status of the product"))
FINISHED_NUMBERS = (("units_per_box", "units_per_box", "pieces in one box (NULL: not stated "
                                                       "as a number)"),
                    ("lead_time_days", "lead_time", "FileMaker's lead time in days (NULL: not "
                                                    "stated as a number)"),
                    ("min_inventory", "min_inventory", "the minimum inventory FileMaker sets"))


@view("finished_products", "Every FileMaker finished product once (the Portal's copy of "
      "FileMaker's finished products): its code, name, the ERP (Sage) item code it carries, "
      "pack size, pieces per box, lead time in days, minimum inventory and status, and the "
      "product it is (join products on product_handle). A number FileMaker states as no "
      "number is NULL, never 0. Every row carries its record_class.",
      [*((c, "text", d) for c, _p, d in FINISHED_TEXT),
       *((c, "numeric", d) for c, _p, d in FINISHED_NUMBERS),
       ("min_inventory_unit", "text", "the item's FileMaker/Portal unit of measure for "
        "min_inventory (NULL when unstated or non-Sage copies disagree)"),
       ("product_handle", "text", "the product (join products on handle)")],
      reads=(FINISHED, "Product"), memos=("products",), version=3, classed=True,
      grain=("code",))
def _finished_products(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    from operating.pg.business_views_stock import fill_item_unit
    from operating.pg.record_class import bc_only, classify
    props = tuple(p for _c, p, _d in FINISHED_TEXT) + tuple(p for _c, p, _d in FINISHED_NUMBERS)
    recs = rd.records(FINISHED, props, include_empty=True)
    if not recs:
        return
    products, pthings = product_things(rd)
    of_product = _one(rd, f"{FINISHED}.fm_record", recs, products)
    for oid, rec in recs.items():
        thing = Thing([rec])
        row = Row(thing)
        for column, prop, _d in FINISHED_TEXT:
            fill(row, thing, column, prop)
        for column, prop, _d in FINISHED_NUMBERS:
            _number(row, thing, column, prop)
        p_oid, p_marks = of_product.get(oid, (None, None))
        product = _thing_of(pthings, p_oid)
        _join(row, product, p_marks)
        if product is not None:
            for member in product.members:
                row.read_record(member.object_id, "*")
            set_col_handle(row, "product_handle", product)
            fill_item_unit(row, product, "min_inventory_unit", sage=False)
        else:
            row.values["product_handle"] = None
            row.values["min_inventory_unit"] = None
        classify(row, rd, pilot=bc_only(thing.members), labels=("code", "name", "erp_code"))
        yield row


__all__: Sequence[str] = ("formulation_versions",)
