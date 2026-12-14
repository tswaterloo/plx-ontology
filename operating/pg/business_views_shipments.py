"""Typed shipments view (PLAN-P2-A5 / PLAN-A18): every customer shipment once (Portal,
Sage OE and Business Central copies joined by settled identity links), with its ship date,
carrier/tracking, linked sales order, governing required date (by the one sales-order
rule, rejecting entry-default own-day dates), and on-time / days-late verdict.

Registered by ``operating.pg.business_views`` after its own helpers (import
``business_views``, never this module first). Same rules as there: one row per real thing,
plain columns, currency beside every amount, door v2 permissions and lineage on every row."""
from __future__ import annotations

import datetime as dt
from collections import defaultdict
from typing import Iterator

from operating.pg.record_class import bc_only, classify
from operating.pg.business_views import (
    CARRIED_FROM_COVER, CHAIN_COL, ORDER_LINK, ORDER_RECORD_SYSTEM, PARTY_MERGE,
    Reader, Row, Thing, _fill_order_customer_code, _rep_handle, _text, add_chain,
    code_from_party, customer_chains, customer_link, customer_things, fill, handle_col,
    money, pick, to_date, to_decimal, view)

SHIPMENT_PROPS = (
    "shipment_number", "sage_shipment_number", "bc_number",
    "ship_date", "delivery_date", "status", "carrier", "tracking_number",
    "freight_cost", "total_units", "customer_po",
)
SHIPMENT_ORDER_LINK = "Shipment.ships"
SHIPMENT_CUSTOMER_LINK = "Shipment.shipped_to"


@view("shipments", "Every customer shipment once (Sage OE, Portal and Business Central "
      "copies joined by settled identity links), with its ship date, linked sales order, "
      "the order's governing required date (kept as stated even when it equals order_date; see required_date_note), "
      "and whether it shipped on time (ship_date <= required_date). Business Central-only "
      "shipments carry pilot = true.",
      [("shipment_number", "text", "shipment number (Portal shipment_number, else Sage "
        "sage_shipment_number, else BC bc_number)"),
       ("ship_date", "date", "the date the shipment went out (BC posted shipment postingDate)"),
       ("delivery_date", "date", "delivery date, when stated"),
       ("status", "text", "shipment status, when stated"),
       ("carrier", "text", "carrier name, when stated"),
       ("tracking_number", "text", "carrier tracking number, when stated"),
       ("freight_cost", "money", "freight cost in its currency, when stated"),
       ("total_units", "numeric", "total units shipped, when stated"),
       ("customer_po", "text", "customer PO number, when stated"),
       ("order_number", "text", "linked sales order number (via Shipment.ships)"),
       ("order_date", "date", "linked sales order date"),
       ("required_date", "date", "the linked sales order's governing required date (same "
        "rule as sales_orders: kept when it equals the order day; empty for a source default or when missing)"),
       ("required_date_note", "text", "a reading of required_date (own_day keeps the date) or why it is empty: no_order, "
        "required_date_own_day, required_date_default, no_required_date, "
        "required_date_unreadable, or required_date_disputed"),
       ("on_time", "boolean", "true when ship_date <= required_date, false when "
        "ship_date > required_date; NULL when either date is missing or required_date_note is "
        "required_date_own_day (the date equals the order day: no promise asserted from it)"),
       ("days_late", "integer", "ship_date - required_date in days (0 or less: on time; "
        "positive: late); NULL when either date is missing or required_date_note is "
        "required_date_own_day"),
        ("customer", "text", "customer name (from Shipment.shipped_to, else the linked "
         "sales order's customer)"),
        ("customer_code", "text", "the shipment's customer's own Sage/ERP account code (the "
         "shipped-to customer, else the linked sales order's)"),
        CHAIN_COL,
        ("order_handle", "text", "handle of the linked sales order (join sales_orders on "
         "handle), when linked"),
        handle_col("customer", f"the shipment's {SHIPMENT_CUSTOMER_LINK} link")],
      reads=("Shipment", "SalesOrder", "Customer"),
      memos=("customers", "chains"),
      covers=False, version=6, classed=True,
      grain=("shipment_number",))   # keep Shipment in generic records too so source measures keep working
