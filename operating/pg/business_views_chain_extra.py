"""Typed supply-chain views (PLAN-A18 Part 3): ``biz.receipt_lines``, ``biz.quotes``,
and ``biz.freight_bills`` — one row per real thing, plain columns, door v2 permissions
and lineage on every row.

Registered by ``operating.pg.business_views`` after ``business_views_chain``
(import ``business_views``, never this module first)."""
from __future__ import annotations

import datetime as dt
import json
from collections import defaultdict
from typing import Any, Iterator, Mapping, Sequence

from operating.pg.record_class import bc_only, classify
from operating.pg.business_views import (
    BUSINESS_SCHEMES, IDENTITY_TIERS, NEVER_AUTHORITY_LINEAGES, SOLID_TIERS,
    Cell, Reader, Rec, Row, Thing, _binds, _marks, _marks_size, _rep_handle, _text,
    binding_rank, customer_things, fill, money, name_linked, party_handle, pick,
    to_date, unique_things, view)
from operating.pg.business_views_contract import RECORD_GRAIN
from operating.pg.business_views_chain import (
    LOT_PRODUCT_LINK, LOT_QC_RL_LINK, PO_SUPPLIER_LINK, _fill_num, _single_linked, lot_things,
)
from operating.pg.business_views_links import (
    PoNumbers, build_supplier_name_index, build_unique_index, coa_mail_parties,
    extract_ref_tokens, norm_lot, norm_upper, resolve_solid_then_lead, resolve_two_hop_po,
    set_col_handle, single_linked_with_marks,
)
from operating.pg.business_views_supply import (
    ORDER_SUPPLIER_MEMOS, ORDER_SUPPLIER_READS, PO_PROPS, billed_suppliers, order_supplier_of,
    product_things, purchase_model, record_first, supplier_things,
)

DOC_SCHEMES = BUSINESS_SCHEMES + ("graph-mail", "sharepoint")


# --------------------------------------------------------------------------- document-scheme helpers

def _doc_records(rd: Reader, object_type: str, props: Sequence[str]) -> dict[str, Rec]:
    """Read held records of ``object_type`` including ``graph-mail`` and ``sharepoint``
    document-extracted objects (same authority, removal, and marking rules as
    ``Reader.records``)."""
    gone = rd.removed(object_type) | rd.hidden()
    out: dict[str, Rec] = {}
    pool: dict[Any, Any] = {}
    same = pool.setdefault
    rows = rd._rows(
        "SELECT o.object_id, o.binding_id, o.audience_key, v.l1_handle, v.markings AS vm, "
        "COALESCE(s.lineage, v.lineage) AS lineage, f.property, f.field_path, c.value, "
        "c.value_num, c.currency, k.authority_rank, k.markings AS km, k.unit, k.tax_basis "
        "FROM objects o JOIN object_versions v ON v.object_id = o.object_id "
        "AND v.superseded_at IS NULL "
        "JOIN value_sources s ON s.ver = v.ver AND s.superseded_at IS NULL "
        "CROSS JOIN LATERAL (SELECT c.value, c.value_num, c.currency, c.field, c.kind "
        "FROM value_cells c WHERE c.src = s.src OFFSET 0) c "
        "JOIN value_fields f ON f.field = c.field "
        "JOIN value_kinds k ON k.kind = c.kind "
        f"WHERE o.object_type = :t AND f.property IN ({_marks('p', props)})",
        {"t": object_type, **_binds("p", props)})
    for row in rows:
        oid = row["object_id"]
        if oid in gone:
            continue
        handle = row["l1_handle"]
        if handle is None or handle.split("://", 1)[0] not in DOC_SCHEMES:
            continue
        rec = out.get(oid)
        if rec is None:
            rec = out[oid] = Rec(oid, object_type, row["binding_id"] or "",
                                 row["audience_key"] or "")
        handle = same(handle, handle)
        rec.handles[handle] = same(row["vm"] or "[]", row["vm"] or "[]")
        lineage = row["lineage"]
        if lineage:
            lineage = same(lineage, lineage)
            rec.lineages.add(lineage)
        rec.cells.setdefault(same(row["property"], row["property"]), []).append(Cell(
            row["value"], row["value_num"], same(row["currency"], row["currency"]),
            same(row["field_path"] or "", row["field_path"] or ""),
            row["authority_rank"] if row["authority_rank"] is not None else 1 << 30,
            same(row["km"] or "[]", row["km"] or "[]"), handle,
            same(row["unit"], row["unit"]), same(row["tax_basis"], row["tax_basis"]),
            lineage))
    for rec in out.values():
        for cells in rec.cells.values():
            cells.sort(key=lambda c: (c.rank, _marks_size(rec.handles.get(c.handle, "")),
                                      c.field_path, c.handle, str(c.value)))
    return out


def _doc_link_rows(rd: Reader, link_types: Sequence[str],
                   tiers: Sequence[str] | None) -> list[tuple[str, str, str, str, str]]:
    """Live links of ``link_types`` at ``tiers`` whose evidence handles are in ``DOC_SCHEMES``."""
    if not link_types:
        return []
    rows = rd._rows(
        "SELECT l.from_object, l.to_object, l.markings, l.link_type, l.evidence_handles, "
        f"l.tier FROM links l WHERE l.link_type IN ({_marks('lt', link_types)}) "
        "AND l.superseded_at IS NULL "
        + ("" if tiers is None else f"AND l.tier IN ({_marks('ti', tiers)}) ")
        + "AND l.from_object <> l.to_object",
        {**_binds("lt", link_types), **_binds("ti", tiers or ())})
    out = []
    for row in rows:
        try:
            ev = json.loads(row["evidence_handles"] or "[]")
        except ValueError:
            continue
        if any(not isinstance(h, str) or h.split("://", 1)[0] not in DOC_SCHEMES
               for h in ev or ()):
            continue
        out.append((row["from_object"], row["to_object"], row["markings"] or "[]",
                    row["link_type"], row["tier"]))
    return out


def _doc_linked(rd: Reader, link_type: str, ends: Mapping[str, Any], targets: Mapping[str, Any],
                tiers: Sequence[str] = SOLID_TIERS) -> dict[str, list[tuple[str, str]]]:
    """``from_object -> [(to_object, link_markings)]`` accepting ``DOC_SCHEMES`` evidence."""
    out: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for a, b, marks, _, _t in _doc_link_rows(rd, [link_type], tiers):
        if a in ends and b in targets:
            out[a].append((b, marks))
    for v in out.values():
        v.sort()
    return out


