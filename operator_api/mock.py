"""Mock backend (``--mock``): realistic, wholly synthetic payloads in the contract's shapes,
so the front end can be built and demoed before the real backend answers.

Evidence label: isolated-fixture. Every company, person, number and handle below is
invented; nothing was read from a PLX system. The payloads go through the same pydantic
models as the real backend's, so a shape the contract does not allow fails here first.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import os
import re
import secrets
import threading
import time
from typing import Any, Iterator, Mapping, Optional, Sequence
from urllib.parse import quote

from operating.answer_gate import _sentences

from . import models as m, presentation, proposals
from .actions import ActionsMixin
from .brief_email import BriefEmailMixin
from .quote_api import QuoteMixin
from .model_files import ModelFilesMixin
from .autopilot_api import AutopilotMixin
from .autopilot_area import AutopilotAreaMixin
from .prepared_area import PreparedWritesMixin
from .assistant_tools import AssistantToolsMixin
from .autopilot_studio import AutopilotStudioMixin
from .doc_fill_api import DocFillMixin
from .entry_create_api import EntryCreateMixin
from .doc_style_api import DocStyleMixin
from .instruct_api import InstructMixin
from .templates_api import TemplatesMixin
from .ask_drafts import AskDraftsMixin
from .write_intents_api import WriteIntentsMixin
from .watch import MockWatchMixin
from .auth import Reader, sign_in_kind
from .errors import RecordNotFound, UserFacing

LABEL = "FIXTURE: synthetic demo data (isolated-fixture), not real PLX records"
NOW = datetime(2026, 10, 29, 14, 5, tzinfo=timezone.utc)


def _iso(delta_hours: float = 0) -> str:
    return (NOW - timedelta(hours=delta_hours)).isoformat().replace("+00:00", "Z")


def obj_url(kind: str, object_id: str) -> str:
    return f"/object/{kind}/{quote(object_id, safe='')}"


def src_url(handle: str) -> str:
    return f"/source?handle={quote(handle, safe='')}"


def src(system: str, handle: str, label: str, *, quote_text: str | None = None,
        fields: dict[str, str] | None = None, hours: float = 1) -> m.Source:
    return m.Source(system=system, handle=handle, label=label, quote=quote_text,
                    fields=fields, open_url=src_url(handle), as_of=_iso(hours))


# ---- the synthetic world ------------------------------------------------------------

OBJECTS: list[dict[str, Any]] = [
    {"object_id": "PurchaseOrder:demo:90412", "type": "PurchaseOrder", "label": "PO 90412",
     "sublabel": "Maple Leaf Soapworks · due 17 Oct · 12 days late", "aliases": ["90412"]},
    {"object_id": "PurchaseOrder:demo:90388", "type": "PurchaseOrder", "label": "PO 90388",
     "sublabel": "Northwind Packaging · due 24 Oct · 5 days late", "aliases": ["90388"]},
    {"object_id": "PurchaseOrder:demo:90455", "type": "PurchaseOrder", "label": "PO 90455",
     "sublabel": "Ridgeway Labels · due 3 Nov · at risk", "aliases": ["90455"]},
    {"object_id": "SalesOrder:demo:77120", "type": "SalesOrder", "label": "SO 77120",
     "sublabel": "Glow Botanicals · ships 6 Nov", "aliases": ["77120"]},
    {"object_id": "SalesOrder:demo:77131", "type": "SalesOrder", "label": "SO 77131",
     "sublabel": "Glow Botanicals · invoiced 20 Oct", "aliases": ["77131"]},
    {"object_id": "Supplier:demo:maple-leaf", "type": "Supplier",
     "label": "Maple Leaf Soapworks", "sublabel": "Supplier · Ontario, Canada",
     "aliases": ["maple leaf", "soapworks", "canadian soap"]},
    {"object_id": "Supplier:demo:northwind", "type": "Supplier",
     "label": "Northwind Packaging Ltd", "sublabel": "Supplier · cartons and shippers",
     "aliases": ["northwind"]},
    {"object_id": "Supplier:demo:ridgeway", "type": "Supplier", "label": "Ridgeway Labels",
     "sublabel": "Supplier · printed labels", "aliases": ["ridgeway"]},
    {"object_id": "Customer:demo:glow", "type": "Customer", "label": "Glow Botanicals",
     "sublabel": "Customer · retail skincare", "aliases": ["glow"]},
    {"object_id": "Customer:demo:harbor", "type": "Customer", "label": "Harbor Skin Co",
     "sublabel": "Customer · spa and hotel", "aliases": ["harbor", "harbour"]},
    {"object_id": "Item:demo:BAR-LAV-100", "type": "Item",
     "label": "BAR-LAV-100 Lavender soap bar 100 g", "sublabel": "Item · finished good",
     "aliases": ["lavender", "soap bar"]},
    {"object_id": "AssemblyOrder:demo:AO-7712", "type": "AssemblyOrder", "label": "AO-7712",
     "sublabel": "BAR-LAV-100 · 12,000 EA · for SO 77120", "aliases": ["ao-7712"]},
    {"object_id": "Lot:demo:L-24-0917", "type": "Lot", "label": "Lot L-24-0917",
     "sublabel": "BAR-LAV-100 · received 2 Oct", "aliases": ["l-24-0917"]},
]

H_PO = "bc://demo/purchaseOrders/90412"
H_PO_LINE = "bc://demo/purchaseOrderLines/90412-10000"
H_MAIL = "graph-mail://demo/messages/msg-5531"
H_MAIL2 = "graph-mail://demo/messages/msg-5560"
H_PORTAL = "api://demo/app_purchase_order/90412"
H_TEAMS = "teams://demo/channels/purchasing/messages/88121"
H_FILE = "sharepoint://demo/drives/purchasing/items/quote-maple-leaf-2026.pdf"

PO_ROW = src("BC", H_PO, "BC purchase order 90412", fields={
    "No.": "90412", "Buy-from Vendor": "Maple Leaf Soapworks",
    "Expected Receipt Date": "2026-10-17", "Status": "Released"}, hours=0.5)
PO_LINE = src("BC", H_PO_LINE, "BC PO 90412 line 10000", fields={
    "Item": "BAR-LAV-100", "Quantity": "12000", "Outstanding Quantity": "12000",
    "Unit of Measure": "EA", "Direct Unit Cost": "0.84", "Currency": "CAD"}, hours=0.5)
MAIL = src("Email", H_MAIL, "Email from Maple Leaf Soapworks, 21 Oct",
           quote_text="Our saponification line was down for maintenance; the 12,000 "
                      "lavender bars will now ship on 4 November.", hours=2)
MAIL2 = src("Email", H_MAIL2, "Email to Maple Leaf Soapworks, 27 Oct",
            quote_text="Can you confirm the 4 November ship date still holds? Glow "
                       "Botanicals needs the bars for SO 77120.", hours=2)
PORTAL = src("Portal", H_PORTAL, "Portal PO 90412", fields={
    "PO": "90412", "Promised date": "2026-10-24", "Buyer": "Purchasing team"}, hours=0.2)
TEAMS = src("Teams", H_TEAMS, "Teams #purchasing, 22 Oct",
            quote_text="Maple Leaf pushed 90412 to Nov 4, flagging for the Glow order.",
            hours=3)
FILE = src("File", H_FILE, "Quote Maple Leaf Soapworks 2026.pdf",
           quote_text="Unit price CAD 0.84 per bar, FOB Mississauga, lead time 3 weeks.",
           hours=30)

FRESH = m.Freshness(as_of=_iso(3), label="Data as of 11:05 today", sources=[
    m.FreshnessSource(system="BC", as_of=_iso(0.5), age_seconds=1800),
    m.FreshnessSource(system="Portal", as_of=_iso(0.2), age_seconds=720),
    m.FreshnessSource(system="Email", as_of=_iso(2), age_seconds=7200),
    m.FreshnessSource(system="Teams", as_of=_iso(3), age_seconds=10800)])

HIDDEN_FINANCE = m.Hidden(count=3, by_owner=[m.HiddenOwner(owner_or_team="Finance",
                                                           count=3)],
                          message="3 more items match, but you don't have access. "
                                  "Ask Finance.")
NO_HIDDEN = m.Hidden(count=0, by_owner=[], message=None)

PO_REF = m.ObjectRef(object_id="PurchaseOrder:demo:90412", type="PurchaseOrder",
                     label="PO 90412", open_url=obj_url("PurchaseOrder",
                                                        "PurchaseOrder:demo:90412"))

def _line(line_id: str, label: str) -> m.ObjectRef:
    oid = f"PurchaseOrderLine:demo:{line_id}"
    return m.ObjectRef(object_id=oid, type="PurchaseOrderLine", label=label,
                       open_url=obj_url("PurchaseOrderLine", oid))


# The supplier promised each item its own date (a firm link: the confirmation names the
# PO and comes from the supplier's domain); one line is past its promise, one is not.
PROMISE_90412 = m.VendorPromise(
    link="confirmed", state="late", promised_date="2026-10-24", days_late=5,
    measured_against="today", source=MAIL, per_line=True,
    lines=[m.PromiseLine(line=_line("90412-10000", "Line 10000 · BAR-LAV-100 Lavender soap "
                                    "bar 100 g"), promised_date="2026-10-24", state="late",
                         days_late=5, matched_by="item_code", source=MAIL),
           m.PromiseLine(line=_line("90412-20000", "Line 20000 · BOX-GIFT-6 Gift box of 6"),
                         promised_date="2026-11-04", state="not_due",
                         matched_by="description", source=MAIL)])

CONTACT = "Jordan Lee <jordan.lee@mapleleaf.example>"
PO_TRAIL = m.EvidenceTrail(kind="purchase_order", title="Why PO 90412 is late", trails=[
    m.PoTrail(
        subject=m.ObjectRef(object_id="PurchaseOrder:demo:90412", type="PurchaseOrder",
                            label="PO 90412",
                            open_url=obj_url("PurchaseOrder", "PurchaseOrder:demo:90412")),
        state="late", days_late=12,
        verdict="12 days late: due 2026-10-17, nothing received.",
        eta=m.EtaCheck(state="confirmed", text="Yes: the vendor confirmed 2026-11-04 "
                       "(revised 1 time).", source=MAIL, promise=PROMISE_90412),
        steps=[m.TrailStep(kind="due_date", title="Requested by 2026-10-17", source=PO_ROW,
                           detail="the governing requested-by date",
                           check="read_from_record"),
               m.TrailStep(kind="due_date", title="Expected on a line by 2026-10-17",
                           source=PO_LINE, check="read_from_record"),
               m.TrailStep(kind="po_issued", at="2026-09-26", title="PO issued",
                           source=PO_ROW, check="read_from_record"),
               m.TrailStep(kind="revision", at="2026-10-21",
                           title="Promise revised from 2026-10-17 to 2026-11-04",
                           source=MAIL, check="read_from_record"),
               m.TrailStep(kind="follow_up", at="2026-10-21",
                           title="Email from the vendor side: Delay on lavender bars",
                           source=MAIL, check="lead", sender=CONTACT),
               m.TrailStep(kind="follow_up", at="2026-10-27",
                           title="Email we sent: Can you confirm 4 November?",
                           source=MAIL2, check="lead"),
               m.TrailStep(kind="verdict", at="2026-10-29",
                           title="12 days late: due 2026-10-17, nothing received.",
                           source=PO_ROW, check="computed_from_cited_records")],
        next_action=m.NextAction(text="The promise moved once, to 2026-11-04: confirm it "
                                      "still holds with the vendor.", rule="promise_moved",
                                 contact=CONTACT, contact_source=MAIL))])

H_PO_88 = "bc://demo/purchaseOrders/90388"
H_MAIL_55 = "graph-mail://demo/messages/msg-5602"
PO_88 = src("BC", H_PO_88, "BC purchase order 90388", fields={
    "Expected Receipt Date": "2026-10-24"})
LEAD_MAIL = src("Email", H_MAIL_55, "Email from ridgeway-print.example, 28 Oct",
                quote_text="Re: labels for order 90455 - we expect to dispatch around "
                           "6 November.", hours=4)


def _po_trail(oid: str, label: str, *, state: str, days: int | None, verdict: str,
              eta: m.EtaCheck, steps: list[m.TrailStep]) -> m.EvidenceTrail:
    ref = m.ObjectRef(object_id=oid, type="PurchaseOrder", label=label,
                      open_url=obj_url("PurchaseOrder", oid))
    return m.EvidenceTrail(kind="purchase_order", title=f"Evidence for {label}", trails=[
        m.PoTrail(subject=ref, state=state, days_late=days, verdict=verdict, eta=eta,
                  steps=steps)])


TRAILS = {
    "PurchaseOrder:demo:90388": _po_trail(
        "PurchaseOrder:demo:90388", "PO 90388", state="late", days=5,
        verdict="5 days late: due 2026-10-24, nothing received.",
        eta=m.EtaCheck(state="no_confirmation_found", text="No vendor confirmation found "
                       "in the mail, files and records searched."),
        steps=[m.TrailStep(kind="due_date", title="Requested by 2026-10-24", source=PO_88,
                           check="read_from_record")]),
    "PurchaseOrder:demo:90455": _po_trail(
        "PurchaseOrder:demo:90455", "PO 90455", state="not_due", days=None,
        verdict="Not late yet: open on 2026-10-29, due by 2026-11-03.",
        eta=m.EtaCheck(state="lead_only", text="Lead only: a document that looks like a "
                       "confirmation names this PO, but its link to the PO is not "
                       "confirmed, so its date does not count.", source=LEAD_MAIL,
                       promise=m.VendorPromise(link="unconfirmed_link", state="not_judged",
                                               promised_date="2026-11-06",
                                               source=LEAD_MAIL)),
        steps=[m.TrailStep(kind="lead", at="2026-10-28", title="A message names this PO "
                           "and a dispatch date", source=LEAD_MAIL, check="lead")]),
}

# A customer order's materials: the assembly made for SO 77120 consumes PO 90412's bars.
_ref = lambda kind, oid, label: m.ObjectRef(object_id=oid, type=kind, label=label,  # noqa: E731
                                            open_url=obj_url(kind, oid))
TRAILS["SalesOrder:demo:77120"] = m.EvidenceTrail(
    kind="materials", title="Materials for SO 77120, late first", materials=[
        m.MaterialRow(order=_ref("SalesOrder", "SalesOrder:demo:77120", "SO 77120"),
                      assembly=_ref("AssemblyOrder", "AssemblyOrder:demo:AO-7712",
                                    "AO-7712"),
                      item=_ref("Item", "Item:demo:BAR-LAV-100",
                                "BAR-LAV-100 Lavender soap bar 100 g"),
                      po=PO_REF, state="late", days_late=12,
                      verdict="12 days late: due 2026-10-17, nothing received.")])
AT_RISK_77120 = m.ObjectStatus(state="at_risk", text="At risk: needs PO 90412's bars, which "
                               "now arrive 4 Nov; ships 6 Nov", sources=[MAIL2])

# ---- margin (the order's and the customer's, on item cost only) ----------------------
H_INV = "bc://demo/salesInvoiceLines/SI-55120-10000"
H_ILE = "bc://demo/itemLedgerEntries/884120"
INV = src("BC", H_INV, "BC sales invoice SI-55120 line 10000", fields={
    "Item": "BAR-LAV-100", "Quantity": "120", "Unit Price": "2.20"})
ILE = src("BC", H_ILE, "BC item ledger entry 884120", fields={
    "Item": "BAR-LAV-100", "Cost Amount (Actual)": "-260.40"})
SO_REF = m.ObjectRef(object_id="SalesOrder:demo:77120", type="SalesOrder", label="SO 77120",
                     open_url=obj_url("SalesOrder", "SalesOrder:demo:77120"))
SO_NOCOST = m.ObjectRef(object_id="SalesOrder:demo:77131", type="SalesOrder",
                        label="SO 77131", open_url=obj_url("SalesOrder",
                                                           "SalesOrder:demo:77131"))
BREAKDOWN_77120 = m.CostBreakdown(
    order=SO_REF, date="2026-10-02", revenue=m.Money(amount="264.00", currency="CAD"),
    booked_cost=m.Money(amount="260.40", currency="CAD"),
    margin=m.Money(amount="3.60", currency="CAD"), margin_pct="1.36",
    lines=[m.CostLine(label="item BAR-LAV-100 (Lavender soap bar 100 g)", quantity="120",
                      unit="PCS", revenue=m.Money(amount="264.00", currency="CAD"),
                      booked_cost=m.Money(amount="260.40", currency="CAD"),
                      margin=m.Money(amount="3.60", currency="CAD"), unit_price="2.20",
                      unit_cost="2.17", sources=[INV, ILE])],
    cost_sources=[m.CostSource(kind="item_ledger", label="item BAR-LAV-100",
                               detail="1 entry", amount=m.Money(amount="260.40",
                                                                currency="CAD"),
                               sources=[ILE])],
    drivers=["Item BAR-LAV-100 (Lavender soap bar 100 g) on SO 77120 against SO 76980 "
             "(2026-06-11, the previous order with it): item cost 2.17 CAD/PCS against "
             "1.59 CAD/PCS, up 36.5%, which took 69.60 CAD off the margin at 120 PCS; the "
             "price was unchanged at 2.20 CAD/PCS."],
    why=["Item cost rose 36.5% (1.59 → 2.17 CAD/PCS) while the price was unchanged: "
         "−69.60 CAD against SO 76980 (2026-06-11)."])


def _profit(customer: m.ObjectRef, *, focus: m.CostBreakdown | None) -> m.Profitability:
    return m.Profitability(
        customer=customer, period_start="2025-10-29", period_end="2026-10-29",
        period="the last 12 months", revenue=m.Money(amount="1840.00", currency="CAD"),
        booked_cost=m.Money(amount="1512.40", currency="CAD"),
        margin=m.Money(amount="327.60", currency="CAD"), margin_pct="17.80",
        orders_in_period=3, orders_counted=2, orders_read=3,
        ranking="partial: the 2 checked orders only; 1 invoiced order has no cost value in "
                "BC (SO 77131)",
        margin_note="Labour and overhead aren't booked in Business Central, so this "
                    "overstates true margin.",
        orders=[m.OrderMargin(order=SO_REF, date="2026-10-02",
                              revenue=m.Money(amount="264.00", currency="CAD"),
                              booked_cost=m.Money(amount="260.40", currency="CAD"),
                              margin=m.Money(amount="3.60", currency="CAD"), margin_pct="1.36"),
                m.OrderMargin(order=SO_NOCOST, date="2026-10-20", gap="cost not valued",
                              gap_code="COST_NOT_VALUED")],
        breakdown=focus)


GLOW = m.ObjectRef(object_id="Customer:demo:glow", type="Customer", label="Glow Botanicals",
                   open_url=obj_url("Customer", "Customer:demo:glow"))
H_SAGE = "sage://demo/salesInvoices/harbor-2026"
SAGE_INV = src("Sage", H_SAGE, "Sage invoices, Harbor Skin Co", hours=26)
HARBOR_SUMMARY = m.CustomerSummary(revenue=[m.CustomerAmount(
    label="Invoiced (excluding tax)", period="last 12 months (since 2025-10-29)",
    money=m.Money(amount="12480.00", currency="CAD"), count=9, system="Sage",
    sources=[SAGE_INV])])

CONFLICT_DATE = m.Conflict(field="Expected receipt date", subject="PO 90412", values=[
    m.ConflictValue(value="2026-10-17", source=PO_ROW, trusted=True,
                    why="Business Central is the system of record for receipts and "
                        "expected receipt dates."),
    m.ConflictValue(value="2026-10-24", source=PORTAL, trusted=False,
                    why="The Portal's promised date was entered later by hand and "
                        "Business Central was not updated.")])


# ---- the demo's supplier and customer pages (fixture) ---------------------------------

def _po_ref(n: str) -> m.ObjectRef:
    return m.ObjectRef(object_id=f"PurchaseOrder:demo:{n}", type="PurchaseOrder",
                       label=f"PO {n}", open_url=obj_url("PurchaseOrder",
                                                         f"PurchaseOrder:demo:{n}"))


def _so_row(n: str, day: str, status: str, amount: str) -> m.OrderRow:
    oid = f"SalesOrder:demo:{n}"
    return m.OrderRow(object_id=oid, label=f"SO {n}", open_url=obj_url("SalesOrder", oid),
                      date=day, status=status, amount=m.Money(amount=amount, currency="CAD"),
                      sources=[src("BC", f"bc://demo/salesOrders/{n}", f"BC sales order {n}")])


def _vendor_fact(label: str, value: str, field: str, table: str = "vendors") -> m.Fact:
    """A party's field as the real page states it: "Label: value", cited to that field."""
    return m.Fact(text=f"{label}: {value}", sources=[src(
        "BC", f"bc://demo/{table}/{field}", f"BC {table[:-1]} card", fields={field: value})])


