"""The supplier-document views (``supplier_invoices``, ``supplier_balances``): every Sage AP
document and Business Central purchase invoice once, and what PLX owes suppliers now. Split from
``operating.pg.business_views_supply`` (module size), which imports this module at its end
(import ``business_views``, never this module first)."""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from typing import Any, Iterator, Mapping, Sequence

from operating.pg.record_class import bc_only, classify
from operating.pg.business_views import (
    Reader, Rec, Row, Thing, _rep_handle, _text, aging_bucket, doc_type_doc, fill, handle_col,
    money, money_of, name_linked, party_handle, pick, to_date, view)
from operating.pg import payee_class
from operating.pg.business_views_links import (
    PO_MATCH_DOC, PO_MATCH_SOURCE, PoMatch, PoNumbers, resolve_solid_then_lead, set_col_handle,
    single_linked_with_marks,
)
from operating.pg.business_views_supply import (
    PO_INVOICE, Billed, billed_suppliers, order_supplier_of, supplier_things)


AP_OPEN = "RelSageApOpenDocument"
GL_CHART = ("RelSageGlAccount", "RelSageGlAcgrp", "RelSageApDsd")   # the payee class's records
VENDOR_SUPPLIER_LINKS = ("RelSageApVendor.portal_supplier_by_sage_id",
                         "RelSageApVendor.portal_supplier", "RelSageApVendor.bc_vendor")
# Sage AP's due date is ``dateinvcdu`` (APOBL; AR's ARODOC field is ``datedue``, which AP
# rows do not hold: 0 of 73,437 live on 11-21, every AP due date and aging was empty)
AP_PROPS = ("idinvc", "sage_pk", "idvend", "txttrxtype", "dateinvc", "dateinvcdu", "datedue",
            "amtduetc", "amtinvctc", "codecurn", "swpaid", "idponbr", "descinvc")
SAGE_AP_DOC = {"1": "invoice", "2": "debit note", "3": "credit note", "4": "interest",
               "5": "unapplied cash", "10": "prepayment", "11": "payment"}
AP_DOC_TYPE_DOC = doc_type_doc(SAGE_AP_DOC, "payments, prepayments, unapplied cash and "
                               "credit notes") + "; a Business Central purchase invoice is an invoice"
PURCHASE_INVOICE_PROPS = ("bc_number", "vendor_invoice_number", "order_number",
                          "vendor_number", "invoice_date", "due_date", "status", "currency",
                          "subtotal", "total_amount", "remaining_amount")


def _ap_vendors(rd: Reader) -> dict[str, Thing]:
    recs = rd.records("RelSageApVendor", ("vendname", "vendorid", "shortname", "idgrp",
                                          "glaccnt", "distsetid"))
    return {oid: Thing([rec]) for oid, rec in recs.items()}


def _gl_chart(rd: Reader) -> tuple[dict[str, tuple], dict[str, tuple[str, tuple[Any, ...]]]]:
    def make() -> tuple[dict[str, tuple], dict[str, tuple[str, tuple[Any, ...]]]]:
        accounts = payee_class.chart(
            rd.records("RelSageGlAccount", payee_class.ACCOUNT_PROPS),
            rd.records("RelSageGlAcgrp", payee_class.GROUP_PROPS))
        dist_sets = payee_class.distsets(
            rd.records("RelSageApDsd", payee_class.DISTSET_PROPS), accounts)
        return accounts, dist_sets
    return rd.memo("gl_chart", make)


def _payee(rd: Reader, row: Row, vendor: Thing | None) -> None:
    """``payee_class`` (``payee_class.classify_vendor``): the vendor's default account, or
    its AP distribution set when no default account is set, and the referenced GL records
    are read into that column."""
    if vendor is None:
        row.values["payee_class"] = "unknown"
        return
    accounts, dist_sets = _gl_chart(rd)
    cls, refs = payee_class.classify_vendor(vendor.rep, accounts, dist_sets)
    row.values["payee_class"] = cls
    row.used(vendor.rep, vendor.rep.cell("glaccnt"))
    row.used(vendor.rep, vendor.rep.cell("distsetid"))
    for rec in refs:
        row.read_record(rec.object_id, "*", column="payee_class")


