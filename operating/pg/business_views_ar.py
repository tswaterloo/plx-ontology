"""The receivable documents view: every Sage AR document, paid or open, with the date Sage
paid it, so the receivables of a past day can be read (``customer_balances`` holds only
what is open now). Registered by ``operating.pg.business_views`` after its own helpers
(import ``business_views``, never this module first). Same rules as there: one row per real
thing, plain columns, currency beside every amount, Sage the system of record."""

from __future__ import annotations

import datetime as dt
from typing import Any, Iterator, Mapping

from operating.pg.record_class import bc_only, classify
from operating.pg.business_views import (
    AR_HISTORY_PROPS, AR_OPEN, CHAIN_COL, ORDER_RECORD_SYSTEM, SAGE_AR_DOC, Reader, Row,
    Thing, _text, add_chain, aging_bucket, ar_open_docs, customer_chains,
    customer_link, customer_things, doc_type_doc, invoice_heads, fill, handle_col, money, pick, to_date, view)
from operating.pg.business_views_links import set_col_handle, single_linked_with_marks

def invoice_keys(heads: Mapping[str, Row]) -> tuple[dict[tuple[str, str], list[Thing]], set[str], set[str]]:
    """The invoices ``sales_invoices`` keeps (``invoice_heads``: a test-class invoice is no row,
    so no key) by (number, customer code) as their rows state them, every number they hold, and
    the numbers held with no customer code. Sage numbers its AR document and its order-entry
    invoice alike (the document's idinvc is the invoice's invnumber), so the pair is one invoice
    in both systems; the link the source states (``RelSageArOpenDocument.sales_invoice``) can lag
    the document by days."""
    by_key: dict[tuple[str, str], list[Thing]] = {}
    numbers: set[str] = set()
    uncoded: set[str] = set()
    for row in {id(r): r for r in heads.values()}.values():
        number, code = row.values.get("invoice_number"), row.values.get("customer_code")
        if number is None:
            continue
        numbers.add(number)
        if code is None:
            uncoded.add(number)
        else:
            by_key.setdefault((number, code), []).append(Thing(list(row.members)))
    return by_key, numbers, uncoded


def keyed_invoice(rec: Any, kind: str | None, record_class: str | None,
                  keys: tuple[dict[tuple[str, str], list[Thing]], set[str], set[str]]) -> Thing | None:
    """The ``sales_invoices`` row an AR document with no stated link is, by its key: the one
    kept invoice of its number and customer, else the document's own row, which
    ``sales_invoices`` adds from this very document (``ar_invoices``, ``credit_notes``) unless
    it is a test. Several invoices of the key, a number held with no customer code, a credit
    note of an invoice's number, or a kind with no invoice row: none."""
    by_key, numbers, uncoded = keys
    number, code = _text(getattr(rec.cell("idinvc"), "value", None)), \
        _text(getattr(rec.cell("idcust"), "value", None))
    if number is None or kind not in ("invoice", "credit note") or record_class == "test":
        return None
    if kind == "credit note":
        return None if number in numbers else Thing([rec])
    held = by_key.get((number, code), []) if code is not None else []
    if held or number in uncoded:
        return held[0] if len(held) == 1 else None
    return Thing([rec])


@view("receivable_documents", "Every Sage AR document ever booked, paid or open: invoice, "
      "credit note, receipt and the rest, with its date, due date and the date Sage shows it "
      "paid (paid_date, Sage datepaid: the date of the final payment only, so a part payment "
      "has no date of its own; most receipts and prepayments carry none). What is owed today "
      "is customer_balances. Business Central's aged receivables are not in this view.",
      [("customer", "text", "customer name (the linked customer)"),
       ("customer_code", "text", "Sage customer code"),
       ("document_number", "text", "invoice / credit note / receipt number"),
       ("document_type", "text", doc_type_doc(SAGE_AR_DOC, "receipts, prepayments, "
                                              "unapplied cash and credit notes")),
       ("document_date", "date", "document date (Sage dateinvc)"),
       ("due_date", "date", "due date (Sage datedue)"),
       ("paid_date", "date", "the date Sage shows the document fully paid (datepaid); blank "
        "while open, and blank on most receipts and prepayments (paid, no date)"),
       ("status", "text", "open (Sage swpaid 0) or paid (swpaid 1)"),
       ("original_amount", "money", "document amount (Sage amtinvctc), negative for credits "
        "and receipts as Sage states it"),
       ("amount_due", "money", "remaining balance now (Sage amtduetc); 0 when paid"),
       ("order_number", "text", "the sales order it bills, when stated"),
       ("customer_po", "text", "customer PO, when stated"),
       CHAIN_COL,
       handle_col("customer", f"the document's {AR_OPEN}.customer link"),
       ("order_handle", "text", f"handle of linked sales order ({AR_OPEN}.sales_order; join sales_orders on handle)"),
       ("invoice_handle", "text", f"handle of the sales_invoices row this document is ({AR_OPEN}.sales_invoice, else the invoice of the same number and customer; join sales_invoices on handle); empty for receipts and prepayments, which no invoice row holds"),
       ("shipment_handle", "text", f"handle of linked shipment ({AR_OPEN}.shipment; join shipments on handle)")],
      reads=(AR_OPEN, "Customer", "SalesOrder", "SalesInvoice", "Shipment"),
      memos=("customers", "chains", "ar_open", "invoices", "ar_invoices"),
      covers=False, version=6, classed=True,
      grain=("customer_code", "document_number", "document_type"))   # every AR document stays in records too
