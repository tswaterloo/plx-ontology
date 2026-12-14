"""What the business knows of each product beyond its own records, for the ``products``
view (``operating.pg.business_views_supply``): its formula versions, the batches made of it
and their 24 h QC range, raw-material spec rows, received lots, the customers and orders it
is on, and its supply cost, each read by the rule the view of that thing uses (the batches
view's own rows, ``formulation_versions``, the lots view's things, the one sales-order
model), each column's class holding only the records it was read from."""
from __future__ import annotations

import datetime as dt
from collections import defaultdict
from decimal import Decimal
from typing import Any, Iterable, Mapping

from operating.pg import business_views as _bv
from operating.pg import business_views_supply as supply
from operating.pg.business_views import Cell, Reader, Row, Thing, _text, money_of, to_decimal


def _column_reads(row: Row, column: str, oids: Iterable[str],
                  rows: Iterable[Row] = (), src: str | None = None) -> None:
    """``column`` was computed from records ``oids`` and business rows ``rows`` (their
    column ``src``): they join that column's class only, never the whole row's."""
    for oid in oids:
        row.read_record(oid, "*", column=column)
    for other in rows:
        for oid in other.objects:
            row.read_record(oid, "*", column=column)
        for oid, handles in other.reads.items():
            row.col_reads[column][oid] |= handles
        for oid, handles in other.col_reads.get(src or "", {}).items():
            row.col_reads[column][oid] |= handles
        row.col_link_marks[column] |= other.marks
        if src:
            row.derive(column, other, src)


def product_facts(rd: Reader, as_of: dt.date, things: Mapping[str, Thing]) -> dict[str, Any]:
    """Per product (its representative record id): what the other views' records say of
    it, each read by the rule that view uses (formula versions, batch rows, links)."""
    from operating.pg import business_views_production as prod
    rep = {oid: t.rep.object_id for oid, t in things.items()}
    out: dict[str, Any] = {"formulas": defaultdict(list), "batches": defaultdict(list),
                           "specs": defaultdict(list), "lots": defaultdict(list),
                           "orders": defaultdict(dict), "cost": defaultdict(list),
                           "final": defaultdict(list)}
    got = prod.formulation_versions(rd)
    for oid, (p_oid, _m) in got["makes"].items():
        if p_oid in rep:
            out["formulas"][rep[p_oid]].append(got["recs"][oid])
    # the formula a FileMaker bulk card names final (Product.final_formula), as it states it
    _portal, own, twins = prod._fm_formulas(rd)
    fm = {**own, **{r.object_id: r for r in twins.values()}}
    for p_oid, ends in rd.linked(prod.FINAL_FORMULA_LINK, things, fm).items():
        for f_oid, marks in ends:
            out["final"][rep[p_oid]].append((fm[f_oid], marks))
    handle_of = {_bv._rep_handle(t.rep): t.rep.object_id for t in things.values()}
    for brow in rd.memo("batch_rows", lambda: list(supply._batches(rd, as_of))):
        p = handle_of.get(brow.values.get("product_handle"))
        if p is not None:
            out["batches"][p].append(brow)
    products = {oid: None for oid in things}
    specs = rd.records(prod.SPEC, (), include_empty=True)
    for oid, (p_oid, _m) in prod._one(rd, f"{prod.SPEC}.material", specs, products).items():
        out["specs"][rep[p_oid]].append(oid)
    from operating.pg import business_views_chain as chain
    lot_recs, lot_list, _ = chain.lot_things(rd)
    if lot_recs:
        of_item = rd.linked(chain.LOT_PRODUCT_LINK, lot_recs, products)
        for lot in lot_list:
            ends = {rep[p] for m in lot.members for p, _m in of_item.get(m.object_id, ())
                    if p in rep}
            if len(ends) == 1:   # the lots view's product rule: one item
                out["lots"][ends.pop()].append(lot)
    model = _bv.sales_orders_model(rd)
    lines = model["lines"]
    item_of = rd.linked(_bv.ITEM_LINK, lines, products)
    found = {r.object_id: r for o in model["orders"].values() for r in o.thing.members}
    customers, cthings = _bv.customer_things(rd)
    ordered_by = rd.linked(_bv.ORDER_LINK, found, customers)
    for top, order in model["orders"].items():
        for ln in order.lines:
            ends = {rep[p] for p, _m in item_of.get(ln, ()) if p in rep}
            if len(ends) != 1:
                continue   # a line naming no item, or two: of neither
            cust = {cthings[c].rep.object_id for r in order.thing.members
                    for c, _m in ordered_by.get(r.object_id, ()) if c in cthings}
            out["orders"][ends.pop()][top] = (order, ln, cust)
    items = rd.records("SupplierItem", ("system_cost_per_kg", "is_preferred", "currency"),
                       include_empty=True)
    for oid, ends in rd.linked("SupplierItem.for_item", items, products).items():
        for p_oid, _m in ends:
            out["cost"][rep[p_oid]].append(items[oid])
    return out


