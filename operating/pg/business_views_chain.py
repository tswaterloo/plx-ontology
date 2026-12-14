"""Typed supply-chain views (PLAN-A18 Part 2): ``biz.receipts``, ``biz.assembly_orders``,
and ``biz.lots`` — one row per real thing (Portal, FileMaker, Sage and Business Central
copies joined by settled identity links), plain columns, door v2 permissions and lineage on
every row.

Registered by ``operating.pg.business_views`` after its own helpers and
``business_views_supply`` (import ``business_views``, never this module first)."""
from __future__ import annotations

import datetime as dt
import json
import re
from collections import defaultdict
from decimal import Decimal
from typing import Iterator, Mapping, Sequence

from operating.pg.record_class import bc_only, classify
from operating.pg.business_views import (
    Cell, Reader, Rec, Row, Stated, Thing, _rep_handle, _text, fill, fill_stated, handle_col,
    name_linked, party_handle, pick, stated_cols, to_currency, to_date, to_decimal, view)
from operating.pg.business_views_links import (
    resolve_two_hop_po, set_col_handle, single_linked_with_marks,
)
from operating.pg.business_views_supply import (
    ORDER_SUPPLIER_DOC, ORDER_SUPPLIER_MEMOS, ORDER_SUPPLIER_READS, PO_PROPS, billed_suppliers,
    hold_of, order_supplier, product_things, purchase_model, issued, supplier_things)

# --------------------------------------------------------------------------- shared helpers


def _single_linked(row: Row, ends: Sequence[tuple[str, str]],
                   things: Mapping[str, Thing]) -> Thing | None:
    """Resolve a single uniquely linked ``Thing`` from ``ends`` (``(target_oid, link_marks)``),
    folding its link markings and member audience keys into ``row``."""
    linked: dict[str, Thing] = {}
    link_marks: set[str] = set()
    for target_oid, lmarks in ends:
        t = things.get(target_oid)
        if t is not None:
            linked[t.rep.object_id] = t
            link_marks.add(lmarks)
    if len(linked) != 1:
        return None
    thing = next(iter(linked.values()))
    for lm in link_marks:
        row.marks.add(lm)
    row.add_thing(thing)
    return thing


def _fill_num(row: Row, thing: Thing, col: str, prop: str) -> Decimal | None:
    """Fill a numeric column from ``prop`` (using ``cell.num`` when present, else ``to_decimal``)."""
    row.contest(col, thing, prop)
    cell, crec = pick(thing, prop)
    val = to_decimal(cell.num if cell is not None and cell.num is not None
                     else cell.value if cell is not None else None)
    row.read(cell, col, val, rec=crec)
    return val


def _merge_marks(raw_marks: Sequence[str]) -> str | None:
    merged: set[str] = set()
    for raw in raw_marks:
        if not raw or raw == "[]":
            continue
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = [raw]
        if isinstance(parsed, list):
            merged.update(str(m) for m in parsed if m)
        elif parsed:
            merged.add(str(parsed))
    return json.dumps(sorted(merged)) if merged else None


# --------------------------------------------------------------------------- receipts

RECEIPT_PROPS = (
    "sage_receipt_number", "bc_number", "received_date", "fm_status",
    "po_reference", "bc_order_number", "vendor_number", "currency",
)
RECEIPT_PO_LINK = "Receipt.receives"
RECEIPT_SUPPLIER_LINK = "Receipt.supplied_by"
RECEIPT_LINE_LINK = "ReceiptLine.line_of"
PO_SUPPLIER_LINK = "PurchaseOrder.ordered_from"
RL_PO_LINE_LINK = "ReceiptLine.receives_line"
PO_LINE_PO_LINK = "PurchaseOrderLine.line_of"


def _po_of_lines(row: Row, line_oids: Sequence[str], rl_to_pol: Mapping[str, Sequence],
                 pol_to_po: Mapping[str, Sequence], po_by_id: Mapping[str, Thing],
                 pol_recs: Mapping[str, Rec]) -> Thing | None:
    """The one purchase order a receipt's own lines were received against (each line's PO line,
    that line's order: ``resolve_two_hop_po``), for a receipt naming no order itself (a
    FileMaker receiving header that names no PO item): every line naming a PO line names that
    one order's, else none. The PO lines and links read join the row's class."""
    po_thing, marks, used = resolve_two_hop_po(dict.fromkeys(line_oids), rl_to_pol, pol_to_po,
                                               po_by_id, pol_recs)
    if po_thing is None:
        return None
    row.marks |= {m for m in marks if m}
    for rec in used:
        row.add_thing(Thing([rec]))
    row.add_thing(po_thing)
    return po_thing


