"""What a person needs first when they open a business record from an answer or a list: the
record as the governed business views hold it (``operating.pg.business_views``), never the
raw ERP columns a source happens to carry.

12-04 walk of the record view (popup and page) for each kind: a Sage supplier invoice led
with "Amount due 0.00" and "Tax 0.00" but not its amount, named its supplier by code
(ROBE11), showed ISO dates and linked no PO or payment; a Portal PO named no supplier and
listed no lines; a Portal sales order opened titled as a purchase order; a batch named no
product; a shipment named no customer. Each of those facts is a column of the record's
governed view (``purchase_orders.supplier``, ``supplier_invoices.original_amount``,
``batches.product``...), and its related records are that row's ``<x>_handle`` columns.

``summary(backend, reader, handle)`` finds the record's row in the governed view that holds
it (its own handle, else the same record under another version, else a merged party's copy
in ``party_handles``) and returns its key facts (number, party, dates, status, amounts),
its related records each with a working link, and its lines (every one: the page shows
them all). Every read goes through the reader's door (the person views under the reader's
grant): a cell the reader may not see comes back empty and is left out, a row they may not
see is not found.
A record in no governed view gets no summary (the page shows what the source holds); a read
that fails is logged and the page says the summary could not be read (never "none")."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Mapping, Optional

from operating.pg import stock_reads

from . import models as m
from .serving import open_url

LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Lines:
    view: str          # the lines view
    parent: str        # its column holding the record's handle
    columns: tuple[tuple[str, str], ...]   # (label, column); a money column names its currency
    order: str


@dataclass(frozen=True)
class Spec:
    kind: str                                  # what the record is, in words
    number: tuple[str, ...]                    # its number columns, the first one held shown
    party: Optional[tuple[str, str, str]]      # (label, name column, handle column)
    facts: tuple[tuple[str, str], ...]         # (label, column): shown when the cell is filled
    related: tuple[tuple[str, str, str], ...] = ()   # (label, text column, handle column)
    lines: Optional[Lines] = None
    party_handles: bool = False                # a merged party: its copies' handles count
    kind_col: Optional[str] = None             # the row's own kind when it holds one (a payment)
    reasons: bool = False                      # the status is read with its ``status_reason``
    stock: bool = False                        # ``on_hand`` is the item's one stock statement


_PO_LINES = Lines("purchase_order_lines", "po_handle", (
    ("Item", "item_code"), ("Description", "description"), ("Ordered", "ordered_quantity"),
    ("Received", "received_quantity"), ("Invoiced", "invoiced_quantity"), ("Unit", "uom"),
    ("Unit price", "unit_price"), ("Line total", "line_total")), "item_code")
_SO_LINES = Lines("sales_order_lines", "order_handle", (
    ("Item", "item_code"), ("Name", "item_name"), ("Ordered", "ordered_quantity"),
    ("Shipped", "shipped_quantity"), ("Outstanding", "outstanding_quantity"), ("Unit", "uom"),
    ("Unit price", "unit_price"), ("Amount", "line_amount")), "item_code")
_INV_LINES = Lines("sales_invoice_lines", "invoice_handle", (
    ("Item", "item_code"), ("Name", "item_name"), ("Quantity", "quantity"),
    ("Unit", "quantity_unit"), ("Unit price", "unit_price"), ("Revenue", "revenue")),
    "item_code")
_RECEIPT_LINES = Lines("receipt_lines", "receipt_handle", (
    ("Item", "item_code"), ("Product", "product"), ("Received", "received_quantity"),
    ("Unit", "unit"), ("Lot", "lot_number"), ("Expiry", "expiry_date"),
    ("Unit cost", "unit_cost")), "item_code")

# The governed view of each kind, in the order a handle is looked for. One definition: the
# columns are the views' own (``business_views.VIEWS``), checked by the tests.
SPECS: dict[str, Spec] = {
    "purchase_orders": Spec(
        "Purchase order", ("po_number", "portal_po_number", "supplier_po_number"),
        ("Supplier", "supplier", "supplier_handle"),
        (("Portal number", "portal_po_number"), ("Supplier's number", "supplier_po_number"),
         ("Status", "status"), ("Portal status", "portal_status"),
         ("FileMaker status", "filemaker_status"), ("Sage complete", "sage_status"),
         ("BC status", "bc_status"), ("Ordered", "order_date"), ("Needed by", "requested_date"),
         ("Promised", "promised_date"), ("Days late", "days_late"),
         # each system's own money, side by side: no one value is chosen for the order
         ("Portal before tax", "portal_subtotal"), ("Portal tax", "portal_tax"),
         ("Portal total", "portal_total"), ("FileMaker before tax", "filemaker_subtotal"),
         ("FileMaker tax", "filemaker_tax"), ("FileMaker total", "filemaker_total"),
         ("Sage outstanding with tax", "sage_total"), ("Sage received", "received_value"),
         ("BC before tax", "bc_subtotal"), ("BC total", "bc_total"),
         ("Lines total", "lines_total"),
         ("Lines", "line_count"), ("Purchaser", "purchaser"), ("Receipts", "receipt_note"),
         ("Held in", "source_systems")),
        lines=_PO_LINES),
    "sales_orders": Spec(
        "Sales order", ("order_number",), ("Customer", "customer", "customer_handle"),
        (("Customer PO", "customer_po"), ("Status", "status"), ("Ordered", "order_date"),
         ("Required", "required_date"), ("Days late", "days_late"), ("Value", "value"),
         ("Salesperson", "salesperson"), ("Lines", "line_count")),
        related=(("Covered by", "covered_by", "covered_by_handle"),),
        lines=_SO_LINES),
    "sales_invoices": Spec(
        "Sales invoice", ("invoice_number",), ("Customer", "customer", "customer_handle"),
        (("Status", "status"), ("Invoiced", "invoice_date"), ("Due", "due_date"),
         ("Customer PO", "customer_po"), ("Subtotal", "subtotal"), ("Tax", "tax"),
         ("Total", "total"), ("Still owed", "remaining")),
        related=(("Order", "order_number", "order_handle"),
                 ("Shipment", "", "shipment_handle")),
        lines=_INV_LINES),
    "supplier_invoices": Spec(
        "Supplier invoice", ("document_number",), ("Supplier", "supplier", "supplier_handle"),
        (("Type", "document_type"), ("Dated", "document_date"), ("Due", "due_date"),
         ("Amount", "original_amount"), ("Still owed", "amount_due"), ("Paid", "paid"),
         ("For", "description"), ("PO", "po_number")), kind_col="document_type"),
    "receivable_documents": Spec(
        "Customer document", ("document_number",), ("Customer", "customer", "customer_handle"),
        (("Type", "document_type"), ("Status", "status"), ("Dated", "document_date"),
         ("Due", "due_date"), ("Paid", "paid_date"), ("Amount", "original_amount"),
         ("Still owed", "amount_due"), ("Order", "order_number"), ("Customer PO", "customer_po")),
        kind_col="document_type"),
    "shipments": Spec(
        "Shipment", ("shipment_number",), ("Customer", "customer", "customer_handle"),
        (("Status", "status"), ("Shipped", "ship_date"), ("Delivered", "delivery_date"),
         ("Required", "required_date"), ("On time", "on_time"), ("Days late", "days_late"),
         ("Carrier", "carrier"), ("Tracking", "tracking_number"), ("Units", "total_units"),
         ("Freight", "freight_cost"), ("Customer PO", "customer_po")),
        related=(("Order", "order_number", "order_handle"),)),
    "receipts": Spec(
        "Receipt", ("receipt_number",), ("Supplier", "supplier", "supplier_handle"),
        (("Status", "status"), ("Received", "received_date"), ("Lines", "line_count"),
         ("Quantity", "total_received_qty")),
        related=(("Purchase order", "po_number", "po_handle"),),
        lines=_RECEIPT_LINES),
    "batches": Spec(
        "Production batch", ("batch_code", "lot_number"), None,
        (("Product", "product"), ("Item", "item_code"), ("Status", "status"),
         ("Quality", "quality_status"), ("On hold", "on_hold"), ("Scheduled", "scheduled_date"),
         ("Made", "realized_date"), ("Released", "released_date"),
         ("Planned", "planned_quantity"), ("Produced", "produced_quantity"),
         ("Line", "production_line"), ("For orders", "order_list"), ("Tested by", "tested_by"),
         ("FileMaker status", "filemaker_status"), ("Portal status", "portal_status"),
         ("FileMaker scheduled", "filemaker_scheduled_date"),
         ("Portal scheduled", "portal_scheduled_date"), ("Held in", "source_systems"))),
    "assembly_orders": Spec(
        "Manufacturing order", ("order_number",), None,
        (("Item", "item_code"), ("Status", "status"), ("Scheduled", "scheduled_date"),
         ("Started", "start_date"), ("Made", "realized_date"), ("Expected", "expected_quantity"),
         ("Boxes", "ordered_boxes"), ("Lot", "lot_number"),
         ("FileMaker status", "filemaker_status"), ("Portal status", "portal_status"),
         ("FileMaker scheduled", "filemaker_scheduled_date"),
         ("Portal scheduled", "portal_scheduled_date"),
         ("Deleted in the Portal", "portal_deleted_at"), ("Held in", "source_systems")),
        related=(("Product", "product", "product_handle"), ("Batch", "batch_code", "batch_handle"))),
    "lots": Spec(
        "Lot", ("lot_number",), None,
        (("Item", "item_code"), ("State", "status"), ("QC status", "qc_status"),
         ("Received", "received_date"), ("Expires", "expiry_date"), ("Lab ID", "lab_id")),
        related=(("Product", "product", "product_handle"),
                 ("Receipt", "receipt_number", "receipt_handle")), reasons=True),
    "quotes": Spec(
        "Quote", ("quote_number",), ("Party", "party", "customer_handle"),
        (("Kind", "quote_kind"), ("Status", "status"), ("Quoted", "quote_date"),
         ("Valid until", "valid_until"), ("Total", "total")),
        related=(("Order", "order_number", "order_handle"),)),
    "freight_bills": Spec(
        "Freight bill", ("bill_number",), None,
        (("Carrier", "carrier"), ("Shipper", "shipper"), ("Consignee", "consignee"),
         ("Status", "status"), ("Billed", "bill_date"), ("Shipped", "ship_date"),
         ("ETA", "eta"), ("Amount", "amount"), ("Tracking", "tracking_number")),
        related=(("Order", "po_reference", "order_handle"), ("PO", "po_reference", "po_handle"))),
    "products": Spec(
        "Product", ("item_code",), None,
        (("Name", "name"), ("Type", "item_type"), ("Category", "category"), ("Unit", "uom"),
         ("Active", "active"), ("Blocked", "blocked"), ("On hand", "on_hand"),
         ("Unit cost", "unit_cost"), ("Unit price", "unit_price")), stock=True),
    "suppliers": Spec(
        "Supplier", ("supplier_code",), None,
        (("Name", "name"), ("Codes", "codes"), ("Status", "status"), ("Currency", "currency"),
         ("Lead time (days)", "lead_time_days"), ("Incoterms", "incoterms"), ("Email", "email"),
         ("Phone", "phone"), ("Website", "website")), party_handles=True),
    "customers": Spec(
        "Customer", ("customer_code",), None,
        (("Name", "name"), ("Codes", "codes"), ("Chain", "chain"), ("Currency", "currency"),
         ("Salesperson", "salesperson"), ("Contact", "contact_person"), ("Email", "email"),
         ("Phone", "phone"), ("Credit limit", "credit_limit"), ("Blocked", "blocked")),
        party_handles=True),
}


# How a fact's value is read, by what its column holds (one rule per kind of column, never per
# record; 12-05 walk: "Type RAW_MATERIAL", "Category RAW", "Status closed", "Salesperson SB",
# a product named "Sodium Laureth Sulfate Hint: ES-2 / SLES").
# An item's name: FileMaker's trailing "Hint: ..." is no part of it (``name_and_hint``, the one
# rule the product views apply).
_ITEM_NAMES = frozenset({"product", "item_name"})
# A column of a fixed set of values (a status, a kind): its code in words, sentence case.
_ENUMS = frozenset({"status", "qc_status", "quality_status", "item_type", "document_type",
                    "quote_kind"})
# A code whose meaning a system's own code table holds: (record type, code field, name field).
_CODE_TABLES: dict[str, tuple[str, str, str]] = {
    "category": ("RelBcItemCategories", "code", "display_name"),
}
# A salesperson code: Sage's salesperson table names its employee login, the staff directory
# the person whose mail login it is.
_SALESPERSON = ("RelSageArSalesperson", "codeslsp", "codeempl")


def enum_words(value: str) -> str:
    """A fixed value as words: ``RAW_MATERIAL`` -> "Raw material", ``closed`` -> "Closed",
    ``on_hold`` -> "On hold". A value already in words ("Quarantine", "Partly received") or a
    bare upper-case code with no separator ("RAW", a code that may be an acronym) stays."""
    text = value.strip()
    if re.fullmatch(r"[A-Z0-9]+(?:_[A-Z0-9]+)+", text) or re.fullmatch(r"[a-z][a-z0-9]*(?:[_ ][a-z0-9]+)*", text):
        words = text.replace("_", " ").lower()
        return words[:1].upper() + words[1:]
    return value


def _one(rows: list[Any]) -> Optional[str]:
    """The one value the rows agree on, else None (two meanings: none is shown as the meaning)."""
    got = {str(r[0]).strip() for r in rows if r and r[0] is not None and str(r[0]).strip()}
    return got.pop() if len(got) == 1 else None


def _code_name(conn: Any, schema: str, table: tuple[str, str, str], code: str) -> Optional[str]:
    rtype, code_field, name_field = table
    return _one(conn.execute(
        f"SELECT fields->>%(n)s FROM {schema}.records WHERE type = %(t)s "
        "AND btrim(fields->>%(c)s) = %(v)s LIMIT 5",
        {"n": name_field, "t": rtype, "c": code_field, "v": code.strip()}).fetchall())


def _salesperson_name(conn: Any, schema: str, code: str) -> Optional[str]:
    login = _code_name(conn, schema, _SALESPERSON, code)
    if not login:
        return None
    return _one(conn.execute(
        f"SELECT name FROM {schema}.staff WHERE lower(split_part(email, '@', 1)) = %(l)s LIMIT 3",
        {"l": login.strip().lower()}).fetchall())


def _named(conn: Any, schema: str, col: str, value: str) -> str:
    """``value`` of ``col`` as a person reads it (the rules above); a code no table names, or a
    lookup that fails (logged), stays as it is."""
    if col in _ITEM_NAMES:
        from operating.pg.business_views import name_and_hint
        return name_and_hint(value)[0] or value
    if col in _ENUMS:
        return enum_words(value)
    if col not in _CODE_TABLES and col != "salesperson":
        return value
    from contextlib import nullcontext
    tx = getattr(conn, "transaction", None)   # a failed lookup never ends the summary's read
    try:
        with (tx() if callable(tx) else nullcontext()):
            if col in _CODE_TABLES:
                return _code_name(conn, schema, _CODE_TABLES[col], value) or value
            name = _salesperson_name(conn, schema, value)
            return f"{name} ({value.strip()})" if name else value
    except Exception as exc:  # noqa: BLE001 - said; the code stays
        LOG.warning("record summary: %s %r not named (%s)", col, value, type(exc).__name__)
    return value


def _columns(view: str) -> frozenset[str]:
    from operating.pg import business_views as bv
    v = bv.VIEWS.get(view)
    return frozenset(c.name if hasattr(c, "name") else c[0] for c in (v.cols if v else ()))


def _money_cols(cols: frozenset[str]) -> set[str]:
    return {c for c in cols if f"{c}_currency" in cols}


def _select(view: str, spec: Spec, cols: frozenset[str]) -> list[str]:
    """The columns a summary reads; a lot's state as the lists read it (judged against today:
    ``record_lists.shown_sql``, one statement for every reader)."""
    from operating import record_lists as rl
    want = [*spec.number, *(c for _, c in spec.facts)]
    if spec.reasons:
        want.append("status_reason")
    if spec.party:
        want += [spec.party[1], spec.party[2]]
    for _, text, h in spec.related:
        want += [c for c in (text, h) if c]
    want += [f"{c}_currency" for c in list(want) if f"{c}_currency" in cols]
    return [f'{rl.shown_sql(view, c)} AS "{c}"' if (view, c) in rl.LIVE_STATE else c
            for c in dict.fromkeys(want) if c in cols]


def _find_sql(schema: str) -> str:
    """Every governed view's rows holding the handle (``%(h)s``), the same record under another
    version (``%(b_at)s`` <= handle < ``%(b_hi)s``, the handle index's range), or, for a merged
    party, a copy in ``party_handles``; two per view at most (one record is one row)."""
    parts = []
    for view, spec in SPECS.items():
        cond = "handle = %(h)s OR (handle >= %(b_at)s AND handle < %(b_hi)s)"
        if spec.party_handles:
            cond += " OR %(h)s = ANY(party_handles)"
        parts.append(f"(SELECT '{view}' AS view, handle FROM {schema}.{view} WHERE {cond} LIMIT 2)")
    return " UNION ALL ".join(parts)


def party_name(name: Optional[str]) -> Optional[str]:
    """A party's name as a person reads it: the ledger's payment-method suffix (``(EFT)``,
    ``- EFT``: ``page_sql.is_eft_payment_vendor``'s one rule) and the bracket or dash it
    leaves behind dropped ("Stork Logistical Solutions( (EFT)" -> "Stork Logistical
    Solutions"); a name that is only the suffix stays as it is."""
    if not name:
        return name
    from .page_sql import _EFT_NAME_RE
    cleaned = _EFT_NAME_RE.sub("", name).rstrip(" (-").strip()
    return cleaned or name


def _text(value: Any) -> Optional[str]:
    if value is None:
        return None
    s = str(value).strip()
    return s or None


def _day(value: Optional[str]) -> Optional[str]:
    """An ISO date as a person reads it (4 Dec 2026); anything else as it is."""
    from datetime import date
    if not value or len(value) < 10:
        return value
    try:
        d = date.fromisoformat(value[:10])
    except ValueError:
        return value
    return f"{d.day} {d.strftime('%b %Y')}"


def _shown(col: str, value: Optional[str], row: Mapping[str, Any], money: set[str]) -> Optional[str]:
    if value is None:
        return None
    if col in money:
        cur = _text(row.get(f"{col}_currency"))
        try:
            from decimal import Decimal
            amt = f"{Decimal(value):,.2f}"
        except Exception:  # noqa: BLE001 - not a number: as the view holds it
            amt = value
        return f"{amt} {cur}" if cur else amt
    if col.endswith(("_date", "_at")) or col in ("eta",):
        return _day(value)
    if value.lower() in ("true", "false", "t", "f"):
        return "Yes" if value.lower() in ("true", "t") else "No"
    if (col == "status" or col.endswith("_status")) and re.fullmatch(r"[a-z]+(?:[ _][a-z]+)*", value):
        # a state as the view stores it ("open", "in_transit"), as people write it
        return value.replace("_", " ").capitalize()
    if col == "days_late":
        # the view's own count: past the date it is late; on or before it, not late (said by
        # the date itself, never "-49 days late")
        try:
            return value if int(float(value)) > 0 else None
        except ValueError:
            return value
    return value


def _on_hand(conn: Any, schema: str, handle: str) -> Optional[str]:
    """An item's stock on hand as the item's page states it (``page_item.on_hand_basis``): the
    figure with its unit, its source and the source's own day, or "Not stated", or "Withheld"
    when the reader's door masks it, with the reason in words. None when no stock row holds
    the item; a read that fails is said, never an empty fact."""
    from contextlib import nullcontext
    from operating.unjudged_words import reason_words
    from . import page_item
    from .page_sql import clean_number_text
    tx = getattr(conn, "transaction", None)
    try:
        with (tx() if callable(tx) else nullcontext()):
            cur = conn.execute(
                "SELECT on_hand, on_hand_unit, as_of, stock_source, status_reason, withheld "
                f"FROM {schema}.stock WHERE product_handle = %(h)s LIMIT 1", {"h": handle})
            got = cur.fetchone()
            row = dict(zip([d.name for d in cur.description], got)) if got else None
    except Exception as exc:  # noqa: BLE001 - said, never an empty on hand
        LOG.warning("record summary: stock not read (%s)", type(exc).__name__)
        return "Could not be read"
    if row is None:
        return None
    if row["on_hand"] is None:
        figure = "Withheld" if "on_hand" in (row["withheld"] or ()) else "Not stated"
        notes = [reason_words(row["status_reason"]) if figure == "Not stated" else None]
    else:
        figure = " ".join(w for w in (clean_number_text(row["on_hand"]),
                                      _text(row["on_hand_unit"])) if w)
        notes = [page_item.on_hand_basis(row), reason_words(row["status_reason"])]
        try:
            with (tx() if callable(tx) else nullcontext()):
                expired = stock_reads.expired_words(
                    _rows(conn, stock_reads.expired_in_lots_sql(schema), {"handle": handle}))
        except Exception as exc:  # noqa: BLE001 - the figure stands without its expired line
            LOG.warning("record summary: expired lots not read (%s)", type(exc).__name__)
            expired = None
        notes.append(expired)
    said = "; ".join(n.rstrip(".") for n in notes if n)
    return f"{figure} ({said})" if said else figure


def summary(backend: Any, reader: Any, handle: str) -> Optional[m.RecordSummary]:
    """The record ``handle`` names as its governed view holds it, for ``reader`` (module
    docstring), read in one door-scoped call on the person views (``biz_page``: the reader's
    access and column classes, people exclusion), as the record page's own read is
    (``ScreensMixin._pg_record_source``); None when no governed view holds it or the reader
    has no door yet. A failed read raises (the caller says the summary could not be read)."""
    if not isinstance(handle, str) or not handle.startswith(("api://", "bc://")):
        return None
    doors = getattr(backend, "doors", None)
    held = doors.get(reader) if doors is not None else None
    if held is None and doors is not None and callable(getattr(doors, "record_door_now", None)):
        held = doors.record_door_now(reader)
    if held is None:
        raise LookupError("no door decided for this reader")
    door, dsn = held[0], held[1]
    from operating.ontology_tools_sql import Door, scoped_read
    from operating.page_reads import pool_for
    from operating.pg import business_views as bv, sql_views
    schema = sql_views.page_schema(bv.SCHEMA)
    with pool_for(dsn).connection() as pg:
        # ``_code_name`` reads the raw records (a code's name): the internal role (``raw``)
        return scoped_read(pg, Door(door.grant), lambda conn: summary_on(conn, handle, schema),
                           5.0, person=True, as_role=True, lock_ms=500, raw=True)


def _rows(conn: Any, sql: str, params: Mapping[str, Any]) -> list[dict[str, Optional[str]]]:
    cur = conn.execute(sql, params)
    names = [d.name for d in cur.description]
    return [{n: (None if v is None else str(v)) for n, v in zip(names, r)} for r in cur.fetchall()]


def summary_on(conn: Any, handle: str, schema: str) -> Optional[m.RecordSummary]:
    """``summary`` on a connection already scoped to the reader (``schema``: the views')."""
    if not isinstance(handle, str) or not handle.startswith(("api://", "bc://")):
        return None
    base = handle.split("@", 1)[0]
    hits = _rows(conn, _find_sql(schema), {"h": handle, "b_at": base + "@", "b_hi": base + "A"})
    exact = [r for r in hits if r["handle"] == handle]
    found = [(r["view"], r["handle"]) for r in (exact or hits)]
    # one record: one view, one row (a handle two rows hold is not one record: no summary)
    if len(found) != 1:
        if found:
            LOG.info("record summary: %d governed rows hold %s", len(found), handle[:80])
        return None
    view, row_handle = found[0]
    spec = SPECS[view]
    cols = _columns(view)
    got = _rows(conn, f"SELECT {', '.join(_select(view, spec, cols))} FROM {schema}.{view} "
                      "WHERE handle = %(h)s LIMIT 1", {"h": row_handle})
    if not got:
        return None
    row = got[0]
    money = _money_cols(cols)
    number = next((_text(row.get(c)) for c in spec.number if _text(row.get(c))), None)
    party = party_url = None
    if spec.party:
        party = party_name(_text(row.get(spec.party[1])))
        ph = _text(row.get(spec.party[2]))
        party_url = open_url(ph) if ph and party else None
    facts = []
    own_kind = _text(row.get(spec.kind_col)) if spec.kind_col else None
    for label, col in spec.facts:
        if col in spec.number[:1] or (own_kind and col == spec.kind_col):
            continue
        if col in spec.number and _text(row.get(col)) == number:
            continue   # another of its numbers that is the one already shown (said once)
        if spec.stock and col == "on_hand":
            val = _on_hand(conn, schema, row_handle)
            if val is not None:
                facts.append(m.RecordFact(label=label, value=val))
            continue
        val = _shown(col, _text(row.get(col)), row, money)
        if val is not None:
            said = _named(conn, schema, col, val)
            if spec.reasons and col == "status":
                from operating.unjudged_words import reason_words
                why = reason_words(row.get("status_reason"))
                said += f" ({why.rstrip('.')})" if why else ""
            facts.append(m.RecordFact(label=label, value=said))
    related = []
    for label, text_col, h_col in spec.related:
        h = _text(row.get(h_col))
        if h and h != row_handle:
            text = _text(row.get(text_col)) if text_col else None
            related.append(m.RecordFact(label=label,
                                        value=(_named(conn, schema, text_col, text) if text else None) or label,
                                        handle=h, open_url=open_url(h)))
    line_cols: list[str] = []
    lines: list[m.RecordLine] = []
    if spec.lines is not None:
        lcols = _columns(spec.lines.view)
        shown = [(lab, c) for lab, c in spec.lines.columns if c in lcols]
        lmoney = _money_cols(lcols)
        pick = [c for _, c in shown] + [f"{c}_currency" for _, c in shown if c in lmoney] + ["handle"]
        lrows = _rows(conn, (
            f"SELECT {', '.join(dict.fromkeys(pick))} FROM {schema}.{spec.lines.view} "
            f"WHERE {spec.lines.parent} = %(h)s ORDER BY {spec.lines.order}, handle"),
            {"h": row_handle})
        line_cols = [lab for lab, _ in shown]
        for lr in lrows:
            cells = []
            for _, c in shown:
                v = _shown(c, _text(lr.get(c)), lr, lmoney)
                cells.append(_named(conn, schema, c, v) if v is not None and c in _ITEM_NAMES else v)
            lines.append(m.RecordLine(
                cells=cells,
                handle=_text(lr.get("handle"))))
    kind = (own_kind[:1].upper() + own_kind[1:].replace("_", " ")) if own_kind else spec.kind
    return m.RecordSummary(kind=kind, view=view, handle=row_handle, number=number,
                           party_label=spec.party[0] if spec.party else None, party=party,
                           party_url=party_url, facts=facts, related=related,
                           line_columns=line_cols, lines=lines)
