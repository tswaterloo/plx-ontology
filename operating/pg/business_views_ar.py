"""The receivable documents view: every Sage AR document, paid or open, with the date Sage
paid it, so the receivables of a past day can be read (``customer_balances`` holds only
what is open now). Registered by ``operating.pg.business_views`` after its own helpers
(import ``business_views``, never this module first). Same rules as there: one row per real
thing, plain columns, currency beside every amount, Sage the system of record."""

from __future__ import annotations

import datetime as dt
from typing import Iterator

from operating.pg.record_class import bc_only, classify
from operating.pg.business_views import (
    AR_HISTORY_PROPS, AR_OPEN, CHAIN_COL, ORDER_RECORD_SYSTEM, SAGE_AR_DOC, Reader, Row,
    Thing, _text, add_chain, aging_bucket, ar_open_docs, customer_chains,
    customer_link, customer_things, doc_type_doc, fill, handle_col, money, pick, to_date, view)
from operating.pg.business_views_links import set_col_handle, single_linked_with_marks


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
       ("invoice_handle", "text", f"handle of linked sales invoice ({AR_OPEN}.sales_invoice; join sales_invoices on handle)"),
       ("shipment_handle", "text", f"handle of linked shipment ({AR_OPEN}.shipment; join shipments on handle)")],
      reads=(AR_OPEN, "Customer", "SalesOrder", "SalesInvoice", "Shipment"),
      memos=("customers", "chains", "ar_open"),
      covers=False, version=4, classed=True)   # every AR document stays in records too
def _receivable_documents(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    docs, things, chains, owner = ar_open_docs(rd)
    so_recs = rd.records("SalesOrder", ())
    so_by_id = {r.object_id: t for t in rd.clusters("SalesOrder", so_recs) for r in t.members} if so_recs else {}
    ar_to_so = rd.linked(f"{AR_OPEN}.sales_order", docs, so_recs) if so_recs else {}

    si_recs = rd.records("SalesInvoice", ())
    si_by_id = {r.object_id: t for t in rd.clusters("SalesInvoice", si_recs) for r in t.members} if si_recs else {}
    ar_to_si = rd.linked(f"{AR_OPEN}.sales_invoice", docs, si_recs) if si_recs else {}

    ship_recs = rd.records("Shipment", ())
    ship_by_id = {r.object_id: t for t in rd.clusters("Shipment", ship_recs) for r in t.members} if ship_recs else {}
    ar_to_ship = rd.linked(f"{AR_OPEN}.shipment", docs, ship_recs) if ship_recs else {}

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
        set_col_handle(row, "invoice_handle", *single_linked_with_marks(ar_to_si.get(oid, ()), si_by_id))
        set_col_handle(row, "shipment_handle", *single_linked_with_marks(ar_to_ship.get(oid, ()), ship_by_id))
        classify(row, rd, pilot=bc_only(thing.members),
                 labels=("document_number", "order_number", "customer_po"), parties=("customer",))
        yield row


from operating.pg import business_views as _bv  # noqa: E402
_bv._register_submodules()