def _shipments(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    from operating import order_cover
    from operating import po_status
    from operating import sales_order_status as so

    ships = rd.records("Shipment", SHIPMENT_PROPS)
    if not ships:
        return
    ship_things = rd.clusters("Shipment", ships)
    customers, cthings = customer_things(rd)
    chains = customer_chains(rd)
    shipped_to = rd.linked(SHIPMENT_CUSTOMER_LINK, ships, customers)

    # Load SalesOrder headers for linked orders (far lighter than full _sales_orders_model)
    so_props = tuple(dict.fromkeys((
        "order_number", "customer_po", "order_date", "erp_code", "fm_erp_code",
        so.DATE_PROP, *so.OWN_DAYS,
    )))
    so_recs = rd.records(so.TYPE, so_props)
    so_things = rd.clusters(so.TYPE, so_recs)
    so_by_id = {r.object_id: t for t in so_things for r in t.members}
    so_by_rep = {t.rep.object_id: t for t in so_things}
    so_ordered_by = rd.linked(ORDER_LINK, so_recs, customers)
    ships_order = rd.linked(SHIPMENT_ORDER_LINK, ships, so_recs)

    # Covering submissions (same rule as sales_orders: one covering submission's entered date
    # supplies required_date when the covered order has none or only an own-day entry default)
    def _so_val(t: Thing, prop: str) -> object:
        cell, _ = pick(t, prop)
        return cell.value if cell is not None else None

    def _so_cust(t: Thing) -> str | None:
        ends = {cthings[e].rep.object_id for r in t.members
                for e, _m in so_ordered_by.get(r.object_id, ()) if e in cthings}
        return ends.pop() if len(ends) == 1 else None

    cover = order_cover.covers(
        (rep, _so_val(t, "order_number"), _so_val(t, "customer_po"), _so_cust(t))
        for rep, t in so_by_rep.items()
    )
    covering = order_cover.covered_by(cover)

    # Precompute source date defaults across SalesOrders (same rule as _sales_orders_model)
    so_binding = {oid: po_status.binding_of(oid) or "" for oid in so_recs}
    so_rows_map = {oid: rec.rows(so_props) for oid, rec in so_recs.items()}
    grouped: dict[str, list] = defaultdict(list)
    for oid in so_recs:
        own = [r.get("value") for n in so.OWN_DAYS for r in so_rows_map[oid].get(n, ())]
        for r in so_rows_map[oid].get(so.DATE_PROP, ()):
            grouped[so_binding[oid]].append((so.day_of(r), own))
    defaults = so.date_defaults(grouped)

    own_wanted_cache: dict[str, object] = {}

    def _own_wanted(ot: Thing):
        key = ot.rep.object_id
        if key not in own_wanted_cache:
            group = [m.object_id for m in ot.members]
            own_wanted_cache[key] = so.requested_date([
                (so_rows_map[m].get(so.DATE_PROP, ()),
                 [r.get("value") for n in so.OWN_DAYS for r in so_rows_map[m].get(n, ())],
                 defaults.get(so_binding[m], ())) for m in group])
        return own_wanted_cache[key]

    wanted_cache: dict[str, tuple[dt.date | None, str | None, dict | None, Thing | None]] = {}

    def order_wanted(ot: Thing) -> tuple[dt.date | None, str | None, dict | None, Thing | None]:
        key = ot.rep.object_id
        if key not in wanted_cache:
            w = _own_wanted(ot)
            day = w.day if w is not None else None
            note = w.reason if w else None
            cover_thing: Thing | None = None
            subs = covering.get(key, ())
            if day is None and len(subs) == 1 and note in CARRIED_FROM_COVER:
                sub_thing = so_by_rep.get(subs[0])
                theirs = _own_wanted(sub_thing) if sub_thing is not None else None
                if theirs is not None and theirs.day is not None and theirs.reason is None:
                    w, day, note, cover_thing = theirs, theirs.day, None, sub_thing
            gov = w.governing[0] if (day is not None and w and w.governing) else None
            wanted_cache[key] = (day, note, gov, cover_thing)
        return wanted_cache[key]

    for thing in ship_things:
        row = Row(thing)
        if fill(row, thing, "shipment_number", "shipment_number") is None:
            if fill(row, thing, "shipment_number", "sage_shipment_number") is None:
                fill(row, thing, "shipment_number", "bc_number")
        ship_day = fill(row, thing, "ship_date", "ship_date", to_date)
        fill(row, thing, "delivery_date", "delivery_date", to_date)
        fill(row, thing, "status", "status")
        fill(row, thing, "carrier", "carrier")
        fill(row, thing, "tracking_number", "tracking_number")
        money(row, "freight_cost", *pick(thing, "freight_cost"), None)
        cell, crec = pick(thing, "total_units")
        row.read(cell, "total_units",
                 to_decimal(cell.num if cell is not None and cell.num is not None
                            else cell.value if cell is not None else None), rec=crec)
        fill(row, thing, "customer_po", "customer_po")

        # Linked SalesOrder via Shipment.ships (settled links)
        linked_orders: dict[str, Thing] = {}
        order_link_marks: set[str] = set()
        for m in thing.members:
            for target_oid, lmarks in ships_order.get(m.object_id, ()):
                ot = so_by_id.get(target_oid)
                if ot is not None:
                    linked_orders[ot.rep.object_id] = ot
                    order_link_marks.add(lmarks)

        order_thing = (next(iter(linked_orders.values()))
                       if len(linked_orders) == 1 else None)
        req_day: dt.date | None = None
        req_note: str | None = None
        if order_thing is not None:
            for lm in order_link_marks:
                row.marks.add(lm)
            row.add_thing(order_thing)
            row.values["order_handle"] = _rep_handle(order_thing.rep)
            fill(row, order_thing, "order_number", "order_number")
            fill(row, order_thing, "order_date", "order_date", to_date)
            req_day, req_note, gov, cover_thing = order_wanted(order_thing)
            if cover_thing is not None:
                for rec in cover_thing.members:
                    row.read_record(rec.object_id, "*", column="required_date")
            row.values["required_date"] = req_day
            row.values["required_date_note"] = req_note
            if req_day is not None and gov is not None:
                row.cites["required_date"] = [gov["l1_handle"], gov["field_path"]]
                if gov.get("markings") not in (None, "", "[]"):
                    row.col_marks["required_date"] = gov["markings"]
        else:
            row.values["order_handle"] = None
            row.values["order_number"] = None
            row.values["order_date"] = None
            row.values["required_date"] = None
            row.values["required_date_note"] = ("multiple_orders" if len(linked_orders) > 1
                                                else "no_order")

        if ship_day is not None and req_day is not None and req_note != so.OWN_DAY:
            # (a required date equal to the order's own day is kept above, but asserts no
            # promise: no on_time verdict from it; the reader judges from the two dates)
            delta = (ship_day - req_day).days
            row.values["days_late"] = delta
            row.values["on_time"] = delta <= 0
            row.derive("days_late", row, "ship_date")
            row.derive("days_late", row, "required_date")
            row.derive("on_time", row, "ship_date")
            row.derive("on_time", row, "required_date")
        else:
            row.values["days_late"] = None
            row.values["on_time"] = None

        # Customer: Shipment.shipped_to first, else linked order's customer
        cust = customer_link(row, thing, shipped_to, cthings, ORDER_RECORD_SYSTEM)
        if cust is None and order_thing is not None:
            cust = customer_link(row, order_thing, so_ordered_by, cthings, ORDER_RECORD_SYSTEM)
        _fill_order_customer_code(row, cust)
        add_chain(row, cust, chains)
        classify(row, rd, pilot=bc_only(thing.members),
                 labels=("shipment_number", "order_number", "customer_po"), parties=("customer",))
        yield row


from operating.pg import business_views as _bv  # noqa: E402
_bv._register_submodules()