def _ap_row(rd: Reader, rec: Rec, vendors: Mapping[str, Thing],
            owner: Mapping[str, list], as_of: dt.date) -> Row:
    thing = Thing([rec])
    row = Row(thing)
    fill(row, thing, "supplier_code", "idvend")
    if fill(row, thing, "document_number", "idinvc") is None:
        pk_cell, pk_rec = pick(thing, "sage_pk")
        raw_pk = _text(pk_cell.value) if pk_cell is not None else None
        if raw_pk and "|" in raw_pk:
            doc_num = raw_pk.split("|", 1)[1].strip() or None
            if doc_num is not None:
                row.read(pk_cell, "document_number", doc_num, rec=pk_rec)
    kind, krec = pick(thing, "txttrxtype")
    row.read(kind, "document_type", SAGE_AP_DOC.get(_text(kind.value) or "", "other")
             if kind else None, rec=krec)
    fill(row, thing, "document_date", "dateinvc", to_date)
    if fill(row, thing, "due_date", "dateinvcdu", to_date) is None:
        fill(row, thing, "due_date", "datedue", to_date)
    cur = pick(thing, "codecurn")
    cell, crec = pick(thing, "amtduetc")
    if cell is None:
        cell, crec = rec.cell("amtduetc"), rec   # a zero balance is a value
    money(row, "amount_due", cell, crec, cur)
    money(row, "original_amount", *pick(thing, "amtinvctc"), cur)
    fill(row, thing, "po_number", "idponbr")
    fill(row, thing, "description", "descinvc")
    vendor = name_linked(row, owner.get(rec.object_id) or [], vendors, "supplier", "vendname")
    if vendor is not None:
        fill(row, vendor, "vendor_group", "idgrp")
    _payee(rd, row, vendor)
    suppliers, things, of_vendor = vendor_suppliers(rd)
    party_handle(row, "supplier", one_party(
        row, of_vendor.get(vendor.rep.object_id, []) if vendor is not None else [], things))
    return row


def vendor_suppliers(rd: Reader) -> tuple[dict[str, Rec], dict[str, Thing],
                                          dict[str, list[tuple[str, str]]]]:
    """The suppliers, their things and Sage AP vendor id -> its supplier link ends (the
    vendor's settled links to a Portal or BC supplier; memoised)."""
    def make() -> tuple[dict[str, Rec], dict[str, Thing], dict[str, list[tuple[str, str]]]]:
        suppliers, things = supplier_things(rd)
        vendors = _ap_vendors(rd)
        out: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for link_type in VENDOR_SUPPLIER_LINKS:
            for vid, ends in rd.linked(link_type, vendors, suppliers).items():
                out[vid].extend(ends)
        return suppliers, things, out
    return rd.memo("vendor_suppliers", make)


def one_party(row: Row, ends: Sequence[tuple[str, str]], things: Mapping[str, Thing]
              ) -> Thing | None:
    """The one real party ``ends`` reach (its copies' audience keys and the links'
    markings join the row), else None (none, or two different parties)."""
    held = [(c, marks) for c, marks in ends if c in things]
    if len({things[c].rep.object_id for c, _ in held}) != 1:
        return None
    for _c, marks in held:
        row.marks.add(marks)
    thing = things[held[0][0]]
    row.add_thing(thing)
    return thing


VENDOR_GROUP_DOC = ("the Sage AP vendor group of the document's vendor (idgrp: DEF, USD, PAY, PAYACH, "
                    "CONTU). It is how Sage books and pays the vendor, NOT a trade flag: trade "
                    "suppliers and non-trade payees (card issuers, tax bodies, utilities, "
                    "individuals' expenses) share DEF and USD, PAYACH pays by ACH, PAY is "
                    "payroll. The trade / non-trade split is payee_class")


def ap_open_docs(rd: Reader) -> tuple[dict[str, Rec], dict[str, Thing],
                                      dict[str, list[tuple[str, str]]]]:
    """All held Sage AP documents, AP vendors and AP->Vendor links, memoised under
    ``'ap_open'`` so ``supplier_invoices`` and ``supplier_balances`` scan
    ``RelSageApOpenDocument`` once when co-located."""
    def make() -> tuple[dict[str, Rec], dict[str, Thing], dict[str, list[tuple[str, str]]]]:
        docs = rd.records(AP_OPEN, AP_PROPS)
        vendors = _ap_vendors(rd)
        owner = rd.linked(f"{AP_OPEN}.vendor", docs, vendors)
        return docs, vendors, owner
    return rd.memo("ap_open", make)


