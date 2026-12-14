"""The one read of the receivable and payable documents behind the cash alerts and the forecast
book (``operating.proactive_cash``), taken from the business views that define them.

Raw ``remaining_amount``, ``status`` or ``swpaid`` of a Sage AR/AP record and of a Business
Central invoice are two independent pictures: a Sage invoice and its BC copy both counted, a pilot
document counted, a credit memo's total read as what it still owes, a raw 0 read as paid. The
definition lives in:

* receivables: ``biz.receivable_documents`` (every Sage AR document: kind, dates, paid date, open
  or paid status, ``amount_due``), ``biz.sales_invoices`` (every invoice once, credits as
  ``credit_note``; a row a Sage document is linked to by ``invoice_handle`` IS that document, so
  it is read from the document, never twice) and ``biz.customer_balances`` (an open document's
  ``amount_due``, a second statement of the same figure);
* payables: ``biz.supplier_invoices`` (every supplier document once: kind, dates, ``amount_due``,
  ``paid``, the PO it bills) and ``biz.supplier_balances`` (the open document's ``amount_due``).

``book`` answers one side as a list of rows ``{oids, handle, source, party, number, kind,
doc_date, due_date, paid_date, status, total, remaining, currency, po, cells}``, ordered by
object id and handle. ``kind``: invoice, debit, credit or other (credits in the document's own
sign: ``total`` and ``remaining`` as the view states them). ``cells`` maps a field to the cell
handle to cite. A figure the views do not state is None, never 0 (``remaining`` None is "not
stated", so never "paid"). Left out, as ``stock_reads`` leaves them: a row no AI reader may open
or whose ``remaining`` column carries a marking or requirement, a field whose own column is
marked (None), and a test record (a pilot record is kept: no default pilot exclusion, owner
12-09, a1867b7c62). Two views stating one open document's balance
differently: neither is chosen, its ``remaining`` is None and ``copies`` lists each view's
statement (view, handle when known, remaining, status). A store that is not Postgres states
nothing."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Mapping

from operating.pg import business_views_twins as twins, view_reads as vr

RECEIVABLE, PAYABLE = "receivable", "payable"
_AR_TWIN = twins.between("receivable_documents", "sales_invoices")
assert _AR_TWIN is not None
_FIELDS = ("party", "number", "kind", "doc_date", "due_date", "paid_date", "status", "paid",
           "total", "remaining", "po")
_TEXT = {"doc_date", "due_date", "paid_date", "paid"}      # date and boolean columns read as text
# per view: the column that states each field (None: the view states none) and the money column
# whose currency column names the currency
_VIEWS: dict[str, dict[str, str | None]] = {
    "receivable_documents": {
        "party": "customer_code", "number": "document_number", "kind": "document_type",
        "doc_date": "document_date", "due_date": "due_date", "paid_date": "paid_date",
        "status": "status", "paid": None, "total": "original_amount", "remaining": "amount_due",
        "po": None},
    "sales_invoices": {
        "party": "customer_code", "number": "invoice_number", "kind": "document_kind",
        "doc_date": "invoice_date", "due_date": "due_date", "paid_date": None, "status": "status",
        "paid": None, "total": "total", "remaining": "remaining", "po": None},
    "supplier_invoices": {
        "party": "supplier_code", "number": "document_number", "kind": "document_type",
        "doc_date": "document_date", "due_date": "due_date", "paid_date": None, "status": None,
        "paid": "paid", "total": "original_amount", "remaining": "amount_due", "po": "po_number"},
}
_SIDES = {RECEIVABLE: (_AR_TWIN.secondary, _AR_TWIN.primary), PAYABLE: ("supplier_invoices",)}
_BALANCES = {"receivable_documents": "customer_balances", "supplier_invoices": "supplier_balances"}
assert all(twins.between(bal, base) is not None for base, bal in _BALANCES.items())
# the view's own document kinds (``document_type`` / ``document_kind``) as the detectors name them
_KINDS = {"invoice": "invoice", "debit note": "debit", "credit note": "credit",
          "credit_note": "credit"}


def _select(view: str) -> str:
    cols = _VIEWS[view]
    cells = ["NULL" if cols[f] is None else vr.open_col(cols[f], f"b.{cols[f]}::text" if f in _TEXT
                                                        else None) for f in _FIELDS]
    money = [cols["remaining"], cols["total"]]
    systems = "'sage'" if view == _AR_TWIN.secondary else "b.source_systems"
    link = f"b.{_AR_TWIN.link}" if view == _AR_TWIN.secondary else "NULL"
    return ("SELECT b.handle, l.object_ids, l.cites, " + ", ".join(cells) + ", "
            + ", ".join(f"b.{m}_currency" for m in money) + f", {systems}, {link} "
            + vr.from_view(view, cols["remaining"], by_oids=False) + " ORDER BY b.handle")


def _balance_sql(view: str) -> str:
    return ("SELECT u.oid, b.amount_due "
            + vr.from_view(view, "amount_due", by_oids=False, unnest_oids=True,
                           extra=" AND b.amount_due IS NOT NULL")
            + " ORDER BY 1, 2")


_SQL = tuple(_select(v) for v in _VIEWS) + tuple(_balance_sql(v) for v in _BALANCES.values())


def _system(listed: Any) -> str | None:
    """The one system a row is read as, from the view's ``source_systems`` (sorted, comma
    separated): the definition puts Sage first, so ``sage`` when listed, else the first named."""
    named = [n.strip() for n in str(listed or "").split(",") if n.strip()]
    return "sage" if "sage" in named else named[0] if named else None


def _row(view: str, got: tuple) -> dict[str, Any]:
    handle, oids, cites, *rest = got
    cols = _VIEWS[view]
    values = dict(zip(_FIELDS, rest[:len(_FIELDS)]))
    cur_remaining, cur_total, systems, link = rest[len(_FIELDS):]
    cites = vr.cites_map(cites)
    kind = _KINDS.get(str(values["kind"] or "").strip().lower(), "other")
    status = str(values["status"]).strip().lower() if values["status"] else None
    if values["paid"] is not None:                # a boolean the view states: paid or open
        status = "paid" if str(values["paid"]).lower() in ("true", "t", "1") else "open"
    cells = {}
    for field, col in cols.items():
        first = (cites.get(col) or [None])[0] if col and values.get(field) is not None else None
        if first:
            cells[field] = first
    code = cur_remaining or cur_total
    return {"oids": sorted(oids or ()), "handle": handle, "source": view,
            "party": str(values["party"] or "").strip().upper(),
            "number": str(values["number"] or "").strip(), "kind": kind,
            "doc_date": values["doc_date"], "due_date": values["due_date"],
            "paid_date": values["paid_date"], "status": status,
            "total": vr.money_text(values["total"]), "remaining": vr.money_text(values["remaining"]),
            "currency": str(code).strip().upper() if code else None,
            "system": _system(systems), "invoice_handle": link,
            "po": str(values["po"] or "").strip(), "cells": cells}


def _disagree(doc: Mapping[str, Any], invoice: Mapping[str, Any]) -> bool:
    """Whether a Sage document and the invoice it stands for state a different remaining or a
    different open-or-paid status (each compared only where both state it)."""
    if doc["remaining"] is not None and invoice["remaining"] is not None \
            and Decimal(doc["remaining"]) != Decimal(invoice["remaining"]):
        return True
    words = {r["status"] for r in (doc, invoice) if r["status"] in ("open", "paid")}
    return len(words) > 1


def book(conn: Any, side: str) -> list[dict[str, Any]]:
    """The documents of ``side`` (``RECEIVABLE`` or ``PAYABLE``) the views state, ordered. A
    document with no object id is left out (nothing to cite or alert on). An invoice a Sage
    document stands for (declared in ``business_views_twins.STANDS_FOR``: linked by
    ``invoice_handle`` or sharing an object id) is not a second document; if the two disagree on
    an open document's remaining or status, the remaining is not stated."""
    if side not in _SIDES or not getattr(conn, "postgres", False):
        return []
    sqls = dict(zip(_VIEWS, _SQL))
    balances = dict(zip(_BALANCES, _SQL[len(_VIEWS):]))
    out: list[dict[str, Any]] = []
    stands = (vr.stands_for_keys(conn, _AR_TWIN.secondary, _AR_TWIN.primary)
              if side == RECEIVABLE else {"oid": set(), "handle": set()})
    docs: list[dict[str, Any]] = []
    for view in _SIDES[side]:
        rows = [_row(view, tuple(r)) for r in conn.execute(sqls[view])]
        stated: dict[str, set[str]] = {}
        if view in balances:
            for oid, amount in conn.execute(balances[view]):
                stated.setdefault(oid, set()).add(vr.money_text(amount))
        for row in rows:
            if view == _AR_TWIN.primary and (
                    row["handle"] in stands["handle"] or stands["oid"].intersection(row["oids"])):
                row["standin"] = True               # read from its document, below
            seen = {a for oid in row["oids"] for a in stated.get(oid, ())}
            if row["status"] == "open" and seen:
                if row["remaining"] is not None and seen != {row["remaining"]} or len(seen) > 1:
                    _unstate(row, [_copy(row)] + [
                        {"view": _BALANCES[view], "handle": None, "remaining": amount,
                         "status": "open"} for amount in sorted(seen)])
            if row["oids"]:
                docs.append(row)
    by_handle = {r["handle"]: r for r in docs if r["source"] == _AR_TWIN.secondary}
    by_oid = {o: r for r in by_handle.values() for o in r["oids"]}
    by_invoice = {r["invoice_handle"]: r for r in by_handle.values() if r["invoice_handle"]}
    for row in docs:
        if row.pop("standin", False):
            doc = by_invoice.get(row["handle"]) or next(
                (by_oid[o] for o in row["oids"] if o in by_oid), None)
            if doc is not None and "open" in (doc["status"], row["status"]) \
                    and _disagree(doc, row):
                _unstate(doc, [_copy(doc), _copy(row)])
            continue
        out.append(row)
    return sorted(out, key=lambda r: (r["oids"][0], r["handle"]))


def _copy(row: Mapping[str, Any]) -> dict[str, Any]:
    """One view's statement of a document's balance, as ``copies`` lists it."""
    return {"view": row["source"], "handle": row["handle"], "remaining": row["remaining"],
            "status": row["status"]}


def _unstate(row: dict[str, Any], copies: list[dict[str, Any]]) -> None:
    """``row``'s views state its balance differently: none is chosen (``remaining`` None, its
    cite dropped) and every statement is kept in ``copies``."""
    row["copies"] = [*row.get("copies", ()), *(c for c in copies
                                               if c not in row.get("copies", ()))]
    row["remaining"] = None
    row["cells"] = {k: v for k, v in row["cells"].items() if k != "remaining"}
