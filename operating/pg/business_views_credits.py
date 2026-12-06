"""Sage credit notes as negative sales: the rows ``sales_invoices`` and ``sales_invoice_lines``
add to the invoices the order-entry records hold.

Sage's order-entry invoices carry no credit note (none of them is negative); a credit note
lives only in the AR ledger as a document of type 3 (``RelSageArOpenDocument``: its total
``amtinvctc`` and tax ``amttaxtc`` in the document's currency, its home-currency total
``amtinvchc``, all negative). Revenue is the invoices' amounts before tax, so a credit note
enters as one negative sales invoice (subtotal = total less tax, as stated, never guessed)
with one negative line, so revenue, its trends, the margin's currency conversion and the Ask
all read it through the same views. A credit note states no cost: its line has
``margin_basis = 'credit_note'`` and no margin, said by the measure, never a cost made up.
Registered by import from ``business_views`` (the builders call in lazily)."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Iterable

from operating.pg.record_class import CLASS_INHERIT, bc_only, classify
from operating.pg.business_views import (
    ORDER_RECORD_SYSTEM, SAGE_AR_DOC, Reader, Row, Thing, _amount, _money_cell, _text,
    add_chain, ar_open_docs, customer_link, fill, money, pick, to_currency, to_date, to_decimal)

CREDIT_NOTE = "credit note"
LINE_TYPE = "credit_note"
BASIS = "credit_note"
CREDIT_KIND = "credit_note"
RATE_PLACES = Decimal("0.0000001")


def _stated_rate(row: Row, rec: Any, home: Any, total: Any) -> None:
    """The document's own exchange rate: its home-currency total over its total in its
    currency (both stated by Sage); none when either is missing or zero."""
    h, t = _amount(home), _amount(total)
    if h is None or t is None or t == 0 or (h < 0) != (t < 0):
        row.read(None, "exchange_rate")
        return
    row.read(home, "exchange_rate", (h / t).quantize(RATE_PLACES, rounding=ROUND_HALF_UP), rec=rec)
    row.used(rec, total)


def _head(rd: Reader, oid: str, rec: Any, things: Any, chains: Any, owner: Any,
          taken: set[str]) -> tuple[Row, Thing, dict[str, Any]] | None:
    thing = Thing([rec])
    kind, _krec = pick(thing, "trxtypetxt")
    if kind is None or SAGE_AR_DOC.get(_text(kind.value) or "") != CREDIT_NOTE:
        return None
    row = Row(thing)
    row.values["document_kind"] = CREDIT_KIND
    number = fill(row, thing, "invoice_number", "idinvc")
    if number is None or number in taken:
        return None   # an invoice the order-entry records already hold is never added twice
    fill(row, thing, "customer_code", "idcust")
    add_chain(row, customer_link(row, thing, owner, things, ORDER_RECORD_SYSTEM), chains)
    fill(row, thing, "invoice_date", "dateinvc", to_date)
    fill(row, thing, "due_date", "datedue", to_date)
    if fill(row, thing, "order_number", "idordernbr") is None:
        fill(row, thing, "order_number", "idorder")
    fill(row, thing, "customer_po", "idcustpo")
    if classify(row, rd, pilot=bc_only(thing.members),
                labels=("invoice_number", "order_number", "customer_po"),
                parties=("customer",)) == "test":
        return None
    gross, grec = pick(thing, "amtinvctc")
    tax, trec = pick(thing, "amttaxtc")
    cur_cell, crec = pick(thing, "codecurn")
    home, _hrec = pick(thing, "amtinvchc")
    code = to_currency(cur_cell.value) if cur_cell is not None else None
    g, t = _amount(gross), _amount(tax)
    cur = (cur_cell, crec)
    money(row, "total", gross, grec, cur)
    money(row, "tax", tax, trec, cur)
    if g is not None and t is not None and code is not None:
        _money_cell(row, "subtotal", g - t, code, [(gross, grec), (tax, trec), (cur_cell, crec)])
    else:
        _money_cell(row, "subtotal", None, None, ())   # no pre-tax amount stated: none made up
    _stated_rate(row, rec, home, gross)
    for column in ("status", "remaining", "order_handle", "shipment_handle"):
        row.values.setdefault(column, None)
    parts = {"net": (g - t) if g is not None and t is not None else None, "code": code,
             "cells": [(gross, grec), (tax, trec), (cur_cell, crec)], "number": number}
    return row, thing, parts


def _line(head: Row, thing: Thing, parts: dict[str, Any]) -> Row:
    line = Row(thing)
    line.inherit(head, (("invoice_number", "invoice_number"), ("invoice_date", "invoice_date"),
                        ("customer", "customer"), ("customer_chain", "customer_chain"),
                        ("customer_handle", "customer_handle"),
                        ("customer_code", "customer_code"), *CLASS_INHERIT))
    line.values["invoice_handle"] = head.handle
    line.values["line_type"] = LINE_TYPE
    line.values["document_kind"] = CREDIT_KIND
    line.values["description"] = f"Credit note {parts['number']}"
    if parts["net"] is not None and parts["code"] is not None:
        _money_cell(line, "revenue", parts["net"], parts["code"], parts["cells"])
    else:
        _money_cell(line, "revenue", None, None, ())
    for column in ("cost", "margin"):
        _money_cell(line, column, None, None, ())
    line.values["margin_pct"] = None
    line.values["margin_basis"] = BASIS
    for column in ("item_code", "item_name", "category", "quantity", "quantity_unit",
                   "unit_price", "unit_price_currency", "unit_cost", "unit_cost_currency",
                   "product_handle"):
        line.values.setdefault(column, None)
    return line


def credit_notes(rd: Reader, taken: Iterable[str] = ()) -> list[tuple[Row, Row]]:
    """(head row, line row) of every Sage credit note not already an invoice of
    ``taken`` (invoice numbers), oldest record first; memoised for the invoice view and its
    lines view, which share them."""
    def make() -> list[tuple[Row, Row]]:
        docs, things, chains, owner = ar_open_docs(rd)
        seen = set(taken)
        out: list[tuple[Row, Row]] = []
        for oid in sorted(docs):
            got = _head(rd, oid, docs[oid], things, chains, owner, seen)
            if got is None:
                continue
            head, thing, parts = got
            seen.add(parts["number"])
            out.append((head, _line(head, thing, parts)))
        return out
    return rd.memo("credit_notes", make)



_AMBIGUOUS = object()


def _invoice_documents(rd: Reader) -> dict[tuple[str | None, str | None], Any]:
    """The receivable documents that are invoices (Sage type 1) by (invoice number, customer
    code), once per build. A credit note or receipt of the same number is no invoice's
    receivable; a key two invoice documents state is ambiguous (``_AMBIGUOUS``), never one of them."""
    def make() -> dict[tuple[str | None, str | None], Any]:
        index: dict[tuple[str | None, str | None], Any] = {}
        for rec in ar_open_docs(rd)[0].values():
            kind, number, code = rec.cell("trxtypetxt"), rec.cell("idinvc"), rec.cell("idcust")
            if kind is None or number is None or code is None \
                    or SAGE_AR_DOC.get(_text(kind.value) or "") != "invoice":
                continue
            key = (_text(number.value), _text(code.value))
            index[key] = _AMBIGUOUS if key in index else rec
        return index
    return rd.memo("ar_invoice_documents", make)


def remaining_from_receivable(row: Row, rd: Reader) -> None:
    """A Sage invoice's ``remaining`` from its own receivable document (Sage AR holds every
    document, paid ones too): the amount due of an open one (``swpaid`` 0), 0 of a settled one
    (``swpaid`` 1, amount due 0). No document, an ambiguous one, or a settled one still stating
    an amount leaves it empty (unknown, never 0). The amount carries the receivable's own
    markings, so the door cuts it per invoice."""
    number, code = row.values.get("invoice_number"), row.values.get("customer_code")
    if row.values.get("remaining") is not None or number is None or code is None:
        return   # BC states its own
    rec = _invoice_documents(rd).get((number, code))
    if rec is None or rec is _AMBIGUOUS:
        return
    paid, cell = rec.cell("swpaid"), rec.cell("amtduetc")
    if cell is None or paid is None:
        return
    state, amount = _text(paid.value), to_decimal(cell.num if cell.num is not None else cell.value)
    if state == "0" or (state == "1" and amount == 0):
        money(row, "remaining", cell, rec, (rec.cell("codecurn"), rec))
        for column in ("remaining", "remaining_currency"):
            row.read_record(rec.object_id, "*", column=column)   # the receivable's own class cuts it