@view("supplier_invoices", "Every supplier document once: Sage AP documents of every kind "
      "(invoices, debit and credit notes, interest, prepayments, payments; paid or not: "
      "document_type tells them apart, an invoice count is document_type = 'invoice') and "
      "Business Central's purchase invoices (pilot = true). Amounts in "
      "the document's own currency.",
      [("supplier", "text", "supplier name"), ("supplier_code", "text", "vendor code"),
       ("document_number", "text", "the supplier's document number"),
       ("document_type", "text", AP_DOC_TYPE_DOC),
       ("document_date", "date", "document date"), ("due_date", "date", "due date"),
       ("original_amount", "money", "document amount"),
       ("amount_due", "money", "still to pay (0 once paid)"),
       ("paid", "boolean", "fully paid: Sage swpaid 1, else (BC) amount_due 0"),
       ("po_number", "text", "the PO it bills, when stated"),
       ("description", "text", "Sage document description (descinvc)"),
       ("vendor_group", "text", VENDOR_GROUP_DOC),
       ("payee_class", "text", payee_class.DOC + "; a Business Central invoice: unknown"),
       ("po_handle", "text", "handle of linked purchase order (RelSageApOpenDocument.purchase_order / "
        "PurchaseInvoice.invoices, else the order its po_number names by the one PO-number "
        "rule (business_views_links.PoNumbers: the number one order holds, not another "
        "supplier's; else the number without its PO prefix, a line or revision mark or zero "
        "padding, or a number several orders hold, only for the document's own supplier's "
        "order (the same supplier record, or one its party_handles hold as the same business) "
        "not dated after the document); po_match says how, or why none; join purchase_orders "
        "on handle)"),
       ("po_match", "text", PO_MATCH_DOC),
       handle_col("supplier", "a Sage document's vendor (its RelSageApOpenDocument.vendor link) "
                  "and that vendor's settled link to a Portal or BC supplier "
                  f"({', '.join(VENDOR_SUPPLIER_LINKS)}); a BC invoice's "
                  "PurchaseInvoice.billed_by link")],
      reads=(AP_OPEN, "RelSageApVendor", "PurchaseInvoice", "PurchaseOrder", "Supplier", *GL_CHART,
             PO_INVOICE),
      memos=("suppliers", "vendor_suppliers", "gl_chart", "ap_open", "supplier_parties",
             "po_invoice_vendors"),
      version=8, classed=True,
      grain=("supplier_code", "document_number", "document_type"))
