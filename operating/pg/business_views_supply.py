"""The business views of products, batches, stock and purchasing (suppliers, purchase
orders and lines, supplier documents and balances): the second half of
``operating.pg.business_views``, which imports this module once its own helpers are defined
(import ``business_views``, never this module first). Same rules as there: one row per real
thing, plain columns, currency beside every amount, system of record resolved."""

from __future__ import annotations

import datetime as dt
import logging
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field as dc_field
from decimal import Decimal
from typing import Any, Iterable, Iterator, Mapping, Sequence

from operating.pg.record_class import CLASS_INHERIT, bc_only, classify, pilot_binding
from operating.pg.business_views import (
    CATEGORY_DOC, Cell, MERGE_RULES_DOC, doc_type_doc, PARTY_MERGE, Reader, Rec, Row, Thing, _rep_handle, _text,
    aging_bucket, binding_rank, cents, fill, fill_category, handle_col, money, money_of, name_linked,
    party_codes, party_handle, pick, to_currency, to_date, to_decimal,
    numbers_copy, unique_things, view)
from operating.pg import business_views as _bv
from operating.pg import party_keys, payee_class
from operating.pg.business_views_supply_pricing import (
    MIGRATED_UNVERIFIED, cell_dec, line_money, origin_price, settle_total)
from operating.pg.business_views_links import (
    build_unique_index, extract_ref_tokens, norm_upper, resolve_solid_then_lead,
    set_col_handle, set_col_handles, single_linked_with_marks,
)

log = logging.getLogger(__name__)

# the product merge rule lives in its own module; its names stay readable here
from operating.pg.business_views_product_merge import (  # noqa: E402,F401
    FM_BULK_ID_BINDINGS, _fm_bulk_id, product_clusters)


# --------------------------------------------------------------------------- products

PRODUCT_PROPS = ("code", "erp_code", "name", "product_type", "bc_item_type", "item_category",
                 "uom", "bc_base_uom", "is_active", "blocked", "bc_unit_cost",
                 "bc_unit_price", "quantity_on_hand")


def product_things(rd: Reader) -> tuple[dict[str, Rec], dict[str, Thing]]:
    def make() -> tuple[dict[str, Rec], dict[str, Thing]]:
        recs = rd.records("Product", PRODUCT_PROPS)
        return recs, {r.object_id: t for t in product_clusters(rd, recs) for r in t.members}
    return rd.memo("products", make)


def _product_row(thing: Thing) -> Row:
    row = Row(thing)
    _bv.fill_item_name(row, thing, "name", "hint")
    if fill(row, thing, "item_code", "code") is None:
        fill(row, thing, "item_code", "erp_code")
    if fill(row, thing, "item_type", "product_type") is None:
        fill(row, thing, "item_type", "bc_item_type")
    fill_category(row, thing)
    return row


def _on_hand(row: Row, thing: Thing) -> Rec | None:
    """``on_hand`` and its unit from the first copy stating a readable quantity; returns the
    source record stating it (or None when unstated)."""
    cell, rec = pick(thing, "quantity_on_hand")
    amount = to_decimal(cell.num if cell is not None and cell.num is not None else
                        cell.value if cell is not None else None)
    if amount is None:
        row.values["on_hand"] = row.values["on_hand_unit"] = None
        return None
    row.read(cell, "on_hand", amount, rec=rec)
    unit = _text(cell.unit)
    if unit is not None:
        row.read(cell, "on_hand_unit", unit.upper(), rec=rec)
    else:
        row.values["on_hand_unit"] = None
    return rec


PRODUCT_COLS = [
    ("name", "text", "item name (without FileMaker's trailing hint)"),
    ("hint", "text", "FileMaker's hint on the item's name (a trade or common name), as written"),
    ("item_code", "text", "item code"),
    ("item_type", "text", "item type (BULK, FINAL_PRODUCT, RAW_MATERIAL, ...; BC: Inventory)"),
    ("category", "text", "item category: " + CATEGORY_DOC),
    ("uom", "text", "unit of measure"),
    ("active", "text", "Portal active flag"), ("blocked", "text", "blocked flag"),
    ("unit_cost", "money", "unit cost (BC)"), ("unit_price", "money", "unit price (BC)"),
    ("on_hand", "numeric", "quantity on hand, all locations (BC)"),
    ("on_hand_unit", "text", "unit of on_hand"),
    ("current_formula_code", "text", "a bulk's approved formula version (the highest formula "
     "number its source states approved: Portal APPROVED, FileMaker Final; join formulations "
     "on formula_code), empty when none is approved"),
    ("latest_formula_code", "text", "its highest formula number, whatever its status"),
    ("formula_versions", "integer", "how many formula versions it has (formulations rows)"),
    ("batches_made", "integer", "batches made of it (batches rows with a realized date)"),
    ("last_made_date", "date", "the day its last batch was made"),
    ("last_batch_code", "text", "that batch's code"),
    ("last_quality_status", "text", "that batch's QC status as stated"),
    ("ph_24h_min", "numeric", "lowest 24 h pH of its made batches (readings that are numbers)"),
    ("ph_24h_max", "numeric", "highest 24 h pH of its made batches"),
    ("viscosity_24h_min", "numeric", "lowest 24 h viscosity of its made batches"),
    ("viscosity_24h_max", "numeric", "highest 24 h viscosity of its made batches"),
    ("spec_suppliers", "integer", "a raw material's material-supplier spec rows "
     "(raw_material_specs on material_handle = handle)"),
    ("received_lots", "integer", "lots of it received (the lots view's rows: lots on "
     "product_handle = handle)"),
    ("lots_on_hold", "integer", "of those, the ones QC holds or quarantines (lots.on_hold)"),
    ("customers", "integer", "customers who ordered it (sales orders with a line of it)"),
    ("orders", "integer", "sales orders with a line of it"),
    ("open_orders", "integer", "of those, the open ones (the one sales-order status rule: "
     "sales_orders.status = 'open')"),
    ("last_order_date", "date", "the latest order date of those orders"),
    ("supply_cost_per_kg", "money", "the system cost per kg of its preferred supplier item "
     "(else of its only one); read only by a reader the cost's marking allows")]


@view("products", "Every item once (Portal, FileMaker, Sage and BC copies of one item joined "
      "by identity links; merged_by in the lineage names the rule): finished goods, bulk, "
      "raw materials and packaging, with what the business knows of each: its formula "
      "versions, the batches made of it and their 24 h QC range, its raw-material specs, "
      "its received lots, the customers and orders it is on, and its supply cost.",
      PRODUCT_COLS,
      reads=("Product", "Batch", "BatchSheet", "RelPublicAppFormulation",
             "RelPublicAppFormulationIngredient", "RelPublicFormula", "RelPublicFormulaItem",
             "RelPublicRawsupp", "Lot", "SalesOrder", "SalesOrderLine", "SupplierItem"),
      memos=("products", "formulations", "batch_rows", "lots", "sales_orders"), version=5)
