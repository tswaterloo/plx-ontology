"""Stand-in for ``cash_reads.book`` over a fixture store (the receivable and payable definition
lives in Postgres views): it states what the fixture's Sage and Business Central records hold as
the views would for a real (non-pilot) document, one row per record. ``patch`` can state
otherwise than the records hold, as the definition does: ``leave_out`` (object ids a pilot or
duplicate copy is: not stated), ``states`` (object id -> the fields it states instead, e.g. a
``remaining`` None for a figure no view states).
SYNTHETIC rows only; evidence label: isolated-fixture."""
from __future__ import annotations

from typing import Any, Iterable, Mapping
from unittest import mock

from operating.pg import cash_reads

SIDE = cash_reads.RECEIVABLE, cash_reads.PAYABLE
# object type -> (side, {field: raw property}, kinds of its type word or None)
_TYPES: dict[str, tuple[str, dict[str, str], Mapping[str, str] | None]] = {
    "RelSageArOpenDocument": (SIDE[0], {
        "party": "idcust", "number": "idinvc", "doc_date": "dateinvc", "due_date": "datedue",
        "paid_date": "datepaid", "total": "amtinvctc", "remaining": "amtduetc",
        "currency": "codecurn", "kind": "trxtypetxt", "paid": "swpaid"},
        {"1": "invoice", "2": "debit", "3": "credit"}),
    "SalesInvoice": (SIDE[0], {
        "party": "customer_number", "number": "invoice_number", "doc_date": "invoice_date",
        "due_date": "due_date", "total": "total_amount", "remaining": "remaining_amount",
        "currency": "currency", "status": "status"}, None),
    "SalesCreditMemo": (SIDE[0], {
        "party": "customer_number", "number": "bc_number", "doc_date": "credit_memo_date",
        "due_date": "due_date", "total": "total_amount", "remaining": "remaining_amount",
        "currency": "currency_code", "status": "status"}, {"": "credit"}),
    "RelSageApOpenDocument": (SIDE[1], {
        "party": "idvend", "number": "idinvc", "doc_date": "dateinvc", "due_date": "dateinvcdu",
        "total": "amtinvctc", "remaining": "amtduetc", "currency": "codecurn",
        "kind": "txttrxtype", "paid": "swpaid", "po": "idponbr"},
        {"1": "invoice", "2": "debit", "3": "credit"}),
    "PurchaseInvoice": (SIDE[1], {
        "party": "vendor_number", "number": "vendor_invoice_number", "doc_date": "invoice_date",
        "due_date": "due_date", "total": "total_amount", "remaining": "remaining_amount",
        "currency": "currency", "status": "status", "po": "order_number"}, None),
}


def _day(raw: str | None) -> str | None:
    text = str(raw or "").strip()
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return text[:10] or None


def world_book(conn: Any, side: str, leave_out: Iterable[str] = (),
               states: Mapping[str, Mapping[str, Any]] | None = None) -> list[dict[str, Any]]:
    held: dict[str, dict[str, tuple]] = {}
    for oid, otype, prop, value, handle in conn.execute(
            "SELECT o.object_id, o.object_type, v.property, v.value, v.l1_handle FROM objects o "
            "JOIN object_values v ON v.object_id = o.object_id WHERE v.superseded_at IS NULL "
            f"AND o.object_type IN ({', '.join(repr(t) for t in _TYPES)}) "
            "ORDER BY o.object_id, v.property"):
        held.setdefault(oid, {"": (otype, None)}).setdefault(prop, (value, handle))
    out = []
    skip = set(leave_out)
    for oid, cells in sorted(held.items()):
        otype = cells[""][0]
        kind_side, props, kinds = _TYPES[otype]
        if kind_side != side or oid in skip:
            continue
        val = lambda f: (cells.get(props.get(f), (None, None))[0])    # noqa: E731
        paid = val("paid")
        status = val("status") or (None if paid is None else "paid" if str(paid) == "1"
                                   else "open")
        kind = "invoice" if kinds is None else kinds[""] if "" in kinds \
            else kinds.get(str(val("kind") or ""), "other")
        row = {"oids": [oid], "handle": "h:" + oid, "source": otype,
               "party": str(val("party") or "").strip().upper(),
               "number": str(val("number") or ""), "kind": kind,
               "doc_date": _day(val("doc_date")), "due_date": _day(val("due_date")),
               "paid_date": _day(val("paid_date")), "status": status,
               "total": val("total"), "remaining": val("remaining"),
               "currency": (val("currency") or None) and str(val("currency")).upper(),
               "po": str(val("po") or ""), "invoice_handle": None,
               "system": "sage" if otype.startswith("RelSage") else "bc",
               "cells": {f: cells[p][1] for f, p in props.items() if p in cells and cells[p][1]}}
        if "paid" in row["cells"]:
            row["cells"]["status"] = row["cells"]["paid"]
        row.update(dict((states or {}).get(oid, {})))
        out.append(row)
    return out


def patch(case: Any, leave_out: Iterable[str] = (),
          states: Mapping[str, Mapping[str, Any]] | None = None) -> None:
    """Patch ``cash_reads.book`` for ``case`` (undone at its cleanup)."""
    def book(conn: Any, side: str) -> list[dict[str, Any]]:
        return world_book(conn, side, leave_out, states)
    patched = mock.patch.object(cash_reads, "book", book)
    patched.start()
    case.addCleanup(patched.stop)