@view("receipts", "Every purchase receipt once (Sage PO, FileMaker and Business Central "
      "copies joined by settled identity links), with its received date, status, linked "
      "purchase order, supplier, currency, and line count / total received quantity. "
      "Business Central-only receipts carry pilot = true.",
      [("receipt_number", "text", "receipt number (Sage sage_receipt_number, else BC bc_number); "
        "NULL for a FileMaker receipt: FileMaker's receiving header (public.receipt) states no "
        "number of its own"),
       ("received_date", "date", "the date the receipt was received"),
       ("status", "text", "receipt status as stated (FileMaker fm_status)"),
       ("po_number", "text", "purchase order number (from linked PO via Receipt.receives, "
        "else Sage po_reference, else BC bc_order_number)"),
       ("supplier", "text", "supplier name (via Receipt.supplied_by, else the linked PO's "
        "supplier: " + ORDER_SUPPLIER_DOC + ")"),
       ("vendor_number", "text", "vendor number as stated (BC vendor_number, else linked "
        "supplier's code)"),
       ("currency", "currency", "receipt currency, when stated"),
       ("line_count", "integer", "number of linked receipt lines (via ReceiptLine.line_of)"),
       ("total_received_qty", "numeric", "sum of received_quantity across linked receipt lines; "
        "NULL when no line states a numeric quantity"),
       ("po_handle", "text", "handle of the linked purchase order (join purchase_orders on "
        "handle), when uniquely linked (Receipt.receives); else the one order its own lines "
        "were received against (ReceiptLine.receives_line to PurchaseOrderLine.line_of), when "
        "every line that names a PO line names that order's"),
       handle_col("supplier", f"the receipt's {RECEIPT_SUPPLIER_LINK} link (else linked PO's)")],
      reads=("Receipt", "ReceiptLine", "PurchaseOrder", "PurchaseOrderLine", "Supplier",
             *ORDER_SUPPLIER_READS),
      memos=("suppliers", "purchase_orders", *ORDER_SUPPLIER_MEMOS),
      covers=False, version=8, classed=True,
      grain=("receipt_number",))   # keep Receipt in generic records too so source measures keep working