def _doc_clusters(rd: Reader, object_type: str, recs: Mapping[str, Rec]) -> list[Thing]:
    """Identity-link clusters for document-extracted types accepting ``DOC_SCHEMES`` evidence."""
    parent: dict[str, str] = {oid: oid for oid in recs}
    link_marks: dict[str, set[str]] = defaultdict(set)

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    never = set(NEVER_AUTHORITY_LINEAGES)
    for a, b, marks, _, _tier in _doc_link_rows(rd, rd.identity_types(object_type), IDENTITY_TIERS):
        if a not in recs or b not in recs:
            continue
        if recs[a].lineages & never or recs[b].lineages & never:
            continue
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb
        link_marks[a].add(marks)

    groups: dict[str, list[Rec]] = defaultdict(list)
    for oid in sorted(recs):
        groups[find(oid)].append(recs[oid])
    things = []
    for members in groups.values():
        members.sort(key=lambda r: (binding_rank(r.binding), r.object_id))
        marks = set().union(*(link_marks.get(r.object_id, set()) for r in members))
        things.append(Thing(members, marks))
    things.sort(key=lambda t: t.rep.object_id)
    return things


# --------------------------------------------------------------------------- receipt_lines

RECEIPT_LINE_PROPS = (
    "received_quantity", "supplier_lot_number", "lab_id", "expiry_date",
    "bc_unit_cost", "line_type",
)
RL_RECEIPT_LINK = "ReceiptLine.line_of"
RL_ITEM_LINK = "ReceiptLine.for_item"
RL_LOT_LINK = "ReceiptLine.received_lot"
RL_PO_LINE_LINK = "ReceiptLine.receives_line"
PO_LINE_PO_LINK = "PurchaseOrderLine.line_of"
RECEIPT_PO_LINK = "Receipt.receives"


@view("receipt_lines",
      "Every purchase receipt line once (Sage, FileMaker, and BC), with linked receipt, PO, "
      "product, quantity, unit cost, and lot.",
      [("receipt_number", "text", "linked receipt number (Sage sage_receipt_number, else BC bc_number)"),
       ("received_date", "date", "received date from the linked receipt"),
       ("po_number", "text", "purchase order number from linked receipt or PO"),
       ("product", "text", "item name (via ReceiptLine.for_item)"),
       ("item_code", "text", "item code from linked product"),
       ("received_quantity", "numeric", "received quantity as stated"),
       ("unit", "text", "unit of measure on received_quantity, when stated"),
       ("unit_cost", "money", "unit cost in its currency (BC bc_unit_cost), when stated"),
       ("line_type", "text", "line type as stated (BC line_type)"),
       ("lot_number", "text", "lot number (linked Lot, else supplier_lot_number)"),
       ("lab_id", "text", "QC lab identifier (FileMaker lab_id)"),
       ("expiry_date", "date", "expiry date as stated"),
       ("receipt_handle", "text", "handle of linked receipt (join receipts on handle): Sage "
        "and BC by their line keys; a FileMaker line by its receipt key (idreceipt, which "
        "FileMaker fills on few lines), else the one FileMaker receiving header naming the PO "
        "item the line received (a lead). NULL for a FileMaker line received under no header "
        "(it names no PO item, or one no header names) or a PO item two headers name: "
        "FileMaker states no receipt for it, not a missing link"),
       ("po_handle", "text", "handle of linked purchase order (join purchase_orders on "
        "handle): its receipt's order, else the order of the PO line it received "
        "(ReceiptLine.receives_line); NULL for a FileMaker line naming no PO item"),
       ("product_handle", "text", "handle of linked item (join products on handle)"),
       ("lot_handle", "text", "handle of linked lot (join lots on handle)")],
      reads=("ReceiptLine", "Receipt", "PurchaseOrderLine", "PurchaseOrder", "Product", "Lot"),
      memos=("products", "lots", "purchase_orders"),
      covers=False, version=6, classed=True, grain=RECORD_GRAIN)