def _receivable_documents(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    docs, things, chains, owner = ar_open_docs(rd)
    so_recs = rd.records("SalesOrder", ())
    so_by_id = {r.object_id: t for t in rd.clusters("SalesOrder", so_recs) for r in t.members} if so_recs else {}
    ar_to_so = rd.linked(f"{AR_OPEN}.sales_order", docs, so_recs) if so_recs else {}

    heads = invoice_heads(rd)   # the invoices sales_invoices keeps: a link to a test invoice reaches no row
    si_by_id = {oid: Thing(list(row.members)) for oid, row in heads.items()}
    ar_to_si = rd.linked(f"{AR_OPEN}.sales_invoice", docs, heads) if heads else {}

    ship_recs = rd.records("Shipment", ())
    ship_by_id = {r.object_id: t for t in rd.clusters("Shipment", ship_recs) for r in t.members} if ship_recs else {}
    ar_to_ship = rd.linked(f"{AR_OPEN}.shipment", docs, ship_recs) if ship_recs else {}
    keys = invoice_keys(heads)

    for oid in sorted(docs):
        rec = docs[oid]
        paid = rec.cell("swpaid")
        flag = (_text(paid.value) or "") if paid is not None else ""
        if flag not in ("0", "1"):
            continue   # no paid flag stated: neither open nor paid, so no row
        thing = Thing([rec])
        row = Row(thing)
        row.used(rec, paid)
        row.values["status"] = "open" if flag == "0" else "paid"
        fill(row, thing, "customer_code", "idcust")
        fill(row, thing, "document_number", "idinvc")
        kind, krec = pick(thing, "trxtypetxt")
        row.read(kind, "document_type", SAGE_AR_DOC.get((_text(kind.value) or ""), "other")
                 if kind else None, rec=krec)
        fill(row, thing, "document_date", "dateinvc", to_date)
        fill(row, thing, "due_date", "datedue", to_date)
        fill(row, thing, "paid_date", "datepaid", to_date)   # Sage 0 = not paid: no date
        cur = pick(thing, "codecurn")
        money(row, "original_amount", *pick(thing, "amtinvctc"), cur)
        cell, crec = pick(thing, "amtduetc")
        if cell is None:
            cell, crec = rec.cell("amtduetc"), rec
        money(row, "amount_due", cell, crec, cur)
        if fill(row, thing, "order_number", "idordernbr") is None:
            fill(row, thing, "order_number", "idorder")
        fill(row, thing, "customer_po", "idcustpo")
        add_chain(row, customer_link(row, thing, owner, things, ORDER_RECORD_SYSTEM), chains)
        set_col_handle(row, "order_handle", *single_linked_with_marks(ar_to_so.get(oid, ()), so_by_id))
        set_col_handle(row, "shipment_handle", *single_linked_with_marks(ar_to_ship.get(oid, ()), ship_by_id))
        record_class = classify(row, rd, pilot=bc_only(thing.members),
                                labels=("document_number", "order_number", "customer_po"),
                                parties=("customer",))
        linked, marks = single_linked_with_marks(ar_to_si.get(oid, ()), si_by_id)
        if not ar_to_si.get(oid):   # no stated link (it can lag the document): the key
            linked = keyed_invoice(rec, row.values.get("document_type"), record_class, keys)
        set_col_handle(row, "invoice_handle", linked, marks)
        yield row


from operating.pg import business_views as _bv  # noqa: E402
_bv._register_submodules()