def _receipts(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    recs = rd.records("Receipt", RECEIPT_PROPS)
    if not recs:
        return
    receipt_things = rd.clusters("Receipt", recs)
    suppliers, sthings = supplier_things(rd)
    supplied_by = rd.linked(RECEIPT_SUPPLIER_LINK, recs, suppliers)

    po_orders = purchase_model(rd, as_of)["orders"]
    po_by_id = {r.object_id: po.thing for po in po_orders.values() for r in po.thing.members}
    po_pilot_by_rep = {po.thing.rep.object_id: po.pilot for po in po_orders.values()}
    po_recs = {r.object_id: r for po in po_orders.values() for r in po.thing.members}
    receives_po = rd.linked(RECEIPT_PO_LINK, recs, po_recs)
    po_ordered_from = rd.linked(PO_SUPPLIER_LINK, po_recs, suppliers)
    po_billed = billed_suppliers(rd, po_recs)

    line_recs = rd.records("ReceiptLine", ("received_quantity",), include_empty=True)
    line_to_receipt = rd.linked(RECEIPT_LINE_LINK, line_recs, recs)
    pol_recs = rd.records("PurchaseOrderLine", ())
    rl_to_pol = rd.linked(RL_PO_LINE_LINK, line_recs, pol_recs) if pol_recs else {}
    pol_to_po = rd.linked(PO_LINE_PO_LINK, pol_recs, po_recs) if (pol_recs and po_recs) else {}
    lines_by_receipt: dict[str, list[tuple[Rec, str]]] = defaultdict(list)
    for loid, ends in line_to_receipt.items():
        lrec = line_recs[loid]
        for roid, lmarks in ends:
            lines_by_receipt[roid].append((lrec, lmarks))

    for thing in receipt_things:
        row = Row(thing)
        if fill(row, thing, "receipt_number", "sage_receipt_number") is None:
            fill(row, thing, "receipt_number", "bc_number")
        fill(row, thing, "received_date", "received_date", to_date)
        fill(row, thing, "status", "fm_status")
        fill(row, thing, "currency", "currency", to_currency)

        named = [e for m in thing.members for e in receives_po.get(m.object_id, ())]
        po_thing = _single_linked(row, named, po_by_id)
        if not named and rl_to_pol:   # names no order (one it names two of states none)
            po_thing = _po_of_lines(row, [lrec.object_id for m in thing.members
                                          for lrec, _lm in lines_by_receipt.get(m.object_id, ())],
                                    rl_to_pol, pol_to_po, po_by_id, pol_recs)
        if po_thing is not None:
            row.values["po_handle"] = _rep_handle(po_thing.rep)
            numbered_po = issued(po_thing, po_pilot_by_rep.get(po_thing.rep.object_id, False))
            if fill(row, numbered_po, "po_number", "po_number") is None:
                if fill(row, numbered_po, "po_number", "sage_po_number") is None:
                    fill(row, numbered_po, "po_number", "fm_po_number")
        else:
            row.values["po_handle"] = None
            row.values["po_number"] = None
        if row.values.get("po_number") is None:
            if fill(row, thing, "po_number", "po_reference") is None:
                fill(row, thing, "po_number", "bc_order_number")

        sup_ends = [e for m in thing.members for e in supplied_by.get(m.object_id, ())]
        sup = name_linked(row, sup_ends, sthings, "supplier")
        if sup is None and po_thing is not None:
            sup = order_supplier(row, po_thing, po_ordered_from, po_billed, sthings)
        party_handle(row, "supplier", sup)

        if fill(row, thing, "vendor_number", "vendor_number") is None and sup is not None:
            fill(row, sup, "vendor_number", "code")
        else:
            row.values.setdefault("vendor_number", None)

        seen_lines: dict[str, Rec] = {}
        qty_sum = Decimal(0)
        qty_any = False
        qty_marks: list[str] = []
        qty_cite: list[str] | None = None
        for m in thing.members:
            for lrec, lmarks in lines_by_receipt.get(m.object_id, ()):
                row.marks.add(lmarks)
                if lrec.object_id in seen_lines:
                    continue
                seen_lines[lrec.object_id] = lrec
                row.read_record(lrec.object_id, "*")
                cell = lrec.cell("received_quantity")
                if cell is not None:
                    val = to_decimal(cell.num if cell.num is not None else cell.value)
                    if val is not None:
                        qty_sum += val
                        qty_any = True
                        if qty_cite is None:
                            qty_cite = [cell.handle, cell.field_path]
                        if cell.marks not in ("", "[]"):
                            qty_marks.append(cell.marks)
        row.values["line_count"] = len(seen_lines)
        row.values["total_received_qty"] = qty_sum if qty_any else None
        if qty_any and qty_cite is not None:
            row.cites["total_received_qty"] = qty_cite
            merged = _merge_marks(qty_marks)
            if merged:
                row.col_marks["total_received_qty"] = merged

        classify(row, rd, pilot=bc_only(thing.members), labels=("receipt_number", "po_number"),
                 parties=("supplier",))
        yield row


# --------------------------------------------------------------------------- assembly_orders

ASSEMBLY_ORDER_PROPS = (
    "code", "mo_code", "ao_code", "status", "pick_request_status",
    "scheduled_date", "realized_date", "start_date",
    "expected_quantity", "ordered_pieces", "ordered_boxes", "sample_quantity",
    "lot_number", "created_by_account", "final_quantity", "quality_status", "deleted_at",
)
_AO_SYSTEMS = ("filemaker", "portal")
# each system's own statements of an assembly / manufacturing order (``fill_stated``): a
# Portal planning order no FileMaker order is linked to says so by its source_systems and
# shows no FileMaker value; a Portal order's soft delete (deleted_at) is the Portal's own
AO_STATED = (
    Stated("status", "text", {s: "status" for s in _AO_SYSTEMS}, "order status word"),
    Stated("scheduled_date", "date", {s: "scheduled_date" for s in _AO_SYSTEMS},
           "scheduled production date"),
    Stated("realized_date", "date", {s: "realized_date" for s in _AO_SYSTEMS},
           "realized (completed) date"),
    Stated("expected_quantity", "numeric", {s: "expected_quantity" for s in _AO_SYSTEMS},
           "expected quantity"),
    Stated("final_quantity", "numeric", {s: "final_quantity" for s in _AO_SYSTEMS},
           "final (actual) quantity"),
    Stated("quality_status", "text", {"filemaker": "quality_status"}, "QC status word"),
    Stated("start_date", "date", {"portal": "start_date"}, "scheduled start date"),
    Stated("deleted_at", "date", {"portal": "deleted_at"},
           "day the order was deleted in the Portal (a soft delete: the record is kept)"),
)
AO_PRODUCT_LINK = "AssemblyOrder.makes"
AO_BATCH_LINKS = ("AssemblyOrder.fills_from", "AssemblyOrder.for_batch")


@view("assembly_orders", "Every assembly / manufacturing order once (Portal and FileMaker "
      "copies joined by settled identity links; source_systems says which hold one: a Portal-only "
      "order has no FileMaker counterpart linked), with the finished product it makes, status, "
      "scheduled and realized dates, quantities (expected, pieces, boxes, samples), and "
      "linked bulk batch / lot.",
      [("order_number", "text", "assembly order code (code, else mo_code, else ao_code)"),
       ("status", "text", "assembly order status as stated (Realized, RELEASED, Cancelled, ...)"),
       ("pick_request_status", "text", "pick request status as stated (Portal)"),
       ("product", "text", "finished product name (via AssemblyOrder.makes)"),
       ("item_code", "text", "finished product item code"),
       ("scheduled_date", "date", "scheduled production date"),
       ("realized_date", "date", "realized / completed production date"),
       ("start_date", "date", "production start date, when stated"),
       ("expected_quantity", "numeric", "expected production quantity"),
       ("ordered_pieces", "numeric", "ordered pieces"),
       ("ordered_boxes", "numeric", "ordered boxes"),
       ("sample_quantity", "numeric", "sample quantity"),
       ("batch_code", "text", "linked bulk batch code (via fills_from / for_batch)"),
       ("lot_number", "text", "lot number (order lot_number, else linked batch's lot_number)"),
       ("created_by", "text", "account that created the assembly order (FileMaker)"),
       ("product_handle", "text", "handle of the linked finished product (join products on handle)"),
       ("batch_handle", "text", "handle of the linked bulk batch (join batches on handle)"),
       *stated_cols(AO_STATED)],
      reads=("AssemblyOrder", "Product", "Batch"),
      memos=("products",),
      covers=False, version=8,
      grain=("order_number",))   # keep AssemblyOrder in generic records too so source measures keep working
def _assembly_orders(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    recs = rd.records("AssemblyOrder", ASSEMBLY_ORDER_PROPS)
    if not recs:
        return
    ao_things = rd.clusters("AssemblyOrder", recs)
    products, pthings = product_things(rd)
    makes = rd.linked(AO_PRODUCT_LINK, recs, products)

    batch_recs = rd.records("Batch", ("batch_code", "batch_number", "lot_number"))
    batch_things = rd.clusters("Batch", batch_recs)
    batch_by_id = {r.object_id: t for t in batch_things for r in t.members}
    batch_links = [rd.linked(lt, recs, batch_recs) for lt in AO_BATCH_LINKS]

    for thing in ao_things:
        row = Row(thing)
        if fill(row, thing, "order_number", "code") is None:
            if fill(row, thing, "order_number", "mo_code") is None:
                fill(row, thing, "order_number", "ao_code")
        fill(row, thing, "status", "status")
        fill(row, thing, "pick_request_status", "pick_request_status")

        ao_ends = [e for m in thing.members for e in makes.get(m.object_id, ())]
        fm_ends = [e for m in thing.members if m.binding == "portal.fm_assembly_order"
                   for e in makes.get(m.object_id, ())]
        product = name_linked(row, ao_ends, pthings, "product", of_record=fm_ends)
        if product is None and ao_ends:
            # Portal FM-migration copies (fm-mo-* -> app_product:fm-fp-*) may remain
            # unmerged from the canonical app_product even when both name the same product.
            held_prods = [(c, lmarks) for c, lmarks in ao_ends if c in pthings]
            uniq = {pthings[c].rep.object_id: pthings[c] for c, _ in held_prods}
            names = {
                (_text(pick(pt, "name")[0].value) or "").strip().lower()
                for pt in uniq.values()
                if pick(pt, "name")[0] is not None
            }
            names.discard("")
            if len(uniq) > 1 and len(names) == 1:
                chosen = sorted(
                    uniq.values(),
                    key=lambda pt: (":fm-fp-" in pt.rep.object_id, pt.rep.object_id),
                )[0]
                for _c, lmarks in held_prods:
                    row.marks.add(lmarks)
                row.add_thing(chosen)
                cell, prec = pick(chosen, "name")
                row.read(cell, "product", _text(cell.value) if cell else None, rec=prec)
                product = chosen
        if product is not None:
            row.values["product_handle"] = _rep_handle(product.rep)
            if fill(row, product, "item_code", "code") is None:
                fill(row, product, "item_code", "erp_code")
        else:
            row.values["product_handle"] = None
            row.values["item_code"] = None

        fill(row, thing, "scheduled_date", "scheduled_date", to_date)
        fill(row, thing, "realized_date", "realized_date", to_date)
        fill(row, thing, "start_date", "start_date", to_date)
        for col in ("expected_quantity", "ordered_pieces", "ordered_boxes", "sample_quantity"):
            _fill_num(row, thing, col, col)

        b_ends = [e for bm in batch_links for m in thing.members
                  for e in bm.get(m.object_id, ())]
        batch_thing = _single_linked(row, b_ends, batch_by_id)
        if batch_thing is not None:
            row.values["batch_handle"] = _rep_handle(batch_thing.rep)
            if fill(row, batch_thing, "batch_code", "batch_code") is None:
                fill(row, batch_thing, "batch_code", "batch_number")
        else:
            row.values["batch_handle"] = None
            row.values["batch_code"] = None

        if fill(row, thing, "lot_number", "lot_number") is None and batch_thing is not None:
            fill(row, batch_thing, "lot_number", "lot_number")
        else:
            row.values.setdefault("lot_number", None)

        fill(row, thing, "created_by", "created_by_account")
        fill_stated(row, thing, AO_STATED)
        yield row


# --------------------------------------------------------------------------- lots

LOT_PROPS = ("lot_number", "lot_text", "qc_status", "expiry_date")
LOT_PRODUCT_LINK = "Lot.of_item"
LOT_RECEIPT_LINK = "Lot.received_in"
LOT_QC_RL_LINK = "Lot.qc_decided_receipt_line"
RL_LOT_LINK = "ReceiptLine.received_lot"
RL_PO_LINE_LINK = "ReceiptLine.receives_line"
PO_LINE_PO_LINK = "PurchaseOrderLine.line_of"
_LAB_YYDDD_RE = re.compile(r"^([12][0-9])(\d{3})(?:-|$)")
_PKG_YYDDD_RE = re.compile(r"^([12][0-9])(\d{3})-(\d{1,2})$")
_FM_PKG_LOT_BINDING = "portal.fm_receipt_packaging.lotnoqc"


def _yyddd_date(raw: str | None, *, require_seq: bool = False, min_year: int = 2010,
                max_date: dt.date | None = None) -> dt.date | None:
    """Parse Petra's QC Julian receiving code (``YYDDD-N``, e.g. ``26330-5`` -> 2026-11-26)."""
    val = _text(raw)
    if not val:
        return None
    m = (_PKG_YYDDD_RE if require_seq else _LAB_YYDDD_RE).match(val)
    if not m:
        return None
    year = 2000 + int(m.group(1))
    doy = int(m.group(2))
    if year < min_year or not (1 <= doy <= 366):
        return None
    try:
        parsed = dt.date(year, 1, 1) + dt.timedelta(days=doy - 1)
    except ValueError:
        return None
    if parsed.year != year or (max_date is not None and parsed > max_date):
        return None
    return parsed


def _lot_key_number(thing: Thing) -> str | None:
    for prop in ("lot_number", "lot_text"):
        cell, _ = pick(thing, prop)
        val = _text(cell.value) if cell is not None else None
        if val is not None:
            return val
    return None


def lot_things(rd: Reader) -> tuple[dict[str, Rec], list[Thing], dict[str, Thing]]:
    """Every real lot once, collapsing duplicate ``Lot`` records that share ``(lot_number,
    product)`` across multiple FileMaker receiving lines of the same supplier lot.
    Memoised as ``"lots"`` so ``biz.lots`` and ``biz.receipt_lines.lot_handle`` share one
    canonical lot handle."""
    def make() -> tuple[dict[str, Rec], list[Thing], dict[str, Thing]]:
        recs = rd.records("Lot", LOT_PROPS)
        if not recs:
            return {}, [], {}
        raw_things = rd.clusters("Lot", recs)
        products, pthings = product_things(rd)
        of_item = rd.linked(LOT_PRODUCT_LINK, recs, products)
        grouped: dict[tuple[str, str], list[Thing]] = defaultdict(list)
        ungrouped: list[Thing] = []
        for t in raw_things:
            lnum = _lot_key_number(t)
            prods = {pthings[c].rep.object_id
                     for m in t.members for c, _lm in of_item.get(m.object_id, ())
                     if c in pthings}
            if lnum is not None and len(prods) == 1:
                grouped[(lnum, next(iter(prods)))].append(t)
            else:
                ungrouped.append(t)
        collapsed: list[Thing] = list(ungrouped)
        for group in grouped.values():
            if len(group) == 1:
                collapsed.append(group[0])
                continue
            members_by_id: dict[str, Rec] = {}
            link_marks: set[str] = set()
            merged_by: set[str] = {"lot_item_key"}
            for t in group:
                for m in t.members:
                    members_by_id.setdefault(m.object_id, m)
                link_marks |= t.link_marks
                merged_by |= t.merged_by
            members = [members_by_id[k] for k in sorted(members_by_id)]
            collapsed.append(Thing(members, link_marks, merged_by))
        collapsed.sort(key=lambda t: t.rep.object_id)
        by_id = {r.object_id: t for t in collapsed for r in t.members}
        return recs, collapsed, by_id
    return rd.memo("lots", make)


def _qc_rank(status: str | None) -> int:
    """Prefer active QC hold/quarantine > released > rejected > expired > finished > other."""
    hold = hold_of(status)
    if hold is True:
        return 0
    if hold is False:
        return 1
    word = (status or "").strip().lower()
    if "reject" in word:
        return 2
    if "expir" in word:
        return 3
    if "finish" in word:
        return 4
    return 5


def _pick_qc_status(thing: Thing) -> tuple[Cell | None, Rec | None]:
    best: tuple[int, str, Cell, Rec] | None = None
    for rec in thing.members:
        cell = rec.cell("qc_status")
        val = _text(cell.value) if cell is not None else None
        if val is None or cell is None:
            continue
        cand = (_qc_rank(val), rec.object_id, cell, rec)
        if best is None or cand[:2] < best[:2]:
            best = cand
    return (best[2], best[3]) if best is not None else (None, None)


def _pick_earliest_date(recs: Sequence[Rec], prop: str) -> tuple[dt.date | None, Cell | None, Rec | None]:
    best: tuple[dt.date, str, Cell, Rec] | None = None
    for rec in recs:
        cell = rec.cell(prop)
        val = to_date(cell.value) if cell is not None else None
        if val is None or cell is None:
            continue
        cand = (val, rec.object_id, cell, rec)
        if best is None or cand[:2] < best[:2]:
            best = cand
    return (best[0], best[2], best[3]) if best is not None else (None, None, None)


def _pick_receipt(
    ends: Sequence[tuple[str, str]], rec_by_id: Mapping[str, Thing]
) -> tuple[Thing | None, dt.date | None, set[str]]:
    """Choose the earliest dated ``Receipt`` reachable via ``ends`` (or the unique undated
    receipt when none is dated), returning ``(thing, received_date, link_marks)``."""
    marks_by_rep: dict[str, set[str]] = defaultdict(set)
    things_by_rep: dict[str, Thing] = {}
    for oid, lmarks in ends:
        rt = rec_by_id.get(oid)
        if rt is not None:
            rep_id = rt.rep.object_id
            things_by_rep[rep_id] = rt
            marks_by_rep[rep_id].add(lmarks)
    if not things_by_rep:
        return None, None, set()
    dated: list[tuple[dt.date, str, Thing]] = []
    for rep_id, rt in things_by_rep.items():
        dcell, _ = pick(rt, "received_date")
        rdate = to_date(dcell.value) if dcell is not None else None
        if rdate is not None:
            dated.append((rdate, rep_id, rt))
    if dated:
        dated.sort(key=lambda x: (x[0], x[1]))
        rdate, rep_id, rt = dated[0]
        return rt, rdate, marks_by_rep[rep_id]
    if len(things_by_rep) == 1:
        rep_id, rt = next(iter(things_by_rep.items()))
        return rt, None, marks_by_rep[rep_id]
    return None, None, set()


def _fill_receipt(row: Row, rec_thing: Thing, link_marks: set[str]) -> None:
    for lm in link_marks:
        row.marks.add(lm)
    row.add_thing(rec_thing)
    row.values["receipt_handle"] = _rep_handle(rec_thing.rep)
    fill(row, rec_thing, "received_date", "received_date", to_date)
    if fill(row, rec_thing, "receipt_number", "sage_receipt_number") is None:
        fill(row, rec_thing, "receipt_number", "bc_number")


@view("lots", "Every received raw-material and packaging lot once (FileMaker QC lot records "
      "joined by settled identity links and collapsed per (lot_number, item) across partial "
      "deliveries), with its item, QC status (on_hold: QC holds or quarantines it), expiry "
      "date, lab ID, and receipt date (from linked receipt, linked PO receipt, or Petra's "
      "YYDDD-N QC receiving code).",
      [("lot_number", "text", "lot number (lot_number, else lot_text)"),
       ("product", "text", "item name (via Lot.of_item)"),
       ("item_code", "text", "item code"),
       ("qc_status", "text", "QC status as stated (Finished, Released, Expired, Quarantine, "
        "Rejected)"),
       ("on_hold", "boolean", "from qc_status: true when it says hold or quarantine, false "
        "when it says released, empty (not recorded) for any other word"),
       ("status", "text", "the lot's one state from QC and what is left: rejected, on_hold "
        "(QC quarantine), consumed (nothing remains, or QC says finished), expired (QC says "
        "expired), released; empty when QC states nothing or a word outside its enumeration. "
        "Stored without the date: a released lot past its expiry reads expired when it is "
        "read (record_lists.LOT_STATE_SQL), never from this column alone"),
       ("status_reason", "text", "the data conflict or gap behind it, if any: "
        "qc_status_unknown (a QC word outside its enumeration), "
        "finished_quantity_remains (QC says finished, the ledger shows quantity), "
        "expiry_before_receipt (the expiry is before the receipt, kept as stated), "
        "expiry_placeholder (the stated expiry was a 'does not expire' date and reads as none)"),
       ("remaining_quantity", "numeric", "quantity remaining: the net of the FileMaker "
        "raw-material ledger's moves of the lot's lab ID; NULL when no ledger states the lot "
        "(packaging and bulk lots, a lab ID with a move naming no item), never 0"),
       ("remaining_unit", "text", "unit of remaining_quantity (the ledger's, else the item's)"),
       ("expiry_date", "date", "lot expiry date (Lot.expiry_date, else linked receipt line's); "
        "a date over 30 years away is a placeholder and reads as none (status_reason says so)"),
       ("received_date", "date", "receipt date (from linked receipt, same-PO receipt, or "
        "Petra's YYDDD-N QC receiving code)"),
       ("receipt_number", "text", "linked receipt number (Sage sage_receipt_number, else BC "
        "bc_number)"),
       ("lab_id", "text", "QC lab identifier (from linked receipt line)"),
       ("product_handle", "text", "handle of the linked item (join products on handle)"),
       ("receipt_handle", "text", "handle of the linked receipt (join receipts on handle)"),
       ("receipt_line_handle", "text", "handle of the linked receipt line (join receipt_lines on handle)"),
       ("po_handle", "text", "handle of the linked purchase order (via receipt line or receipt)")],
      reads=("Lot", "Product", "Receipt", "ReceiptLine", "PurchaseOrderLine", "PurchaseOrder",
             "RelPublicInventoryItem"),
      memos=("products", "lots", "lot_ledgers"),
      covers=False, version=9, classed=True,
      grain=("lot_number", "item_code"))   # keep Lot in generic records too so source measures keep working
def _lots(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    recs, collapsed_things, _ = lot_things(rd)
    if not recs:
        return
    products, pthings = product_things(rd)
    of_item = rd.linked(LOT_PRODUCT_LINK, recs, products)

    rec_recs = rd.records("Receipt", ("sage_receipt_number", "bc_number", "received_date"),
                          include_empty=True)
    rec_things = rd.clusters("Receipt", rec_recs)
    rec_by_id = {r.object_id: t for t in rec_things for r in t.members}
    received_in = rd.linked(LOT_RECEIPT_LINK, recs, rec_recs)
    received_in_lead = rd.linked(LOT_RECEIPT_LINK, recs, rec_recs, ("lead",))

    rl_recs = rd.records("ReceiptLine", ("lab_id", "expiry_date"), include_empty=True)
    rl_things = rd.clusters("ReceiptLine", rl_recs)
    rl_by_id = {r.object_id: t for t in rl_things for r in t.members}
    qc_rl = rd.linked(LOT_QC_RL_LINK, recs, rl_recs)
    rl_to_lot = rd.linked(RL_LOT_LINK, rl_recs, recs)
    lot_from_rl: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for rl_oid, ends in rl_to_lot.items():
        for lot_oid, lmarks in ends:
            lot_from_rl[lot_oid].append((rl_oid, lmarks))
    rl_to_rec = rd.linked(RECEIPT_LINE_LINK, rl_recs, rec_recs)
    rl_to_rec_lead = rd.linked(RECEIPT_LINE_LINK, rl_recs, rec_recs, ("lead",))

    # Same-PO receipt fallback (ReceiptLine -> PurchaseOrderLine -> PurchaseOrder <- Receipt)
    pol_recs = rd.records("PurchaseOrderLine", ())
    po_recs = rd.records("PurchaseOrder", ())
    po_things = rd.clusters("PurchaseOrder", po_recs)
    po_by_id = {r.object_id: t for t in po_things for r in t.members}
    rl_to_pol = rd.linked(RL_PO_LINE_LINK, rl_recs, pol_recs) if pol_recs else {}
    pol_to_po = rd.linked(PO_LINE_PO_LINK, pol_recs, po_recs) if (pol_recs and po_recs) else {}
    rec_to_po = rd.linked(RECEIPT_PO_LINK, rec_recs, po_recs) if po_recs else {}
    po_receipts: dict[str, list[tuple[Thing, dt.date, str]]] = defaultdict(list)
    for rcpt_oid, ends in rec_to_po.items():
        rt = rec_by_id.get(rcpt_oid)
        if rt is None:
            continue
        dcell, _ = pick(rt, "received_date")
        rdate = to_date(dcell.value) if dcell is not None else None
        if rdate is None:
            continue
        for po_oid, lmarks in ends:
            po_t = po_by_id.get(po_oid)
            if po_t is not None:
                po_receipts[po_t.rep.object_id].append((rt, rdate, lmarks))

    max_lab_date = as_of + dt.timedelta(days=7)
    from operating.pg import business_views_stock as stock
    ledgers = stock.lot_ledgers(rd)

    for thing in collapsed_things:
        row = Row(thing)
        if fill(row, thing, "lot_number", "lot_number") is None:
            fill(row, thing, "lot_number", "lot_text")

        product = name_linked(
            row, [e for m in thing.members for e in of_item.get(m.object_id, ())],
            pthings, "product")
        if product is not None:
            row.values["product_handle"] = _rep_handle(product.rep)
            if fill(row, product, "item_code", "code") is None:
                fill(row, product, "item_code", "erp_code")
        else:
            row.values["product_handle"] = None
            row.values["item_code"] = None

        qc_cell, qc_rec = _pick_qc_status(thing)
        qc = _text(qc_cell.value) if qc_cell is not None else None
        row.read(qc_cell, "qc_status", qc, rec=qc_rec)
        row.values["on_hold"] = hold_of(qc)
        if "qc_status" in row.cites:
            row.cites["on_hold"] = row.cites["qc_status"]
            if "qc_status" in row.col_marks:
                row.col_marks["on_hold"] = row.col_marks["qc_status"]

        # Collect all linked ReceiptLines across all member Lot records
        rl_marks: dict[str, set[str]] = defaultdict(set)
        for m in thing.members:
            ends = qc_rl.get(m.object_id, ()) or lot_from_rl.get(m.object_id, ())
            for rl_oid, lm in ends:
                if rl_oid in rl_recs:
                    rl_marks[rl_oid].add(lm)
        rl_oids = sorted(rl_marks)
        rl_list = [rl_recs[oid] for oid in rl_oids]

        # Expiry date: earliest on Lot members, else earliest on linked ReceiptLines
        exp_val, exp_cell, exp_rec = _pick_earliest_date(thing.members, "expiry_date")
        if exp_val is not None and exp_cell is not None:
            row.read(exp_cell, "expiry_date", exp_val, rec=exp_rec)
        else:
            rl_exp, rl_ecell, rl_erec = _pick_earliest_date(rl_list, "expiry_date")
            if rl_exp is not None and rl_ecell is not None and rl_erec is not None:
                row.add_thing(Thing([rl_erec]))
                for lm in rl_marks[rl_erec.object_id]:
                    row.marks.add(lm)
                row.read(rl_ecell, "expiry_date", rl_exp, rec=rl_erec)
            else:
                row.values["expiry_date"] = None

        # Lab ID: prefer a YYDDD-dated lab_id when multiple receipt lines exist
        lab_best: tuple[int, str, Cell, Rec] | None = None
        for rl_rec in rl_list:
            lcell = rl_rec.cell("lab_id")
            lval = _text(lcell.value) if lcell is not None else None
            if lval is None or lcell is None:
                continue
            rank = 0 if _yyddd_date(lval, max_date=max_lab_date) is not None else 1
            cand = (rank, rl_rec.object_id, lcell, rl_rec)
            if lab_best is None or cand[:2] < lab_best[:2]:
                lab_best = cand
        if lab_best is not None:
            _, _, lcell, lrec = lab_best
            row.add_thing(Thing([lrec]))
            for lm in rl_marks[lrec.object_id]:
                row.marks.add(lm)
            row.read(lcell, "lab_id", _text(lcell.value), rec=lrec)
        else:
            row.values["lab_id"] = None

        # Receipt & received_date: Tier 1 solid direct -> Tier 2 lead FM receipt ->
        # Tier 3 same-PO single-date receipt -> Tier 4 Petra YYDDD-N QC receiving code.
        row.values["receipt_handle"] = None
        row.values["received_date"] = None
        row.values["receipt_number"] = None

        solid_ends = [e for m in thing.members for e in received_in.get(m.object_id, ())]
        for rl_oid in rl_oids:
            solid_ends.extend(rl_to_rec.get(rl_oid, ()))
        rec_thing, rec_date, rec_lmarks = _pick_receipt(solid_ends, rec_by_id)
        chosen_rec = rec_thing
        if rec_thing is not None:
            _fill_receipt(row, rec_thing, rec_lmarks)

        if row.values.get("received_date") is None:
            lead_ends = [e for m in thing.members for e in received_in_lead.get(m.object_id, ())]
            for rl_oid in rl_oids:
                lead_ends.extend(rl_to_rec_lead.get(rl_oid, ()))
            lead_thing, lead_date, lead_lmarks = _pick_receipt(lead_ends, rec_by_id)
            if lead_thing is not None and lead_date is not None:
                _fill_receipt(row, lead_thing, lead_lmarks)
                chosen_rec = lead_thing

        if row.values.get("received_date") is None and po_receipts:
            po_cands: list[tuple[Thing, dt.date, set[str]]] = []
            for rl_oid in rl_oids:
                for pol_oid, m1 in rl_to_pol.get(rl_oid, ()):
                    for po_oid, m2 in pol_to_po.get(pol_oid, ()):
                        po_t = po_by_id.get(po_oid)
                        if po_t is None:
                            continue
                        for rt, rdate, m3 in po_receipts.get(po_t.rep.object_id, ()):
                            po_cands.append((rt, rdate, rl_marks[rl_oid] | {m1, m2, m3}))
            distinct_dates = {rdate for _rt, rdate, _ms in po_cands}
            if len(distinct_dates) == 1:
                po_cands.sort(key=lambda x: x[0].rep.object_id)
                rt, _rdate, ms = po_cands[0]
                _fill_receipt(row, rt, ms)
                chosen_rec = rt

        if row.values.get("received_date") is None:
            best_lab: tuple[dt.date, str, Cell, Rec] | None = None
            for rl_rec in rl_list:
                lcell = rl_rec.cell("lab_id")
                ldate = _yyddd_date(lcell.value if lcell is not None else None,
                                    max_date=max_lab_date)
                if ldate is not None and lcell is not None:
                    cand = (ldate, rl_rec.object_id, lcell, rl_rec)
                    if best_lab is None or cand[:2] < best_lab[:2]:
                        best_lab = cand
            if best_lab is not None:
                ldate, _, lcell, lrec = best_lab
                row.add_thing(Thing([lrec]))
                for lm in rl_marks[lrec.object_id]:
                    row.marks.add(lm)
                row.read(lcell, "received_date", ldate, rec=lrec)
            else:
                best_pkg: tuple[dt.date, str, Cell, Rec] | None = None
                for m in thing.members:
                    if m.binding != _FM_PKG_LOT_BINDING:
                        continue
                    for prop in ("lot_number", "lot_text"):
                        pcell = m.cell(prop)
                        pdate = _yyddd_date(pcell.value if pcell is not None else None,
                                            require_seq=True, min_year=2015,
                                            max_date=max_lab_date)
                        if pdate is not None and pcell is not None:
                            cand = (pdate, m.object_id, pcell, m)
                            if best_pkg is None or cand[:2] < best_pkg[:2]:
                                best_pkg = cand
                            break
                if best_pkg is not None:
                    pdate, _, pcell, prec = best_pkg
                    row.read(pcell, "received_date", pdate, rec=prec)

        placeholder = stock.expiry_is_placeholder(row.values.get("expiry_date"), as_of)
        if placeholder:
            row.values["expiry_date"] = None
        remaining = stock.fill_remaining(row, ledgers, row.values.get("lab_id"), product)
        expiry, received = row.values.get("expiry_date"), row.values.get("received_date")
        row.values["status"] = stock.lot_status(qc, remaining)
        row.values["status_reason"] = stock.lot_reason(qc, expiry, received, remaining,
                                                       placeholder)
        if "qc_status" in row.cites:
            row.cites["status"] = row.cites["qc_status"]
        # each derived column carries the lineage of every input it is read from: the state
        # reads QC and the ledger's remaining quantity (and, at read time, the expiry); the
        # reason also the dates. A reader who may not read an input may not learn it from them.
        for src in ("qc_status", "remaining_quantity", "expiry_date"):
            row.derive("status", row, src)
        for src in ("qc_status", "remaining_quantity", "expiry_date", "received_date"):
            row.derive("status_reason", row, src)

        # Canonical receipt_line_handle (prefer lab_best's receipt line, else first sorted)
        best_rl_oid = lab_best[3].object_id if lab_best is not None else (rl_oids[0] if rl_oids else None)
        best_rl_thing = rl_by_id.get(best_rl_oid) if best_rl_oid is not None else None
        set_col_handle(
            row, "receipt_line_handle", best_rl_thing,
            rl_marks.get(best_rl_oid, set()) if best_rl_oid is not None else (),
        )

        # Transitive po_handle (ReceiptLine -> PurchaseOrderLine -> PO, else Receipt -> PO)
        po_thing, po_lmarks, used_pols = resolve_two_hop_po(
            rl_oids, rl_to_pol, pol_to_po, po_by_id, pol_recs)
        if po_thing is not None:
            rl_all_marks = set().union(*(rl_marks[oid] for oid in rl_oids if oid in rl_to_pol))
            rl_extra = [oid for oid in rl_oids if oid in rl_to_pol] + [r.object_id for r in used_pols]
            set_col_handle(row, "po_handle", po_thing, po_lmarks | rl_all_marks, extra_oids=rl_extra)
        elif chosen_rec is not None:
            po_thing, po_lmarks = single_linked_with_marks(
                [e for m in chosen_rec.members for e in rec_to_po.get(m.object_id, ())], po_by_id)
            set_col_handle(
                row, "po_handle", po_thing, po_lmarks,
                extra_oids=[m.object_id for m in chosen_rec.members] if po_thing is not None else (),
            )
        else:
            row.values["po_handle"] = None

        classify(row, rd, pilot=bc_only(thing.members),
                 labels=("lot_number", "item_code", "product"))
        yield row


from operating.pg import business_views as _bv  # noqa: E402
_bv._register_submodules()