def _receipt_lines(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    recs = rd.records("ReceiptLine", RECEIPT_LINE_PROPS)
    if not recs:
        return
    rl_things = rd.clusters("ReceiptLine", recs)

    rec_recs = rd.records("Receipt", ("sage_receipt_number", "bc_number", "received_date",
                                      "po_reference", "bc_order_number"), include_empty=True)
    rec_things = rd.clusters("Receipt", rec_recs)
    rec_by_id = {r.object_id: t for t in rec_things for r in t.members}
    rl_to_rec = rd.linked(RL_RECEIPT_LINK, recs, rec_recs)
    rl_to_rec_lead = rd.linked(RL_RECEIPT_LINK, recs, rec_recs, ("lead",))

    po_orders = purchase_model(rd, as_of)["orders"]
    po_by_id = {r.object_id: po.thing for po in po_orders.values() for r in po.thing.members}
    po_pilot_by_rep = {po.thing.rep.object_id: po.pilot for po in po_orders.values()}
    po_recs = {r.object_id: r for po in po_orders.values() for r in po.thing.members}
    rec_to_po = rd.linked(RECEIPT_PO_LINK, rec_recs, po_recs)

    pol_recs = rd.records("PurchaseOrderLine", ())
    rl_to_pol = rd.linked(RL_PO_LINE_LINK, recs, pol_recs) if pol_recs else {}
    pol_to_po = rd.linked(PO_LINE_PO_LINK, pol_recs, po_recs) if (pol_recs and po_recs) else {}

    products, pthings = product_things(rd)
    for_item = rd.linked(RL_ITEM_LINK, recs, products)
    for_item_lead = rd.linked(RL_ITEM_LINK, recs, products, ("lead",))

    lot_recs, _lot_things, lot_by_id = lot_things(rd)
    rl_to_lot = rd.linked(RL_LOT_LINK, recs, lot_recs)

    for thing in rl_things:
        row = Row(thing)
        rec_thing, rec_lmarks = resolve_solid_then_lead(
            [e for m in thing.members for e in rl_to_rec.get(m.object_id, ())],
            [e for m in thing.members for e in rl_to_rec_lead.get(m.object_id, ())],
            rec_by_id,
        )
        po_thing = None
        po_lmarks: set[str] = set()
        po_extra_oids: list[str] = []
        if rec_thing is not None:
            for lm in rec_lmarks:
                row.marks.add(lm)
            row.add_thing(rec_thing)
            for m in rec_thing.members:
                row.read_record(m.object_id, "*")
            set_col_handle(row, "receipt_handle", rec_thing, rec_lmarks)
            if fill(row, rec_thing, "receipt_number", "sage_receipt_number") is None:
                fill(row, rec_thing, "receipt_number", "bc_number")
            fill(row, rec_thing, "received_date", "received_date", to_date)
            po_thing, po_lmarks = single_linked_with_marks(
                [e for m in rec_thing.members for e in rec_to_po.get(m.object_id, ())], po_by_id)
            if po_thing is not None:
                po_extra_oids = [m.object_id for m in rec_thing.members]
                for lm in po_lmarks:
                    row.marks.add(lm)
                row.add_thing(po_thing)
                for m in po_thing.members:
                    row.read_record(m.object_id, "*")
        else:
            row.values["receipt_handle"] = None
            row.values["receipt_number"] = None
            row.values["received_date"] = None

        if po_thing is None and rl_to_pol:
            po_thing, po_lmarks, used_pols = resolve_two_hop_po(
                [m.object_id for m in thing.members], rl_to_pol, pol_to_po, po_by_id, pol_recs)
            if po_thing is not None:
                po_extra_oids = [r.object_id for r in used_pols]
                for lm in po_lmarks:
                    row.marks.add(lm)
                for pol_rec in used_pols:
                    row.add_thing(Thing([pol_rec]))
                    row.reads[pol_rec.object_id].add("*")
                    for vm in pol_rec.handles.values():
                        if vm not in ("", "[]"):
                            row.marks.add(vm)
                row.add_thing(po_thing)
                for m in po_thing.members:
                    row.read_record(m.object_id, "*")

        if po_thing is not None:
            set_col_handle(row, "po_handle", po_thing, po_lmarks, extra_oids=po_extra_oids)
            numbered_po = Thing(record_first(po_thing, po_pilot_by_rep.get(po_thing.rep.object_id, False)))
            if fill(row, numbered_po, "po_number", "po_number") is None:
                if fill(row, numbered_po, "po_number", "sage_po_number") is None:
                    fill(row, numbered_po, "po_number", "fm_po_number")
        else:
            row.values["po_handle"] = None
            row.values["po_number"] = None
        if row.values.get("po_number") is None and rec_thing is not None:
            if fill(row, rec_thing, "po_number", "po_reference") is None:
                fill(row, rec_thing, "po_number", "bc_order_number")

        solid_items = [e for m in thing.members for e in for_item.get(m.object_id, ())]
        product = name_linked(row, solid_items, pthings, "product")
        if product is None and not any(oid in pthings for oid, _ in solid_items):
            lead_items = [e for m in thing.members for e in for_item_lead.get(m.object_id, ())]
            if lead_items:
                product = name_linked(row, lead_items, pthings, "product")
        if product is not None:
            for m in product.members:
                row.read_record(m.object_id, "*")
            set_col_handle(row, "product_handle", product)
            if fill(row, product, "item_code", "code") is None:
                fill(row, product, "item_code", "erp_code")
        else:
            row.values["product_handle"] = None
            row.values["item_code"] = None

        _fill_num(row, thing, "received_quantity", "received_quantity")
        qcell, qrec = pick(thing, "received_quantity")
        unit_val = _text(qcell.unit) if qcell is not None and qcell.unit else None
        if unit_val is not None and qcell is not None:
            row.read(qcell, "unit", unit_val, rec=qrec)
        else:
            row.values["unit"] = None

        money(row, "unit_cost", *pick(thing, "bc_unit_cost"), None)
        fill(row, thing, "line_type", "line_type")

        lot_thing = _single_linked(
            row, [e for m in thing.members for e in rl_to_lot.get(m.object_id, ())], lot_by_id)
        if lot_thing is not None:
            row.values["lot_handle"] = _rep_handle(lot_thing.rep)
            if fill(row, lot_thing, "lot_number", "lot_number") is None:
                fill(row, lot_thing, "lot_number", "lot_text")
        else:
            row.values["lot_handle"] = None
            row.values["lot_number"] = None
        if row.values.get("lot_number") is None:
            fill(row, thing, "lot_number", "supplier_lot_number")

        fill(row, thing, "lab_id", "lab_id")
        fill(row, thing, "expiry_date", "expiry_date", to_date)
        classify(row, rd, pilot=bc_only(thing.members), labels=("receipt_number", "po_number"))
        yield row


# --------------------------------------------------------------------------- quotes

QUOTE_PROPS = (
    "quote_number", "status", "issue_date", "valid_until",
    "total_amount", "currency",
)
FQ_PROPS = (
    "document_number", "document_date", "valid_until",
    "buyer", "seller", "amount", "po_reference", "tier",
)
QUOTE_CUSTOMER_LINK = "Quote.for_customer"
FQ_SO_LINK = "ForwarderQuote.for_sales_order"
SO_NUM_PROPS = ("order_number", "sage_order_number", "bc_number")


@view("quotes",
      "Every customer quote (Portal) and forwarder quote (email/SharePoint), with party, "
      "status, dates, total, and order ref.",
      [("quote_number", "text", "quote number (Quote.quote_number, else ForwarderQuote.document_number)"),
       ("quote_kind", "text", "quote kind: customer (Portal Quote) or forwarder (ForwarderQuote)"),
       ("party", "text", "customer name (via Quote.for_customer), else buyer or seller"),
       ("status", "text", "quote status (Quote.status, else ForwarderQuote.tier)"),
       ("quote_date", "date", "issue or document date"),
       ("valid_until", "date", "quote expiry date, when stated"),
       ("total", "money", "quote total in its currency, when stated"),
       ("order_number", "text", "linked sales order number, else po_reference"),
       ("customer_handle", "text", "handle of linked customer (join customers on handle)"),
       ("order_handle", "text", "handle of linked sales order (join sales_orders on handle)")],
      reads=("Quote", "ForwarderQuote", "Customer", "SalesOrder"),
      memos=("customers",),
      covers=False, version=4, grain=RECORD_GRAIN)
def _quotes(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    q_recs = rd.records("Quote", QUOTE_PROPS)
    fq_recs = _doc_records(rd, "ForwarderQuote", FQ_PROPS)
    if not q_recs and not fq_recs:
        return

    if q_recs:
        customers, cthings = customer_things(rd)
        for_cust = rd.linked(QUOTE_CUSTOMER_LINK, q_recs, customers)
        for thing in rd.clusters("Quote", q_recs):
            row = Row(thing)
            fill(row, thing, "quote_number", "quote_number")
            row.values["quote_kind"] = "customer"
            cust = name_linked(
                row, [e for m in thing.members for e in for_cust.get(m.object_id, ())],
                cthings, "party")
            party_handle(row, "customer", cust)
            fill(row, thing, "status", "status")
            fill(row, thing, "quote_date", "issue_date", to_date)
            fill(row, thing, "valid_until", "valid_until", to_date)
            money(row, "total", *pick(thing, "total_amount"), pick(thing, "currency"))
            row.values["order_number"] = None
            row.values["order_handle"] = None
            yield row

    if fq_recs:
        so_recs = rd.records("SalesOrder", SO_NUM_PROPS)
        so_things = rd.clusters("SalesOrder", so_recs)
        so_by_id = {r.object_id: t for t in so_things for r in t.members}
        fq_to_so = _doc_linked(rd, FQ_SO_LINK, fq_recs, so_recs)
        fq_to_so_lead = _doc_linked(rd, FQ_SO_LINK, fq_recs, so_recs, tiers=("lead",))
        for thing in _doc_clusters(rd, "ForwarderQuote", fq_recs):
            row = Row(thing)
            fill(row, thing, "quote_number", "document_number")
            row.values["quote_kind"] = "forwarder"
            if fill(row, thing, "party", "buyer") is None:
                fill(row, thing, "party", "seller")
            row.values["customer_handle"] = None
            fill(row, thing, "status", "tier")
            fill(row, thing, "quote_date", "document_date", to_date)
            fill(row, thing, "valid_until", "valid_until", to_date)
            money(row, "total", *pick(thing, "amount"), None)
            so_thing, so_marks = resolve_solid_then_lead(
                [e for m in thing.members for e in fq_to_so.get(m.object_id, ())],
                [e for m in thing.members for e in fq_to_so_lead.get(m.object_id, ())],
                so_by_id,
            )
            if so_thing is not None:
                for lm in so_marks:
                    row.marks.add(lm)
                row.add_thing(so_thing)
                for m in so_thing.members:
                    row.read_record(m.object_id, "*")
                set_col_handle(row, "order_handle", so_thing, so_marks)
                if fill(row, so_thing, "order_number", "order_number") is None:
                    if fill(row, so_thing, "order_number", "sage_order_number") is None:
                        fill(row, so_thing, "order_number", "bc_number")
            else:
                row.values["order_handle"] = None
                row.values["order_number"] = None
            if row.values.get("order_number") is None:
                fill(row, thing, "order_number", "po_reference")
            yield row


# --------------------------------------------------------------------------- freight_bills

FREIGHT_BILL_PROPS = (
    "invoice_number", "tracking_number", "carrier", "shipper", "consignee",
    "tier", "document_date", "ship_date", "eta", "amount", "po_reference", "incoterm",
)
FB_SO_LINK = "FreightBill.for_sales_order"
FB_PO_LINK = "FreightBill.for_purchase_order"


@view("freight_bills",
      "Every freight bill (email/SharePoint), with bill and tracking numbers, carrier, "
      "shipper, consignee, dates, amount, and order ref.",
      [("bill_number", "text", "freight bill or invoice number as stated"),
       ("tracking_number", "text", "carrier tracking or PRO number as stated"),
       ("carrier", "text", "carrier name as stated"),
       ("shipper", "text", "shipper name as stated"),
       ("consignee", "text", "consignee name as stated"),
       ("status", "text", "extraction tier as stated"),
       ("bill_date", "date", "freight bill document date"),
       ("ship_date", "date", "ship date, when stated"),
       ("eta", "date", "estimated arrival date, when stated"),
       ("amount", "money", "freight bill amount in its currency, when stated"),
       ("po_reference", "text", "PO or order reference as stated (else linked PO/SO number)"),
       ("incoterm", "text", "incoterm, when stated"),
       ("order_handle", "text", "handle of linked sales order (join sales_orders on handle)"),
       ("po_handle", "text", "handle of linked purchase order (join purchase_orders on handle): "
        "its link, else the one order po_reference names by a number that order alone holds "
        "exactly (business_views_links.PoNumbers with no supplier)")],
      reads=("FreightBill", "SalesOrder", "PurchaseOrder"),
      covers=False, version=4, grain=RECORD_GRAIN)
def _freight_bills(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    recs = _doc_records(rd, "FreightBill", FREIGHT_BILL_PROPS)
    if not recs:
        return
    fb_things = _doc_clusters(rd, "FreightBill", recs)

    so_recs = rd.records("SalesOrder", (*SO_NUM_PROPS, "customer_po"))
    so_things = rd.clusters("SalesOrder", so_recs)
    so_by_id = {r.object_id: t for t in so_things for r in t.members}
    fb_to_so = _doc_linked(rd, FB_SO_LINK, recs, so_recs)
    fb_to_so_lead = _doc_linked(rd, FB_SO_LINK, recs, so_recs, tiers=("lead",))
    so_by_num = build_unique_index(so_things, SO_NUM_PROPS, min_len=4, require_digit=True)
    so_by_cpo = build_unique_index(so_things, ("customer_po",), min_len=5, require_digit=True)

    po_recs = rd.records("PurchaseOrder", PO_PROPS)
    po_things = rd.clusters("PurchaseOrder", po_recs)
    po_by_id = {r.object_id: t for t in po_things for r in t.members}
    fb_to_po = _doc_linked(rd, FB_PO_LINK, recs, po_recs)
    fb_to_po_lead = _doc_linked(rd, FB_PO_LINK, recs, po_recs, tiers=("lead",))
    po_numbers = PoNumbers(po_things)

    for thing in fb_things:
        row = Row(thing)
        fill(row, thing, "bill_number", "invoice_number")
        fill(row, thing, "tracking_number", "tracking_number")
        fill(row, thing, "carrier", "carrier")
        fill(row, thing, "shipper", "shipper")
        fill(row, thing, "consignee", "consignee")
        fill(row, thing, "status", "tier")
        fill(row, thing, "bill_date", "document_date", to_date)
        fill(row, thing, "ship_date", "ship_date", to_date)
        fill(row, thing, "eta", "eta", to_date)
        money(row, "amount", *pick(thing, "amount"), None)
        fill(row, thing, "incoterm", "incoterm")

        so_thing, so_lmarks = resolve_solid_then_lead(
            [e for m in thing.members for e in fb_to_so.get(m.object_id, ())],
            [e for m in thing.members for e in fb_to_so_lead.get(m.object_id, ())],
            so_by_id,
        )
        set_col_handle(row, "order_handle", so_thing, so_lmarks)

        po_thing, po_lmarks = resolve_solid_then_lead(
            [e for m in thing.members for e in fb_to_po.get(m.object_id, ())],
            [e for m in thing.members for e in fb_to_po_lead.get(m.object_id, ())],
            po_by_id,
        )
        set_col_handle(row, "po_handle", po_thing, po_lmarks)

        po_ref = fill(row, thing, "po_reference", "po_reference")
        if po_ref is None:
            if po_thing is not None:
                filled_po = fill(row, po_thing, "po_reference", "po_number")
                if filled_po is None:
                    filled_po = fill(row, po_thing, "po_reference", "sage_po_number")
                if filled_po is None:
                    filled_po = fill(row, po_thing, "po_reference", "fm_po_number")
                if filled_po is not None:
                    for lm in po_lmarks:
                        row.marks.add(lm)
                    row.add_thing(po_thing)
                    for m in po_thing.members:
                        row.read_record(m.object_id, "*")
            elif so_thing is not None:
                filled_so = fill(row, so_thing, "po_reference", "order_number")
                if filled_so is None:
                    filled_so = fill(row, so_thing, "po_reference", "sage_order_number")
                if filled_so is None:
                    filled_so = fill(row, so_thing, "po_reference", "bc_number")
                if filled_so is not None:
                    for lm in so_lmarks:
                        row.marks.add(lm)
                    row.add_thing(so_thing)
                    for m in so_thing.members:
                        row.read_record(m.object_id, "*")
        else:
            tokens = extract_ref_tokens(po_ref)
            if po_thing is None:   # no supplier on a bill: a number one order holds exactly
                cand_po = po_numbers.resolve(po_ref).thing
                if cand_po is not None:
                    set_col_handle(row, "po_handle", cand_po)
                    row.derive("po_handle", row, "po_reference")
                    po_thing = cand_po
            if so_thing is None and tokens:
                matched_sos: dict[str, Thing] = {}
                for tok in tokens:
                    cand_so = so_by_num.get(tok)
                    if cand_so is not None:
                        matched_sos[cand_so.rep.object_id] = cand_so
                if len(matched_sos) == 1:
                    cand_so = next(iter(matched_sos.values()))
                    set_col_handle(row, "order_handle", cand_so)
                    row.derive("order_handle", row, "po_reference")
                    so_thing = cand_so
                elif not matched_sos and po_thing is None:
                    matched_cpos: dict[str, Thing] = {}
                    for tok in tokens:
                        cand_so = so_by_cpo.get(tok)
                        if cand_so is not None:
                            matched_cpos[cand_so.rep.object_id] = cand_so
                    if len(matched_cpos) == 1:
                        cand_so = next(iter(matched_cpos.values()))
                        set_col_handle(row, "order_handle", cand_so)
                        row.derive("order_handle", row, "po_reference")
                        so_thing = cand_so
        yield row


# --------------------------------------------------------------------------- certificates_of_analysis

COA_PROPS = (
    "product", "product_code", "lot", "manufacture_date", "document_date",
    "supplier", "po_reference", "expiry_date", "document_number", "tier",
)
COA_PO_LINK = "CertificateOfAnalysis.for_purchase_order"
COA_SO_LINK = "CertificateOfAnalysis.for_sales_order"
COA_SI_LINK = "CertificateOfAnalysis.for_sales_invoice"
COA_LOT_LINK = "CertificateOfAnalysis.for_lot"
COA_RL_LINK = "CertificateOfAnalysis.for_receipt_line"
COA_BATCH_LINK = "CertificateOfAnalysis.for_batch"
COA_LINK_TIERS = (*SOLID_TIERS, "lead")


def _safe_clusters(rd: Reader, otype: str, recs: Mapping[str, Rec]) -> list[Thing]:
    if not recs:
        return []
    if hasattr(rd, "clusters"):
        return rd.clusters(otype, recs)
    return [Thing([r]) for r in recs.values()]


@view("certificates_of_analysis",
      "Every Certificate of Analysis (mail/SharePoint CoA), with product, lot, manufacture/doc dates, supplier, customer, certificate_key, and linked handles. Guarded views deduplicate by certificate_key within the reader's permissions.",
      [("product", "text", "material/product name as stated on the certificate"),
       ("product_code", "text", "supplier or item product code as stated"),
       ("lot", "text", "supplier lot/batch number as stated"),
       ("manufacture_date", "date", "manufacture/production date as stated"),
       ("document_date", "date", "certificate issue/analysis date as stated"),
       ("supplier", "text", "supplier/manufacturer as stated (else linked PO supplier)"),
       ("customer", "text", "linked sales order or invoice customer, when linked"),
       ("certificate_key", "text", "normalized certificate identity key from (product_code, lot) "
        "else (product, lot), disambiguated by date when copies state conflicting dates; NULL "
        "when unkeyed (never merged on a guess)"),
       ("lot_handle", "text", "handle of linked lot (join lots on handle)"),
       ("receipt_line_handle", "text", "handle of linked receipt line (join receipt_lines on handle)"),
       ("product_handle", "text", "handle of linked product (join products on handle)"),
       ("supplier_handle", "text", "handle of linked supplier (join suppliers on handle)"),
       ("customer_handle", "text", "handle of linked customer (join customers on handle)"),
       ("po_handle", "text", "handle of linked purchase order (join purchase_orders on handle)"),
       ("batch_handle", "text", "handle of linked batch (join batches on handle)")],
      reads=("CertificateOfAnalysis", "PurchaseOrder", "PurchaseOrderLine", "SalesOrder",
             "SalesInvoice", "Customer", "Supplier", "Lot", "ReceiptLine", "Receipt",
             "Product", "Batch", *ORDER_SUPPLIER_READS),
      memos=("customers", "suppliers", "products", "lots", *ORDER_SUPPLIER_MEMOS),
      covers=False, version=5, labels=("product_code", "lot"), grain=RECORD_GRAIN)
def _certificates_of_analysis(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    recs = _doc_records(rd, "CertificateOfAnalysis", COA_PROPS)
    if not recs:
        return
    coa_things = _doc_clusters(rd, "CertificateOfAnalysis", recs)

    suppliers, sup_things = supplier_things(rd)
    sup_unique = unique_things(sup_things)
    sup_by_exact, sup_by_norm = build_supplier_name_index(sup_unique)
    sup_by_handle = {_rep_handle(t.rep): t for t in sup_unique}

    customers, cust_things = customer_things(rd)
    cust_by_handle = {_rep_handle(t.rep): t for t in unique_things(cust_things)}

    po_recs = rd.records("PurchaseOrder", PO_PROPS)
    po_things = _safe_clusters(rd, "PurchaseOrder", po_recs)
    po_by_id = {r.object_id: t for t in po_things for r in t.members}
    po_to_sup: dict[str, list[tuple[str, str]]] = {}
    coa_to_po: dict[str, list[tuple[str, str]]] = {}
    if po_recs:
        po_to_sup = rd.linked(PO_SUPPLIER_LINK, po_recs, suppliers)
        coa_to_po = _doc_linked(rd, COA_PO_LINK, recs, po_recs, tiers=COA_LINK_TIERS)
    po_billed = billed_suppliers(rd, po_recs)

    so_recs = rd.records("SalesOrder", SO_NUM_PROPS)
    si_recs = rd.records("SalesInvoice", ("invoice_number",))
    so_to_cust: dict[str, list[tuple[str, str]]] = {}
    si_to_cust: dict[str, list[tuple[str, str]]] = {}
    coa_to_so: dict[str, list[tuple[str, str]]] = {}
    coa_to_si: dict[str, list[tuple[str, str]]] = {}
    if so_recs:
        so_to_cust = rd.linked("SalesOrder.ordered_by", so_recs, customers)
        coa_to_so = _doc_linked(rd, COA_SO_LINK, recs, so_recs, tiers=COA_LINK_TIERS)
    if si_recs:
        si_to_cust = rd.linked("SalesInvoice.billed_to", si_recs, customers)
        coa_to_si = _doc_linked(rd, COA_SI_LINK, recs, si_recs, tiers=COA_LINK_TIERS)

    # Lots, ReceiptLines, Products, Batches (only when full Reader is available)
    lot_recs: dict[str, Rec] = {}
    lot_by_id: dict[str, Thing] = {}
    lot_by_exact: dict[str, Thing] = {}
    lot_by_norm: dict[str, Thing] = {}
    coa_to_lot: dict[str, list[tuple[str, str]]] = {}
    lot_to_prod: dict[str, list[tuple[str, str]]] = {}
    lot_to_rl: dict[str, list[tuple[str, str]]] = {}

    products: dict[str, Rec] = {}
    pthings: dict[str, Thing] = {}
    prod_by_code: dict[str, Thing] = {}

    rl_recs: dict[str, Rec] = {}
    rl_by_id: dict[str, Thing] = {}
    rl_by_lot: dict[str, Thing] = {}
    coa_to_rl: dict[str, list[tuple[str, str]]] = {}
    rl_to_item: dict[str, list[tuple[str, str]]] = {}
    rl_to_item_lead: dict[str, list[tuple[str, str]]] = {}
    rl_to_rec: dict[str, list[tuple[str, str]]] = {}
    rec_by_id: dict[str, Thing] = {}
    rec_to_po: dict[str, list[tuple[str, str]]] = {}
    pol_recs: dict[str, Rec] = {}
    rl_to_pol: dict[str, list[tuple[str, str]]] = {}
    pol_to_po: dict[str, list[tuple[str, str]]] = {}

    batch_by_id: dict[str, Thing] = {}
    batch_by_lot: dict[str, Thing] = {}
    coa_to_batch: dict[str, list[tuple[str, str]]] = {}

    if hasattr(rd, "memo"):
        products, pthings = product_things(rd)
        prod_by_code = build_unique_index(unique_things(pthings), ("code", "erp_code"), min_len=2)

        lot_recs, lot_collapsed, lot_by_id = lot_things(rd)
        if lot_recs:
            coa_to_lot = _doc_linked(rd, COA_LOT_LINK, recs, lot_recs, tiers=COA_LINK_TIERS)
            lot_by_exact = build_unique_index(
                lot_collapsed, ("lot_number", "lot_text"), min_len=3, require_digit=True)
            lot_by_norm = build_unique_index(
                lot_collapsed, ("lot_number", "lot_text"),
                normalize=norm_lot, min_len=4, require_digit=True)
            if products:
                lot_to_prod = rd.linked(LOT_PRODUCT_LINK, lot_recs, products)

        rl_recs = rd.records("ReceiptLine", ("supplier_lot_number",), include_empty=True)
        if rl_recs:
            rl_things = rd.clusters("ReceiptLine", rl_recs)
            rl_by_id = {r.object_id: t for t in rl_things for r in t.members}
            coa_to_rl = _doc_linked(rd, COA_RL_LINK, recs, rl_recs, tiers=COA_LINK_TIERS)
            rl_to_lot = rd.linked(RL_LOT_LINK, rl_recs, lot_recs) if lot_recs else {}
            rl_by_lot = build_unique_index(
                rl_things, ("supplier_lot_number",), min_len=3, require_digit=True)
            if lot_recs:
                qc_rl = rd.linked(LOT_QC_RL_LINK, lot_recs, rl_recs)
                for l_oid, ends in qc_rl.items():
                    lot_to_rl.setdefault(l_oid, []).extend(ends)
                for rl_oid, ends in rl_to_lot.items():
                    for l_oid, lm in ends:
                        lot_to_rl.setdefault(l_oid, []).append((rl_oid, lm))
            if products:
                rl_to_item = rd.linked(RL_ITEM_LINK, rl_recs, products)
                rl_to_item_lead = rd.linked(RL_ITEM_LINK, rl_recs, products, ("lead",))
            if po_recs:
                rec_recs = rd.records("Receipt", (), include_empty=True)
                if rec_recs:
                    rec_things = rd.clusters("Receipt", rec_recs)
                    rec_by_id = {r.object_id: t for t in rec_things for r in t.members}
                    rl_to_rec = rd.linked(RL_RECEIPT_LINK, rl_recs, rec_recs)
                    rec_to_po = rd.linked(RECEIPT_PO_LINK, rec_recs, po_recs)
                pol_recs = rd.records("PurchaseOrderLine", ())
                if pol_recs:
                    rl_to_pol = rd.linked(RL_PO_LINE_LINK, rl_recs, pol_recs)
                    pol_to_po = rd.linked(PO_LINE_PO_LINK, pol_recs, po_recs)

        batch_recs = rd.records("Batch", ("lot_number", "batch_code", "batch_number"))
        if batch_recs:
            batch_things = rd.clusters("Batch", batch_recs)
            batch_by_id = {r.object_id: t for t in batch_things for r in t.members}
            coa_to_batch = _doc_linked(rd, COA_BATCH_LINK, recs, batch_recs, tiers=COA_LINK_TIERS)
            batch_by_lot = build_unique_index(
                batch_things, ("lot_number", "batch_code", "batch_number"),
                min_len=4, require_digit=True)

    # Parent biz.emails parties for mail COAs (Door-v2 column-scoped with parent email_oid)
    mail_handles = {
        h.split("#", 1)[0]
        for t in coa_things
        for h in (_rep_handle(t.rep),)
        if h.startswith("graph-mail://")
    }
    email_parties = coa_mail_parties(rd, mail_handles)

    from ontology.identity_scoring import normalize_name
    from operating.pg import coa_identity

    built_rows: list[Row] = []
    for thing in coa_things:
        row = Row(thing)
        prod_txt = fill(row, thing, "product", "product")
        pcode_txt = fill(row, thing, "product_code", "product_code")
        lot_txt = fill(row, thing, "lot", "lot")
        fill(row, thing, "manufacture_date", "manufacture_date", to_date)
        fill(row, thing, "document_date", "document_date", to_date)

        sup_from_graph: Thing | None = None
        if fill(row, thing, "supplier", "supplier") is None:
            po_hops: list[tuple[str, str]] = []
            sup_edges: list[tuple[str, str]] = []
            for m in thing.members:
                for po_id, pm in coa_to_po.get(m.object_id, ()):
                    edges = po_to_sup.get(po_id, ())
                    if edges:
                        po_hops.append((po_id, pm))
                        sup_edges.extend(edges)
            for po_id, pm in po_hops:
                if pm:
                    row.marks.add(pm)
                po_rec = po_recs.get(po_id)
                if po_rec is not None:
                    row.add_thing(Thing([po_rec]))
                    row.reads[po_rec.object_id].add("*")
                    for vm in po_rec.handles.values():
                        if vm not in ("", "[]"):
                            row.marks.add(vm)
            sup_from_graph = name_linked(row, sup_edges, sup_things, "supplier")

        so_hops: list[tuple[str, str]] = []
        cust_edges: list[tuple[str, str]] = []
        for m in thing.members:
            for so_id, sm in coa_to_so.get(m.object_id, ()):
                edges = so_to_cust.get(so_id, ())
                if edges:
                    so_hops.append((so_id, sm))
                    cust_edges.extend(edges)
        if cust_edges:
            for so_id, sm in so_hops:
                if sm:
                    row.marks.add(sm)
                so_rec = so_recs.get(so_id)
                if so_rec is not None:
                    row.add_thing(Thing([so_rec]))
                    row.reads[so_rec.object_id].add("*")
                    for vm in so_rec.handles.values():
                        if vm not in ("", "[]"):
                            row.marks.add(vm)
        else:
            si_hops: list[tuple[str, str]] = []
            for m in thing.members:
                for si_id, sm in coa_to_si.get(m.object_id, ()):
                    edges = si_to_cust.get(si_id, ())
                    if edges:
                        si_hops.append((si_id, sm))
                        cust_edges.extend(edges)
            for si_id, sm in si_hops:
                if sm:
                    row.marks.add(sm)
                si_rec = si_recs.get(si_id)
                if si_rec is not None:
                    row.add_thing(Thing([si_rec]))
                    row.reads[si_rec.object_id].add("*")
                    for vm in si_rec.handles.values():
                        if vm not in ("", "[]"):
                            row.marks.add(vm)
        cust_from_graph = name_linked(row, cust_edges, cust_things, "customer")

        # --- Pillar 2: 7 Door-v2 column-scoped *_handle columns with full transitive provenance ---
        lot_upper = norm_upper(lot_txt)
        lot_compact = norm_lot(lot_txt)

        # 1. lot_handle: graph link -> exact lot_number -> normalized lot_number
        lot_thing, lot_lmarks = single_linked_with_marks(
            [e for m in thing.members for e in coa_to_lot.get(m.object_id, ())], lot_by_id)
        lot_from_text = False
        if lot_thing is None and lot_upper:
            lot_thing = lot_by_exact.get(lot_upper)
            lot_from_text = lot_thing is not None
        if lot_thing is None and len(lot_compact) >= 4:
            lot_thing = lot_by_norm.get(lot_compact)
            lot_from_text = lot_thing is not None
        lot_all_marks: set[str] = (set(lot_lmarks) | set(lot_thing.link_marks)) if lot_thing is not None else set()
        lot_all_extra: list[str] = []
        set_col_handle(row, "lot_handle", lot_thing, lot_all_marks, extra_oids=lot_all_extra)
        if lot_from_text:
            row.derive("lot_handle", row, "lot")

        # 2. receipt_line_handle: graph link -> exact supplier_lot_number -> lot's unique receipt line
        rl_thing, rl_lmarks = single_linked_with_marks(
            [e for m in thing.members for e in coa_to_rl.get(m.object_id, ())], rl_by_id)
        rl_all_marks: set[str] = set()
        rl_all_extra: list[str] = []
        rl_from_lot_text = False
        if rl_thing is not None:
            rl_all_marks = set(rl_lmarks) | set(rl_thing.link_marks)
        elif lot_upper and lot_upper in rl_by_lot:
            rl_thing = rl_by_lot[lot_upper]
            rl_all_marks = set(rl_thing.link_marks)
            rl_from_lot_text = True
        elif lot_thing is not None:
            rl_thing, hop_lm = single_linked_with_marks(
                [e for m in lot_thing.members for e in lot_to_rl.get(m.object_id, ())], rl_by_id)
            if rl_thing is not None:
                rl_all_marks = lot_all_marks | set(hop_lm) | set(rl_thing.link_marks)
                rl_all_extra = [m.object_id for m in lot_thing.members] + lot_all_extra
                rl_from_lot_text = lot_from_text
        set_col_handle(row, "receipt_line_handle", rl_thing, rl_all_marks, extra_oids=rl_all_extra)
        if rl_from_lot_text:
            row.derive("receipt_line_handle", row, "lot")

        # 3. product_handle: product_code/product == item_code -> transitive receipt_line -> lot
        prod_thing: Thing | None = None
        prod_all_marks: set[str] = set()
        prod_all_extra: list[str] = []
        prod_src_col: str | None = None
        if pcode_txt:
            prod_thing = prod_by_code.get(norm_upper(pcode_txt))
            if prod_thing is not None:
                prod_src_col = "product_code"
        if prod_thing is None and prod_txt:
            prod_thing = prod_by_code.get(norm_upper(prod_txt))
            if prod_thing is not None:
                prod_src_col = "product"
        if prod_thing is None and rl_thing is not None:
            prod_thing, hop_lm = resolve_solid_then_lead(
                [e for m in rl_thing.members for e in rl_to_item.get(m.object_id, ())],
                [e for m in rl_thing.members for e in rl_to_item_lead.get(m.object_id, ())],
                pthings,
            )
            if prod_thing is not None:
                prod_all_marks = rl_all_marks | set(hop_lm) | set(prod_thing.link_marks)
                prod_all_extra = [m.object_id for m in rl_thing.members] + rl_all_extra
                if rl_from_lot_text:
                    prod_src_col = "lot"
        if prod_thing is None and lot_thing is not None:
            prod_thing, hop_lm = single_linked_with_marks(
                [e for m in lot_thing.members for e in lot_to_prod.get(m.object_id, ())], pthings)
            if prod_thing is not None:
                prod_all_marks = lot_all_marks | set(hop_lm) | set(prod_thing.link_marks)
                prod_all_extra = [m.object_id for m in lot_thing.members] + lot_all_extra
                if lot_from_text:
                    prod_src_col = "lot"
        set_col_handle(row, "product_handle", prod_thing, prod_all_marks, extra_oids=prod_all_extra)
        if prod_src_col is not None:
            row.derive("product_handle", row, prod_src_col)

        # 4. po_handle: direct COA.for_purchase_order -> transitive receipt_line -> PO
        po_thing, po_lmarks = single_linked_with_marks(
            [e for m in thing.members for e in coa_to_po.get(m.object_id, ())], po_by_id)
        po_all_marks: set[str] = set()
        po_all_extra: list[str] = []
        po_from_lot_text = False
        if po_thing is not None:
            po_all_marks = set(po_lmarks) | set(po_thing.link_marks)
        elif rl_thing is not None:
            rl_mids = [m.object_id for m in rl_thing.members]
            po_thing, hop_lm, used_pols = resolve_two_hop_po(
                rl_mids, rl_to_pol, pol_to_po, po_by_id, pol_recs)
            if po_thing is not None:
                po_all_marks = rl_all_marks | set(hop_lm) | set(po_thing.link_marks)
                po_all_extra = rl_mids + rl_all_extra + [r.object_id for r in used_pols]
                po_from_lot_text = rl_from_lot_text
            else:
                rec_t, r_lm = single_linked_with_marks(
                    [e for oid in rl_mids for e in rl_to_rec.get(oid, ())], rec_by_id)
                if rec_t is not None:
                    po_thing, p_lm = single_linked_with_marks(
                        [e for m in rec_t.members for e in rec_to_po.get(m.object_id, ())], po_by_id)
                    if po_thing is not None:
                        po_all_marks = (
                            rl_all_marks | set(r_lm) | set(rec_t.link_marks)
                            | set(p_lm) | set(po_thing.link_marks)
                        )
                        po_all_extra = rl_mids + rl_all_extra + [m.object_id for m in rec_t.members]
                        po_from_lot_text = rl_from_lot_text
        set_col_handle(row, "po_handle", po_thing, po_all_marks, extra_oids=po_all_extra)
        if po_from_lot_text:
            row.derive("po_handle", row, "lot")

        # 5. supplier_handle: graph PO->Supplier -> normalized supplier name -> parent email -> transitive po_thing
        sup_thing = sup_from_graph
        sup_all_marks: set[str] = set(sup_from_graph.link_marks) if sup_from_graph is not None else set()
        sup_all_extra: list[str] = []
        sup_src_col: str | None = None
        sup_txt = row.values.get("supplier")
        if sup_thing is None and sup_txt:
            sup_key = " ".join(sup_txt.split()).lower()
            sup_thing = sup_by_exact.get(sup_key) or sup_by_norm.get(normalize_name(sup_txt))
            if sup_thing is not None:
                sup_src_col = "supplier"
        mail_info = email_parties.get((row.handle or "").split("#", 1)[0])
        if sup_thing is None and mail_info is not None:
            email_oid, mail_sups, _mail_custs, email_rmarks = mail_info
            matched_sups = {
                sup_by_handle[h].rep.object_id: sup_by_handle[h]
                for h in mail_sups if h in sup_by_handle
            }
            if len(matched_sups) == 1:
                sup_thing = next(iter(matched_sups.values()))
                sup_all_marks = {m for m in email_rmarks if m} | set(sup_thing.link_marks)
                sup_all_extra = [email_oid]
        if sup_thing is None and po_thing is not None:
            got = order_supplier_of(po_thing, po_to_sup, po_billed, sup_things)
            sup_thing = got[0] if got is not None else None
            if got is not None:   # the order's supplier (ORDER_SUPPLIER_DOC), its reads joining
                sup_all_marks = po_all_marks | set(got[2]) | set(got[0].link_marks)
                sup_all_extra = ([m.object_id for m in po_thing.members] + po_all_extra
                                 + list(got[1]))
                if po_from_lot_text:
                    sup_src_col = "lot"
        set_col_handle(row, "supplier_handle", sup_thing, sup_all_marks, extra_oids=sup_all_extra)
        if sup_src_col is not None:
            row.derive("supplier_handle", row, sup_src_col)

        # 6. customer_handle: graph SO/SI->Customer -> parent email customers[]
        cust_thing = cust_from_graph
        cust_all_marks: set[str] = set(cust_from_graph.link_marks) if cust_from_graph is not None else set()
        cust_all_extra: list[str] = []
        if cust_thing is None and mail_info is not None:
            email_oid, _mail_sups, mail_custs, email_rmarks = mail_info
            matched_custs = {
                cust_by_handle[h].rep.object_id: cust_by_handle[h]
                for h in mail_custs if h in cust_by_handle
            }
            if len(matched_custs) == 1:
                cust_thing = next(iter(matched_custs.values()))
                cust_all_marks = {m for m in email_rmarks if m} | set(cust_thing.link_marks)
                cust_all_extra = [email_oid]
        set_col_handle(row, "customer_handle", cust_thing, cust_all_marks, extra_oids=cust_all_extra)

        # 7. batch_handle: graph COA.for_batch -> exact lot == batch lot/code
        batch_thing, batch_lmarks = single_linked_with_marks(
            [e for m in thing.members for e in coa_to_batch.get(m.object_id, ())], batch_by_id)
        batch_from_text = False
        if batch_thing is None and len(lot_upper) >= 4:
            batch_thing = batch_by_lot.get(lot_upper)
            batch_from_text = batch_thing is not None
        set_col_handle(row, "batch_handle", batch_thing, batch_lmarks)
        if batch_from_text:
            row.derive("batch_handle", row, "lot")

        built_rows.append(row)

    coa_identity.assign_certificate_keys(built_rows)
    yield from built_rows


from operating.pg import business_views as _bv  # noqa: E402
_bv._register_submodules()
