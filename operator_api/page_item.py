"""What an item's page shows beyond its own record (``page_sql.item``): the business row's
formula, batches and their 24 h QC range, lots, customers and orders and supply cost, its
formula lines, its newest batches' 24 h readings and a raw material's specs per supplier,
each read through the page door (``operating.page_reads``: ``product``, ``product_formula``,
``product_qc``, ``product_specs``)."""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Optional

from operating.pg import stock_reads

from . import models as m
from .page_sql import (_d, _hidden, _m, _n, _qty, _row_url, _t, _unstated, account_url,
                       clean_number_text, clean_text, find_url)


# the item page's QC section: its newest made batches
ITEM_QC_BATCHES = 10
# the views the item page reads beside products, stock and batches (its sources line)
VIEWS = ("formulation_ingredients", "formulations", "raw_material_specs")


def reads(key: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The page reads of the item's formula lines, QC readings and specs."""
    return [{"name": "product_formula", "params": {**key, "limit": 200}},
            {"name": "product_qc", "params": {**key, "limit": ITEM_QC_BATCHES}},
            {"name": "product_specs", "params": {**key, "limit": 50}}]


# the systems that state stock on hand (``stock.stock_source``), as a person names them
SOURCES = {"sage": "Sage", "filemaker": "FileMaker", "portal": "The Portal"}


def on_hand_basis(row: Mapping[str, Any]) -> Optional[str]:
    """Where a stated quantity on hand comes from, from a ``stock`` row: the source and the
    source's own day for it ("Sage, as of Dec 5, 2026"). The one statement of it: the item page
    and the record summary both read it."""
    from .presentation import date_words
    source, day = SOURCES.get(str(row.get("stock_source") or "")), row.get("as_of")
    said = date_words(str(day)[:10]) if day else None
    return ", ".join(w for w in (source, f"as of {said}" if said else None) if w) or None


def unit_disagrees(stated: Any, item_unit: Optional[str], what: str,
                   source: str = "Business Central") -> Optional[str]:
    """A plain note when the unit a figure is stated in is not the item's own unit: the
    figure stays in the unit its source states (no conversion is held to restate it)."""
    stated = clean_text(stated) or None
    if not stated or not item_unit or stated.lower() == item_unit.lower():
        return None
    return (f"{source} states {what} per {stated}; the item's unit in the Portal "
            f"is {item_unit}. No conversion between them is on record.")


# what the QC section says of its viscosity readings: the source states no unit on them (7
# of 8,033 carry one in their own text, live 12-05), so none is added
VISCOSITY_NOTE = "Viscosity is recorded without a unit; PLX specs use cps."


def _grouped(value: Any) -> Optional[str]:
    """A number with thousands separators ("2,000"), as stated (no rounding)."""
    try:
        d = Decimal(str(value)).normalize()
    except (InvalidOperation, ValueError):
        return clean_number_text(value)
    return f"{d:,f}"


def _reading(row: Mapping[str, Any], col: str) -> m.BizCell:
    """A reading as recorded; a bare number grouped ("3830" -> "3,830"), never given a unit
    its source did not write."""
    cell = _t(row, col)
    if cell.text and re.fullmatch(r"-?\d+(?:\.\d+)?", cell.text):
        cell.text = _grouped(cell.text)
    return cell


def _range(row: Mapping[str, Any], low: str, high: str, unit: Optional[str] = None
           ) -> m.BizCell:
    lo, hi = row.get(low), row.get(high)
    if lo is None and hi is None:
        return m.BizCell(hidden=_hidden(row, low) or _hidden(row, high))
    lo_t = _grouped(lo) if lo is not None else None
    hi_t = _grouped(hi) if hi is not None else None
    text = lo_t if lo_t == hi_t or hi_t is None else hi_t if lo_t is None else \
        f"{lo_t} – {hi_t}"
    return m.BizCell(text=f"{text} {unit}" if unit and text else text)


def item_facts(h: Mapping[str, Any]) -> list[m.BizFact]:
    """What the business knows of the item beyond its own records (``products``: its
    formula, batches and their 24 h QC range, lots, customers and orders, supply cost),
    each shown only when stated or withheld."""
    out: list[m.BizFact] = []
    if h.get("hint") is not None:
        out.append(m.BizFact(label="Hint", value=_t(h, "hint")))
    formula = h.get("current_formula_code") or h.get("latest_formula_code")
    if formula is not None:
        versions = h.get("formula_versions")
        label = "Formula" if h.get("current_formula_code") else "Latest formula"
        text = clean_text(formula)
        if versions:
            n = clean_number_text(versions)
            text = f"{text} ({n} version{'' if n == '1' else 's'} on record)"
        out.append(m.BizFact(label=label, value=m.BizCell(
            text=text, href=find_url(formula))))
    for label, col, cell in (
            ("Batches made", "batches_made", _n), ("Last made", "last_made_date", _d),
            ("Last batch", "last_batch_code", lambda r, c: _t(r, c, find_url(r.get(c)))),
            ("Last QC status", "last_quality_status",
             lambda r, c: _t(r, c, enum_kind="status"))):
        if h.get(col) is not None or _hidden(h, col):
            out.append(m.BizFact(label=label, value=cell(h, col)))
    for label, low, high, unit in (
            ("pH after 24 h", "ph_24h_min", "ph_24h_max", None),
            ("Viscosity after 24 h", "viscosity_24h_min", "viscosity_24h_max", None)):
        cell = _range(h, low, high, unit)
        if cell.text or cell.hidden:
            out.append(m.BizFact(label=label, value=cell))
    if h.get("received_lots") is not None or _hidden(h, "received_lots"):
        lots = _n(h, "received_lots")
        held = h.get("lots_on_hold")
        if lots.number is not None and held:
            lots.number = f"{lots.number} ({clean_number_text(held)} on hold)"
        out.append(m.BizFact(label="Lots received", value=lots))
    for label, col, cell in (
            ("Customers", "customers", _n), ("Sales orders", "orders", _n),
            ("Open orders", "open_orders", _n), ("Last ordered", "last_order_date", _d),
            ("Supplier specs", "spec_suppliers", _n)):
        if h.get(col) is not None or _hidden(h, col):
            out.append(m.BizFact(label=label, value=cell(h, col)))
    if h.get("supply_cost_per_kg") is not None or _hidden(h, "supply_cost_per_kg"):
        out.append(m.BizFact(label="Supply cost per kg",
                             value=_m(h, "supply_cost_per_kg", max_decimals=4)))
    return out


def item_sections(h: Mapping[str, Any], rows: Mapping[str, Any]) -> list[m.BizTable]:
    """The item's formula lines, its newest batches' 24 h QC readings and, for a raw
    material, its specifications per supplier."""
    out: list[m.BizTable] = []
    lines = rows.get("product_formula") or []
    if lines:
        code = clean_text(lines[0].get("formula_code"))
        prev, total = lines[0].get("previous_formula_code"), lines[0].get("previous_total")
        note = None
        if prev and total is not None and abs(Decimal(str(total)) - 100) > Decimal("0.5"):
            note = (f"{clean_text(prev)}, the version before, states {_grouped(total)}% in "
                    "all, as the Portal holds it; its percentages are compared as stated.")
        out.append(m.BizTable(
            key="formula", title=f"Formula {code}" if code else "Formula", note=note,
            columns=["Ingredient", "Code", "%", "Phase", "Previous %", "Change"], rows=[[
                _t(r, "material", account_url("product", r["material_handle"])
                   if r.get("material_handle") else None),
                _t(r, "material_code"), _n(r, "percentage"), _t(r, "phase"),
                _n(r, "previous_percentage"), _t(r, "change")] for r in lines],
            total=len(lines)))
    qc = rows.get("product_qc") or []
    if qc:
        out.append(m.BizTable(
            key="qc", title="QC after 24 h, newest batches",
            columns=["Batch", "Made", "QC status", "pH", "Viscosity", "SG", "Appearance"],
            note=VISCOSITY_NOTE,
            rows=[[_t(r, "batch_code", find_url(r.get("batch_code"))), _d(r, "realized_date"),
                   _t(r, "quality_status", enum_kind="status"), _t(r, "qc_ph_24h"),
                   _reading(r, "qc_viscosity_24h"), _t(r, "qc_specific_gravity_24h"),
                   _t(r, "qc_appearance_24h")] for r in qc],
            total=int(h.get("batches_made") or len(qc))))
    specs = rows.get("product_specs") or []
    if specs:
        out.append(m.BizTable(
            key="specs", title="Specifications by supplier",
            columns=["Supplier", "Appearance", "pH", "SG", "Viscosity", "Solids", "Status"],
            rows=[[_t(r, "supplier", account_url("supplier", r["supplier_handle"])
                      if r.get("supplier_handle") else None),
                   _t(r, "appearance_spec"), _t(r, "ph_spec"), _t(r, "specific_gravity_spec"),
                   _t(r, "viscosity_spec"), _t(r, "solids_spec"), _t(r, "status")]
                  for r in specs], total=len(specs)))
    return out


def with_units(facts: list[m.BizFact], h: Mapping[str, Any],
               stock: list[Mapping[str, Any]],
               expired: list[Mapping[str, Any]] = ()) -> list[m.BizFact]:
    """``facts`` with the stock on hand first, in the unit its source states; the on hand and
    unit cost said with their unit when it is not the item's own (no conversion is held:
    the figure is not restated); a zero unit price reads "No price set"."""
    for fact in facts:
        if fact.label == "Unit price" and fact.value.money is not None \
                and Decimal(str(fact.value.money.amount)) == 0:
            fact.value = m.BizCell(text="No price set")   # a zero price is no price
    if not stock:
        return facts
    from operating.unjudged_words import reason_words
    row = stock[0]
    if row.get("on_hand") is None:
        # never a blank or a 0: withheld when the reader's door masks it, else not stated
        cell = _unstated(row, "on_hand", reason_words(row.get("status_reason")) or "Not stated.")
        return [m.BizFact(label="On hand", value=cell), *facts]
    on_hand = _qty(row, "on_hand", row.get("on_hand_unit"))
    on_hand.why = " ".join(w for w in (on_hand_basis(row), reason_words(row.get("status_reason")))
                           if w) or None
    facts = [m.BizFact(label="On hand", value=on_hand), *facts]
    # the on hand counts expired lots (the one stock definition); the quantity of them, said
    # beside it, never taken out of it
    said_expired = stock_reads.expired_words(expired)
    if said_expired:
        facts.insert(1, m.BizFact(label="Expired stock", value=m.BizCell(text=said_expired)))
    item_unit = clean_text(h.get("uom")) or None
    for fact in facts:
        if fact.label in ("On hand", "Unit cost") and (fact.value.number is not None
                                                       or fact.value.money is not None):
            on_hand_fact = fact.label == "On hand"
            said = unit_disagrees(
                row.get("on_hand_unit"), item_unit, "this quantity" if on_hand_fact else "this cost",
                SOURCES.get(str(row.get("stock_source")), "The source") if on_hand_fact
                else "Business Central")
            fact.value.why = " ".join(w for w in (fact.value.why, said) if w) or None
    return facts


def batches_section(batches: list[Mapping[str, Any]], ids: Mapping[str, Any]) -> m.BizTable:
    """The batches that make the item (``product_batches``: its code, or its schedule's bulk
    product), counted over all of them, the newest listed; the lot column only when a lot
    differs from its batch's code (a bulk batch's lot is its code)."""
    same_lot = all(b.get("lot_number") == b.get("batch_code") for b in batches)
    return m.BizTable(
        key="batches", title="Recent batches",
        columns=["Batch", *([] if same_lot else ["Lot"]), "Status", "QC", "Scheduled",
                 "Planned", "Produced"],
        rows=[[_t(b, "batch_code", _row_url(b, ids)),
               *([] if same_lot else [_t(b, "lot_number", find_url(b.get("lot_number")))]),
               _t(b, "status", enum_kind="status"), _t(b, "quality_status", enum_kind="status"),
               _d(b, "scheduled_date"), _n(b, "planned_quantity"), _n(b, "produced_quantity")]
              for b in batches],
        total=int(batches[0].get("batches") or len(batches)) if batches else 0,
        note=None if batches else "No batch on record makes this item.")