def _mail(n: str, label: str, quote_text: str, hours: float) -> m.Source:
    return src("Email", f"graph-mail://demo/messages/{n}", label, quote_text=quote_text,
               hours=hours)


def _r(kind: str, oid: str, label: str) -> m.ObjectRef:
    return m.ObjectRef(object_id=oid, type=kind, label=label, open_url=obj_url(kind, oid))


# The other records' people, links and activity, as the real page reads them (fixture only).
RECORD_EXTRAS: dict[str, dict[str, Any]] = {
    # a document on the order the demo reader may not open: counted, never titled
    "PurchaseOrder:demo:90412": {"linked_withheld": 1},
    "SalesOrder:demo:77120": {
        "related": [_r("Customer", "Customer:demo:glow", "Glow Botanicals"),
                    _r("AssemblyOrder", "AssemblyOrder:demo:AO-7712", "AO-7712"),
                    _r("PurchaseOrder", "PurchaseOrder:demo:90412", "PO 90412")],
        "people": [m.Person(name="Nadia Haddad", role="Customer buyer",
                            organisation="Glow Botanicals", sources=[MAIL2]),
                   m.Person(name="Sam Okafor", role="Account manager", organisation="PLX",
                            sources=[PORTAL])],
        "timeline": [m.TimelineEvent(at="2026-10-02T14:00:00Z", system="Portal",
                                     title="Order entered", source=PORTAL),
                     m.TimelineEvent(at="2026-10-22T09:40:00Z", system="Teams",
                                     title="Purchasing flags the lavender bars", source=TEAMS),
                     m.TimelineEvent(at="2026-10-27T16:20:00Z", system="Email",
                                     title="We asked Maple Leaf to confirm 4 Nov", source=MAIL2)],
        "linked": [m.LinkedItem(kind="teams", label="#purchasing thread",
                                at="2026-10-22T09:40:00Z", source=TEAMS)]},
    "AssemblyOrder:demo:AO-7712": {
        "related": [_r("SalesOrder", "SalesOrder:demo:77120", "SO 77120"),
                    _r("PurchaseOrder", "PurchaseOrder:demo:90412", "PO 90412"),
                    _r("Item", "Item:demo:BAR-LAV-100", "BAR-LAV-100 Lavender soap bar 100 g")],
        "people": [m.Person(name="Priya Nair", role="Planner", organisation="PLX",
                            sources=[PORTAL])],
        "timeline": [m.TimelineEvent(at="2026-10-03T13:00:00Z", system="BC",
                                     title="Assembly order released", source=PO_ROW),
                     m.TimelineEvent(at="2026-10-21T13:12:00Z", system="Email",
                                     title="Bars it needs delayed to 4 Nov", source=MAIL)]},
    "Item:demo:BAR-LAV-100": {
        "related": [_r("PurchaseOrder", "PurchaseOrder:demo:90412", "PO 90412"),
                    _r("SalesOrder", "SalesOrder:demo:77120", "SO 77120"),
                    _r("Lot", "Lot:demo:L-24-0917", "Lot L-24-0917"),
                    _r("Supplier", "Supplier:demo:maple-leaf", "Maple Leaf Soapworks")],
        "timeline": [m.TimelineEvent(at="2026-10-02T15:00:00Z", system="BC",
                                     title="Lot L-24-0917 received", source=PO_LINE)],
        "linked": [m.LinkedItem(kind="document", label="Quote 2026 (PDF)", source=FILE)]},
    "Lot:demo:L-24-0917": {
        "related": [_r("Item", "Item:demo:BAR-LAV-100", "BAR-LAV-100 Lavender soap bar 100 g")],
        "people": [m.Person(name="Ana Example", role="QC lead", organisation="PLX",
                            sources=[TEAMS])],
        "timeline": [m.TimelineEvent(at="2026-10-02T15:00:00Z", system="BC",
                                     title="Received", source=PO_LINE)]},
}