def _products(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    from operating.pg import business_views_product_facts as pf
    _recs, things = product_things(rd)
    facts = pf.product_facts(rd, as_of, things)
    for thing in unique_things(things):
        row = _product_row(thing)
        if fill(row, thing, "uom", "uom") is None:
            fill(row, thing, "uom", "bc_base_uom")
        fill(row, thing, "active", "is_active")
        fill(row, thing, "blocked", "blocked")
        money_of(row, thing, "unit_cost", "bc_unit_cost")
        money_of(row, thing, "unit_price", "bc_unit_price")
        _on_hand(row, thing)
        pf.fill_row(row, thing, facts)
        yield row


# --------------------------------------------------------------------------- batches

BATCH_PROPS = ("batch_code", "lot_number", "batch_number", "status", "quality_status",
               "scheduled_date", "realized_date", "released_at", "planned_quantity",
               "produced_quantity", "production_line", "po_number", "order_list", "tested_by",
               "checked_by", "qc_ph_24h", "qc_viscosity_24h", "qc_tpc_yeast", "item_code",
               "product_code")
BATCH_PRODUCT_LINK = "Batch.makes_bulk"
BATCH_SO_LINK = "Batch.for_sales_order"
BATCH_ALLOC_LINK = "BatchAllocation.allocates"
BATCH_ALLOC_SOL_LINK = "BatchAllocation.for_order_line"
BATCH_SCHEDULE_LINKS = ("BatchSchedule.for_batch", "BatchSchedule.for_batch_record")
BATCH_SCHEDULE_PRODUCT_LINK = "BatchSchedule.for_bulk_product"
QC_COLS = (("qc_ph_24h", "pH after 24 h"), ("qc_viscosity_24h", "viscosity after 24 h"),
           ("qc_tpc_yeast", "total plate count / yeast and mould result"))
# the rest of the batch sheet (BatchSheet: one per batch row, the same FileMaker and Portal
# rows; ontology/schema/domains/production_quality.json), read as the batch's own columns
SHEET_COLS = (("qc_specific_gravity_24h", "specific gravity after 24 h"),
              ("qc_appearance_24h", "appearance after 24 h (Conform, ...)"),
              ("qc_solids_24h", "solids after 24 h"),
              ("qc_fragrance_24h", "fragrance after 24 h (Conform, ...)"),
              ("qc_tpc_yeast_24h", "total plate count / yeast and mould of the 24 h sample"),
              ("qc_active_24h", "actives check of the 24 h sample"),
              ("qc_record_reference", "the QC paper record the 24 h readings were taken on "
               "(form and page), as QC wrote it"),
              ("formula_id", "the FileMaker formula (version) id the batch was made to "
               "(join formulations on fm_formula_id)"))
BATCH_SHEET_LINK = "BatchSheet.sheet_of"
FORMULATION = "RelPublicAppFormulation"   # the Portal's formulations (the production views')
FM_FORMULA = "RelPublicFormula"   # FileMaker's formulas (public.formula)
FM_LINE = "RelPublicFormulaItem"   # their ingredient lines (public.formula_item)


def hold_of(status: str | None) -> bool | None:
    """True for a QC status that holds the batch (On-Hold, hold, quarantine), False for a
    released one, None for anything else (unknown, never guessed)."""
    word = re.sub(r"[^a-z]", "", (status or "").lower())
    if not word:
        return None
    if "hold" in word or "quarantin" in word:
        return True
    if word.startswith("release"):
        return False
    return None


@view("batches", "Every production batch once (Portal and FileMaker copies of one batch "
      "joined): its lot, the bulk product it makes, production status and dates, QC status "
      "(on_hold: QC holds it) and the 24 h QC readings as recorded.",
      [("batch_code", "text", "batch code"), ("lot_number", "text", "lot number"),
       ("product", "text", "the bulk product it makes"),
       ("item_code", "text", "that product's item code"),
       ("status", "text", "production status as the Portal states it (Allocated ... Realized)"),
       ("quality_status", "text", "QC status as stated (On-Hold, Released, ...)"),
       ("on_hold", "boolean", "from quality_status: true when it says hold or quarantine, "
        "false when it says released, empty for any other word"),
       ("scheduled_date", "date", "scheduled production date"),
       ("realized_date", "date", "the day it was made"),
       ("released_date", "date", "the day QC released it"),
       ("planned_quantity", "numeric", "planned quantity"),
       ("planned_quantity_unit", "text", "unit of planned_quantity"),
       ("produced_quantity", "numeric", "produced quantity"),
       ("produced_quantity_unit", "text", "unit of produced_quantity"),
       ("production_line", "text", "production line or pot"),
       ("po_number", "text", "customer PO it is made for"),
       ("order_list", "text", "sales orders linked to this batch"),
       *((c, "text", d) for c, d in QC_COLS),
       *((c, "text", d) for c, d in SHEET_COLS),
       ("tested_by", "text", "who tested it"), ("checked_by", "text", "who checked it"),
       ("formula_code", "text", "the formula number (F-YY-NNNN) of the formulation version "
        "formula_id names (formulations.formula_code), empty unless formula_link = linked"),
       ("formula_handle", "text", "that version (join formulations on handle; its lines: "
        "formulation_ingredients.formulation_handle)"),
       ("formula_link", "text", "linked; formula_not_found (formula_id names a formula no "
        "formulation version holds); ambiguous (two carry it); no_formula_id (none stated)"),
       ("product_handle", "text", "canonical product handle (join products on handle)"),
       ("order_handles", "list", "handles of linked sales orders (join sales_orders on handle = ANY(order_handles))")],
      reads=("Batch", "BatchSchedule", "BatchAllocation", "SalesOrderLine", "SalesOrder", "Product",
             "BatchSheet", FORMULATION, FM_FORMULA),
      memos=("products", "formulations_by_fm_id"), version=7)
def _batches(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    from operating.pg.business_views_production import join_batch_formula  # imports this one
    recs = rd.records("Batch", BATCH_PROPS)
    products, pthings = product_things(rd)
    prod_by_code = build_unique_index(unique_things(pthings), ("code", "erp_code"), min_len=2)
    makes = rd.linked(BATCH_PRODUCT_LINK, recs, products)
    sched_recs = rd.records("BatchSchedule", ())
    sched_to_prod = rd.linked(BATCH_SCHEDULE_PRODUCT_LINK, sched_recs, products) if sched_recs else {}
    batch_scheds: dict[str, list[tuple[str, str]]] = defaultdict(list)
    if sched_recs:
        for link_type in BATCH_SCHEDULE_LINKS:
            for sched_oid, ends in rd.linked(link_type, sched_recs, recs).items():
                if sched_oid not in sched_to_prod:
                    continue
                for batch_oid, bmarks in ends:
                    batch_scheds[batch_oid].append((sched_oid, bmarks))

    so_recs = rd.records("SalesOrder", ("order_number", "sage_order_number", "bc_number", "customer_po"))
    so_things = rd.clusters("SalesOrder", so_recs) if so_recs else []
    so_by_id = {r.object_id: t for t in so_things for r in t.members}
    so_by_num = build_unique_index(
        so_things, ("order_number", "sage_order_number", "bc_number"), min_len=4, require_digit=True)
    so_by_cpo = build_unique_index(so_things, ("customer_po",), min_len=5, require_digit=True)
    batch_to_so = rd.linked(BATCH_SO_LINK, recs, so_recs) if so_recs else {}
    sheet_recs = rd.records("BatchSheet", tuple(c for c, _d in SHEET_COLS), include_empty=True)
    sheets_of: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for sheet_oid, ends in rd.linked(BATCH_SHEET_LINK, sheet_recs, recs).items():
        for batch_oid, smarks in ends:
            sheets_of[batch_oid].append((sheet_oid, smarks))

    # BatchAllocation -> Batch and BatchAllocation -> SalesOrderLine -> SalesOrder
    alloc_orders: dict[str, list[tuple[Thing, set[str], list[str]]]] = defaultdict(list)
    if so_recs:
        alloc_ids = rd.ids("BatchAllocation")
        if alloc_ids:
            alloc_to_batch = rd.linked(BATCH_ALLOC_LINK, alloc_ids, recs)
            if alloc_to_batch:
                sol_ids = rd.ids("SalesOrderLine")
                alloc_to_sol = rd.linked(BATCH_ALLOC_SOL_LINK, alloc_to_batch, sol_ids) if sol_ids else {}
                sol_to_so = rd.linked("SalesOrderLine.line_of",
                                      {sid for ends in alloc_to_sol.values() for sid, _ in ends},
                                      so_recs) if alloc_to_sol else {}
                for alloc_oid, b_ends in alloc_to_batch.items():
                    sol_ends = alloc_to_sol.get(alloc_oid, ())
                    for sol_oid, m_sol in sol_ends:
                        for so_oid, m_so in sol_to_so.get(sol_oid, ()):
                            so_t = so_by_id.get(so_oid)
                            if so_t is None:
                                continue
                            for b_oid, m_b in b_ends:
                                alloc_orders[b_oid].append(
                                    (so_t, {m for m in (m_b, m_sol, m_so) if m}, [alloc_oid, sol_oid]))

    for thing in rd.clusters("Batch", recs):
        row = Row(thing)
        if fill(row, thing, "batch_code", "batch_code") is None:
            fill(row, thing, "batch_code", "batch_number")
        fill(row, thing, "lot_number", "lot_number")
        all_ends = [e for r in thing.members for e in makes.get(r.object_id, ())]
        # FileMaker (portal.fm_batch) is the system of record for bulk formulas: when an old
        # Portal ETL copy (portal.app_batch_record) links to an unmerged or wrong stub product,
        # the FileMaker batch's makes_bulk link still identifies the bulk product.
        fm_ends = [e for r in thing.members if r.binding == "portal.fm_batch"
                   for e in makes.get(r.object_id, ())]
        product = name_linked(row, all_ends, pthings, "product", of_record=fm_ends)
        if product is None and batch_scheds:
            sched_links = [e for r in thing.members for e in batch_scheds.get(r.object_id, ())]
            prod_ends: list[tuple[str, str]] = []
            used_scheds: list[Rec] = []
            used_bmarks: list[str] = []
            for sched_oid, bmarks in sched_links:
                pends = sched_to_prod.get(sched_oid, ())
                if pends:
                    used_scheds.append(sched_recs[sched_oid])
                    used_bmarks.append(bmarks)
                    prod_ends.extend(pends)
            product = name_linked(row, prod_ends, pthings, "product")
            if product is not None:
                for srec in used_scheds:
                    row.add_thing(Thing([srec]))
                    row.read_record(srec.object_id, "*")
                    row.marks.update(srec.handles.values())
                for bmarks in used_bmarks:
                    row.marks.add(bmarks)
        prod_uom = None
        if product is not None:
            for m in product.members:
                row.read_record(m.object_id, "*")
            set_col_handle(row, "product_handle", product)
            if fill(row, product, "item_code", "code") is None:
                fill(row, product, "item_code", "erp_code")
            uom_cell, _ = pick(product, "uom")
            if uom_cell is None:
                uom_cell, _ = pick(product, "bc_base_uom")
            prod_uom = _text(uom_cell.value) if uom_cell is not None else None
        else:
            if fill(row, thing, "item_code", "item_code") is None:
                fill(row, thing, "item_code", "product_code")
            cand_prod = prod_by_code.get(norm_upper(row.values.get("item_code")))
            if set_col_handle(row, "product_handle", cand_prod) is not None:
                row.derive("product_handle", row, "item_code")
        fill(row, thing, "status", "status")
        quality = fill(row, thing, "quality_status", "quality_status")
        row.values["on_hold"] = hold_of(quality)
        if "quality_status" in row.cites:
            row.cites["on_hold"] = row.cites["quality_status"]
            if "quality_status" in row.col_marks:
                row.col_marks["on_hold"] = row.col_marks["quality_status"]
        fill(row, thing, "scheduled_date", "scheduled_date", to_date)
        fill(row, thing, "realized_date", "realized_date", to_date)
        fill(row, thing, "released_date", "released_at", to_date)
        for column in ("planned_quantity", "produced_quantity"):
            cell, rec = pick(thing, column)
            val = to_decimal(cell.num if cell is not None and cell.num is not None
                             else (cell.value if cell is not None else None))
            if val is not None and cell is not None:
                row.read(cell, column, val, rec=rec)
                unit = _text(cell.unit) or prod_uom
                if unit:
                    row.read(cell, f"{column}_unit", unit, rec=rec)
                else:
                    row.values[f"{column}_unit"] = None
            else:
                row.read(None, column)
                row.values[f"{column}_unit"] = None
        for column in ("production_line", "po_number", "order_list", "tested_by", "checked_by",
                       *(c for c, _d in QC_COLS)):
            fill(row, thing, column, column)
        # each copy's sheet in the copies' order: the copy that speaks for the batch's
        # other QC columns speaks for these
        sheet_ends = [e for m in thing.members for e in sheets_of.get(m.object_id, ())]
        sheet = Thing([sheet_recs[o] for o, _m in sheet_ends])
        if sheet.members:
            row.add_thing(sheet)
            row.marks.update(m for _o, m in sheet_ends if m)
        for column, _d in SHEET_COLS:
            fill(row, sheet, column, column)
        join_batch_formula(rd, row)

        # order_handles: Batch.for_sales_order + BatchAllocation -> SOL -> SO + tokenized order_list / po_number
        o_things: list[Thing] = []
        o_marks: set[str] = set()
        o_extras: set[str] = set()
        for m in thing.members:
            for so_oid, lm in batch_to_so.get(m.object_id, ()):
                so_t = so_by_id.get(so_oid)
                if so_t is not None:
                    o_things.append(so_t)
                    if lm:
                        o_marks.add(lm)
            for so_t, amarks, aextras in alloc_orders.get(m.object_id, ()):
                o_things.append(so_t)
                o_marks |= amarks
                o_extras.update(aextras)
        from_order_list = False
        for tok in extract_ref_tokens(row.values.get("order_list")):
            cand_so = so_by_num.get(tok) or so_by_cpo.get(tok)
            if cand_so is not None:
                o_things.append(cand_so)
                from_order_list = True
        from_po_number = False
        po_num_val = row.values.get("po_number")
        if po_num_val:
            for tok in extract_ref_tokens(po_num_val):
                cand_so = so_by_cpo.get(tok) or so_by_num.get(tok)
                if cand_so is not None:
                    o_things.append(cand_so)
                    from_po_number = True
        set_col_handles(row, "order_handles", o_things, o_marks, extra_oids=o_extras)
        if from_order_list:
            row.derive("order_handles", row, "order_list")
        if from_po_number:
            row.derive("order_handles", row, "po_number")
        yield row


@view("stock", "Stock on hand: every item whose record states a quantity on hand (BC states "
      "it per item over all its locations; no served source states stock per location), in "
      "its own unit. A quantity of 0 is stated stock of 0. Join sales_order_lines or products "
      "on product_handle (equals handle) or canonical item_code; use products for catalog items "
      "that have no BC stock.",
      [("name", "text", "item name"), ("item_code", "text", "canonical item code"),
       ("item_type", "text", "item type"), ("category", "text", "item category"),
       ("on_hand", "numeric", "quantity on hand, all locations"),
       ("on_hand_unit", "text", "unit of on_hand (sums only within one unit)"),
       ("stock_source", "text", "source system stating on_hand (e.g. 'bc')"),
       ("product_handle", "text", "canonical product handle (equals handle and products.handle; "
        "join sales_order_lines.product_handle)"),
       ("as_of", "date", "the day the view was built")],
      reads=("Product",), memos=("products",), version=3)
def _stock(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    _recs, things = product_things(rd)
    for thing in unique_things(things):
        row = _product_row(thing)
        src_rec = _on_hand(row, thing)
        if src_rec is None:
            continue
        row.values["stock_source"] = _bv.system_of(src_rec.binding) or "unknown"
        row.derive("stock_source", row, "on_hand")
        row.values["product_handle"] = row.handle
        row.values["as_of"] = as_of
        yield row


# --------------------------------------------------------------------------- engine reads

class EngineView:
    """The proactive engine's store reads (``values``, ``links``, ``versions``, as
    ``proactive_engine._Store`` shapes them) over a build's ``Reader``, so the one
    purchase-order reader (``po_status.StoreSource`` + ``po_status.read``) runs here as it
    runs in the engine: records and links its source no longer holds left out by the
    store's own removal predicate, PLX's own documents held as supplier documents too."""

    def __init__(self, rd: Reader) -> None:
        self.rd = rd
        self._values: dict[tuple, dict[str, dict[str, Any]]] = {}

    def _gone(self, object_id: str) -> bool:
        return object_id in self.rd.removed(object_id.split(":", 1)[0]) \
            or object_id in self.rd.hidden()

    def values(self, types: Sequence[str], props: Sequence[str] | None = None, *,
               objects: Sequence[str] | None = None) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for object_type in types:
            key = (object_type, tuple(props) if props is not None else None)
            if key not in self._values:
                self._values[key] = self._read(object_type, props)
            out.update(self._values[key])
        if objects is not None:
            wanted = set(objects)
            out = {k: v for k, v in out.items() if k in wanted}
        return out

    def _read(self, object_type: str, props: Sequence[str] | None) -> dict[str, dict[str, Any]]:
        gone = self.rd.removed(object_type) | self.rd.hidden()
        sql = ("SELECT o.object_id, o.object_type, f.property, k.value_type, c.value, k.unit, "
               "k.quantity_role, v.l1_handle, k.markings, COALESCE(s.lineage, v.lineage) AS "
               "lineage, c.currency FROM objects o JOIN object_versions v ON v.object_id = "
               "o.object_id AND v.superseded_at IS NULL JOIN value_sources s ON s.ver = v.ver "
               "AND s.superseded_at IS NULL CROSS JOIN LATERAL (SELECT c.value, c.currency, "
               "c.field, c.kind FROM value_cells c WHERE c.src = s.src OFFSET 0) c "   # as records()
               "JOIN value_kinds k ON k.kind = c.kind JOIN value_fields f ON f.field = c.field "
               "WHERE o.object_type = :t")
        params: dict[str, Any] = {"t": object_type}
        if props is not None:
            sql += " AND f.property IN (SELECT value FROM json_each(:p))"
            params["p"] = json.dumps(list(props))
        out: dict[str, dict[str, Any]] = {}
        for row in self.rd.conn.execute(sql + " ORDER BY o.object_id, f.property, v.l1_handle",
                                        params):
            if row["object_id"] in gone:
                continue
            entry = out.setdefault(row["object_id"], {"type": row["object_type"], "props": {}})
            entry["props"].setdefault(row["property"], []).append(dict(row))
        return out

    def links(self, types: Sequence[str], tiers: Sequence[str] | None = None, *,
              held: bool = True) -> list[dict[str, Any]]:
        rows = self.rd.conn.execute(
            "SELECT link_id, link_type, from_object, to_object, tier, markings FROM links "
            "WHERE link_type IN (SELECT value FROM json_each(:lt)) AND superseded_at IS NULL "
            "AND tier <> 'contradicted'", {"lt": json.dumps(list(dict.fromkeys(types)))})
        keep = None if tiers is None else frozenset(tiers)
        return [dict(row) for row in rows if (keep is None or row["tier"] in keep)
                and not (held and (self._gone(row["from_object"])
                                   or self._gone(row["to_object"])))]

    def versions(self, object_type: str | None = None, handles: Iterable[str] | None = None,
                 objects: Iterable[str] | None = None) -> list[dict[str, Any]]:
        wanted = sorted(set(objects or ()))
        out = []
        for start in range(0, len(wanted), 5000):
            for row in self.rd.conn.execute(
                    "SELECT v.l1_handle, v.object_id, v.markings, o.object_type FROM "
                    "object_versions v JOIN objects o ON o.object_id = v.object_id WHERE "
                    "v.superseded_at IS NULL AND v.object_id IN (SELECT value FROM "
                    "json_each(:o))", {"o": json.dumps(wanted[start:start + 5000])}):
                if not self._gone(row["object_id"]):
                    out.append(dict(row))
        return out


# --------------------------------------------------------------------------- purchasing

SUPPLIER_PROPS = ("name", "code", "currency", "status", "bc_blocked", "incoterms",
                  "lead_time_days", "supplier_type", "bc_email", "bc_phone_number",
                  "rep_email", "website")


@view("suppliers", "Every supplier once: its Portal, FileMaker and BC (each company) copies "
      "joined by identity links and the party merge rule (merged_by says which).",
      [("name", "text", "supplier name"), ("supplier_code", "text", "supplier code"),
       ("codes", "text", "every copy's code as 'system:code' (Supplier code per copy), "
        "comma separated: any system's code finds the supplier"),
       ("merged_by", "text", MERGE_RULES_DOC),
       ("currency", "text", "the supplier's currency"),
       ("status", "text", "the supplier record's status as stated"),
       ("blocked", "text", "BC blocked flag, when set"),
       ("supplier_type", "text", "supplier type"), ("incoterms", "text", "stated incoterms"),
       ("lead_time_days", "integer", "stated lead time in days"),
       ("email", "text", "rep email, else the BC email"),
       ("phone", "text", "BC phone number"), ("website", "text", "stated website"),
       ("party_handles", "list", party_keys.HANDLES_DOC.format(kind="supplier"))],
      reads=("Supplier",), memos=("suppliers",), version=2)
def _suppliers(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    rows = list(_supplier_rows(rd))
    party_keys.fill(rows)
    yield from rows


def _supplier_rows(rd: Reader) -> Iterator[Row]:
    _recs, things = supplier_things(rd)
    for thing in unique_things(things):
        row = Row(thing)
        fill(row, thing, "name", "name")
        fill(row, thing, "supplier_code", "code")
        party_codes(row, thing, "codes", PARTY_MERGE["Supplier"].code_props)
        row.values["merged_by"] = ", ".join(sorted(thing.merged_by)) or None
        fill(row, thing, "currency", "currency", to_currency)
        fill(row, thing, "status", "status")
        fill(row, thing, "blocked", "bc_blocked")
        fill(row, thing, "supplier_type", "supplier_type")
        fill(row, thing, "incoterms", "incoterms")
        fill(row, thing, "lead_time_days", "lead_time_days", _integer)
        if fill(row, thing, "email", "rep_email") is None:
            fill(row, thing, "email", "bc_email")
        fill(row, thing, "phone", "bc_phone_number")
        fill(row, thing, "website", "website")
        yield row


def _integer(raw: Any) -> int | None:
    got = to_decimal(raw)
    return int(got) if got is not None and got == got.to_integral_value() else None


def supplier_things(rd: Reader) -> tuple[dict[str, Rec], dict[str, Thing]]:
    def make() -> tuple[dict[str, Rec], dict[str, Thing]]:
        recs = rd.records("Supplier", SUPPLIER_PROPS)
        return recs, {r.object_id: t for t in rd.clusters("Supplier", recs) for r in t.members}
    return rd.memo("suppliers", make)


PO_PROPS = ("po_number", "fm_po_number", "sage_po_number", "fm_generated_po_id", "order_date",
            "expected_date", "vendor_number", "vendor_name", "currency", "total_cost",
            "purchaser_code", "requisitioner", "incoterms", "tracking_number", "status",
            "fm_status", "bc_status", "sage_is_complete", "fm_created_at")
PO_LINE_PROPS = ("ordered_quantity", "received_quantity", "invoiced_quantity", "unit_price",
                 "line_total", "bc_direct_unit_cost", "bc_amount_excluding_tax", "fm_item_cost",
                 "uom", "description", "item_code", "bc_expected_receipt_date", "line_type")


@dataclass
class Purchase:
    thing: Thing
    read: Any                        # the po_status.PoRead the row states
    verdict: str | None
    verdict_reason: str | None
    days_late: int | None
    marks: set[str]
    lines: list[tuple[str, str]]     # (line, link markings) of the copy that holds them
    reads: "Sources"                 # every other record the row's values were read from
    # per column, the records only that column was read from (the supplier's promise, held
    # in mail or SharePoint: its own column class, never the whole row's)
    cols: dict[str, "Sources"]
    note: str | None = None          # receipt_note: where the order's copies disagree
    carrier: str | None = None       # the copy whose lines ``lines`` are (record_first)
    pilot: bool = False              # pilot_po
    date_note: str | None = None     # supplier_date_note: a ship or ready date said, no due date
    # each copy's own lines (copy record id -> (line, link markings)): the twin lines a
    # migrated copy's line reads its numbers from (``numbers_copy``)
    copy_lines: dict[str, list[tuple[str, str]]] = dc_field(default_factory=dict)


@dataclass
class Sources:
    """Records read (object id -> handles, ``Row.read_record``), the markings of the links
    followed and of the value cells read."""
    ids: dict[str, set[str]] = dc_field(default_factory=lambda: defaultdict(set))
    links: set[str] = dc_field(default_factory=set)
    cells: set[str] = dc_field(default_factory=set)

    def add(self, items: Iterable[Any]) -> "Sources":
        """Every item a po_status read cites: a value row (its record and version), a
        ``(row, link)`` pair (the link's source record and markings too), a record id."""
        for item in items:
            if isinstance(item, tuple) and len(item) == 2:
                row, link = item
                self.add([row])
                if isinstance(link, Mapping):
                    self.ids[link.get("from_object")].add("*")
                    self.ids[link.get("to_object")]   # noqa: B018
                    self.links.add(link.get("markings") or "[]")
                continue
            if isinstance(item, Mapping):
                self.ids[item.get("object_id")].add(item.get("l1_handle") or "*")
                if item.get("markings") not in (None, "", "[]"):
                    self.cells.add(item["markings"] if isinstance(item["markings"], str)
                                   else json.dumps(sorted(item["markings"])))
                continue
            self.ids[item if isinstance(item, str) else None].add("*")
        return self

    def into(self, row: Row, column: str | None = None) -> None:
        for oid, handles in self.ids.items():
            for h in handles or {""}:
                row.read_record(oid, h, column=column)
        if column is None:
            row.marks |= self.links | self.cells
            return
        row.col_link_marks[column] |= self.links | self.cells


def purchase_model(rd: Reader, as_of: dt.date) -> dict[str, Any]:
    return rd.memo("purchase_orders", lambda: _purchase_model(rd, as_of))


# The supplier's dates its mail states (``operating.purchasing_events``: one model reading per
# message, every date kept only with the exact words it stands in): each ``eta`` step with a
# date and what the date means (``eta_means``: arrive, ship or ready), and each ``delivered``
# step, of an ``ok`` reading, with the first copy of its message (handle sort) as its
# citation. ``po`` is the business row's handle the message was read against.
MAIL_ETA_SQL = (
    "SELECT ev.item->>'po', ev.item->>'kind', ev.item->>'date', p.said_at, e.handle, "
    "e.object_ids[1], coalesce(ev.item->>'eta_means', '') "
    "FROM assist.po_events p CROSS JOIN LATERAL jsonb_array_elements(p.events) ev(item) "
    "CROSS JOIN LATERAL ("
    "SELECT e.handle, e.object_ids FROM biz.emails e "
    "WHERE e.handle = ANY(p.handles) OR e.message_id = p.message_key "
    "ORDER BY (e.handle = ANY(p.handles)) DESC, e.handle LIMIT 1"
    ") e "
    "WHERE p.status = 'ok' AND (ev.item->>'kind' = 'delivered' OR ev.item->>'kind' = 'eta' "
    "AND ev.item->>'date' ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$')")


# What a supplier's mail date may decide: only a date the goods ARRIVE by is a delivery date
# (lateness reads it); a ship or ready date says when the goods leave, never when they are
# due, so it dates nothing and is said beside the order; a date whose meaning was not read
# (1 of 306 on 12-02) dates nothing and is counted in the log
DELIVERY_MEANS = frozenset({"arrive"})
LEAVING_MEANS = frozenset({"ship", "ready"})


def mail_etas(rd: Reader, recs: Mapping[str, Rec]
              ) -> tuple[dict[str, list[tuple[Any, Any, Any]]], dict[str, list[dict[str, Any]]],
                         dict[str, list[dict[str, Any]]]]:
    """(PO record id -> the supplier's delivery (arrive) dates its mail states, as ``po_status.promise``
    reads a confirmation: ``(day said, date, item)``, the item the message's own record (its
    audience and markings join the columns read from it, as a confirmation document's do).
    The steps name a business row by its handle when read: each is the order's every record
    holding that handle's record, whatever version it is now (``record_key``). No ``assist.po_events`` on this server: none, said in the log (the order is
    then dated by its records and confirmations only).

    Second: PO record id -> the messages saying the goods were delivered (``delivered``
    steps, each the message's own record): an order its mail says arrived is no late order
    whatever its date (its receipt is not posted: ``verdict_reason`` delivered_no_receipt).

    Third: PO record id -> the ship and ready dates its mail states (``DELIVERY_MEANS``: never
    a due date; ``supplier_date_note`` says them), each item with its ``means``."""
    from operating import po_status
    from operating.purchasing_events import record_key
    rows = _mail_eta_rows(rd)
    # a step names its order by the handle it was read against, whose version has since
    # moved (a Portal load moves every Portal handle): matched by record (``record_key``)
    by_handle: dict[str, list[str]] = defaultdict(list)
    for oid, rec in recs.items():
        for key in dict.fromkeys(record_key(h) for h in rec.handles):
            by_handle[key].append(oid)
    out: dict[str, list[tuple[Any, Any, Any]]] = defaultdict(list)
    delivered: dict[str, list[dict[str, Any]]] = defaultdict(list)
    leaving: dict[str, list[dict[str, Any]]] = defaultdict(list)
    unread = 0
    for po, kind, day, said, handle, email_oid, means in rows:
        stated = po_status.day_of(day)
        if not email_oid:
            continue
        item = {"object_id": email_oid, "l1_handle": handle,
                "value": stated.isoformat() if stated else None, "means": means or "",
                "said": po_status.day_of(said),
                "property": f"supplier_{kind}_in_mail", "field_path": "", "markings": "[]"}
        for oid in by_handle.get(record_key(po), ()):
            if kind == "delivered":
                delivered[oid].append(item)
            elif stated is None:
                continue
            elif means in DELIVERY_MEANS:
                out[oid].append((po_status.day_of(said), stated, item))
            elif means in LEAVING_MEANS:
                leaving[oid].append(item)
            else:
                unread += 1
    if unread:
        log.info("purchase_orders: %d supplier mail dates with no meaning read: dating nothing, "
                 "said nowhere", unread)
    return out, delivered, leaving


def date_note(leaving: Sequence[Mapping[str, Any]]) -> str | None:
    """The supplier's latest ship or ready date in words, for an order no delivery date dates
    ("Supplier said it ships 19 Nov 2026; no delivery date given"); None for none."""
    dated = [i for i in leaving if i.get("value")]
    if not dated:
        return None
    last = max(dated, key=lambda i: (i.get("said") or dt.date.min, i["value"]))
    day = dt.date.fromisoformat(last["value"])
    verb = {"ship": "ships", "ready": "is ready"}[last["means"]]
    return f"Supplier said it {verb} {day.day} {day:%b %Y}; no delivery date given"


def _read_also(cols: dict[str, "Sources"], columns: Sequence[str],
               items: Sequence[Mapping[str, Any]]) -> None:
    """Each of ``columns`` is read from ``items`` (messages) too, beside what it was read from."""
    said = Sources().add(items)
    for col in columns:
        both = Sources()
        for part in (cols.get(col), said):
            if part is not None:
                for oid, hs in part.ids.items():
                    both.ids[oid] |= hs
                both.links |= part.links
                both.cells |= part.cells
        cols[col] = both


def _mail_eta_rows(rd: Reader) -> list[Any]:
    there = list(rd.conn.execute("SELECT to_regclass('assist.po_events') IS NOT NULL"))
    if not there or not there[0][0]:
        log.warning("purchase_orders: assist.po_events is not on this server; no supplier "
                    "dates from mail")
        return []
    return list(rd.conn.execute(MAIL_ETA_SQL))


class _WithMailDates:
    """A ``po_status`` source whose confirmations are its own and the supplier's dates its
    mail states (``mail_etas``): the one purchase-order reader then dates an order no
    record dates by the supplier's latest stated date (``vendor_eta``), and an order whose
    requested-by date the supplier's date passes is at risk, as for a confirmation."""

    def __init__(self, src: Any, dates: Mapping[str, list[tuple[Any, Any, Any]]]) -> None:
        self._src, self._dates = src, dates

    def __getattr__(self, name: str) -> Any:
        return getattr(self._src, name)

    def promises(self, oid: str, members: Sequence[str]) -> Any:
        stated = self._src.promises(oid, members)
        if stated is None:
            return None   # a confirmation listing withheld: never decided from a part
        seen: set[tuple[Any, ...]] = set()
        out = list(stated)
        for member in dict.fromkeys([oid, *members]):
            for said, day, item in self._dates.get(member, ()):
                key = (item["l1_handle"], day)
                if key not in seen:
                    seen.add(key)
                    out.append((said, day, item))
        return out


def _purchase_model(rd: Reader, as_of: dt.date) -> dict[str, Any]:
    """Every purchase order once, read by the one purchase-order reader as the late-PO
    rule reads it (``po_status.read`` over ``po_status.StoreSource``): settled twins one
    PO, and a PO and each other system's record compared with it (``date_twins``) one
    order. The order is late when any of its reads is (the latest days late)."""
    from operating import po_status
    recs = rd.records(po_status.PO_TYPE, PO_PROPS)
    if not recs:
        return {"orders": {}}
    src = po_status.StoreSource(EngineView(rd))
    etas, delivered, leaving = mail_etas(rd, recs)
    dated = _WithMailDates(src, etas)
    reads = [po_status.read(dated, top, as_of) for top in sorted(src.clusters)]
    joined = [(po.members[0], other) for po in reads
              for other in (*po.members[1:], *po.date_twins)]
    root = po_status.clusters(joined, [m for po in reads for m in (*po.members,
                                                                   *po.date_twins)])
    groups: dict[str, list] = defaultdict(list)
    for po in reads:
        groups[root.get(po.root, po.root)].append(po)
    out: dict[str, Purchase] = {}
    for top in sorted(groups):
        members = sorted({m for po in groups[top] for m in po.members if m in recs},
                         key=lambda m: (binding_rank(recs[m].binding), m))
        if not members:
            continue
        thing = Thing([recs[m] for m in members])
        pilot = pilot_po(thing)
        # the reads of the order of record first (``record_first``): a BC posting of an order
        # another system issued (the Portal posts FileMaker's orders to BC as Draft) is read
        # as its own side, and read first its Draft spoke for the order: 39 issued orders
        # (Portal and FileMaker Pending, B.Order, Revised) were drafts, never open or late
        found = sorted(groups[top], key=lambda po: (
            not pilot and pilot_binding(po_status.binding_of(po.root) or ""),
            binding_rank(po_status.binding_of(po.root) or ""), po.root))
        late = [po for po in found if po.verdict and po.verdict[0] == po_status.LATE]
        risk = [po for po in found if po.verdict and po.verdict[0] == po_status.AT_RISK]
        chosen = (late or risk or found)[0]
        days = None
        if late:
            days = max((as_of - po.need.hi).days for po in late if po.need and po.need.hi)
            chosen = max(late, key=lambda po: (as_of - po.need.hi).days
                         if po.need and po.need.hi else -1)
        verdict, reason = chosen.verdict if chosen.verdict else (None, None)
        marks = {m for po in found for m in (*po.marks, *po.identity_marks) if m}
        marks |= {r.get("markings") or "[]" for po in found for r in po.evidence
                  if isinstance(r, Mapping) and isinstance(r.get("markings"), str)}
        carrier = next((m.object_id for m in record_first(thing, pilot)
                        if src.lines_of.get(m.object_id)), None)
        reads, promised = Sources(), Sources()
        for po in found:
            reads.add([*po.evidence, *(m for m in (*po.members, *po.date_twins)
                                       if m not in members)])
            if po.promise is not None:
                promised.add(po.promise.items)
            if po.need is not None and po.need.basis != "vendor_eta":
                n = po.need
                reads.add([*n.governing, *n.others, *n.unparseable, *n.undated, *n.defaulted])
                # the links a labelled due date is read through (the supplier's lead time:
                # the line's item, the order's supplier, the supplier item's two links)
                reads.links |= {m for m in n.marks if isinstance(m, str) and m}
        cols = {"promised_date": promised}
        if any(po.need is not None and po.need.basis == "vendor_eta" for po in found):
            # the requested-by date itself is the supplier's promise
            cols.update(dict.fromkeys(("requested_date", "days_late", "verdict",
                                       "verdict_reason"), promised))
        elif promised.ids and any(po.status.cls == po_status.OPEN and po.verdict and po.verdict[0]
                                  in (po_status.AT_RISK, po_status.NEITHER) for po in found):
            # at risk (or not) only by the promise: the verdict is read from it
            cols.update(dict.fromkeys(("verdict", "verdict_reason"), promised))
        arrived = [i for po in found for m in dict.fromkeys((*po.members, *po.date_twins))
                   for i in delivered.get(m, ())]
        if arrived and chosen.status.cls == po_status.OPEN:
            # its mail says the goods arrived: no late order, a receipt not posted (the
            # verdict is read from those messages too), whatever its date
            verdict, reason, days = po_status.UNKNOWN, "delivered_no_receipt", None
            _read_also(cols, ("verdict", "verdict_reason", "days_late"), arrived)
        gone = [i for po in found for m in dict.fromkeys((*po.members, *po.date_twins))
                for i in leaving.get(m, ())]
        note = date_note(gone) if (verdict, reason) == (po_status.UNKNOWN,
                                                          "no_requested_date") else None
        if note is not None:
            # dated by nothing: the supplier's ship or ready date is said, never a due date
            _read_also(cols, ("supplier_date_note",), gone)
        rnote, noted = receipt_note(found)
        if rnote is not None:
            cols["receipt_note"] = noted
        out[top] = Purchase(thing, chosen, verdict, reason, days, marks,
                            sorted(src.lines_of.get(carrier, ())) if carrier else [],
                            reads, cols, rnote, carrier, pilot, note,
                            {m: sorted(src.lines_of.get(m, ())) for m in members})
    return {"orders": out, "source": src}


def _stated_order_date(row: Row, thing: Thing) -> None:
    """``order_date``: the EARLIEST day any copy states (a plausible day: a blank-date sentinel
    is none). A copy made by an import or a posting is never earlier than the order it copies
    (the Portal's migration day on a FileMaker order, a BC posting a few days after the Portal
    order), so the earliest is the order's own day; no share or threshold is read from the
    data. Each copy's day is ``po_status.order_day`` (its order date, else FileMaker's own
    creation day of the order: FileMaker left the order date blank from April 2026, and the
    Portal's copy then dated 404 orders by its 2026-09-30 load). The cell it is read from is
    the row's citation for the column (its handle and system in the row's lineage)."""
    from operating import po_status

    def cited(rec: Rec) -> tuple[dt.date, list] | None:
        found = po_status.order_day(rec.rows(po_status.ORDER_DAY_PROPS))
        if found is None or _order_cell(rec, found[1]) is None:
            return None
        return found
    best = po_status.first_order_day((rec, cited(rec)) for rec in thing.members)
    if best is None:
        row.read(None, "order_date", None, rec=None)
    else:
        day, rows, rec = best
        row.read(_order_cell(rec, rows), "order_date", day, rec=rec)


def _order_cell(rec: Rec, rows: Sequence[Mapping[str, Any]]) -> Cell | None:
    """The cell an order-day row was read from (its handle), the column's citation."""
    return next((c for c in rec.cells.get(rows[0]["property"], ())
                 if c.handle == rows[0]["l1_handle"]), None)


RECEIPT_FIELDS = ("receipt_state", "received_quantity")
# why a closed order is closed (``po_status`` code -> status_reason): the copies' header
# words can still say B.Order or Draft (FileMaker leaves a header stale, BC holds the
# Portal's Draft posting), so the page says what closed it
CLOSED_BY = {"RECEIVED": "received_in_full", "COMPLETE": "completed_short",
             "CANCELLED": "cancelled", "HISTORICAL_SAGE": "complete_in_sage"}


SYSTEM_WORDS = {"bc": "BC", "portal": "Portal", "filemaker": "FileMaker", "sage": "Sage"}


def _copy_state(system: str, raw: Any) -> str | None:
    """What one copy's own header word says, coarsely: ``draft`` (not issued), ``ended``
    (complete, closed or cancelled; Sage iscomplete 1), ``issued``; None: no word or one
    no rule maps (never a guess)."""
    from operating import po_status
    if system == "sage":
        flag = str(raw).strip() if raw is not None else ""
        return "ended" if flag in ("1", "true", "True") else (
            "issued" if flag in ("0", "false", "False") else None)
    kind = po_status.header_class(raw, "bc" if system == "bc" else "portal")
    if kind == po_status.NOT_ISSUED:
        return "draft"
    if kind == po_status.IGNORED or po_status.word(raw) in po_status.COMPLETE_WORDS:
        return "ended"
    return "issued" if kind == po_status.ISSUED else None


def _copy_states(thing: Thing) -> list[tuple[Rec, str, Cell, str | None]]:
    """Each copy's own header status as its system states it: (record, system, cell,
    ``_copy_state``), copies stating no word left out."""
    from operating import po_status
    out = []
    for rec in thing.members:
        system = po_status.system_name(rec.object_id)
        prop = {"bc": "bc_status", "filemaker": "fm_status", "sage": "sage_is_complete"
                }.get(system, "status")
        cell = rec.cell(prop) or (rec.cell("fm_status") if system == "portal" else None)
        if cell is None or cell.value in (None, ""):
            continue
        out.append((rec, system, cell, _copy_state(system, cell.value)))
    return out


def pilot_po(thing: Thing) -> bool:
    """A Business Central pilot order: the one BC-only rule (``business_views.bc_only``)
    read over the copies that are orders: a copy whose own header is a draft
    (FileMaker/Portal DRAFT, never sent) holds no order, so a BC order whose only other copy
    is a draft is BC's alone (106001: BC Open, posted by the Portal's 2026-03-28 migration
    from a 2016 FileMaker draft). A copy that states no status word counts as an order
    (never guessed away)."""
    drafts = [rec.object_id for rec, _s, _c, state in _copy_states(thing) if state == "draft"]
    return bool(bc_only(thing.members, drafts))


def record_first(thing: Thing, pilot: bool) -> list[Rec]:
    """The order's copies, the order of record's first: a BC copy of an order another
    system issued is a posting of it (the Portal posts FileMaker's orders to BC as Draft),
    so its header total and lines (0 received on a draft) never speak before the issuing
    system's; a pilot order is BC's own, BC first. Otherwise ``binding_rank`` order."""
    if pilot:
        return list(thing.members)
    return sorted(thing.members, key=lambda r: pilot_binding(r.binding))


def copy_statuses(row: Row, thing: Thing) -> str | None:
    """Where the order's own copies state different header statuses (a BC copy still a
    Draft, never released to the supplier, of an order the Portal marks Complete), each
    copy's system, number and status word as that system states it; None when the copies
    agree or only one states a status. Its own column class: every copy it was read from
    (audience key, version markings, id) and every cell's markings."""
    shown: list[str] = []
    states: set[str] = set()
    cells: list[tuple[Cell, Rec]] = []
    for rec, system, cell, state in _copy_states(thing):
        if state is None:
            continue
        states.add(state)
        number = next((n.value for n in (rec.cell(p) for p in (
            "po_number", "fm_po_number", "sage_po_number")) if n is not None and n.value), "")
        word = ("complete" if state == "ended" else "not complete") \
            if system == "sage" else str(cell.value).strip()
        shown.append(" ".join(x for x in (SYSTEM_WORDS.get(system, system), str(number),
                                          word) if x))
        cells.append((cell, rec))
    if len(states) < 2:
        return None
    first = cells[0][0]
    row.cites["copy_statuses"] = [first.handle, first.field_path]
    marks = sorted({m for c, _r in cells for m in json.loads(c.marks or "[]")})
    if marks:
        row.col_marks["copy_statuses"] = json.dumps(marks)
    for c, r in cells:
        # each copy read joins this column's class only: the row's own stays as it was
        row.read_record(r.object_id, c.handle, column="copy_statuses")
    return "; ".join(shown)


def receipt_note(found: Sequence[Any]) -> tuple[str | None, "Sources"]:
    """The receipt conflicts the PO reader names between an order's copies (``_compare``:
    a BC copy posted from a Portal/FileMaker order, each recording its own receipts), as
    one line, and the records and link marks it was read from (its own column class: the
    other copy may be one a reader cannot read). A receipt in any copy closes the order;
    the note keeps the open
    copy visible for reconciliation instead of dropping it."""
    parts: list[str] = []
    seen: set[Any] = set()
    noted = Sources()
    for po in found:
        for c in po.conflicts:
            if c.get("field") not in RECEIPT_FIELDS:
                continue
            # each copy's reader names the same conflict from its own side (the sides in
            # its order): one conflict is one note part, whichever copy named it first
            key = (c["field"], c.get("unit"), c.get("governs"), tuple(sorted(
                (str(side.get("system")), str(side.get("value")))
                for side in c.get("sides") or ())))
            fresh = key not in seen
            seen.add(key)
            sides = ", ".join(
                f"{side['system']} {str(side['value']).replace('_', ' ')}"
                + (" (holds)" if c.get("governs") == side["system"] else "")
                for side in c.get("sides") or ())
            unit = f" {c['unit']}" if c.get("unit") else ""
            text = f"{c['field'].replace('_', ' ')}: {sides}{unit}"
            if fresh and text not in parts:
                parts.append(text)
            for side in c.get("sides") or ():
                noted.add([*(side.get("records") or ()), *(side.get("items") or ())])
            noted.links |= {m for m in c.get("marks") or () if isinstance(m, str)}
    return ("; ".join(parts) if parts else None), noted


@view("purchase_orders", "Every purchase order once (Portal, FileMaker, Sage and BC copies "
      "joined), its status and lateness by the one purchase-order reader (operating/"
      "po_status.py, the late-PO rule the engine, Home and the late list share): late = "
      "status open (issued and a quantity still to receive) and its expected date has "
      "passed: the requested-by date (Sage's expected arrival and FileMaker's first), else "
      "the supplier's latest delivery date (a confirmation, or an arrive date in its mail; a ship "
      "or ready date never dates an order: supplier_date_note says it). A supplier date "
      "later than the requested-by date makes the order at_risk. A draft (Portal/FileMaker "
      "DRAFT, BC Draft = not released; a BC Draft posting of an order another system issued "
      "is that order's copy, never its status) is never late; an order its mail says was "
      "delivered is never late (verdict unknown, delivered_no_receipt); an order nothing "
      "dates is listed apart (verdict unknown, no_requested_date), never counted late.",
      [("po_number", "text", "canonical PO number of the order of record: for FileMaker-migrated "
        "Portal POs (lineage gold_etl_from_fm with fm_po_number), the FileMaker fm_po_number "
        "(e.g. PO5148) so Portal's synthetic PO100xxx never collides with BC's PO100xxx series; "
        "otherwise the Portal's, else Sage's or FileMaker's, or BC's for a BC pilot order. Still "
        "pair with supplier when looking up by number"),
       ("portal_po_number", "text", "Portal's own PO number (e.g. synthetic migrated PO100083) "
        "when canonical po_number carries the FileMaker fm_po_number or differs from Portal's "
        "number; NULL when identical or no Portal copy exists"),
       ("supplier_po_number", "text", "the number on the PO the supplier received and quotes "
        "back: FileMaker's PO number (PO5597, which supplier mail writes PO#5597 or 5597) "
        "when the order has one, else Sage's; po_number is another copy's (a Portal or BC "
        "number) for many orders. Find a supplier's order mail by it, with the supplier"),
       ("supplier", "text", "supplier name (the linked supplier)"),
       ("vendor_number", "text", "vendor number on the PO"),
       ("order_date", "date", "order date"),
       ("requested_date", "date", "requested-by date the verdict is judged against: "
        "PurchaseOrder.expected_date of the top-ranked source (po_delivery_window "
        "lateness.precedence), else the earliest open BC line's bc_expected_receipt_date; "
        "a day a source stamps on many orders at once (a migration or bulk default) or a "
        "placeholder day is no date"),
       ("header_requested_date", "date", "the order header's own requested-by date, only when "
        "an open line's own expected date governs requested_date and differs from it: header "
        "and lines disagree, said here and never silently chosen between"),
       ("date_basis", "text", "which date requested_date is, most trusted first: "
        "line_expected_date (the earliest "
        "unreceived line's own expected date: a line is judged against its own date, else the "
        "header's, and the order is late once any unreceived line is), header_requested_date, "
        "supplier_promised_date (no record states a requested-by date), lead_time (the order "
        "date plus the order's own lead time: no record or supplier states a date) or "
        "supplier_lead_time (expected from the supplier's lead time: the order date plus the "
        "lead time the supplier's item record states for each unreceived line, the earliest; "
        "the lowest trust, used only when nothing above dates the order). NULL: nothing "
        "dates it (verdict_reason no_requested_date). Say the basis with any date or days "
        "late that is not a stated requested-by date"),
       ("promised_date", "date", "the supplier's latest promised date (SupplierConfirmation "
        "delivery_date by document date, or its invoice, or the delivery (arrive) date its mail "
        "states: assist.po_events eta steps, the latest message's): at_risk when it passes the "
        "requested-by date, and the due date of an order no record dates. COLUMN "
        "CLASS: read from the supplier's documents (often mail or SharePoint), so its "
        "sources' audience keys, markings and ids are this column's own (the row stays "
        "visible to a reader without them; a read using this column withholds the row)"),
       ("status", "text", "open (issued: Portal/FileMaker Pending, B.Order, Ordered or BC "
        "Open = released, with a line quantity still to receive), closed (Complete, Cancel, "
        "received in full, Sage iscomplete 1), draft (Portal/FileMaker DRAFT, BC Draft: "
        "not released) or unknown (status_reason; copies that disagree are unknown)"),
       ("status_reason", "text", "why the status is unknown; for a closed order what "
        "closed it: received_in_full (every line received in a copy that records receipts, "
        "whatever a stale B.Order header or BC's Draft posting still says), completed_short "
        "(closed Complete with a remainder never received), cancelled, complete_in_sage"),
       ("copy_statuses", "text", "set only when the order's own copies state different "
        "statuses: each copy's system, number and status as that system states it (e.g. "
        "a BC copy still Draft, never released to the supplier, of an order the Portal "
        "marks Complete); status is the joined order's. Say both when it matters"),
       ("receipt_note", "text", "where the order's copies disagree on receipt (a BC copy "
        "posted from a Portal/FileMaker order): each copy's receipt state or received "
        "quantity and the one that holds. A receipt in any copy closes the order, so an "
        "order closed here may still show open lines in BC: reconcile, never late. COLUMN "
        "CLASS: read from both copies"),
       ("supplier_date_note", "text", "for an open order nothing dates: the supplier's latest "
        "ship or ready date its mail states, in words (\"Supplier said it ships 19 Nov 2026; no "
        "delivery date given\"). A ship or ready date is never a due date: only a date the goods "
        "arrive by dates an order. COLUMN CLASS: read from those messages"),
       ("verdict", "text", "late (status open, requested_date before as_of, the "
        "America/New_York day), at_risk (open, not yet due, promised_date after "
        "requested_date), neither (closed, draft or not due) or unknown (verdict_reason)"),
       ("verdict_reason", "text", "why the verdict is unknown (delivered_no_receipt: the "
        "supplier's mail says the goods arrived and no receipt is posted, never late; "
        "no_requested_date: no record, confirmation or supplier mail dates it). verdict and verdict_reason "
        "carry promised_date's column class when the promise decided them (at_risk, or "
        "neither for an open order not yet due); requested_date, days_late and the verdict "
        "do when the requested-by date is the supplier's promise (no record states one)"),
       ("days_late", "integer", "as_of - requested_date in days, late POs only (a joined "
        "order: its latest late copy); requested_date's column marks. Its basis is "
        "date_basis: late by a lead time (lead_time, supplier_lead_time) is late against an "
        "expected date, never a date anyone requested"),
       ("total", "money", "THE one PO value: sum it and list it. The order's own stated total "
        "(header): the issuing system states it for the whole order, with tax, freight and "
        "charges. It is read from the carrier copy first (a non-carrier copy's draft or stale "
        "header never overwrites it). Only when the carrier states none (0 or absent) and every "
        "one of its lines is trusted and priced is it the sum of those lines (total_basis "
        "'lines'). The header is kept "
        "over the lines because the Portal's migrated lines are priced wrongly for many "
        "orders (see purchase_order_lines.line_total): measured on the live mirror, the "
        "header equals the origin FileMaker lines' cost x quantity (with 13% tax or without) "
        "on the orders whose Portal lines disagree with it. Where the lines still disagree "
        "(header_lines_differ) the value is in dispute and the row says so. NULL (never 0) "
        "when the source states 0 and no line is priced: no price is on record, and a sum "
        "counts such a row as unread, not as free. Also NULL when the lines are the only source "
        "and some line is unverified (total_basis lines_unverified)"),
       ("total_basis", "text", "header (a copy's stated total) or lines (carrier header "
        "zero/absent and every carrier line priced and trusted: the sum of the lines, before "
        "tax and charges); lines_unverified without a total when the lines would be its only "
        "source and some line is unverified; NULL without a total (no price on record)"),
       ("lines_total", "money", "the sum of the PO's lines' line_total (the lines "
        "purchase_order_lines shows, a FileMaker line's quantity x item cost), when every "
        "line has one trusted amount in one currency; NULL when any line is unverified or "
        "unpriced (never a partial sum); it may differ from a header total (tax, freight): the "
        "other side of header_lines_differ. COLUMN CLASS: read from the lines"),
       ("lines_basis", "text", "verified beside a lines_total (every line's amount is stated or "
        "priced by its origin system's own line); unverified when any line is a migrated copy "
        "no origin line checks (purchase_order_lines.amount_basis migrated_unverified: its "
        "figure may be an extended amount multiplied again), then lines_total is NULL and "
        "header_lines_differ unknown; NULL when the lines state no amount"),
       ("header_lines_differ", "boolean", "true when the stated header total and the priced "
        "lines' sum are both known and the lines fall outside 80%-120% of the header (or are "
        "in another currency): the order's value is in dispute between its two sources, total "
        "is the header and this says so, never a silent choice (the data check lists these "
        "orders); false when they agree; NULL (unknown) when either side is not stated or "
        "trusted, never false for a total no line checks"),
       ("purchaser", "text", "purchaser code"),
       ("line_count", "integer", "PO lines (of the copy that holds them: the issuing "
        "system's, a BC posting's only when no other copy holds lines)"),
       ("as_of", "date", "the day the verdict was computed"),
       handle_col("supplier", "the PO's PurchaseOrder.ordered_from link")],
       reads=("PurchaseOrder", "PurchaseOrderLine", "SupplierConfirmation", "SupplierInvoice",
              "Supplier", "RelSilverPurchaseOrders", "Receipt", "Product"),
       memos=("suppliers", "purchase_orders", "purchase_orders_shared", "products"), version=13,
       classed=True)
def _purchase_orders(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    model = purchase_model(rd, as_of)
    suppliers, things = supplier_things(rd)
    ordered_from, num_fallbacks, lines, held, numbers, prices = _po_shared(rd, model, suppliers)
    for top, po in model["orders"].items():
        yield _po_row(po, things, ordered_from, as_of, lines, held,
                      num_fallbacks=num_fallbacks, numbers=numbers, prices=prices, rd=rd)


def _po_shared(
    rd: Reader, model: Mapping[str, Any], suppliers: Mapping[str, Rec]
) -> tuple[dict[str, list[tuple[str, str]]],
           tuple[dict[str, Rec], dict[str, list[tuple[Rec, str]]]],
           dict[str, Rec], Counter, dict[str, tuple[Rec, str]], dict[str, Rec]]:
    """Shared PO links, fallback numbers, held lines and the lines' number records
    (``_line_numbers``) memoised across ``purchase_orders`` and ``purchase_order_lines`` when
    co-located."""
    def make():
        found = {r.object_id: r for p in model["orders"].values() for r in p.thing.members}
        ordered_from = rd.linked("PurchaseOrder.ordered_from", found, suppliers)
        num_fallbacks = _po_number_fallbacks(rd, found)
        lines, held = _held_lines(rd, model)
        return (ordered_from, num_fallbacks, lines, held, *_line_numbers(rd, model, lines))
    return rd.memo("purchase_orders_shared", make)


def _line_numbers(rd: Reader, model: Mapping[str, Any], lines: Mapping[str, Rec]
                  ) -> tuple[dict[str, tuple[Rec, str]], dict[str, Rec]]:
    """Shown line id -> the twin line its numbers are read from (``numbers_copy``) and that
    twin's ``line_of`` link markings, for the lines whose own numbers do not stand. A line's
    twin is the line of the same product (``PurchaseOrderLine.for_item`` to one product)
    in another copy of the same order; a product two lines of one copy hold pairs nothing
    (never a guess which is which).

    Also ``prices``: shown line id -> the origin system's twin line whose item cost and
    quantity price it (``origin_price``), for a migrated copy's line the migration priced
    wrongly or not at all; the same pairing, a line two lines of one product make pairs
    nothing."""
    products, pthings = product_things(rd)
    for_item = rd.linked("PurchaseOrderLine.for_item", lines, products)

    def product(ln: str) -> int | None:
        got = {id(pthings[p]) for p, _m in for_item.get(ln, ()) if p in pthings}
        return got.pop() if len(got) == 1 else None
    out: dict[str, tuple[Rec, str]] = {}
    prices: dict[str, Rec] = {}
    for po in model["orders"].values():
        if not po.lines or len(po.copy_lines) < 2:
            continue
        per_copy: dict[str, dict[int, list[tuple[str, str]]]] = {}
        for copy, found in po.copy_lines.items():
            per: dict[int, list[tuple[str, str]]] = defaultdict(list)
            for ln, marks in found:
                key = product(ln) if ln in lines else None
                if key is not None:
                    per[key].append((ln, marks))
            per_copy[copy] = per
        own = per_copy.get(po.carrier or "", {})
        for ln, _m in po.lines:
            key = product(ln) if ln in lines else None
            if key is None or len(own.get(key, ())) != 1:
                continue
            twins = [(lines[got[0][0]], got[0][1]) for copy, per in per_copy.items()
                     if copy != po.carrier and len(got := per.get(key, ())) == 1]
            chosen = numbers_copy(lines[ln], twins)
            if chosen is not None:
                out[ln] = chosen
            else:
                priced = origin_price(lines[ln], [rec for rec, _m in twins])
                if priced is not None:
                    prices[ln] = priced
    n = len(out)
    if n:
        log.info("purchase_order_lines: %d migrated lines read their numbers from the "
                 "origin system's line (the migration's 0 or empty never stands)", n)
    if prices:
        log.info("purchase_order_lines: %d migrated lines are priced by the origin system's "
                 "own item cost x quantity", len(prices))
    return out, prices


_SILVER_ID_RE = re.compile(r'"id"\s*:\s*"?(\d+)"?')


def _po_number_fallbacks(
    rd: Reader, found: Mapping[str, Rec]
) -> tuple[dict[str, Rec], dict[str, list[tuple[Rec, str]]]]:
    """Fallback PO numbers for orders whose header copy omitted ``po_number`` /
    ``fm_po_number`` / ``sage_po_number``: (1) FileMaker bulk POs (e.g. ``PO#B1237``) held on
    ``RelSilverPurchaseOrders`` by ``fm_generated_po_id``, and (2) Sage POs with suffix
    numbers (e.g. ``PO10000022-USD``) held on linked ``Receipt.po_reference``."""
    silver_by_id: dict[str, Rec] = {}
    for oid, rec in rd.records("RelSilverPurchaseOrders", ("po_number",)).items():
        cell = rec.cell("po_number")
        if cell is None or not _text(cell.value):
            continue
        m = _SILVER_ID_RE.search(oid)
        if m:
            silver_by_id[m.group(1)] = rec
    rcpts = rd.records("Receipt", ("po_reference",))
    receipts_by_po: dict[str, list[tuple[Rec, str]]] = defaultdict(list)
    if rcpts:
        for rcpt_oid, ends in rd.linked("Receipt.receives", rcpts, found).items():
            rec = rcpts[rcpt_oid]
            cell = rec.cell("po_reference")
            if cell is None or not _text(cell.value):
                continue
            for po_oid, lmarks in ends:
                receipts_by_po[po_oid].append((rec, lmarks))
    return silver_by_id, receipts_by_po


def _held_lines(rd: Reader, model: Mapping[str, Any]) -> tuple[dict[str, Rec], Counter]:
    """Every PO line record, and how many orders hold each (a line two hold is shown by
    neither)."""
    return (rd.records("PurchaseOrderLine", PO_LINE_PROPS),
            Counter(ln for p in model["orders"].values() for ln, _m in p.lines))


def _shown_lines(po: Purchase, lines: Mapping[str, Rec], held: Counter,
                 numbers: Mapping[str, tuple[Rec, str]]) -> list[tuple[str, Rec, str]]:
    """The lines ``purchase_order_lines`` shows for ``po``: (line, the record its numbers
    are read from (its own, else ``numbers``' twin), that record's link markings)."""
    return [(ln, *numbers.get(ln, (lines[ln], marks))) for ln, marks in po.lines
            if ln in lines and held[ln] == 1]


def _carrier(po: Purchase, lines: Mapping[str, Rec]) -> Rec:
    """The copy whose lines the order shows (``record_first``), else the order's first."""
    return next((m for m in po.thing.members if m.object_id == po.carrier),
                record_first(po.thing, po.pilot)[0])


def _lines_total(
    row: Row,
    po: Purchase,
    lines: Mapping[str, Rec],
    held: Counter,
    *,
    numbers: Mapping[str, tuple[Rec, str]] | None = None,
    prices: Mapping[str, Rec] | None = None,
) -> None:
    """``lines_total``: the shown lines' line totals summed (each as ``line_money`` reads it),
    when every one is trusted and states an amount in one currency (the line's own, else the
    order's, as the lines view reads it); else none. A migrated line no origin line checks
    (``MIGRATED_UNVERIFIED``) is no trusted amount: ``lines_basis`` says ``unverified`` and
    there is no sum (a total built from lines is stated only when every line is trusted);
    ``verified`` beside a sum. Read from the lines: their records, cells and link markings are
    the column's class, never the whole row's."""
    shown = _shown_lines(po, lines, held, numbers or {})
    row.values["lines_total"] = row.values["lines_total_currency"] = None
    row.values["lines_basis"] = None
    if not shown:
        return
    carrier = _carrier(po, lines)
    order_cur = to_currency(_text(getattr(carrier.cell("currency"), "value", None)))
    read = [(rec, link_marks, *line_money(rec, (prices or {}).get(ln)))
            for ln, rec, link_marks in shown]
    unverified = [(rec, up if lt is None else lt, link_marks)
                  for rec, link_marks, up, lt, basis in read if basis == MIGRATED_UNVERIFIED]
    amount, codes = Decimal(0), set()
    used = unverified
    if not unverified:
        used = [(rec, lt, link_marks) for rec, link_marks, _up, lt, _basis in read]
        for _rec, cell, _marks in used:
            code = (to_currency(cell.currency) if cell is not None else None) or order_cur
            if cell_dec(cell) is None or code is None:
                return
            amount += cell_dec(cell)
            codes.add(code)
        if len(codes) != 1:
            return
        row.values["lines_total"], row.values["lines_total_currency"] = cents(amount), codes.pop()
    row.values["lines_basis"] = "unverified" if unverified else "verified"
    first = used[0][1]
    for col in ("lines_total", "lines_total_currency", "lines_basis"):
        if row.values[col] is None:
            continue
        row.cites[col] = [first.handle, first.field_path]
        for rec, cell, link_marks in used:
            row.read_record(rec.object_id, cell.handle, column=col)
            row.col_link_marks[col].add(link_marks or "[]")
            if cell.marks not in ("", "[]"):
                row.col_link_marks[col].add(cell.marks)
        if order_cur is not None and col.endswith("_currency"):
            row.read_record(carrier.object_id, column=col)


_FM_MIGRATED_LINEAGE = "gold_etl_from_fm"


def _is_fm_migrated_portal_po(rec: Rec) -> bool:
    """True when ``rec`` is a FileMaker-migrated Portal PO (``portal.app_purchase_order``
    with lineage ``gold_etl_from_fm``) whose synthetic Portal ``po_number`` (e.g. PO100083)
    collides with Business Central's own PO100xxx sequence."""
    if not (rec.binding or "").startswith("portal.app_"):
        return False
    if _FM_MIGRATED_LINEAGE in rec.lineages:
        return True
    pcell = rec.cell("po_number")
    return pcell is not None and pcell.lineage == _FM_MIGRATED_LINEAGE


def _po_row(po: Purchase, things: Mapping[str, Thing], ordered_from: Mapping[str, list],
            as_of: dt.date, lines: Mapping[str, Rec], held: Counter,
            num_fallbacks: tuple[dict[str, Rec], dict[str, list[tuple[Rec, str]]]] | None = None,
            numbers: Mapping[str, tuple[Rec, str]] | None = None,
            prices: Mapping[str, Rec] | None = None, rd: Any = None) -> Row:
    thing = po.thing
    numbers = numbers or {}
    row = Row(thing)
    row.marks |= po.marks
    # the order's numbers from the order of record's copy first (``record_first``): a BC
    # posting of a Portal/FileMaker order carries BC's own series (BC PO100439 is the
    # Portal's PO100553 / FileMaker PO5630 at MMP), which the Portal's series reuses for
    # another supplier's order (the Portal's PO100439 is FileMaker PO5508 at Actera), so
    # read first, the posting's number showed one order under another's number.
    # For FileMaker-migrated Portal POs (lineage = 'gold_etl_from_fm') carrying a non-empty
    # fm_po_number (e.g. PO5148), expose fm_po_number as canonical po_number and preserve
    # Portal's synthetic PO100xxx in portal_po_number so it never collides with BC's PO100xxx.
    numbered = Thing(record_first(thing, po.pilot))
    portal_recs = [r for r in numbered.members if (r.binding or "").startswith("portal.app_")]
    portal_thing = Thing(portal_recs, numbered.link_marks, numbered.merged_by) if portal_recs else None
    fm_migrated = (not po.pilot) and any(_is_fm_migrated_portal_po(r) for r in portal_recs)
    fm_cell, _fm_rec = pick(numbered, "fm_po_number") if fm_migrated else (None, None)
    if fm_cell is not None:
        fill(row, numbered, "po_number", "fm_po_number")
    else:
        for prop in ("po_number", "sage_po_number", "fm_po_number"):
            if fill(row, numbered, "po_number", prop) is not None:
                break
    if portal_thing is not None:
        pcell, prec = pick(portal_thing, "po_number")
        pval = _text(pcell.value) if pcell is not None else None
        if pval is not None and pval != row.values.get("po_number"):
            row.read(pcell, "portal_po_number", pval, rec=prec)
        else:
            row.values["portal_po_number"] = None
    else:
        row.values["portal_po_number"] = None
    from operating.record_identity import RECORD_KEYS
    for prop in RECORD_KEYS["purchase_order"]["supplier_po_number"]:
        if fill(row, numbered, "supplier_po_number", prop) is not None:
            break
    if (row.values.get("po_number") is None and row.values.get("supplier_po_number") is None
            and num_fallbacks is not None):
        silver_by_id, receipts_by_po = num_fallbacks
        fmid_cell, _ = pick(numbered, "fm_generated_po_id")
        fmid = _text(fmid_cell.value) if fmid_cell is not None else None
        srec = silver_by_id.get(fmid) if fmid else None
        if srec is not None:
            scell = srec.cell("po_number")
            sval = _text(scell.value) if scell is not None else None
            if sval is not None:
                row.add_thing(Thing([srec]))
                row.read(scell, "po_number", sval, rec=srec)
                row.read(scell, "supplier_po_number", sval, rec=srec)
        if row.values.get("po_number") is None:
            r_pairs = [pair for m in numbered.members for pair in receipts_by_po.get(m.object_id, ())]
            distinct: dict[str, tuple[Rec, Any]] = {}
            for rrec, _lm in r_pairs:
                rcell = rrec.cell("po_reference")
                rval = _text(rcell.value) if rcell is not None else None
                if rval is not None:
                    distinct.setdefault(rval, (rrec, rcell))
            if len(distinct) == 1:
                rval, (rrec, rcell) = next(iter(distinct.items()))
                for rec_used, lm in r_pairs:
                    row.add_thing(Thing([rec_used]))
                    row.marks.add(lm)
                row.read(rcell, "po_number", rval, rec=rrec)
                row.read(rcell, "supplier_po_number", rval, rec=rrec)
    sup = party_handle(row, "supplier", name_linked(
        row, [e for r in thing.members for e in ordered_from.get(r.object_id, ())],
        things, "supplier"))
    if row.values.get("supplier") is None:
        fill(row, thing, "supplier", "vendor_name")
    if fill(row, thing, "vendor_number", "vendor_number") is None and sup is not None:
        fill(row, sup, "vendor_number", "code")
    _stated_order_date(row, thing)
    read = po.read
    need = read.need
    row.values["requested_date"] = (need.hi or need.lo) if need is not None else None
    row.values["promised_date"] = read.promise.latest if read.promise is not None else None
    from operating import po_status
    row.values["date_basis"] = po_status.date_basis(need)
    row.values["header_requested_date"] = (
        need.header_hi if need is not None and need.source == "line"
        and need.header_hi not in (None, need.hi or need.lo) else None)
    row.values["status"] = read.status.cls
    row.values["status_reason"] = read.status.reason or CLOSED_BY.get(read.status.code or "") \
        if read.status.cls == "closed" else read.status.reason
    row.values["copy_statuses"] = copy_statuses(row, thing)
    row.values["receipt_note"] = po.note
    row.values["supplier_date_note"] = po.date_note
    row.values["verdict"], row.values["verdict_reason"] = po.verdict, po.verdict_reason
    row.values["days_late"] = po.days_late
    po.reads.into(row)
    for column, sources in po.cols.items():
        sources.into(row, column)
    if read.promise is not None and read.promise.items and row.values["promised_date"]:
        first = read.promise.items[-1]
        cited = first[0] if isinstance(first, tuple) else first
        if isinstance(cited, Mapping) and cited.get("l1_handle"):
            row.cites["promised_date"] = [cited["l1_handle"], cited.get("field_path")
                                         or cited.get("property") or ""]
    # Resolve total from the carrier copy first so a non-carrier copy's draft/stale header
    # (e.g. a BC Draft posting of a Portal PO) never overwrites the carrier's own priced
    # lines_total. Only fall back to a non-carrier copy's header when the carrier has
    # neither a non-zero header total_cost nor priced lines (> 0).
    ordered = Thing(record_first(thing, po.pilot))
    carrier = _carrier(po, lines)
    fallback_cur = pick(ordered, "currency")

    def _try_header_total(rec: Rec) -> bool:
        cell = rec.cell("total_cost")
        amount = to_decimal(cell.num if cell and cell.num is not None else
                            cell.value if cell else None)
        if amount:
            cur_pair = (rec.cell("currency"), rec) if rec.cell("currency") is not None else fallback_cur
            money(row, "total", cell, rec, cur_pair)
            if row.values.get("total") is not None:
                return True
        return False

    carrier_has_header = _try_header_total(carrier)
    _lines_total(row, po, lines, held, numbers=numbers, prices=prices)
    if not carrier_has_header:
        lt = row.values.get("lines_total")
        if lt is not None and lt > 0:
            # Carrier header is zero/absent while the carrier's own lines are priced > 0:
            # the order is worth its carrier's lines, never overwritten by a non-carrier header.
            row.values["total"] = lt
            row.values["total_currency"] = row.values["lines_total_currency"]
            for col in ("total", "total_currency"):
                row.cites[col] = row.cites["lines_total"]
                row.col_marks.pop(col, None)
                row.derive(col, row, "lines_total")
            row.values["total_basis"] = "lines"
        else:
            for rec in ordered.members:
                if rec is carrier:
                    continue
                if _try_header_total(rec):
                    break
            else:
                money_of(row, ordered, "total", "total_cost")
    settle_total(row)
    row.values.setdefault("total_basis", "header" if row.values.get("total") is not None
                          else None)
    if fill(row, thing, "purchaser", "purchaser_code") is None:
        fill(row, thing, "purchaser", "requisitioner")
    row.values["line_count"] = len(po.lines)
    row.values["as_of"] = as_of
    classify(row, rd, pilot=po.pilot,
             labels=("po_number", "portal_po_number", "supplier_po_number"),
             parties=("supplier",))
    return row


@view("purchase_order_lines", "The lines of every purchase order once (the lines of the one "
      "copy that holds them), with the PO's number, supplier, status and verdict.",
      [("po_number", "text", "canonical PO number, pair with supplier (purchase_orders."
        "po_number): one PO's lines are its po_handle's"),
       ("portal_po_number", "text", "the PO's portal_po_number (purchase_orders."
        "portal_po_number: Portal's synthetic migrated PO100xxx number when po_number uses "
        "fm_po_number)"),
       ("supplier_po_number", "text", "the PO's supplier_po_number (purchase_orders."
        "supplier_po_number: FileMaker/Sage PO number the supplier sees)"),
       ("supplier", "text", "supplier name"),
       ("po_status", "text", "the PO's status (purchase_orders.status)"),
       ("verdict", "text", "the PO's verdict (purchase_orders.verdict)"),
       ("item_code", "text", "item code"), ("description", "text", "line description"),
       ("ordered_quantity", "numeric", "quantity ordered. The line's numbers (quantities, "
        "unit, unit price, line total) are its copy's own, except where that copy is a "
        "migration's (the Portal's copy of a FileMaker or Sage line) stating 0 or nothing "
        "ordered while the origin system's own line of the same product in the same order "
        "states a quantity: then every number is that origin line's (the migration's 0 never "
        "stands; its cites name the origin line)"),
       ("received_quantity", "numeric", "quantity received (the same copy as ordered_quantity)"),
       ("invoiced_quantity", "numeric", "quantity invoiced (the same copy as ordered_quantity)"),
       ("uom", "text", "unit of measure (of the copy ordered_quantity is read from; none when "
        "that copy states none)"),
       ("unit_price", "money", "unit price, per unit of ordered_quantity (amount_basis says how "
        "it was read); NULL on a migrated_unverified line (stated_unit_price)"),
       ("line_total", "money", "line total: the copy's own stated total; a system that states "
        "none (FileMaker's lines: a quantity and an item cost) is ordered_quantity x "
        "unit_price to the cent. A line the Portal migrated from FileMaker is priced by the "
        "FileMaker line of the same product in the same order (its item cost, and that cost x "
        "quantity): the migration copied the cost into unit_price for some orders and cost x "
        "quantity for others, then multiplied by the quantity again into line_total. The "
        "pairing needs the same product, the same stated quantity and, when both state one, the "
        "same unit; the line's own currency is kept when it states one. A Portal price edited "
        "after the migration at the same quantity is overwritten by the FileMaker cost (the "
        "Portal line holds no edit time of its own). Without that line the line is "
        "migrated_unverified and line_total is NULL (stated_line_total): it is unpriced for "
        "every reader, never a trusted wrong figure"),
       ("amount_basis", "text", "how unit_price and line_total were read: stated (the line's "
        "own), origin_item_cost (the origin system's own item cost x quantity, the migration's "
        "figures set aside) or migrated_unverified (a migrated copy of more than one unit with "
        "no single origin line to check it, or one that states no quantity: unit_price may hold "
        "the extended amount, so unit_price and line_total are NULL and stated_* hold the "
        "source's figures)"),
       ("stated_unit_price", "money", "the SOURCE'S OWN unit price of a migrated_unverified "
        "line, NOT VERIFIED (it may be the extended amount): kept apart so no sum or price "
        "reads it; NULL on every other line"),
       ("stated_line_total", "money", "the SOURCE'S OWN line total of a migrated_unverified "
        "line, NOT VERIFIED (the migration may have multiplied it by the quantity twice): kept "
        "apart so no sum reads it; NULL on every other line"),
       ("expected_date", "date", "the line's expected receipt date: BC's own "
        "(expected_basis bc_expected_receipt_date), else, for an unreceived line of an order "
        "no record or supplier dates (purchase_orders.date_basis supplier_lead_time or NULL), "
        "the order date plus the lead time the supplier's item record states for this "
        "line's item (expected_basis supplier_lead_time: expected from the supplier's lead "
        "time, the lowest trust)"),
       ("expected_basis", "text", "where expected_date comes from: bc_expected_receipt_date or "
        "supplier_lead_time; NULL without one"),
       ("po_handle", "text", "the purchase_orders row it is a line of (join "
        "purchase_orders on handle)"),
       ("product_handle", "text", "handle of linked item (PurchaseOrderLine.for_item; join "
        "products on handle)"),
       handle_col("supplier", "its PO's PurchaseOrder.ordered_from link (the PO's "
                  "supplier_handle)")],
      reads=("PurchaseOrderLine", "PurchaseOrder", "SupplierConfirmation", "SupplierInvoice",
             "Supplier", "Product", "RelSilverPurchaseOrders", "Receipt", "SupplierItem"),
      memos=("suppliers", "purchase_orders", "purchase_orders_shared", "products"), version=13,
      classed=True)
def _purchase_order_lines(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    from operating import po_status
    model = purchase_model(rd, as_of)
    suppliers, things = supplier_things(rd)
    ordered_from, num_fallbacks, lines, held, numbers, prices = _po_shared(rd, model, suppliers)
    products, pthings = product_things(rd)
    for_item = rd.linked("PurchaseOrderLine.for_item", lines, products)
    for_item_lead = rd.linked("PurchaseOrderLine.for_item", lines, products, ("lead",))
    for top, po in model["orders"].items():
        if not po.lines:
            continue
        head = _po_row(po, things, ordered_from, as_of, lines, held,
                       num_fallbacks=num_fallbacks, numbers=numbers, prices=prices, rd=rd)
        carrier = _carrier(po, lines)
        for ln, link_marks in po.lines:
            rec = lines.get(ln)
            if rec is None or held[ln] != 1:
                continue   # not held, or a line two orders hold: never twice
            lthing = Thing([rec])
            row = Row(lthing)
            row.add_thing(po.thing)
            row.inherit(head, (("po_number", "po_number"),
                               ("portal_po_number", "portal_po_number"),
                               ("supplier_po_number", "supplier_po_number"),
                               ("supplier", "supplier"),
                               ("po_status", "status"), ("verdict", "verdict"),
                               ("supplier_handle", "supplier_handle"), *CLASS_INHERIT))
            row.marks.add(link_marks or "[]")
            row.values["po_handle"] = head.handle
            prod_thing, prod_lmarks = resolve_solid_then_lead(
                for_item.get(ln, ()), for_item_lead.get(ln, ()), pthings)
            set_col_handle(row, "product_handle", prod_thing, prod_lmarks)
            if fill(row, lthing, "item_code", "item_code") is None:
                product = name_linked(row, for_item.get(ln, []), pthings, "item_code", "code")
                if product is None and prod_thing is not None:
                    product = name_linked(row, for_item_lead.get(ln, []), pthings, "item_code", "code")
                if row.values.get("item_code") is None and product is not None:
                    fill(row, product, "item_code", "erp_code")
            fill(row, lthing, "description", "description")
            # the line's numbers: its own, else (a migrated copy's 0 or empty) the origin
            # system's twin line's, all of them from that one record (``numbers_copy``)
            nthing, ncopy = lthing, carrier
            if ln in numbers:
                twin, twin_marks = numbers[ln]
                nthing = Thing([twin])
                row.add_thing(nthing)
                row.marks.add(twin_marks or "[]")
                ncopy = next((m for m in po.thing.members if any(
                    t == twin.object_id for t, _m in po.copy_lines.get(m.object_id, ()))),
                    carrier)
            for column in ("ordered_quantity", "received_quantity", "invoiced_quantity"):
                fill(row, nthing, column, column, to_decimal)
            if fill(row, nthing, "uom", "uom") is None:
                qcell, qrec = pick(nthing, "ordered_quantity")
                unit_val = _text(qcell.unit) if qcell is not None and qcell.unit else None
                if unit_val is not None and qcell is not None:
                    row.read(qcell, "uom", unit_val.upper(), rec=qrec)
            cur = (ncopy.cell("currency"), ncopy)
            nrec = nthing.members[0]
            origin = prices.get(ln)
            up_cell, lt_cell, basis = line_money(nrec, origin)
            if origin is not None:
                row.add_thing(Thing([origin]))   # its values are read from the origin's line
                nrec = origin
            # an unverified line carries no price: its source's figures are kept apart
            unpriced = basis == MIGRATED_UNVERIFIED
            for col, cell in (("unit_price", up_cell), ("line_total", lt_cell)):
                money(row, f"stated_{col}" if unpriced else col, cell, nrec, cur)
                money(row, col if unpriced else f"stated_{col}", None, None, cur)
            row.values["amount_basis"] = basis
            if fill(row, lthing, "expected_date", "bc_expected_receipt_date",
                    to_date) is not None:
                row.values["expected_basis"] = "bc_expected_receipt_date"
            elif head.values.get("date_basis") in (None, po_status.SUPPLIER_LEAD):
                _supplier_lead_line(row, model.get("source"), po, ln, link_marks)
            row.values.setdefault("expected_basis", None)
            yield row


def _supplier_lead_line(row: Row, src: Any, po: "Purchase", line: str,
                        link_marks: str | None) -> None:
    """An unreceived line of an order nothing else dates: its expected date is the order
    date plus the supplier's lead time for its item (``po_status.line_supplier_lead``),
    cited to the supplier item's lead time and read from it, the order-day rows and the
    links it went through (the row's class)."""
    from operating import po_status
    if src is None or not hasattr(src, "line_supplier_lead") or po.carrier is None:
        return
    if row.values.get("ordered_quantity") is not None and not po_status.line_open(
            row.values.get("ordered_quantity"), row.values.get("received_quantity")):
        return
    start = src.order_start([m.object_id for m in po.thing.members])
    found = src.line_supplier_lead(start, po.carrier, line, link_marks or "[]")
    if found is None or found[0] is None:
        return
    due, items, marks = found
    row.values["expected_date"] = due
    row.values["expected_basis"] = po_status.SUPPLIER_LEAD
    lead = next((i for i in items if isinstance(i, Mapping)
                 and i.get("property") == po_status.LEAD_TIME and i.get("l1_handle")), None)
    if lead is not None:
        row.cites["expected_date"] = [lead["l1_handle"], lead.get("field_path") or
                                      po_status.LEAD_TIME]
    read = Sources().add(items)
    read.links |= {m for m in marks if isinstance(m, str) and m}
    read.into(row)


AP_OPEN = "RelSageApOpenDocument"
GL_CHART = ("RelSageGlAccount", "RelSageGlAcgrp", "RelSageApDsd")   # the payee class's records
VENDOR_SUPPLIER_LINKS = ("RelSageApVendor.portal_supplier_by_sage_id",
                         "RelSageApVendor.portal_supplier", "RelSageApVendor.bc_vendor")
# Sage AP's due date is ``dateinvcdu`` (APOBL; AR's ARODOC field is ``datedue``, which AP
# rows do not hold: 0 of 73,437 live on 11-21, every AP due date and aging was empty)
AP_PROPS = ("idinvc", "sage_pk", "idvend", "txttrxtype", "dateinvc", "dateinvcdu", "datedue",
            "amtduetc", "amtinvctc", "codecurn", "swpaid", "idponbr", "descinvc")
SAGE_AP_DOC = {"1": "invoice", "2": "debit note", "3": "credit note", "4": "interest",
               "5": "unapplied cash", "10": "prepayment", "11": "payment"}
AP_DOC_TYPE_DOC = doc_type_doc(SAGE_AP_DOC, "payments, prepayments, unapplied cash and "
                               "credit notes") + "; a Business Central purchase invoice is an invoice"
PURCHASE_INVOICE_PROPS = ("bc_number", "vendor_invoice_number", "order_number",
                          "vendor_number", "invoice_date", "due_date", "status", "currency",
                          "subtotal", "total_amount", "remaining_amount")


def _ap_vendors(rd: Reader) -> dict[str, Thing]:
    recs = rd.records("RelSageApVendor", ("vendname", "vendorid", "shortname", "idgrp",
                                          "glaccnt", "distsetid"))
    return {oid: Thing([rec]) for oid, rec in recs.items()}


def _gl_chart(rd: Reader) -> tuple[dict[str, tuple], dict[str, tuple[str, tuple[Any, ...]]]]:
    def make() -> tuple[dict[str, tuple], dict[str, tuple[str, tuple[Any, ...]]]]:
        accounts = payee_class.chart(
            rd.records("RelSageGlAccount", payee_class.ACCOUNT_PROPS),
            rd.records("RelSageGlAcgrp", payee_class.GROUP_PROPS))
        dist_sets = payee_class.distsets(
            rd.records("RelSageApDsd", payee_class.DISTSET_PROPS), accounts)
        return accounts, dist_sets
    return rd.memo("gl_chart", make)


def _payee(rd: Reader, row: Row, vendor: Thing | None) -> None:
    """``payee_class`` (``payee_class.classify_vendor``): the vendor's default account, or
    its AP distribution set when no default account is set, and the referenced GL records
    are read into that column."""
    if vendor is None:
        row.values["payee_class"] = "unknown"
        return
    accounts, dist_sets = _gl_chart(rd)
    cls, refs = payee_class.classify_vendor(vendor.rep, accounts, dist_sets)
    row.values["payee_class"] = cls
    row.used(vendor.rep, vendor.rep.cell("glaccnt"))
    row.used(vendor.rep, vendor.rep.cell("distsetid"))
    for rec in refs:
        row.read_record(rec.object_id, "*", column="payee_class")


def _ap_row(rd: Reader, rec: Rec, vendors: Mapping[str, Thing],
            owner: Mapping[str, list], as_of: dt.date) -> Row:
    thing = Thing([rec])
    row = Row(thing)
    fill(row, thing, "supplier_code", "idvend")
    if fill(row, thing, "document_number", "idinvc") is None:
        pk_cell, pk_rec = pick(thing, "sage_pk")
        raw_pk = _text(pk_cell.value) if pk_cell is not None else None
        if raw_pk and "|" in raw_pk:
            doc_num = raw_pk.split("|", 1)[1].strip() or None
            if doc_num is not None:
                row.read(pk_cell, "document_number", doc_num, rec=pk_rec)
    kind, krec = pick(thing, "txttrxtype")
    row.read(kind, "document_type", SAGE_AP_DOC.get(_text(kind.value) or "", "other")
             if kind else None, rec=krec)
    fill(row, thing, "document_date", "dateinvc", to_date)
    if fill(row, thing, "due_date", "dateinvcdu", to_date) is None:
        fill(row, thing, "due_date", "datedue", to_date)
    cur = pick(thing, "codecurn")
    cell, crec = pick(thing, "amtduetc")
    if cell is None:
        cell, crec = rec.cell("amtduetc"), rec   # a zero balance is a value
    money(row, "amount_due", cell, crec, cur)
    money(row, "original_amount", *pick(thing, "amtinvctc"), cur)
    fill(row, thing, "po_number", "idponbr")
    fill(row, thing, "description", "descinvc")
    vendor = name_linked(row, owner.get(rec.object_id) or [], vendors, "supplier", "vendname")
    if vendor is not None:
        fill(row, vendor, "vendor_group", "idgrp")
    _payee(rd, row, vendor)
    suppliers, things, of_vendor = vendor_suppliers(rd)
    party_handle(row, "supplier", one_party(
        row, of_vendor.get(vendor.rep.object_id, []) if vendor is not None else [], things))
    return row


def vendor_suppliers(rd: Reader) -> tuple[dict[str, Rec], dict[str, Thing],
                                          dict[str, list[tuple[str, str]]]]:
    """The suppliers, their things and Sage AP vendor id -> its supplier link ends (the
    vendor's settled links to a Portal or BC supplier; memoised)."""
    def make() -> tuple[dict[str, Rec], dict[str, Thing], dict[str, list[tuple[str, str]]]]:
        suppliers, things = supplier_things(rd)
        vendors = _ap_vendors(rd)
        out: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for link_type in VENDOR_SUPPLIER_LINKS:
            for vid, ends in rd.linked(link_type, vendors, suppliers).items():
                out[vid].extend(ends)
        return suppliers, things, out
    return rd.memo("vendor_suppliers", make)


def one_party(row: Row, ends: Sequence[tuple[str, str]], things: Mapping[str, Thing]
              ) -> Thing | None:
    """The one real party ``ends`` reach (its copies' audience keys and the links'
    markings join the row), else None (none, or two different parties)."""
    held = [(c, marks) for c, marks in ends if c in things]
    if len({things[c].rep.object_id for c, _ in held}) != 1:
        return None
    for _c, marks in held:
        row.marks.add(marks)
    thing = things[held[0][0]]
    row.add_thing(thing)
    return thing


VENDOR_GROUP_DOC = ("the Sage AP vendor group of the document's vendor (idgrp: DEF, USD, PAY, PAYACH, "
                    "CONTU). It is how Sage books and pays the vendor, NOT a trade flag: trade "
                    "suppliers and non-trade payees (card issuers, tax bodies, utilities, "
                    "individuals' expenses) share DEF and USD, PAYACH pays by ACH, PAY is "
                    "payroll. The trade / non-trade split is payee_class")


def ap_open_docs(rd: Reader) -> tuple[dict[str, Rec], dict[str, Thing],
                                      dict[str, list[tuple[str, str]]]]:
    """All held Sage AP documents, AP vendors and AP->Vendor links, memoised under
    ``'ap_open'`` so ``supplier_invoices`` and ``supplier_balances`` scan
    ``RelSageApOpenDocument`` once when co-located."""
    def make() -> tuple[dict[str, Rec], dict[str, Thing], dict[str, list[tuple[str, str]]]]:
        docs = rd.records(AP_OPEN, AP_PROPS)
        vendors = _ap_vendors(rd)
        owner = rd.linked(f"{AP_OPEN}.vendor", docs, vendors)
        return docs, vendors, owner
    return rd.memo("ap_open", make)


@view("supplier_invoices", "Every supplier document once: Sage AP documents of every kind "
      "(invoices, debit and credit notes, interest, prepayments, payments; paid or not: "
      "document_type tells them apart, an invoice count is document_type = 'invoice') and "
      "Business Central's purchase invoices (pilot = true). Amounts in "
      "the document's own currency.",
      [("supplier", "text", "supplier name"), ("supplier_code", "text", "vendor code"),
       ("document_number", "text", "the supplier's document number"),
       ("document_type", "text", AP_DOC_TYPE_DOC),
       ("document_date", "date", "document date"), ("due_date", "date", "due date"),
       ("original_amount", "money", "document amount"),
       ("amount_due", "money", "still to pay (0 once paid)"),
       ("paid", "boolean", "fully paid: Sage swpaid 1, else (BC) amount_due 0"),
       ("po_number", "text", "the PO it bills, when stated"),
       ("description", "text", "Sage document description (descinvc)"),
       ("vendor_group", "text", VENDOR_GROUP_DOC),
       ("payee_class", "text", payee_class.DOC + "; a Business Central invoice: unknown"),
       ("po_handle", "text", "handle of linked purchase order (RelSageApOpenDocument.purchase_order / "
        "PurchaseInvoice.invoices, else exact po_number match; join purchase_orders on handle)"),
       handle_col("supplier", "a Sage document's vendor (its RelSageApOpenDocument.vendor link) "
                  "and that vendor's settled link to a Portal or BC supplier "
                  f"({', '.join(VENDOR_SUPPLIER_LINKS)}); a BC invoice's "
                  "PurchaseInvoice.billed_by link")],
      reads=(AP_OPEN, "RelSageApVendor", "PurchaseInvoice", "PurchaseOrder", "Supplier", *GL_CHART),
      memos=("suppliers", "vendor_suppliers", "gl_chart", "ap_open"), version=5, classed=True)
def _supplier_invoices(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    docs, vendors, owner = ap_open_docs(rd)
    po_recs = rd.records("PurchaseOrder", ("po_number", "sage_po_number", "fm_po_number"))
    po_things = rd.clusters("PurchaseOrder", po_recs) if po_recs else []
    po_by_id = {r.object_id: t for t in po_things for r in t.members}
    po_by_num = build_unique_index(
        po_things, ("po_number", "sage_po_number", "fm_po_number"), min_len=4, require_digit=True)
    ap_to_po = rd.linked(f"{AP_OPEN}.purchase_order", docs, po_recs) if po_recs else {}

    for oid in sorted(docs):
        rec = docs[oid]
        row = _ap_row(rd, rec, vendors, owner, as_of)
        paid = rec.cell("swpaid")
        row.used(rec, paid)
        row.values["paid"] = None if paid is None else (_text(paid.value) or "") == "1"
        classify(row, rd, pilot=bc_only([rec]), labels=("document_number", "po_number"),
                 parties=("supplier",))
        po_thing, po_lmarks = single_linked_with_marks(ap_to_po.get(oid, ()), po_by_id)
        po_from_text = False
        if po_thing is None:
            po_key = norm_upper(row.values.get("po_number"))
            if len(po_key) >= 4:
                po_thing = po_by_num.get(po_key)
                po_from_text = po_thing is not None
        set_col_handle(row, "po_handle", po_thing, po_lmarks)
        if po_from_text:
            row.derive("po_handle", row, "po_number")
        yield row
    suppliers, things = supplier_things(rd)
    bc = rd.records("PurchaseInvoice", PURCHASE_INVOICE_PROPS)
    billed_by = rd.linked("PurchaseInvoice.billed_by", bc, suppliers)
    bc_to_po = rd.linked("PurchaseInvoice.invoices", bc, po_recs) if (bc and po_recs) else {}
    bc_to_po_lead = rd.linked("PurchaseInvoice.names_order", bc, po_recs, ("lead",)) if (bc and po_recs) else {}
    for thing in rd.clusters("PurchaseInvoice", bc):
        row = Row(thing)
        party_handle(row, "supplier", name_linked(
            row, [e for r in thing.members for e in billed_by.get(r.object_id, ())],
            things, "supplier"))
        fill(row, thing, "supplier_code", "vendor_number")
        if fill(row, thing, "document_number", "vendor_invoice_number") is None:
            fill(row, thing, "document_number", "bc_number")
        row.values["document_type"] = "invoice"
        fill(row, thing, "document_date", "invoice_date", to_date)
        fill(row, thing, "due_date", "due_date", to_date)
        money_of(row, thing, "original_amount", "total_amount")
        money_of(row, thing, "amount_due", "remaining_amount")
        left = row.values.get("amount_due")
        row.values["paid"] = None if left is None else left == 0
        fill(row, thing, "po_number", "order_number")
        row.values["description"] = None
        classify(row, rd, pilot=bc_only(thing.members), labels=("document_number", "po_number"),
                 parties=("supplier",))
        row.values["payee_class"] = "unknown"
        po_thing, po_lmarks = resolve_solid_then_lead(
            [e for r in thing.members for e in bc_to_po.get(r.object_id, ())],
            [e for r in thing.members for e in bc_to_po_lead.get(r.object_id, ())],
            po_by_id,
        )
        po_from_text = False
        if po_thing is None:
            po_key = norm_upper(row.values.get("po_number"))
            if len(po_key) >= 4:
                po_thing = po_by_num.get(po_key)
                po_from_text = po_thing is not None
        set_col_handle(row, "po_handle", po_thing, po_lmarks)
        if po_from_text:
            row.derive("po_handle", row, "po_number")
        yield row


@view("supplier_balances", "What PLX owes suppliers now: every open (unpaid) Sage AP "
      "document with its remaining balance, aged by due date, in its own currency "
      "(prepayments and credit notes negative). Business Central's aged payables are not "
      "in this view.",
      [("supplier", "text", "supplier name"), ("supplier_code", "text", "vendor code"),
       ("document_number", "text", "the supplier's document number"),
       ("document_type", "text", AP_DOC_TYPE_DOC),
       ("document_date", "date", "document date"), ("due_date", "date", "due date"),
       ("amount_due", "money", "remaining balance, Sage AP amtduetc in codecurn; only documents "
        "Sage marks unpaid (swpaid 0)"),
       ("original_amount", "money", "document amount"),
       ("days_overdue", "integer", "as_of - due_date in days (Sage AP dateinvcdu); 0 or less: "
        "not yet due. Overdue = owed and past due: amount_due > 0 and days_overdue > 0; a "
        "credit, receipt or prepayment (amount_due < 0) is never overdue whatever its date "
        "(net it in only when a net balance is asked for)"),
       ("aging_bucket", "text", "days_overdue in buckets: current (0 or less), 1-30, "
        "31-60, 61-90, over 90"),
       ("po_number", "text", "the PO it bills, when stated"),
       ("description", "text", "Sage document description (descinvc)"),
       ("vendor_group", "text", VENDOR_GROUP_DOC),
       ("payee_class", "text", payee_class.DOC),
       ("as_of", "date", "the day the aging was computed"),
       handle_col("supplier", "a Sage document's vendor (its RelSageApOpenDocument.vendor link) "
                  "and that vendor's settled link to a Portal or BC supplier "
                  f"({', '.join(VENDOR_SUPPLIER_LINKS)}); a BC invoice's "
                  "PurchaseInvoice.billed_by link")],
      reads=(AP_OPEN, "RelSageApVendor", "Supplier", *GL_CHART),
      memos=("suppliers", "vendor_suppliers", "gl_chart", "ap_open"), covers=False, version=4,
      classed=True)   # the open documents only
def _supplier_balances(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    docs, vendors, owner = ap_open_docs(rd)
    for oid in sorted(docs):
        rec = docs[oid]
        paid = rec.cell("swpaid")
        if paid is None or (_text(paid.value) or "") != "0":
            continue   # paid (or no paid flag stated): not open
        row = _ap_row(rd, rec, vendors, owner, as_of)
        row.used(rec, paid)
        days, bucket = aging_bucket(row.values.get("due_date"), as_of)
        row.values["days_overdue"], row.values["aging_bucket"] = days, bucket
        for col in ("days_overdue", "aging_bucket"):
            row.derive(col, row, "due_date")
        row.values["as_of"] = as_of
        classify(row, rd, pilot=bc_only([rec]), labels=("document_number", "po_number"),
                 parties=("supplier",))
        yield row


from operating.pg import business_views as _bv  # noqa: E402
_bv._register_submodules()