def _number_of(raw: Any) -> Decimal | None:
    return to_decimal(raw) if raw is not None else None


def fill_row(row: Row, thing: Thing, facts: Mapping[str, Any]) -> None:
    from operating.pg import business_views_production as prod
    key = thing.rep.object_id
    # formula versions: the formula number orders them (one fixed version per number)
    versions = sorted(((code, r) for r in facts["formulas"].get(key, ())
                       if (code := prod.version_code(r))), key=lambda v: v[0])
    approved = [(c, r) for c, r in versions if prod.version_approved(r)]
    row.values["formula_versions"] = len(versions) or None
    row.values["latest_formula_code"] = versions[-1][0] if versions else None
    row.values["current_formula_code"] = approved[-1][0] if approved else None
    for col in ("formula_versions", "latest_formula_code", "current_formula_code"):
        _column_reads(row, col, (r.object_id for _c, r in versions))
    finals = facts["final"].get(key, ())
    codes = sorted({code for r, _m in finals if (code := prod.version_code(r))})
    row.values["fm_final_formula_code"] = ", ".join(codes) or None
    _column_reads(row, "fm_final_formula_code", (r.object_id for r, _m in finals))
    row.col_link_marks["fm_final_formula_code"] |= {m or "[]" for _r, m in finals}
    # batches: the batches view's own rows (its product rule), made = a realized date
    made = [b for b in facts["batches"].get(key, ()) if b.values.get("realized_date")]
    made.sort(key=lambda b: (b.values["realized_date"], b.values.get("batch_code") or ""))
    row.values["batches_made"] = len(made) or None
    last = made[-1] if made else None
    for col, src in (("last_made_date", "realized_date"), ("last_batch_code", "batch_code"),
                     ("last_quality_status", "quality_status")):
        row.values[col] = last.values.get(src) if last else None
        if last is not None:
            _column_reads(row, col, (), (last,), src)
    for col, src in (("ph_24h", "qc_ph_24h"), ("viscosity_24h", "qc_viscosity_24h")):
        read = [(n, b) for b in made for n in (_number_of(b.values.get(src)),) if n is not None]
        row.values[f"{col}_min"] = min(n for n, _b in read) if read else None
        row.values[f"{col}_max"] = max(n for n, _b in read) if read else None
        for edge in ("min", "max"):
            _column_reads(row, f"{col}_{edge}", (), (b for _n, b in read), src)
    specs = facts["specs"].get(key, ())
    row.values["spec_suppliers"] = len(specs) or None
    _column_reads(row, "spec_suppliers", specs)
    # received lots (the lots view's things) and the ones QC holds
    lots = facts["lots"].get(key, ())
    held = [t for t in lots if supply.hold_of(_text(t.cell("qc_status").value)
                                       if t.cell("qc_status") else None)]
    row.values["received_lots"] = len(lots) or None
    row.values["lots_on_hold"] = len(held) if lots else None
    for col, of in (("received_lots", lots), ("lots_on_hold", lots)):
        _column_reads(row, col, (r.object_id for t in of for r in t.members))
    # sales orders with a line of it (the one order status rule: Order.status)
    orders = facts["orders"].get(key, {})
    row.values["orders"] = len(orders) or None
    row.values["open_orders"] = sum(1 for o, _l, _c in orders.values() if o.status == "open") \
        if orders else None
    custs = set().union(*(c for _o, _l, c in orders.values())) if orders else set()
    row.values["customers"] = len(custs) or None
    dates = [d for o, _l, _c in orders.values() for d in (o.ordered_on,) if d]
    row.values["last_order_date"] = max(dates) if dates else None
    oids = [r.object_id for o, ln, _c in orders.values() for r in o.thing.members] + \
        [ln for _o, ln, _c in orders.values()]
    for col in ("orders", "open_orders", "customers", "last_order_date"):
        _column_reads(row, col, oids + sorted(custs))
        for o, _l, _c in orders.values():
            for oid, handles in o.reads.items():
                row.col_reads[col][oid] |= handles
            row.col_link_marks[col] |= o.link_marks
    # supply cost: the preferred supplier item's, else the only one's
    items = facts["cost"].get(key, ())
    preferred = [r for r in items if _flag_of(r.cell("is_preferred"))]
    chosen = preferred if len(preferred) == 1 else list(items) if len(items) == 1 else []
    if chosen:
        money_of(row, Thing(chosen), "supply_cost_per_kg", "system_cost_per_kg")
        _column_reads(row, "supply_cost_per_kg", (r.object_id for r in items))
        _column_reads(row, "supply_cost_per_kg_currency", (r.object_id for r in items))
    else:
        row.values["supply_cost_per_kg"] = row.values["supply_cost_per_kg_currency"] = None


def _flag_of(cell: Cell | None) -> bool:
    text = (_text(cell.value) if cell is not None else None) or ""
    return text.lower() in ("true", "t", "1", "yes")