PARTY_PAGES: dict[str, dict[str, Any]] = {
    "Supplier:demo:maple-leaf": {
        "status": m.ObjectStatus(state="late", text="Late by 12 days: PO 90412",
                                 sources=[PO_ROW]),
        "facts": [_vendor_fact("Code", "V-1042", "number"),
                  _vendor_fact("Currency", "CAD", "currency"),
                  _vendor_fact("Payment terms", "Net 30", "payment_terms_code"),
                  _vendor_fact("Blocked", "No", "blocked")],
        "related": [_po_ref("90412"), _po_ref("90477"), _po_ref("90503"), _po_ref("90398")],
        "late_lines": [m.LateLine(line="PO number: 90412", item="BAR-LAV-100",
                                  quantity="12000 EA", due_date="2026-10-17", days_late=12,
                                  sources=[PO_LINE])],
        "people": [m.Person(name="Jordan Lee", role="Sales and order desk",
                            organisation="Maple Leaf Soapworks", sources=[MAIL]),
                   m.Person(name="Priya Nair", role="Accounts receivable",
                            organisation="Maple Leaf Soapworks", sources=[MAIL2]),
                   m.Person(name="Dana Ortiz", role="Buyer", organisation="PLX",
                            sources=[PORTAL])],
        "timeline": [
            m.TimelineEvent(at="2026-10-27T16:20:00Z", system="Email",
                            title="We asked to confirm 4 Nov for PO 90412", source=MAIL2),
            m.TimelineEvent(at="2026-10-22T09:40:00Z", system="Teams",
                            title="Purchasing flags PO 90412 against SO 77120", source=TEAMS),
            m.TimelineEvent(at="2026-10-21T13:12:00Z", system="Email",
                            title="Maple Leaf moves PO 90412 to 4 Nov",
                            summary="Soap line down for maintenance", source=MAIL),
            m.TimelineEvent(at="2026-10-14T15:05:00Z", system="BC",
                            title="PO 90477 received in full", source=PO_ROW),
            m.TimelineEvent(at="2026-09-26T15:00:00Z", system="BC", title="PO 90412 released",
                            source=PO_ROW)],
        "linked": [
            m.LinkedItem(kind="email", label="Re: PO 90412 ship date", at="2026-10-27T16:20:00Z",
                         source=MAIL2),
            m.LinkedItem(kind="email", label="Line maintenance: revised ship dates",
                         at="2026-10-21T13:12:00Z", source=MAIL),
            m.LinkedItem(kind="teams", label="#purchasing: Maple Leaf delay",
                         at="2026-10-22T09:40:00Z", source=TEAMS),
            m.LinkedItem(kind="document", label="Quote 2026 (PDF)", source=FILE)],
    },
    "Customer:demo:glow": {
        "status": m.ObjectStatus(state="at_risk", text="SO 77120 at risk: waits on PO 90412",
                                 sources=[PO_ROW]),
        "facts": [_vendor_fact("Code", "C-2210", "number", "customers"),
                  _vendor_fact("Currency", "CAD", "currency", "customers"),
                  _vendor_fact("Payment terms", "Net 45", "payment_terms_code", "customers")],
        "customer": m.CustomerSummary(
            revenue=[m.CustomerAmount(label="Invoiced (excluding tax)",
                                      period="last 12 months (since 2025-11-11)",
                                      money=m.Money(amount="1840.00", currency="CAD"),
                                      count=3, system="BC", sources=[INV])],
            # the same three orders the margin section reads (264 + 1,104 + 472 = 1,840)
            orders_total=4, open_orders=2,
            open_list=[_so_row("77120", "2026-10-02", "Open", "264.00"),
                       _so_row("77152", "2026-11-09", "Released", "412.00")],
            recent_orders=[_so_row("77131", "2026-10-20", "Invoiced", "1104.00"),
                           _so_row("77102", "2026-09-22", "Invoiced", "472.00")]),
        "people": [m.Person(name="Nadia Haddad", role="Purchasing",
                            organisation="Glow Botanicals",
                            sources=[_mail("msg-6012", "Email from Glow Botanicals, 9 Nov",
                                           "Could you split SO 77120?", 40)]),
                   m.Person(name="Claire Dubois", role="Account manager", organisation="PLX",
                            sources=[PORTAL])],
        "timeline": [
            m.TimelineEvent(at="2026-11-09T14:10:00Z", system="Email",
                            title="Glow asks to split SO 77120",
                            source=_mail("msg-6012", "Email from Glow Botanicals, 9 Nov",
                                         "Could you split SO 77120?", 40)),
            m.TimelineEvent(at="2026-11-09T16:00:00Z", system="BC", title="SO 77152 entered",
                            source=INV),
            m.TimelineEvent(at="2026-10-20T15:30:00Z", system="BC",
                            title="SO 77131 invoiced, CAD 1,104.00", source=INV)],
        "linked": [m.LinkedItem(kind="email", label="Split shipment for SO 77120?",
                                at="2026-11-09T14:10:00Z",
                                source=_mail("msg-6012", "Email from Glow Botanicals, 9 Nov",
                                             "Could you split SO 77120?", 40))],
    },
}


def _late_answer(question: str) -> dict[str, Any]:
    return {
        "outcome": "answered",
        "direct_answer": "PO 90412 from Maple Leaf Soapworks is 12 days late: it was due "
                         "17 Oct and the supplier now says it ships 4 November because "
                         "their soap line was down.",
        "facts": [
            m.Fact(text="PO 90412 for 12,000 BAR-LAV-100 bars was expected on "
                        "17 Oct 2026; nothing has been received.",
                   sources=[PO_ROW, PO_LINE], check="value_matches_record"),
            m.Fact(text="On 21 Oct Maple Leaf Soapworks wrote that the bars will now ship "
                        "on 4 November after maintenance on their line.",
                   sources=[MAIL], check="quote_matches_text"),
            m.Fact(text="The order feeds SO 77120 for Glow Botanicals, which ships 6 Nov.",
                   sources=[MAIL2, TEAMS], check="quote_matches_text"),
        ],
        "not_found": [m.NotFound(what="A confirmed new ship date in writing after 27 Oct",
                                 where_it_would_live="An email reply from Maple Leaf "
                                 "Soapworks to Purchasing, or the BC PO's expected "
                                 "receipt date")],
        "hidden": HIDDEN_FINANCE, "conflicts": [CONFLICT_DATE], "subjects": [PO_REF],
        "did_you_mean": []}


def _landed_answer(question: str) -> dict[str, Any]:
    return {
        "outcome": "partial",
        "direct_answer": "Landed cost for PO 90412 is not complete yet: goods are "
                         "CAD 10,080.00; freight and duty are not on record.",
        "facts": [m.Fact(text="Goods: 12,000 bars at CAD 0.84 = CAD 10,080.00.",
                         sources=[PO_LINE, FILE], check="expression_matches_inputs")],
        "not_found": [m.NotFound(what="Freight invoice", where_it_would_live="A carrier "
                                 "invoice posted in BC, or the forwarder's email"),
                      m.NotFound(what="Duty and brokerage", where_it_would_live="The "
                                 "customs broker's entry summary (Finance)")],
        "hidden": HIDDEN_FINANCE, "conflicts": [], "subjects": [PO_REF], "did_you_mean": []}


def _ambiguous_answer(question: str) -> dict[str, Any]:
    refs = [m.ObjectRef(object_id=o["object_id"], type=o["type"], label=o["label"],
                        open_url=obj_url(o["type"], o["object_id"]))
            for o in OBJECTS if o["type"] in ("Customer",)]
    return {"outcome": "partial",
            "direct_answer": "I found more than one customer that could match. Which one "
                             "did you mean?",
            "facts": [], "not_found": [], "hidden": NO_HIDDEN, "conflicts": [],
            "subjects": [], "did_you_mean": refs}


def _unknown_answer(question: str) -> dict[str, Any]:
    return {"outcome": "not_found",
            "direct_answer": "I couldn't find records that answer this.",
            "facts": [], "not_found": [m.NotFound(
                what="Records matching your question",
                where_it_would_live="Try naming a PO, order, customer, supplier or lot; "
                                    "or check the shared drive for the document")],
            "hidden": NO_HIDDEN, "conflicts": [], "subjects": [], "did_you_mean": []}


def _profit_answer(question: str) -> dict[str, Any]:
    return {
        "outcome": "partial",
        "direct_answer": "Glow Botanicals made CAD 327.60 on CAD 1,840.00 over the last 12 "
                         "months (17.8%), on 2 of its 3 invoiced orders. SO 77120 earned "
                         "only 1.4% because the soap bar's cost rose 36.5% while its price "
                         "stayed at 2.20 CAD/PCS.",
        "facts": [m.Fact(text="SO 77120: CAD 264.00 invoiced against CAD 260.40 booked item "
                              "cost, a margin of CAD 3.60.", sources=[INV, ILE],
                         check="expression_matches_inputs")],
        "not_found": [m.NotFound(what="A booked item cost for SO 77131",
                                 where_it_would_live="BC item ledger entries for its "
                                 "shipment (Finance)")],
        "hidden": NO_HIDDEN, "conflicts": [], "subjects": [GLOW], "did_you_mean": [],
        "profitability": _profit(GLOW, focus=BREAKDOWN_77120)}


def _changed_answer(question: str) -> dict[str, Any]:
    return {
        "outcome": "answered",
        "direct_answer": "Since your last visit: Maple Leaf Soapworks moved PO 90412 to "
                         "4 November, and we asked them to confirm that date; Purchasing "
                         "flagged the delay against SO 77120.",
        "facts": [m.Fact(text="On 21 Oct Maple Leaf Soapworks wrote that the bars will now "
                              "ship on 4 November.", sources=[MAIL],
                         check="quote_matches_text"),
                  m.Fact(text="On 27 Oct we asked them to confirm the 4 November date.",
                         sources=[MAIL2], check="quote_matches_text"),
                  m.Fact(text="On 22 Oct Purchasing flagged the delay for the Glow "
                              "Botanicals order.", sources=[TEAMS],
                         check="quote_matches_text")],
        "not_found": [m.NotFound(what="A reply confirming 4 November",
                                 where_it_would_live="An email from Maple Leaf Soapworks "
                                 "to Purchasing")],
        "hidden": NO_HIDDEN, "conflicts": [], "subjects": [PO_REF], "did_you_mean": []}


def _pick(question: str) -> tuple[str, Any]:
    q = question.lower()
    if re.search(r"profit|margin", q):
        return "how_much", _profit_answer
    if re.search(r"changed|since (my|our|the) last|what'?s new", q):
        return "timeline", _changed_answer
    if re.search(r"land|cost|freight|duty", q):
        return "how_much", _landed_answer
    if re.search(r"customer|client", q) and not re.search(r"\d{4,}", q):
        return "who", _ambiguous_answer
    if re.search(r"late|delay|where|status|when|soap|904|maple|canad", q):
        return "why", _late_answer
    return "other", _unknown_answer


