"""The one read of what a customer invoice still owes for the readers that work from typed-graph
objects (the overdue-invoice alert, the invoice question reply, the account line of a drafted
reply), taken from the business views that state it. A raw ``remaining_amount``, ``status`` or
``due_date`` of a ``SalesInvoice`` object states another picture than Home does: Sage invoices
state no raw status, a Business Central pilot invoice reads as real, and a raw 0 reads as paid.

The definition lives in ``biz.sales_invoices`` (``total``, ``remaining``, ``status``: Sage over
Business Central, credits negative; a Sage invoice states no status and no due date there),
``biz.receivable_documents`` (the Sage document behind an invoice, linked by ``invoice_handle``:
its ``amount_due``, ``due_date`` and open or paid ``status``) and ``biz.customer_balances`` (an
open Sage document's ``amount_due`` and ``days_overdue``, answered under the document's own
id). The rows of one id are merged: a figure one view leaves empty is the other's.
``stated`` answers per object id, through ``biz.lineage`` as ``stock_reads.stated`` does, the
row ``{object_id, remaining, total, due_date, days_overdue, status, currency, kind, handles}``
with the value cell handles to cite.

Left out, as ``stock_reads`` leaves them: a row no AI reader may open or whose ``remaining``
column carries a marking or requirement, and a test record. A figure the views do
not state is None, never 0: ``remaining`` None means "not stated" (so never "paid in full").
One id on rows that state remaining, due date or currency differently is still answered: the
figure they differ on is None (no row is chosen over another; a currency that differs takes
the amounts with it) and ``copies`` lists every row's figures with its view and handle. A
store that is not Postgres states nothing."""

from __future__ import annotations

import json
from typing import Any, Iterable

from operating import measures
from operating.pg import business_views_twins as twins, view_reads as vr

_cell = vr.open_col
_AR_TWIN = twins.between("receivable_documents", "sales_invoices")
assert _AR_TWIN is not None

# invoices: oid, remaining, total, due, days, status, currency, kind, cell handles
_INVOICES = (
    "SELECT u.oid, b.remaining, " + _cell("total") + ", " + _cell("due_date", "b.due_date::text")
    + ", NULL::int, " + _cell("status") + ", b.remaining_currency, b.document_kind, "
    "l.cites -> 'remaining' ->> 0, l.cites -> 'total' ->> 0, l.cites -> 'due_date' ->> 0, "
    "l.cites -> 'status' ->> 0, b.handle " + vr.from_view("sales_invoices", "remaining"))
# a Sage receivable document, under its own ids and under the invoice it stands for
_DOCUMENT = (
    "SELECT u.oid, b.amount_due, " + _cell("original_amount") + ", "
    + _cell("due_date", "b.due_date::text") + ", NULL::int, " + _cell("status")
    + ", b.amount_due_currency, b.document_type, l.cites -> 'amount_due' ->> 0, "
    "l.cites -> 'original_amount' ->> 0, l.cites -> 'due_date' ->> 0, l.cites -> 'status' ->> 0, "
    "b.handle ")
_DOCUMENTS = _DOCUMENT + vr.from_view(_AR_TWIN.secondary, "amount_due")
_LINKED = _DOCUMENT + vr.from_view(
    _AR_TWIN.secondary, "amount_due", ids_alias="ls",
    join=(f"JOIN biz.{_AR_TWIN.primary} s ON s.handle = b.{_AR_TWIN.link} "
          f"JOIN biz.lineage ls ON ls.view = '{_AR_TWIN.primary}' AND ls.handle = s.handle "),
    extra=f" AND NOT {measures.test_record_sql('s')}")
# an open Sage document's aging, under the document's own ids
_BALANCES = (
    "SELECT u.oid, b.amount_due, " + _cell("original_amount") + ", "
    + _cell("due_date", "b.due_date::text") + ", " + _cell("days_overdue")
    + ", 'open', b.amount_due_currency, b.document_type, "
    "l.cites -> 'amount_due' ->> 0, l.cites -> 'original_amount' ->> 0, "
    "l.cites -> 'due_date' ->> 0, NULL, b.handle "
    + vr.from_view("customer_balances", "amount_due"))
_SQL = (("sales_invoices", _INVOICES), (_AR_TWIN.secondary, _DOCUMENTS),
        (_AR_TWIN.secondary, _LINKED), ("customer_balances", _BALANCES))
# what a copy lists of each row
_COPY_KEYS = ("view", "handle", "remaining", "total", "due_date", "status", "currency", "kind")
# figure -> the key holding its cite
_CITE = {"remaining": "remaining_handle", "total": "total_handle", "due_date": "due_handle"}


def stated(conn: Any, object_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
    """Object id -> what the definition states of the receivable it names, as ``{object_id,
    remaining, total, due_date, days_overdue, status, currency, kind, remaining_handle,
    total_handle, due_handle, status_handle}`` (``remaining``/``total`` decimal text, ``due_date``
    ISO text, ``days_overdue`` int, each None when not stated; ``kind``: invoice, credit_note
    or the Sage document type). An id with no readable row is absent. Rows of one id that
    state remaining, due date or currency differently: those figures None, every row's in
    ``copies`` (``view_reads.with_copies``)."""
    ids = sorted({i for i in object_ids if i})
    if not ids or not getattr(conn, "postgres", False):
        return {}
    rows: dict[str, list[dict[str, Any]]] = {}
    for view, sql in _SQL:
        for (oid, rem, total, due, days, status, cur, kind,
             rem_h, total_h, due_h, status_h, handle) in conn.execute(
                sql + " ORDER BY u.oid, b.handle", (json.dumps(ids),)):
            rows.setdefault(oid, []).append({"view": view, "handle": handle,
                "object_id": oid, "remaining": vr.money_text(rem), "total": vr.money_text(total),
                "due_date": due, "days_overdue": None if days is None else int(days),
                "status": status, "currency": cur, "kind": kind,
                # a figure not stated has no cell to cite
                "remaining_handle": rem_h if rem is not None else None,
                "total_handle": total_h if total is not None else None,
                "due_handle": due_h if due is not None else None,
                "status_handle": status_h if status is not None else None})
    out: dict[str, dict[str, Any]] = {}
    for oid, group in rows.items():
        row = dict(group[0])                # the first: invoices, then documents, then balances
        for other in group[1:]:             # a later row adds what an earlier one leaves empty
            for key, value in other.items():
                if row.get(key) is None:
                    row[key] = value
        differ = vr.differing(group, ("remaining", "due_date", "currency"), ignore_none=True)
        if "currency" in differ:            # an amount without its one currency states nothing
            differ = sorted(set(differ) | {"remaining", "total"})
        vr.with_copies(row, group, differ, _COPY_KEYS, _CITE)
        row.pop("view")
        row.pop("handle")
        out[oid] = row
    return out


_CELLS = (("remaining_amount", "remaining", "remaining_handle"), ("total_amount", "total", "total_handle"),
          ("due_date", "due_date", "due_handle"), ("status", "status", "status_handle"),
          ("currency", "currency", None))


def as_props(rows: Any) -> dict[str, dict[str, dict[str, Any]]]:
    """``stated``'s rows as the property cells the handlers read (``{object: {property:
    {"value", "l1_handle"}}}``, properties ``remaining_amount``, ``total_amount``, ``due_date``,
    ``status``, ``currency``). A figure the definition does not state has no cell, so a reader
    of ``_v`` gets "" and never a 0."""
    return {oid: {prop: {"value": row[key], "l1_handle": row.get(handle) if handle else None}
                  for prop, key, handle in _CELLS if row.get(key) is not None}
            for oid, row in rows.items()}