def _supplier_invoices(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    docs, vendors, owner = ap_open_docs(rd)
    po_recs = rd.records("PurchaseOrder", (*PO_NUMBER_PROPS, "order_date"))
    po_things = rd.clusters("PurchaseOrder", po_recs) if po_recs else []
    po_by_id = {r.object_id: t for t in po_things for r in t.members}
    ap_to_po = rd.linked(f"{AP_OPEN}.purchase_order", docs, po_recs) if po_recs else {}
    quoted = QuotedPo(rd, po_recs, po_things)

    for oid in sorted(docs):
        rec = docs[oid]
        row = _ap_row(rd, rec, vendors, owner, as_of)
        paid = rec.cell("swpaid")
        row.used(rec, paid)
        row.values["paid"] = None if paid is None else (_text(paid.value) or "") == "1"
        classify(row, rd, pilot=bc_only([rec]), labels=("document_number", "po_number"),
                 parties=("supplier",))
        po_thing, po_lmarks = single_linked_with_marks(ap_to_po.get(oid, ()), po_by_id)
        _po_link(row, po_thing, po_lmarks, quoted)
        yield row
    suppliers, things = supplier_things(rd)
    bc = rd.records("PurchaseInvoice", PURCHASE_INVOICE_PROPS)
    billed_by = rd.linked("PurchaseInvoice.billed_by", bc, suppliers)
    bc_to_po = rd.linked("PurchaseInvoice.invoices", bc, po_recs) if (bc and po_recs) else {}
    bc_to_po_lead = rd.linked("PurchaseInvoice.names_order", bc, po_recs, ("lead",)) if (bc and po_recs) else {}
    for thing in rd.clusters("PurchaseInvoice", bc):
        row = Row(thing)
        party_handle(row, "supplier", name_linked(
            row, [e for r in thing.members for e in billed_by.get(r.object_id, ())],
            things, "supplier"))
        fill(row, thing, "supplier_code", "vendor_number")
        if fill(row, thing, "document_number", "vendor_invoice_number") is None:
            fill(row, thing, "document_number", "bc_number")
        row.values["document_type"] = "invoice"
        fill(row, thing, "document_date", "invoice_date", to_date)
        fill(row, thing, "due_date", "due_date", to_date)
        money_of(row, thing, "original_amount", "total_amount")
        money_of(row, thing, "amount_due", "remaining_amount")
        left = row.values.get("amount_due")
        row.values["paid"] = None if left is None else left == 0
        fill(row, thing, "po_number", "order_number")
        row.values["description"] = None
        classify(row, rd, pilot=bc_only(thing.members), labels=("document_number", "po_number"),
                 parties=("supplier",))
        row.values["payee_class"] = "unknown"
        po_thing, po_lmarks = resolve_solid_then_lead(
            [e for r in thing.members for e in bc_to_po.get(r.object_id, ())],
            [e for r in thing.members for e in bc_to_po_lead.get(r.object_id, ())],
            po_by_id,
        )
        _po_link(row, po_thing, po_lmarks, quoted)
        yield row


PO_NUMBER_PROPS = ("po_number", "sage_po_number", "fm_po_number")


def _po_link(row: Row, linked: Thing | None, link_marks: set[str], quoted: "QuotedPo") -> None:
    """``po_handle`` and ``po_match``: the order a source link names, else the one the
    document's ``po_number`` names (``QuotedPo``). ``po_match`` is read from the orders a
    number match weighed and what every verdict on them rested on, a refusal's ('another
    supplier' on a supplier reached through finance-marked PO invoices) as a match's, with
    the number's cell."""
    got = (PoMatch(linked, PO_MATCH_SOURCE) if linked is not None else quoted.resolve(row))
    set_col_handle(row, "po_handle", got.thing, link_marks)
    row.values["po_match"] = got.outcome
    if linked is not None:
        row.derive("po_match", row, "po_handle")
        return
    for oid in got.reads:
        row.read_record(oid, "*", column="po_handle")
    row.col_link_marks["po_handle"] |= got.marks
    for po in got.weighed:
        for rec in po.members:
            row.read_record(rec.object_id, "*", column="po_match")
    for oid in got.grounds:
        row.read_record(oid, "*", column="po_match")
    row.col_link_marks["po_match"] |= got.ground_marks
    if got.outcome is not None:
        row.derive("po_match", row, "po_number")
    if got.thing is not None:
        row.derive("po_handle", row, "po_number")


class QuotedPo:
    """The purchase order a supplier document names by number: the one PO-number rule
    (``business_views_links.PoNumbers``) with the document's supplier as the business it must
    be. An order is its supplier's (``order_supplier_of``: its ``PurchaseOrder.ordered_from``
    link, else the one supplier its Sage PO invoices' vendor is linked to); the same business
    is the same supplier record, or a record the one party rule (``party_keys``: the
    ``suppliers.party_handles`` of the document's supplier) already holds as the same business.
    A bare number is never settled by the vendor's other references alone: a collision with
    another supplier's order looks the same (measured 2026-12-07: of 145 such links, 23 paired
    suppliers the party rule does not join and whose names differ)."""

    def __init__(self, rd: Reader, po_recs: Mapping[str, Rec], po_things: Sequence[Thing]
                 ) -> None:
        suppliers, things = supplier_things(rd)
        ordered_from = rd.linked("PurchaseOrder.ordered_from", po_recs, suppliers) \
            if po_recs else {}
        billed: Mapping[str, Billed] = billed_suppliers(rd, po_recs)
        self.numbers = PoNumbers(po_things, PO_NUMBER_PROPS)
        # PO rep id -> (its one supplier's handle, the records beyond the order it rests on,
        # their links' markings)
        self.supplier: dict[str, tuple[str, tuple[str, ...], frozenset[str]] | None] = {}
        for t in po_things:
            got = order_supplier_of(t, ordered_from, billed, things)
            self.supplier[t.rep.object_id] = ((_rep_handle(got[0].rep), got[1],
                                               got[2] if got[1] else frozenset())
                                              if got else None)
        self.party, self.objects = supplier_parties(rd)

    def resolve(self, row: Row) -> PoMatch:
        """What ``row``'s ``po_number`` names, by the rule above. Every verdict on an order
        says what it rested on (a party-held supplier's records, a supplier reached through PO
        invoices, with those links' markings): a match's joins ``po_handle``'s class, every
        verdict's (a refusal's too) ``po_match``'s."""
        own = row.values.get("supplier_handle")

        def business(po: Thing) -> tuple[str, Sequence[str], frozenset[str]]:
            held = self.supplier.get(po.rep.object_id)
            if own is None or held is None:
                return "unknown", (), frozenset()
            theirs, via, marks = held
            if own == theirs:
                return "same", via, marks
            if theirs not in self.party.get(own, ()):
                return "other", via, marks
            return ("same", (*via, *self.objects.get(own, ()), *self.objects.get(theirs, ())),
                    marks)

        return self.numbers.resolve(row.values.get("po_number"), business,
                                    row.values.get("document_date"))


def supplier_parties(rd: Reader) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Supplier handle -> every handle of its business (``party_keys.groups`` over the supplier
    rows, the rule ``suppliers.party_handles`` states), and handle -> the row's record ids."""
    def make() -> tuple[dict[str, list[str]], dict[str, list[str]]]:
        from operating.pg import party_keys
        from operating.pg.business_views_supply import _supplier_rows
        rows = list(_supplier_rows(rd))
        got = party_keys.groups({"handle": r.handle, "name": r.values.get("name"),
                                 "email": r.values.get("email"),
                                 "website": r.values.get("website")} for r in rows)
        return got, {r.handle: list(r.objects) for r in rows}
    return rd.memo("supplier_parties", make)


@view("supplier_balances", "What PLX owes suppliers now: every open (unpaid) Sage AP "
      "document with its remaining balance, aged by due date, in its own currency "
      "(prepayments and credit notes negative). Business Central's aged payables are not "
      "in this view.",
      [("supplier", "text", "supplier name"), ("supplier_code", "text", "vendor code"),
       ("document_number", "text", "the supplier's document number"),
       ("document_type", "text", AP_DOC_TYPE_DOC),
       ("document_date", "date", "document date"), ("due_date", "date", "due date"),
       ("amount_due", "money", "remaining balance, Sage AP amtduetc in codecurn; only documents "
        "Sage marks unpaid (swpaid 0)"),
       ("original_amount", "money", "document amount"),
       ("days_overdue", "integer", "as_of - due_date in days (Sage AP dateinvcdu); 0 or less: "
        "not yet due. Overdue = owed and past due: amount_due > 0 and days_overdue > 0; a "
        "credit, receipt or prepayment (amount_due < 0) is never overdue whatever its date "
        "(net it in only when a net balance is asked for)"),
       ("aging_bucket", "text", "days_overdue in buckets: current (0 or less), 1-30, "
        "31-60, 61-90, over 90"),
       ("po_number", "text", "the PO it bills, when stated"),
       ("description", "text", "Sage document description (descinvc)"),
       ("vendor_group", "text", VENDOR_GROUP_DOC),
       ("payee_class", "text", payee_class.DOC),
       ("as_of", "date", "the day the aging was computed"),
       handle_col("supplier", "a Sage document's vendor (its RelSageApOpenDocument.vendor link) "
                  "and that vendor's settled link to a Portal or BC supplier "
                  f"({', '.join(VENDOR_SUPPLIER_LINKS)}); a BC invoice's "
                  "PurchaseInvoice.billed_by link")],
      reads=(AP_OPEN, "RelSageApVendor", "Supplier", *GL_CHART),
      memos=("suppliers", "vendor_suppliers", "gl_chart", "ap_open"), covers=False, version=4,
      classed=True,
      grain=("supplier_code", "document_number", "document_type"))   # the open documents only
def _supplier_balances(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    docs, vendors, owner = ap_open_docs(rd)
    for oid in sorted(docs):
        rec = docs[oid]
        paid = rec.cell("swpaid")
        if paid is None or (_text(paid.value) or "") != "0":
            continue   # paid (or no paid flag stated): not open
        row = _ap_row(rd, rec, vendors, owner, as_of)
        row.used(rec, paid)
        days, bucket = aging_bucket(row.values.get("due_date"), as_of)
        row.values["days_overdue"], row.values["aging_bucket"] = days, bucket
        for col in ("days_overdue", "aging_bucket"):
            row.derive(col, row, "due_date")
        row.values["as_of"] = as_of
        classify(row, rd, pilot=bc_only([rec]), labels=("document_number", "po_number"),
                 parties=("supplier",))
        yield row