# demo customer orders the late-order check could not judge (made up, no lines captured)
_UNJUDGED = [("SalesOrder:demo:51007", "Sales order 51007"),
             ("SalesOrder:demo:51012", "Sales order 51012"),
             ("SalesOrder:demo:51019", "Sales order 51019")]


class MockBackend(TemplatesMixin, BriefEmailMixin, ActionsMixin, WriteIntentsMixin, AutopilotMixin, AutopilotAreaMixin,
                  AutopilotStudioMixin, InstructMixin, DocFillMixin, DocStyleMixin,
                  PreparedWritesMixin, AssistantToolsMixin, EntryCreateMixin, MockWatchMixin,
                  AskDraftsMixin, QuoteMixin, ModelFilesMixin):
    data_label = LABEL

    # the demo's autopilot studio (``mock_studio.install``, ``serve --mock`` only)
    studio_demo: Any = None

    def _ap_visible(self, reader: Reader, everyone: bool = False,
                    states: tuple[str, ...] = ("open",), also: tuple[str, ...] = (),
                    pools: tuple[str, ...] = ()) -> Any:
        if self.studio_demo is not None:
            return self.studio_demo.visible(reader) if "open" in states else []
        return super()._ap_visible(reader, everyone, states, also, pools)

    def _ap_visible_one(self, reader: Reader, item_id: str, everyone: bool = False,
                        states: tuple[str, ...] = ("open",), also: tuple[str, ...] = (),
                        pools: tuple[str, ...] = ()) -> Any:
        if self.studio_demo is not None:
            if "open" not in states:
                return None
            return next((i for i in self.studio_demo.visible(reader) if i["item_id"] == item_id), None)
        return super()._ap_visible_one(reader, item_id, everyone, states, also, pools)

    def _studio_modes(self, passed: bool) -> list[str]:
        if self.studio_demo is None:
            return super()._studio_modes(passed)
        # Auto and Watch act for a person: only that person switches them on (Autopilot page)
        return ["off", "suggest", "draft"]

    def autopilot_workflow_detail(self, reader: Reader, workflow: str
                                  ) -> m.AutopilotWorkflowDetail:
        detail = super().autopilot_workflow_detail(reader, workflow)
        demo = self.studio_demo
        if demo is not None:
            if workflow in demo.modes:
                detail.mode = demo.modes[workflow]
            if detail.caught:
                detail.hours_saved = round(detail.caught * 6 / 60, 1)
                detail.hours_basis = "Demo figure: 6 minutes per item it got right."
        return detail

    def autopilot_set_mode(self, reader: Reader, workflow: str,
                           body: m.AutopilotModeRequest) -> m.AutopilotWorkflowDetail:
        demo = self.studio_demo
        if demo is None or body.mode not in ("suggest", "watch"):
            if demo is not None:
                demo.modes.pop(workflow, None)
            return super().autopilot_set_mode(reader, workflow, body)
        detail = self.autopilot_workflow_detail(reader, workflow)
        if body.mode not in detail.modes:
            raise UserFacing("action_refused", "Watch is only for a workflow that passed its "
                             "gate.", 409)
        demo.modes[workflow] = body.mode
        detail.mode = body.mode
        return detail

    def autopilot_catalog(self, reader: Reader) -> m.AutopilotCatalog:
        out = super().autopilot_catalog(reader)
        out.builder = self.studio_demo is not None
        return out

    def autopilot_draft(self, reader: Reader, body: m.AutopilotWorkflowDraft
                        ) -> m.AutopilotDraftKept:
        demo = self.studio_demo
        if demo is None:
            return super().autopilot_draft(reader, body)
        key = f"draft_{len(demo.drafts) + 1}"
        demo.drafts[key] = body.model_dump()
        return m.AutopilotDraftKept(workflow=key)

    def autopilot_replay(self, reader: Reader, workflow: str,
                         body: m.AutopilotReplayRequest) -> m.AutopilotReplay:
        if self.studio_demo is None:
            return super().autopilot_replay(reader, workflow, body)
        return self.studio_demo.replay(workflow, body.days)

    def __init__(self, *, step_delay: float = 0.0) -> None:
        self.step_delay = step_delay
        self._answers: dict[str, str] = {}      # answer_id -> reader key
        self._recent: dict[str, list[m.RecentQuestion]] = {}
        self._feedback: list[dict[str, Any]] = []
        self._kept: dict[str, dict[str, Any]] = {}   # answer_id -> what feedback attaches
        self._upcoming_cache: tuple[str, m.UpcomingMeetings] | None = None
        self._lock = threading.Lock()

    def warm_startup(self) -> None:
        """Pre-warm demo calendar and lazy Home helpers so the first cold request is instant."""
        self._upcoming_cached()
        try:
            self._briefing(False)
        except Exception:  # noqa: BLE001 - optional cold-start warmup
            pass

    def warm_cold_paths(self) -> None:
        """Background startup pass warming mock read paths and Pydantic v2 serializers."""
        try:
            from .auth import fixture_identity
            w = Reader(fixture_identity("plx", ["staff:demo"])(), "mock", "", None)
            for fn in (
                lambda: self.home(w),
                lambda: self.home_needs(w),
                lambda: self.sidebar(w),
                lambda: self.briefing(w, since_visit=True),
                lambda: self.suggestions(w),
                lambda: self.autopilot_area(w),
                lambda: self.templates_list(w),
                lambda: self.records_list(w, view="purchase_orders", limit=25),
            ):
                try:
                    res = fn()
                    if hasattr(res, "model_dump_json"):
                        res.model_dump_json(by_alias=True)
                except Exception:  # noqa: BLE001 - best-effort warmup
                    pass
        except Exception:  # noqa: BLE001 - best-effort warmup
            pass

    def me(self, reader: Reader) -> m.Me:
        s = reader.session
        return m.Me(display_name=reader.display_name, email=reader.email,
                    principal=",".join(sorted(s.principals)), auth=reader.mode,
                    proof=s.proof, tenant=s.tenant, dev_mode=reader.mode != "entra",
                    sign_in=sign_in_kind(reader.mode, s.proof),
                    data_label=self.data_label, expires_at=s.expires_at)

    def _pause(self) -> None:
        if self.step_delay:
            time.sleep(self.step_delay)

    def ask(self, reader: Reader, request: m.AskRequest, *, cache: Any = None,
            quiet: bool = False, run_settings: Any = None,
            tile: "bool | str" = False) -> Iterator[tuple[str, Any]]:
        started = time.perf_counter()

        def ms() -> int:
            return int((time.perf_counter() - started) * 1000)

        conversation = request.conversation_id or secrets.token_hex(8)
        intent, build = _pick(request.question)
        yield "status", m.StatusEvent(step="understanding", message="Reading your question",
                                      elapsed_ms=ms())
        self._pause()
        # an e2e run names a word that makes the fixture's run fail here (a run whose only
        # turn failed); never set for the demo
        fail_word = (os.environ.get("PLX_MOCK_ASK_FAIL_WORD") or "").strip().lower()
        if fail_word and fail_word in request.question.lower():
            raise RuntimeError("fixture: the Ask run failed")
        # asked for a file: the fixture keeps one while it works, as the Ask does
        made: list[m.AskDocument] = []
        if re.search(r"workbook|spreadsheet|excel|xlsx", request.question.lower()):
            # a real workbook kept for the reader, so the viewer and the editor open it
            from operating import plain_files
            data = plain_files._xlsx(
                "## Top customers last month\n| Customer | Revenue (CAD) |\n|---|---|\n"
                "| Glow Botanicals | 12000 |\n| Maple Leaf Soapworks | 9800 |\n"
                "| Northwind Spa | 7400 |")
            kept = self._uploads().prepare(reader.key, name="customers.xlsx", kind="xlsx",
                                           data=data, target=None)
            made = [m.AskDocument(name="customers.xlsx", kind="xlsx", size=len(data),
                                  download_url=f"/api/instruct/files/{kept['file_id']}")]
            yield "status", m.StatusEvent(step="answering", message="Building customers.xlsx",
                                          elapsed_ms=ms())
            yield "documents", m.DocumentsEvent(documents=made)
            self._pause()
        # a document, a deck or a Markdown note asked for: a real file of that kind, so the
        # document editor opens and saves it (e2e/doc-editor-mouse.spec.ts)
        q = request.question.lower()
        kind = ("docx" if re.search(r"word document|docx|memo", q) else
                "pptx" if re.search(r"\bdeck\b|slides|pptx|presentation", q) else
                "md" if re.search(r"markdown|\.md\b", q) else None)
        if kind:
            from operating import plain_files
            text = ("# Late soap order\n\nThe lavender soap bars from Maple Leaf Soapworks are two days late.\n\n"
                    "Chase the supplier for a new ship date.\n\n| PO | Supplier | Due |\n|---|---|---|\n"
                    "| PO-1042 | Maple Leaf Soapworks | Dec 16 |\n")
            data = (plain_files._docx(text) if kind == "docx" else plain_files._pptx(text) if kind == "pptx"
                    else ("# Late soap order\n\nThe lavender soap bars from **Maple Leaf Soapworks** are two days late.\n\n"
                          "- Chase the supplier for a new ship date\n- Tell the customer\n").encode())
            name = {"docx": "Late soap order.docx", "pptx": "Late soap order.pptx", "md": "Late soap order.md"}[kind]
            kept = self._uploads().prepare(reader.key, name=name, kind=kind, data=data, target=None)
            made = [m.AskDocument(name=name, kind=kind, size=len(data),
                                  download_url=f"/api/instruct/files/{kept['file_id']}")]
            yield "status", m.StatusEvent(step="answering", message=f"Building {name}", elapsed_ms=ms())
            yield "documents", m.DocumentsEvent(documents=made)
            self._pause()
        entities = []
        if build is _late_answer or build is _landed_answer:
            entities.append(m.UnderstoodEntity(text="the soap order", resolved=PO_REF))
        yield "understanding", m.UnderstandingEvent(
            intent=intent, entities=entities, time_frame=None,
            rewrites=["purchase order lavender soap bars Maple Leaf Soapworks late",
                      "PO expected receipt date delay supplier email"])
        # The fixture's plain-words steps, as the fixture's records
        # would give them: the record found, the sources read, the check.
        if entities:
            steps = [("searching", f"Finding {PO_REF.label}"),
                     ("reading", "Reading Business Central receipts"),
                     ("reading", "Checking supplier confirmations in mail")]
        else:
            steps = [("searching", "Looking up records")]
        for step, message in steps:
            yield "status", m.StatusEvent(step=step, message=message, elapsed_ms=ms())
            self._pause()
        parts = build(request.question)
        cited = {s.handle: s for f in parts["facts"] for s in f.sources}
        if cited:
            yield "sources", m.SourcesEvent(sources=list(cited.values()))
        yield "status", m.StatusEvent(step="checking", message="Checking the answer against the records",
                                      elapsed_ms=ms())
        self._pause()
        first = next((s for s, _gap in _sentences(parts["direct_answer"]) if s.strip()), "")
        if parts["facts"] and first:
            # the gate accepted the answer: its first line before the rest is written
            yield "verdict", m.VerdictEvent(text=first.strip()[:400])
            self._pause()
        for word in re.findall(r"\S+\s*", parts["direct_answer"]):
            yield "token", m.TokenEvent(text=word)
        answer_id = secrets.token_hex(12)
        answer = m.AnswerPayload(answer_id=answer_id, question=request.question,
                                 freshness=FRESH, conversation_id=conversation,
                                 latency_ms=ms(), **parts)
        if made:
            answer.documents = made
        answer.follow_ups = presentation.follow_ups(request.question, answer)
        if getattr(reader.session, "canary", False):
            # the Ask canary's service session is nobody's own: nothing kept for the
            # reader its claims name (as ``WorkspaceBackend.ask``)
            yield "answer", answer
            return
        with self._lock:
            self._answers[answer_id] = reader.key
            recent = self._recent.setdefault(reader.key, [])
            recent.insert(0, m.RecentQuestion(question=request.question, asked_at=_iso(),
                                              answer_id=answer_id,
                                              conversation_id=conversation))
            del recent[10:]
        from .backend import _answer_kept
        from .feedback import served_markings
        markings = served_markings(self, reader)
        with self._lock:
            self._kept[answer_id] = {"question": request.question, **_answer_kept(answer),
                                     "markings": markings}
            while len(self._kept) > 200:
                self._kept.pop(next(iter(self._kept)))
        yield "answer", answer

    def records_views(self, reader: Reader) -> list[m.RecordView]:
        from operating import record_lists
        return [m.RecordView(view=v.view, title=v.title) for v in record_lists.specs().values()]

    def records_list(self, reader: Reader, view: str, filters: Optional[Mapping[str, str]] = None,
                     q: str = "", sort: str = "", direction: str = "", offset: int = 0,
                     limit: int = 25, facets: bool = True) -> m.RecordList:
        """Fixture rows shaped by the view's own list spec (the demo has no business tables)."""
        from operating import record_lists
        spec = record_lists.specs().get(view)
        if spec is None:
            raise UserFacing("not_found", "No such list.", 404)
        filters = {k: v for k, v in (filters or {}).items() if v}
        sort, direction = sort or spec.sort, direction or spec.direction
        if spec.column(sort) is None or any(spec.filter(k) is None for k in filters):
            raise UserFacing("not_found", "No such list.", 404)
        states = ("Open", "Closed", "On hold")

        def value(c: Any, i: int) -> Any:
            if c.kind == "money":
                return Decimal(1000 + 7919 * i) / 4
            if c.kind == "date":
                return date(2026, 1, 1) + timedelta(days=(i * 5) % 320)
            if c.kind == "number":
                return Decimal(i * 3 + 1)
            if c.kind == "boolean":
                return i % 3 == 0
            if i % 11 == 0 and c.name != spec.columns[0].name:
                return None
            return states[i % 3] if spec.filter(c.name) else f"{c.label} {1000 + i}"

        rows = [{c.name: value(c, i) for c in spec.columns} for i in range(57)]
        for k, v in filters.items():
            if spec.filter(k).kind == "scope":
                continue   # the demo holds real records only
            rows = [r for r in rows if str(r[k]) == v or (isinstance(r[k], bool) and (v == "yes") == r[k])]
        if q:
            rows = [r for r in rows if q.lower() in " ".join(str(r[c]) for c in spec.search).lower()]
        rows.sort(key=lambda r: (r[sort] is None, r[sort] if r[sort] is not None else 0), reverse=direction == "desc")
        page = rows[offset:offset + limit]

        def cell(c: Any, r: Mapping[str, Any], i: int) -> m.BizCell:
            v = r[c.name]
            if c.kind == "money":
                return m.BizCell(money=m.Money(amount=format(v, "f"), currency="CAD" if i % 2 else "USD"))
            if c.kind == "date":
                return m.BizCell(day=v.isoformat())
            if c.kind == "number":
                return m.BizCell(number=format(v, "f"))
            if c.kind == "boolean":
                return m.BizCell(text=None if v is None else "Yes" if v else "No")
            return m.BizCell(text=v, href=f"/object/Batch/{view}-{offset + i}" if c is spec.columns[0] else None)

        options = lambda f: ([m.RecordFilterOption(value="", label="All")] + (
            [m.RecordFilterOption(value=x, label=x, count=19) for x in states] if f.kind == "choice" else
            [m.RecordFilterOption(value=v, label=lab) for v, lab in record_lists.SCOPE_OPTIONS if v]
            if f.kind == "scope" else
            [m.RecordFilterOption(value="yes", label="Yes"), m.RecordFilterOption(value="no", label="No")]))
        return m.RecordList(
            view=view, title=spec.title, total=len(rows), offset=offset,
            more=offset + len(page) < len(rows), next_offset=offset + len(page),
            table=m.BizTable(key=view, title=spec.title, columns=[c.label for c in spec.columns],
                             rows=[[cell(c, r, i) for c in spec.columns] for i, r in enumerate(page)],
                             total=len(rows)),
            column_keys=[c.name for c in spec.columns], sort=sort, direction=direction,
            searchable=bool(spec.search),
            filters=[m.RecordFilter(key=f.name, label=f.label, options=options(f)) for f in spec.filters] if facets else [])

    def biz_page(self, reader: Reader, kind: str, handle: str = "", chain: str = "",
                 record: str = "") -> m.BizPage:
        raise UserFacing("pages_off", "These record pages aren't switched on on this "
                                "server yet.", 404)

    def suggest(self, reader: Reader, q: str, limit: int, *, person: bool = False
                ) -> m.SuggestResponse:
        started = time.perf_counter()
        # as the live lookup does: each trailing phrase of what was typed, longest first
        words = q.strip().lower().split()
        got: list = []
        for start in range(len(words)):
            got = self._suggest_phrase(" ".join(words[start:]))
            if got:
                break
        return m.SuggestResponse(query=q, source="fixture",
                                 took_ms=int((time.perf_counter() - started) * 1000),
                                 suggestions=[m.Suggestion(
                                     object_id=o["object_id"], type=o["type"],
                                     label=o["label"], sublabel=o["sublabel"], match=match,
                                     score=score, open_url=obj_url(o["type"], o["object_id"]))
                                     for score, o, match in got[:limit]])

    @staticmethod
    def _suggest_phrase(needle: str) -> list:
        from difflib import SequenceMatcher

        scored = []
        for obj in OBJECTS:
            names = [obj["label"].lower(), *obj["aliases"]]
            if any(n == needle for n in names):
                match, score = "exact", 1.0
            elif any(n.startswith(needle) or f" {needle}" in n for n in names):
                match, score = "prefix", 0.9
            else:
                best = max(SequenceMatcher(None, needle, n[:len(needle) + 2]).ratio()
                           for n in names)
                if best < 0.6:
                    continue
                match, score = "fuzzy", round(best * 0.8, 3)
            scored.append((score, obj, match))
        scored.sort(key=lambda item: (-item[0], item[1]["label"]))
        return scored

    def forget_reader(self, reader: Reader) -> None:
        return None

    def data_health(self, reader: Reader, check: Optional[str] = None) -> m.DataHealth:
        """The demo's data-health findings through the real page builder: one duplicate
        pair the demo reader sees and two findings on records it may not open."""
        from . import data_health

        class Demo:
            def data_health_counts(self, kinds: Any) -> dict[str, Any]:
                return {"status": "read", "counts": {"duplicate_party_candidate": 1}}

            def data_health_gaps(self, kinds: Any, *, limit: int = 0) -> dict[str, Any]:
                gaps = [{"id": "dh-1", "kind": "duplicate_party_candidate",
                         "object_id": "Customer:demo:maple-leaf", "object_type": "Customer",
                         "summary": "Maple Leaf Soapworks and MAPLE LEAF SOAPWORKS INC look "
                                    "like one customer entered twice."}]
                return {"status": "read", "as_of": "2026-10-29",
                        "gaps": [g for g in gaps if g["kind"] in kinds],
                        "hidden": {"key_field_missing": 2} if "key_field_missing" in kinds
                        else {}}
        return data_health.summary(Demo()) if check is None else data_health.page(Demo(), check)

    def late_list(self, reader: Reader, *, offset: int = 0, limit: int = 25,
                  stale: bool = False) -> m.LateList:
        late = [] if stale else self._late()
        page = late[offset:offset + limit]
        return m.LateList(total=len(late), offset=offset, items=page,
                          more=offset + len(page) < len(late),
                          next_offset=offset + len(page), as_of=_iso(0.5))

    @staticmethod
    def _late() -> list[m.LatePo]:
        return [
            m.LatePo(object_id="PurchaseOrder:demo:90412", label="PO 90412",
                     supplier="Maple Leaf Soapworks", due_date="2026-10-17", days_late=12,
                     open_lines=1, amount=m.Money(amount="18400.00", currency="CAD"), reason="12,000 lavender bars not received; supplier "
                     "says ships 4 Nov", open_url=obj_url("PurchaseOrder",
                                                          "PurchaseOrder:demo:90412"),
                     sources=[PO_ROW, MAIL]),
            m.LatePo(object_id="PurchaseOrder:demo:90388", label="PO 90388",
                     supplier="Northwind Packaging Ltd", due_date="2026-10-24", days_late=5,
                     open_lines=2, amount=m.Money(amount="2310.50", currency="USD"), reason="Shipper cartons not received; no reply since "
                     "23 Oct", confirmation="none_found",
                     open_url=obj_url("PurchaseOrder", "PurchaseOrder:demo:90388"),
                     sources=[src("BC", "bc://demo/purchaseOrders/90388",
                                  "BC purchase order 90388", fields={
                                      "Expected Receipt Date": "2026-10-24"})])]

    def home_needs(self, reader: Reader, feedback_store: Any = None) -> m.HomeNeeds:
        """The demo's unified Needs-you list through the real merge."""
        from . import home_needs
        return home_needs.build(self, reader, feedback_store)

    def home(self, reader: Reader) -> m.Home:
        late = self._late()
        risk = [m.AtRisk(object_id="SalesOrder:demo:77120", label="SO 77120", kind="order",
                         reason="Needs PO 90412's bars, which now arrive 4 Nov; ships 6 Nov",
                         open_url=obj_url("SalesOrder", "SalesOrder:demo:77120"),
                         sources=[MAIL2]),
                m.AtRisk(object_id="PurchaseOrder:demo:90455", label="PO 90455",
                         kind="purchase_order", reason="Not confirmed by the supplier; due "
                         "3 Nov", open_url=obj_url("PurchaseOrder", "PurchaseOrder:demo:90455"))]
        with self._lock:
            recent = list(self._recent.get(reader.key, []))
        return m.Home(greeting_name=reader.display_name.split(" ")[0],
                      examples=["why is the soap order from the canadian supplier late",
                                "landed cost of PO 90412",
                                "what did we last tell Glow Botanicals",
                                "which POs are late this week"],
                      needs_attention=m.NeedsAttention(status="read", late_pos=late,
                                                       at_risk=risk, hidden=HIDDEN_FINANCE,
                                                       as_of=_iso(0.5), late_total=len(late)),
                      recent_questions=recent, freshness=FRESH)

    def sidebar(self, reader: Reader, *, ahead: bool = False) -> m.Sidebar:
        late = self._late()
        counts: dict[str, int] = {}
        for po in late:
            if po.supplier:
                counts[po.supplier] = counts.get(po.supplier, 0) + 1
        ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        with self._lock:
            recent = list(self._recent.get(reader.key, []))
        return m.Sidebar(late_total=len(late), supplier_total=len(ranked),
                         late_suppliers=[m.SupplierLate(supplier=k, late=v) for k, v in ranked],
                         recent_questions=recent, freshness=FRESH)

    def _briefing(self, since_visit: bool, reader: str | None = None
                  ) -> tuple[dict, dict[str, str]]:
        """A demo briefing built by the real rules (``operating.briefing.build``) over demo
        events: top items, groups with counts, a suspect total, a PO due today, an
        acknowledged one, a partial check and a hidden count."""
        from operating import briefing as bf

        def gap(n: int, kind: str, oid: str, summary: str, **extra: Any) -> dict:
            return {"id": f"pe-demo{n:011d}", "kind": kind, "object_id": oid,
                    "object_type": oid.split(":", 1)[0], "summary": summary,
                    "state": extra.pop("state", "open"),
                    "first_seen": extra.pop("first_seen", _iso(30)),
                    "citations": extra.pop("citations", ["bc://demo/purchaseOrders/90412"]),
                    "follow_up": {"why": extra.pop("why", None)}, **extra}

        labels = {"PurchaseOrder:demo:90412": "PO 90412", "PurchaseOrder:demo:90388": "PO 90388",
                  "PurchaseOrder:demo:90455": "PO 90455", "PurchaseOrder:demo:90501": "PO 90501"}
        gaps = [
            gap(1, "po_impact", "PurchaseOrder:demo:90412", "affects 1 sales order, worst 2 "
                "days at risk", why="An item of this purchase order is consumed by an "
                "assembly order made for SO 77120.", first_seen=_iso(0.5),
                event={"orders_affected": 1, "days": 12, "amount": {
                    "value": "18400.00", "currency": "CAD", "basis": "total_cost"}}),
            gap(2, "unconfirmed_po", "PurchaseOrder:demo:90388", "An open purchase order "
                "needed by 2026-10-24 has no supplier confirmation", days_late=5,
                event={"amount": {"value": "2400.00", "currency": "CAD",
                                  "basis": "total_cost"}}),
            gap(3, "unconfirmed_po", "PurchaseOrder:demo:90501", "An open purchase order "
                "needed by 2026-07-14 has no supplier confirmation", days_late=109,
                event={"amount": {"value": "4410000.21", "currency": "CAD",
                                  "basis": "total_cost", "suspect": "the total is over "
                                  "1,000 times this vendor's usual order in CAD"}}),
            gap(4, "unconfirmed_po", "PurchaseOrder:demo:90455", "An open purchase order "
                "needed by 2026-10-31 has no supplier confirmation"),       # due today
            gap(5, "vendor_no_reply", "PurchaseOrder:demo:90388", "A request to the vendor "
                "has had no reply for 8 days", event={"days": 8}),
        ]
        gaps += [gap(10 + n, "lot_near_expiry", f"Lot:demo:{n}", f"Expires in {n + 3} days",
                     event={"days": n + 3}, first_seen=_iso(0.5 if n < 3 else 30))
                 for n in range(9)]
        gaps += [gap(30 + n, "unconfirmed_po", f"PurchaseOrder:demo:91{n:03d}",
                     "An open purchase order past its need date has no supplier "
                     "confirmation", days_late=2 + n,
                     state="acknowledged" if n == 0 else "open") for n in range(6)]
        # as the proactive engine reads its inbox: an item marked by feedback is suppressed
        from operating import feedback_signals
        hide = feedback_signals.suppressor(None)   # PLX_FEEDBACK_DIR only, never a state
        gaps = [g for g in gaps if hide(g["id"], reader) is None]
        history = {d: {"runs": 3, "first_found": "2026-10-30T06:00:00Z"} for d in (
            "late_or_unconfirmed_po", "orders_at_risk", "lot_attention", "vendor_no_reply")}
        detectors = {d: "complete" for d in bf.CHECK_WORDS}
        detectors["vendor_terms_unapplied"] = "truncated"
        inbox = {"status": "read", "gaps": gaps, "complete": False, "as_of": _iso(0.5)[:10],
                 "run_at": _iso(0.5), "detectors": detectors, "history": history,
                 "detector_reasons": {"vendor_terms_unapplied": ["time_budget"]},
                 # three demo orders the late-order check could not judge (no lines)
                 "rules": [{"rule": "late_customer_order", "not_evaluated": len(_UNJUDGED),
                            "not_evaluated_by_reason": {"no_order_lines": len(_UNJUDGED)}}]}
        found = bf.build(inbox, routing=bf.Routing(basis="fixture", everything=True),
                         hidden={"lot_on_hold": 3, "vendor_no_reply": 1},
                         last_visit=_iso(24), since_visit=since_visit)
        for item in found["items"]:
            labels.setdefault(item["object_id"], item["object_id"].split(":")[-1])
        return found, labels

    def alert_routing(self, reader: Reader) -> Any:
        """The demo is a fixture: every alert type is routed (``home_needs.reader_routing``)."""
        from operating import briefing as bf
        return bf.Routing(basis="fixture", everything=True)

    def briefing(self, reader: Reader, *, since_visit: bool = False) -> m.Briefing:
        from operating import briefing as bf
        from .backend import briefing_item, briefing_model

        found, labels = self._briefing(since_visit, reader.key)
        top = [briefing_item(i, labels, None) for i in found["items"][:bf.TOP_ITEMS]]
        return briefing_model(found, top, digest=bf.digest_text(
            found, first_name=reader.display_name.split(" ")[0], labels=labels))

    def briefing_unjudged(self, reader: Reader, check: str, reason: Optional[str], *,
                          offset: int = 0, limit: int = 50) -> m.BriefingUnjudged:
        """The demo's unjudged orders (``_UNJUDGED``), only for the check and reason its
        data note names."""
        from operating import proactive_engine as pe
        if check not in pe.DETECTORS:
            raise UserFacing("check_unknown", "There is no such check.", 404)
        rows = _UNJUDGED if check == "late_customer_order" \
            and reason in (None, "no_order_lines") else []
        page = rows[offset:offset + limit]
        return m.BriefingUnjudged(check=check, reason=reason, total=len(rows), offset=offset,
                                  next_offset=offset + len(page), complete=True,
                                  records=[m.UnjudgedRecord(id=i, type=i.split(":", 1)[0], label=lb)
                                           for i, lb in page],
                                  more=offset + len(page) < len(rows))

    def briefing_items(self, reader: Reader, event_type: str, *, offset: int = 0,
                       limit: int = 25, since_visit: bool = False) -> m.BriefingItems:
        from operating import briefing as bf
        from .backend import briefing_item

        found, labels = self._briefing(since_visit, reader.key)
        members = [i for i in found["items"] if i["event_type"] == event_type
                   and i["rank"] > bf.TOP_ITEMS]
        page = members[offset:offset + limit]
        return m.BriefingItems(event_type=event_type, total=len(members), offset=offset,
                               items=[briefing_item(i, labels, None) for i in page],
                               more=offset + len(page) < len(members))

    def briefing_seen(self, reader: Reader) -> m.BriefingSeen:
        return m.BriefingSeen(ok=True, at=_iso(0))

    def watcher_item_state(self, reader: Reader, item_id: str,
                           request: m.WatcherItemStateRequest) -> m.WatcherItemState:
        """The demo briefing lists no watcher item: every id is not found."""
        from .errors import UserFacing
        raise UserFacing("item_not_found", "That item isn't in your briefing.", 404)

    def labour(self, reader: Reader, weeks: Optional[int] = None) -> m.LabourPage:
        """The demo world holds no time sheets and grants no labour reader."""
        return m.LabourPage(state="not_granted", note="Labour figures need the hr or "
                            "ops-management grant.", weeks=[], trend=[], alerts=[])

    def _team_demo(self) -> tuple[Any, dict[str, Any]]:
        """A synthetic team (made-up names and counts) for the Team view in the demo."""
        import random
        from datetime import date as _date
        until = _date(2026, 1, 5)
        rng = random.Random(7)
        names = [("Avery Lindqvist", "Purchasing", ["purchasing"]),
                 ("Bea Okafor", "Customer service", ["customer_service", "receivables"]),
                 ("Cal Mendes", "Customer service", ["customer_service"]),
                 ("Dana Whitfield", "Quality", ["quality"]),
                 ("Eli Navarro", "Production planning", ["production_planning"]),
                 ("Fern Castillo", "Receivables", ["receivables"]),
                 ("Gus Hartley", "Purchasing", ["purchasing", "payables"]),
                 ("Hana Sato", "R&D", ["rnd"]), ("Ivo Brandt", "Finance", ["finance"]),
                 ("Jo Pemberton", None, [])]
        people = {}
        for i, (name, _team, roles) in enumerate(names):
            scale = rng.uniform(0.3, 1.6)
            days = {}
            for k in range(35):
                d = until - timedelta(days=k)
                if d.weekday() >= 5:
                    continue
                days[d.isoformat()] = {c: int(rng.gauss(mu, mu / 2) * scale) for c, mu in (
                    ("mail_sent", 9), ("mail_received", 30), ("teams", 14), ("meetings", 2),
                    ("mc_approvals", 0.6 if "purchasing" in roles else 0),
                    ("mc_questions", 0.4), ("planner", 0.8), ("sharepoint", 3))
                    if int(rng.gauss(mu, mu / 2) * scale) > 0}
            hours = [0] * 24
            for h in range(7, 18):
                hours[h] = max(int(rng.gauss(20, 8) * scale * (1.6 if h in (9, 10, 14) else 1)), 0)
            people[f"demo-{i}"] = {"name": name, "roles": roles, "days": days, "hours": hours,
                                   "reply": {"7": rng.randint(12, 240), "28": rng.randint(20, 200)},
                                   "reply_n": {"7": rng.randint(4, 30), "28": rng.randint(20, 90)},
                                   "with": {f"demo-{j}": rng.randint(5, 80)
                                            for j in rng.sample(range(len(names)), 5) if j != i}}
        return until, people

    def team_view(self, reader: Reader) -> m.TeamView:
        from .team_view import NOTE, person_row
        until, people = self._team_demo()
        rows = [m.TeamPerson(**person_row(o, r, until=until, team=None, is_self=o == "demo-0",
                                          open_={"awaiting_reply": i % 4, "tasks": i % 3,
                                                 "alerts": (i * 5) % 7}))
                for i, (o, r) in enumerate(people.items())]
        return m.TeamView(scope="everyone", state="ready", as_of="2026-01-05T08:30:00+00:00",
                          window_to=until.isoformat(), people=rows, note=NOTE,
                          coverage=[m.SystemCoverage(system="sharepoint", share=0.46,
                                                     actions=8000),
                                    m.SystemCoverage(system="planner", share=1.0, actions=140),
                                    m.SystemCoverage(system="bc", share=0.0, actions=5800)])

    _DEMO_TEAMS = {"purchasing": "PUR", "customer_service": "CS", "quality": "QA",
                   "production_planning": "PP", "receivables": "AR", "rnd": "RND",
                   "finance": "FIN"}

    def _demo_team_of(self, row: dict[str, Any]) -> Optional[str]:
        return next((self._DEMO_TEAMS[r] for r in row.get("roles") or [] if r in self._DEMO_TEAMS), None)

    def workload(self, reader: Reader) -> m.Workload:
        """Counts per team of the demo team, and per person the reader's own row and the
        purchasing team (a made-up grant), as the real one gives a granted manager."""
        _until, people = self._team_demo()
        counts = {o: (i % 4, i % 3, (i * 5) % 7) for i, o in enumerate(people)}
        teams: dict[str, list[str]] = {}
        for o, r in people.items():
            team = self._demo_team_of(r)
            if team:
                teams.setdefault(team, []).append(o)
        rows = [m.WorkloadTeam(team=t, tasks=sum(counts[o][1] for o in ms),
                               alerts=sum(counts[o][2] for o in ms),
                               awaiting_reply=sum(counts[o][0] for o in ms) if len(ms) >= 3 else None)
                for t, ms in sorted(teams.items())]
        granted = ["PUR"]
        mine = [m.WorkloadPerson(person=o, name=r["name"], team=self._demo_team_of(r) or "",
                                 self=o == "demo-0", awaiting_reply=counts[o][0],
                                 tasks=counts[o][1], alerts=counts[o][2])
                for o, r in people.items() if o == "demo-0" or self._demo_team_of(r) in granted]
        return m.Workload(teams=rows, people=mine, granted_teams=granted,
                          read_at="2026-01-05T08:30:00+00:00")

    def workload_grant_sheet(self, reader: Reader) -> m.WorkloadGrantSheet:
        """The owner's grant sheet over the demo team; 403 for every other reader, as the
        real one."""
        from . import feedback as fb
        if not fb.owner_open(reader.session):
            raise UserFacing("forbidden", "Only the owner assigns workload grants.", 403)
        _until, people = self._team_demo()
        rows = [m.WorkloadGrantPerson(oid=o, name=r["name"], team=self._demo_team_of(r),
                                      sees=["PUR", "CS"] if o == "demo-0" else [])
                for o, r in sorted(people.items(), key=lambda kv: kv[1]["name"].lower())]
        return m.WorkloadGrantSheet(people=rows, teams=sorted(set(self._DEMO_TEAMS.values())))

    def team_person(self, reader: Reader, key: str) -> m.TeamPersonDetail:
        from .errors import UserFacing
        from .team_view import key_of, person_row
        until, people = self._team_demo()
        oid = next((o for o in people if key_of(o) == key), None)
        if oid is None:
            raise UserFacing("not_found", "No such person.", 404)
        row = people[oid]
        person = person_row(oid, row, until=until, team=None, is_self=oid == "demo-0",
                            open_={"awaiting_reply": 2, "tasks": 1, "alerts": 1})
        days = row["days"]
        return m.TeamPersonDetail(
            person=m.TeamPerson(**person),
            timeline=[m.TeamDay(day=d, counts=days.get(d) or {}) for d in (
                (until - timedelta(days=i)).isoformat() for i in range(27, -1, -1))],
            partners=sorted([m.TeamPartner(key=key_of(o), name=people[o]["name"], n=n)
                             for o, n in row["with"].items()], key=lambda p: -p.n),
            items=[m.TeamItem(id="d1", bucket="awaiting_reply", kind="reply_owed",
                              title="Revised ship date for the March order",
                              counterpart="buyer@example.com", age_days=4, channel="mail",
                              waiting_on=person["name"]),
                   m.TeamItem(id="d2", bucket="awaiting_reply", kind="reply_owed",
                              title="Can you confirm the label artwork?", age_days=2,
                              channel="teams", waiting_on=person["name"]),
                   m.TeamItem(id="d3", bucket="tasks", kind="planner_task_overdue",
                              title="Quarterly supplier review", age_days=9,
                              waiting_on="OPS"),
                   m.TeamItem(id="d4", bucket="alerts", kind="price_below_cost",
                              title="Order line priced below cost", age_days=1,
                              waiting_on="SALES")])

    def _upcoming_cached(self) -> m.UpcomingMeetings:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        cached = self._upcoming_cache
        if cached is not None and cached[0] == day:
            return cached[1]
        from . import mock_meetings
        from .briefs import upcoming_entry
        built = m.UpcomingMeetings(meetings=[upcoming_entry(e) for e in mock_meetings.upcoming()])
        self._upcoming_cache = (day, built)
        return built

    def upcoming_meetings(self, reader: Reader) -> m.UpcomingMeetings:
        """The demo calendar (``mock_meetings``) through the real reader."""
        return self._upcoming_cached()

    def approvals_queue(self, reader: Reader) -> m.ApprovalsQueue:
        return m.ApprovalsQueue(as_of="2026-01-05", total=0, sent=0, writes=0)

    def reply_triage(self, reader: Reader) -> m.ReplyTriage:
        """The demo world holds no mailbox: nothing waits on a reply."""
        return m.ReplyTriage(as_of="2026-01-05", total=0, sent=0, writes=0)

    def answer_bank(self, reader: Reader, question: Optional[str] = None) -> m.DocList:
        """The mock workspace holds no questionnaires: the list, read and empty."""
        return m.DocList(view="answer_bank", title="Answers any customer may get")

    def record_pack(self, reader: Reader, object_type: str, object_id: str) -> m.RecordPack:
        from .errors import UserFacing
        raise UserFacing("not_found", "That record is not one you can open.", 404)

    # meeting follow-ups: the real views over the follow-ups kept under ``state_dir`` (none:
    # not found), read with no record reads and no markings
    state_dir: Any = None
    meeting_people: Any = None   # None: the host's people exclusion

    def meeting_follow_up(self, reader: Reader, meeting_id: str) -> m.MeetingFollowUp:
        from operating import meeting_followup as mf
        from operating import card_actions as ca
        from .briefs import _viewer
        from .errors import UserFacing
        store = mf.FollowUps(self.state_dir, self.meeting_people) if self.state_dir else None
        record = store.get(meeting_id) if store else None
        page = mf.page(record, _viewer(reader, frozenset()), None, ()) if record else None
        if page is None:
            raise UserFacing("not_found", "That meeting is not one you attended.", 404)
        for action in page["actions"]:
            card = action["prepared"].get("card")
            if card:
                action["prepared"]["offers"] = ca.offers(card)
        return m.MeetingFollowUp(follow_up=page)

    def my_action_items(self, reader: Reader, person: Any) -> m.MyActionItems:
        from operating import meeting_followup as mf
        from .briefs import _viewer
        from .errors import UserFacing
        if not self.state_dir:
            from . import mock_meetings
            return m.MyActionItems(person=person, items=mock_meetings.action_items())
        return m.MyActionItems(person=person, items=mf.my_items(
            mf.FollowUps(self.state_dir, self.meeting_people), _viewer(reader, frozenset()), person))


    def finding_card(self, reader: Reader, ref: str) -> Optional[dict[str, Any]]:
        """The demo data-health finding as an assign-only card (nothing else is offered)."""
        if ref != "duplicate_party_candidate:dh-1":
            return None
        words = ("Maple Leaf Soapworks and MAPLE LEAF SOAPWORKS INC look like one customer "
                 "entered twice.")
        return {"id": f"dh:{ref}", "headline": words, "subject": {"label": words},
                "action": {"text": ""}, "draft": {"channel": None, "facts": []},
                "teams_draft": None}

    def alert_playbook_dict(self, reader: Reader, alert_id: str) -> Optional[dict[str, Any]]:
        """A demo alert's playbook by the real builder over the demo briefing; no record
        reads (no party address, no owner), so its email names no recipient."""
        from operating import alert_playbooks as ap

        found, labels = self._briefing(False)
        item = next((i for i in found.get("items") or () if i.get("id") == alert_id), None)
        if item is None:
            return None
        gap = {**item, "event": {**(item.get("facts") or {}), **(item.get("links") or {})}}
        cited = (item.get("citations") or [None])[0]

        def call(tool: str, args: dict) -> dict:
            label = labels.get(args.get("object_id", ""))
            if tool != "plx.object" or not label or not cited:
                return {}
            number = label.rsplit(" ", 1)[-1]
            return {"object": {"display": {"untrusted_text": number,
                                           "origin": {"citation": cited}}}, "values": []}

        # the demo has no drafting model: the playbook says so, never a fixed sentence
        return ap.write_texts(ap.build(gap, str(item.get("event_type") or ""), call=call,
                                       held=(), environ={}, owner_links={}), None, None)

    def suggestions(self, reader: Reader) -> m.Suggestions:
        """Demo suggestions built by the real composer (``operating.proactive_suggestions``)
        over the demo briefing, one demo PO trail (no confirmation, a cleared vendor
        contact) and one late-order supplier draft."""
        from operating import briefing as bf
        from operating import proactive_suggestions as ps
        from .backend import SUGGESTIONS_NOTE, suggestion_model

        found, labels = self._briefing(False)
        po, h = "PurchaseOrder:demo:90388", "bc://demo/purchaseOrders/90388"
        mail = "graph-mail://purchasing/messages/demo-90388"
        trail = {"kind": "purchase_order", "title": "PO 90388", "trails": [{
            "subject": {"object_id": po}, "state": "late", "days_late": 5,
            "verdict": "Late: needed by 2026-10-24, not received.",
            "eta": {"state": "no_confirmation", "text": "No: there is no vendor "
                    "confirmation on record for this PO.", "source": None},
            "steps": [{"kind": "due_date", "at": "2026-10-24", "title": "Needed by 2026-10-24",
                       "source": {"handle": h, "label": "BC purchase order 90388",
                                  "system": "BC", "open_url": None}},
                      {"kind": "follow_up", "at": "2026-10-20T14:02:00Z",
                       "title": "Message about PO 90388", "sender": "orders@supplier.example",
                       "source": {"handle": mail, "label": "Email", "system": "Email",
                                  "open_url": None}}],
            "next_action": {"text": "No vendor confirmation on record: ask the vendor "
                            "(orders@supplier.example) to confirm the delivery date.",
                            "rule": "no_confirmation", "contact": "orders@supplier.example",
                            "contact_source": {"handle": mail, "label": "Email",
                                               "system": "Email", "open_url": None}},
            "hidden_steps": 0, "may_hide_more": False, "not_found": []}]}
        line = "PurchaseOrderLine:demo:90388-1"
        draft = {"facts": [
            {"fact": "supplier", "value": "Demo Aromatics", "citation": h},
            {"fact": "order_number", "value": "PO 90388", "citation": h},
            {"fact": "line_item", "value": "Lavender oil 40/42", "line_id": line,
             "citation": h + "/lines/1"},
            {"fact": "expected_receipt", "value": "2026-10-24", "line_id": line,
             "citation": h + "/lines/1"},
            {"fact": "ordered_quantity", "value": "200", "unit": "kg", "line_id": line,
             "citation": h + "/lines/1"},
            {"fact": "received_quantity", "value": "0", "unit": "kg", "line_id": line,
             "citation": h + "/lines/1"}]}
        built = ps.build(found["items"], labels=labels, trails={po: trail},
                         late_drafts={po: draft})
        return m.Suggestions(status="read", total=built["total"], more=built["more"],
                             by_kind=built["by_kind"], collapsed=built["collapsed"],
                             items=[suggestion_model(c) for c in built["suggestions"]],
                             rank_basis=bf.RANK_BASIS, note=SUGGESTIONS_NOTE,
                             as_of=_iso(0.5), complete=False)

    def record_facts(self, reader: Reader, object_type: str, object_id: str
                     ) -> tuple[list[Any], list[str], m.ObjectRef]:
        """The demo's PO 90412 for a form fill (its BC row and supplier)."""
        from operating import doc_fill as df
        if object_id not in ("PurchaseOrder:demo:90412", "90412"):
            raise KeyError("object_not_found")
        oid = "PurchaseOrder:demo:90412"
        row = {"PurchaseOrder.po_number": "90412", "PurchaseOrder.vendor_name":
               "Maple Leaf Soapworks", "PurchaseOrder.order_date": "2026-09-22",
               "PurchaseOrder.expected_date": "2026-10-17", "PurchaseOrder.currency": "CAD",
               "PurchaseOrder.incoterms": "FCA"}
        facts = [df.Fact(k, v, df.Citation(oid, k.split(".", 1)[1], H_PO))
                 for k, v in row.items()]
        facts.append(df.Fact("Supplier.name", "Maple Leaf Soapworks",
                             df.Citation("Supplier:demo:maple-leaf", "name", H_PO)))
        return facts, [], PO_REF

    def object_page(self, reader: Reader, object_type: str, object_id: str, *,
                    quick: bool = False) -> m.ObjectPage:
        obj = next((o for o in OBJECTS if o["object_id"] == object_id
                    or (o["type"].lower() == object_type.lower()
                        and object_id.lower() in (*o["aliases"], o["label"].lower()))), None)
        if obj is None:
            raise RecordNotFound()
        po = obj["object_id"] == "PurchaseOrder:demo:90412"
        status = (m.ObjectStatus(state="late", text="12 days late: due 17 Oct, supplier "
                                 "now ships 4 Nov", sources=[PO_ROW, MAIL]) if po else
                  AT_RISK_77120 if obj["object_id"] == "SalesOrder:demo:77120" else
                  m.ObjectStatus(state="open", text="Open", sources=[]))
        page = m.ObjectPage(
            object_id=obj["object_id"], type=obj["type"], label=obj["label"],
            summary=obj["sublabel"], status=status,
            facts=[m.Fact(text="Supplier: Maple Leaf Soapworks", sources=[PO_ROW]),
                   m.Fact(text="12,000 × BAR-LAV-100 at CAD 0.84", sources=[PO_LINE])]
            if po else [],
            timeline=[
                m.TimelineEvent(at="2026-09-26T15:00:00Z", system="BC", title="PO released",
                                source=PO_ROW),
                m.TimelineEvent(at="2026-10-21T13:12:00Z", system="Email",
                                title="Supplier delays shipment to 4 Nov",
                                summary="Soap line down for maintenance", source=MAIL),
                m.TimelineEvent(at="2026-10-22T09:40:00Z", system="Teams",
                                title="Purchasing flags impact on SO 77120", source=TEAMS),
                m.TimelineEvent(at="2026-10-27T16:20:00Z", system="Email",
                                title="We asked to confirm 4 Nov", source=MAIL2)] if po else [],
            linked=[m.LinkedItem(kind="email", label="Delay notice from Maple Leaf",
                                 at="2026-10-21T13:12:00Z", source=MAIL),
                    m.LinkedItem(kind="teams", label="#purchasing thread",
                                 at="2026-10-22T09:40:00Z", source=TEAMS),
                    m.LinkedItem(kind="document", label="Quote 2026 (PDF)", source=FILE)]
            if po else [],
            people=[m.Person(name="Dana Ortiz", role="Buyer", organisation="PLX",
                             sources=[PORTAL]),
                    m.Person(name="Jordan Lee", role="Supplier contact",
                             organisation="Maple Leaf Soapworks", sources=[MAIL])] if po
            else [],
            landed_cost=m.LandedCost(status="partial",
                                     total=None,
                                     lines=[m.LandedCostLine(label="Goods", amount=m.Money(
                                         amount="10080.00", currency="CAD"),
                                         sources=[PO_LINE])],
                                     missing=["Freight invoice", "Duty and brokerage"])
            if po else None,
            late_lines=[m.LateLine(line="10000", item="BAR-LAV-100", quantity="12000 EA",
                                   due_date="2026-10-17", days_late=12, sources=[PO_LINE])]
            if po else [],
            related=[m.ObjectRef(object_id="SalesOrder:demo:77120", type="SalesOrder",
                                 label="SO 77120", open_url=obj_url(
                                     "SalesOrder", "SalesOrder:demo:77120")),
                     m.ObjectRef(object_id="Supplier:demo:maple-leaf", type="Supplier",
                                 label="Maple Leaf Soapworks", open_url=obj_url(
                                     "Supplier", "Supplier:demo:maple-leaf"))] if po else [],
            not_found=[m.NotFound(what="Goods receipt", where_it_would_live="A posted BC "
                                  "purchase receipt for PO 90412")] if po else [],
            conflicts=[CONFLICT_DATE] if po else [],
            trail=PO_TRAIL if po else TRAILS.get(obj["object_id"]),
            customer=HARBOR_SUMMARY if obj["object_id"] == "Customer:demo:harbor" else None,
            profitability=_profit(GLOW, focus=BREAKDOWN_77120)
            if obj["object_id"] in ("Customer:demo:glow", "SalesOrder:demo:77120",
                                    "SalesOrder:demo:77131") else None,
            hidden=HIDDEN_FINANCE if po else NO_HIDDEN, freshness=FRESH)
        for key, value in RECORD_EXTRAS.get(obj["object_id"], {}).items():
            setattr(page, key, value)
        party = PARTY_PAGES.get(obj["object_id"])
        if party is not None:
            page.status = party["status"]
            page.facts = party["facts"]
            page.related = party.get("related", page.related)
            page.late_lines = party.get("late_lines", [])
            page.people = party["people"]
            page.timeline = party["timeline"]
            page.linked = party["linked"]
            page.customer = party.get("customer", page.customer)
            page.hidden = NO_HIDDEN
        page.proposals = proposals.for_page(page)   # drafts only: never sent
        return page

    def explore(self, reader: Reader, object_type: str, object_id: str) -> m.Explore:
        """The fixture's neighbours: the page's related records (firm), its linked
        messages and files are not records and are not walked."""
        page = self.object_page(reader, object_type, object_id)
        nodes = [m.ExploreNode(object_id=r.object_id, type=r.type, label=r.label,
                               open_url=r.open_url, tier="firm") for r in page.related]
        groups = []
        for kind in dict.fromkeys(n.type for n in nodes):
            groups.append(m.ExploreGroup(key=f"{kind}|related", label=f"{kind}: related",
                                         nodes=[n for n in nodes if n.type == kind]))
        return m.Explore(object_id=page.object_id, type=page.type, label=page.label,
                         groups=groups, message=None if groups else
                         "No linked records are visible to you for this one.")

    def record_history(self, reader: Reader, object_type: str, object_id: str,
                       cursor: Optional[str] = None) -> m.RecordHistory:
        """The mock keeps no versions: its history is unknown, said so, never empty."""
        if cursor:
            raise ValueError("invalid_cursor")
        page = self.object_page(reader, object_type, object_id)
        return m.RecordHistory(object_id=page.object_id, type=page.type, label=page.label,
                               message="The mock workspace keeps no change history.")

    def record_as_of(self, reader: Reader, object_type: str, object_id: str,
                     at: str) -> m.RecordAsOf:
        """The mock keeps no versions: what it held then is unknown, said so."""
        page = self.object_page(reader, object_type, object_id)
        return m.RecordAsOf(object_id=page.object_id, type=page.type, label=page.label,
                            at=at, message="The mock workspace keeps no earlier versions.")

    def object_impact(self, reader: Reader, object_type: str, object_id: str, mode: str,
                      change: Any = None) -> m.ImpactPanel:
        """The Impact panel: the mock has no links to walk, so nothing is reached and
        that is said as unknown, never as none."""
        page = self.object_page(reader, object_type, object_id)
        return m.ImpactPanel(object_id=page.object_id, mode=mode,
                             change=None if mode == "why" else "delayed 7 days",
                             unknown=["the mock workspace records no links to walk"])

    def object_core(self, reader: Reader, object_type: str, object_id: str) -> m.ObjectPage:
        """The record's card alone: its facts, with everything the walk reads pending."""
        page = self.object_page(reader, object_type, object_id, quick=True)
        return page.model_copy(update={
            "core": True, "complete": False, "status": m.ObjectStatus(state="reading", text=""),
            "timeline": [], "linked": [], "related": [], "links": [], "not_found": [],
            "conflicts": [], "customer": None, "hidden": None})

    def object_section(self, reader: Reader, object_type: str, object_id: str,
                       section: str) -> m.ObjectSection:
        """The full page's part for ``section``, as the real backend splits it."""
        page = self.object_page(reader, object_type, object_id)
        po = page.type == "PurchaseOrder"
        margin = page.type in ("Customer", "SalesOrder")
        from .record_documents import LISTS, TITLES
        docs = section == "documents" and page.type in LISTS
        return m.ObjectSection(
            object_id=page.object_id, section=section,
            applies=(po and section != "documents") or section in ("people", "landed_cost")
            or (section == "margin" and margin) or docs,
            # the mock workspace holds no sheets or mail: each list, read and empty
            documents=m.RecordDocuments(lists=[m.DocList(view=v, title=TITLES[v])
                                               for v in LISTS[page.type]]) if docs else None,
            profitability=page.profitability if section == "margin" else None,
            status=page.status if section == "late" and po else None,
            late_lines=page.late_lines if section == "late" else [],
            people=page.people if section == "people" else None,
            landed_cost=page.landed_cost if section == "landed_cost" else None,
            trail=page.trail if section == "trail" else None,
            not_found=page.not_found if section == "trail" and po else None,
            proposals=page.proposals if section == "trail" and po else None)

    def source(self, reader: Reader, handle: str, text_offset: int,
               advanced: bool = False, by_line: bool = False) -> m.SourceView:
        known = {s.handle: s for s in (PO_ROW, PO_LINE, MAIL, MAIL2, PORTAL, TEAMS, FILE,
                                         INV, ILE)}
        s = known.get(handle)
        if s is None and isinstance(handle, str) and handle.startswith("demo://"):
            # a demo calendar brief's citation (``mock_meetings``): named as its brief
            # names it, no text of its own beyond that name
            from . import mock_meetings
            named = mock_meetings._labelled({"handle": handle})
            return m.SourceView(handle=handle, system=named["system"], label=named["label"],
                                kind="text", title=named["label"], text=named["label"],
                                fields={}, as_of=None, text_offset=text_offset)
        if s is None:
            raise RecordNotFound("source_not_found")
        return m.SourceView(handle=s.handle, system=s.system, label=s.label,
                            kind="record" if s.fields else "text", title=s.label,
                            text=s.quote, fields=s.fields, as_of=s.as_of,
                            text_offset=text_offset)

    def label_revisions(self, reader: Reader, object_id: str) -> m.LabelRevisions:
        """The fixture holds no label files: none on any record."""
        return m.LabelRevisions(object_id=object_id, revisions=0, unapproved_current=0)

    def source_records(self, reader: Reader, handle: str) -> m.SourceRecords:
        """The fixture records whose pages cite ``handle``: the purchase order its own BC
        and Portal rows were read into (``from``), any other page citing it (``linked``).
        A source the fixture does not hold is not found, as ``source`` answers."""
        self.source(reader, handle, 0)   # KeyError: not a source of the fixture
        own = {H_PO: "PurchaseOrder:demo:90412", H_PO_LINE: "PurchaseOrder:demo:90412",
               H_PORTAL: "PurchaseOrder:demo:90412"}
        out: list[m.SourceRecord] = []
        for obj in OBJECTS:
            try:
                page = self.object_page(reader, obj["type"], obj["object_id"])
            except KeyError:
                continue
            if handle not in json.dumps(page.model_dump(mode="json")):
                continue
            ref = m.ObjectRef(object_id=page.object_id, type=page.type, label=page.label,
                              open_url=obj_url(page.type, page.object_id))
            mine = own.get(handle) == page.object_id
            out.append(m.SourceRecord(record=ref, how="from" if mine else "linked",
                                      link=None if mine else "mentions"))
        out.sort(key=lambda r: r.how != "from")
        return m.SourceRecords(handle=handle, records=out)

    def answer_context(self, reader: Reader, answer_id: str) -> dict[str, Any]:
        with self._lock:
            if self._answers.get(answer_id) != reader.key:
                raise RecordNotFound("answer_not_found")
            return dict(self._kept.get(answer_id) or {})

    # the fixture's grants: reader key -> markings held (set by a test or a demo)
    held_markings: dict[str, frozenset[str]] = {}

    def feedback_grant(self, reader: Reader, handles: Sequence[str]
                       ) -> tuple[frozenset[str], dict[str, Any]]:
        """(the markings the fixture reader holds, every handle readable)."""
        return frozenset(self.held_markings.get(reader.key, ())), {h: None for h in handles}

    def served_version(self) -> str:
        return "fixture"

    def events_mark(self) -> Optional[str]:
        """Fixture backend has no Postgres delta store; skip lazy ontology_reader import on /api/events."""
        return None

    def recurring_list(self, reader: Reader) -> list[dict[str, Any]]:
        """Mock recurring instructions (empty in fixture mode)."""
        return []

    def po_closure(self, reader: Reader, handle: Optional[str], object_id: Optional[str]) -> m.PoClosure:
        """Mock PO closure status (not closed in fixture mode)."""
        return m.PoClosure(closed=False)

    def feedback(self, reader: Reader, request: m.FeedbackRequest) -> m.FeedbackResponse:
        with self._lock:
            if self._answers.get(request.answer_id) != reader.key:
                raise RecordNotFound("answer_not_found")
            self._feedback.append({"answer_id": request.answer_id, "rating": request.rating,
                                   "note": request.note})
            number = len(self._feedback)
        return m.FeedbackResponse(ok=True, feedback_id=f"fb-{number}",
                                  stored_in=["feedback_log"])
