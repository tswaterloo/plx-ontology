"""Typed payloads of the Workbench app API (``operator_api``), the interface the web app builds on.

Every response body is one of these models; ``operator_api/openapi.json`` is generated from
them (``python3 -m operator_api openapi --write``) and a test keeps the committed file equal
to the generated one.

Rules the shapes carry:
* a fact is text plus its sources; every figure in it came through the answer gate (the
  backend maps only gate-kept claims to facts), a vector never supplies a value;
* hidden items are a count by owner or team only: no title, snippet, sender or handle;
* money is a decimal string with its currency, never a float;
* errors are ``{"error": {"code", "message"}}`` with a plain-language message.
"""

from __future__ import annotations

from typing import Any, Literal, Mapping, Optional, Union

from operating.value import VALUE_STATUSES

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator

API_VERSION = "1.0.0"

System = Literal["BC", "Portal", "Sage", "FileMaker", "Email", "Teams", "File", "MC", "Calendar",
                 "Planner", "Query", "Workbench"]
AuthMode = Literal["entra", "dev", "mock"]
SignIn = Literal["microsoft", "access_link", "demo"]
Intent = Literal["status", "why", "who", "how_much", "compare", "find_document", "policy",
                 "timeline", "other"]
Outcome = Literal["answered", "partial", "not_found", "abstained", "refused"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _optional(schema: dict) -> None:
    """An added field older clients never send or read: no default in the schema, so the
    generated client types it optional (absent or null), never required."""
    schema.pop("default", None)

def _stale_since() -> Any:
    return Field(None, json_schema_extra=_optional, description=(
        "Set when the server serves the last page it read for this same reader instead of "
        "reading it now: when that page was read (ISO). It is read again in the background."))


def _reading() -> Any:
    return Field(False, json_schema_extra=_optional, description=(
        "True when this screen's first read for this reader is still going on: nothing of "
        "it is shown yet (its lists are empty and its counts zero, never a finding); ask "
        "again shortly for the page."))


def _read_at() -> Any:
    return Field(None, json_schema_extra=_optional, description=(
        "Set when this page is the one read for this same reader a moment ago, served as "
        "kept: when it was read (ISO). Other people's decisions and actions it shows are "
        "as of then."))


# ---- errors ---------------------------------------------------------------------------

class ErrorBody(_Model):
    code: str = Field(description="Stable machine code, e.g. sign_in_required.")
    message: str = Field(description="Plain-language sentence safe to show the person.")


class AskRunEnded(ErrorBody):
    """An Ask run's ``error`` event: the run ended without an answer. ``code`` and
    ``message`` as every error; ``run_id`` names the run (``ask_runs.AskRun``) and
    ``reason`` says why: stopped, restart, stalled, no_answer or
    failed (the code says which failure)."""
    run_id: str
    reason: Literal["stopped", "restart", "stalled", "no_answer", "failed"]


class ErrorResponse(_Model):
    error: ErrorBody


# ---- identity -------------------------------------------------------------------------

class EntraConfig(_Model):
    tenant_id: str
    client_id: str
    authority: str = Field(description="https://login.microsoftonline.com/<tenant>/v2.0")
    scopes: list[str] = Field(description="Delegated scopes to request for this API.")
    redirect_uri: Optional[str] = Field(
        None, description="Registered SPA redirect URI; null until the app registration "
                          "has one (sign-in is then unavailable).")


class AuthConfig(_Model):
    """Public: what the front end needs to start sign-in. Identifiers only, no secret."""
    mode: AuthMode
    entra: Optional[EntraConfig] = None
    dev_login: bool = Field(description="POST /api/auth/dev-login is served (dev/mock only).")
    sign_in_available: bool
    message: Optional[str] = Field(None, description="Why sign-in is unavailable, in words.")
    sign_in: SignIn = Field("demo", json_schema_extra=_optional,
                            description="How people sign in here: microsoft, access_link (a "
                                        "console session ticket over live state) or demo.")


class Me(_Model):
    display_name: str
    email: Optional[str] = None
    principal: str = Field(description="employee:<oid>, or the fixture principals joined.")
    auth: AuthMode
    proof: str = Field(description="How the identity was proven (entra_access_token, "
                                   "configured_employee, fixture).")
    tenant: str
    dev_mode: bool
    sign_in: SignIn = Field("demo", json_schema_extra=_optional,
                            description="How this reader signed in: microsoft, access_link "
                                        "(console session ticket) or demo (mock, fixture or a "
                                        "configured test identity).")
    data_label: str = Field(description="Evidence label of the data served, e.g. "
                                        "'source-mirror captures' or 'FIXTURE'.")
    expires_at: Optional[int] = None
    access_label: Optional[str] = Field(
        None, description="Set when this reader views with a declared full-read grant.")
    feedback_admin: bool = Field(False, json_schema_extra=_optional,
                                 description="The owner or a feedback admin: triages every "
                                             "reader's feedback.")
    can_view_as: bool = Field(False, json_schema_extra=_optional,
                              description="The owner-open reader on a server that can view "
                                          "as someone (/api/view-as/people).")
    owner: bool = Field(False, json_schema_extra=_optional,
                        description="The owner-open reader: may read everyone's work log "
                                    "and time saved.")
    roles: list[str] = Field(default_factory=list, json_schema_extra=_optional,
                             description="The reader's own work roles from the team snapshot "
                                         "(purchasing, customer_service, quality, rnd, ...): "
                                         "the app's per-role defaults. Empty when unknown.")
    team_leader: bool = Field(False, json_schema_extra=_optional,
                              description="The owner-open reader or a reader PLX_TEAM_LEADERS "
                                          "names: opens the Team page (every Team read is 403 "
                                          "for anyone else).")
    raci_editor: bool = Field(False, json_schema_extra=_optional,
                              description="May edit the company's RACI matrix on the Team page "
                                          "(full readers and PLX_RACI_EDITORS).")
    ops_reader: bool = Field(False, json_schema_extra=_optional,
                             description="The owner or a named Team reader "
                                         "(PLX_TEAM_VIEW_READERS): sees the reliability "
                                         "alarms and /ops.")


class ViewAsPerson(_Model):
    key: str = Field(description="An opaque handle for X-PLX-View-As; never an id.")
    name: str
    email: Optional[str] = Field(default=None, description="Work email address for disambiguation and search.")
    department: Optional[str] = Field(default=None, description="Org-chart department when known.")
    role: Optional[str] = Field(default=None, description="Org-chart job title or work role when known.")


class ViewAsMark(_Model):
    key: str = Field(max_length=40, description="The person's opaque view-as key.")


class ViewAsMarked(_Model):
    recorded: bool
    event: Literal["start", "stop"]


class ViewAsPeople(_Model):
    """Whom the owner may view as. ``available`` False: this server cannot (no employee
    resolver or people exclusion), so nobody is listed."""
    available: bool
    people: list[ViewAsPerson] = Field(default_factory=list)


class DevLoginRequest(_Model):
    ticket: Optional[str] = Field(
        None, max_length=4096, description="A console session ticket minted by the host "
        "owner (live state only); omitted for a dev or fixture identity.")


class DevLoginResponse(_Model):
    ok: bool
    me: Me


class LogoutResponse(_Model):
    ok: bool


# ---- sources, facts, answers -----------------------------------------------------------

class Source(_Model):
    system: System
    handle: str = Field(description="The L1 citation handle (graph-mail://, api://, bc://, ...).")
    label: str = Field(description="Short human label, e.g. 'BC purchase order 90412'.")
    quote: Optional[str] = Field(None, description="The exact quoted passage, when text.")
    fields: Optional[dict[str, str]] = Field(None, description="Record fields, when a row.")
    open_url: Optional[str] = Field(None, description="Opens the source for this reader; "
                                                      "null when it cannot be opened.")
    as_of: Optional[str] = Field(None, description="When the source was captured (ISO).")


class Fact(_Model):
    text: str
    sources: list[Source]
    check: Optional[str] = Field(None, description="The answer gate's check of this fact.")


class NotFound(_Model):
    what: str
    where_it_would_live: str


class HiddenOwner(_Model):
    owner_or_team: str = Field(description="A shared unit's human label, or the one unnamed "
                                           "bucket for other people's mail, chats and files.")
    count: int = Field(ge=1)
    named: bool = Field(True, description="False for the unnamed private bucket.")


class Hidden(_Model):
    count: Optional[int] = Field(ge=0, description="Null when no count may be given (the "
                                                   "people exclusion list is not loaded).")
    by_owner: list[HiddenOwner] = Field(default_factory=list)
    message: Optional[str] = Field(None, description="e.g. '4 more items match, but you "
                                                     "don't have access. Ask Purchasing.'")


class ConflictValue(_Model):
    value: str
    source: Source
    trusted: bool
    why: str


class Conflict(_Model):
    field: str
    subject: Optional[str] = None
    values: list[ConflictValue] = Field(min_length=2)


class FreshnessSource(_Model):
    system: System
    as_of: Optional[str] = None
    age_seconds: Optional[int] = None
    stale: bool = False
    capture: Optional[Literal["complete", "partial", "failed", "never_captured"]] = Field(
        None, json_schema_extra=_optional,
        description="How the last capture of this source ended: failed and "
                    "never_captured are stale whatever their age; partial (a budgeted "
                    "capture continuing next cycle) is judged by age.")
    searchable_to: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="With hybrid search on: the newest text of this source search can "
                    "find (ISO). Captured records after it are not searchable yet.")


class TruthFlag(_Model):
    """The latest cross-system truth check (``operating.truth_check``): how many of the
    open claims the engine makes the other systems' evidence contradicts."""
    checked_at: str = Field(description="When the truth check ran (ISO).")
    late_claims: int = Field(0, description="Purchase orders claimed late (past their need "
                             "date), one per order; unconfirmed orders not yet due are not "
                             "counted.")
    late_contradicted: int = Field(0, description="Of those, the orders contradicted by evidence in "
                                   "another system (received, cancelled, a test record, a "
                                   "draft twin, or a need date that is a default).")
    claims: int = Field(0, description="Every open claim checked.")
    contradicted: int = Field(0, description="Every open claim contradicted by evidence.")
    detectors_incomplete: int = Field(0, description="Detectors whose latest run did not "
                                      "complete (their claims are partly checked).")
    stale: bool = Field(False, description="The check is older than TRUTH_MAX_AGE (2 hours): "
                        "its counts are not stated in the label.")


class BuildWait(_Model):
    """The next projection build waits for disk space (``operating.host.build_wait``):
    the last one was skipped because its estimate did not fit, and the host builds again
    once this much is free; captures go on meanwhile."""
    needed_bytes: int = Field(description="Free bytes the next build waits for: its "
                              "estimate, margin and input copies.")
    free_bytes: Optional[int] = Field(None, description="Free bytes now (the latest check's "
                                      "when the disk cannot be measured here).")
    checked_at: Optional[str] = Field(None, description="When the host last checked (ISO).")
    mode: Optional[Literal["cold", "incremental"]] = Field(
        None, description="The build the estimate is for.")


class DocumentsPending(_Model):
    """Documents the latest delta cycle has not read yet (its reading budget ran out or a
    file timed out): the records holding them are current, their document fields pending;
    the served generation's document objects stay served until a later cycle reads them.
    Counts only, without the excluded people's mail or OneDrives."""
    files: Optional[int] = Field(None, description="Files not read yet; omitted when some "
                                 "are held by an excluded person's mail or OneDrive (the "
                                 "count could not leave theirs out).")
    timed_out: Optional[int] = Field(None, description="Of those, files whose read timed "
                                     "out; omitted with files.")
    records: int = Field(0, description="Records whose document fields are pending, not "
                         "counting the excluded people's mail or OneDrives.")
    this_record: Optional[bool] = Field(
        None, json_schema_extra=_optional,
        description="On a record's page: whether this record's document fields are "
                    "pending.")


class DerivedCode(_Model):
    """Derived data on screen made by older code than the code deployed
    (``operating.derived_status``): being refreshed, or flagged when model-made."""
    stale: list[str] = Field(default_factory=list, description="Artifacts made by older "
                             "code, being refreshed (their findings are held back or "
                             "labelled meanwhile).")
    flagged: list[str] = Field(default_factory=list, description="Model-made artifacts of "
                               "older code: labelled, refreshed by their own schedule.")
    titles: dict[str, str] = Field(default_factory=dict, description="Each named artifact's "
                                   "title.")
    checked_at: Optional[str] = Field(None, description="When it was checked (ISO).")


class CaptureAlarm(_Model):
    """Capture sources that have not succeeded for twice their normal interval, or a
    capture service that keeps failing to start (``operating.ops_health``)."""
    stalled: list[str] = Field(default_factory=list, description="Capture sources past "
                               "twice their normal interval.")
    start_loop: bool = Field(False, description="The capture service keeps failing to start.")
    line: str = Field(description="The health line Home shows, e.g. 'captures not "
                      "refreshed: mail, teams (oldest 23 h)'.")


class Freshness(_Model):
    as_of: Optional[str] = Field(None, description="The data cut-off (ISO): the newest "
                                 "capture the served data holds, the same on every screen. "
                                 "A source read over a day before it is named in the label "
                                 "and keeps its own time in sources.")
    label: Optional[str] = Field(None, description="e.g. 'Data as of 10:42 today'.")
    sources: list[FreshnessSource] = Field(default_factory=list)
    truth: Optional[TruthFlag] = Field(None, json_schema_extra=_optional,
                                       description="The latest truth check's counts; the "
                                       "label names a late list the evidence disputes.")
    build_wait: Optional[BuildWait] = Field(
        None, json_schema_extra=_optional,
        description="The next projection build waits for disk space; the label says how "
                    "much ('next build waits for 374 GB free').")
    documents: Optional[DocumentsPending] = Field(
        None, json_schema_extra=_optional,
        description="Documents the latest delta cycle has not read yet; the label names "
                    "them, and on a record's page whether its document fields are pending.")
    derived_code: Optional[DerivedCode] = Field(
        None, json_schema_extra=_optional,
        description="Derived data made by older code than the code deployed: the label "
                    "says it is being refreshed; never presented as current.")
    capture_alarm: Optional[CaptureAlarm] = Field(
        None, json_schema_extra=_optional,
        description="Set when captures are stalled: Home shows its line.")


class ObjectRef(_Model):
    object_id: str
    type: str
    label: str
    open_url: str


# ---- evidence trail ("how we know") ------------------------------------------------------

StepKind = Literal["due_date", "po_issued", "confirmation", "revision", "lead", "follow_up",
                   "shipped", "receipt", "verdict", "claim",
                   # the why trail's (operating/why_trail.py)
                   "decision", "communication", "record_change", "document"]


class TrailStep(_Model):
    kind: StepKind
    at: Optional[str] = Field(None, description="When it happened (ISO date or time), as "
                                                "the cited record states it; null when the "
                                                "record carries no date.")
    title: str = Field(description="What happened, e.g. 'Vendor confirmed delivery by "
                                   "2026-07-02'; every date and figure in it is a cited value.")
    detail: Optional[str] = None
    source: Optional[Source] = Field(None, description="The record or message the step "
                                                       "cites; open_url opens it for this "
                                                       "reader. Null only for a verdict "
                                                       "that states no date (undetermined).")
    check: str = Field(description="How the step was checked: read_from_record (a value "
                                   "read from the cited record as this reader), lead (a "
                                   "machine-read reference, e.g. a message naming the PO), "
                                   "computed_from_cited_records (the verdict), text_match "
                                   "(a message or file naming the record by text), "
                                   "not_established (a why verdict no record states), "
                                   "unchecked, or the answer gate's check of a claim.")
    sender: Optional[str] = Field(None, description="A message's sender, only when the "
                                                    "people exclusion decides it may be shown.")


PromiseState = Literal["late", "on_time", "not_due", "received", "undetermined",
                       "not_judged"]


class PromiseLine(_Model):
    """One order line the supplier promised its own date, matched on firm evidence (the
    line's item code or description), with its verdict against that date."""
    line: ObjectRef
    promised_date: Optional[str] = None
    state: PromiseState = Field(description="Against the supplier's date for this line: "
                                            "late (open past it), not_due, on_time, "
                                            "received (its receipt date unread), "
                                            "undetermined, or not_judged (a lead).")
    days_late: Optional[int] = Field(None, ge=1, description="Days past the supplier's "
                                                            "promised date (late only).")
    matched_by: Optional[str] = Field(None, description="How the confirmation's item was "
                                                        "matched to the line: item_code or "
                                                        "description.")
    source: Optional[Source] = Field(None, description="The confirmation that promised "
                                                       "the line its date.")


class VendorPromise(_Model):
    """The order against the date the supplier promised, beside our requested-by verdict
    and never in its place. ``link`` confirmed: a firm link joins the confirmation to the
    order; unconfirmed_link: a lead whose dates are stated and never judged."""
    link: Literal["confirmed", "unconfirmed_link"]
    state: PromiseState
    promised_date: Optional[str] = None
    days_late: Optional[int] = Field(None, ge=1, description="Days past the supplier's "
                                                            "promised date (late only).")
    measured_against: Optional[Literal["today", "received"]] = Field(
        None, description="today: the order is open; received: its last receipt.")
    complete: bool = Field(True, description="False: a later promise this reader cannot "
                                             "see may exist.")
    source: Optional[Source] = Field(None, description="The confirmation that states the "
                                                       "promised date.")
    per_line: bool = Field(False, description="The supplier promised each item its own "
                                              "date; lines lists the matched lines.")
    lines: list[PromiseLine] = Field(default_factory=list)
    lines_hidden: int = Field(0, ge=0, description="Promised lines whose confirmation this "
                                                   "reader can't open: counted, never named.")
    lines_unmatched: int = Field(0, ge=0, description="Open lines no promise matched.")


class EtaCheck(_Model):
    state: Literal["confirmed", "promises_disagree", "lead_only", "no_confirmation",
                   "no_confirmation_found", "not_determined", "withheld", "not_applicable"]
    text: str = Field(description="Is the ETA backed by a vendor confirmation, in words.")
    source: Optional[Source] = Field(None, description="The confirmation (or the lead) "
                                                       "that says so, when the reader can "
                                                       "open it.")
    promise: Optional[VendorPromise] = Field(
        None, json_schema_extra=_optional,
        description="The supplier's promise and the order (per line when the supplier "
                    "promised each item its own date) against it; omitted when none is "
                    "read or the reader can't open the confirmation.")


class NextAction(_Model):
    text: str = Field(description="A suggested next step derived only from the trail's "
                                  "facts. A suggestion: nothing is sent or written.")
    rule: str = Field(description="The rule that suggested it, e.g. no_confirmation, "
                                  "promise_moved, promise_passed.")
    contact: Optional[str] = Field(None, description="Who to ask: the vendor-side sender "
                                                     "of a message this reader can open; "
                                                     "null otherwise.")
    contact_source: Optional[Source] = None
    suggestion_only: Literal[True] = True


class DueDate(_Model):
    """The order's due date as the one PO reader decides it, with where it comes from."""
    date: str = Field(description="The due date (ISO).")
    basis: Literal["requested", "vendor_eta", "lead_time", "supplier_lead_time"] = Field(
        description="requested: a requested-by date a record states; vendor_eta: the "
                    "supplier's confirmed date (no record states one). lead_time and "
                    "supplier_lead_time appear only on trails stored before 12-08, a date "
                    "worked out from a lead time (the old method, no longer made; ``note`` "
                    "says so). A default date is never a due date.")
    note: Optional[str] = Field(None, json_schema_extra=_optional,
                                description="Set when the date was not stated by any system: "
                                            "\"worked out from lead time (old method)\".")
    source: Source = Field(description="The cited value it rests on, opened for this "
                                       "reader.")


class CitedText(_Model):
    value: str
    source: Source


class PoTrail(_Model):
    subject: ObjectRef
    state: Optional[str] = Field(None, description="plx.process lateness state: late, "
                                                   "on_time, not_due, undetermined, "
                                                   "not_applicable.")
    days_late: Optional[int] = None
    verdict: Optional[str] = Field(None, description="The verdict and its rule in one "
                                                     "sentence.")
    eta: Optional[EtaCheck] = None
    steps: list[TrailStep] = Field(default_factory=list)
    hidden_steps: int = Field(0, ge=0, description="Steps in places this reader can't "
                                                   "open: counted, never named.")
    may_hide_more: bool = Field(False, description="A source this reader can't fully "
                                                   "read may hold more steps (not counted).")
    next_action: Optional[NextAction] = None
    not_found: list[NotFound] = Field(default_factory=list)
    due: Optional[DueDate] = Field(None, json_schema_extra=_optional,
                                   description="The due date and its basis; omitted when "
                                               "none is decided or its value is not this "
                                               "reader's to open.")
    vendor_number: Optional[CitedText] = Field(
        None, json_schema_extra=_optional,
        description="The order number the supplier knows (a FileMaker-era order's "
                    "FileMaker PO number), when every copy holds one; omitted otherwise.")


class MaterialRow(_Model):
    order: Optional[ObjectRef] = None
    assembly: ObjectRef
    item: ObjectRef
    po: ObjectRef
    state: Optional[str] = None
    days_late: Optional[int] = None
    verdict: Optional[str] = None


class TrailGap(_Model):
    reason: str = Field(description="The typed gap, e.g. assembly_order_not_linked_to_"
                                    "order_line, line_item_not_recorded, link_lead_only.")
    state: str = Field(description="absent_in_source (the reader's walk was complete), "
                                   "unknown, or note (a count stated for completeness, e.g. "
                                   "POs already received or closed).")
    what: str
    where_it_would_live: str


class EvidenceTrail(_Model):
    """The evidence trail: the steps, records and messages that led to the answer, each opening
    its source; a purchase order's lateness trail, a customer order's materials, or the
    answer's dated, checked claims."""
    kind: Literal["purchase_order", "materials", "claims", "why"]
    title: str
    plan: Optional[str] = Field(None, description="kind why: the why plan that built it "
                                                  "(operating/why_trail.py).",
                                json_schema_extra=_optional)
    trails: list[PoTrail] = Field(default_factory=list)
    materials: list[MaterialRow] = Field(default_factory=list)
    steps: list[TrailStep] = Field(default_factory=list, description="kind claims: the "
                                                                     "answer's dated claims.")
    gaps: list[TrailGap] = Field(default_factory=list)
    hidden_steps: int = Field(0, ge=0)
    hidden_message: Optional[str] = Field(None, description="e.g. '2 more steps in places "
                                                            "you can't open.'")
    may_hide_more: Optional[bool] = Field(None, description="kind why: a source this reader "
                                                            "can't fully read may hold more "
                                                            "steps (not counted).",
                                          json_schema_extra=_optional)
    complete: Optional[bool] = Field(None, description="kind why: false when only the "
                                                       "latest steps are shown or a read "
                                                       "did not finish.",
                                     json_schema_extra=_optional)
    next_action: Optional[NextAction] = Field(None, description="kind why: a suggested next "
                                                                "step; nothing is sent.",
                                              json_schema_extra=_optional)


AskDraftKind = Literal["email", "payment", "record_change", "approval"]


class DraftDetail(_Model):
    label: str
    value: str


class RecipientQuestion(_Model):
    """A recipient the reader's own mail did not settle, put to them as one tap: ``pick``
    one of the candidates (who the line means) or ``any`` (who else goes on it); every
    candidate cleared by the people exclusion, best first."""
    field: Literal["to", "cc"]
    pick: Literal["one", "any"]
    label: str
    candidates: list[str] = Field(default_factory=list)


class RecordQuestion(_Model):
    """A record the line names that the draft could not state, put to the reader: its
    note, and the sentence that asks the recipient instead (one tap adds it to the
    message)."""
    record: str
    outcome: Literal["not_found", "unreadable", "not_looked_up"]
    note: str
    ask_line: str


class AskDraft(_Model):
    """A draft the Ask wrote because the question asked for one: an email the person edits
    and sends from its preview with one explicit confirm (``/api/actions/preview`` and
    ``/api/actions/confirm``, ``card_id`` = ``id``, the approve-to-send desk), or an
    action (a payment, a record change, an approval) shown in full, which the person
    files as a follow-up or assigns to a colleague for approval through the same desk.
    Nothing is sent, paid or written by the Ask itself."""
    id: str = Field(description="The card id the approve-to-send desk takes.")
    kind: AskDraftKind
    title: str
    email_subject: Optional[str] = None
    body: str
    details: list[DraftDetail] = Field(default_factory=list, description="An action's "
                                       "details, each shown before any confirm.")
    actions: list["CardActionOffer"] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list, description="What the draft lacks "
                               "before it can be done, in words.")
    in_reply_to: Optional[str] = Field(None, json_schema_extra=_optional, description=(
        "The message in your own mailbox a reply goes to (its citation)."))
    to: Optional[str] = Field(None, json_schema_extra=_optional,
                              description="The address a reply is drafted to.")
    also_to: list[str] = Field(default_factory=list, description="Others the reader's own "
                               "mail settles on To (a new message).")
    cc: list[str] = Field(default_factory=list, description="Who the reader's own mail "
                          "settles on Cc (a new message).")
    recipient_questions: list[RecipientQuestion] = Field(default_factory=list)
    record_questions: list[RecordQuestion] = Field(default_factory=list)
    sent: Literal[False] = False


class ClarifyOption(_Model):
    """One quick reply: its words, and the record it picks (a record the reader may
    read, offered from their own records) or none (a reading such as a period)."""
    label: str
    detail: Optional[str] = Field(None, description="The record's own values that tell "
                                  "it apart (date, amount, status).")
    object: Optional[ObjectRef] = None


class Clarify(_Model):
    """The one question asked back instead of guessing: answer it with an option
    (``AskRequest.clarified.option``) or in your own words (``clarified.text``); the
    answer continues the same conversation."""
    question: str
    options: list[ClarifyOption] = Field(default_factory=list, max_length=4)
    free_text: bool = True


class ClarifyReply(_Model):
    """The person's answer to an earlier answer's ``clarify`` question:
    the answer it replies to, and an option's index or their own words."""
    answer_id: str = Field(min_length=1, max_length=80)
    option: Optional[int] = Field(None, ge=0, le=3)
    text: Optional[str] = Field(None, min_length=1, max_length=400)

    @model_validator(mode="after")
    def _one(self) -> "ClarifyReply":
        if (self.option is None) == (self.text is None):
            raise ValueError("Pick one option or write an answer.")
        return self


class AskPersonOption(_Model):
    """One option of a question the Ask asked the person mid-answer: a short label and,
    when the model gave one, a one-line description."""
    label: str
    description: Optional[str] = Field(None, json_schema_extra=_optional)


class AskPersonEvent(_Model):
    """A question the Ask's session asked the person while it works (``plx.ask_person``):
    the run waits for the answer (``POST /api/ask/runs/{conversation_id}/answer``) and goes
    on from it. Sent when asked (``state`` pending) and again when it is answered, stopped
    or the session ended (``ended``)."""
    question_id: str
    question: str
    options: list[AskPersonOption] = Field(default_factory=list, max_length=4)
    allow_other: bool = True
    state: Literal["pending", "answered", "stopped", "ended"] = "pending"
    answer: Optional[str] = Field(None, json_schema_extra=_optional,
                                  description="The person's answer: the option's label or "
                                              "their own words.")
    option: Optional[str] = Field(None, json_schema_extra=_optional,
                                  description="The option's label when they picked one.")


class AskPersonReply(_Model):
    """The person's answer to a question their running Ask asked them: an option's index or
    their own words."""
    question_id: str = Field(min_length=1, max_length=40)
    option: Optional[int] = Field(None, ge=0, le=3)
    text: Optional[str] = Field(None, min_length=1, max_length=400)

    @model_validator(mode="after")
    def _one(self) -> "AskPersonReply":
        if (self.option is None) == (self.text is None):
            raise ValueError("Pick one option or write an answer.")
        return self


class AskPersonAnswered(_Model):
    """What became of the person's answer: ``answered`` (the run goes on from it), or why
    not (``not_pending``: answered, stopped or ended already; ``unknown``: no such
    question; ``bad_option``; ``no_other``: this question takes only its options;
    ``empty``; ``no_person``: the run asks nobody)."""
    question_id: str
    outcome: Literal["answered", "not_pending", "unknown", "bad_option", "no_other", "empty",
                     "no_person"]


class MeasureCited(_Model):
    """A named measure of the catalogue (``operating/measures.json``) an answer's figures
    rest on: what it counts, the team that owns the definition and its version (changes
    whenever what it counts does)."""
    id: str
    name: str
    definition: str
    owner: str
    version: str
    defined_on: Optional[str] = Field(None, json_schema_extra=_optional, description="The "
                                      "day this version of the definition was set (ISO).")
    period: Optional[str] = Field(None, json_schema_extra=_optional, description="The time "
                                  "window the answer's run of it read, in words (a period "
                                  "and the date column it is read on, or 'now').")
    plain: Optional[str] = Field(None, json_schema_extra=_optional, description="The "
                                 "definition as a person reads it (no column or parameter "
                                 "names), from the catalogue's own ``plain`` wording; absent "
                                 "when ``definition`` is already plain.")


class QueryFilter(_Model):
    index: int = Field(ge=0, description="Its place among the statement's filters.")
    text: str = Field(description="The condition as the statement writes it.")


class QueryWork(_Model):
    """What a statement reads and filters on, read from the statement itself
    (``operating.sql_work``)."""
    views: list[str] = Field(description="The business views it reads.")
    filters: list[QueryFilter] = Field(description="Each AND-part of its WHERE and HAVING "
                                       "clauses: what can be changed or taken out.")
    more_filters: int = Field(0, ge=0, description="Filters past the ones listed.")
    said: Optional[list[str]] = Field(None, json_schema_extra=_optional, description="Its "
                                      "conditions in plain words (``ask_queries.worded``), "
                                      "for people: never the statement's text.")
    grouped: Optional[list[str]] = Field(None, json_schema_extra=_optional, description="What "
                                         "it totals by, in words (``ask_queries.worded``).")
    parts: Optional[list[str]] = Field(None, json_schema_extra=_optional, description="Its "
                                       "conditions per table when different parts of it narrow "
                                       "different reads (\"lots where ...\"), "
                                       "``ask_queries.worded_parts``; empty otherwise.")


class FilterEdit(_Model):
    index: int = Field(ge=0, le=63)
    text: Optional[str] = Field(None, max_length=1000, description="The new condition; "
                                "null takes the filter out.")


class FilterEdits(_Model):
    """Changed filters of a statement, each by its place in the statement's own list."""
    edits: list[FilterEdit] = Field(min_length=1, max_length=12)


class StatementEdit(_Model):
    """An answer's statement read now, with the filters you changed (none: read as it is;
    12-15 the chart's "How this was worked out" sends none on open and was refused 422)."""
    sql: str = Field(min_length=1, max_length=8000, description="The statement an answer "
                     "showed (its source's query).")
    edits: list[FilterEdit] = Field(default_factory=list, max_length=12,
                                    description="Changed filters, each by its place in the "
                                                "statement's own list; empty reads it as it is.")


class StatementRead(_Model):
    """A statement read now as you with changed filters: its rows and what it reads."""
    sql: str = Field(description="The statement read (with the changes).")
    columns: list[str]
    rows: list[list[Optional[str]]]
    row_count: int
    truncated: bool
    total_rows: Optional[int] = None
    as_of: Optional[str] = None
    read_at: str
    work: Optional[QueryWork] = None


class CitedProfile(_Model):
    """Structured result profile and coverage metadata for one cited source (GG2):
    rows read, time range covered, views/sources consulted, and any partial or
    uncaptured coverage note in plain English."""
    rows_read: int = Field(ge=0, description="Total rows or matches read by this source.")
    rows_shown: int = Field(ge=0, description="Rows or matches shown in the preview table.")
    exact: bool = Field(True, description="Whether rows_read covers the full result.")
    time_range: Optional[str] = Field(None, json_schema_extra=_optional,
                                      description="Earliest to latest date covered by the result or search window.")
    views: list[str] = Field(default_factory=list, json_schema_extra=_optional,
                             description="Views or source systems consulted.")
    coverage_note: Optional[str] = Field(None, json_schema_extra=_optional,
                                         description="Plain-English note when coverage is partial, truncated, or uncaptured.")


class CitedTable(_Model):
    """One result the simple Ask read (a query's rows, or the mail, Teams and document hits
    of a search), as the reader's own session got it: what the answer's Sources line opens."""
    about: str = Field(description="What was read, in plain words (the tables or the search).")
    columns: list[str]
    rows: list[list[Optional[str]]]
    records: int = Field(ge=0, description="The rows or hits the result held (``rows`` may "
                                           "show fewer).")
    as_of: Optional[str] = None
    result: Optional[str] = Field(None, json_schema_extra=_optional, description="The "
                                  "result's own source handle (``sql://<id>``), which opens "
                                  "as how it was worked out.")
    query: Optional[str] = Field(None, json_schema_extra=_optional, description="The "
                                 "statement the session ran for these rows (a named "
                                 "measure's: the one the catalogue made).")
    described: Optional[str] = Field(None, json_schema_extra=_optional, description="How "
                                     "these rows get their figures, in the session's own "
                                     "plain words (``plx.sql``'s ``about``): what people read "
                                     "in place of the statement.")
    measure: Optional[MeasureCited] = Field(None, json_schema_extra=_optional,
                                              description="The named measure the rows "
                                              "answer, when they come from one.")
    work: Optional[QueryWork] = Field(None, json_schema_extra=_optional,
                                      description="The views the query reads and the filters it applies.")
    profile: Optional[CitedProfile] = Field(None, json_schema_extra=_optional,
                                            description="Structured result profile and coverage metadata for the Sources panel.")
    read_from: Optional[Literal["standby", "primary"]] = Field(
        None, json_schema_extra=_optional,
        description="Where the rows were read: the standby replica or the primary (with why, "
                    "in read_note).")
    standby_lag_seconds: Optional[float] = Field(
        None, json_schema_extra=_optional,
        description="How far behind the primary the standby was when the rows were read.")
    read_note: Optional[str] = Field(None, json_schema_extra=_optional,
                                     description="Why the primary was read, when it was.")


class EvidenceFact(_Model):
    """One cell of a source the answer uses (``ask_backs._facts``)."""
    column: str = Field(description="The column it is in, as the result names it.")
    value: str = Field(description="Its value as the answer writes it (a figure), or as read.")
    figure: bool = Field(False, description="True when the answer quotes it as a figure.")
    label: str = Field("", description="The row's first cell, for a result's rows that differ "
                                       "only by it (a grouped count); else empty.")
    phrase: Optional[str] = Field(None, description="For a column the query named itself (an "
                                  "alias): the answer's own clause naming the figure, shown "
                                  "instead of the column's name.")


class EvidenceBack(_Model):
    """One sentence of an answer a source backs (``ask_backs``)."""
    text: str = Field(description="The sentence as the answer reads.")
    figures: list[str] = Field(default_factory=list, description="Its figures and record "
                               "numbers the source holds, as the answer writes them.")
    sentence: Optional[str] = Field(None, json_schema_extra=_optional, description="The "
                                    "sentence (or table row) as the answer's text writes it, "
                                    "so the app can mark it with the source's number.")


class EvidenceItem(_Model):
    """One exact original item (email, Teams message, SharePoint file, calendar event,
    ERP record, or web page) read during an Ask session, with both an in-app viewer link
    and a direct link to open the original in its source system when available."""
    # Only used between answer assembly and keeping the query. Never accept this
    # mapping from the client or send it as part of the answer.
    _query_row: Optional[tuple[str, int, int]] = PrivateAttr(default=None)
    handle: str = Field(description="Exact citation handle or URL of the original source.")
    system: System
    kind: str = Field(description="Plain label of what this item is (e.g. 'Email', 'SharePoint file', 'Purchase order').")
    title: str = Field(description="Exact original subject, file name, record number/title, or page title.")
    who: Optional[str] = Field(None, json_schema_extra=_optional,
                               description="Sender, author, organizer, vendor, or customer on the original item.")
    when: Optional[str] = Field(None, json_schema_extra=_optional,
                                description="Date/time on the original item (ISO or source date string).")
    excerpt: Optional[str] = Field(None, json_schema_extra=_optional,
                                   description="Short verbatim passage from the original item, when text.")
    opened: bool = Field(False, json_schema_extra=_optional,
                         description="True when the session opened and read this item directly.")
    can_open: Optional[bool] = Field(None, json_schema_extra=_optional,
                                     description="False when this reader can see the evidence but cannot open it separately.")
    open_url: Optional[str] = Field(None, json_schema_extra=_optional,
                                    description="In-app URL (/source?handle=...) to inspect the full original.")
    external_url: Optional[str] = Field(None, json_schema_extra=_optional,
                                        description="Direct https URL to open the original in Outlook, SharePoint, Teams, or Business Central.")
    external_label: Optional[str] = Field(None, json_schema_extra=_optional,
                                          description="Action label for external_url (e.g. 'Open in SharePoint').")
    why: Optional[str] = Field(None, json_schema_extra=_optional,
                               description="Why it is evidence: what the claim shares with it, or its role "
                                           "(the message a card is about, named in the answer).")
    no_link: Optional[str] = Field(None, json_schema_extra=_optional,
                                   description="When there is no external_url: why no link into the "
                                               "original system exists (it still opens in the app).")
    opens_copy: bool = Field(False, json_schema_extra=_optional,
                             description="True when no direct native external URL exists and opening "
                                         "this item shows the captured Workbench copy.")
    copy_label: Optional[str] = Field(None, json_schema_extra=_optional,
                                      description="Plain label shown when opens_copy is True (e.g. 'Opens copy').")
    backs: list["EvidenceBack"] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="The answer's sentences this source backs, each with the figures and "
                    "record numbers in it the source holds (``ask_backs``); empty when the "
                    "answer takes nothing from it.")
    facts: list["EvidenceFact"] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="The source's own cells the answer uses, figures first (``ask_backs``): "
                    "the app's one-line why.")
    thread: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="An email's conversation (``emails.thread``, else its message id): the "
                    "sources list says one thread once (``ask_backs.threads``).")
    read_in: list[int] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="Positions in the answer's ``cited`` results whose rows are this source "
                    "(where it was read, by which statement, as of when).")


class CardEvidence(_Model):
    """Why and evidence for one card on the reader's list (``operator_api.card_evidence``):
    the sources it stands on, most depended on first, each opened as the reader."""
    item_id: str
    why: Optional[str] = Field(None, description="The preparer's recorded reasoning.")
    evidence: list[EvidenceItem] = Field(default_factory=list)
    cited: int = Field(0, ge=0, description="Sources the card cites.")
    not_used: int = Field(0, ge=0, description="Cited sources sharing too little with the "
                                               "card's words to rest on (not listed).")
    repeated: int = Field(0, ge=0, description="Cited sources repeating a passage already listed: "
                                               "a copy in another mailbox, or a reply quoting it.")
    not_opened: int = Field(0, ge=0, description="Cited sources that could not be opened for "
                                                 "you now (never named).")


class AnswerPart(_Model):
    """One part of the question (``plx.legs``): what it asks, the sources it needs, its
    period, and how many reads touched those sources and what they found."""
    part: str
    sources: list[str] = Field(default_factory=list)
    period: str = ""
    reads: int = Field(0, ge=0)
    found: int = Field(0, ge=0)
    matched: Optional[int] = Field(None, ge=0, json_schema_extra=_optional, description=(
        "A search: the most items any one of its reads said matched (so at least this "
        "many match); null when not counted or not a search."))
    more: Optional[bool] = Field(None, json_schema_extra=_optional, description="A search: "
                                 "more items matched than were read (``found`` is what was "
                                 "read, never the total).")


class WorkItem(_Model):
    """One thing the answer lists (the model's ``items`` block): where it comes from, who and
    when, what is needed, and the link that opens the message or record (only when a result
    of this conversation showed it)."""
    source: str = ""
    who: str = ""
    when: str = ""
    text: str
    open_url: Optional[str] = None


class AskEmailDraft(_Model):
    """An email an Ask answer drafted (``ask_blocks.take_emails``): the addresses as the
    session wrote them, its subject and body; nothing is sent from it."""
    to: list[str] = Field(default_factory=list, description="Recipients' addresses; empty "
                          "when none is on record.")
    cc: list[str] = Field(default_factory=list)
    subject: str
    body: str


class WorkGroup(_Model):
    """Items grouped by what the person must do (Decide, Reply, Follow up, Heads up)."""
    title: str = ""
    items: list[WorkItem] = Field(default_factory=list)
    at: Optional[int] = Field(None, json_schema_extra=_optional, description=(
        "Which ``[[items]]`` mark of the answer's text the group stands at (0: the first); "
        "none: printed under the answer."))


class AnswerCheck(_Model):
    """One call with no tools checked the answer against what the session read before it
    was shown (Ask plan A4): checked (nothing wrong), repaired (sent back once and written
    again), flagged (claims it could not confirm, with no turn to send them back on; the
    answer is shown as written), disagrees (a claim it found wrong is still in the answer: each is shown under
    it with what the records hold) or not_checked (why)."""
    status: Literal["checked", "repaired", "flagged", "disagrees", "not_checked"]
    claims: int = Field(0, ge=0, description="How many claims it checked.")
    seconds: float = Field(0, ge=0)
    why: Optional[str] = Field(None, description="Why it was not checked.")
    disagrees: list[str] = Field(default_factory=list, description="Each claim it still "
                                 "disagrees with, with what the records show.")


class AnswerChecked(_Model):
    """The answer the session showed early and then checked itself in the same session
    (``ask_checking``): ``checked`` (it held; anything written after is under the answer),
    ``corrected`` (it did not hold; the answer is the corrected one, ``before`` the one shown
    first), ``doubted`` (it did not hold and was not rewritten: the answer is the one shown,
    ``why`` says what the check found) or ``unfinished`` (the session ended before the check's
    result: never presented as checked)."""
    state: Literal["checked", "corrected", "doubted", "unfinished"]
    against: str = Field(description="What the answer was checked against, in the session's "
                                     "words.")
    why: Optional[str] = Field(None, json_schema_extra=_optional,
                               description="What the check found (said when it did not hold).")
    before: Optional[str] = Field(None, json_schema_extra=_optional,
                                  description="The answer shown first, which the correction "
                                              "replaced.")


class AnswerInspect(_Model):
    """The answer's figures read again with no model call (``ask_inspect``, as Genie's
    Inspect): each named measure re-derived a second way from another view of the same facts
    and compared to the cent, its rows, period and currencies, and the printed figures tied
    to the rows read. ``plain`` is the one "Checked: ..." line every reader sees; ``detail``
    each check with its figures (for an Advanced reader)."""
    status: Literal["agrees", "disagrees", "partial", "not_checked"]
    plain: str
    detail: list[str] = Field(default_factory=list)
    seconds: float = Field(0, ge=0)
    worked_out: list[str] = Field(default_factory=list, description="Figures the answer "
                                  "worked out from two of its own figures the rows read hold "
                                  "(a sum or difference, a share for a percentage), each once "
                                  "with how (\"91 = 150 \u2212 59\"); ``plain`` only counts them.")
    not_found: list[str] = Field(default_factory=list, description="Figures (and codes) no "
                                 "read holds, each once; ``plain`` only counts them.")
    coverage: str = Field(default_factory=str, description="The answer against its own "
                          "ledger of what the question asks (``ask_ledger``), in one line: how "
                          "many facts found for its parts are not stated, or that coverage was "
                          "not recorded (no ledger, or one that could not be read). Empty: an "
                          "answer from before the ledger.")
    not_stated: list[str] = Field(default_factory=list, description="Each fact the ledger "
                                  "lists that the answer, its tables and the files it made "
                                  "do not state (\"Found but not stated: ...\"), and each "
                                  "form the ledger recorded that the answer does not keep.")


class AnswerOption(_Model):
    """One way to go, as the session worded it, its figures printed from the reads."""
    option: str
    tradeoff: str = Field(default_factory=str)
    figures: list[str] = Field(default_factory=list, description="Each figure the option "
                               "rests on, printed from the records.")


NoteStatus = Literal["candidate", "confirmed", "unconfirmed", "disputed"]


class AnswerNote(_Model):
    """A data notebook note an answer's session read, added or checked (``notebook.shown``),
    shown with the answer's working."""
    id: str
    text: str
    status: NoteStatus
    used: Literal["read", "added", "checked", "revised", "retired"]
    can_check: bool = Field(False, description="The reader may say whether it holds "
                            "(POST /api/notebook/{id}/check): not theirs, not yet confirmed.")
    check_state: Optional[str] = Field(None, json_schema_extra=_optional, description=(
        "A fact with a stored check: holds, contradicted, unrunnable or not re-run yet "
        "(operator_api.notebook_recheck)."))
    retired: bool = Field(False, json_schema_extra=_optional, description=(
        "The fact is retired: kept as history, no longer current."))


class AnswerExtras(_Model):
    """What the host prints under an answer from its own ledger (``ask_extras``), no model
    call: the basis and options of a decision-shaped question, and facts found but not
    stated in the answer."""
    why: list[str] = Field(default_factory=list, description="The facts the decision "
                           "rests on.")
    options: list[AnswerOption] = Field(default_factory=list)
    also_found: list[str] = Field(default_factory=list, description="Facts the reads found "
                                  "and the answer does not state, at most a few.")
    also_found_more: int = Field(0, ge=0, description="How many more such facts are in the "
                                 "answer's \"Needs review\" panel, not listed.")
    assumptions: list[str] = Field(default_factory=list, json_schema_extra=_optional,
                                   description="The choices the answer rests on, in plain "
                                   "words (what a term was taken to mean, the period and time "
                                   "zone, what was included or left out, currency handling, "
                                   "which source was trusted, what could not be verified).")
    notes: list[AnswerNote] = Field(default_factory=list, json_schema_extra=_optional,
                                    description="The data notebook's notes the session read, "
                                    "added or checked, as this reader may read them.")


class AnswerStateCard(_Model):
    """A live card the answer's Cards view shows, read again as the person when opened: a
    purchase order's lifecycle (``ref``: the number the answer read, optionally keyed by
    canonical ``handle``, ``supplier``, and ``system`` so an excluded/pilot PO never falls
    back to another party's PO) or a production section (``section``: runs, qc_holds,
    orders_at_risk, inbound) the answer's session read."""
    kind: Literal["po_lifecycle", "production"]
    ref: Optional[str] = None
    handle: Optional[str] = None
    supplier: Optional[str] = None
    system: Optional[str] = None
    section: Optional[Literal["runs", "qc_holds", "orders_at_risk", "inbound"]] = None


class SourcesLeftOut(_Model):
    """The files an answer read that a system keeps for itself (a cache or hidden folder, a
    database, a log or temp file: ``record_evidence.machine_file``, judged by file name and
    folder): never listed as sources, always counted so the panel says so."""
    count: int = Field(ge=1, description="How many such files were read.")
    kinds: list[Literal["cache", "hidden", "database", "log", "temp"]] = Field(
        description="What they were, each once.")


class AnswerPayload(_Model):
    # Positions in cited that came from plx.sql, even a page with no statement.
    # Only the work log persists this provenance, never the client payload.
    _sql_tables: tuple[int, ...] = PrivateAttr(default=())

    answer_id: str
    question: str
    outcome: Outcome
    direct_answer: str
    facts: list[Fact] = Field(default_factory=list)
    not_found: list[NotFound] = Field(default_factory=list)
    work_items: list[WorkGroup] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="The items the answer lists, grouped by what the person must do, each "
                    "with its source, who and when, what is needed and a link that opens it.")
    email_drafts: list[AskEmailDraft] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="Each email the answer drafted, as the session wrote it (its ```email "
                    "block): what the answer's Draft email opens for review.")
    hidden: Hidden
    conflicts: list[Conflict] = Field(default_factory=list)
    freshness: Freshness
    subjects: list[ObjectRef] = Field(default_factory=list,
                                      description="Records the answer is about.")
    did_you_mean: list[ObjectRef] = Field(default_factory=list,
                                          description="Choices when a name or number matched "
                                                      "several records; never merged.")
    trail: Optional[EvidenceTrail] = Field(None, description="The evidence trail (optional: "
                                                             "older clients ignore it).",
                                           json_schema_extra=_optional)
    conversation_id: str
    latency_ms: int
    access_label: Optional[str] = Field(
        None, description="'Viewing with full-read access' when the answer was served under "
                          "the reader's declared full-read grant.")
    profitability: Optional[Profitability] = Field(
        None, json_schema_extra=_optional,
        description="A customer's profitability and why an order lost money, when the "
                    "question asks it (optional: older clients ignore it).")
    list_total: Optional[int] = Field(
        None, json_schema_extra=_optional, ge=0,
        description="When the answer lists only the first of a longer list (the late "
                    "purchase orders): the whole list's size; the app offers 'show all' "
                    "(GET /api/late).")
    assistant_unavailable: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="Why the assistant could not work the question (its usage limit, its "
                    "sign-in, its time limit or an error), in words; the answer then shows "
                    "what the records read without it show. Null when it ran.")
    follow_ups: list[str] = Field(
        default_factory=list, max_length=3, json_schema_extra=_optional,
        description="Up to three questions to ask next, built only from this answer's own "
                    "records and what it could not confirm (optional: older clients ignore "
                    "it).")
    proposals: list[Proposal] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="Follow-up drafts and proposed updates built from the answer's gated "
                    "trail; never sent or applied.")
    attachments: list[AskAttachmentNote] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="The question's attachments: what was read and what was not, and why.")
    prepared: list[str] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="Changes the answer prepared (plx.prepare_write, plx.edit_document), "
                    "by id: each is done only after the person confirms it "
                    "(GET /api/prepared/{id}, then its confirm).")
    drafts: list[AskDraft] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="Emails and actions the question asked to have drafted; each is done "
                    "only from its preview with your explicit confirm.")
    charts: list["AskChart"] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="Charts the answer draws (any kind of operator_api.charts), each from the rows of one "
                    "query result the session read (never numbers the model wrote).")
    documents: list["AskDocument"] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="Files the answer made for you (plx.make_document): each kept for you "
                    "only, downloaded from its link; sent or saved only through a prepared "
                    "change you confirm.")
    instruction: Optional["InstructPart"] = Field(
        None, json_schema_extra=_optional,
        description="When the box was told to do something: its question, exact writes, "
                    "documents or proposed workflow (the drafts are in ``drafts``).")
    coverage: list["AnswerPart"] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="The question's parts the answer declared (plx.legs) and what read each "
                    "(Ask plan A3b-4): shown under the answer as what was read.")
    blocks: list["AnswerBlock"] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="The tables and record cards the host printed in the answer from its "
                    "query results (also printed at their place in direct_answer).")
    untraced: list[str] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="Figures, dates or record numbers in the answer that no result of its "
                    "own (nor the person's words) holds (Ask plan A2c).")
    working: list[str] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="Each figure the host computed for the answer, as 'expression = value, "
                    "from <the result>', so it can be checked by hand (Ask plan 16 M6).")
    check: Optional["AnswerCheck"] = Field(
        None, json_schema_extra=_optional,
        description="The second check of the answer against the database (Ask plan A4).")
    checked: Optional[AnswerChecked] = Field(
        None, json_schema_extra=_optional,
        description="The session's own check of the answer it showed early: checked against "
                    "what, and whether it held or was corrected (``ask_checking``).")
    inspect: Optional[AnswerInspect] = Field(
        None, json_schema_extra=_optional,
        description="The figures read again with no model call: second path, rows, period, "
                    "currency and figure trace (``ask_inspect``).")
    extras: Optional[AnswerExtras] = Field(
        None, json_schema_extra=_optional,
        description="Why and Options (a decision-shaped question) and Also found, printed "
                    "from the answer's own ledger (``ask_extras``).")
    asked: list[AskPersonEvent] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="The questions the session asked the person while it worked and what "
                    "they answered, in order (``plx.ask_person``).")
    clarify: Optional[Clarify] = Field(
        None, json_schema_extra=_optional,
        description="One question asked back because the answer turns on a choice the "
                    "question leaves open; nothing else is answered until it is picked.")
    cited_more: int = Field(0, ge=0, json_schema_extra=_optional, description="Results the "
                            "answer read past the ones listed in ``cited`` (counted, not listed).")
    presentation: Optional["TilePresentation"] = Field(
        None, json_schema_extra=_optional,
        description="A tile's answer only: how its card shows it, the model's choice bound "
                    "to its own results (``operator_api.tile_presentation``).")
    state_cards: list[AnswerStateCard] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="The purchase orders' lifecycles and production sections the answer read "
                    "(plx.po_lifecycle, plx.production), shown as their own cards in the "
                    "Cards view.")
    cited: Optional[list[CitedTable]] = Field(
        None, json_schema_extra=_optional,
        description="The simple Ask's sources: every result its session read. Present "
                    "(maybe empty) only on that path, whose answer page is the answer and "
                    "one collapsed 'Sources (n records)' line opening to these rows.")
    evidence: list[EvidenceItem] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="Exact original items (emails, Teams messages, SharePoint files, "
                    "calendar events, ERP records, web pages) read during this Ask turn, "
                    "with direct links to open each original in its source system.")
    sources_left_out: Optional[SourcesLeftOut] = Field(
        None, json_schema_extra=_optional,
        description="Files read that a system keeps for itself, counted and not listed as "
                    "sources (none when there were none).")
    definitions: list[MeasureCited] = Field(
        default_factory=list, description="The named measures the answer's figures rest "
        "on, once each: what each counts, its owner and its definition's version.")


# ---- ask (SSE) -------------------------------------------------------------------------

# the conversation the app sends with a question is carried whole (owner 11-23: no count or
# length limit); what the model is told of it is bounded by its window (``simple_ask``), said


class HistoryTurn(_Model):
    role: Literal["user", "assistant"]
    text: str


class AskAttachment(_Model):
    """A file or image attached to one question (``operating.ask_attachments``): read for that
    answer only; a Word, Excel or PowerPoint file is also kept as your own file (yours only),
    so the Ask can edit it and give you the edited copy. A file arrives by ``upload`` (the id
    ``POST /api/ask/files`` answered: streamed to disk, no size limit); ``data`` (base64 in the
    body, as every JSON body is held in memory) is for a small file a client sends inline."""
    name: str = Field(min_length=1, max_length=200)
    upload: Optional[str] = Field(None, pattern=r"^[0-9a-f]{32}$", json_schema_extra=_optional,
                                  description="The id of a file sent to POST /api/ask/files.")
    data: Optional[str] = Field(None, min_length=1, json_schema_extra=_optional,
                                description="The file's bytes, base64, in this body (a small "
                                            "file; a larger one goes to POST /api/ask/files).")

    @model_validator(mode="after")
    def _one_source(self) -> "AskAttachment":
        if (self.upload is None) == (self.data is None):
            raise ValueError("an attachment is sent by upload id or by data, one of them")
        return self


class AskUpload(_Model):
    """A file received by ``POST /api/ask/files``."""
    id: str = Field(pattern=r"^[0-9a-f]{32}$")
    name: str
    size: int
    digest: str


class AskAttachmentNote(_Model):
    """What the answer and the saved Ask say of an attachment: never its content."""
    name: str
    kind: Optional[Literal["pdf", "spreadsheet", "text", "image"]] = None
    size: int
    digest: str
    read: bool
    note: Optional[str] = Field(None, description="Why it was not read, or read in part.")
    file_id: Optional[str] = Field(None, pattern=r"^f_[0-9a-f]{24}$", json_schema_extra=_optional,
                                   description="The file as it arrived, kept as your own "
                                   "copy: GET /api/instruct/files/{file_id} (none: no copy "
                                   "was kept, e.g. viewing as someone).")


AskOptionalityMode = Literal["auto", "fast", "deep", "builder", "action"]
AskDisplayFormat = Literal["brief", "table", "chart", "cards", "timeline", "evidence"]


class AskOptionalityResolveRequest(_Model):
    text: str = Field(default="", max_length=4000)
    mode: Optional[AskOptionalityMode] = Field(None, json_schema_extra=_optional)
    display_format: Optional[AskDisplayFormat] = Field(None, json_schema_extra=_optional)
    sources: Optional[list[str]] = Field(None, json_schema_extra=_optional)
    skill_id: Optional[str] = Field(None, max_length=120, json_schema_extra=_optional)


class AskOptionalityResolution(_Model):
    input: str
    command: Optional[str] = None
    command_id: Optional[str] = None
    args: str
    mode: AskOptionalityMode
    deep: bool
    display_format: AskDisplayFormat
    sources: list[str]
    skill_id: Optional[str] = None
    expanded_prompt: str
    reader_authenticated: Optional[bool] = Field(None, json_schema_extra=_optional)


class AskOptionalityCatalog(_Model):
    modes: list[dict[str, Any]]
    commands: list[dict[str, Any]]
    display_formats: list[dict[str, Any]]
    mcp_sources: list[dict[str, Any]]
    departments: list[dict[str, Any]]
    skills: list[dict[str, Any]]
    template_kinds: list[dict[str, Any]]
    measures_count: int


class AskRequest(_Model):
    question: str = Field(min_length=1)
    conversation_id: Optional[str] = Field(None, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
    client_run: Optional[str] = Field(
        None, max_length=64, pattern=r"^[A-Za-z0-9_-]{8,64}$",
        description="The app's own id for this ask, so a Stop sent before the run is under "
                    "way still stops it when it starts (POST .../stop?client_run=).")
    history: list[HistoryTurn] = Field(default_factory=list)
    object_id: Optional[str] = Field(None, max_length=700,
                                     description="Ask about this record (object page).")
    source: Optional[str] = Field(None, max_length=4096,
                                  description="Ask about this document: the citation of a "
                                              "mail, attachment or file the person has open "
                                              "or picked; read for them as they may read it.")
    attachments: list[AskAttachment] = Field(
        default_factory=list,
        description="Files and images the person attached (PDF, .xlsx, .csv, .docx, .pptx, "
                    "text, PNG, JPEG, GIF, WebP): any number.")
    context: Optional["InstructContext"] = Field(
        None, json_schema_extra=_optional,
        description="The page the box was opened on (a meeting, an autopilot item, a page); "
                    "an email or file goes in ``source``, a record in ``object_id``.")
    ported: Optional[str] = Field(
        None, max_length=8000, json_schema_extra=_optional,
        description="What the person brought from the page they opened Ask on (a meeting's "
                    "details, a panel's summary, a focus): shown to the model as context "
                    "beside the question, never part of the question, its title or its "
                    "history.")
    mode: Optional[Literal["do", "ask", "auto", "fast", "deep", "builder", "action"]] = Field(
        None, json_schema_extra=_optional,
        description="Ask execution mode (auto, fast, deep, builder, action) or pick when the box "
                    "asked whether to do it or answer it (do, ask).")
    display_format: Optional[AskDisplayFormat] = Field(
        None, json_schema_extra=_optional,
        description="Preferred answer layout (brief, table, chart, cards, timeline, evidence).")
    skill: Optional[str] = Field(
        None, max_length=120, json_schema_extra=_optional,
        description="Optional playbook or skill id shaping how the question is researched.")
    focus: Optional[str] = Field(
        None, max_length=400, json_schema_extra=_optional,
        description="The department focus the person asked in (\"Focus on Finance (general "
                    "ledger, margins ...)\"): their own direction on where to look, given to the "
                    "model as an instruction. Page context goes in ``ported`` (data).")
    sources: Optional[list[str]] = Field(
        None, max_length=16, json_schema_extra=_optional,
        description="Optional list of MCP source scopes selected for this Ask.")
    instruction: Optional["InstructFollowUp"] = Field(
        None, json_schema_extra=_optional,
        description="An answer to the question an instruction asked, or the meetings to "
                    "use: continues that instruction.")
    clarified: Optional[ClarifyReply] = Field(
        None, json_schema_extra=_optional,
        description="An answer to the question an earlier answer asked back: continues "
                    "that question.")
    deep: bool = Field(
        False, json_schema_extra=_optional,
        description="Think it through: plan the reads, cross-check the key figures a "
                    "second way and answer with the evidence per part (slower).")

    @model_validator(mode="after")
    def _attachments_fit(self) -> "AskRequest":
        if self.clarified is not None and (self.instruction is not None
                                           or self.mode in ("do", "ask")):
            raise ValueError("An answer to a question asked back continues only that "
                             "question.")
        return self


class Candidate(_Model):
    object_id: str
    type: str
    label: str
    score: Optional[float] = None


class UnderstoodEntity(_Model):
    text: str
    resolved: Optional[ObjectRef] = None
    ambiguous: bool = False
    candidates: list[Candidate] = Field(default_factory=list)


class UnderstandingEvent(_Model):
    intent: Intent
    entities: list[UnderstoodEntity] = Field(default_factory=list)
    time_frame: Optional[str] = None
    rewrites: list[str] = Field(default_factory=list)


class StatusEvent(_Model):
    step: Literal["understanding", "searching", "reading", "checking", "answering"]
    message: str
    elapsed_ms: int
    ordinal: Optional[int] = Field(None, json_schema_extra=_optional,
                                   description="This step's number in its run, from 1 (the "
                                               "same words said again keep their number): a "
                                               "reader sent the steps again on reattach "
                                               "places each once. Set by the run "
                                               "(``ask_runs.AskRun.emit``).")


class SourcesEvent(_Model):
    sources: list[Source]


class TokenEvent(_Model):
    text: str
    whole: bool = Field(False, json_schema_extra=_optional,
                        description="True: ``text`` is the answer so far in full (as the "
                                    "answer gate passed it) and replaces what was shown; "
                                    "false: ``text`` is appended.")
    checking: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="Set when ``text`` is the answer the session has and is now checking: "
                    "what it checks it against (``ask_checking``); the answer's ``checked`` "
                    "says how the check ended.")


class VerdictEvent(_Model):
    """The answer's first line, sent the moment the answer gate accepts it (before the
    full answer): only what that decision passed, every citation decided for the reader."""
    text: str = Field(max_length=400)


class ChartsEvent(_Model):
    """Validated charts drawn from the answer's read results, sent as soon as ready
    (before the covering-read check finishes)."""
    charts: list["AskChart"] = Field(default_factory=list)


class DocumentsEvent(_Model):
    """The files the answer made so far, sent each time one is kept while it still works
    (a page shown as it lands, before the answer's words): the answer's own ``documents``
    as they stand, each file once at its latest version (``AskDocument.versions``)."""
    documents: list["AskDocument"] = Field(default_factory=list)


ASK_EVENTS: dict[str, type[_Model]] = {
    "understanding": UnderstandingEvent, "status": StatusEvent, "sources": SourcesEvent,
    "verdict": VerdictEvent, "charts": ChartsEvent, "documents": DocumentsEvent,
    "token": TokenEvent, "ask_person": AskPersonEvent, "answer": AnswerPayload,
    "error": ErrorBody}


# ---- events ------------------------------------------------------------------------------

class ReleaseEvent(_Model):
    """The API code serving this stream; a page from another release reloads itself."""
    release: str


class CycleEvent(_Model):
    """The served data moved to another refresh cycle. The mark is opaque, never content."""
    cycle: str


class MineEvent(_Model):
    """Something of this person's own changed; re-read the screens and kept reads that show it."""
    mine: int


class DoorEvent(_Model):
    """The session's door value. A different value means nothing kept under the old one may be drawn."""
    door: str


PAGE_EVENTS: dict[str, type[_Model]] = {
    "release": ReleaseEvent, "cycle": CycleEvent, "mine": MineEvent, "door": DoorEvent}


# ---- suggest ---------------------------------------------------------------------------

class Suggestion(_Model):
    object_id: str
    type: str
    label: str
    sublabel: Optional[str] = None
    match: Literal["exact", "prefix", "fuzzy"]
    score: float
    open_url: str
    same_as: list[str] = Field(default_factory=list, description="The other records this "
                               "reader's projection reads as this same record in another "
                               "system (a shared code or a verified same_record_as link). "
                               "A picker merges rows only on this or an identical id.")


class SuggestResponse(_Model):
    query: str
    suggestions: list[Suggestion]
    took_ms: int
    source: Literal["search_entities", "projection", "fixture", "business"]


# ---- home ------------------------------------------------------------------------------

class LatePo(_Model):
    object_id: str
    label: str
    supplier: Optional[str] = None
    due_date: Optional[str] = None
    days_late: Optional[int] = None
    open_lines: Optional[int] = None
    date_basis: Optional[str] = Field(None, description="Where due_date comes from: a date a "
                                      "system stated (requested, line expected, supplier promised); "
                                      "never one worked out from a lead time.")
    amount: Optional[Money] = Field(None, description="What is still to receive on the order "
                                    "(its open lines' own totals, prorated by the unreceived "
                                    "share), in their one currency, when this reader may open it. "
                                    "When amount_suspect is set it is the whole order's total "
                                    "instead, not what is still to receive.")
    amount_suspect: Optional[str] = Field(None, description="Why the amount is not the open value "
                                          "(shown as a check, never as fact).")
    reason: str
    confirmation: Optional[Literal["none_found", "found_unverified", "needs_check",
                                   "confirmed"]] = Field(
        None, json_schema_extra=_optional,
        description="none_found: no supplier confirmation is linked to any copy of the "
                    "order. found_unverified: one is linked, only as an unverified lead. "
                    "needs_check: a lead names a number another order also holds, so it "
                    "cannot be tied to this order. confirmed: a settled confirmation is "
                    "linked. Null: the list's entry does not say (the order's page decides "
                    "it).")
    stale: bool = Field(False, json_schema_extra=_optional, description="True for an order read "
                        "through the quiet filter: nothing recorded since its date (no receipt, "
                        "record change or message). A fact, never a verdict.")
    open_url: str
    sources: list[Source] = Field(default_factory=list)


class PoClosure(_Model):
    """Whether a person closed this purchase order in the Workbench (never in the source system),
    who, when and why, and what showed up after (it never reopens by itself)."""
    closed: bool
    reason: Optional[str] = None
    by: Optional[str] = None
    at: Optional[str] = None
    new_since: list[str] = Field(default_factory=list, json_schema_extra=_optional,
                                 description="Plain words for each new receipt or message "
                                             "after the close.")


class PoCloseRequest(_Model):
    handle: Optional[str] = Field(None, description="The order's handle (a late list row's "
                                  "first source), or its object_id instead.")
    object_id: Optional[str] = Field(None, description="The order's object id (its page).")
    reason: Optional[str] = Field(None, description="Why: received, cancelled, wrong data, or "
                                                    "your own words.")


class AtRisk(_Model):
    object_id: str
    label: str
    kind: str
    reason: str
    open_url: str
    sources: list[Source] = Field(default_factory=list)


class NeedsAttention(_Model):
    status: Literal["read", "not_configured", "unavailable"]
    late_pos: list[LatePo] = Field(default_factory=list)
    at_risk: list[AtRisk] = Field(default_factory=list)
    hidden: Optional[Hidden] = Field(None, description="Omitted when the source of the list "
                                                       "does not count what it hides.")
    as_of: Optional[str] = None
    late_total: Optional[int] = Field(
        None, json_schema_extra=_optional,
        description="Every late purchase order this reader may see; late_pos lists the "
                    "longest late of them.")
    stale_total: Optional[int] = Field(
        None, json_schema_extra=_optional,
        description="Of late_total, the orders with nothing recorded since their date (no "
                    "receipt, record change or message): a fact, inside late_total.")
    at_risk_total: Optional[int] = Field(
        None, json_schema_extra=_optional,
        description="Every open alert of the at-risk types this reader may read; at_risk "
                    "lists the first of them (more than listed: the rest are in Alerts).")
    refreshing: bool = Field(False, description="True while some checks' findings are of "
                                                "older data than the records now show: those "
                                                "are left out until the checks re-run on it.")
    checked_on: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="While refreshing: when the checks left out last ran (ISO time).")
    test_records_hidden: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="How many test or placeholder records were left out, in words "
                    "('2 test records hidden'); null for none.")


class PoDating(_Model):
    """What the late count can judge, beside it (the late list's own rows: BC pilot orders and
    orders closed here left out)."""
    open: int = Field(ge=0, description="Open purchase orders this reader may see.")
    undated: int = Field(ge=0, description="Of them, the ones nothing dates (no requested-by "
                         "date, no supplier date in a confirmation or mail): never counted "
                         "late or on time.")
    delivered: int = Field(ge=0, description="Of them, the ones whose mail says the goods "
                           "arrived with no receipt posted: never counted late.")
    status_unknown: int = Field(ge=0, description="Purchase orders no record settles as open "
                                "or closed (a Sage order Sage shows open, copies that "
                                "disagree): not in open, never late.")
    ship_only: int = Field(0, ge=0, description="Of the undated, the ones whose supplier's "
                           "mail states only a ship or ready date (never a due date).")
    words: str = Field("", description="The coverage in one sentence, as every page says it "
                       "(``page_sql.dating_words``): Home, the late list, the Weekly review.")


class LateBucket(_Model):
    id: str = Field(description="The date basis the orders are past (date_basis), 'stale' for "
                    "the quiet sub-count, or the id of a stated exclusion.")
    label: str
    count: int = Field(ge=0)
    kind: Literal["listed", "no_sign_of_life", "left_out"] = Field(
        description="listed: in the list's total and paged by it; no_sign_of_life: the quiet "
                    "ones (nothing recorded since the date), a sub-count of the listed and the "
                    "stale=true filter; left_out: counted and said, not listed by default.")
    note: Optional[str] = Field(None, json_schema_extra=_optional,
                                description="What a left-out group is, in the measure's words.")


class PanelAnswer(_Model):
    """A panel of a 12-08 screen answered by the Ask model as you (``operator_api.panel_answers``):
    what it asks, whether it was asked, and when. It is asked only when you ask
    (``POST /api/panels/{panel}/ask``: adding the panel, Ask, Ask again); otherwise the
    answer pinned for you is shown with its time."""
    panel: str = Field(description="The panel's id (the path of its Ask).")
    title: str
    question: str = Field(description="What the model is asked, in plain words.")
    status: Literal["not_asked", "asking", "ready", "failed", "unlisted"] = Field(
        description="not_asked: you have not asked it; asking: being worked out; ready: the "
                    "pinned answer is shown; failed: the run gave none (note says why); "
                    "unlisted: answered, but not as a list this panel can show (note says so; "
                    "the whole answer opens on Insights).")
    note: Optional[str] = Field(None, json_schema_extra=_optional,
                                description="What to say on the panel, in plain words.")
    asked_at: Optional[str] = Field(None, json_schema_extra=_optional,
                                    description="When the pinned answer was worked out (ISO).")
    as_of: Optional[str] = Field(None, json_schema_extra=_optional,
                                 description="The data the pinned answer read was as of (ISO).")
    left_out: list[str] = Field(default_factory=list, json_schema_extra=_optional,
                                description="Rows of the answer this screen could not match to "
                                            "a record, in the answer's own words (Team: a name no "
                                            "person on the page carries, or more than one does; "
                                            "late purchase orders: a number no order you may "
                                            "open matches).")
    matched_many: list[str] = Field(default_factory=list, json_schema_extra=_optional,
                                    description="Late purchase orders whose number matched "
                                                "more than one order: not linked to any of them.")


class LateList(_Model):
    """Every late purchase order this reader may see, a page at a time, longest late first
    (Home and the late-list answer show the first ones; "show all" pages the rest)."""
    total: int = Field(ge=0)
    offset: int = Field(ge=0)
    items: list[LatePo] = Field(default_factory=list)
    more: bool = False
    next_offset: int = Field(0, ge=0, description="Where the next page starts: past every "
                             "order this page read, shown or left out (stable paging).")
    buckets: list[LateBucket] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="Every group the orders past their date fall into, read with the total in "
                    "one transaction: the listed groups add up to total, the quiet sub-count is "
                    "stale_total (inside total), and what the measure leaves out by default is "
                    "counted.")
    stale_total: Optional[int] = Field(
        None, json_schema_extra=_optional,
        description="Of total, how many have nothing recorded since their date (no receipt, "
                    "record change or message; listed alone with stale=true): a fact, never a "
                    "verdict and never taken out of total.")
    dating: Optional[PoDating] = Field(
        None, json_schema_extra=_optional,
        description="The first page's coverage: how many open orders the late count can "
                    "judge at all (null on later pages and the stale group).")
    as_of: Optional[str] = None
    stale_since: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="Set when the server could not read this page in time and serves the "
                    "last page it read for this same reader: when that page was read "
                    "(ISO). It is refreshed in the background.")
    reading: bool = _reading()
    answer: Optional[PanelAnswer] = Field(
        None, json_schema_extra=_optional,
        description="The model's answer this list is (the late purchase orders panel): "
                    "its rows are the orders the model judged really late and worth chasing, "
                    "each with its reason; nothing is listed until you ask it.")


class RecentQuestion(_Model):
    question: str
    asked_at: str
    answer_id: Optional[str] = None
    conversation_id: Optional[str] = None


class Home(_Model):
    greeting_name: str
    examples: list[str]
    needs_attention: NeedsAttention
    recent_questions: list[RecentQuestion]
    freshness: Freshness
    stale_since: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="Set when the server could not read this page in time and serves the "
                    "last page it read for this same reader instead: when that page was "
                    "read (ISO). It is refreshed in the background.")
    reading: bool = _reading()


class HomeNeedLink(_Model):
    """A canonical record link surfaced on a Home Needs-you item."""
    label: str
    href: str


class WhoRole(_Model):
    """One RACI letter of an activity: the role cell as the matrix writes it and who holds it."""
    letter: Literal["R", "A", "C", "I"]
    role: str
    people: list[str] = Field(default_factory=list, description="The people the cell names "
                              "(matched by the model to the org chart, or set by a person).")
    unknown: Optional[str] = Field(None, description="Why nobody is named: the matrix leaves it "
                                   "Open or marks it ?, or no one holds it.")


class WhoActivity(_Model):
    """The company's RACI activity an item is about (``operating.org_raci``): who does it,
    decides it, is asked and is told, with the matrix's status and source."""
    key: str
    area: str
    screen: str
    action: str
    status: str = Field(description="The matrix's own status: Stated, Confirmed, Proposed, "
                                    "Open (or blank).")
    source: str = Field("", description="Where the matrix's author took the row from.")
    document: str
    version: int
    as_of: str
    roles: list[WhoRole] = Field(default_factory=list)
    line: str = Field(description="One line: 'R: IQC Technician (name); A: ...; per the "
                                  "company's RACI matrix, Stated'.")


class WhoHolder(_Model):
    """A person a role cell names, and how: matched by the model (``model``, ``carried`` from
    an earlier version) with its why, or set by a person (``person``: who, from what source)."""
    key: Optional[str] = None
    name: str
    basis: Literal["model", "carried", "person"]
    why: str
    by: str = ""


class WhoCell(_Model):
    text: str
    people: list[WhoHolder] = Field(default_factory=list)
    unknown: Optional[str] = None
    unsettled: bool = Field(False, description="The matrix itself leaves it open (an Open row, "
                                               "a cell marked ?): never matched to anyone.")
    edited: Optional[dict[str, Any]] = None


class WhoEdit(_Model):
    id: int
    field: Optional[str] = None
    before: Optional[str] = None
    after: Any = None
    author: str
    source: str
    at: str
    applied: bool = True
    overtaken: Optional[str] = None


class WhoRow(_Model):
    key: str
    row_no: int
    area: str
    screen: str
    action: str
    status: str
    source: str
    notes: str
    R: WhoCell
    A: WhoCell
    C: WhoCell
    I: WhoCell
    edits: list[WhoEdit] = Field(default_factory=list)


class WhoArea(_Model):
    area: str
    rows: list[WhoRow] = Field(default_factory=list)


class WhoQuestion(_Model):
    """What the matrix leaves open, to ask its author (an Open row, a "?", R or A not stated)."""
    key: str
    area: str
    screen: str
    action: str
    status: str
    notes: str
    why: str


class WhoDoesWhat(_Model):
    """The Team page's "Who does what": the company's RACI matrix by area with the people in
    each role, its status and source, the edits people made and the open questions."""
    state: Literal["ready", "not_loaded", "unavailable"]
    said: Optional[str] = None
    document: Optional[str] = None
    as_of: Optional[str] = None
    version: Optional[int] = None
    loaded_at: Optional[str] = None
    loaded_by: Optional[str] = None
    edits: int = 0
    meaning: dict[str, str] = Field(default_factory=dict)
    areas: list[WhoArea] = Field(default_factory=list)
    questions: list[WhoQuestion] = Field(default_factory=list)
    can_edit: bool = Field(False, description="Whether this reader may edit the matrix (full "
                                              "readers and the named editors).")
    level: Literal["full", "summary"] = Field(
        "full", description="full: the whole matrix (leadership and its editors); summary: "
                            "who does (R) and decides (A) each activity and its status, every "
                            "other staff member (owner 12-17).")


class WhoEditRequest(_Model):
    """One edit: a row's R, A, C, I, status or notes (``row_key``, ``field``, ``value``), or who
    holds a role cell (``cell``, ``people``: directory ids, empty for nobody); ``source`` says
    where it comes from."""
    source: str = Field(min_length=1, max_length=500)
    row_key: Optional[str] = Field(None, max_length=40)
    field: Optional[Literal["r", "a", "c", "i", "status", "notes"]] = None
    value: Optional[str] = Field(None, max_length=2000)
    cell: Optional[str] = Field(None, max_length=500)
    people: Optional[list[str]] = Field(None, max_length=60)


class WhoEditDone(_Model):
    ok: bool
    edit: int


def who_activity(got: Optional[Mapping[str, Any]]) -> Optional["WhoActivity"]:
    """``org_raci.Matrix.who`` as the API's model (None: no such activity)."""
    if not got:
        return None
    roles = [WhoRole(letter=letter, role=cell["text"],
                     people=[str(h.get("name") or "") for h in cell.get("people") or ()],
                     unknown=cell.get("unknown"))
             for letter in ("R", "A", "C", "I") for cell in [got.get(letter) or {}]
             if cell.get("text")]
    return WhoActivity(key=got["key"], area=got["area"], screen=got["screen"],
                       action=got["action"], status=got["status"], source=got.get("source") or "",
                       document=got["document"], version=int(got["version"]),
                       as_of=got["as_of"], roles=roles, line=got["line"])


class HomeNeedItem(_Model):
    """One thing that needs this person in Home's unified Needs-you list. Every field is typed
    data from its source: due date, last activity, quiet state, and cited amount."""
    id: str
    kind: Literal["reply", "approve", "question", "task", "waiting", "alert", "late_po",
                  "routine", "feedback", "gap"]
    source: Literal["mail", "teams", "mc", "planner", "alerts", "pos", "feedback", "gaps",
                    "system", "projects"]
    source_label: str
    title: str
    line: str = Field(description="What needs doing next, in plain words.")
    person: Optional[str] = Field(None, description="Who it is from or who it waits on, when known.")
    basis_at: Optional[str] = Field(None, description="When the fact it rests on last moved (ISO).")
    due_at: Optional[str] = None
    state: Literal["open", "unverified", "uncertain"] = "open"
    still_open: bool = Field(False, description="Nothing has happened on it since it was due.")
    draft_ready: bool = False
    action: Literal["reply", "approve", "answer", "do", "decide", "check", "close"]
    action_label: str
    when: Optional[Literal["now", "today", "soon", "later", "unstated"]] = Field(
        None, description="How soon it needs the person, in the model's word "
                          "(operating.needs_judgement.WHEN); Home groups by it.")
    when_label: Optional[str] = Field(None, description="The when, as Home's group heading.")
    href: str = Field(description="Where the item opens in the app.")
    matter_id: Optional[str] = Field(None, description="Its Assist matter id when it is one.")
    quote: Optional[str] = Field(None, description="The message or quote the matter rests on.")
    ask: Optional[str] = Field(None, description="The question only this person can answer, "
                                                 "when one is prepared.")
    body: Optional[str] = Field(None, description="The prepared draft, when one is ready.")
    to: list[str] = Field(default_factory=list, description="The prepared draft's recipients.")
    next_act: Optional[str] = Field(None, description="The matter's typed next act.")
    plan_status: Optional[str] = None
    verified_at: Optional[str] = None
    object_id: Optional[str] = None
    object_type: Optional[str] = None
    amount: Optional[Money] = Field(None, description="A cited amount this reader may open; "
                                                      "never a suspect total.")
    days_late: Optional[int] = Field(None, ge=0)
    event_type: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="Typed alert or trigger event type when known (e.g. price_below_cost, "
                    "customer_price_drop, lot_on_hold, qc_hold).")
    alert_kind: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="Typed alert kind from operating/alert_kinds.json when known.")
    section: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="Compact Home section this item groups into (financials or holds), if any.")
    badge: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="Short typed badge for the item inside a grouped section (e.g. QC hold, "
                    "Batch hold, Below cost, Verify unit cost).")
    facts: list[str] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="Concrete structured facts for this item (affected orders, customers, reasons).")
    links: list[HomeNeedLink] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="Canonical record links (/object/<Type>/<id>) associated with this item.")
    rank: int = Field(ge=1, description="Its place in the unified list, 1 first.")
    rank_reasons: list[str] = Field(default_factory=list, description="Why it is there, in words.")
    group: Optional[Literal["now", "waiting", "later", "older", "recurring"]] = Field(
        None, json_schema_extra=_optional,
        description="Where an Assist matter sits (operating.needs_rank): now, waiting (a nudge is "
                    "due), later (not due yet), older (maybe done) or recurring (recurring tasks "
                    "and notices); none for other sources.")
    score: Optional[float] = Field(
        None, json_schema_extra=_optional,
        description="The learned weight a matter in 'now' is ranked by (needs_rank.place).")
    who: Optional[WhoActivity] = Field(
        None, json_schema_extra=_optional,
        description="The company RACI activity the model matched this item to: who does it, "
                    "who decides, who is asked and who should know (operating.org_raci).")


class HomeNeedFacet(_Model):
    """One filter choice and how many items of the unified list match it."""
    value: str
    label: str
    count: int = Field(ge=0)


class HomeNeedPart(_Model):
    """One source's reading state behind the unified list: a source off, stale or unreadable
    is reported honestly, never shown as an empty list."""
    source: str
    label: str
    status: Literal["ok", "partial", "cut", "stale", "unknown", "not_run", "off", "failed"]
    note: Optional[str] = None
    total: Optional[int] = Field(None, ge=0)
    as_of: Optional[str] = None
    horizon_days: Optional[float] = Field(
        None, json_schema_extra=_optional,
        description="Work part only: the reader's learned horizon (needs_rank.profile).")
    horizon_basis: Optional[str] = Field(None, json_schema_extra=_optional)


class HomeNeeds(_Model):
    """Home's unified Needs-you read: Assist matters, alerts, late POs, and (for the owner)
    new feedback and undefined gap alerts, merged and ranked server-side. Items older than
    ``older_after_days`` fold into ``older_items`` rather than being dropped."""
    status: Literal["ok", "partial", "cut", "stale", "unknown", "not_run", "off", "failed"]
    why: Optional[str] = Field(None, description="Why the status is not ok, in plain words.")
    total: int = Field(ge=0, description="Count of current items in the main list.")
    items: list[HomeNeedItem] = Field(default_factory=list, description="The current main list.")
    older_total: int = Field(ge=0, description="Count of items in the collapsed older group.")
    older_items: list[HomeNeedItem] = Field(
        default_factory=list,
        description="Items older than older_after_days, folded away rather than dropped.",
    )
    older_after_days: int = Field(ge=1, description="Age threshold in days for the older fold of "
                                                     "alerts and late orders (matters fold by the "
                                                     "person's own horizon_days).")
    horizon_days: Optional[float] = Field(
        None, json_schema_extra=_optional,
        description="The time within which this person does 90% of what they act on, learned from "
                    "their own replies (needs_rank.profile); a matter quiet for longer folds into "
                    "older_items as maybe done.")
    horizon_basis: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="own: learned from the person's acted asks; everyone: too few of their own, "
                    "measured over everyone's; none: no horizon on record.")
    recurring_total: int = Field(0, ge=0, description="Count of recurring task items.")
    recurring_items: list[HomeNeedItem] = Field(
        default_factory=list,
        description="Recurring tasks (a title repeating on different dates) and notices (an ask "
                    "sent by an app or as bulk mail), kept out of the main list, never dropped.")
    later_total: int = Field(
        0, ge=0, description="Waits whose nudge is not due yet and tasks due beyond the horizon.")
    later_items: list[HomeNeedItem] = Field(
        default_factory=list, description="Not due yet: waits before their nudge, tasks and "
                                          "promises due further ahead than the horizon; soonest first.")
    sources: list[HomeNeedFacet] = Field(default_factory=list)
    kinds: list[HomeNeedFacet] = Field(default_factory=list)
    people: list[HomeNeedFacet] = Field(default_factory=list)
    parts: list[HomeNeedPart] = Field(default_factory=list)
    as_of: Optional[str] = None
    stale_since: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="Set when the server serves the last page it read for this reader while "
                    "refreshing in the background (ISO).")
    reading: bool = _reading()


class HomeItemStateRequest(_Model):
    """Universal per-reader Home item state update (close/dismiss, snooze, or restore)."""
    item_id: str = Field(min_length=1, max_length=500)
    state: Literal["closed", "snoozed", "open"]
    until: Optional[str] = Field(
        None, max_length=64,
        description="ISO timestamp when a snoozed item returns (defaults to +24h).")
    reason: Optional[str] = Field(None, max_length=300)
    matter_id: Optional[str] = Field(None, max_length=120)


class HomeItemStateResponse(_Model):
    """Result of a universal Home item state update."""
    item_id: str
    state: Literal["closed", "snoozed", "open"]
    until: Optional[str] = None
    at: str
    propagated: bool = False


class SupplierLate(_Model):
    supplier: str
    late: int = Field(ge=1)


class Sidebar(_Model):
    """The sidebar's numbers on every page, small and kept per reader (never Home's lists):
    how many late purchase orders this reader may see and the suppliers with the most."""
    late_total: Optional[int] = Field(
        None, json_schema_extra=_optional,
        description="Every late purchase order this reader may see; null when it could not "
                    "be read now (never 0 for unknown).")
    late_suppliers: list[SupplierLate] = Field(
        default_factory=list, description="The suppliers with the most late purchase "
                                          "orders, most first (the first few only).")
    supplier_total: int = Field(0, ge=0, description="How many suppliers have a late "
                                                     "purchase order.")
    partial: bool = Field(False, description="The supplier counts are of the longest late "
                                             "orders only, not every one.")
    recent_questions: list[RecentQuestion] = Field(default_factory=list)
    freshness: Freshness = Field(default_factory=lambda: Freshness())
    stale_since: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="Set when the server serves the last numbers it read for this same "
                    "reader: when they were read (ISO). Refreshed in the background.")
    home_decisions: Optional[int] = Field(
        None, json_schema_extra=_optional,
        description="Count of Home Needs-you decisions when already warm in memory (null if unread).")
    reading: bool = _reading()


# ---- object page -----------------------------------------------------------------------

class Money(_Model):
    amount: str = Field(pattern=r"^-?\d+(\.\d+)?$", description="Decimal string.")
    currency: str


# ---- business record pages (the account page, the order pages) -------------------------

class BizCell(_Model):
    """One value as a page shows it: text, a day, a quantity or money; ``hidden`` when the
    reader may not read it (never shown as empty or zero)."""
    text: Optional[str] = None
    day: Optional[str] = None
    number: Optional[str] = None
    money: Optional[Money] = None
    href: Optional[str] = None
    hidden: bool = False
    why: Optional[str] = Field(None, description="Why the value reads as it does, in words (a "
                                                 "status's reason, a pilot order).")


class BizFact(_Model):
    label: str
    value: BizCell


class BizTable(_Model):
    """A section of a record page: a titled table. ``total``: how many rows the section
    has in all (rows may show fewer); ``note``: one plain sentence under it."""
    key: str
    title: str
    columns: list[str]
    rows: list[list[BizCell]]
    total: Optional[int] = None
    note: Optional[str] = None


class RecordFilter(_Model):
    """One filter of a Records list: its choices (value '' is "all"), as the data holds them."""
    key: str
    label: str
    options: list["RecordFilterOption"]


class RecordFilterOption(_Model):
    value: str
    label: str
    count: Optional[int] = None


class RecordList(_Model):
    """One Records list (``/api/records/list``): a page of rows with record links, the
    filters it offers and how many rows match them; ``more`` when rows follow."""
    view: str
    title: str
    table: BizTable
    column_keys: list[str] = Field(description="Each column's key, to sort by.")
    sort: str
    direction: Literal["asc", "desc"]
    searchable: bool
    filters: list[RecordFilter]
    total: int
    offset: int
    more: bool
    next_offset: int
    as_of: Optional[str] = None


class RecordView(_Model):
    """One list Records offers (``/api/records/views``)."""
    view: str
    title: str


class RecordViews(_Model):
    """Every list Records offers, one per business view the reader's door serves."""
    views: list[RecordView]


class BizPage(_Model):
    """A customer, chain or supplier account page, or a PO / sales order page: every number
    from the business tables through the reader's door, in one read."""
    kind: Literal["customer", "chain", "supplier", "purchase_order", "sales_order", "product",
                  "batch", "supplier_invoice"]
    title: str
    subtitle: Optional[str] = None
    facts: list[BizFact]
    sections: list[BizTable]
    sources: str
    as_of: Optional[str] = None
    took_ms: int


class CostLine(_Model):
    label: str = Field(description="The item, e.g. 'item FG-9 (Tube 50 ml)'.")
    quantity: Optional[str] = None
    unit: Optional[str] = None
    revenue: Optional[Money] = None
    booked_cost: Optional[Money] = None
    margin: Optional[Money] = None
    unit_price: Optional[str] = Field(None, description="Revenue per unit, decimal string.")
    unit_cost: Optional[str] = Field(None, description="Booked cost per unit, decimal string.")
    share_of_cost_pct: Optional[str] = None
    sources: list[Source] = Field(default_factory=list)


class CostSource(_Model):
    kind: Literal["item_ledger", "sage_cost_of_sales", "credit_memo", "return",
                  "material_po", "quote"]
    label: str
    detail: Optional[str] = None
    amount: Optional[Money] = None
    per_unit: Optional[str] = Field(None, description="e.g. '$16.00 CAD/PCS goods cost'.")
    sources: list[Source] = Field(default_factory=list)


class CostBreakdown(_Model):
    order: ObjectRef
    date: Optional[str] = None
    revenue: Optional[Money] = None
    booked_cost: Optional[Money] = None
    margin: Optional[Money] = None
    margin_pct: Optional[str] = None
    lines: list[CostLine] = Field(default_factory=list)
    cost_sources: list[CostSource] = Field(default_factory=list)
    drivers: list[str] = Field(default_factory=list)
    why: list[str] = Field(default_factory=list, json_schema_extra=_optional,
                           description="The margin's why in one or two plain sentences, "
                                       "e.g. 'Item cost rose 36.4% (1.59 → 2.17 CAD/PCS) "
                                       "while the price was unchanged: −69.00 CAD against "
                                       "<order> (<date>).'; each a driver's own figures.")
    gaps: list[NotFound] = Field(default_factory=list)


class OrderMargin(_Model):
    order: ObjectRef
    date: Optional[str] = None
    revenue: Optional[Money] = None
    booked_cost: Optional[Money] = None
    margin: Optional[Money] = None
    margin_pct: Optional[str] = None
    gap: Optional[str] = Field(None, description="Why no margin is stated, in words.")
    gap_code: Optional[str] = Field(None, json_schema_extra=_optional,
                                    description="The first reason's code, e.g. "
                                                "COST_NOT_VALUED (BC holds no valid cost).")


class ProductMargin(_Model):
    """One item's margin over the customer's checked order lines of the period."""
    item: str = Field(description="The item, e.g. 'item FG-9 (Tube 50 ml)'.")
    quantity: str
    unit: Optional[str] = None
    revenue: Optional[Money] = None
    booked_cost: Optional[Money] = None
    margin: Optional[Money] = None
    margin_pct: Optional[str] = None
    orders: int = Field(ge=0, description="Checked orders carrying the item.")
    unit_cost_range: Optional[str] = Field(None, description="Lowest to highest booked unit "
                                                             "cost over those orders.")
    complete: bool = Field(description="False: an invoiced order without a checked margin "
                                       "carries the item, or not every order was read; the "
                                       "figures cover the checked orders only.")
    sources: list[Source] = Field(default_factory=list)


class ProfitDriver(_Model):
    """One reason a customer's margin is what it is, over its checked orders only."""
    kind: Literal["losing_orders", "low_margin_item", "credit", "discount", "freight"]
    text: str = Field(description="The reason in one plain sentence; every figure in it is "
                                  "``amount`` or a checked order's own.")
    established: bool = Field(description="False: not established from the records (the "
                                          "text says so and ``where_it_would_live`` where "
                                          "it would be read); no figure is stated.")
    amount: Optional[Money] = Field(None, description="Its effect on the margin, signed.")
    where_it_would_live: Optional[str] = None
    sources: list[Source] = Field(default_factory=list, description="The cited records "
                                                                    "this reader may open.")


class Profitability(_Model):
    customer: ObjectRef
    period_start: str
    period_end: str
    period: str = Field(description="The period in words, e.g. 'the last 12 months'.")
    revenue: Optional[Money] = None
    booked_cost: Optional[Money] = None
    margin: Optional[Money] = None
    margin_pct: Optional[str] = None
    orders_in_period: int = Field(ge=0)
    orders_counted: int = Field(ge=0, description="Orders whose margin is complete; the "
                                                  "totals cover these only.")
    withheld_orders: int = Field(0, ge=0, description="Orders whose figures you may not "
                                                      "read: a count only, never named.")
    orders_read: int = Field(0, ge=0, description="Orders read; fewer than orders_in_period "
                                                  "means no customer total is stated.")
    orders_in_period_exact: bool = Field(True, description="False: orders_in_period is a "
                                                           "lower bound.")
    period_basis: Optional[str] = Field(None, description="How an order counts in the "
                                                          "period.")
    ranking: Optional[str] = Field(None, description="What the ranking covers, e.g. "
                                                     "'partial: worst of the 60 most recent "
                                                     "orders; 214 more in the period not "
                                                     "read'.")
    margin_basis: str = Field("on item cost only", description="What every margin here "
                              "covers: item ledger cost only (BC books no labour or "
                              "overhead).")
    margin_note: Optional[str] = Field(None, description="The plain line saying what the "
                                       "margin basis leaves out.")
    verdict: Optional[Literal["profitable", "not_profitable"]] = Field(
        None, description="Stated only when every invoiced order of the period has a "
                          "checked margin; null otherwise.")
    orders_excluded: int = Field(0, ge=0, description="Orders of the period not yet "
                                                      "invoiced: excluded, never blocking.")
    orders: list[OrderMargin] = Field(default_factory=list, description="Worst margin first.")
    orders_more: int = Field(0, ge=0, description="Orders read but not listed (the list "
                                                  "stops at 30).")
    products: list[ProductMargin] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="Margin per item over the checked orders, worst first.")
    breakdown: Optional[CostBreakdown] = None
    drivers: list[ProfitDriver] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="Why the customer makes or loses money (losing orders, low-margin items, "
                    "credits; discounts and freight said as not established), over the "
                    "checked orders only, one currency each.")
    next_action: Optional[NextAction] = Field(None, description="A suggested next step "
                                                                "from the facts only.")
    test_records_hidden: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="How many test or placeholder records were left out, in words "
                    "('2 test records hidden'); null for none.")


class ObjectStatus(_Model):
    state: str
    text: str
    sources: list[Source] = Field(default_factory=list)


class TimelineEvent(_Model):
    at: Optional[str] = None
    system: System
    title: str
    summary: Optional[str] = None
    source: Optional[Source] = None
    own: Optional[bool] = Field(None, json_schema_extra=_optional,
                                description="False: an event of a linked record shown beside "
                                "the record (its title names that record), never the record's "
                                "own last change; true or absent: the record's own.")


class LinkedItem(_Model):
    kind: Literal["email", "teams", "document", "record", "task"]
    label: str
    at: Optional[str] = None
    source: Source
    basis: Optional[str] = Field(None, json_schema_extra=_optional, description=(
        "Why it is here: what ties it to the record (a firm link, or a mention with a "
        "second fact), or, for a possible one, why it is not confirmed "
        "(operating/record_evidence.py)."))
    system_mail: bool = Field(False, json_schema_extra=_optional, description=(
        "Sent by the mail system or an app (a delivery report, a system's notice), never "
        "a person's message: shown with the record's documents, not its conversations."))


class LinkRef(ObjectRef):
    tier: Optional[str] = Field(None, description="How firmly the link holds: verified, "
                                                  "lead (a machine-read reference, e.g. a "
                                                  "mail naming the order), ...")
    evidence: list[Source] = Field(default_factory=list, description=(
        "The records and messages the link was read from that this reader may open, mail "
        "and documents first; one the reader may not open is left out."))
    content: Optional[str] = Field(None, json_schema_extra=_optional, description=(
        "The key of the content the record holds (a file's bytes, a mail message's own id): "
        "records of one key are the same file or message in two places, listed once."))
    possible: bool = Field(False, json_schema_extra=_optional, description="Reached only through a lead or disputed "
                                              "link (possibly related): a suggested link, "
                                              "never in the group's count.")


class LinkGroup(_Model):
    link_type: str = Field(description="The schema's link type, e.g. SalesInvoice.bills.")
    direction: Literal["forward", "reverse"]
    name: str = Field(description="The link's navigation name on this record's type "
                                  "(the schema's name forward, reverse_name in reverse).")
    words: str = Field(description="The navigation name in plain words, e.g. 'Invoices'.")
    type: str = Field(description="The type of the records at the link's other end.")
    type_label: Optional[str] = Field(None, json_schema_extra=_optional, description=(
        "That type's business name where the schema declares one (a raw Portal, FileMaker "
        "or Sage table, e.g. 'AR invoice entry'); absent for curated types."))
    role: Literal["customer", "fulfilment", "same_record", "related"] = Field(
        description="Where the page shows the group: the order's customer, its shipments "
                    "and invoices, the same record in another system, or other links.")
    count: Optional[int] = Field(None, description="How many records solid links reach as "
                                                   "this reader reads it (possible ones "
                                                   "never counted); null when not counted.")
    possible: int = Field(0, json_schema_extra=_optional, description="How many more records only lead or disputed "
                                         "links reach (possibly related), never in "
                                         "``count``; the first of them are in ``records`` "
                                         "marked ``possible``.")
    records: list[LinkRef] = Field(default_factory=list)


class Person(_Model):
    name: str
    role: str = Field(description="What they did on the records: owner, approver, sender...")
    organisation: Optional[str] = None
    sources: list[Source] = Field(default_factory=list)


class LandedCostLine(_Model):
    label: str
    amount: Money
    sources: list[Source] = Field(default_factory=list)


class LandedCost(_Model):
    status: Literal["computed", "partial", "not_established"]
    total: Optional[Money] = None
    per_unit: Optional[Money] = None
    lines: list[LandedCostLine] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)


class LateLine(_Model):
    line: str
    item: Optional[str] = None
    quantity: Optional[str] = None
    due_date: Optional[str] = None
    days_late: Optional[int] = None
    sources: list[Source] = Field(default_factory=list)


class CustomerAmount(_Model):
    """A customer's total over a period, in one currency, from its own cited records."""
    label: str = Field(description="What is summed, e.g. 'Invoiced (excluding tax)'.")
    period: str = Field(description="e.g. 'last 12 months (since 2025-11-01)'.")
    money: Money
    count: int = Field(ge=0, description="The records summed.")
    system: System
    sources: list[Source] = Field(default_factory=list)


class OrderRow(_Model):
    object_id: str
    label: str
    open_url: str
    date: Optional[str] = None
    status: Optional[str] = None
    amount: Optional[Money] = None
    amount_note: Optional[str] = Field(
        None, description="How the amount was read when it is not the order's own total "
                          "('from its invoices, before tax', 'from its lines'), or why there "
                          "is none ('value not recorded', 'not shown to you'). A header "
                          "total of 0 is never shown as the order's value.")
    sources: list[Source] = Field(default_factory=list)


class CustomerSummary(_Model):
    """What a customer's own record links to, read as the reader: revenue per period and
    currency, open and recent orders, contacts where captured, and its copies in other
    systems; each figure with its sources. What could not be established is named."""
    revenue: list[CustomerAmount] = Field(default_factory=list)
    orders_total: Optional[int] = Field(None, description="Every order linked to the "
                                        "record, counted over the whole set.")
    orders_at_least: Optional[int] = Field(
        None, description="When the total could not be counted: the orders read, at least "
                          "this many (shown as 'n+'); never a capped count stated as exact.")
    open_orders: Optional[int] = None
    open_list: list[OrderRow] = Field(default_factory=list)
    recent_orders: list[OrderRow] = Field(default_factory=list)
    contacts: list[Person] = Field(default_factory=list, description="The people who "
                                   "wrote from this customer's mail, as its own record and "
                                   "its confirmed copies link them; never another record's.")
    also_in: list[ObjectRef] = Field(default_factory=list,
                                     description="The same customer's record in another "
                                                 "system, as the projection links them.")
    same_name: list[ObjectRef] = Field(
        default_factory=list, description="Other customers of the same name this reader "
                                          "may see (copies of this one left out).")
    not_established: list[str] = Field(default_factory=list)


class SupplierSummary(_Model):
    """A supplier account's own counts, read over every row of it as the reader reads it
    (never the few records its page happens to list): its purchase orders and the newest
    message the mail view ties to it. What could not be read is named."""
    orders_total: Optional[int] = Field(None, description="Purchase orders placed with the "
                                        "account (measure purchase_orders_placed: drafts "
                                        "apart), counted over the whole set.")
    drafts: Optional[int] = Field(None, description="Draft purchase orders of the account.")
    pilot: Optional[int] = Field(None, description="Business Central pilot purchase orders "
                                 "placed with the account: real orders, counted inside "
                                 "orders_total (never added to it) and said here.")
    last_order: Optional[str] = Field(None, description="The newest order date of its POs.")
    last_message: Optional[LinkedItem] = Field(
        None, description="The newest message the mail view names this supplier in "
                          "(emails.suppliers) that this reader may read.")
    not_established: list[str] = Field(default_factory=list)


# ---- proposals (drafts and proposed updates; nothing is ever sent or written) -----------

ProposalKind = Literal["vendor_chase", "customer_heads_up", "record_update"]


class DraftFigure(_Model):
    """One figure a proposal states (a PO number, a date, a line's quantity, a contact) and
    the record or message it was read from; every one passed this reader's gate."""
    label: str
    value: str
    source: Optional[Source] = Field(None, description="Null only for the record's own "
                                                       "label, which the page states.")


class ProposedChange(_Model):
    """A record field the evidence shows is out of date: before, after and why. The person
    applies it in the system named; the Workbench writes nothing."""
    system: System
    record: str = Field(description="The record to change, e.g. 'PO 90412'.")
    field: str = Field(description="The field, in words, e.g. 'Expected receipt date'.")
    before: str
    after: str
    before_source: Source
    evidence: Source = Field(description="The message or document that states the new "
                                         "value.")
    why: str


class Proposal(_Model):
    """A follow-up draft (email text the person edits, copies or opens in their own mail
    client) or a proposed record update. Never sent and never applied by the Workbench."""
    id: str
    kind: ProposalKind
    title: str
    subject: ObjectRef
    to: Optional[str] = Field(None, description="The recipient's address, only when a "
                                                "cited source this reader may open states it "
                                                "and the people directory clears it; null "
                                                "when unknown.")
    to_name: Optional[str] = None
    contact_note: Optional[str] = Field(None, description="Where the address was found, or "
                                                          "that no contact was found.")
    email_subject: Optional[str] = None
    body: Optional[str] = Field(None, description="The draft text; every date and figure in "
                                                  "it is one of ``figures``.")
    change: Optional[ProposedChange] = None
    figures: list[DraftFigure] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list, description="What the draft could not "
                                                                 "state from the records, in "
                                                                 "words.")
    sent: Literal[False] = Field(False, description="Always false: the Workbench never "
                                                    "sends or writes; the person does.")


class KnownRecord(_Model):
    """A customer, supplier or item a person corresponds about: how many of their messages
    the reader may read name it."""
    object_id: str
    label: str
    url: str
    messages: int


class PersonKnows(_Model):
    """Who knows what (``plx.aggregate`` mode ``who_knows``): what one person of ours
    corresponds about most, counted over the messages the reader may read, and the open
    threads waiting on their reply. Counts only: never a message's text."""
    messages: int
    customers: list[KnownRecord] = Field(default_factory=list)
    suppliers: list[KnownRecord] = Field(default_factory=list)
    items: list[KnownRecord] = Field(default_factory=list)
    waiting_on_them: Optional[int] = Field(
        None, json_schema_extra=_optional,
        description="Open threads waiting on this person's reply; omitted when unknown.")
    complete: bool = Field(False, description="False: some people or threads could not be "
                                              "decided, so the counts may be low.")


DocListView = Literal["supplier_issues", "forecasts", "forecast_accuracy", "price_sheets",
                      "answer_bank"]


class DocFigure(_Model):
    """One figure of a document row, as the sheet or the records state it: ``value`` an
    exact decimal string (never a float), ``unit`` its unit or currency when stated."""
    label: str
    value: str
    unit: Optional[str] = Field(None, json_schema_extra=_optional)


class DocRow(_Model):
    """One row of a document list (``operating.business_documents``), read as this reader:
    shown only when the reader may read every record it cites and holds its markings."""
    title: str
    detail: Optional[str] = Field(None, json_schema_extra=_optional, description=(
        "Source text (a questionnaire answer, an issue's own words): shown as written."))
    dated: Optional[str] = Field(None, json_schema_extra=_optional,
                                 description="The document's or message's day (ISO).")
    status: Optional[str] = Field(None, json_schema_extra=_optional, description=(
        "The row's state in words the list filters on (an issue's kind, a price sheet's "
        "match or mismatch, a forecast's over or under, an answer's scope)."))
    tone: Optional[Literal["bad", "warn", "good"]] = Field(None, json_schema_extra=_optional)
    source: Optional[ObjectRef] = Field(None, json_schema_extra=_optional, description=(
        "The document, mail, task or message the row was read from."))
    records: list[ObjectRef] = Field(default_factory=list, description=(
        "The customers, suppliers, items and lots the row names that the reader may open."))
    figures: list[DocFigure] = Field(default_factory=list)


class DocList(_Model):
    """One document list on a record's page: the rows of one ``business_documents`` view
    narrowed to the record, with what was left out counted (never shown)."""
    view: DocListView
    title: str
    rows: list[DocRow] = Field(default_factory=list)
    withheld: int = Field(0, description="Rows left out because they cite a record the "
                                         "reader may not read or need a marking they lack.")
    needs: Optional[str] = Field(None, json_schema_extra=_optional, description=(
        "The access the whole list needs and the reader lacks (e.g. 'finance'): nothing "
        "of the list was read."))
    complete: bool = Field(True, description="False: the read was cut or could not decide "
                                             "everything, so rows may be missing.")
    error: Optional[str] = Field(None, json_schema_extra=_optional,
                                 description="Why the list could not be read at all.")
    stale_since: Optional[str] = _stale_since()
    reading: bool = _reading()
    # the server's own: the read still going on (``document_memo.Memo.running``), never sent
    _reading_token: Optional[str] = PrivateAttr(default=None)


class RecordDocuments(_Model):
    """The documents section of a record's page: what customers and suppliers sent in
    sheets, mail and tasks that names this record (quality issues, forecasts and their
    accuracy, price sheets against what was billed, past questionnaire answers)."""
    lists: list[DocList] = Field(default_factory=list)


class FormulaPrice(_Model):
    """A raw material's last PO price (``business_documents`` view ``item_po_prices``)."""
    price: str = Field(description="Exact decimal text, per ``uom``.")
    currency: Optional[str] = Field(None, json_schema_extra=_optional)
    uom: Optional[str] = Field(None, json_schema_extra=_optional)
    dated: Optional[str] = Field(None, json_schema_extra=_optional)
    po: Optional[ObjectRef] = Field(None, json_schema_extra=_optional)


class MaterialCost(_Model):
    """A sheet's raw-material cost per kg of the product: each line's share times its raw
    material's last PO price per kg, summed (exact Decimal, one currency). Never filled in:
    a line with no price, another currency or a unit not convertible to kg is named in
    ``missing`` and the cost is ``complete`` false."""
    per_kg: Optional[str] = Field(None, json_schema_extra=_optional)
    currency: Optional[str] = Field(None, json_schema_extra=_optional)
    priced_share: str = Field(description="The share of the formula (percent) priced.")
    missing: list[str] = Field(default_factory=list)
    complete: bool = False


class FormulaComponent(_Model):
    """One line of a formula sheet as the sheet states it (``operating.composition_lines``):
    never filled in, never a price. ``item`` is the one raw-material record the part code
    names (null: the code names no record, or several)."""
    no: Optional[str] = Field(None, json_schema_extra=_optional)
    part: str
    description: str = ""
    share_percent: Optional[str] = Field(None, json_schema_extra=_optional, description=(
        "The share the sheet states, as written (exact decimal text, percent)."))
    quantity: Optional[str] = Field(None, json_schema_extra=_optional)
    unit: Optional[str] = Field(None, json_schema_extra=_optional)
    check: Optional[str] = Field(None, json_schema_extra=_optional, description=(
        "The sheet's share x size check for this line, when it fails or cannot be made."))
    item: Optional[ObjectRef] = Field(None, json_schema_extra=_optional)
    supplier_items: int = Field(0, description="Supplier items of the raw material this "
                                               "reader may read (their prices stay on them).")
    last_price: Optional[FormulaPrice] = Field(
        None, json_schema_extra=_optional,
        description="What the raw material's newest priced purchase order line paid, when "
                    "this reader may read it.")


class FormulaSheet(_Model):
    """A formula sheet of the product: the document it is read from, the formula number it
    states and its lines in sheet order."""
    document: ObjectRef
    formula_code: Optional[str] = Field(None, json_schema_extra=_optional)
    dated: Optional[str] = Field(None, json_schema_extra=_optional)
    basis: Literal["code", "name"] = Field(description=(
        "code: the sheet states one of the product's codes; name: it states no code and "
        "its product name is this product's."))
    status: Literal["complete", "partial"] = Field(description=(
        "partial: some lines could not be read (``missing_lines``); never filled in."))
    share_total: Optional[str] = Field(None, json_schema_extra=_optional)
    missing_lines: int = 0
    components: list[FormulaComponent] = Field(default_factory=list)
    material_cost: Optional[MaterialCost] = Field(
        None, json_schema_extra=_optional,
        description="Omitted when no line's raw material has a price this reader may read.")


class ProductFormula(_Model):
    """What a product is made of, read from its formula sheets as this reader may read
    them (``plx.aggregate`` mode ``business_documents`` view ``formula_lines``: the people
    exclusion first). The Portal's own formula lines are not served, so sheets are the
    only source and say so (``portal_lines_served`` false)."""
    sheets: list[FormulaSheet] = Field(default_factory=list)
    unresolved_parts: int = Field(0, description="Lines whose part code names no record.")
    withheld: int = Field(0, description="Sheets, lines or supplier items this reader may "
                                         "not read (counted, never shown).")
    other_products: int = Field(0, description="Sheets found by name that state another "
                                               "product's code (never this product's).")
    portal_lines_served: bool = False
    complete: bool = Field(False, description="False: some sheets or lines were not read "
                                              "(budget, row cap or unreadable lines).")


class ObjectPage(_Model):
    object_id: str
    type: str
    type_label: Optional[str] = Field(None, json_schema_extra=_optional, description=(
        "The type's business name where the schema declares one (a raw Portal, FileMaker "
        "or Sage table, e.g. 'AR invoice entry'); absent for curated types."))
    label: str
    summary: str
    status: ObjectStatus
    facts: list[Fact] = Field(default_factory=list)
    timeline: list[TimelineEvent] = Field(default_factory=list)
    linked: list[LinkedItem] = Field(default_factory=list, description="Messages and "
                                     "documents linked to the record that this reader may "
                                     "open; each with its title and source.")
    linked_withheld: int = Field(0, description="Linked documents this reader is not "
                                 "permitted to open: counted only, never titled or cited. "
                                 "Documents the people exclusion withholds are never "
                                 "counted.")
    linked_unavailable: int = Field(0, description="Linked documents this reader may see "
                                    "whose source has no reader set up here yet: counted "
                                    "only, never titled or cited.")
    linked_counted_all: bool = Field(True, description="False when the counts stopped at "
                                     "their page bound: each is then a lower bound.")
    possible: list[LinkedItem] = Field(default_factory=list, json_schema_extra=_optional,
                                       description=(
        "Possibly related, unconfirmed: messages and files that only mention the record "
        "(a number in their text) with no second fact (its counterparty, or a mail's day "
        "within its life for a number no other record holds). Never its history; each says "
        "why in basis."))
    older_unchecked: bool = Field(False, json_schema_extra=_optional, description=(
        "None of the linked documents read is the record's evidence and older ones were "
        "left unread: the page says so (its history may be older), never 'no history'."))
    left_out: int = Field(0, json_schema_extra=_optional, description=(
        "Linked files left out as system files (code, configuration, logs, app output): "
        "never business evidence. Counted, never listed."))
    people: Optional[list[Person]] = Field(None, description="Omitted when no people plan "
                                                             "answered for this record.")
    landed_cost: Optional[LandedCost] = None
    late_lines: list[LateLine] = Field(default_factory=list)
    related: list[ObjectRef] = Field(default_factory=list)
    choices: list[ObjectRef] = Field(default_factory=list, description=(
        "Set only when the page's reference (a bare PO or order number) names several "
        "records: numbers repeat across systems and counterparties, so it is never one "
        "record. Each business record it names that this reader may see, by its number and "
        "counterparty, to open (status.state 'choose'); copies of one order are one choice."))
    links: list[LinkGroup] = Field(default_factory=list, description=(
        "The records one hop away, one group per link kind the schema declares for this "
        "record's type, each record with the evidence the link was read from."))
    not_found: list[NotFound] = Field(default_factory=list)
    conflicts: list[Conflict] = Field(default_factory=list)
    hidden: Optional[Hidden] = Field(None, description="Omitted when nothing counts what is "
                                                       "hidden about this record.")
    trail: Optional[EvidenceTrail] = Field(None, description="A purchase order's lateness "
                                                             "trail (how we know).",
                                           json_schema_extra=_optional)
    customer: Optional[CustomerSummary] = Field(
        None, json_schema_extra=_optional,
        description="A customer's revenue, orders and contacts (customers only).")
    supplier: Optional[SupplierSummary] = Field(
        None, json_schema_extra=_optional,
        description="A supplier's purchase order counts and newest message (suppliers only).")
    profitability: Optional[Profitability] = Field(
        None, json_schema_extra=_optional,
        description="A BC customer's or sales order's margin and why (the margin section).")
    profitability_choices: list[ObjectRef] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="The margin section's same-named customers that no identity link "
                    "joins: each a choice, never added together.")
    knows: Optional[PersonKnows] = Field(
        None, json_schema_extra=_optional,
        description="A person's: what they correspond about most (the knows section).")
    documents: Optional[RecordDocuments] = Field(
        None, json_schema_extra=_optional,
        description="A customer's, supplier's or item's document lists (the documents "
                    "section).")
    formula: Optional[ProductFormula] = Field(
        None, json_schema_extra=_optional,
        description="A product's: what its formula sheets say it is made of (the formula "
                    "section).")
    complete: bool = Field(
        True, description="False on a quick first read (?quick=1): the record, its "
                          "timeline and links without the checks (lateness, landed cost, "
                          "people, how we know), which the full read adds.")
    core: bool = Field(
        False, json_schema_extra=_optional,
        description="True on the core first read (?core=1): the record's own details "
                    "only; its status, timeline, links, documents and checks are still "
                    "being read (status 'reading'), never absent.")
    freshness: Freshness
    access_label: Optional[str] = Field(
        None, description="'Viewing with full-read access' when served under the reader's "
                          "declared full-read grant.")
    proposals: list[Proposal] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="Follow-up drafts and proposed updates built from this page's gated "
                    "facts and trail; never sent or applied.")
    stale_since: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="Set when the server could not read this page in time and serves the "
                    "last page it read for this same reader: when that page was read "
                    "(ISO). It is refreshed in the background.")
    reading: bool = _reading()


PAGE_SECTIONS = ("late", "people", "landed_cost", "trail", "margin", "knows", "documents", "formula")


class ExploreNode(_Model):
    object_id: str
    type: str
    label: str
    open_url: str
    tier: Literal["firm", "suggested"] = Field(
        description="firm: a verified, reviewed or corroborated link; suggested: a "
                    "text-matched or lead link that has not been confirmed.")


class ExploreGroup(_Model):
    key: str = Field(description="The link type and direction, stable across reads.")
    label: str = Field(description="The kind of link in words, e.g. 'Sales orders: ordered by'.")
    nodes: list[ExploreNode] = Field(default_factory=list)
    more: bool = Field(False, description="True when this reader's walk of this kind was "
                                          "cut at the cap; never a count.")


class HistoryChange(_Model):
    property: str
    label: str = Field(description="The property in words, e.g. 'PO number'.")
    before: list[str] = Field(default_factory=list, description="Its values just before.")
    after: list[str] = Field(default_factory=list, description="Its values from then on.")
    more: bool = Field(False, description="True when more values were recorded than shown.")


class HistoryEntry(_Model):
    at: str = Field(description="When the capture first held it (ISO, UTC).")
    kind: Literal["first_recorded", "changed", "link_added", "link_removed",
                  "removed_from_source", "restored"]
    title: str = Field(description="What happened, in words.")
    source: Optional[str] = Field(None, description="Who or which system wrote it, e.g. "
                                                    "'BC purchase order'; a link's basis.")
    source_handle: Optional[str] = Field(None, description="The captured version it was "
                                                           "read from (an L1 handle).")
    changes: list[HistoryChange] = Field(default_factory=list)
    more_changes: bool = False
    link: Optional[ExploreNode] = Field(None, description="The record linked or unlinked.")
    link_label: Optional[str] = Field(None, description="The kind of link in words.")


class RecordHistory(_Model):
    """A record's change log as this reader may read it, newest first, a page at a time.
    A change the reader may not read (a value marked beyond them then or since, a record
    they cannot open) is left out and ``partial`` says so, never how many."""
    object_id: str
    type: str
    label: str
    entries: list[HistoryEntry] = Field(default_factory=list)
    next_cursor: Optional[str] = Field(None, description="Pass as cursor for older changes.")
    partial: bool = False
    message: Optional[str] = None
    access_label: Optional[str] = Field(
        None, description="Set when read under a full-read grant (journalled).")


class AsOfValue(_Model):
    label: str
    values: list[str] = Field(default_factory=list)
    source: Optional[str] = None


class AsOfLinks(_Model):
    label: str
    count: int


class RecordAsOf(_Model):
    """The record as the Workbench had recorded it at a time: its values and its links
    counted per kind, as this reader may read them (markings judged then and since)."""
    object_id: str
    type: str
    label: str
    at: str = Field(description="The time read (the end of the day for a bare date).")
    values: list[AsOfValue] = Field(default_factory=list)
    links: list[AsOfLinks] = Field(default_factory=list)
    partial: bool = False
    message: Optional[str] = None
    access_label: Optional[str] = Field(
        None, description="Set when read under a full-read grant (journalled).")


class Explore(_Model):
    """A record's neighbours one hop out, grouped by kind of link, for the link explorer.
    Walking on is the same read from a neighbour (lazy expansion), so two hops are two
    reads, each as this reader sees it. No counts of what the reader may not see."""
    object_id: str
    type: str
    label: str
    groups: list[ExploreGroup] = Field(default_factory=list)
    partial: bool = Field(False, description="True when some linked records are not visible "
                                             "to this reader (their number is never given).")
    capped: bool = Field(False, description="True when kinds of link or records were left "
                                            "out to keep the read small.")
    message: Optional[str] = None


class ImpactOrder(_Model):
    """One customer order a what-if change reaches (an order and its twins, once)."""
    order: ObjectRef
    tier: Literal["firm", "lead"] = Field(description="firm: every link on the chain is "
                                          "verified, reviewed or corroborated; lead: possible.")
    required_date: Optional[str] = None
    new_material_date: Optional[str] = None
    late_by_days: Optional[int] = None
    slips: Optional[bool] = None
    revenue: Optional[Money] = Field(None, description="Finance: only for a reader shown it.")


class ImpactMoney(_Model):
    measure: Literal["revenue_at_risk", "revenue_lost", "revenue_change", "cost_change"]
    money: Money
    orders: int
    tier: Literal["firm", "lead"]


class ImpactCause(_Model):
    """One cause of a late or unprofitable order, citing the records it rests on."""
    cause: Literal["late_supply", "supplier_no_reply", "short_receipt", "qc_hold", "cost_jump",
                   "freight"]
    record: ObjectRef
    tier: Literal["firm", "lead"]
    detail: str
    sources: list[str] = Field(default_factory=list, description="Cited L1 handles.")


class ImpactPanel(_Model):
    """A record page's Impact panel (``plx.around`` mode what_if or why, as this reader
    reads it). ``unknown``: what could not be established, never said to be absent.
    ``partial``: a bound (depth, fan-out, time, list size) cut the walk, or some linked
    records are not visible to this reader (``partial_reason`` withheld_by_permission)."""
    object_id: str
    mode: Literal["what_if", "why"]
    change: Optional[str] = Field(None, description="what_if: the change in words.")
    orders: list[ImpactOrder] = Field(default_factory=list)
    orders_total: int = 0
    customers: list[ObjectRef] = Field(default_factory=list)
    money: list[ImpactMoney] = Field(default_factory=list)
    causes: list[ImpactCause] = Field(default_factory=list)
    unknown: list[str] = Field(default_factory=list)
    partial: bool = False
    partial_reason: Optional[str] = None
    applies: bool = Field(True, description="False: this kind of record has no impact walk.")


class NotRun(_Model):
    """A section whose answer has not been made: the runner has not answered this record yet (or
    ran its plan and it gave no complete answer, or ``failed``: its run failed and is run again).
    Typed, never blank: ``why`` says which, and
    ``requested`` says whether the record was asked of the runner (it appears on a later read)."""
    status: Literal["not_run", "failed"] = "not_run"
    why: str
    requested: bool = False


class ObjectSection(_Model):
    """One slow part of a record's page, read after the quick first read (``?quick=1``)
    and merged into it by the app: ``late`` (the late-PO check: ``status`` when it
    establishes one, and ``late_lines``), ``people`` (people on the record),
    ``landed_cost``, ``trail`` (how we know, with the page's ``not_found`` said against
    it), ``margin`` (a BC customer's or sales order's margin and why). The full page (no ``quick``) is the quick read with every section merged."""
    object_id: str
    section: Literal["late", "people", "landed_cost", "trail", "margin", "knows", "documents", "formula"]
    not_run: Optional[NotRun] = Field(
        None, json_schema_extra=_optional,
        description="Set when this section's answer has not been made (see NotRun): the section "
                    "is neither empty nor absent; it says so and why.")
    applies: bool = Field(True, description="False: this kind of record has no such "
                                            "section (nothing to show, nothing withheld).")
    status: Optional[ObjectStatus] = Field(
        None, json_schema_extra=_optional,
        description="late: the record's status as the late-PO check established it "
                    "(replaces the quick read's); omitted when it established none.")
    late_lines: list[LateLine] = Field(default_factory=list)
    people: Optional[list[Person]] = Field(None, json_schema_extra=_optional)
    landed_cost: Optional[LandedCost] = Field(None, json_schema_extra=_optional)
    trail: Optional[EvidenceTrail] = Field(None, json_schema_extra=_optional)
    knows: Optional[PersonKnows] = Field(
        None, json_schema_extra=_optional,
        description="knows: on a person's page, the customers, suppliers and items they "
                    "correspond about most and the threads waiting on them.")
    documents: Optional[RecordDocuments] = Field(
        None, json_schema_extra=_optional,
        description="documents: on a customer's, supplier's or item's page, its lists "
                    "from what customers and suppliers sent (issues, forecasts, forecast "
                    "accuracy, price sheets, questionnaire answers).")
    formula: Optional[ProductFormula] = Field(
        None, json_schema_extra=_optional,
        description="formula: on a product's page, its formula sheets' lines, each part "
                    "linked to the raw material it names.")
    profitability: Optional[Profitability] = Field(
        None, json_schema_extra=_optional,
        description="margin: a BC customer's margin and why, or a BC sales order's (its "
                    "customer's, led by the order).")
    profitability_choices: list[ObjectRef] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="margin: the Business Central customers of this page's exact name that "
                    "no identity link makes one record: each its own choice (its own page "
                    "shows its margin), never added together; profitability is null then.")
    not_found: Optional[list[NotFound]] = Field(
        None, json_schema_extra=_optional,
        description="trail: the page's not-found items said against the trail (replace "
                    "the quick read's); omitted for the other sections.")
    proposals: Optional[list[Proposal]] = Field(
        None, json_schema_extra=_optional,
        description="trail: the page's follow-up drafts and proposed updates, built from "
                    "the record, its late lines and this trail (replace the quick read's); "
                    "never sent or applied. Omitted for the other sections.")
    access_label: Optional[str] = None
    stale_since: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="Set when the server could not read this section in time and serves "
                    "the last one it read for this same reader: when that was read (ISO). "
                    "It is refreshed in the background.")


# ---- source view -----------------------------------------------------------------------

class SourceTurnMessage(_Model):
    handle: str
    at: str = ""
    text: str = ""


class FileHit(_Model):
    """One file a reader may open (``/api/files``): a captured mail attachment or a SharePoint
    file. ``open_url``: the app's page for it (its text, the records read from it, the file);
    ``file_url``: the original itself (``/api/files/original``), shown inline when
    ``viewable`` (a PDF or an image), else downloaded."""
    handle: str
    name: str
    kind: Literal["mail_attachment", "sharepoint_file"]
    system: str
    at: Optional[str] = None
    size: Optional[int] = None
    content_type: Optional[str] = None
    folder: Optional[str] = Field(None, description="A SharePoint file's folder path.")
    subject: Optional[str] = Field(None, json_schema_extra=_optional,
                                   description="Parent email subject for a mail attachment, when available.")
    sender: Optional[str] = Field(None, json_schema_extra=_optional,
                                  description="Parent email sender for a mail attachment, when available.")
    context: Optional[str] = Field(None, json_schema_extra=_optional,
                                   description="Distinguishing context label (parent email subject/sender, SharePoint folder, or linked record).")
    to: list[str] = Field(default_factory=list, json_schema_extra=_optional,
                          description="Parent email recipients for a mail attachment, when read.")
    external_url: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="The file's place in its own system for this reader: a mail attachment's "
                    "message in Outlook (their own copy only), a SharePoint file where its "
                    "permissions name them; null where it would not open for them.")
    external_label: Optional[str] = Field(None, json_schema_extra=_optional)
    viewable: bool = False
    original: Literal["held", "text_only", "unknown"] = Field(
        "unknown", description="held: the file itself opens; text_only: only the text read from "
                               "it was kept (its page shows it); unknown: not looked up.")
    open_url: str
    file_url: str


class FileList(_Model):
    """A page of files a reader may open, newest first. ``more``/``next``: the next page's cursor
    (every file the reader may open is reached by paging). ``total``: how many in all, said only
    once every file was decided. ``status``: ok; partial (some files could not be checked and
    are left out, ``why`` says so); invalid (the search needs a longer word, ``why``)."""
    items: list[FileHit]
    total: Optional[int] = None
    more: bool = False
    next: Optional[str] = None
    status: Literal["ok", "partial", "invalid"] = "ok"
    why: Optional[str] = None
    searched_for: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="A record's documents (``carrying``): the record's own number the files' text holds.")
    as_of: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="A record's documents: when the copy of the record read here was last built.")


class SourceQueryRecord(_Model):
    """One record a query read (a row of the view it reads, as the reader may read it now),
    opening as a source of its own: in the app (``open_url``) and, where one is known, in
    its original system (``external_url``)."""
    handle: str
    label: str = Field(description="The record's own number or name, as the view states it.")
    cells: list[Optional[str]] = Field(description="Its values in ``records_columns`` order.")
    open_url: str
    external_url: Optional[str] = Field(None, json_schema_extra=_optional)
    external_label: Optional[str] = Field(None, json_schema_extra=_optional)


class SourceQuery(_Model):
    """How a figure an answer cites (a ``sql://`` result) was worked out, for a business
    reader: what was read and kept, in words; the result; and the records behind it, each
    opening in its own system. ``statement`` is the SQL itself (the app shows it to
    Advanced readers only, as Insights does)."""
    about: str = Field(description="What the answer read, in plain words.")
    reads: list[str] = Field(description="The business records it reads, in words.")
    conditions: list[str] = Field(description="Each condition it keeps rows by, in words.")
    grouped_by: list[str] = Field(default_factory=list)
    measure: Optional[str] = Field(None, json_schema_extra=_optional,
                                   description="The agreed measure it uses and its definition.")
    systems: list[str] = Field(default_factory=list, description="The systems the records "
                               "behind it are held in (their source_systems), read now.")
    statement: Optional[str] = Field(None, json_schema_extra=_optional, description=(
        "The SQL itself: only for an Advanced reader (as Insights shows it); others read "
        "``conditions``."))
    answered_at: str = Field(description="When the answer read it.")
    rows_from: Literal["answer", "now"] = Field(
        description="answer: the rows as the answer read them; now: read again for this "
                    "reader (their access changed since, or the answer kept only some rows).")
    rows_note: Optional[str] = Field(None, json_schema_extra=_optional)
    columns: list[str]
    rows: list[list[Optional[str]]]
    row_count: int = Field(ge=0)
    records_columns: list[str] = Field(default_factory=list)
    records: list[SourceQueryRecord] = Field(default_factory=list)
    records_total: Optional[int] = Field(None, json_schema_extra=_optional,
                                         description="How many records the statement read.")
    records_offset: int = Field(0, ge=0)
    records_next: Optional[int] = Field(None, json_schema_extra=_optional,
                                        description="The offset of the next page of records "
                                                    "(``text_offset``); None at the last.")
    records_note: Optional[str] = Field(None, json_schema_extra=_optional,
                                        description="Why the records are not listed, when not.")
    records_group: Optional[str] = Field(None, json_schema_extra=_optional, description=(
        "What the records' lines belong to (``invoice``), when they are lines of documents: "
        "the records are then one per document (``records_by_line`` false) with their line "
        "count, or one per line (true)."))
    records_by_line: bool = Field(False, json_schema_extra=_optional, description="The records are lines, not documents.")
    records_lines: Optional[int] = Field(None, json_schema_extra=_optional, description=(
        "How many lines the records hold in all (documents or not)."))
    records_for: list[str] = Field(default_factory=list, json_schema_extra=_optional,
                                   description="The result's rows (their first cell) the "
                                   "records are of: the groups the answer's figures came from; "
                                   "empty when they are the whole result's.")


class RecordFact(_Model):
    """One fact of a record's summary (``record_summary``): a label and its value as shown; a
    related record also carries its handle and the app page that opens it."""
    label: str
    value: str
    handle: Optional[str] = None
    open_url: Optional[str] = None


class RecordLine(_Model):
    """One line of a record (a PO's, an order's, an invoice's, a receipt's): its cells in
    ``RecordSummary.line_columns`` order, and the line's own handle."""
    cells: list[Optional[str]] = Field(default_factory=list)
    handle: Optional[str] = None


class RecordSummary(_Model):
    """A business record as its governed view holds it, for this reader (``record_summary``):
    what it is, its number, its party (linked), its key facts (dates in words, money with its
    currency), its related records (linked) and every one of its lines."""
    kind: str
    view: str
    handle: str
    number: Optional[str] = None
    party_label: Optional[str] = None
    party: Optional[str] = None
    party_url: Optional[str] = None
    facts: list[RecordFact] = Field(default_factory=list)
    related: list[RecordFact] = Field(default_factory=list)
    line_columns: list[str] = Field(default_factory=list)
    lines: list[RecordLine] = Field(default_factory=list)


class AnswerBlock(_Model):
    """A table or record card the host printed in an Ask answer from a query result the
    session read (``ask_show``), never written by the model: kept here whole and printed
    as markdown at its place in ``direct_answer``."""
    kind: Literal["table", "record"]
    result: str = Field(description="The query result it was printed from (sql://<id>).")
    caption: str = Field(description="What it holds, as the answer says it (rows shown of "
                                     "how many, or the record's kind).")
    columns: list[str]
    rows: list[list[str]] = Field(description="Every row as printed (an empty cell says what "
                                              "it means in words).")
    shown: int = Field(ge=0, description="Rows printed.")
    total: Optional[int] = Field(None, ge=0, description="Rows the result (or the rows its "
                                                         "key names) holds; null: not known.")
    complete: bool = Field(description="Every row of it is printed.")
    notes: list[str] = Field(default_factory=list)
    record: Optional[RecordSummary] = Field(None, description="A record card: the record "
                                            "page's own summary of it, read as this reader.")


class SourceView(_Model):
    """One cited source opened for this reader (``open_url`` of a Source is the app page
    ``/source?handle=<handle>``, which reads this). Not found reads the same as no access."""
    handle: str
    system: System
    label: str
    kind: Literal["record", "text"]
    title: Optional[str] = None
    text: Optional[str] = None
    fields: Optional[dict[str, str]] = None
    as_of: Optional[str] = None
    text_offset: int = 0
    next_offset: Optional[int] = None
    changed_since: bool = False
    custody: list[str] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="Its chain of custody in plain lines, oldest first (``ask_custody``): "
                    "created and last changed in its system, sent and received (a mail), "
                    "copied into Workbench and changed since; only what is on record.")
    external_url: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="Direct https URL to open this original in Outlook, SharePoint, Teams, or Business Central.")
    external_label: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="Action label for external_url (e.g. 'Open in SharePoint').")
    access_label: Optional[str] = Field(
        None, description="'Viewing with full-read access' when served under the reader's "
                          "declared full-read grant.")
    copy_note: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="Plain explanation when this source opens as a captured Workbench copy "
                    "with no direct external original link.")
    opens_copy: bool = Field(
        False, json_schema_extra=_optional,
        description="True when no native external original link is available and this view shows a captured copy.")
    copy_label: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="Plain copy badge shown when opens_copy is True (e.g. 'Opens copy').")
    query: Optional[SourceQuery] = Field(
        None, json_schema_extra=_optional,
        description="A query result an answer cites (``sql://``): how it was worked out and "
                    "the records behind it; ``text_offset`` pages its records.")
    turn: list[SourceTurnMessage] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="A Teams message the sender wrote as one of several in a row (their messages just "
                    "before and after it, nobody else between): each of them in time order, ``text`` "
                    "holding them all. Empty for a message on its own.")
    summary: Optional[RecordSummary] = Field(
        None, json_schema_extra=_optional,
        description="A business record as its governed view holds it (number, party, dates, "
                    "status, amounts the reader may see, related records, lines); None when no "
                    "governed view holds it.")
    summary_note: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="Why the record's summary is not shown when it could not be read.")


class SourceRecord(_Model):
    """One record citing a source: one projected from it (``from``) or linked to such a
    record (``linked``, by ``link``: the link's kind in words)."""
    record: ObjectRef
    how: Literal["from", "linked"]
    link: Optional[str] = None
    type_label: Optional[str] = Field(None, json_schema_extra=_optional, description=(
        "The record type in business words, when it is a system table (``AR open document``)."))
    system_link: bool = Field(False, json_schema_extra=_optional, description=(
        "A row of the same document in another of the system's own tables (it names the "
        "document the source was read into): shown under 'More system links', never as a "
        "record of its own."))
    repeats: int = Field(1, ge=1, json_schema_extra=_optional, description="How many records of this type, name and link "
                                               "this row stands for (identical ones are one).")


class SourceRecords(_Model):
    """The records citing one source, as this reader may read them now (``/api/source/
    records``). A source the reader may not open reads as not found; a record the reader
    may not read is left out. ``served`` false: this server holds no records to look in."""
    handle: str
    records: list[SourceRecord] = Field(default_factory=list)
    truncated: bool = False
    served: bool = True
    access_label: Optional[str] = Field(
        None, description="'Viewing with full-read access' when served under the reader's "
                          "declared full-read grant.")


# ---- feedback --------------------------------------------------------------------------

_APP_VERSION = Field(None, max_length=40, pattern=r"^[A-Za-z0-9._+-]+$",
                    description="The app's version, as the browser reports it.")
_PAGE = Field(None, max_length=300, description="The app path the feedback was given on.")


class FeedbackRequest(_Model):
    answer_id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
    rating: Literal[1, -1]
    note: Optional[str] = Field(None, max_length=20000,
                                description="'What was wrong', in the person's words.")
    expected: Optional[str] = Field(None, max_length=20000, json_schema_extra=_optional,
                                    description="'The right answer is', in the person's "
                                                "words (a thumbs-down only).")
    claims: Optional[list[int]] = Field(None, max_length=50, json_schema_extra=_optional,
                                        description="The answer's facts (their index) the "
                                                    "person marked wrong.")
    page: Optional[str] = _PAGE
    app_version: Optional[str] = _APP_VERSION
    review: bool = Field(False, json_schema_extra=_optional,
                         description="Ask a person to review this answer (a thumbs-down only); "
                                     "'The right answer is' is the fix proposed for them to approve.")

    @model_validator(mode="after")
    def _review_is_a_thumbs_down(self) -> "FeedbackRequest":
        if self.review and self.rating != -1:
            raise ValueError("a review is asked for on a wrong answer (rating -1)")
        return self


class FeedbackResponse(_Model):
    ok: bool
    feedback_id: str
    stored_in: list[Literal["search.feedback", "feedback_log", "feedback_store", "notebook"]]
    note_id: Optional[str] = Field(None, json_schema_extra=_optional,
                                   description="The data notebook's candidate note the "
                                   "correction became (``notebook.from_correction``).")


class NoteCheck(_Model):
    at: str
    kind: Literal["person", "run"]
    holds: bool
    by: str
    said: Optional[str] = None


class NotebookNote(_Model):
    """One note of the company's data notebook (``operator_api.notebook``) as this reader may
    read it: the fact, its evidence, who wrote and who confirmed it, and every check."""
    id: str
    text: str
    # set when the text is sealed (record door) and was not opened for this reader: why
    # (withheld, refused:<code>, unreadable:<reason>, no_reader); ``text`` is then ""
    not_opened: Optional[str] = None
    status: NoteStatus
    source: Literal["ask", "correction", "seed", "person", "activity"]
    at: str
    by: str
    confirmed_by: Optional[str] = None
    confirmed_at: Optional[str] = None
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    checks: list[NoteCheck] = Field(default_factory=list)
    yours: bool = False
    can_check: bool = False
    # a note about a person (the people map): who, the newest activity that supports it,
    # whether it faded (nothing supports it lately) or their own correction outranks it
    about: Optional[str] = None
    about_name: Optional[str] = None
    supported_at: Optional[str] = None
    faded: bool = False
    outranked: bool = False
    # a fact with a stored check (``operator_api.notebook_recheck``): whether its evidence
    # still holds, what it found now and when written, since when it has not held; and a
    # retired fact's when, by whom and why (kept as history, never deleted)
    evidence_check: Optional[dict[str, Any]] = None
    retired: Optional[dict[str, Any]] = None
    # the owner's audit: who wrote it, when, in which session, each revision or retirement
    # and how many times its check was re-run (shown to a full reader only)
    audit: Optional[dict[str, Any]] = None
    untrusted_by: Optional[list[str]] = Field(
        None, json_schema_extra=_optional,
        description="Set when the session that wrote it had read outside text (mail, chats, "
                    "files: ``operating.taint``): what it read, kept with the note.")
    counted: Optional[bool] = Field(
        None, json_schema_extra=_optional,
        description="Set only on the answer to a person's check: whether their check moved "
                    "the note (False: the writer's own check, or a note about a person checked "
                    "by someone other than them or their manager; kept, changing nothing).")


class NotebookList(_Model):
    notes: list[NotebookNote]
    total: int


class NotebookAddRequest(_Model):
    """A note a person writes in plain words (the owner, from Admin). ``readable_by_all``: the
    writer says it carries no finance, personal or pricing detail, so every reader may read
    it; otherwise it carries every marking the writer holds (shown to readers holding them)."""
    text: str = Field(min_length=1, max_length=4000)
    readable_by_all: bool = False


class NotebookCheckRequest(_Model):
    """A person's word on a note: it holds (they agree) or it does not, and what they know."""
    holds: bool
    said: Optional[str] = Field(None, max_length=4000)


FeedbackKind = Literal["answer", "alert", "page", "record", "list", "ui", "general"]
FeedbackStatus = Literal["new", "accepted", "fixed", "wont_fix"]
ItemVerdict = Literal["useful", "not_useful", "wrong"]


class ItemFeedbackRequest(_Model):
    """A briefing or alert item: useful, not useful or wrong."""
    item_id: str = Field(min_length=1, max_length=200)
    verdict: ItemVerdict
    item_kind: Literal["briefing", "watcher", "suggestion", "today"] = "briefing"
    event_type: Optional[str] = Field(None, max_length=80)
    object_type: Optional[str] = Field(None, max_length=40)
    object_id: Optional[str] = Field(None, max_length=200)
    label: Optional[str] = Field(None, max_length=300)
    note: Optional[str] = Field(None, max_length=20000)
    page: Optional[str] = _PAGE
    app_version: Optional[str] = _APP_VERSION


class NoteFeedbackRequest(_Model):
    """A free note on a page, a record, a list, the app itself or anything else."""
    kind: Literal["page", "record", "list", "ui", "general"] = "general"
    note: str = Field(min_length=1, max_length=20000)
    page: Optional[str] = _PAGE
    object_type: Optional[str] = Field(None, max_length=40)
    object_id: Optional[str] = Field(None, max_length=200)
    label: Optional[str] = Field(None, max_length=300)
    answer_id: Optional[str] = Field(
        None, min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$",
        json_schema_extra=_optional,
        description="The Ask answer on screen when the note was written. Kept only when it is "
                    "the writer's own answer; its question and conversation are read from "
                    "what the server kept of it, never from the request.")
    app_version: Optional[str] = _APP_VERSION


class FeedbackClaim(_Model):
    i: int
    text: Optional[str] = None
    citations: list[dict[str, Optional[str]]] = Field(default_factory=list)


class FeedbackEntry(_Model):
    id: str
    at: str
    kind: FeedbackKind
    status: FeedbackStatus
    mine: bool
    reader_name: Optional[str] = None
    rating: Optional[int] = None
    verdict: Optional[ItemVerdict] = None
    note: Optional[str] = None
    expected: Optional[str] = None
    page: Optional[str] = None
    object_type: Optional[str] = None
    object_id: Optional[str] = None
    label: Optional[str] = None
    item_id: Optional[str] = None
    question: Optional[str] = None
    answer: Optional[str] = None
    answer_id: Optional[str] = None
    conversation_id: Optional[str] = Field(
        None, description="The Ask conversation the entry is about: open it at "
                          "``/ask?c=<id>``, read with the viewer's own access.")
    claims: list[FeedbackClaim] = Field(default_factory=list)
    flagged: list[int] = Field(default_factory=list)
    served_version: Optional[str] = None
    app_version: Optional[str] = None
    review_requested: bool = False
    # what is not shown to this reader: the markings (and ``source``) it lacks
    withheld: list[str] = Field(default_factory=list)


class FeedbackList(_Model):
    """Your feedback; every reader's for the owner and the admins (``all_readers``)."""
    all_readers: bool
    total: int = Field(ge=0)
    offset: int = Field(ge=0)
    counts: dict[str, int] = Field(description="Entries per status under the other filters.")
    entries: list[FeedbackEntry]


class GapRow(_Model):
    """One thing Ask or Genie asked for that nothing defines: how often, first and last."""
    kind: Literal["view", "measure"]
    name: str
    asked: int = Field(ge=1)
    first: str
    last: str
    defined: bool = Field(description="A view or measure of this name exists now (the gap "
                          "was closed after it was asked).")


class GapList(_Model):
    """The gap list (``operating.gap_list``), most asked first; the owner and the admins."""
    on: bool = Field(description="False when this server does not keep the list.")
    gaps: list[GapRow]
    open: int = Field(0, description="Number of gaps not yet covered by a defined view or measure.")
    available: bool = Field(True, description="False when the gap list file is unavailable or unreadable.")


MeasureCandidateStatus = Literal["pending", "approved", "dismissed"]
MeasureCandidateSource = Literal["accepted_answer", "saved_tile", "manual"]


class MeasureCandidate(_Model):
    """A candidate shared business measure captured from usage or proposed for owner review."""
    id: str
    signature: str
    status: MeasureCandidateStatus
    source_kind: MeasureCandidateSource
    source_ref: Optional[str] = None
    tile_title: Optional[str] = None
    question: Optional[str] = None
    sql: Optional[str] = None
    views: list[str] = Field(default_factory=list)
    sql_mode: Literal["structured", "custom_sql"] = "custom_sql"
    usage_count: int = Field(ge=1)
    first_seen_at: str
    last_seen_at: str
    proposed_id: str
    proposed_name: str
    proposed_description: Optional[str] = None
    proposed_owner: str
    proposed_unit: str
    proposed_grain: str
    proposed_view: str = ""
    proposed_value: str = ""
    proposed_per: str = ""
    proposed_date: str = ""
    proposed_where: str = ""
    proposed_dimensions: list[str] = Field(default_factory=list)
    proposer_name: Optional[str] = None
    reviewed_by: Optional[str] = None
    reviewed_at: Optional[str] = None
    dismiss_reason: Optional[str] = None
    approved_measure_id: Optional[str] = None
    withheld: list[str] = Field(default_factory=list)


class MeasureCandidateList(_Model):
    """Candidate measure definitions queued for review or already reviewed (no silent cap)."""
    can_review: bool = Field(description="True only for the owner (who can approve or dismiss).")
    total: int = Field(ge=0)
    counts: dict[str, int] = Field(description="Candidate count per status.")
    candidates: list[MeasureCandidate]


class MeasureCandidatePropose(_Model):
    """Propose or capture a candidate definition from SQL, a saved tile, or an accepted answer."""
    sql: Optional[str] = Field(None, max_length=20000)
    title: Optional[str] = Field(None, max_length=200)
    question: Optional[str] = Field(None, max_length=2000)
    name: Optional[str] = Field(None, max_length=160)
    description: Optional[str] = Field(None, max_length=2000)
    owner: Optional[str] = Field(None, max_length=80)
    source_kind: MeasureCandidateSource = "manual"
    source_ref: Optional[str] = Field(None, max_length=200)
    answer_id: Optional[str] = Field(None, max_length=120)
    insight_id: Optional[str] = Field(None, max_length=80)


class MeasureCandidateApprove(_Model):
    """Optional owner edits when promoting a candidate into the live governed definitions."""
    id: Optional[str] = Field(None, max_length=60)
    name: Optional[str] = Field(None, max_length=160)
    description: Optional[str] = Field(None, max_length=2000)
    owner: Optional[str] = Field(None, max_length=80)
    unit: Optional[str] = Field(None, max_length=40)
    grain: Optional[str] = Field(None, max_length=40)
    view: Optional[str] = Field(None, max_length=80)
    value: Optional[str] = Field(None, max_length=120)
    per: Optional[str] = Field(None, max_length=80)
    date: Optional[str] = Field(None, max_length=80)
    where: Optional[str] = Field(None, max_length=2000)
    dimensions: Optional[list[str]] = None


class MeasureCandidateDismiss(_Model):
    """Optional owner reason when dismissing a candidate definition."""
    reason: Optional[str] = Field(None, max_length=1000)


class AskDay(_Model):
    day: str
    answered: int
    failed: int
    unavailable: int = Field(description="Answers given without the assistant (its limit, "
                             "sign-in or time).")
    median_ms: Optional[int] = None
    slowest_ms: Optional[int] = None
    median_steps: Optional[int] = None
    cost_usd: Optional[str] = Field(None, description="The model runs' cost as each run "
                                    "reports it, summed over the answers that kept one.")
    cost_answers: int = Field(0, description="How many of the day's answers kept a cost "
                              "(the others were answered before it was kept; they are not "
                              "counted as zero).")


class AskFailure(_Model):
    at: str
    question: Optional[str] = Field(None, description="Only for the owner.")
    error: Optional[str] = Field(None, description="Only for the owner (error text can quote the question).")


class AskObserved(_Model):
    """How the Ask has been doing, per day, from what each answer kept; the owner and the
    admins. ``available`` false while the log cannot be read (the people exclusion is not
    loaded)."""
    available: bool
    days: list[AskDay]
    failures: list[AskFailure]


class FeedbackStatusRequest(_Model):
    status: FeedbackStatus


AnyEvent = Union[UnderstandingEvent, StatusEvent, SourcesEvent, TokenEvent, AnswerPayload,
                 ErrorBody]


# ---- briefing --------------------------------------------------------------------------

EventType = Literal["po_late", "po_due", "eta_slipped", "vendor_no_reply",
                    "vendor_terms_unapplied", "negative_margin", "lot_near_expiry",
                    "lot_on_hold", "quote_accepted_no_order", "quantity_mismatch",
                    "customer_order_at_risk", "po_undated", "customer_order_late",
                    "customer_order_slower_than_usual",
                    "watcher_attention", "stock_out_risk", "overdue_receivable",
                    "unit_cost_jump", "customer_demand_drop", "promise_date_slip",
                    "margin_erosion", "supplier_reliability",
                    "shipped_not_invoiced", "duplicate_customer_order",
                    "recurring_component_damage", "customer_chasing_order",
                    "tell_before_they_ask", "quality_hold_aging", "reject_trend",
                    "expedite_unanswered", "supplier_shortage_open_orders",
                    "return_unanswered",
                    "supplier_chasing_payment",
                    "customer_paying_slower", "early_pay_discount_missed",
                    "duplicate_supplier_invoice", "duplicate_supplier_payment",
                    "customer_credits_rising",
                    "price_below_typical", "price_below_cost", "customer_price_drop",
                    "mc_task_stuck", "mc_approval_pending", "portal_approval_pending",
                    "planner_task_overdue", "aged_receivable_worsening",
                    "aged_payable_worsening", "production_late",
                    "assembly_damage_spike", "teams_unanswered_ask",
                    "commitment_due", "commitment_missed", "needs_my_reply",
                    "approval_waiting", "chase_escalating", "party_chase_unanswered",
                    "internal_order_chase",
                    "slow_moving_stock", "expiring_lot_stock",
                    "assembly_blocked_by_component", "certificate_expiring",
                    "freight_cost_anomaly", "stale_quote", "priority_order_unfilled",
                    "duplicate_party_candidate",
                    "key_field_missing", "twins_disagree", "source_stale",
                    "sync_missing", "sync_mismatch", "reorder_soon",
                    "inventory_adjustment", "blocked_account_activity", "gl_posting_errors",
                    "recurring_task_missed", "label_change", "label_revision_superseded",
                    "rd_project",
                    "unapplied_remittance", "short_payment", "statement_difference",
                    # the model's judgement of what changed (``operating.alert_judge``): the
                    # one alert type left once the fixed-threshold rules are retired (12-09)
                    "model_alert"]


class CopyFinding(_Model):
    rule: str
    start: int
    end: int
    detail: str
    part: Optional[str] = None


class CopyCheck(_Model):
    """The slop gate's verdict on a drafted text (``operating.copy_gate``)."""
    ok: bool
    findings: list[CopyFinding] = Field(default_factory=list)


class AlertPrecision(_Model):
    value: float = Field(ge=0, le=1)
    checked: int = Field(ge=0, description="Live items hand-checked.")
    correct: Optional[int] = Field(None, ge=0, description="How many of them were right.")
    on: str = Field(description="Day of the check.")
    source: str
    commit: Optional[str] = None
    note: Optional[str] = None


class AlertKind(_Model):
    kind: str
    label: str
    surface: Literal["alert", "data_health", "weekly"]


class AlertType(_Model):
    type: str
    kind: str
    label: str
    precision: Optional[AlertPrecision] = None
    actionable: bool
    default: Literal["on", "off"]
    home: bool
    roles: list[str] = Field(default_factory=list)


class AlertAudienceType(_Model):
    """One alert type and whether it is for you: what you chose (``choice``), what the
    model suggested from what you handle (``suggested``: its reason), and the result."""
    event_type: str
    label: str
    choice: Optional[Literal["mine", "not_mine"]] = None
    suggested: Optional[str] = Field(None, description="Why the model suggested it from the "
                                     "notes about your work; null when it did not.")
    routed: bool = Field(description="Its alerts reach you (your choice outranks the "
                                     "suggestion; the owner gets every type not declined).")


class AlertAudience(_Model):
    """Which alert types are yours: never decided by a department or a job title."""
    types: list[AlertAudienceType]
    basis: str = Field(description="employee, nothing_chosen, suggestions_unread, "
                       "not_an_employee or rights_unresolved.")
    suggestions_read: bool = Field(True, description="False: the suggestions from your work "
                                   "could not be read just now (your own choices still hold).")


class AlertAudienceChoice(_Model):
    """Your word on one alert type: ``mine``, ``not_mine`` or null (let the suggestion decide)."""
    choice: Optional[Literal["mine", "not_mine"]] = None


class AlertKinds(_Model):
    """The alert registry (operating/alert_kinds.json)."""
    rule: str
    kinds: list[AlertKind]
    types: list[AlertType]


class BriefingItem(_Model):
    """One event routed to this reader, as its own grant shows it."""
    rank: int = Field(ge=1)
    for_you: Optional[str] = Field(None, json_schema_extra=_optional,
                                   description="Why alerts of this type reach you: you chose "
                                   "them, or the reason they were suggested from your work.")
    id: str
    event_type: EventType
    label: str = Field(description="The event type in words, e.g. 'Late purchase order'.")
    evidence: Literal["live", "fixture-only"] = Field(
        "fixture-only", description="'live': a recorded run of this event's check over this "
                                    "data has found one; else 'fixture-only'.")
    carried: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="Set when this item is from an earlier or failed check, never current: "
                    "e.g. 'check failed at 2026-11-07 2:00 PM ET; last checked 2026-11-06 "
                    "2:00 PM ET'. Null: found by the latest check.")
    object_id: str
    object_type: str
    subject_label: str = Field(description="The record's display label for this reader.")
    counterpart: Optional[str] = Field(None, description="A purchase order's supplier as this "
                                                         "reader reads it (one supplier only); "
                                                         "null when not readable or not a PO.")
    summary: str = Field(description="What happened; every date and figure is cited.")
    why: Optional[str] = None
    next_action: NextAction
    amount: Optional[Money] = Field(None, description="Money involved: a cited figure this "
                                                      "reader may open; null otherwise. When "
                                                      "amount_suspect is set it is NOT a fact: "
                                                      "show the reason, never the figure.")
    amount_basis: Optional[str] = Field(None, description="What the amount is: total_cost, "
                                                          "total_amount, loss, "
                                                          "margin_at_stake; or, never "
                                                          "ranked: unit_price_sum (a Portal "
                                                          "total adding unit prices), "
                                                          "portal_lines_unpriced, "
                                                          "not_checked_against_lines.")
    amount_suspect: Optional[str] = Field(None, description="Why the source's total looks "
                                                            "wrong (suspect source data); "
                                                            "never ranked by.")
    amount_disagree: bool = Field(False, description="The total and its own lines disagree: "
                                                     "both shown, neither ranked by.")
    lines_sum: Optional[Money] = Field(None, description="What its lines sum to, when they "
                                                         "disagree and this reader may open "
                                                         "every line.")
    orders_affected: Optional[int] = Field(None, ge=0)
    days: Optional[int] = Field(None, description="Days late, slipped, waiting or to expiry, "
                                                  "between cited dates.")
    acknowledged: bool = False
    new_since_visit: bool
    new_this_generation: bool
    alert_kind: Optional[str] = Field(None, description="The registry kind it merges into "
                                      "(operating/alert_kinds.json).")
    default_on: bool = Field(False, json_schema_extra=_optional,
                             description="On by default (measured >= 90% on 15+).")
    home: bool = Field(False, json_schema_extra=_optional, description="Shown on My work.")
    section: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="The Home section the registry gathers its type into (financials): a "
                    "count and the biggest few, not one item each under needs you.")
    copy_check: Optional[CopyCheck] = None
    first_seen: Optional[str] = None
    open_url: str
    sources: list[Source] = Field(default_factory=list)
    trail: Optional[EvidenceTrail] = Field(None, description="The evidence trail, read as this "
                                                             "reader (top items only).")
    yours: bool = Field(False, description="About a record you are involved in (named on "
                                           "it, mentioned in your mail, or its supplier or "
                                           "customer writes to you), read as you.")
    why_yours: list[str] = Field(default_factory=list, description="Why it is yours, in "
                                                                   "words.")


class BriefingGroup(_Model):
    """Every item of one event type in the briefing: its count, and how many of those are
    shown among the top items; the rest open as a list (``/api/briefing/items``)."""
    event_type: EventType
    label: str
    count: int = Field(ge=0)
    in_top: int = Field(ge=0)
    new_since_visit: int = Field(ge=0)
    acknowledged: int = Field(ge=0)
    as_of: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="When this type's check last finished (ISO): its items are as of then.")
    unavailable: bool = Field(
        False, json_schema_extra=_optional,
        description="True when this type's check has not finished within two refresh cycles "
                    "(or is not served on this page): its items are not shown, never as "
                    "current; count is 0.")
    section: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="The Home section this type is gathered into (financials), if any.")
    unavailable_since: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="While unavailable: when its check last finished (ISO); null if never.")


class BriefingCheck(_Model):
    """One check behind the event types, as this run left it: never a silent gap."""
    check: str
    label: str
    status: Literal["complete", "partial", "not_checked", "failed"]
    words: str = Field(description="e.g. 'vendor replies: checked (last run 2026-11-08 "
                                   "9:30 AM ET)'.")
    last_run: Optional[str] = Field(None, description="When the check last ran (ISO time).")


class BriefingDataNote(_Model):
    """One check's records it could not judge for one reason, as a count; or (``scope``)
    the one note on the records a check never applies to, without a count."""
    check: str
    reason: str
    count: int = Field(ge=0)
    words: str
    scope: bool = Field(False, description="True: a note on what the check never applies "
                                           "to (no records to open), not a gap.")


class Briefing(_Model):
    """Your briefing: the events routed to you that you may see, ranked; the top items one
    by one and every other one in its type's group; each check's state; a preview of the
    daily digest. Suggestions only; nothing is sent or written."""
    status: Literal["read", "not_configured", "unavailable"]
    count: int = Field(ge=0)
    counts_exact: bool = Field(True, description="False: the read stopped at its cap and the "
                                                 "counts are 'at least'.")
    new_since_visit: int = Field(ge=0)
    since_visit: bool = Field(False, description="Only what is new since your last visit.")
    acknowledged: int = Field(0, ge=0)
    late_total: Optional[int] = Field(None, ge=0, description="Late purchase orders: Home's "
                                                              "count and rule.")
    other_teams: int = Field(ge=0, description="Events you may see routed to other teams.")
    home_count: int = Field(0, ge=0, json_schema_extra=_optional,
                            description="Items whose kind reaches My work.")
    watching_count: int = Field(0, ge=0, json_schema_extra=_optional,
                                description="Items left to Watching.")
    hidden: Optional[int] = Field(None, ge=0, description="Events for your teams in places "
                                                          "you can't open: counted, never "
                                                          "named.")
    hidden_by_type: dict[str, int] = Field(default_factory=dict, description="The hidden "
                                           "count per event type (types whose policy gives "
                                           "no count are absent).")
    rank_basis: str
    routing_basis: str
    last_visit: Optional[str] = None
    as_of: Optional[str] = None
    complete: bool
    refreshing: bool = Field(False, description="True while some checks' findings are of "
                                                "older data than the records now show: those "
                                                "are left out until the checks re-run on it.")
    checked_on: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="While refreshing: when the checks left out last ran (ISO time).")
    carried: int = Field(0, ge=0, description="How many items are from an earlier or failed "
                                            "check (each marked by its carried words).")
    data_notes: list[str] = Field(default_factory=list, description=(
        "What the checks could not judge, per check and reason, as counts only: e.g. "
        "'64 purchase orders: no due date is recorded on the order or any copy of it'."))
    data_note_items: list[BriefingDataNote] = Field(default_factory=list, description=(
        "The same notes with their check and reason, so a reader can list the records "
        "(GET /api/briefing/unjudged)."))
    more: bool = False
    items: list[BriefingItem] = Field(default_factory=list, description="The top items.")
    groups: list[BriefingGroup] = Field(default_factory=list)
    checks: list[BriefingCheck] = Field(default_factory=list)
    types: list[BriefingEventType] = Field(default_factory=list)
    today: str = Field("", description="Today in one line: what the latest check (or your "
                                       "last visit) found new, worst first, else what is "
                                       "still open.")
    digest_preview: str = Field(description="The daily digest text this reader would get. "
                                            "Preview only: never sent.")
    digest_sent: Literal[False] = False
    test_records_hidden: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="How many test or placeholder records were left out, in words "
                    "('2 test records hidden'); null for none.")
    stale_since: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="Set when the server could not read this page in time and serves the "
                    "last page it read for this same reader: when that page was read "
                    "(ISO). It is refreshed in the background.")
    yours: int = Field(0, ge=0, description="Items about records you are involved in; "
                                             "they are ranked first.")
    involvement: Literal["checked", "partly_checked", "no_identity"] = Field(
        "no_identity", description="Whether your involvement was checked for every item "
                                   "('partly_checked': some were not, they rank as not "
                                   "yours), or you have no identity on record.")
    reading: bool = _reading()
    pages: list[BriefingItems] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="With ``pages=true``: the first page of each group Home lists past its "
                    "top items (``/api/briefing/items``), in this answer: no second request.")


class BriefingEventType(_Model):
    """One event type: its checks' state this run and whether a recorded run over this data
    has found one of this type."""
    event_type: EventType
    label: str
    status: Literal["complete", "partial", "not_checked", "failed"]
    words: str
    found_live: Optional[bool] = Field(None, description="Null where that is withheld.")
    first_found: Optional[str] = None
    checked: Optional[int] = Field(None, ge=0, description=(
        "Records its checks had to judge in their last run; null when not counted or "
        "when your access does not show every record the run read."))
    judged: Optional[int] = Field(None, ge=0, description="Of those, the records judged.")
    judged_share: Optional[float] = Field(None, ge=0, le=1, description=(
        "judged / checked, rounded down (never 1 while one is left unjudged); null when "
        "not counted."))


class BriefingItems(_Model):
    """One event type's items of your briefing past the top ones, a page at a time (the
    group's "+N more": never the top items again)."""
    event_type: EventType
    total: int = Field(ge=0)
    offset: int = Field(ge=0)
    items: list[BriefingItem] = Field(default_factory=list)
    more: bool = False


class BriefingPages(_Model):
    """The first page of several event types' items of your briefing, asked at once (Home's
    groups): each as ``/api/briefing/items`` answers it; a type that could not be read now
    is left out (its group opens on its own)."""
    pages: list[BriefingItems] = Field(default_factory=list)


class UnjudgedRecord(_Model):
    id: str
    type: str = Field(description="The record's object type (its id's prefix).")
    label: str


class BriefingUnjudged(_Model):
    """The records one check could not judge that you may read (the count on your
    briefing), a page at a time; a record you may not read is never listed or counted."""
    check: str
    reason: Optional[str] = None
    total: int = Field(ge=0)
    offset: int = Field(ge=0)
    next_offset: int = Field(ge=0, description="The offset of the next page (a record your "
                                               "whole read does not show is left out of "
                                               "this one, so it can hold fewer).")
    complete: bool = Field(description="False when the check also skipped records it could "
                                       "not name, so the list is not all it skipped.")
    records: list[UnjudgedRecord] = Field(default_factory=list)
    more: bool = False


class BriefingSeen(_Model):
    ok: bool
    at: Optional[str] = None


class WatcherItemStateRequest(_Model):
    """Dismiss or snooze one item the AI watcher flagged in your briefing; ``open`` undoes
    either. Only your own briefing changes; nothing is sent."""
    state: Literal["dismissed", "snoozed", "open"]
    until: Optional[str] = Field(None, max_length=10, description="A snooze's last day "
                                 "(YYYY-MM-DD, after today); absent: a week from today.")
    reason: Optional[str] = Field(None, max_length=500)


class WatcherItemState(_Model):
    item_id: str
    state: Literal["dismissed", "snoozed", "open"]
    until: Optional[str] = None
    at: str


# ---- watchlists and alert rules (``/api/watch*``) ---------------------------------------

class WatchRef(_Model):
    object_id: str
    type: Optional[str] = None
    label: Optional[str] = Field(None, description="A label from the record's unmarked "
                                 "name or number; null when it has none.")


class WatchFollowRequest(_Model):
    object_id: str = Field(min_length=1, max_length=2000, description="The record's id, "
                           "as its page states it.")


class WatchFollow(_Model):
    object_id: str
    object_type: Optional[str] = None
    label: Optional[str] = None
    at: Optional[str] = None
    following: bool
    readable: bool = Field(description="False when your grant no longer admits the record: "
                           "it stays followed and tells you nothing until it does.")
    watching_since: Optional[str] = Field(None, description="When the incremental pass "
                                          "first read it; null: not yet.")


class WatchChange(_Model):
    property: str
    before: Optional[str] = None
    after: Optional[str] = None


class WatchAlert(_Model):
    alert_id: str
    at: str
    origin: Literal["follow", "rule"]
    kind: Literal["changed", "linked", "unlinked", "linked_changed", "removed", "rule"]
    sentence: str
    about: WatchRef = Field(description="The followed record, or a rule's subject or the "
                            "record its count is grouped by.")
    record: WatchRef = Field(description="The record that changed.")
    link_type: Optional[str] = None
    changes: list[WatchChange] = Field(description="Only values whose markings you hold.")
    rule_id: Optional[str] = None
    rule_text: Optional[str] = None
    counted: Optional[int] = Field(None, description="A windowed rule: the changes counted, "
                                   "every one on a record you may open.")
    read: bool


class WatchRule(_Model):
    rule_id: str
    text: str
    spec: dict[str, Any] = Field(description="The compiled rule (plx-alert-rule/v1).")
    description: str
    at: str
    state: Literal["active", "paused", "refused"]
    note: Optional[str] = None
    watching_since: Optional[str] = None


class Watchlist(_Model):
    """Your follows, your alert rules and your alerts, newest first, as your grant shows
    them now."""
    configured: bool
    follows: list[WatchFollow]
    rules: list[WatchRule]
    alerts: list[WatchAlert]
    unread: int
    complete: bool = Field(True, description="False when some alerts could not be read "
                           "just now (``not_read`` says which): the list may be short, "
                           "never read as \"no alerts\".")
    not_read: list[Literal["alerts_not_read", "inbox_not_read"]] = Field(
        default_factory=list, description="What could not be read: the stored alerts' "
        "records, or the inbox your signal rules read.")


class WatchRuleCompileRequest(_Model):
    text: str = Field(min_length=1, max_length=300, description="The rule in plain words.")


class WatchRuleDraft(_Model):
    """The compiled rule shown back for confirmation; nothing is kept."""
    text: str
    spec: dict[str, Any]
    description: str = Field(description="What the rule will do, in plain words.")
    markings: list[str] = Field(description="The markings the figures it reads carry.")
    compiled_by: Literal["grammar", "model"]
    digest: str = Field(description="Send it back with the spec to confirm this very rule.")


class WatchRuleRequest(_Model):
    text: str = Field(min_length=1, max_length=300)
    spec: dict[str, Any]
    digest: str = Field(min_length=1, max_length=64)


class WatchRuleDeleted(_Model):
    rule_id: str
    deleted: bool


class WatchReadRequest(_Model):
    alert_ids: list[str] = Field(max_length=500)


class WatchReadResult(_Model):
    marked: int


# ---- proactive suggestions ("needs your attention: what to do") -------------------------

class DraftTo(_Model):
    name: Optional[str] = None
    address: Optional[str] = Field(None, description="Only an address the trail cleared "
                                                     "for this reader (a vendor-side sender "
                                                     "of a message it may open); else null.")
    basis: str = Field(description="Where the recipient comes from, or what is missing.")
    source: Optional[Source] = None


class DraftFact(_Model):
    fact: str
    value: str
    source: Source


class SuggestionDraft(_Model):
    """A message a person may copy, edit and send themselves: worded only from cited values
    this reader may open, never from a message's text. Never sent by the Workbench."""
    status: Literal["draft_not_sent"] = "draft_not_sent"
    sent: Literal[False] = False
    channel: Literal["email", "internal_note"]
    audience: Literal["vendor", "customer", "internal"]
    to: DraftTo
    subject: str
    body: str
    copy_check: Optional[CopyCheck] = None
    facts: list[DraftFact] = Field(default_factory=list, description="Each stated fact "
                                                                     "and its source.")
    review: Optional[str] = None


class SuggestionEta(_Model):
    answer: Literal["yes", "no", "possibly", "conflicting", "hidden", "unknown"] = Field(
        description="ETA confirmed by the vendor? Unknown states are 'unknown', never yes.")
    when: Optional[str] = Field(None, description="The vendor's confirmed date (yes only, "
                                                  "and only beside a source you can open).")
    in_mail: bool = Field(False, description="The confirmation is an email.")
    source: Optional[Source] = None
    text: str = ""


class SuggestionReason(_Model):
    text: str
    source: Optional[Source] = None


class SuggestionImpact(_Model):
    amount: Optional[Money] = None
    amount_basis: Optional[str] = None
    amount_suspect: Optional[str] = Field(None, description="Why the total looks wrong in "
                                                            "the source: never ranked by.")
    days_late: Optional[int] = None
    days_at_risk: Optional[int] = Field(None, description="The worst customer order's days "
                                        "at risk (a lower bound).")
    orders_at_risk: int = Field(0, ge=0)
    orders: list[ObjectRef] = Field(default_factory=list)


class SuggestionConfidence(_Model):
    level: Literal["high", "medium", "low"]
    why: str


ActionKind = Literal["send_email", "reply_in_thread", "forward", "teams_message",
                     "create_follow_up", "mark_done", "snooze", "dismiss", "assign"]
ActionStatus = Literal["pending", "sent", "failed", "unknown", "dry_run", "follow_up",
                       "done", "snoozed", "dismissed", "assigned"]


class CardActionOffer(_Model):
    """An action a card offers (``operating.card_actions``). Outbound ones send only after
    a preview and an explicit confirm by the signed-in person."""
    kind: ActionKind
    label: str
    outbound: bool


class ActionAttachment(_Model):
    """A file a message carries: named by its upload (the reader's own kept file); the
    name, type, size and SHA-256 are read from the file itself, never from an edit."""
    upload_id: str = Field(min_length=1, max_length=80)
    name: Optional[str] = Field(None, max_length=255)
    content_type: Optional[str] = Field(None, max_length=200)
    size: Optional[int] = None
    sha256: Optional[str] = Field(None, max_length=64)


class ActionPayload(_Model):
    """An action's fields. Outbound: to, cc, subject (a new email only), body, and the
    cited message a reply or forward answers (``in_reply_to``, not editable) or the Teams
    chat. Local: a follow-up's due date and note, a snooze's end, a dismissal's reason."""
    to: Optional[list[str]] = Field(None, max_length=20)
    cc: Optional[list[str]] = Field(None, max_length=20)
    subject: Optional[str] = Field(None, max_length=1000)
    body: Optional[str] = Field(None, max_length=20000)
    in_reply_to: Optional[str] = Field(None, max_length=4096)
    thread_recipients: Optional[list[str]] = Field(
        None, max_length=50, description="Who a reply reaches as Graph addresses it (the "
        "message's Reply-To, else its sender), read from the message; never edited.")
    chat_id: Optional[str] = Field(None, max_length=300)
    due: Optional[str] = Field(None, max_length=10)
    until: Optional[str] = Field(None, max_length=10)
    reason: Optional[str] = Field(None, max_length=2000)
    note: Optional[str] = Field(None, max_length=2000)
    assignee: Optional[str] = Field(None, max_length=320, description="Assign to: a "
                                    "colleague's address (kept in the Workbench only).")
    attachments: Optional[list[ActionAttachment]] = Field(
        None, max_length=5, json_schema_extra=_optional, description="The files the "
        "message carries (a filled form's reply): only the card's own; an edit may take "
        "one off, never add one.")


class ActionRequest(_Model):
    card_id: str = Field(min_length=1, max_length=200)
    kind: ActionKind
    payload: Optional[ActionPayload] = Field(None, description="The person's edits; "
                                             "absent: the drafted payload.")


class ActionConfirm(ActionRequest):
    confirm: bool = Field(description="True only from the person's own Send/Confirm click.")
    idempotency_key: str = Field(min_length=16, max_length=80, pattern=r"^[A-Za-z0-9_-]+$",
                                 description="One per dialog: a second click returns the "
                                             "first result and never sends twice.")
    payload_hash: Optional[str] = Field(None, max_length=64, description="The preview's "
                                        "hash (outbound): what the person saw is what goes.")
    confirm_unknown_domains: bool = False
    checked_sent_items: bool = Field(False, description="The person checked Sent Items "
                                     "after an unknown outcome and the message is not there.")


class ActionCitation(_Model):
    fact: str
    value: str
    handle: str
    present: bool = Field(True, description="The final text still states this value.")


class GraphRequest(_Model):
    method: Literal["POST"]
    url: str
    body: dict[str, Any]


class TeamsChat(_Model):
    name: str
    chat_id: str


class EmailDraftRequest(_Model):
    """Draft an email carrying a brief or answer and its chart(s), for confirm-before-send."""
    title: str = Field(min_length=1, max_length=200)
    summary: str = Field("", max_length=8000)
    to: Optional[str] = Field(None, max_length=254)
    also_to: list[str] = Field(default_factory=list, max_length=19, description="Further "
                               "recipients after ``to`` (an answer's drafted email).")
    cc: list[str] = Field(default_factory=list, max_length=20)
    body: Optional[str] = Field(None, max_length=20000, description="The email's own body "
                                "as drafted (an answer's ```email block): sent as written "
                                "in place of the summary; with no ``to`` the card proposes "
                                "no recipient.")
    charts: list[dict[str, Any]] = Field(default_factory=list)
    citations: list[dict[str, Any]] = Field(default_factory=list)
    format: Literal["xlsx", "docx", "pptx", "pdf"] = "xlsx"
    attach_file: bool = False
    attachment_file_id: Optional[str] = Field(
        None, pattern=r"^f_[0-9a-f]{24}$", json_schema_extra=_optional,
        description="A file of yours to attach (one the model made for this brief, "
                    "``POST /api/model-files``): a Word, PowerPoint or PDF attachment is made "
                    "that way, then attached here.")


class EmailDraftPrepared(_Model):
    """A prepared brief/answer email card ready for /api/actions/preview and confirm."""
    card_id: str
    kind: Literal["send_email"] = "send_email"
    subject: str
    body: str
    to: Optional[str] = None
    also_to: list[str] = Field(default_factory=list)
    cc: list[str] = Field(default_factory=list)
    attachment_name: Optional[str] = None
    upload_id: Optional[str] = None


class ActionPreview(_Model):
    """The exact final payload and every check of it; nothing is done by a preview."""
    card_id: str
    kind: ActionKind
    label: str
    outbound: bool
    sender: Optional[str] = Field(None, description="Your own mailbox, the only sender.")
    payload: ActionPayload
    payload_hash: str
    citations: list[ActionCitation] = Field(default_factory=list)
    uncited: list[str] = Field(default_factory=list, description="Dates or quantities no "
                               "citation backs: blocking.")
    unknown_domains: list[str] = Field(default_factory=list, description="Recipient domains "
                                       "outside the known ones: need one more confirm.")
    problems: list[str] = Field(default_factory=list, description="Why it cannot be done.")
    missing: list[str] = Field(default_factory=list, description="What a live send lacks; "
                               "with any, confirming records a dry run and sends nothing.")
    request: Optional[GraphRequest] = None
    teams_chats: list[TeamsChat] = Field(default_factory=list)


class ActionResult(_Model):
    card_id: str
    kind: ActionKind
    status: ActionStatus
    text: str
    at: str
    seq: int
    missing: list[str] = Field(default_factory=list)
    replayed: bool = Field(False, description="The same confirm again: the first result, "
                                              "nothing done twice.")
    request: Optional[GraphRequest] = None


class PlaybookAddress(_Model):
    address: str
    source: str = Field(description="The citation the address is read from.")


class PlaybookEmail(_Model):
    """A drafted message to the record's outside party (never sent here: it goes only
    through ``/api/actions/preview`` and your confirm, ``card_id`` = the playbook's id)."""
    channel: Literal["email"]
    party: Optional[str] = None
    to: Optional[PlaybookAddress] = None
    subject: str
    body: str
    status: Literal["draft_not_sent"]
    copy_check: Optional[CopyCheck] = None


class PlaybookOwner(_Model):
    name: str
    address: Optional[str] = None
    link: str


class PlaybookTeams(_Model):
    """A drafted Teams note to the record's internal owner, when the ontology knows them."""
    channel: Literal["teams"]
    owner: Optional[PlaybookOwner] = None
    owner_known: bool
    why_no_owner: Optional[str] = None
    body: str
    status: Literal["draft_not_sent"]


class PlaybookChange(_Model):
    """The change a person makes in the source system themselves: the Workbench never
    writes BC, the Portal or MC (``writes`` is 0)."""
    system: str
    do_this: str
    field: str
    value: Optional[str] = None
    value_basis: str
    writes: Literal[0]
    by: str


class PlaybookLink(_Model):
    system: str
    url: Optional[str] = None
    status: Literal["ready", "not_configured"]
    reason: Optional[str] = None


class PlaybookFact(_Model):
    fact: str
    value: str
    citation: str


class AlertPlaybook(_Model):
    """One alert's ready-to-use next steps (``operating.alert_playbooks``), worded from its
    own cited sources as you read them. Nothing is sent or written by reading it."""
    id: str = Field(description="The card id the actions (``/api/actions/*``) take.")
    alert_id: str
    event_type: str
    kind: Optional[str] = None
    object_id: str
    object_type: str
    summary: Optional[str] = None
    email: Optional[PlaybookEmail] = None
    teams: Optional[PlaybookTeams] = None
    change: Optional[PlaybookChange] = None
    links: list[PlaybookLink] = Field(default_factory=list)
    local: list[ActionKind] = Field(default_factory=list)
    offers: list[CardActionOffer] = Field(default_factory=list)
    facts: list[PlaybookFact] = Field(default_factory=list)
    rests_on: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    sent: Literal[False]
    writes: Literal[0]


class RecordPackDocument(_Model):
    family: str = Field(description="What the document is, from its title words (invoice, "
                        "packing_slip, bol, pod, coa, order_confirmation, tracking, ...).")
    label: str
    title: Optional[str] = None
    kind: str = Field(description="attachment, sharepoint_file, original, email or record.")
    date: Optional[str] = None
    via: str = Field(description="The record it was found around (the pack's or a linked one).")
    url: Optional[str] = None
    citation: str


class RecordPackDraft(_Model):
    """The reply to the record's party listing the documents (never sent here: it goes only
    through ``/api/actions/preview`` and your confirm, ``card_id`` = ``card_id``)."""
    channel: Literal["email"]
    party: Optional[str] = None
    to: Optional[PlaybookAddress] = None
    subject: str
    body: str
    status: Literal["draft_not_sent"]
    copy_check: Optional[CopyCheck] = None
    attach: list[str] = Field(default_factory=list, description="Citations of the documents "
                              "to attach when you send it.")


class MeetingFollowUp(_Model):
    """A meeting's follow-up page (``operating.meeting_followup.page``): summary, cited
    decisions, action items with their prepared work, open questions, risks and status.
    Nothing in it is sent or written."""
    follow_up: dict[str, Any]


class MyActionItems(_Model):
    """One person's meeting action items (only that person and each meeting's organiser)."""
    person: Optional[str] = None
    items: list[dict[str, Any]]
    stale_since: Optional[str] = _stale_since()
    read_at: Optional[str] = _read_at()


class RecordPack(_Model):
    """The documents a customer or supplier usually asks for about one record, found around
    it and its linked records as you may read them, with a drafted reply."""
    object_id: str
    object_type: str
    label: str
    documents: list[RecordPackDocument] = Field(default_factory=list)
    expected: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    missing_labels: list[str] = Field(default_factory=list)
    records_read: int
    links: list[PlaybookLink] = Field(default_factory=list)
    card_id: Optional[str] = Field(None, description="The card the actions take; null when the "
                                   "record's id is too long for a card.")
    draft: RecordPackDraft
    draft_missing: list[str] = Field(default_factory=list)
    offers: list[CardActionOffer] = Field(default_factory=list)
    gaps: list[dict[str, str]] = Field(default_factory=list)
    basis: str
    sent: Literal[False]
    writes: Literal[0]


class ApprovalNudge(_Model):
    channel: Literal["email", "teams"]
    to: list[dict[str, str]] = Field(default_factory=list)
    subject: str
    body: str
    status: Literal["draft_not_sent"]
    copy_check: Optional[CopyCheck] = None
    sent: Literal[False]


class ApprovalItem(_Model):
    id: str
    kind: str
    channel: str
    summary: Optional[str] = None
    family: Optional[str] = None
    asked_by: Optional[str] = None
    waiting_on: list[str] = Field(default_factory=list)
    days: int
    aging: str
    object_id: Optional[str] = None
    citations: list[str] = Field(default_factory=list)
    nudge: ApprovalNudge
    card_id: Optional[str] = Field(None, description="The nudge's card for ``/api/actions/*``.")
    offers: list[CardActionOffer] = Field(default_factory=list)


class ApprovalGroup(_Model):
    waiting_on: str
    count: int
    oldest_days: int
    items: list[ApprovalItem]


class ApprovalsQueue(_Model):
    """Every pending approval on your own alert list (mail asks no one answered, Mission
    Control gates), grouped by who it waits on, oldest first, each with a nudge drafted.
    Nothing is sent or written."""
    as_of: str
    total: int
    by_aging: dict[str, int] = Field(default_factory=dict)
    groups: list[ApprovalGroup] = Field(default_factory=list)
    sent: Literal[0]
    writes: Literal[0]
    stale_since: Optional[str] = _stale_since()
    read_at: Optional[str] = _read_at()
    reading: bool = _reading()


class ReplyQuestion(_Model):
    ask: str
    options: list[dict[str, Any]] = Field(default_factory=list)


class ReplyLine(_Model):
    id: str
    kind: str
    summary: Optional[str] = None
    channel: str
    sent: Optional[str] = None
    subject: Optional[str] = None
    days: int
    records_named: dict[str, int] = Field(default_factory=dict)
    customer_tier: Optional[str] = None
    chases: int = 0
    rank: list[int] = Field(default_factory=list)
    new_inquiry: bool = Field(False, description="A first question from a domain we never "
                              "mailed (a prospect): low priority, listed last.")
    object_id: Optional[str] = None
    citations: list[str] = Field(default_factory=list)
    draft: ApprovalNudge
    draft_state: Literal["ready", "drafting", "queued"] = Field(
        "queued", description="The model's draft: ``ready`` (on ``draft``, or a question in "
        "``your_call``), ``drafting`` (being written), ``queued`` (the holding reply until "
        "it is written).")
    draft_note: Optional[str] = Field(
        None, description="The drafter's one line to the person beside a ready reply: what a "
        "[bracketed blank] in it needs, or what was checked.")
    draft_warning: Optional[str] = Field(
        None, description="The outbound check's warning on a ready reply someone outside the "
        "company reads (it names another party's order, PO, invoice, name or price, or could "
        "not be checked): shown with the draft, read before any send.")
    drafted_by: Optional[Literal["model"]] = None
    your_call: Optional[ReplyQuestion] = Field(
        None, description="A question only you can answer, with each answer's reply.")
    card_id: Optional[str] = Field(None, description="The reply's card for ``/api/actions/*``.")
    offers: list[CardActionOffer] = Field(default_factory=list)


class ReplyTriage(_Model):
    """What needs your reply today: your own mail and one-to-one chats where someone asked
    you something you have not answered, heaviest first (records named, the customer's
    tier, repeat chases, days waited), each with a holding reply drafted. Only your own
    mailbox; nothing is sent or written."""
    as_of: str
    total: int
    lines: list[ReplyLine] = Field(default_factory=list)
    sent: Literal[0]
    writes: Literal[0]
    stale_since: Optional[str] = _stale_since()
    read_at: Optional[str] = _read_at()
    reading: bool = _reading()


class WorkloadTeam(_Model):
    team: str
    awaiting_reply: Optional[int] = Field(None, description="Null when fewer than three "
                                          "people make up the team (it would name one).")
    tasks: int
    alerts: int
    suppressed: bool = False


class WorkloadPerson(_Model):
    person: str
    name: Optional[str] = Field(None, description="From the team snapshot; null when the "
                                "snapshot does not name them.")
    team: str
    self: bool
    awaiting_reply: int
    tasks: int
    alerts: int


class Workload(_Model):
    """Who is overloaded: open threads awaiting reply, open tasks and other alerts, counted
    per team; per person only your own counts and those of the teams the owner granted you.
    Counts only, never message content."""
    teams: list[WorkloadTeam] = Field(default_factory=list)
    people: list[WorkloadPerson] = Field(default_factory=list)
    granted_teams: list[str] = Field(default_factory=list)
    stale_since: Optional[str] = _stale_since()
    read_at: Optional[str] = _read_at()


class WorkloadGrants(_Model):
    """The owner's assignment: each person's team, and the teams each manager sees per
    person (Entra object ids, team codes in capitals)."""
    teams: dict[str, str] = Field(default_factory=dict)
    managers: dict[str, list[str]] = Field(default_factory=dict)


class WorkloadGrantPerson(_Model):
    oid: str = Field(description="Their Entra object id (the owner's sheet only).")
    name: Optional[str] = Field(None, description="From the team snapshot; null when they "
                                "are in the grants but not in the snapshot.")
    team: Optional[str] = None
    sees: list[str] = Field(default_factory=list, description="The teams whose people they "
                            "see one by one on Workload.")
    in_snapshot: bool = True


class WorkloadGrantSheet(_Model):
    """The owner's workload grant editor: the people the exclusion clears, each with their
    team and the teams they see per person. ``held_back`` counts grant entries for people the
    sheet never shows (the owner, the hidden list, the excluded); saving keeps them."""
    people: list[WorkloadGrantPerson] = Field(default_factory=list)
    teams: list[str] = Field(default_factory=list)
    held_back: int = 0


class TeamPerson(_Model):
    """One person's row of the Team view. ``key`` is an opaque handle for the drill-down
    (never an object id, a name or an address)."""
    key: str
    name: str = Field(description="Their Teams display name, else a calendar's name for them, "
                      "else their address's local part; never an id.")
    team: Optional[str] = None
    roles: list[str] = Field(default_factory=list)
    self: bool = False
    shared: bool = Field(False, json_schema_extra=_optional, description=(
        "A shared mailbox or an account with no one on record behind it (``team_accounts``): "
        "listed apart from the people, out of their count and rankings."))
    d7: dict[str, int] = Field(default_factory=dict, description="Counts per channel, last 7 "
                               "days (mail_sent, mail_received, teams, meetings, mc_approvals, "
                               "mc_questions, mc_tasks, planner, sharepoint, bc, portal, sage).")
    d28: dict[str, int] = Field(default_factory=dict, description="The same, last 28 days.")
    awaiting_reply: int = 0
    tasks: int = 0
    alerts: int = 0
    alerts_closed: int = Field(0, description="Their alerts closed in the last 28 days.")
    alerts_closed_7: int = Field(0, json_schema_extra=_optional,
                                 description="Their alerts closed in the last 7 days.")
    reply_minutes_7: Optional[int] = Field(None, description="Median minutes to reply to a "
                                           "message addressed to them, last 7 days.")
    reply_minutes_28: Optional[int] = None
    replies_7: int = Field(0, json_schema_extra=_optional,
                           description="Replies to asks addressed to them, last 7 days.")
    replies_28: int = 0
    trend: list[int] = Field(default_factory=list, description="Everything they did per day, "
                             "the last 28 days, oldest first.")
    hours: list[int] = Field(default_factory=list, description="Messages sent per hour of the "
                             "day (US Eastern), last 28 days.")
    standing: Optional["TeamStanding"] = Field(None, json_schema_extra=_optional, description=(
        "Their standing in their role as the model judged it when the Team reader asked "
        "(``TeamView.panels``); null until it was asked or when the model did not place them."))
    standing_7: Optional["TeamStanding"] = Field(None, json_schema_extra=_optional, description=(
        "Not served (always null): the model's standing is one answer, over the window it "
        "states (``standing``)."))
    weeks: list["TeamTrackerWeek"] = Field(default_factory=list, description="The weekly "
                                           "tracker: the last four Monday weeks, the current "
                                           "one last.")


class TeamStanding(_Model):
    """Where a person stands among the people of their role, as the Ask model judged it when
    the Team reader asked (``operator_api.panel_answers``: the Most output and Needs support
    panels): the model's place for them within the role it named, and why, in its words.
    Null fields: the model did not place them in that list."""
    role: str
    compared_with: str
    of: Optional[int] = Field(None, description="How many the model placed in this role, "
                              "Most output.")
    output_rank: Optional[int] = Field(None, description="1 = most output in the role, the "
                                       "model's order.")
    need_rank: Optional[int] = Field(None, description="1 = most in need of support in the "
                                     "role, the model's order.")
    need_of: Optional[int] = Field(None, json_schema_extra=_optional,
                                   description="How many the model placed in this role, "
                                               "Needs support.")
    closed: Optional[int] = None
    replies: Optional[int] = None
    handled: Optional[int] = None
    reply_minutes: Optional[int] = None
    waiting: Optional[int] = None
    why: str = Field("", description="The model's words for the Most output place.")
    need_why: Optional[str] = Field(None, json_schema_extra=_optional,
                                    description="The model's words for the Needs support place.")


class TeamTrackerWeek(_Model):
    """One week of a person's tracker (internal; the owner never appears)."""
    week: str = Field(description="The week's Monday (ISO date, US Eastern).")
    to: str = Field(description="Its last day counted (the snapshot's day for the current week).")
    partial: bool = Field(False, description="The week is not over yet.")
    done: int = Field(0, description="Everything they sent or did: mail sent, Teams messages, "
                      "meetings and each system's recorded actions.")
    received: int = Field(0, description="Mail they received.")
    closed: int = Field(0, description="Their alerts closed that week.")
    reply_minutes: Optional[int] = Field(None, description="Median minutes to reply that week.")
    replies: int = 0
    saved_minutes: Optional[int] = Field(None, description="Minutes the Workbench saved them "
                                         "(the work log's estimate); null when not counted.")


TeamPerson.model_rebuild()


class SystemCoverage(_Model):
    system: str
    share: float = Field(description="Share of the system's actions by people that are tied "
                         "to a person (0..1); the rest name no user we can match.")
    actions: int


class TeamView(_Model):
    """The Team view: per person, activity in every captured system over 7 and 28 days,
    open work, reply time, a daily trend and busiest hours. The owner and the named Team
    readers see everyone; every other reader only their own row. The owner and the people
    the exclusion does not clear are in no row and no count, for every reader."""
    scope: Literal["everyone", "self"]
    as_of: Optional[str] = Field(None, description="When the activity was counted (ISO).")
    window_to: Optional[str] = None
    state: Literal["ready", "not_built", "blocked"]
    people: list[TeamPerson] = Field(default_factory=list)
    coverage: list[SystemCoverage] = Field(default_factory=list)
    note: str
    stale_since: Optional[str] = _stale_since()
    read_at: Optional[str] = _read_at()
    panels: list[PanelAnswer] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="The Most output and Needs support panels: the model's standings when "
                    "you asked them (each person's ``standing``), with their state.")


class TeamItem(_Model):
    id: str
    bucket: Literal["awaiting_reply", "tasks", "alerts"]
    kind: str
    title: str
    counterpart: Optional[str] = None
    age_days: Optional[int] = None
    channel: Optional[str] = None
    waiting_on: str = Field(description="The person's name for a thread awaiting their reply; "
                            "else the departments that answer it.")
    snippet: Optional[str] = None
    record_id: Optional[str] = None
    record_type: Optional[str] = None


class TeamDay(_Model):
    day: str
    counts: dict[str, int] = Field(default_factory=dict)


class TeamPartner(_Model):
    key: Optional[str] = Field(None, description="Their drill-down handle, when you may open "
                               "their row.")
    name: str
    n: int


class TeamPersonDetail(_Model):
    """One person's drill-down: their row, every day of the last 28 across systems, who they
    work with most, and their open items (what you may open through the normal path; marked
    items stay counted in ``withheld``, never shown)."""
    person: TeamPerson
    timeline: list[TeamDay] = Field(default_factory=list)
    partners: list[TeamPartner] = Field(default_factory=list)
    items: list[TeamItem] = Field(default_factory=list)
    withheld: int = 0
    truncated: bool = False
    items_unread: bool = Field(False, json_schema_extra=_optional, description=(
        "The open items could not be read just now (a busy or slow read): the rest of the panel stands."))


class LabelChange(_Model):
    id: str
    kind: str
    state: Optional[str] = None
    requested_on: Optional[str] = None
    approved_on: Optional[str] = None
    done_on: Optional[str] = None
    done_by: Optional[str] = None
    channel: Optional[str] = None
    days: Optional[int] = None
    stale: bool
    no_approval: bool
    summary: Optional[str] = None
    citations: list[str] = Field(default_factory=list)


class LabelChanges(_Model):
    """An item's label and artwork changes on your alert list: requested, approved, done,
    stale, changed with no approval."""
    object_id: str
    total: int
    by_state: dict[str, int] = Field(default_factory=dict)
    stale: int
    no_approval: int
    changes: list[LabelChange] = Field(default_factory=list)


class LabelRevision(_Model):
    id: str
    revision: Optional[str] = None
    rank: int = 0
    name: Optional[str] = None
    first_seen: Optional[str] = None
    channels: list[str] = Field(default_factory=list)
    approved_on: Optional[str] = None
    approved_by: Optional[str] = Field(None, description="The approving message's sender.")
    current: bool
    superseded_on: Optional[str] = None
    citations: list[str] = Field(default_factory=list)


class LabelRevisionFamily(_Model):
    family: str
    current: Optional[str] = None
    current_approved: bool
    revisions: list[LabelRevision] = Field(default_factory=list)


class LabelRevisionOnOrder(_Model):
    id: str
    name: Optional[str] = None
    revision: Optional[str] = None
    current: Optional[str] = None
    superseded_on: Optional[str] = None
    summary: Optional[str] = None
    citations: list[str] = Field(default_factory=list)


class LabelRevisions(_Model):
    """A record's label and artwork revisions on your alert list, newest first per file
    (current: the highest you can see), who approved each and when; on an order, the
    superseded revisions it points at."""
    object_id: str
    revisions: int
    unapproved_current: int
    families: list[LabelRevisionFamily] = Field(default_factory=list)
    superseded_on_orders: list[LabelRevisionOnOrder] = Field(default_factory=list)


class ActionStates(_Model):
    cards: dict[str, ActionResult] = Field(default_factory=dict, description="Each card's "
                                           "latest action by you.")


class ActionLogRow(ActionResult):
    card_label: str
    actor: str = Field(description="Who confirmed it (their name).")
    actor_email: Optional[str] = Field(None, description="Their own mailbox, the sender.")
    to: list[str] = Field(default_factory=list)
    cc: list[str] = Field(default_factory=list)
    subject: Optional[str] = None
    payload_hash: str
    citations: list[ActionCitation] = Field(default_factory=list)
    http_status: Optional[int] = None


class ActionsLog(_Model):
    """Your confirmed actions, newest first, from the append-only actions journal."""
    rows: list[ActionLogRow] = Field(default_factory=list)


class ProactiveSuggestion(_Model):
    """One record that needs attention: what we noticed, how we know, what to do and a
    draft message (never sent)."""
    id: str
    kind: Literal["vendor_chase", "customer_update", "margin_review"]
    event_types: list[str] = Field(default_factory=list)
    rank: int = Field(ge=0)
    headline: str
    subject: ObjectRef
    impact: SuggestionImpact
    eta: Optional[SuggestionEta] = None
    reasoning: list[SuggestionReason] = Field(default_factory=list)
    action: NextAction
    draft: Optional[SuggestionDraft] = None
    confidence: SuggestionConfidence
    missing: list[str] = Field(default_factory=list)
    acknowledged: bool = False
    new: bool = False
    actions: list[CardActionOffer] = Field(default_factory=list,
                                           json_schema_extra=_optional)


class Suggestions(_Model):
    """What needs your attention and what to do about it, ranked by impact (customer
    orders held up, money within its currency, days late); every other open finding is
    counted by type. Suggestions only: nothing is sent or written."""
    status: Literal["read", "not_configured", "unavailable"]
    total: int = Field(ge=0, description="Records with a suggestion (all, not only shown).")
    more: int = Field(0, ge=0)
    by_kind: dict[str, int] = Field(default_factory=dict)
    collapsed: dict[str, int] = Field(default_factory=dict, description="Open findings of "
                                      "other types (no drafted action), counted per type.")
    items: list[ProactiveSuggestion] = Field(default_factory=list)
    rank_basis: str = ""
    note: str
    as_of: Optional[str] = None
    complete: bool = False
    sent: Literal[False] = False
    stale_since: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="Set when the server could not read this page in time and serves the "
                    "last page it read for this same reader: when that page was read "
                    "(ISO). It is refreshed in the background.")
    reading: bool = _reading()


# ---- briefs (operating/briefs.py): meeting prep and the weekly review ---------------------

class BriefRow(_Model):
    label: str
    detail: Optional[str] = None
    who: Optional[str] = Field(None, description="Who sent a mail or Teams thread, as you may "
                                                 "read their person record; only once the "
                                                 "people exclusion is loaded.")
    date: Optional[str] = Field(None, description="ISO date the row is about, when cited.")
    amount: Optional[Money] = Field(None, description="Finance readers only; per currency.")
    object: Optional[ObjectRef] = None
    sources: list[Source] = Field(default_factory=list)


class BriefFigure(_Model):
    label: str
    value: Optional[str] = Field(None, description="Decimal string; null when not readable.")
    unit: Literal["records", "money", "percent"]
    currency: Optional[str] = None
    previous: Optional[str] = Field(None, description="The same figure the week before.")
    delta: Optional[str] = Field(None, description="value - previous (signed decimal).")
    note: Optional[str] = None
    sources: list[Source] = Field(default_factory=list)


class BriefSection(_Model):
    key: str
    title: str
    state: Literal["shown", "empty", "partial", "finance_marked", "quality_marked", "unread",
                   "blocked", "not_available"] = Field(
        description="finance_marked / quality_marked: shown only to a reader holding finance "
                    "/ quality_controlled (the same whatever the data holds); partial: a read "
                    "limit was reached or a part was not readable; unread: its source (the "
                    "alert list, or your item access) could not be read, so the section may still have "
                    "items; blocked: the people exclusion is not loaded, so no mail, "
                    "Teams, meeting or Planner line is shown; not_available: the data it needs "
                    "is not captured yet (the note says what).")
    note: Optional[str] = None
    rows: list[BriefRow] = Field(default_factory=list)
    more: int = Field(0, description="Rows you may read beyond those listed.")
    more_href: Optional[str] = Field(None, json_schema_extra=_optional, description="Where "
                                     "every row opens (an app path), when the section has one.")
    figures: list[BriefFigure] = Field(default_factory=list)


class BriefGap(_Model):
    code: str
    state: str
    subject: str
    detail: str


class Brief(_Model):
    """A meeting prep brief or a weekly review, generated from
    the records you may read (no model call). Every row and figure cites its sources;
    nothing hidden is counted."""
    kind: Literal["meeting", "weekly"]
    title: str
    subject: Optional[ObjectRef] = None
    subject_sources: list[Source] = Field(default_factory=list)
    when: Optional[str] = None
    as_of: str
    parties: list[ObjectRef] = Field(default_factory=list)
    possible_parties: list[ObjectRef] = Field(
        default_factory=list, description="Lead-tier matches (a domain only): never read.")
    sections: list[BriefSection]
    gaps: list[BriefGap] = Field(default_factory=list)
    basis: str
    summary_question: Optional[str] = Field(
        None, description="A question for /api/ask (the answer path with its claim checks) "
                          "that summarises this brief; optional.")
    stored_at: Optional[str] = Field(
        None, description="When a finished week's review was generated and kept; served "
                          "again only while your grant is the same and every source it shows "
                          "still opens for you.")
    stale_since: Optional[str] = _stale_since()
    read_at: Optional[str] = _read_at()
    reading: bool = _reading()
    ready_about: Optional[str] = Field(
        None, json_schema_extra=_optional, description=(
            "With ``reading``: about when the review will be ready (ISO), from the time "
            "this server took to build the last reviews; absent when it has none yet."))


class MeetingInvitee(_Model):
    """One person on a calendar invitation, as the invitation lists them (directory facts
    every employee sees; the people exclusion decided before it is shown)."""
    name: str
    address: Optional[str] = None
    role: Literal["organizer", "required", "optional", "resource"]
    response: Optional[Literal["accepted", "declined", "tentativelyaccepted", "none",
                               "notresponded", "organizer"]] = None
    outside: bool = Field(False, description="Their address is outside the mailbox's domain.")
    sources: list[Source] = Field(default_factory=list)


class MeetingOpenItem(_Model):
    """An open action item from an earlier meeting of the same series (the meeting
    autopilot's tracked items the reader may see)."""
    label: str
    detail: Optional[str] = None
    date: Optional[str] = None
    sources: list[Source] = Field(default_factory=list)


class UpcomingMeeting(_Model):
    object: ObjectRef
    start: Optional[str] = None
    end: Optional[str] = None
    all_day: bool = False
    location: Optional[str] = None
    online: bool = False
    join_url: Optional[str] = Field(None, description="The Teams join link (teams.microsoft.com "
                                                      "only).")
    outlook_url: Optional[str] = Field(None, description="The event in the reader's own Outlook "
                                       "calendar (only their own calendar's copy opens for them).")
    agenda: Optional[str] = Field(None, description="The invitation's body preview, clipped.")
    organizer: Optional[MeetingInvitee] = None
    attendees: list[MeetingInvitee] = Field(default_factory=list)
    is_organizer: bool = False
    private: bool = Field(False, description="A private or confidential event: its time only.")
    people_withheld: bool = Field(False, description="The people exclusion is not loaded: no "
                                                     "organizer, attendee or agenda shown.")
    parties: list[ObjectRef] = Field(default_factory=list,
                                     description="Customers and suppliers it is linked to.")
    open_items: list[MeetingOpenItem] = Field(default_factory=list)
    brief_url: str
    sources: list[Source] = Field(default_factory=list)


class UpcomingMeetings(_Model):
    meetings: list[UpcomingMeeting]
    calendar_status: Optional[Literal["connected", "blocked", "no_calendar", "not_synced"]] = None
    calendar_note: Optional[str] = None
    stale_since: Optional[str] = _stale_since()
    read_at: Optional[str] = _read_at()
    reading: bool = _reading()


# ---- approve-to-write (operating.write_intents) -------------------------------------------

WriteOperation = Literal["purchase_order_create", "sales_order_create",
                         "purchase_order_line_update", "vendor_note", "customer_note"]
WriteStatus = Literal["prepared", "approved", "would_write", "written", "failed", "pending",
                      "unknown"]


class WritePrepare(_Model):
    """An exact entry for a business system, as an autopilot or a person prepared it."""
    system: Literal["bc", "portal"]
    operation: WriteOperation
    environment: Optional[str] = Field(None, max_length=50,
                                       description="BC environment; absent: Production.")
    company_id: str = Field(min_length=36, max_length=36)
    record_id: Optional[str] = Field(None, max_length=36, description="The record a change "
                                     "or note is for; absent for a new order.")
    payload: dict[str, Any]
    precondition: dict[str, str] = Field(description="etag: the record's @odata.etag as "
                                         "read; party_id: the vendor or customer read.")
    reason: str = Field(min_length=1, max_length=1000)
    citations: list[str] = Field(min_length=1, max_length=20)


class WriteHistoryRow(_Model):
    status: WriteStatus
    at: str
    actor: str


class MyWorkItem(_Model):
    """One piece of work an autopilot prepared: what happened, the prepared work (answer,
    drafted reply, impacted records, recommendation, a dry-run entry), its evidence."""
    item_id: str
    autopilot: str
    label: str
    title: str
    mine: bool = Field(description="Yours (approve here); false: a report's item you see "
                       "through the owner's team grant (view only).")
    happened: dict[str, Any] = Field(default_factory=dict)
    prepared: dict[str, Any] = Field(default_factory=dict)
    citations: list[str] = Field(default_factory=list)
    due_at: str
    created_at: str
    card_id: Optional[str] = Field(None, description="The drafted message's card for "
                                   "``/api/actions/*`` (preview, then your confirm).")
    offers: list[CardActionOffer] = Field(default_factory=list)
    write_ready: bool = Field(False, description="A prepared entry: POST "
                              "``/api/my-work/{item_id}/write`` makes it a dry-run write "
                              "intent for ``/api/writes*``.")
    order_import: bool = Field(False, description="A prepared order with its lines: GET "
                               "``/api/my-work/{item_id}/order-import`` gives it as an import "
                               "file (CSV) for the Portal or Business Central.")


class MyWorkNudge(_Model):
    item_id: str
    title: str
    due_at: str
    text: str


class MyWorkBriefEntry(_Model):
    item_id: str
    title: str


class MyWorkBrief(_Model):
    """The morning brief: decisions waiting, drafts ready, orders to enter, supplier
    follow-ups and ETA slips, as counts and the oldest few items of each."""
    at: str
    counts: dict[str, int] = Field(default_factory=dict)
    top: dict[str, list[MyWorkBriefEntry]] = Field(default_factory=dict)


class MyWorkDigest(_Model):
    open: int
    by_autopilot: dict[str, int] = Field(default_factory=dict)
    due_today: int
    brief: MyWorkBrief | None = None
    mc_approvals: Optional[dict[str, Any]] = Field(None, description=(
        "Your pending Mission Control approval gates per decider, grouped by class "
        "(riskier first), each with the history-based recommendation, the low-risk mark "
        "and its MC task link (``operating.mc_digest``). Read-only: decide in MC."))
    nudges: list[MyWorkNudge] = Field(default_factory=list)


class MyWork(_Model):
    """The work the autopilots prepared for you (and, per the owner's grants, for the people
    of the teams you manage), with your daily digest. Nothing is sent or written."""
    status: Literal["read", "off", "not_scheduled"]
    items: list[MyWorkItem] = Field(default_factory=list)
    digest: MyWorkDigest
    sent: Literal[0]
    writes: Literal[0]
    stale_since: Optional[str] = _stale_since()
    read_at: Optional[str] = _read_at()


AutopilotState = Literal["off", "dry_run", "passed", "live_held", "live"]
AutopilotDecisionKind = Literal["accept", "edit", "reject", "snooze"]
AutopilotItemState = Literal["waiting", "snoozed", "edited", "accepted", "rejected"]


class AutopilotScore(_Model):
    judged: int
    matched: int
    percent: Optional[float] = Field(None, description="matched / judged, one decimal; "
                                     "absent when nothing was judged.")


class AutopilotGatePart(_Model):
    """One scored window the write gate counts for a workflow: fresh days (from the rules'
    ``fresh_from``) or a historical window never used for tuning (the rules'
    ``clean_windows``)."""
    window: list[str] = Field(default_factory=list)
    kind: Literal["fresh", "historical"]
    judged: int
    matched: int


class AutopilotCountdown(_Model):
    """The workflow's way to its write gate: the counts the gate admitted
    (``autopilot_write.gate_counts``), items judged on held-out days (fresh days, or past
    days never tuned on) against the
    ``need_judged`` the gate asks for, and the precision so far against ``need_percent``.
    Recomputed from the counts at every read."""
    judged: int
    matched: int
    need_judged: int
    need_percent: float
    percent: Optional[float] = Field(None, description="matched / judged, one decimal; "
                                     "absent when nothing was judged.")
    passes: bool
    window: list[str] = Field(default_factory=list)
    data_end: Optional[str] = None
    run: Optional[str] = Field(None, description="The scorer run these counts came from.")
    refused: Optional[str] = Field(None, description="Why the role's newest scorer run was "
                                   "not admitted (status:partial, not_held_out, counts...): the "
                                   "counts are then an earlier run's. Absent when it was.")
    refused_run: Optional[str] = None
    parts: list[AutopilotGatePart] = Field(default_factory=list, description="The scored "
                                           "windows summed into these counts, oldest first.")
    judged_score: Optional["AutopilotScoreBar"] = Field(
        None, json_schema_extra=_optional, description="The judged precision of the "
        "workflow's category on held-out days (``operating.autopilot_judged``), which Auto "
        "rests on: ``passes`` needs it to pass too. Absent: none on record.")


class AutopilotWorkflowRow(_Model):
    """One workflow of one role (a ``person:`` role is one person's whole day): its replay
    scores, its write state and how many of its people switched it on."""
    role: str
    person: Optional[str] = Field(None, description="The person id of a person role.")
    workflow: str
    dev: Optional[AutopilotScore] = Field(None, description="Replay on tuning days.")
    fresh: Optional[AutopilotScore] = Field(None, description="Replay on held-out days "
                                            "(the write gate's counts).")
    n: int = Field(description="Items judged: fresh when scored, else dev.")
    state: AutopilotState = Field(description="off: switched off; dry_run: gate not "
                                  "passed; passed: passed, nobody it acts for switched it "
                                  "on; live_held: someone switched it on, held by the host's "
                                  "master switch; live: acts for whoever switched it on.")
    on: bool = Field(description="False when the owner switched this workflow off.")
    switched_on: int = Field(0, json_schema_extra=_optional, description="People of this row who switched it on for "
                             "themselves and have not paused (only yourself unless you are "
                             "the owner or an admin).")
    missing: list[str] = Field(default_factory=list)
    last_run: Optional[str] = None
    scored_at: Optional[str] = None
    open_items: int = 0
    draft: Optional[bool] = Field(None, json_schema_extra=_optional,
                                  description="Draft mode: prepared for this person before "
                        "the gate passed (operating/autopilot_draft.json). Each item waits "
                        "for their accept; sends and writes keep their own gates.")
    countdown: Optional[AutopilotCountdown] = Field(
        None, json_schema_extra=_optional,
        description="Judged fresh items toward the write gate; absent until the scorer "
                    "published a result for this role.")


class AutopilotActionResult(_Model):
    """One action of an accepted item, in order: what it was and how it ended."""
    kind: str = Field(description="The action kind: bc_write, send_mail, mc_task...")
    system: str = Field(description="The system it writes to: bc, mail, mc... or other.")
    status: str = Field(description="done (went through), unknown or pending (could not be "
                        "confirmed: check before retrying), failed, or why it never ran: "
                        "unavailable, refused, killed, rate_limited, dry_run...")
    reasons: list[str] = Field(default_factory=list)


class AutopilotDecision(_Model):
    decision: AutopilotDecisionKind
    at: str
    by_you: bool
    until: Optional[str] = None
    text: Optional[str] = Field(None, description="The edited draft.")
    note: Optional[str] = None
    outcome: Optional[str] = Field(None, description="The write path's outcome of an "
                                   "accept over all its actions: done (all), partly_done "
                                   "(some, then one was not), unknown (one could not be "
                                   "confirmed: check before retrying), failed, dry_run "
                                   "(recorded only), killed, refused...")
    reasons: list[str] = Field(default_factory=list)
    steps: list[AutopilotActionResult] = Field(
        default_factory=list,
        description="Each action of an accept in order (empty before steps were kept).")
    sent: bool = Field(False, description="The item's email went out: its own send "
                       "action's result is done (an entry before it may have succeeded "
                       "while the send did not).")


class AutopilotMemoryUse(_Model):
    """One memory entry an autopilot draft read (``operator_api.autopilot_context``)."""
    id: int
    kind: Optional[str] = Field(None, description="Set only for the person whose memory it "
                                "is, while they still keep it.")
    text: Optional[str] = Field(None, description="As it stands now in your memory; empty "
                                "for anyone else, or once you deleted or changed it.")


class AutopilotTemplateUse(_Model):
    """The template an autopilot draft used (its closing block)."""
    id: int
    name: Optional[str] = Field(None, description="Set only when you may use the template.")
    doc_type: Optional[str] = None


class AutopilotDraftUse(_Model):
    """What the draft was written with: ``memory`` (shown as "used for this draft") holds
    only the entries that changed the draft; ``related`` the entries read for it that
    changed nothing ("related, not applied")."""
    memory: list[AutopilotMemoryUse] = Field(default_factory=list)
    related: list[AutopilotMemoryUse] = Field(default_factory=list, description="Memory read "
                                              "for this draft that did not change it.")
    template: Optional[AutopilotTemplateUse] = None


class AutopilotItem(_Model):
    """A prepared item with its evidence, its drafted action and your decision."""
    item_id: str
    autopilot: str
    label: str
    title: str
    workflow: str
    system: str = Field(description="mail, teams, mc, bc, sage, portal, filemaker, "
                        "sharepoint, meetings, planner or other.")
    roles: list[str] = Field(default_factory=list)
    owner: str = Field(description="The person id the item was prepared for.")
    mine: bool
    happened: dict[str, Any] = Field(default_factory=dict)
    prepared: dict[str, Any] = Field(default_factory=dict)
    citations: list[str] = Field(default_factory=list)
    due_at: str
    created_at: str
    today: bool = Field(description="Prepared or due today (Toronto day), or past due.")
    state: AutopilotItemState
    decision: Optional[AutopilotDecision] = None
    used_for_draft: Optional[AutopilotDraftUse] = Field(None, description="The memory "
                                                        "entries that changed the draft, those read but not applied, and the template.")
    live: Optional[bool] = Field(None, description="An accept performs this item live now (the "
                       "owner opened its kind to approved writes, or its workflow passed "
                       "its gate and is switched live): it is accepted alone, after a "
                       "confirm, never in a bulk accept.")
    live_kinds: list[str] = Field(default_factory=list, description="The write kinds an "
                                  "accept would perform live.")
    confirm_token: Optional[str] = Field(None, description="Set only in the answer to an "
                                         "accept of a live item without a confirm: send it "
                                         "back with the same accept (within 10 minutes) to "
                                         "perform the item.")


class AutopilotPerson(_Model):
    id: str
    name: str = Field(description="From the person's replay role; empty when no name is on "
                      "record (the role roster holds ids only).")
    you: bool = False
    roles: list[str] = Field(default_factory=list)


class AutopilotSwitches(_Model):
    global_off: bool = Field(description="The write path's global kill switch.")
    master_switch: bool = Field(description="The host's master switch for live writes "
                                "(host configuration, not set from the app).")
    autopilot_off: bool = Field(description="The autopilot itself is switched off: "
                                "nothing new is prepared.")
    workflows_off: list[str] = Field(default_factory=list)


class AutopilotScoreBar(_Model):
    """A workflow's held-out score for one person against the gate's bar. For Auto it is
    the category's judged precision on held-out days (``operating.autopilot_judged``):
    items Auto would have performed, graded right or not by the judge."""
    judged: int
    matched: int
    percent: Optional[float] = None
    need_judged: int
    need_percent: float
    source: Optional[str] = Field(None, json_schema_extra=_optional, description="The "
                                  "judged run the counts come from (set, engine, judge).")
    measured_on: Optional[str] = Field(None, json_schema_extra=_optional, description="The "
                                       "day it was graded (YYYY-MM-DD).")
    window: list[str] = Field(default_factory=list, json_schema_extra=_optional,
                              description="The replayed days: first and last item time.")
    scope: Optional[Literal["you", "team"]] = Field(
        None, json_schema_extra=_optional, description="you: the person's own items; "
        "team: everyone's items (the category's score).")


class AutopilotSuspension(_Model):
    """Why a person's opt-in was switched off by itself: the workflow's score for them
    no longer meets the bar (``below_bar``), too few items are judged (``too_few``), no
    score is on record (``no_score``) or its gate was lost (``gate_lost``)."""
    at: Optional[str] = None
    reason: str
    score: Optional[AutopilotScoreBar] = None


class AutopilotDraftChoice(_Model):
    """Work the autopilot prepares for you: a draft or a prepared action waiting in My work
    for your confirm. On when you switched it on yourself or the owner's Draft file turned
    it on for you; your own off or pause wins over the Draft file. Nothing is sent or
    written by itself."""
    choice: str
    label: str
    on: bool = Field(description="Some or all of it is prepared for you now (not switched "
                     "off or paused by you).")
    partly: bool = Field(False, json_schema_extra=_optional, description="On for only some "
                         "of its workflows (the owner's Draft file turned on part of it).")
    by_owner: bool = Field(False, json_schema_extra=_optional, description="On because the "
                           "owner's Draft file turned it on for you, not your own switch.")
    since: Optional[str] = Field(None, json_schema_extra=_optional, description="When you "
                                 "switched it on yourself (absent when set by the owner).")
    mode: Literal["off", "confirm", "auto"] = Field(
        "off", json_schema_extra=_optional, description="off: nothing prepared; confirm: "
        "prepared in full, one click of yours performs it; auto: performed without the "
        "click for the workflows your replay score earned (the rest still wait for it).")
    auto_ok: bool = Field(False, json_schema_extra=_optional, description="Your replay "
                          "score earned auto for some of it, so auto can be chosen.")
    score: Optional[AutopilotScoreBar] = Field(None, json_schema_extra=_optional,
                                               description="Its replay score for you, "
                                               "against the bar auto needs.")
    conditions: Optional["AutopilotSwitchConditions"] = Field(
        None, json_schema_extra=_optional, description="Your own limits on auto for it "
        "(``operating.assist_switches``); absent: none set.")


class AutopilotSwitchConditions(_Model):
    """Limits on a category's auto: it performs by itself only for these senders, on these
    days, between these times (US Eastern) and for work whose replay score is at least
    this; anything else waits for your click. Empty: no limit beyond the gate and rules."""
    senders: list[str] = Field(default_factory=list, max_length=50, description="Addresses "
                               "or @domains; empty: any sender.")
    days: list[int] = Field(default_factory=list, max_length=7, description="0 = Monday to "
                            "6 = Sunday; empty: every day.")
    start: Optional[str] = Field(None, max_length=5, description="HH:MM, US Eastern.")
    end: Optional[str] = Field(None, max_length=5, description="HH:MM, US Eastern.")
    min_percent: Optional[float] = Field(None, description="Your own bar, percent; never "
                                         "below the gate's.")


class AutopilotConditionsRequest(AutopilotSwitchConditions):
    choice: str = Field(max_length=60, description="One of ``my_drafts``' choices.")


class AutopilotAlwaysRequest(_Model):
    scope: Literal["sender", "category"] = Field(description="sender: auto for this item's "
                                                 "sender in its category; category: auto "
                                                 "for the whole category. Only where your "
                                                 "replay score earned auto.")


class AutopilotOptIn(_Model):
    """One of your workflows you may switch on for yourself: it passed its gate for you,
    or you switched it on before and it was suspended. Off until you switch it on."""
    workflow: str
    eligible: bool = Field(description="It passes its gate for you now.")
    on: bool = Field(description="You switched it on (and it was not suspended since).")
    since: Optional[str] = Field(None, description="When you switched it on.")
    score: Optional[AutopilotScoreBar] = None
    suspended: Optional[AutopilotSuspension] = None


class AutopilotOptInPerson(_Model):
    """Someone who switched a workflow on for themselves (shown to the owner and admins,
    who can see it but cannot switch it for them)."""
    person: str
    workflow: str
    since: Optional[str] = None
    paused: bool = False


class AutopilotDraftsPerson(_Model):
    """Someone who switched one choice of prepared work on for themselves (shown to the
    owner and admins, who can see it but cannot switch it for them)."""
    person: str
    choice: str
    label: str
    by_owner: bool = Field(False, json_schema_extra=_optional, description="On through the "
                           "owner's Draft file, not the person's own switch.")
    partly: bool = Field(False, json_schema_extra=_optional, description="On for only some "
                         "of the choice's workflows.")


class AutopilotGateNotice(_Model):
    """A workflow that passed its fresh gate for a role, which the owner has not yet been
    told of (``operating.autopilot_write.notices``). Information only: it switches nothing
    on; each person switches the workflow on for themselves."""
    role: str
    workflow: str
    passed_at: str


class AutopilotNoticeAck(_Model):
    role: str = Field(min_length=1, max_length=200)
    workflow: str = Field(min_length=1, max_length=200)


class AutopilotOutcomeCounts(_Model):
    """What became of prepared items (``operating.autopilot_outcomes``): each item in one
    class, so the five counts sum to ``items``; shares (percent, one decimal, as text) are
    over ``decided`` (every class but waiting), null with none decided."""
    items: int
    decided: int
    accepted: int
    edited: int
    rejected: int
    ignored: int
    waiting: int
    shares: dict[str, Optional[str]] = Field(default_factory=dict)


class AutopilotOutcomes(AutopilotOutcomeCounts):
    """Counts only, over the prepared items (open and settled) this reader may see."""
    ignored_reasons: dict[str, int] = Field(default_factory=dict)
    by_autopilot: dict[str, AutopilotOutcomeCounts] = Field(default_factory=dict)
    not_listed: dict[str, int] = Field(
        default_factory=dict, description="Items set aside per autopilot because no Workbench list "
        "shows them (Mission Control approvals, decided in Mission Control): never judged.")


class AutopilotArea(_Model):
    """The autopilot area: today's prepared items you may see, per workflow its scores and
    state, the switches (``owner``: you may change them), and your own opt-ins."""
    owner: bool
    gate_notices: Optional[list[AutopilotGateNotice]] = Field(
        None, json_schema_extra=_optional, description="Owner only: each workflow's first "
        "pass of its fresh gate the owner has not acknowledged yet, told once. Absent for "
        "everyone else.")
    switches: AutopilotSwitches
    my_drafts: list[AutopilotDraftChoice] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="What the autopilot prepares for you: off until you switch it on.")
    drafts_switched_on: Optional[list[AutopilotDraftsPerson]] = Field(
        None, json_schema_extra=_optional, description="Owner and admins: who switched "
        "which prepared work on for themselves. Absent for everyone else.")
    my_opt_ins: list[AutopilotOptIn] = Field(default_factory=list, description="Your "
                                              "workflows you may switch on for yourself.")
    paused: bool = Field(False, json_schema_extra=_optional,
                         description="You paused everything you switched on.")
    switched_on: Optional[list[AutopilotOptInPerson]] = Field(
        None, json_schema_extra=_optional, description="Owner and admins only: who switched "
        "what on. Absent for everyone else.")
    people: list[AutopilotPerson] = Field(default_factory=list)
    roles: list[str] = Field(default_factory=list)
    items: list[AutopilotItem] = Field(default_factory=list)
    workflows: list[AutopilotWorkflowRow] = Field(default_factory=list)
    outcomes: Optional[AutopilotOutcomes] = Field(
        None, json_schema_extra=_optional, description="Accepted / edited / rejected / "
        "ignored / waiting per prepared item this reader may see (counts only); absent when "
        "nothing was prepared.")
    notes: list[str] = Field(default_factory=list)
    checked_at: Optional[str] = Field(None, json_schema_extra=_optional, description=(
        "When the live feed last looked for new mail and chats (absent when it has not "
        "run on this server)."))
    known_workflows: list[str] = Field(default_factory=list, description=(
        "every workflow the autopilot knows (``operating.workflows``), scored or not: the "
        "workflow filter offers them before any is scored or prepared"))
    stale_since: Optional[str] = _stale_since()
    read_at: Optional[str] = _read_at()


class AutopilotDecisionRequest(_Model):
    decision: AutopilotDecisionKind
    text: Optional[str] = Field(None, max_length=8000, description="edit, or accept with "
                                "your edit: the draft's new text.")
    until: Optional[str] = Field(None, max_length=40, description="snooze: until when "
                                 "(ISO instant, at most 30 days ahead).")
    note: Optional[str] = Field(None, max_length=500)
    confirm_token: Optional[str] = Field(None, max_length=80, description="accept of a "
                                         "live item: the token the first accept answered "
                                         "(the person confirmed it goes live).")
    bulk: Optional[bool] = Field(None, description="Part of a bulk decision: a live item is "
                       "refused (409), never performed or offered a confirm.")


class AutopilotLineRequest(_Model):
    line: str = Field(max_length=1000, description="What you want to say, in a line: the "
                      "reply to a \"your call\" card is written from it.")


class AutopilotHandRequest(_Model):
    to: str = Field(max_length=40, description="The colleague's opaque key "
                    "(GET /api/autopilot/colleagues).")
    note: Optional[str] = Field(None, max_length=500)


class AutopilotColleagues(_Model):
    """Whom an alert can be passed to: an opaque key and a name each, never an id."""
    people: list[ViewAsPerson] = Field(default_factory=list)


class DataHealthItem(_Model):
    """One finding of a data-health check this reader may open."""
    id: str
    object_id: str
    object_type: str
    summary: str
    open_url: str


class DataHealthCheck(_Model):
    """One data-health check as this reader reads it: what it found that they may see, and
    how many more it found on records they may not open (counted, never named)."""
    type: str
    label: str
    on: bool = Field(description="Shown to readers (measured right); off: named only.")
    count: int = Field(0, ge=0, description="Open findings this reader may see.")
    hidden: int = Field(0, ge=0, description="Open findings on records this reader may "
                        "not open: never named, never listed.")
    items: list[DataHealthItem] = Field(default_factory=list)
    more: int = Field(0, ge=0, description="Findings this reader may see past those listed.")
    open: Optional[int] = Field(None, ge=0, description="Every open finding of the check, "
                                "those this reader may see and those hidden from them, "
                                "counted without reading them: the page's first read. "
                                "Then ``count``, ``hidden`` and ``items`` are not read yet "
                                "(``read`` false).")
    read: bool = Field(True, description="False: only ``open`` is known; ask for the check "
                       "(``check=``) to read its findings.")
    checked_at: Optional[str] = Field(None, json_schema_extra=_optional,
                                      description="When the check's rule last ran (ISO); "
                                      "null with ``open`` null: it has never run.")


class DataHealth(_Model):
    """Admin, Data health: every check the registry files under data health, each with its
    findings for this reader; ``unread``: the checks' findings could not be read now
    (never a list of zeros)."""
    status: Literal["read", "unread", "not_configured"]
    checks: list[DataHealthCheck] = Field(default_factory=list)
    as_of: Optional[str] = None
    partial: bool = Field(False, description="The read stopped at its limit: counts are "
                          "at least these.")
    stale_since: Optional[str] = _stale_since()


class AutopilotLink(_Model):
    """A page of the Workbench an alert points to (the record or task it is about)."""
    label: str
    href: str


class AutopilotOption(_Model):
    """One choice on a decision card: what it is, why it fits, what choosing it does (the
    reply written for it, when one was written) and its risk. A choice with no reply is
    carried forward by drafting from it (``reply-from-line``)."""
    label: str = ""
    reply: str = Field(description="The reply this choice sends; empty when none is written yet.")
    why: Optional[str] = Field(None, json_schema_extra=_optional,
                               description="One line: why this choice fits, naming the record or message it rests on.")
    risk: Optional[str] = Field(None, json_schema_extra=_optional,
                                description="One line: what could go wrong with this choice.")
    recommended: bool = Field(False, json_schema_extra=_optional,
                              description="The choice the preparer recommends.")


class AutopilotDecisionPoint(_Model):
    """One decision a card leaves to you: the question and its choices (A, B, C...). Choosing
    one drafts the reply or change from it, for you to confirm."""
    question: str
    options: list[AutopilotOption] = Field(default_factory=list)


class AutopilotJob(_Model):
    """One system change an autopilot proposed from an event (``operating.autopilot_jobs``):
    nothing is prepared or written until you review it (``POST .../jobs/{index}/prepare``
    reads the record from its system and makes the change you confirm in two steps)."""
    index: int
    tool: Literal["plx.prepare_write", "plx.edit_document"]
    system: str = Field("", description="bc, portal, mc, planner, calendar or sharepoint.")
    operation: str = ""
    reason: str = Field("", description="Why, in one line, as the model put it.")
    target: dict[str, Any] = Field(default_factory=dict)
    change: dict[str, Any] = Field(default_factory=dict)
    prepared_id: Optional[str] = Field(None, description="Set once you reviewed it: the "
                                       "prepared change (``/api/prepared/{id}``).")
    state: Optional[str] = Field(None, description="The prepared change's state once "
                                 "reviewed (prepared, confirmed, dismissed, ...).")


class AutopilotTodo(_Model):
    """Something to do by hand that no prepared change reaches (a system with no write path,
    or a question an hourly look raised): which system, which record, what to do."""
    system: str = ""
    record: str = ""
    what: str


class AutopilotPrepared(_Model):
    """One thing prepared for you: who wrote, what they wrote, and either the reply (to
    edit, confirm, copy or open in Outlook), the question only you can answer, the system
    changes the event calls for (``job``: each reviewed and confirmed on its own), or only
    things to do by hand (``todo``: mark it done or not needed; nothing is written)."""
    item_id: str
    sender: str
    channel: Literal["mail", "teams", "system"]
    subject: str = ""
    message: str = Field("", description="What they wrote, as far as the item keeps it.")
    message_from: Optional[str] = Field(None, json_schema_extra=_optional, description="Who "
                                        "wrote ``message`` (it may differ from ``sender``: a wait "
                                        "quotes your own message to the person you wait on).")
    message_mine: Optional[bool] = Field(None, json_schema_extra=_optional, description="True: "
                                         "``message`` is your own words, never shown as theirs; "
                                         "None: not known.")
    kind: Literal["reply", "your_call", "job", "todo", "alert"]
    summary: str = Field("", description="On a job, a to-do or an alert: what the event asks "
                         "to be done, or what happened.")
    note: str = Field("", description="On an alert: where it is decided or answered (never "
                      "from this card).")
    links: list[AutopilotLink] = Field(
        default_factory=list, description="On an alert: the records or task it is about.")
    handed_to: str = Field("", description="On an alert you passed on: to whom.")
    handed_from: str = Field("", description="On an alert passed to you: by whom.")
    pooled: str = Field("", description="On an item no record names a person for: the role "
                        "whose list it is on until one of them takes it (Take); empty on "
                        "your own items.")
    auto_would: str = Field("", description="A dry run of Auto on this reply, when your "
                            "replay score earned its workflow: \"send\" (it would go by "
                            "itself once you switch Auto on) or \"keep: <reasons>\" (it would "
                            "still wait for your click); empty otherwise. Nothing is done.")
    alert_kind: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="On an alert card: the alert kind whose items it is the same hold as "
                    "(operating/alert_kinds.json prepared_by); Home lists both in one section.")
    category: str = Field("", description="The switch this item falls under (one of "
                          "``my_drafts``' choices), empty when none.")
    category_label: str = Field("", description="That switch's name, as the switches show it.")
    always_ok: bool = Field(False, description="Your replay score earned Auto for this item's "
                            "work, so \"always do this\" can be chosen for it.")
    jobs: list[AutopilotJob] = Field(default_factory=list)
    todos: list[AutopilotTodo] = Field(
        default_factory=list, description="Things to do by hand, on any kind of item.")
    to: list[str] = Field(default_factory=list)
    cc: list[str] = Field(default_factory=list)
    body: str = Field("", description="The reply as it stands now (your edit when you made "
                      "one); empty on a \"your call\" card until you say what to reply.")
    edited: bool = False
    redo: bool = Field(False, description="On a reply the model wrote: it can be written "
                       "again from one line of what you want to say (reply-from-line).")
    ask: str = ""
    facts: list[str] = Field(default_factory=list)
    why: Optional[str] = Field(None, json_schema_extra=_optional,
                               description="Why this was prepared this way, as the preparer recorded it.")
    decisions: list[AutopilotDecisionPoint] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="Decisions the plan leaves to you, each with its choices (no reply written yet).")
    options: list[AutopilotOption] = Field(
        default_factory=list, description="On a decision: the choices (A, B, C...), each with "
        "why, what it does and its risk; pick one to carry it forward to a draft to confirm.")
    used_for_draft: Optional[AutopilotDraftUse] = Field(
        None, description="Your preferences and memory the draft applied (and those read "
        "but not applied), and its template.")
    learned: list[str] = Field(
        default_factory=list, description="On a draft you edited: what your edit changed, "
        "as the Workbench learns it for your next drafts (greeting, sign-off, length, a "
        "sentence you add or take out).")
    created_at: str
    state: Optional[Literal["open", "unverified", "outdated"]] = Field(
        None, json_schema_extra=_optional, description="An Assist item: open, unverified "
        "(its source could not be re-checked: ``note`` says which; never counted as true) or "
        "outdated (a record it cites changed after it was prepared: ``premise`` says what).")
    verified_at: Optional[str] = Field(None, json_schema_extra=_optional, description="When "
                                       "the item was last re-checked against its source.")
    plan_status: Optional[str] = Field(
        None, json_schema_extra=_optional, description="none, planned, drafted, needs_you, "
        "working, deferred (draft on request) or failed (``plan_reason`` says why; ask again).")
    plan_reason: Optional[str] = Field(None, json_schema_extra=_optional)
    plan_at: Optional[str] = Field(None, json_schema_extra=_optional, description="When the "
                                   "drafting worker last finished a run for this item.")
    requested_at: Optional[str] = Field(None, json_schema_extra=_optional, description="When "
                                        "a draft or reply-from-line was last asked for.")
    next_act: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="Planned next operational act (reply, forward, new_message, attach, "
        "prepare_document, system_write, ask_person, nothing).")
    prepared_writes: list[dict[str, Any]] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="Staged dry-run system actions prepared for this item "
        "(prepared_id, system, operation, summary, status, dry_run).")
    prepared_documents: list[dict[str, Any]] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="Proactively prepared reports, spreadsheets, or draft documents "
        "(file_id, name, kind, download_url, summary; ask and made_on_open for a document "
        "designed when its person opens it).")
    premise: Optional["AssistPremise"] = Field(None, json_schema_extra=_optional)
    due_at: Optional[str] = Field(None, json_schema_extra=_optional, description="An Assist "
                                  "matter: when it is due (from its reading or its record); "
                                  "none when nothing says.")
    matter_kind: Optional[str] = Field(
        None, json_schema_extra=_optional, description="An Assist matter's kind: conversation, "
        "approval, task, record, routine, meeting, promise (you said you would) or wait (you "
        "are waiting on someone). None on a queue card.")
    thread: Optional[str] = Field(
        None, json_schema_extra=_optional, description="The conversation this item belongs to: "
        "items sharing a thread/message handle, a mail conversation id, or the same sender and "
        "subject (reply/forward prefixes aside) carry the same key, so a list shows one row per "
        "conversation. Same for every reader; a key, never shown.")


class AutopilotClosed(_Model):
    """A matter Assist closed for you because a later message settled it, with why: the
    reading model's reason and the words of the message that show it (audit 12-08)."""
    item_id: str
    summary: str = ""
    sender: Optional[str] = None
    channel: Optional[str] = None
    closed_at: Optional[str] = None
    reason: str = Field("", description="answered, kept, owner_acted, answered_in_thread "
                        "or answered_later: who wrote the message that settled it.")
    why: str = Field("", description="The model's reason and the quoted words.")


class AutopilotDrafts(_Model):
    """Your open work, newest first: each item kept true against its source."""
    items: list[AutopilotPrepared] = Field(default_factory=list)
    closed: list[AutopilotClosed] = Field(default_factory=list, json_schema_extra=_optional,
                                          description="What Assist closed for you in the "
                                          "list's window (all with ``all_ages``), newest first, "
                                          "each with why.")
    never_senders: list[str] = Field(default_factory=list, description="Senders you said "
                                     "never to prepare anything for you from (yours only).")
    stale_since: Optional[str] = _stale_since()
    older: int = Field(0, json_schema_extra=_optional, description="How many more items are "
                       "older than the list's 14 days (``all_ages=true`` lists them).")
    status: Optional[Literal[VALUE_STATUSES]] = Field(  # type: ignore[valid-type]
        None, json_schema_extra=_optional, description="C1: ok; off (not shown to you: no "
        "opt-in, or its settings could not be read: ``reason``); stale (not re-checked "
        "lately: ``stale_since``); not_run.")
    reason: str = Field("", json_schema_extra=_optional)


class AssistJobRequest(_Model):
    """A whole job handed to Assist, in the person's own words. A job runs the model at a cost, so it
    starts only when the person said so (``confirmed``): a button that only names a next step never
    starts one by itself."""
    text: str = Field(min_length=1, max_length=20000, description="The job, as typed.")
    confirmed: bool = Field(False, description="True only when the person confirmed starting this job "
                            "(it runs the model at a cost); else the job is refused, nothing is logged.")
    from_item: Optional[str] = Field(None, description="The Assist card (matter) the job was started from: "
                                     "it must be on the reader's own list (else 404); the list then shows the "
                                     "job's progress on that card and not as a second row.")


class AssistJobChecklistItem(_Model):
    text: str
    piece: Optional[int] = Field(None, json_schema_extra=_optional, description="The piece it belongs to.")


class AssistPremiseField(_Model):
    name: str
    before: Optional[str] = Field(None, json_schema_extra=_optional)
    after: Optional[str] = Field(None, json_schema_extra=_optional)
    shown: bool = Field(True, description="False: the value carries a marking the reader does not hold; only "
                        "that it changed is said.")


class AssistPremiseChange(_Model):
    record_id: str
    type: str = ""
    label: str = ""
    changed_at: Optional[str] = Field(None, json_schema_extra=_optional)
    fields: list[AssistPremiseField] = Field(default_factory=list)


class AssistPremise(_Model):
    """The piece re-checked against the records it cites, each time it is listed or opened: ``holds``,
    ``changed`` (the piece is then ``outdated``: what moved under it is listed) or ``unchecked`` (the check
    could not run; ``reason`` says why; never taken for ``holds``)."""
    status: Literal["holds", "changed", "unchecked"]
    checked_at: str = ""
    reason: str = ""
    changed: list[AssistPremiseChange] = Field(default_factory=list)


class AssistJobPiece(_Model):
    """One prepared piece of a job: a message or system change to review (``proposals``), a question with
    real choices (``ask``), a to-do, or nothing (with the record that shows it done). ``reads`` and
    ``tool_reads`` are what it was prepared from; ``records_unread`` the records the plan named that no
    read of the piece shows."""
    n: int
    title: str
    instruction: str = ""
    status: Literal["prepared", "outdated", "nothing", "failed", "screened", "stopped"] = Field(
        description="outdated: a record the piece cites changed after it was prepared (``premise``); not ready.")
    why: str = ""
    message: str = ""
    summary: str = ""
    reply: str = ""
    ask: Optional[dict[str, Any]] = Field(None, json_schema_extra=_optional)
    proposals: list[dict[str, Any]] = Field(default_factory=list)
    documents: list[dict[str, Any]] = Field(default_factory=list)
    todos: list[dict[str, Any]] = Field(default_factory=list)
    note: str = ""
    warning: str = ""
    nothing: str = ""
    held_back: list[dict[str, Any]] = Field(default_factory=list)
    reads: list[str] = Field(default_factory=list)
    tool_reads: list[dict[str, Any]] = Field(default_factory=list)
    reads_traced: bool = True
    records_unread: list[str] = Field(default_factory=list)
    unread_reads: list[dict[str, Any]] = Field(default_factory=list)
    planned_records: list[str] = Field(default_factory=list)
    decision: Literal["", "approved", "dismissed", "edited"] = ""
    edited_text: str = ""
    prepared_ids: dict[str, str] = Field(default_factory=dict, description="Change index -> the prepared "
                                         "write it became (its card takes the confirm).")
    prepared_missing: list[str] = Field(default_factory=list, json_schema_extra=_optional, description=(
        "Prepared ids the log names that your desk does not hold (no card): the change is prepared "
        "again when you review it."))
    changes_over_limit: int = Field(0, description="How many proposed changes on this piece exceed the desk's "
                                    "per-piece limit; all changes stay shown.")
    usd: Optional[str] = Field(None, json_schema_extra=_optional)
    premise: Optional[AssistPremise] = Field(None, json_schema_extra=_optional)


class AssistJob(_Model):
    """A job: its state folded from its log rows. Nothing is sent or written until the person confirms a
    change on its own card."""
    job_id: str
    text: str
    status: Literal["queued", "running", "stopping", "stopped", "finished", "failed"]
    reason: str = ""
    message: str = ""
    progress: str = ""
    requested_at: str
    summary: str = ""
    checklist: list[AssistJobChecklistItem] = Field(default_factory=list)
    found: str = ""
    not_found: str = ""
    nothing: str = ""
    planned: int = 0
    unread: list[str] = Field(default_factory=list)
    fallbacks: list[str] = Field(default_factory=list)
    plan_reads: list[str] = Field(default_factory=list)
    unread_reads: list[dict[str, Any]] = Field(default_factory=list, description="Reads of the plan the screens "
                                               "kept from use (each says why); the plan stands on the others.")
    pieces: list[AssistJobPiece] = Field(default_factory=list)
    usd: Optional[float] = Field(None, json_schema_extra=_optional)
    from_item: Optional[str] = Field(None, json_schema_extra=_optional, description="The card the job was "
                                     "started from, when it was started from one.")


class AssistJobs(_Model):
    jobs: list[AssistJob] = Field(default_factory=list)
    status: Literal["ok", "not_run"] = "ok"
    reason: str = ""


class AssistJobDecision(_Model):
    decision: Literal["approved", "dismissed", "edited"]
    text: str = Field("", max_length=20000, description="The person's own words for the piece (edited).")
    edits: dict[str, dict[str, str]] = Field(
        default_factory=dict, description="Change index -> field -> the person's value (a message's body).")


class AssistWorking(_Model):
    """A draft asked for: it is being prepared; the list shows it when ready."""
    status: Literal["working"]


AutopilotWorkflowAutonomy = Literal["off", "confirm", "auto"]


class AssistWorkflowParseRequest(_Model):
    """Plain-language workflow text to preview its parsed trigger and instruction."""
    text: str = Field(min_length=1, max_length=20000)


class AssistWorkflowParsed(_Model):
    name: str
    instruction: str
    trigger_kind: Literal["schedule", "event", "manual"]
    trigger: dict[str, Any] = Field(default_factory=dict)
    trigger_summary: str
    autonomy_mode: AutopilotWorkflowAutonomy = "confirm"


class AssistWorkflowCreate(_Model):
    """Create a workflow from plain language, a mined routine, a template, or explicit fields."""
    plain_text: Optional[str] = Field(None, max_length=20000, json_schema_extra=_optional)
    template_id: Optional[str] = Field(None, max_length=120, json_schema_extra=_optional)
    routine_id: Optional[str] = Field(None, max_length=120, json_schema_extra=_optional)
    name: Optional[str] = Field(None, max_length=500, json_schema_extra=_optional)
    instruction: Optional[str] = Field(None, max_length=20000, json_schema_extra=_optional)
    trigger_kind: Optional[Literal["schedule", "event", "manual"]] = Field(None, json_schema_extra=_optional)
    trigger: Optional[dict[str, Any]] = Field(None, json_schema_extra=_optional)
    autonomy_mode: Optional[AutopilotWorkflowAutonomy] = Field(None, json_schema_extra=_optional)


class AssistWorkflowUpdate(_Model):
    """Edit a workflow's name, instruction, trigger, or autonomy mode."""
    name: Optional[str] = Field(None, max_length=500, json_schema_extra=_optional)
    instruction: Optional[str] = Field(None, max_length=20000, json_schema_extra=_optional)
    trigger_kind: Optional[Literal["schedule", "event", "manual"]] = Field(None, json_schema_extra=_optional)
    trigger: Optional[dict[str, Any]] = Field(None, json_schema_extra=_optional)
    autonomy_mode: Optional[AutopilotWorkflowAutonomy] = Field(None, json_schema_extra=_optional)


class AssistWorkflowDryRunRequest(_Model):
    """Dry-run a workflow blueprint before saving (read-only preview)."""
    name: Optional[str] = Field(None, max_length=500, json_schema_extra=_optional)
    instruction: str = Field(min_length=1, max_length=20000)
    trigger_kind: Literal["schedule", "event", "manual"] = "manual"
    trigger: dict[str, Any] = Field(default_factory=dict)
    autonomy_mode: AutopilotWorkflowAutonomy = "confirm"


class AssistWorkflowDryRunMatch(_Model):
    note: str
    detail: str = ""


class AssistWorkflowDryRunResult(_Model):
    ok: bool = True
    trigger_kind: Literal["schedule", "event", "manual"]
    trigger: dict[str, Any] = Field(default_factory=dict)
    trigger_summary: str
    autonomy_mode: AutopilotWorkflowAutonomy = "confirm"
    next_run_at: Optional[str] = Field(None, json_schema_extra=_optional)
    in_active_window: bool = True
    matched_count: int = 0
    matches: list[AssistWorkflowDryRunMatch] = Field(default_factory=list)
    summary: str = ""


class AssistWorkflowRun(_Model):
    """One run of a workflow, pointing to its ``assist.job_log`` job."""
    job_id: str
    triggered_at: str
    kind: Literal["fired", "run_now"]
    trigger_note: str = ""
    job: Optional[AssistJob] = Field(None, json_schema_extra=_optional)


class AssistWorkflow(_Model):
    """One workflow owned by the signed-in person, folded from ``assist.workflow_log``."""
    workflow_id: str
    name: str
    instruction: str
    trigger_kind: Literal["schedule", "event", "manual"]
    trigger: dict[str, Any] = Field(default_factory=dict)
    trigger_summary: str
    source_kind: Literal["plain_language", "routine", "template"]
    source_ref: str = ""
    status: Literal["active", "paused", "stopped"]
    autonomy_mode: AutopilotWorkflowAutonomy = "confirm"
    pause_reason: str = ""
    created_at: str
    updated_at: str
    next_run_at: Optional[str] = Field(None, json_schema_extra=_optional)
    last_fired_at: Optional[str] = Field(None, json_schema_extra=_optional)
    consecutive_failures: int = 0
    backoff_until: Optional[str] = Field(None, json_schema_extra=_optional)
    last_error: str = ""
    runs: list[AssistWorkflowRun] = Field(default_factory=list)


class AssistWorkflowTemplate(_Model):
    template_id: str
    name: str
    description: str
    trigger_kind: Literal["schedule", "event", "manual"]
    trigger: dict[str, Any] = Field(default_factory=dict)
    trigger_summary: str
    instruction: str


class AssistMinedRoutine(_Model):
    """A mined routine of the signed-in person from ``assist.routines``."""
    routine_id: str
    kind: str
    description: str = ""
    trigger: dict[str, Any] = Field(default_factory=dict)
    mined: dict[str, Any] = Field(default_factory=dict)
    validated: dict[str, Any] = Field(default_factory=dict)
    status: str = "candidate"
    suggested_name: str = ""
    suggested_trigger_kind: Literal["schedule", "event", "manual"] = "manual"
    suggested_trigger: dict[str, Any] = Field(default_factory=dict)
    suggested_trigger_summary: str = ""


class AssistWorkflows(_Model):
    workflows: list[AssistWorkflow] = Field(default_factory=list)
    routines: list[AssistMinedRoutine] = Field(default_factory=list)
    templates: list[AssistWorkflowTemplate] = Field(default_factory=list)
    status: Literal["ok", "not_run"] = "ok"
    reason: str = ""
    triggers: Literal["on", "off", "unknown"] = Field(
        "unknown", json_schema_extra=_optional, description="Whether scheduled and event "
        "workflows fire on their own on this server (the trigger timer's own state): off -> "
        "only Run now starts one; unknown -> it could not be read (``triggers_reason``).")
    triggers_reason: str = Field("", json_schema_extra=_optional)


class AssistWorkflowRunResult(_Model):
    workflow: AssistWorkflow
    job: AssistJob


class AutopilotNeverRequest(_Model):
    sender: str = Field(min_length=1, max_length=320, description="The sender's address, "
                        "as an item on your list shows it.")
    never: bool = Field(strict=True, description="true: never prepare anything for you from "
                        "this sender; false: prepare again.")


class AutopilotSwitchRequest(_Model):
    global_off: bool


class AutopilotWorkflowSwitch(_Model):
    on: bool = Field(description="false: the workflow is switched off for everyone "
                     "(nothing is performed, not even a dry run); true: back on. Switching "
                     "it on never makes it act for anyone: each person does that.")


class AutopilotOptInRequest(_Model):
    workflow: str = Field(max_length=120)
    on: bool = Field(strict=True, description="true: on for you; false: off.")


class AutopilotDraftsRequest(_Model):
    choice: str = Field(max_length=60, description="One of ``my_drafts``' choices.")
    on: bool = Field(strict=True, description="true: prepare these for you; false: stop.")


class AutopilotChoiceModeRequest(_Model):
    choice: str = Field(max_length=60, description="One of ``my_drafts``' choices.")
    mode: Literal["off", "confirm", "auto"] = Field(
        description="off, confirm (prepared, one click performs it) or auto (only where "
        "your replay score earned it).")


class AutopilotPauseRequest(_Model):
    paused: bool = Field(strict=True)


class AutopilotAuditRow(_Model):
    at: str
    event: str
    status: Optional[str] = None
    mode: Optional[str] = None
    workflow: Optional[str] = None
    role: Optional[str] = None
    system: Optional[str] = None
    kind: Optional[str] = None
    operation: Optional[str] = None
    target: Optional[str] = None
    item_id: Optional[str] = None
    title: Optional[str] = None
    why: Optional[str] = None
    reasons: list[str] = Field(default_factory=list)
    key: Optional[str] = None
    by: Optional[str] = None
    undoable: bool = False
    undone: bool = False
    # an undo that was tried but is not done: pending, failed or unknown (None otherwise)
    undo_status: Optional[str] = None
    undo_note: Optional[str] = None


class AutopilotAudit(_Model):
    """Every write-path row (newest first): decisions, live attempts and outcomes, gate
    changes and the owner's switches. Owner only."""
    rows: list[AutopilotAuditRow] = Field(default_factory=list)
    live: int = Field(description="Live actions done.")


# --- the autopilot studio (workflow pages, modes, builder, replay, schedules) ------------

AutopilotMode = Literal["off", "suggest", "draft", "auto", "watch"]


class AutopilotStep(_Model):
    """A workflow's trigger, one condition or one action: its registry key and its words."""
    kind: str = Field(max_length=80, description="The registry's key: an event "
                      "('message.received'), a condition ('side_in') or a handler "
                      "('order_entry').")
    words: str = Field(max_length=300, description="The step in plain words.")
    params: dict[str, Any] = Field(default_factory=dict)


class AutopilotGate(_Model):
    """The write gate's reading of one workflow: held-out (fresh) replay when scored, else
    the tuning replay; ``passed`` only from the fresh gate."""
    percent: Optional[float] = None
    judged: int = 0
    matched: int = 0
    fresh: bool = Field(False, description="The counts are the held-out replay's.")
    passed: bool = False
    rule: str = Field(description="What passing takes, in words.")


class AutopilotWorkflowDetail(_Model):
    """One workflow as the studio shows it: what starts it, what it checks and does, its
    gate, its mode, per role its row, what it caught and missed, and its history."""
    workflow: str
    label: str
    trigger: Optional[AutopilotStep] = Field(None, description="Null when no registered "
                                             "autopilot feeds it (a workflow seen in replay "
                                             "only).")
    conditions: list[AutopilotStep] = Field(default_factory=list)
    actions: list[AutopilotStep] = Field(default_factory=list)
    autopilots: list[str] = Field(default_factory=list)
    mode: AutopilotMode
    modes: list[AutopilotMode] = Field(description="The modes this server can set for it "
                                       "now (watch only after its gate passed).")
    gate: AutopilotGate
    rows: list[AutopilotWorkflowRow] = Field(default_factory=list)
    caught: Optional[int] = Field(None, description="Replay items it got right.")
    missed: Optional[int] = Field(None, description="Replay items it got wrong or missed.")
    false_alarms: Optional[int] = Field(None, description="Null: not counted by this gate.")
    hours_saved: Optional[float] = Field(None, description="Null: not measured.")
    hours_basis: Optional[str] = None
    open_items: int = 0
    history: list[AutopilotAuditRow] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class AutopilotCatalog(_Model):
    """What the builder offers: the triggers, conditions and actions the registry knows."""
    triggers: list[AutopilotStep]
    conditions: list[AutopilotStep]
    actions: list[AutopilotStep]
    builder: bool = Field(description="False: this server shows the catalog but does not "
                          "keep or replay a drafted workflow yet.")


class AutopilotWorkflowDraft(_Model):
    label: str = Field(min_length=1, max_length=120)
    trigger: AutopilotStep
    conditions: list[AutopilotStep] = Field(default_factory=list, max_length=12)
    actions: list[AutopilotStep] = Field(min_length=1, max_length=8)
    person: Optional[str] = Field(None, max_length=200)
    role: Optional[str] = Field(None, max_length=120)


class AutopilotDraftKept(_Model):
    workflow: str = Field(description="The draft's id; it starts in Draft mode, never live.")
    mode: AutopilotMode = "draft"
    problems: list[str] = Field(default_factory=list)


class AutopilotReplayRequest(_Model):
    days: int = Field(ge=1, le=60)


class AutopilotReplayItem(_Model):
    at: str
    title: str
    outcome: Literal["caught", "missed", "false_alarm"]
    why: Optional[str] = None


class AutopilotReplay(_Model):
    """A workflow tried on past days: what it would have prepared against what people did.
    Nothing is sent or written by a replay."""
    workflow: str
    days: int
    judged: int
    caught: int
    missed: int
    false_alarms: int
    items: list[AutopilotReplayItem] = Field(default_factory=list)


class AutopilotModeRequest(_Model):
    mode: AutopilotMode
    role: Optional[str] = Field(None, max_length=120, description="draft/auto: the role "
                                "(or person: role) it applies to.")


class AutopilotSchedule(_Model):
    id: str
    label: str
    workflow: str
    cadence: str = Field(description="When it runs, in words.")
    checks: str = Field(description="What each run looks at, in words.")
    on: bool
    last_run: Optional[str] = None
    next_run: Optional[str] = None


class AutopilotSchedules(_Model):
    schedules: list[AutopilotSchedule] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class WriteIntentView(_Model):
    intent: dict[str, Any]
    status: WriteStatus
    text: str
    at: str
    approved_by: Optional[dict[str, Any]] = None
    request: Optional[dict[str, Any]] = Field(None, description="The exact BC API v2.0 "
                                              "request recorded (would write).")
    missing: list[str] = Field(default_factory=list, description="What a live write lacks.")
    history: list[WriteHistoryRow] = Field(default_factory=list)
    replayed: bool = False


class WriteIntentList(_Model):
    items: list[WriteIntentView]


class WriteChange(_Model):
    field: str
    current: Any = None
    proposed: Any = None
    changed: bool


class WriteLine(_Model):
    n: int
    fields: dict[str, Any]
    amount: Optional[str] = None


class WriteWarning(_Model):
    code: str
    text: str


class WritePreview(_Model):
    """Field by field against the record as read now; nothing is done."""
    intent_id: str
    intent: dict[str, Any]
    label: str
    current_etag: Optional[str] = None
    changes: list[WriteChange]
    lines: list[WriteLine]
    warnings: list[WriteWarning]
    problems: list[str]
    request: dict[str, Any]
    undo: str
    live_missing: list[str]
    preview_hash: str


class WriteApprove(_Model):
    confirm: bool = Field(description="True only from the person's second (Confirm) click.")
    preview_hash: str = Field(max_length=64)
    acknowledge_warnings: bool = False


class WriteExecute(_Model):
    idempotency_key: str = Field(min_length=16, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
    checked_bc: bool = Field(False, description="The person checked BC after an unknown "
                                                "outcome and the entry is not there.")
    live: bool = Field(False, description="The page showed this run as a live write (the "
                       "preview's live_missing was empty). A run that would write live is "
                       "refused (409) unless this is true.")


class LabourSource(_Model):
    handle: str = Field(description="The captured time-sheet attachment or message it is "
                        "read from (no file name: a time sheet's name may be a person's).")
    sent: str = Field(description="The message's sent date.")


class LabourWeek(_Model):
    department: str
    week: str = Field(description="The Monday the week starts.")
    run: Optional[str] = Field(None, description="The production run or order the sheet "
                               "names; null: the department's whole week.")
    hours: str
    overtime_hours: Optional[str] = Field(None, description="Null when a sheet of the week "
                                          "has no overtime column.")
    overtime_basis: Optional[Literal["stated", "over_44_hours", "mixed", "fewer_than_3"]] = \
        Field(None, description="stated: the sheets' overtime columns; over_44_hours: a "
              "sheet with none, each person's hours past 44 in the week; mixed: both; "
              "fewer_than_3: fewer than 3 people worked overtime, so none is shown.")
    headcount_days: Optional[int] = Field(None, description="Person-days with hours; null "
                                          "when a sheet has no day columns.")
    week_basis: Literal["stated", "sent"] = Field(description="stated: the sheet's own week "
                                                 "or dates; sent: the message's sent date.")
    markings: list[str]
    sources: list[LabourSource]


class LabourAlert(_Model):
    kind: Literal["labour_overtime_spike"]
    department: str
    week: str
    overtime_hours: str
    baseline_median: str
    baseline_weeks: int
    rise_percent: str
    markings: list[str]
    sources: list[LabourSource]


class LabourPoint(_Model):
    week: str
    hours: str
    overtime_hours: Optional[str] = None


class LabourTrend(_Model):
    department: str
    points: list[LabourPoint]


class LabourPage(_Model):
    state: Literal["ready", "not_granted", "not_built"]
    note: str
    built_at: Optional[str] = None
    weeks: list[LabourWeek]
    trend: list[LabourTrend]
    alerts: list[LabourAlert]
    older: bool = Field(False, description="Weeks older than the ones shown are held "
                        "(ask again with weeks=0 for every week).")


# ---- the work log (``/api/work-log*``, ``operator_api.work_log``) ---------------------------

WorkLogKind = Literal["ask", "alert", "autopilot", "action", "write", "watch", "note", "save"]


class WorkLogRecord(_Model):
    object_id: str
    type: Optional[str] = None
    label: Optional[str] = None


class WorkLogLoop(_Model):
    """A sent message's follow-through: waiting, answered (a reply arrived), overdue (no
    reply inside the window: ``nudge`` and a follow-up to ask for) or closed by you."""
    state: Literal["waiting", "answered", "overdue", "closed"]
    due: Optional[str] = None
    answered_at: Optional[str] = None
    possible_reply_at: Optional[str] = Field(
        None, description="Mail from a recipient after the send, outside its thread: "
        "maybe the reply, never counted as one.")
    nudge: Optional[str] = None
    follow_up: Optional[str] = Field(None, description="A question for Ask that drafts the "
                                     "follow-up (nothing is sent).")


class WorkLogEvent(_Model):
    seq: int
    at: str
    mine: bool
    reader_name: Optional[str] = Field(None, description="Who did it (the owner's view).")
    kind: WorkLogKind
    verb: str
    title: str
    thread: str = Field(description="What \"continue\" reopens (GET /api/work-log/threads/"
                                    "{thread}).")
    source: str = Field(description="The store the item lives in (actions_journal, "
                                    "autopilot_queue, write_intents, watchlists, feedback, "
                                    "ai_watcher, ask, saved).")
    source_id: Optional[str] = None
    records: list[WorkLogRecord] = Field(default_factory=list)
    people: list[str] = Field(default_factory=list)
    thread_name: Optional[str] = None
    pinned: bool = False
    case_id: Optional[str] = None
    loop: Optional[WorkLogLoop] = None


class WorkLogPage(_Model):
    events: list[WorkLogEvent]
    total: Optional[int] = Field(description="Null when the log cannot be shown (the people "
                                 "exclusion list is not loaded: fail closed).")
    offset: int = 0
    all_readers: bool = False


class MemoryItem(_Model):
    """One thing the Workbench remembers about you (``operator_api.memory``): a standing
    instruction, a preference, an open commitment or a fact, with where it came from."""
    id: int
    kind: Literal["fact", "preference", "instruction", "commitment", "summary"]
    source: str = Field(description="What it was learned from: ask, clarify, autopilot, "
                                    "learn, ...")
    at: str
    text: str
    records: list[str] = Field(default_factory=list)
    importance: float
    confidence: float
    due: Optional[str] = Field(None, description="A commitment's due day (YYYY-MM-DD, US "
                               "Eastern) as its words say it, read against when it was said; "
                               "None when they name no day.")
    autopilot: list[str] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="What the Autopilot does because of it, in plain words (no draft for a "
                    "sender or side, who your email drafts copy or never copy); empty when "
                    "it states no such rule.")


class MemoryItems(_Model):
    items: list[MemoryItem]
    available: bool = Field(description="False when memory is off (no store) or cannot be "
                                        "read now (the people exclusion is not loaded).")


class MemoryPerson(_Model):
    address: str
    name: str = Field(description="Read from the address's own parts.")
    inside: bool = Field(description="An address of the company's own domains.")
    sent: int = Field(description="Messages you sent them in the last 90 days.")
    received: int = Field(description="Messages they sent you in the last 90 days.")
    last_at: str
    last_subject: str = Field(description="Empty when it carries pay or finance.")


class MemoryThread(_Model):
    subject: str
    others: list[str] = Field(description="Who else is on it (up to six addresses).")
    messages: int
    last_at: str
    turn: Literal["yours", "theirs"] = Field(
        description="yours: the last message came to you; theirs: you wrote last.")


class MemoryPeople(_Model):
    """The people you work with and your conversations going, from your own mailbox."""
    available: bool = Field(description="False when your mail or the people exclusion "
                                        "cannot be read now (nothing is guessed).")
    reading: bool = Field(False, description="True while your mail is still being read: "
                                             "ask again in a few seconds.")
    people: list[MemoryPerson] = []
    threads: list[MemoryThread] = []


class MemoryForgotten(_Model):
    forgotten: bool


class MemorySave(_Model):
    """Something to remember in your own words, or a correction of one of your items."""
    kind: Literal["instruction", "preference", "commitment", "fact"]
    text: str = Field(min_length=1, max_length=1000)
    records: list[str] = Field(
        default_factory=list, max_length=20,
        description="The record ids (a meeting, customer, supplier, order) the note is about: "
                    "the brief of that record, Ask and Assist read it back. Private to you.")


TemplateDocType = Literal["quote", "order_confirmation", "supplier_email", "customer_email",
                          "po_note", "form", "phrasing", "price_list", "proposal",
                          "spec_sheet", "coa", "letter", "other"]


class TemplatePlaceholder(_Model):
    """A placeholder a template body may hold, as ``{{name}}``: a record field, a
    ``Type.property``, ``items`` (the record's lines) or ``today``."""
    name: str
    type: Literal["text", "date", "quantity", "lines"]
    label: str


class TemplateKind(_Model):
    doc_type: TemplateDocType
    label: str


class Template(_Model):
    """A saved template: yours (``mine``) or one shared with you or a role of yours (read
    and use only)."""
    id: int
    name: str
    doc_type: TemplateDocType
    body: str
    placeholders: list[TemplatePlaceholder] = Field(default_factory=list)
    style_notes: str = ""
    shared_with: list[str] = Field(default_factory=list, description="Who else may use it "
                                   "(``person:<address>``, ``role:<role>``); empty: private. "
                                   "Shown to its owner only.")
    mine: bool
    uses: int = 0
    created_at: str
    updated_at: str
    last_used_at: Optional[str] = None
    source_ref: Optional[str] = Field(None, description="What it was saved from (yours only).")
    file: Optional["TemplateFile"] = Field(None, json_schema_extra=_optional,
                                           description="A file template: the person's own "
                                           ".docx/.xlsx/.pptx kept whole (formatting kept); "
                                           "``body`` is its words.")


class TemplateFile(_Model):
    """The kept file of a file template."""
    kind: Literal["docx", "xlsx", "pptx"]
    file_id: str


class LearnedTemplate(_Model):
    """A kind of document learned from the reader's own sent documents."""
    kind: str
    label: str
    documents: int = Field(description="How many of your documents it was learned from.")
    last_sent: Optional[str] = Field(None, json_schema_extra=_optional,
                                     description="The latest of them (ISO date).")
    ask: str = Field(description="The words that ask for one; the record it is for goes "
                                 "after them.")


class LearnedTemplates(_Model):
    """Templates learned from your documents (re-learned daily). ``none``: nothing learned
    for you yet; ``unavailable``: the people exclusion could not be read, so none is
    listed."""
    status: Literal["read", "none", "unavailable"]
    learned_at: Optional[str] = Field(None, json_schema_extra=_optional)
    templates: list[LearnedTemplate] = Field(default_factory=list)


class TemplateList(_Model):
    available: bool = Field(description="False when templates are off (no store) or cannot "
                                        "be read now (the people exclusion is not loaded).")
    templates: list[Template] = Field(default_factory=list)
    kinds: list[TemplateKind] = Field(default_factory=list)
    fields: list[TemplatePlaceholder] = Field(default_factory=list)
    share_roles: list[str] = Field(default_factory=list, description="The roles a template "
                                   "may be shared with (besides any colleague by address).")


class TemplateSave(_Model):
    """A template to save (new) or a change to one of yours. Pay and finance are refused;
    a placeholder must name a known field."""
    name: str = Field(min_length=1, max_length=120)
    doc_type: TemplateDocType
    body: str = Field(min_length=1, max_length=100_000)  # templates.MAX_BODY (migration 0059)
    style_notes: str = Field("", max_length=2000)
    shared_with: list[str] = Field(default_factory=list, max_length=50, description=(
        "Who else may use it: ``person:<a colleague's address>`` or ``role:<role>``; "
        "empty: private."))
    source_ref: Optional[str] = Field(None, max_length=400, description="The draft, form "
                                      "or document it is saved from (its citation).")


class TemplateDeleted(_Model):
    deleted: bool


class TemplateProposeRequest(_Model):
    """A draft, form or document's text to turn into a template: each value a fact of the
    record holds exactly becomes its placeholder."""
    text: str = Field(min_length=1, max_length=100000)
    record: Optional[str] = Field(None, max_length=700, description="The record the text "
                                  "is about (an identifier such as \"PO 1234\" or an id).")


class TemplateReplaced(_Model):
    name: str
    value: str


class TemplateProposal(_Model):
    body: str
    replaced: list[TemplateReplaced] = Field(default_factory=list)
    record: Optional[ObjectRef] = None


class TemplateFillRequest(_Model):
    record: Optional[str] = Field(None, max_length=700, description="The record to fill "
                                  "from (an identifier or an id); none: nothing is filled, "
                                  "every placeholder is marked check.")


class TemplateFillField(_Model):
    name: str
    label: str
    type: Literal["text", "date", "quantity", "lines"]
    status: Literal["filled", "check"] = Field(description="filled: one value the records "
                                               "agree on (``citation``); check: left as "
                                               "[check: label] for you, with why.")
    value: str = ""
    reason: str = ""
    citation: Optional[FillCitation] = None
    also: list[FillCitation] = Field(default_factory=list)


class TemplateFilled(_Model):
    """A template filled from one record: the text to edit and send yourself, every
    placeholder with its source or why it is marked check. Nothing is sent or saved."""
    template_id: int
    name: str
    doc_type: TemplateDocType
    text: str
    style_notes: str = ""
    record: Optional[ObjectRef] = None
    fields: list[TemplateFillField] = Field(default_factory=list)
    checks: int = 0
    notes: list[str] = Field(default_factory=list)


class TemplateSuggestion(_Model):
    """A template offered for the document you are starting: one you saved or that is
    shared with you (``template``), or the layout learned from the documents of this kind
    you sent (``learned``: ``ask`` is the one-box line that makes it), or mail you keep
    sending in near the same words (``repeated``: ``body`` to save as a template)."""
    kind: Literal["saved", "learned", "repeated"]
    doc_type: TemplateDocType
    label: str
    detail: str = ""
    template: Optional[Template] = None
    ask: Optional[str] = None
    body: Optional[str] = None


class TemplateSuggestions(_Model):
    doc_type: TemplateDocType
    suggestions: list[TemplateSuggestion] = Field(default_factory=list)


class FeedState(_Model):
    """One background feed: whether the job that makes a screen's list is running."""
    key: str = Field(description="reply_drafts, autopilot, comms_findings or late_pos.")
    label: str
    state: Literal["running", "not_running", "unknown"] = Field(description=(
        "not_running: its timer is stopped or its detector pass is stale (the list is then "
        "not 'nothing to do'); unknown: the reliability checks have not run lately."))
    why: str = Field("", json_schema_extra=_optional, description="The check's own words.")
    since: str = Field("", json_schema_extra=_optional, description=(
        "When a stopped job last ran (UTC, to the minute), from the hours the reliability "
        "check measured; empty when unknown."))


class FeedStates(_Model):
    checked_at: Optional[str] = Field(None, description="When the reliability checks last ran.")
    feeds: list[FeedState]


class TrustFreshness(_Model):
    """One source system: the newest capture taken from it, the newest capture the served
    data holds, and the age of the newest capture."""
    system: System
    captured_at: Optional[str] = Field(None, description="The newest capture taken (the "
                                       "capture ledger).")
    served_at: Optional[str] = Field(None, description="How far the data the app serves "
                                     "reaches: everything captured up to this time is in it.")
    lag_seconds: Optional[int] = Field(None, description="The age of captured_at now; "
                                       "absent when no capture time is known.")
    stale: bool = Field(False, description="Behind: a capture waits over an hour to be "
                        "served, or the newest capture is older than the system's bound.")
    capture: Optional[str] = None
    state_words: Optional[str] = Field(None, description="The system's state in one plain "
                                       "sentence, with a failed read's reason in words.")


class TrustAnswerScore(_Model):
    at: str
    runs: int
    items: int
    correct: int
    answered: int
    accuracy: Optional[float] = Field(None, description="Percent of answered runs correct.")
    coverage: Optional[float] = Field(None, description="Percent of scored runs answered.")
    evidence_label: str


class TrustAnswerSet(_Model):
    name: str
    dev: Optional[TrustAnswerScore] = Field(None, description="Absent: not measured yet.")
    held_out: Optional[TrustAnswerScore] = Field(None, description="Absent: not measured "
                                                 "yet.")


class TrustAlert(_Model):
    type: str
    kind: str
    label: str
    on: bool = Field(description="On by default (shown on My work when home).")
    home: bool
    judged: Optional[int] = Field(None, description="Items hand-checked; absent when the "
                                  "type was never measured.")
    correct: Optional[int] = Field(None, description="Items right; absent when the "
                                   "registry's rounded rate gives no whole count.")
    percent: Optional[float] = None
    measured_on: Optional[str] = None
    note: Optional[str] = None


class TrustLine(_Model):
    state: Literal["live", "gated", "pending"]
    words: str


class TrustSwitch(_Model):
    system: str
    state: Literal["on", "off", "none"] = Field(description="none: no write path exists.")
    words: str


class TrustGate(_Model):
    """The autopilot's write gate as the write rules set it (``rules.gate``)."""
    need_judged: int = Field(description="Judged held-out items (fresh days or past days "
                             "never tuned on) a workflow needs.")
    need_percent: float = Field(description="Precision it needs on them, in percent.")


class TrustPlaintextClass(_Model):
    data_class: str = Field(description="The key class (operating/crypto/classes.py): comms, identity or search.")
    values: int


class TrustPlaintext(_Model):
    """The plaintext meter (operating/crypto/plaintext_meter.py): sensitive values stored in
    plaintext and plaintext copies on the box and the Sparks. Progress toward 0, not an alarm,
    until encryption is switched on. Counts only."""
    status: Literal["ok", "partial", "unknown", "not_run", "failed"] = Field(
        description="ok: every classified place counted; partial: some not (why says which); "
        "not_run: the meter has not run; failed: its last run failed (why).")
    values: Optional[int] = Field(None, description="Plaintext sensitive values in Postgres "
                                  "(large tables estimated from samples); null when not measured.")
    target: int = 0
    by_class: list[TrustPlaintextClass] = Field(default_factory=list)
    copies: Optional[int] = Field(None, description="Plaintext stores and copies found on disk "
                                  "(box and Sparks).")
    copies_by_host: dict[str, int] = Field(default_factory=dict)
    as_of: Optional[str] = None
    why: Optional[str] = None


class TrustPage(_Model):
    """What a reader needs to judge the Workbench: data freshness per system, answer
    scores per question set, alert precision per type, the autopilot's workflows and
    what is live, gated and pending. Counts and times only."""
    checked_at: str
    freshness: list[TrustFreshness] = Field(default_factory=list)
    answers: list[TrustAnswerSet] = Field(default_factory=list)
    alert_rule: str = ""
    alerts: list[TrustAlert] = Field(default_factory=list)
    autopilot: list[AutopilotWorkflowRow] = Field(default_factory=list)
    autopilot_note: Optional[str] = None
    autopilot_gate: Optional[TrustGate] = Field(None, description="The write gate's numbers; "
                                                "absent when the write rules are unreadable "
                                                "(then nothing acts).")
    lines: list[TrustLine] = Field(default_factory=list)
    switches: list[TrustSwitch] = Field(default_factory=list)
    plaintext: Optional[TrustPlaintext] = Field(None, json_schema_extra=_optional,
                                                description="The plaintext meter; absent on servers without it.")


class AutopilotScoreDay(_Model):
    day: str = Field(description="The day (US Eastern), ISO date.")
    prepared: int = Field(description="Items prepared for you, counted the day you first "
                          "saw them.")
    accepted: int
    edited: int
    rejected: int


class AutopilotScorecard(_Model):
    """Your daily autopilot scorecard from your work log, newest day first. ``available``
    False (nothing shown) while the people exclusion is not loaded."""
    available: bool
    days: list[AutopilotScoreDay] = Field(default_factory=list)


class TimeSavedWeek(_Model):
    start: str = Field(description="The week's Monday (US Eastern), ISO date.")
    minutes: int
    items: dict[str, int] = Field(default_factory=dict, description="How many of each basis "
                                  "(mail_sent, teams_sent, record) the minutes count.")


class TimeSavedPerson(_Model):
    name: Optional[str] = None
    mine: bool = False
    weeks: list[TimeSavedWeek]


class TimeSaved(_Model):
    """Per person and week, the minutes the Workbench saved them, from their work log: an
    estimate whose ``method`` says how it is counted. A reader sees their own; the owner
    may see everyone's (``all_readers``). ``available`` False (nothing shown) while the
    people exclusion is not loaded."""
    available: bool
    all_readers: bool = False
    weeks: list[str] = Field(default_factory=list)
    people: list[TimeSavedPerson] = Field(default_factory=list)
    minutes: dict[str, int] = Field(default_factory=dict, description="Minutes per item of "
                                    "each basis.")
    basis: dict[str, str] = Field(default_factory=dict)
    method: str = ""


class AskTurnEnded(_Model):
    """How a turn ended before its answer: the person stopped it (``stopped``: Stop, or a
    follow-up sent over it), a restart of the Workbench cut it (``restart``), it went
    silent (``stalled``) or it failed (``error``, with what the person was told)."""
    reason: Literal["stopped", "restart", "stalled", "error"]
    message: Optional[str] = None
    steps: list[str] = Field(default_factory=list, description="The steps it had said by "
                             "then, in order.")
    documents: list["AskDocument"] = Field(default_factory=list, description="The files "
                                           "it had made by then.")


class WorkLogTurn(_Model):
    question: str
    answer: Optional[dict[str, Any]] = Field(description="The answer as you saw it; null "
                                             "(``withheld`` says why) when a source it cites "
                                             "is no longer open to you.")
    withheld: Optional[str] = Field(None, description="Why the answer is not shown, one "
                                    "line (null when it is); asking the question again "
                                    "reads it with your access now.")
    rechecked: Optional[str] = Field(None, description="Set when a result the answer read "
                                     "was read again under your access now and still "
                                     "returned what the answer showed: the quiet note.")
    ended: Optional[AskTurnEnded] = Field(None, description="Set when the turn ended "
                                          "before its answer: how (``answer`` is null).")
    at: str


class AskActiveRun(_Model):
    """An in-flight Ask run still executing on the server for this conversation."""
    run_id: str
    conversation_id: str
    question: str
    started_at: str
    status: Optional[str] = None
    steps: list[str] = Field(default_factory=list)
    streamed: str = ""
    simple: bool = False


class AskRunStop(_Model):
    """Result of explicitly stopping an in-flight Ask run."""
    stopped: bool
    conversation_id: str


class AskInterruptedRun(_Model):
    """An Ask run of this conversation that an API restart cut off before it answered:
    the question as asked, to ask again (nothing of its answer was kept)."""
    question: str
    started_at: str
    still_running: bool = Field(False, description="True while the Workbench's previous "
                                "process (an update under way) is still finishing it: "
                                "its answer is kept when it lands.")


class WorkLogResume(_Model):
    href: str
    turns: list[WorkLogTurn] = Field(default_factory=list, description="An Ask session's "
                                     "turns, oldest first, as you saw them.")
    active_run: Optional[AskActiveRun] = Field(
        None, description="In-flight Ask run for this conversation, when still running.")
    interrupted_run: Optional[AskInterruptedRun] = Field(
        None, description="The last question of this conversation, when a restart of the "
        "Workbench cut its answer off: ask it again.")


class SharedByInfo(_Model):
    """Who shared this Ask thread with you."""
    name: str
    note: Optional[str] = None
    shared_at: str


class WorkLogThread(_Model):
    thread: str
    name: Optional[str] = None
    pinned: bool = False
    case_id: Optional[str] = None
    closed_at: Optional[str] = None
    events: list[WorkLogEvent]
    related: list[WorkLogEvent] = Field(default_factory=list, description="Your other work "
                                        "on the same records.")
    resume: WorkLogResume
    shared_by: Optional[SharedByInfo] = None


class WorkLogOrganise(_Model):
    name: Optional[str] = Field(None, max_length=120)
    pinned: Optional[bool] = None
    case_id: Optional[str] = Field(None, max_length=120, pattern=r"^[A-Za-z0-9_.:-]*$")
    closed: Optional[bool] = Field(None, description="Close a waiting loop yourself.")


class AskChat(_Model):
    """One of your Ask conversations in your chats list."""
    conversation_id: str
    title: str = Field(description="The name you gave it, else its first question.")
    named: bool = False
    question: Optional[str] = Field(None, json_schema_extra=_optional,
                                    description="Its latest question, whole, as you asked it.")
    pinned: bool = False
    questions: int
    last_at: str
    running: bool = False
    interrupted: Optional[bool] = Field(None, description="True when its last question's "
                                        "answer was cut off by a restart of the Workbench: "
                                        "open it to ask again.")


class AskChats(_Model):
    available: bool = Field(True, description="False while the people exclusion cannot "
                            "decide what may be listed (nothing is listed then).")
    chats: list[AskChat]


class AskChatUpdate(_Model):
    """Rename, pin or delete one of your own Ask conversations. Deleting takes it off your
    chats list; your work log keeps the record of what was asked."""
    name: Optional[str] = Field(None, max_length=120)
    pinned: Optional[bool] = None
    deleted: Optional[bool] = None


class AskThreadShareRequest(_Model):
    """Share one of your own Ask conversations with a cleared colleague."""
    to: str = Field(min_length=1, max_length=160, description="Colleague key from /api/autopilot/colleagues.")
    note: Optional[str] = Field(None, max_length=300)


class AskThreadShare(_Model):
    """One active colleague share of an Ask conversation."""
    id: str
    conversation_id: str
    recipient_key: str
    recipient_email: str = ""
    recipient_name: str
    note: Optional[str] = None
    shared_at: str


class AskThreadShares(_Model):
    """Active shares on one of your Ask conversations."""
    shares: list[AskThreadShare] = Field(default_factory=list)


class AskSharedChat(_Model):
    """An Ask conversation a colleague shared with you."""
    id: str
    conversation_id: str
    title: str
    named: bool = False
    questions: int
    last_at: str
    owner_name: str
    note: Optional[str] = None
    shared_at: str


class AskSharedChats(_Model):
    """Ask conversations colleagues have shared with you."""
    available: bool = True
    chats: list[AskSharedChat] = Field(default_factory=list)


class SpreadsheetDocumentBlock(_Model):
    """One block of a document sheet: a title, heading or text line, or a row of fields."""
    type: Literal["title", "heading", "text", "fields"]
    text: Optional[str] = None
    cells: Optional[list[str]] = None


class FilePages(_Model):
    """A file as its pages (``/api/files/pages``): how many, the first page's size in
    points; each page is drawn by ``/api/files/pages/{page}`` at the zoom asked."""
    handle: str
    name: str
    kind: str
    pages: int
    width_pt: Optional[float] = None
    height_pt: Optional[float] = None


class GridSheet(_Model):
    """One sheet laid out as on screen (``operating.xlsx_grid``): ``cells`` as ``[row, col,
    text, style, kind]`` (0-based; ``style`` an index into the workbook's ``styles``; kind
    ``n`` number, ``s`` text, ``b`` boolean, ``e`` error, ``d`` date), every cell of it;
    ``cols``/``rows`` the widths and heights the sheet sets (px), ``merges`` as ``[r1, c1, r2,
    c2]``, ``freeze`` the frozen rows and columns, its charts and pictures where anchored,
    and ``notes``: what this view does not draw."""
    name: str
    hidden: bool = False
    cells: list[list[Any]]
    cols: list[dict[str, Any]]
    rows: list[dict[str, Any]]
    merges: list[list[int]]
    freeze: dict[str, int]
    charts: list[dict[str, Any]]
    pictures: list[dict[str, Any]]
    notes: list[str]
    gridlines: bool = True
    rtl: bool = False
    tab_color: Optional[str] = None
    default_col_px: int
    default_row_px: int
    max_row: int
    max_col: int
    filled_rows: int = Field(0, description="Rows of the sheet that hold cells.")
    more_from: Optional[int] = Field(None, description="The first row whose cells are not in "
                                     "``cells`` (``/api/files/grid/rows`` gives them); None: "
                                     "every row is here.")


class GridRows(_Model):
    """More rows of one sheet (``/api/files/grid/rows``): their cells as in ``GridSheet``
    and the first row after them holding cells (None: none)."""
    cells: list[list[Any]]
    more_from: Optional[int] = None


class WorkbookGrid(_Model):
    """A workbook laid out as Excel shows it (``/api/files/grid``): every sheet, the sheet
    it opens on (``active``), its default font and the cell styles (``b``, ``i``, ``u``,
    ``s`` strike, ``sz`` points, ``c`` colour, ``f`` font, ``bg`` fill, ``ha``/``va``
    alignment, ``wrap``, ``ind`` indent, ``rot`` rotation, ``bt``/``bb``/``bl``/``br``
    borders as CSS)."""
    handle: str
    name: str
    active: int
    font: dict[str, Any]
    styles: list[dict[str, Any]]
    sheets: list[GridSheet]


class WorkLogSave(_Model):
    """The record page's or Ask's Save (kept in the browser too)."""
    saved: bool
    kind: Literal["object", "question"]
    label: str = Field(min_length=1, max_length=300)
    object_type: Optional[str] = Field(None, max_length=60)
    object_id: Optional[str] = Field(None, max_length=400)


# ---- instruct: tell it to do anything, anywhere ----------------------------------------

class InstructContext(_Model):
    """The page the instruction was typed on, attached by the app: an email (its citation),
    a record, a meeting, an autopilot item, or just the page."""
    kind: Literal["email", "source", "record", "meeting", "autopilot", "page", "brief"]
    handle: Optional[str] = Field(None, max_length=4096)
    object_type: Optional[str] = Field(None, max_length=60)
    object_id: Optional[str] = Field(None, max_length=700)
    meeting_id: Optional[str] = Field(None, max_length=200)
    item_id: Optional[str] = Field(None, max_length=200)
    page: Optional[str] = Field(None, max_length=300)


class InstructFollowUp(_Model):
    """An answer to the question an instruction asked, or the meetings to use."""
    instruction_id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
    answer: Optional[str] = Field(None, max_length=600)
    use: list[str] = Field(default_factory=list, max_length=3)


class InstructRead(_Model):
    """Something the instruction read for you, as you may open it."""
    kind: Literal["email", "record", "meeting", "work_log", "attachment"]
    label: str
    open_url: Optional[str] = None


class InstructMeeting(_Model):
    meeting_id: str
    title: str
    day: str


class InstructStep(_Model):
    kind: str
    words: str
    params: dict[str, Any] = Field(default_factory=dict)


class InstructWorkflow(_Model):
    """A recurring instruction as a proposed autopilot workflow: Draft mode, never live
    until the owner keeps it and switches it on."""
    label: str
    trigger: InstructStep
    conditions: list[InstructStep] = Field(default_factory=list)
    actions: list[InstructStep]
    mode: Literal["draft"] = "draft"


class InstructWrite(_Model):
    """An exact change prepared on the write desk (``/api/writes/{intent_id}``): each field
    as it is now and as it would be. A grant holder other than you approves it there."""
    intent_id: Optional[str] = None
    label: str
    changes: list[WriteChange] = Field(default_factory=list)
    problems: list[str] = Field(default_factory=list)
    status: Literal["prepared", "refused"]


class EntryOption(_Model):
    """A suggested value for a held field, from a record the reader opens: picking it
    fills the confirm form; it is never used until the person confirms it."""
    value: str
    record: Optional[str] = Field(None, description="The record to send back as "
                                  "``EntryConfirm.record`` (customer, supplier, item).")
    currency: Optional[str] = None
    unit: Optional[str] = None
    basis: str
    date: Optional[str] = None


class EntryField(_Model):
    """One value the BC entry needs: cited (from the records or the document), a check
    the person settles, or confirmed by the person (who and when)."""
    key: str = Field(description="``customer``, ``supplier`` or ``line:<n>:item|quantity|"
                     "unit_price``: what ``EntryConfirm.key`` names.")
    field: Literal["customer", "supplier", "item", "quantity", "unit_price"]
    line: Optional[int] = None
    label: str
    status: Literal["cited", "check", "confirmed"]
    value: Optional[str] = None
    currency: Optional[str] = None
    reason: Optional[str] = None
    confirmed_by: Optional[str] = None
    confirmed_at: Optional[str] = None
    options: list[EntryOption] = Field(default_factory=list)


class EntryHold(_Model):
    """An order or PO held until every check is settled (``/api/entries/{entry_id}``):
    only the person preparing it sees and confirms it. Confirming writes nothing to BC:
    once ``open`` is 0 the entry goes to the write desk (``write``), where a colleague
    who holds the write grant approves it."""
    entry_id: str
    kind: Literal["order", "purchase_order"]
    label: str
    fields: list[EntryField]
    open: int = Field(description="Checks still to settle.")
    write: Optional[InstructWrite] = Field(None, json_schema_extra=_optional)


class EntryConfirm(_Model):
    """One value the person enters or confirms: a record (``record``) for the customer,
    supplier or item; a number (``value``) for a quantity; a number and ``currency`` for
    a price."""
    key: str = Field(max_length=40)
    value: Optional[str] = Field(None, max_length=40)
    record: Optional[str] = Field(None, max_length=400)
    currency: Optional[str] = Field(None, max_length=8)


ChartKind = Literal["bar", "line", "area", "pie", "donut", "scatter", "histogram", "heatmap",
                    "waterfall", "funnel", "combo", "kpi", "table"]


class ChartSpec(_Model):
    """What to draw from a result's rows (``operator_api.charts``): its kind, columns and
    options; it names columns, never numbers."""
    kind: ChartKind
    x: Optional[str] = Field(None, description="The label column (none: a kpi or histogram).")
    y: list[str] = Field(min_length=1, max_length=12, description="The value columns.")
    y2: list[str] = Field(default_factory=list, max_length=6, json_schema_extra=_optional,
                          description="A combo's columns drawn as lines on a right axis.")
    split: Optional[str] = Field(None, json_schema_extra=_optional, description=(
        "Long rows (x, group, value): one series (a heatmap's row) per value of this column."))
    facet: Optional[str] = Field(None, json_schema_extra=_optional,
                                 description="Small multiples: one panel per value.")
    label: Optional[str] = Field(None, json_schema_extra=_optional,
                                 description="A scatter's point names.")
    stacked: bool = Field(False, json_schema_extra=_optional)
    horizontal: bool = Field(False, json_schema_extra=_optional)
    trend: bool = Field(False, json_schema_extra=_optional,
                        description="A scatter's least-squares line and correlation r.")
    bins: Optional[int] = Field(None, ge=1, le=40, json_schema_extra=_optional)
    over_time: dict[str, Literal["flow", "level"]] = Field(
        default_factory=dict, json_schema_extra=_optional, description=(
            "Per value column, what it is over time as the requester said: flow (added up "
            "when a long series is drawn by week, month or year) or level (each period's "
            "last value). A column not named is a level, never added up."))
    over_time_why: Optional[str] = Field(None, max_length=300, json_schema_extra=_optional,
                                         description="The requester's reason for over_time.")


class AskChartSeries(_Model):
    name: str = Field(description="The result column (or split value) the values are from.")
    values: list[Optional[float]] = Field(description="One per label; null: not a number.")
    axis: Optional[Literal["right"]] = Field(None, json_schema_extra=_optional,
                                             description="right: a combo's line axis.")


class AskChartPanel(_Model):
    """One of a chart's small multiples: the rows of one facet value."""
    title: str
    labels: list[str]
    series: list[AskChartSeries]


class AskChartTrend(_Model):
    """A scatter's least-squares line y = slope * x + intercept through its n points and
    their correlation r (how closely they move together, never cause)."""
    slope: float
    intercept: float
    r: float
    n: int


class AskChartMeasure(_Model):
    """The catalogue entry a chart's result answers (``operating.measures``)."""
    id: str
    name: str
    definition: str
    owner: str = ""
    period: str = ""


class TileTable(_Model):
    """Rows a tile's card shows: a table the host printed from one result (``ask_show``)."""
    columns: list[str] = Field(default_factory=list)
    rows: list[list[str]] = Field(default_factory=list)
    total: Optional[int] = None
    complete: bool = True
    caption: Optional[str] = None
    notes: list[str] = Field(default_factory=list)
    result: Optional[str] = None


class TileFigureValue(_Model):
    """A tile's figure as the host computed it from one result cell: the number (exact, as
    text), its currency when the result says, whether it is money, its unit (``pct``)."""
    number: str
    currency: Optional[str] = None
    money: bool = False
    unit: Optional[str] = None


class TilePresentation(_Model):
    """How a tile's card shows its answer (``operator_api.tile_presentation``): the model
    chose ``show``; every figure and row is printed from the results the answer read. A
    choice that could not be bound is ``refused`` (why, in words): the card shows the
    answer's words."""
    show: Optional[Literal["figure", "series", "list", "table", "status"]] = None
    title: Optional[str] = None
    figure: Optional[str] = None
    figure_value: Optional[TileFigureValue] = None
    period: Optional[str] = None
    compare: Optional[str] = None
    direction: Optional[Literal["up", "down", "flat"]] = None
    detail: Optional[str] = None
    status: Optional[str] = None
    note: Optional[str] = None
    tone: Optional[Literal["good", "warn", "bad", "neutral"]] = None
    area: Optional[Literal["finance", "sales", "purchasing", "quality", "production", "team",
                           "insights"]] = None
    chart: Optional["AskChart"] = None
    table: Optional[TileTable] = None
    left_off: list[str] = Field(default_factory=list, description="Optional parts left off: "
                                "a figure in them no result it read holds.")
    refused: Optional[str] = None


class AskChart(_Model):
    """A chart drawn from one query result: ``labels`` are the x column's values in the
    result's row order (a histogram's bins, a pie's slices), each series one numeric
    column (or one split value) of the same rows."""
    kind: ChartKind
    title: str
    x: str = Field(description="The result column the labels are from.")
    labels: list[str]
    series: list[AskChartSeries]
    as_of: Optional[str] = None
    sql: Optional[str] = Field(None, description="The statement whose rows it draws: pinned "
                               "(POST /api/insights) it reads again as whoever opens it.")
    assumptions: list[str] = Field(default_factory=list, json_schema_extra=_optional,
                                   description="The choices the answer that drew it rests on "
                                   "(``AnswerExtras.assumptions``), shown with its working.")
    spec: Optional[ChartSpec] = Field(None, json_schema_extra=_optional,
                                      description="What it was drawn as (pinning keeps it).")
    rows: Optional[int] = Field(None, json_schema_extra=_optional,
                                description="Rows of the result it was drawn from.")
    shown: Optional[int] = Field(None, json_schema_extra=_optional,
                                 description="Rows of those the chart shows.")
    partial: bool = Field(False, json_schema_extra=_optional,
                          description="The result held only its statement's first rows.")
    rows_total: Optional[int] = Field(None, json_schema_extra=_optional,
                                      description="How many rows the statement has in all, "
                                      "when the result held only its first rows.")
    omitted: int = Field(0, json_schema_extra=_optional,
                         description="Series (split values, panels) not drawn.")
    currency: Optional[str] = Field(None, json_schema_extra=_optional,
                                    description="The one currency the rows are in.")
    xs: Optional[list[Optional[float]]] = Field(None, json_schema_extra=_optional,
                                                description="A scatter's x values.")
    trend: Optional[AskChartTrend] = Field(None, json_schema_extra=_optional)
    edges: Optional[list[float]] = Field(None, json_schema_extra=_optional,
                                         description="A histogram's bin edges.")
    skipped: Optional[int] = Field(None, json_schema_extra=_optional,
                                   description="A histogram's rows with no number.")
    panels: Optional[list[AskChartPanel]] = Field(None, json_schema_extra=_optional)
    open_period: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="The label of a calendar period not over at as_of (a month, quarter, "
                    "year, week or day): its figures are of part of it.")
    first_period: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="The label of the earliest calendar period the statement's window "
                    "starts inside (a month, quarter or year): its figures are of part of it.")
    measure: Optional[AskChartMeasure] = Field(
        None, json_schema_extra=_optional,
        description="The agreed measure or report its rows are, with its definition.")
    aggregation: Optional[str] = Field(
        None, json_schema_extra=_optional,
        description="Plain-English disclosure when a high-point time-series chart was "
                    "aggregated into coarser buckets (e.g. '240 daily points shown as 35 weekly totals').")


class ChartFile(_Model):
    """A chart you were shown, to download as a plain Excel workbook of its rows."""
    chart: AskChart
    format: Literal["xlsx"]


class ExportTable(_Model):
    """One table to include as a sheet of a plain Excel export (its header and rows)."""
    title: str = Field("", max_length=200)
    columns: list[str] = Field(default_factory=list)
    rows: list[list[Optional[str]]] = Field(default_factory=list)
    sql: Optional[str] = Field(None, max_length=20000)
    as_of: Optional[str] = Field(None, max_length=64)
    total_rows: Optional[int] = Field(None, ge=0, json_schema_extra=_optional)
    records: Optional[int] = Field(None, ge=0, json_schema_extra=_optional)
    truncated: bool = Field(False, json_schema_extra=_optional)


class ExportXlsxRequest(_Model):
    """Export any chart, table or answer into one plain Excel workbook."""
    title: str = Field("Export", max_length=200)
    summary: str = Field("", max_length=20000)
    tables: list[ExportTable] = Field(default_factory=list)
    charts: list[AskChart] = Field(default_factory=list)
    citations: list[dict[str, Any]] = Field(default_factory=list)


class InsightInfo(_Model):
    """One insight on a dashboard: a built-in definition or one the person saved."""
    id: str = Field(description="A built-in's name, or 's<n>' for one you saved.")
    title: str
    about: str = Field(description="Its definition in plain words (a saved one: the "
                       "question it answers).")
    group: str
    saved: bool
    asked: bool = Field(False, json_schema_extra=_optional,
                        description="A tile: the person's own question, its answer kept "
                        "from when they last asked (never asked again ahead of them), so its "
                        "figure is as of that answer until they ask again.")
    question: Optional[str] = None
    chart: Optional[ChartSpec] = None
    schedule: Literal["", "hourly", "daily", "weekly"] = ""
    notify: Literal["never", "rows", "new_rows", "every_run", "crosses"] = "never"
    watch: Optional["InsightWatch"] = Field(None, description="The number it watches "
                                            "(notify crosses).")
    last_run: Optional[str] = Field(None, description="A scheduled one: when it last ran "
                                    "by itself and what it found, in plain words.")
    fixed_dates: Optional[str] = Field(None, description="A saved one whose statement names "
                                       "fixed dates: the first and last it names "
                                       "('2026-01-01 to 2026-11-21'); it reads the rows "
                                       "again but not later dates.")
    measure: Optional[MeasureCited] = Field(None, json_schema_extra=_optional,
                                            description="A catalogue measure's tile: the "
                                            "definition its figures are, with owner, "
                                            "version and the day it was set.")
    page_id: Optional[str] = Field(None, json_schema_extra=_optional,
                                   description="Saved answer page id when saved as part of "
                                   "a whole Ask answer.")
    page_title: Optional[str] = Field(None, json_schema_extra=_optional,
                                      description="Saved answer page title when saved as part "
                                      "of a whole Ask answer.")


class MeasureInfo(_Model):
    """One agreed business measure (``operating/measures.json``): its definition only, no
    figure. The same for every reader: what it reads is decided when it runs."""
    id: str
    name: str
    definition: str
    owner: str = Field(description="Who agrees the definition (Finance, Quality, ...).")
    unit: str = Field(description="money, count, quantity or percent.")
    source: str = Field(description="The business view it is read from.")
    dimensions: list[str] = Field(description="What it can be broken down by.")
    period: str = Field(description="The period it reads when none is named.")
    denominator: Optional[str] = Field(None, json_schema_extra=_optional,
                                       description="What a ratio measure divides by.")
    ask: Optional[str] = Field(None, json_schema_extra=_optional,
                               description="A question it answers, to try in Ask.")
    version: Optional[str] = Field(None, json_schema_extra=_optional,
                                   description="Its definition version.")
    defined_on: Optional[str] = Field(None, json_schema_extra=_optional,
                                      description="The day that version was set (ISO).")
    sql: Optional[str] = Field(None, json_schema_extra=_optional,
                               description="The governed SQL statement that computes this measure.")
    synonyms: list[str] = Field(default_factory=list, json_schema_extra=_optional,
                                description="The words people use for the same figure "
                                "(\"sales\" and \"invoiced\" are revenue).")
    checked: Optional["MeasureChecked"] = Field(None, json_schema_extra=_optional,
                                                description="What the nightly number check "
                                                "says of it now (absent: not asked).")


class MeasureChecked(_Model):
    """The nightly number check's word on one measure (``operating.numbers_check``): trusted
    only when its last run is current and every figure it compared for this measure matched
    the database; anything else is not verified, with why."""
    status: Literal["trusted", "not_verified"]
    why: str = Field(description="In words: what the check found, or why there is no check.")
    checked_at: Optional[str] = Field(None, description="When that check ran (ISO, UTC).")
    result: Optional[Literal["differs", "not_checked"]] = Field(
        None, json_schema_extra=_optional,
        description="For a measure that is not trusted: differs (a figure of this version "
        "differed from the database) or not_checked (no run, an old run, no check of this "
        "version, or a figure that could not be read).")


class HomeWork(_Model):
    """One kind of record a person worked on (Home's start is picked from these)."""
    type: str = Field(description="The record type.")
    name: str = Field(description="Its name in words.")
    records: int = Field(description="Distinct records of it they acted on in the window.")
    share: float = Field(description="That count's share of all the records they acted on.")


class HomeFit(_Model):
    """Home's metric cards: your own tiles whose answer the model gave as one headline figure
    (``operator_api.tile_insights``), nothing preloaded; your own Customize choices always win
    over it."""
    basis: Literal["company", "work", "none", "unread"] = Field(
        description="company: the company desk (the owner and full readers): its metric "
        "cards are your own tiles (``measures``) and its panels the model's answers; work: "
        "your own desk, its cards your own tiles (none when you have none). none and unread "
        "are no longer served (kept for older pages).")
    measures: list[str] = Field(default_factory=list, description="Your own tiles' ids for "
                                "the cards, in the order you added them.")
    work: list[HomeWork] = Field(default_factory=list, description="Not served (always "
                                 "empty): the cards are your own tiles.")
    window_days: int = Field(description="Not served (always 0): kept for older pages.")
    counted_at: Optional[str] = Field(None, json_schema_extra=_optional,
                                      description="Not served.")


class InsightList(_Model):
    scope: Literal["everyone", "self"] = Field(description="everyone: the people views list "
                                               "everyone; self: only your own row.")
    items: list[InsightInfo]
    saving: bool = Field(description="Whether you can pin and save insights here.")
    measures: list[MeasureInfo] = Field(default_factory=list, json_schema_extra=_optional,
                                        description="Not served (always empty): no catalogue "
                                        "of measures is listed (owner 12-09).")
    hidden: list[InsightInfo] = Field(default_factory=list, json_schema_extra=_optional,
                                      description="Charts you may be shown that you took off "
                                      "your dashboard (add one back from here).")
    customised: bool = Field(False, json_schema_extra=_optional,
                             description="Whether the order or the charts are your own.")
    layout_problem: Optional[str] = Field(None, json_schema_extra=_optional,
                                          description="Your own arrangement could not be read: "
                                          "the standard one is shown, and this says so.")
    home: Optional[HomeFit] = Field(None, json_schema_extra=_optional,
                                    description="Home's metric cards: your own tiles.")
    panels: list[PanelAnswer] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="Every panel the 12-08 screens show, each with whether you asked it: a "
                    "Home module naming an id that is neither here nor in ``items`` is no "
                    "longer served (it is left off, never read).")


class InsightLayout(_Model):
    """A person's own arrangement of their dashboard: the order of their charts and the ones
    they took off (kept whole, per person)."""
    order: list[str] = Field(description="Chart ids in the order they are shown.")
    hidden: list[str] = Field(default_factory=list, description="Chart ids taken off.")


class InsightServed(_Model):
    """How an insight's answer was served (contract C1 status words): ``failed`` when the
    shared fast copy could not serve it and it was read live instead, with why."""
    status: Literal[VALUE_STATUSES]  # type: ignore[valid-type]  (C1: operating/value.py)
    reason: str = ""


class InsightResult(InsightInfo):
    """An insight read now as you: its statement, rows, chart and the people they name."""
    sql: str = Field(description="The statement it reads (its definition, exactly).")
    columns: list[str]
    rows: list[list[Optional[str]]]
    people: list[Optional[str]] = Field(description="Per row: the Team key of the person "
                                        "it is about (open /team), or null.")
    row_count: int
    truncated: bool
    total_rows: Optional[int] = Field(None, description="How many rows the statement has in "
                                      "all when ``truncated`` (row_count is the rows shown); "
                                      "null when it could not be counted.")
    not_measurable: Optional[str] = Field(None, description="Why a tile that read no rows "
                                          "cannot be measured (a column it needs holds no "
                                          "value anywhere): shown instead of an empty chart.")
    as_of: Optional[str] = None
    read_at: str
    period: Optional[str] = Field(None, json_schema_extra=_optional, description=(
        "The period a tile's figure is for, in the words its model gave with the card (e.g. "
        "'November 2026'); null when it named none."))
    drawn: Optional[AskChart] = None
    work: Optional[QueryWork] = Field(None, json_schema_extra=_optional,
                                      description="The views its statement reads and the filters it applies.")
    served: Optional[InsightServed] = Field(
        None, json_schema_extra=_optional, description="Set when the shared fast copy did "
        "not serve this answer (status failed, with why): it was read live instead.")
    checked: Optional["InsightChecked"] = Field(None, json_schema_extra=_optional,
                                                 description="The 'checked' line of a measure tile: "
                                                 "do its rows add up to the measure's own total.")
    excluded: list["ExcludedCount"] = Field(default_factory=list, description="A measure "
                                            "tile's stated exclusions (S2): the records its "
                                            "definition leaves out, each with its count, "
                                            "shown under the value.")


class InsightChecked(_Model):
    """Whether a measure tile's rows add up to the measure's own figure for the same window,
    read through the same door when the tile was stored (``status``: reconciles, differs or
    not_checked, with ``says`` in words and the totals compared)."""
    status: str
    says: str


class ExcludedCount(_Model):
    """What a measure's definition leaves out unless counted in (a registry parameter,
    S2): how many records, said in its own words."""
    parameter: str
    says: str
    n: Optional[int] = Field(None, description="How many records it leaves out; null when "
                             "they could not be counted (``why``).")
    value: Optional[str] = Field(None, description="The measure's value over those records.")
    why: Optional[str] = Field(None, description="Why they could not be counted.")


class InsightSave(_Model):
    """Pin a statement, or a query result an answer cited. ``result`` (``sql://<id>``) pins
    by the stored result handle: the statement stays on the server (people never see one),
    the tile reads it again as whoever opens it, and ``described`` is the plain description
    the answer gave it. Exactly one of ``sql`` and ``result``."""
    title: str = Field(min_length=1, max_length=160)
    question: str = Field("", max_length=2000)
    sql: Optional[str] = Field(None, min_length=1, max_length=8000)
    result: Optional[str] = Field(None, pattern=r"^sql://[0-9a-f]{20}$",
                                  description="A result your answer cited (``CitedTable.result``).")
    described: Optional[str] = Field(None, max_length=600, description="The model's plain "
                                     "description of what the result is (``CitedTable.described``).")
    chart: Optional[ChartSpec] = None
    schedule: Literal["", "hourly", "daily", "weekly"] = ""
    notify: Literal["never", "rows", "new_rows", "every_run", "crosses"] = "never"
    watch: Optional[dict[str, Any]] = None

    @model_validator(mode="after")
    def _one_source(self) -> "InsightSave":
        if (self.sql is None) == (self.result is None):
            raise ValueError("Pin a statement or a result an answer cited, not both and not neither.")
        return self


class InsightWatchCreate(_Model):
    """Deterministic SQL monitor over a catalogue measure (reuses ``insights.measure_watch``)."""
    measure: str = Field(min_length=1, max_length=120)
    schedule: Literal["hourly", "daily", "weekly"] = "daily"
    above: Optional[float] = None
    below: Optional[float] = None
    move_pct: Optional[float] = None
    days: Optional[int] = Field(None, ge=1, le=365)


class InsightDeleted(_Model):
    deleted: bool


class InsightAnswerItem(_Model):
    """One chart, query, or catalogue measure from an Ask answer to save into an Insights page."""
    title: str = Field(min_length=1, max_length=160)
    question: str = Field("", max_length=2000)
    sql: Optional[str] = Field(None, max_length=8000,
                               description="Read-only SQL statement over the business views.")
    measure: Optional[str] = Field(None, max_length=64,
                                   description="Catalogue measure id (operating/measures.json), "
                                   "used when sql is omitted.")
    by: Optional[Any] = Field(None, description="Optional breakdown dimension (or pair) for measure.")
    days: Optional[int] = Field(None, ge=1, le=3650, description="Optional rolling days for measure.")
    compare: bool = False
    period: Optional[str] = Field(None, max_length=64)
    against: Optional[str] = Field(None, max_length=64)
    filter: Optional[dict[str, Any]] = None
    parameters: Optional[dict[str, bool]] = None
    chart: Optional[ChartSpec] = None
    schedule: Literal["", "hourly", "daily", "weekly"] = ""
    notify: Literal["never", "rows", "new_rows", "every_run"] = "never"


class InsightAnswerSave(_Model):
    """One-step request to save a whole Ask answer (title, summary, charts, and queries/measures)
    as a cohesive Insights page owned by the authenticated reader."""
    title: str = Field(min_length=1, max_length=160)
    summary: str = Field("", max_length=4000)
    question: str = Field("", max_length=2000)
    items: list[InsightAnswerItem] = Field(min_length=1, max_length=20)


class InsightAnswerPage(_Model):
    """A cohesive saved Insights page created from one Ask answer, strictly scoped to its owner."""
    id: str = Field(description="Saved page id ('p<12 hex chars>').")
    title: str
    summary: str = ""
    question: str = ""
    created_at: str = ""
    items: list[InsightInfo]


class InsightAnswerPageList(_Model):
    pages: list[InsightAnswerPage]


class InsightWatchWhere(_Model):
    column: str = Field(min_length=1, max_length=63)
    value: str = Field(min_length=1, max_length=200)


class InsightWatch(_Model):
    """A line a number of a saved insight is watched against: a run tells you when some
    row's ``column`` is ``above`` / ``below`` ``value`` and the run before had none."""
    column: str = Field(min_length=1, max_length=63)
    op: Literal["above", "below"]
    value: float
    row: Literal["any", "latest", "total"] = Field(
        "any", description="any: some row; latest: the last row along the chart's axis "
        "(per currency unless where names one), so earlier periods never fire; total: the "
        "column's sum over the rows (one currency).")
    where: Optional[InsightWatchWhere] = Field(
        None, description="Only the rows whose column holds this value (a currency).")
    order: Optional[str] = Field(None, min_length=1, max_length=63,
                                 description="The axis column latest is read along.")


class InsightSchedule(_Model):
    """When one of your saved insights runs by itself, and when what it finds comes to you
    on Home (``notify``: rows = any row, new_rows = a row the last run did not have,
    crosses = a number crossed the line in ``watch``)."""
    schedule: Literal["", "hourly", "daily", "weekly"]
    notify: Literal["never", "rows", "new_rows", "every_run", "crosses"]
    watch: Optional[InsightWatch] = None


class InsightNews(_Model):
    """A run of one of your saved insights that came to you: how many rows it found (open
    the insight to read them, live, as you)."""
    run_id: str
    insight_id: str
    title: str
    ran_at: str
    row_count: int
    new_rows: int
    said: str = Field(description="One plain line: what it found.")
    ask: str = Field("", description="A monitor's question to ask about it (why it moved), "
                                     "'' when it has none.")


class InsightNewsList(_Model):
    items: list[InsightNews]


class InsightNewsSeen(_Model):
    seen: bool


class AskDocumentChange(_Model):
    """One change in an edited copy: where (a paragraph, slide, cell or form blank), the
    text as it was and as it is in the copy."""
    field: str
    before: str = ""
    after: str = ""


class AskDocument(_Model):
    """A file the Ask made for you: its name, kind, size and download link; for an edited
    copy or a redline, every change in it (before and after) to review before using it."""
    name: str
    kind: str = Field(description="The file's own kind (its extension): any file a "
                                  "program can make (``plx.build_file``).")
    size: int
    download_url: str
    artifact_url: Optional[str] = Field(
        default=None, json_schema_extra=_optional,
        description="An interactive page (HTML the Ask built): shown in a frame that runs "
                    "its own scripts with no network, no parent and no cookies.")
    changes: list[AskDocumentChange] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="An edited copy's or a redline's changes, in order (empty for a new "
                    "file).")
    versions: list["AskDocumentVersion"] = Field(
        default_factory=list, json_schema_extra=_optional,
        description="The file's earlier versions, oldest first (a page fixed or edited "
                    "again is this file's next version, never a second file): each still "
                    "kept and shown on request; this entry is the latest.")


class AskDocumentVersion(_Model):
    """An earlier version of a file the Ask made: its own download link (and, for a page,
    its own frame), kept as it was."""
    download_url: str
    artifact_url: Optional[str] = Field(default=None, json_schema_extra=_optional)
    name: Optional[str] = Field(default=None, json_schema_extra=_optional)
    size: Optional[int] = Field(default=None, json_schema_extra=_optional)


class InstructDocument(_Model):
    """A document made as a file, and its upload to SharePoint as a draft you approve
    (``/api/instruct/uploads/{upload_id}``)."""
    name: str
    kind: Literal["docx", "xlsx", "pdf", "pptx", "csv"]
    size: int
    digest: str
    download_url: str
    upload_id: str
    folder: Optional[str] = None


class FillCitation(_Model):
    """Where a filled value was read: the record, its property and the source it came
    from (``open_url`` opens that source as you may read it)."""
    record: str
    field: str
    source: str
    open_url: Optional[str] = None


class FillField(_Model):
    """One blank of the form: what it held, what the fill put there and why."""
    label: str
    before: str
    after: str
    status: Literal["filled", "kept", "person_only", "unknown_field", "no_fact",
                    "ambiguous", "suggested"] = Field(description=(
                        "filled: from one value the records agree on (``citation``); kept: it "
                        "already held a value; person_only: a signature, signer or signing "
                        "date; unknown_field: no rule for the label; no_fact: no record read "
                        "holds it; ambiguous: the records disagree; suggested: a value from "
                        "a source that cannot be certain (``after``, ``citation``) for the "
                        "person to check, not written. Only filled changes."))
    reason: str = ""
    citation: Optional[FillCitation] = None


class FillReply(_Model):
    """The filled copy as a reply to the email the form came in, carrying the file: never
    sent from here. ``card_id`` opens it in the action dialog (``/api/actions/preview``),
    where the reader previews the exact message and file and confirms the send themselves;
    ``not_available`` (with ``missing``) when no such reply can be prepared."""
    to: list[str]
    subject: str
    attachment: str
    status: Literal["ready", "not_available"]
    missing: list[str]
    card_id: Optional[str] = Field(None, max_length=200, json_schema_extra=_optional)
    actions: list[CardActionOffer] = Field(default_factory=list, json_schema_extra=_optional,
                                           description="The sends that carry the file.")


class ArtifactView(_Model):
    """A one-time view of an interactive page, for the frame the app shows it in (a frame
    carries no sign-in header; ``operator_api.artifact_views``)."""
    url: str = Field(description="The page's own route with the view: framed once, within "
                                 "a minute of being made.")


class InstructFill(_Model):
    """A form filled from the records as a new file (the original is never changed),
    every blank listed with its source, for review before anything is saved. Saving it
    to SharePoint is the upload you approve (``/api/instruct/uploads/{upload_id}``)."""
    name: str = Field(description="The filled copy's file name.")
    original: str
    kind: Literal["docx", "xlsx", "pdf"]
    record: ObjectRef
    counts: dict[str, int]
    fields: list[FillField]
    notes: list[str] = Field(default_factory=list)
    digest_before: str
    digest_after: Optional[str] = None
    size: int = Field(0, description="The filled copy's bytes (0: nothing was filled).")
    download_url: Optional[str] = Field(None, description="The filled copy, for you only; "
                                                          "none when nothing was filled.")
    upload_id: Optional[str] = None
    folder: Optional[str] = None
    reply: Optional[FillReply] = None


class DocFillRequest(_Model):
    """Fill this form for this record: the file (base64), the record (an identifier such
    as "PO 1234" or a record id), and optionally the SharePoint file it came from (the
    filled copy goes beside it) or the email it came in (a reply is prepared)."""
    name: str = Field(min_length=1, max_length=200)
    data: str = Field(min_length=1, max_length=11_200_000)
    record: str = Field(min_length=1, max_length=700)
    source: Optional[str] = Field(None, max_length=4096)
    reply_to: Optional[str] = Field(None, max_length=4096)


class InstructPart(_Model):
    """What an instruction came back with beside its drafts: one question (or, when it
    was unclear whether to do it or answer it, ``route``), exact writes, documents or a
    proposed workflow; and what continuing it needs (its words, page, your answers, the
    meetings used and offered). Nothing is sent, written or uploaded until a person
    approves it."""
    status: Literal["question", "drafted", "workflow", "route"]
    text: str
    question: Optional[str] = None
    options: list[str] = Field(default_factory=list, max_length=4, description="Choices "
                               "for the question, each from your materials; answering in "
                               "your own words works too.")
    proposed: list[InstructMeeting] = Field(default_factory=list, description="Meetings "
                                            "whose notes the question proposes to use.")
    meetings: list[InstructMeeting] = Field(default_factory=list, description="Meetings you "
                                            "attended that may hold context.")
    writes: list[InstructWrite] = Field(default_factory=list)
    entry: Optional[EntryHold] = Field(None, json_schema_extra=_optional,
                                       description="An order or PO held until you settle "
                                       "its checks.")
    documents: list[InstructDocument] = Field(default_factory=list)
    fills: list[InstructFill] = Field(default_factory=list, description="Forms filled from "
                                      "the records, each as a new file to review.")
    workflow: Optional[InstructWorkflow] = None
    read: list[InstructRead] = Field(default_factory=list)
    context: dict[str, Any] = Field(default_factory=dict)
    answers: list[str] = Field(default_factory=list)
    meetings_used: list[str] = Field(default_factory=list)
    files: list[AskAttachmentNote] = Field(default_factory=list, description="The files "
                                           "this instruction read (never their content): "
                                           "continuing it needs them attached again.")
    template: Optional["TemplateFilled"] = Field(None, json_schema_extra=_optional,
                                                 description="A saved template filled "
                                                 "from the record the line names.")


class PreparedChange(_Model):
    field: str
    before: Any = None
    after: Any = None


class PreparedAttachment(_Model):
    """A file an email carries: its name and size, opened from
    ``/api/instruct/files/{file_id}`` (a file your Ask made for you)."""
    name: Optional[str] = None
    size: Optional[int] = None
    file_id: Optional[str] = None


class PreparedMessage(_Model):
    """A mail or Teams message as it is sent: sender, recipients, subject, the full body
    and the files attached."""
    sender: Optional[str] = None
    to: list[str] = Field(default_factory=list)
    cc: list[str] = Field(default_factory=list)
    subject: Optional[str] = None
    body: Optional[str] = None
    attachments: list[PreparedAttachment] = Field(default_factory=list,
                                                  json_schema_extra=_optional)


class PreparedTarget(_Model):
    """One action exactly as the executor runs it: every field it builds the request
    from (``prepared_writes.shown_action``); ``record`` is the record's name as read from
    the system (None: a new record or a message); ``company`` the BC company the request
    goes to (``{"id", "name"}``: its id and BC's name for it; BC actions only)."""
    kind: Optional[str] = None
    system: Optional[str] = None
    operation: Optional[str] = None
    target: Any = None
    record: Optional[str] = None
    company: Any = None
    fields: Any = None
    people: list[str] = Field(default_factory=list)
    condition: Any = None
    decision: Optional[str] = None
    message: Optional[PreparedMessage] = None


class PreparedOutcome(_Model):
    kind: Optional[str] = None
    status: Optional[str] = None
    mode: Optional[str] = None
    reasons: Optional[list[str]] = None
    key: Optional[str] = None


class PreparedWrite(_Model):
    """A change Ask or an autopilot prepared in a business system for the person
    (``operating.prepared_writes``): nothing is written before their two-step confirm.
    ``live``/``missing``/``acknowledge``/``preview_hash`` come with a preview only."""
    prepared_id: str
    state: Literal["prepared", "confirmed", "dismissed", "undone", "expired", "not_run"]
    origin: Optional[str] = None
    expires: Optional[str] = None
    title: Optional[str] = None
    reason: Optional[str] = None
    citations: list[str] = Field(default_factory=list)
    actions: list[PreparedTarget] = Field(default_factory=list)
    diff: list[PreparedChange] = Field(default_factory=list)
    undo: list[str] = Field(default_factory=list)
    outcome: list[PreparedOutcome] = Field(default_factory=list)
    live: Optional[bool] = None
    missing: list[str] = Field(default_factory=list)
    acknowledge: list[str] = Field(default_factory=list)
    preview_hash: Optional[str] = None


class TeamsConnection(_Model):
    """Your own Teams sign-in (so a Teams reply you confirm posts as you): never the token."""
    connected: bool
    scopes: list[str] = Field(default_factory=list)
    connected_at: Optional[str] = None
    used_at: Optional[str] = None
    missing: list[str] = Field(default_factory=list, description="What this server still "
                               "lacks for a sign-in (empty: you can connect).")


class TeamsConnectStart(_Model):
    url: str = Field(description="The Microsoft sign-in address to open.")


class PreparedWrites(_Model):
    items: list[PreparedWrite] = Field(default_factory=list)


class PreparedConfirmRequest(_Model):
    preview_hash: str = Field(min_length=64, max_length=64)
    confirm: bool


class UploadPreview(_Model):
    upload_id: str
    name: str
    kind: str
    size: int
    digest: str
    folder: Optional[str] = None
    before: str
    after: str
    problems: list[str]
    missing: list[str]
    preview_hash: str
    acknowledge: list[str] = Field(default_factory=list, description=(
        "Why this upload is not a routine write, in words: the reader's confirm accepts "
        "each (the preview_hash covers them)."))
    status: Literal["prepared", "would_upload", "uploaded", "failed", "unknown"] = Field(
        description="would_upload: approved and recorded, not made (``missing`` says why); "
                    "uploaded: made through the gated write path; unknown: check SharePoint.")


class UploadApprove(_Model):
    confirm: bool = Field(description="True only from the person's second (Confirm) click.")
    preview_hash: str = Field(max_length=64)


# AskDraft names CardActionOffer before it is defined
AskDraft.model_rebuild()
AutopilotDraftChoice.model_rebuild()
AutopilotCountdown.model_rebuild()
AutopilotPrepared.model_rebuild()
AnswerPayload.model_rebuild()
ChartsEvent.model_rebuild()
AskDocument.model_rebuild()
DocumentsEvent.model_rebuild()
AskTurnEnded.model_rebuild()
WorkLogTurn.model_rebuild()
WorkLogResume.model_rebuild()
WorkLogThread.model_rebuild()
AskRequest.model_rebuild()
TemplateFillField.model_rebuild()
TemplateFilled.model_rebuild()
TemplateProposal.model_rebuild()
InstructPart.model_rebuild()


class RecurringInstruction(_Model):
    """One of your recurring instructions: what it does, when it runs (US Eastern), its
    state, and its last and next run."""
    id: str
    text: str
    label: str
    kind: str
    params: dict[str, Any] = Field(default_factory=dict)
    words: str
    hour: int
    state: Literal["active", "paused"]
    created: float
    last_run: Optional[float] = None
    next_run: Optional[float] = None
    last_result: Optional[str] = None


class RecurringInstructions(_Model):
    instructions: list[RecurringInstruction] = Field(default_factory=list)


class RecurringKeep(_Model):
    text: str = Field(min_length=1, max_length=1000)
    sender: Optional[str] = Field(None, max_length=120, description="A \"whenever\" line: "
                                  "the mail is from this address or domain.")
    subject: Optional[str] = Field(None, max_length=120, description="A \"whenever\" line: "
                                   "every one of these words is in the subject.")
    label: Optional[str] = Field(None, max_length=120)
    hour: Optional[int] = Field(None, ge=0, le=23)


class RecurringChange(_Model):
    label: Optional[str] = Field(None, max_length=120)
    hour: Optional[int] = Field(None, ge=0, le=23)
    weekday: Optional[Literal["monday", "tuesday", "wednesday", "thursday", "friday",
                              "saturday", "sunday"]] = None
    state: Optional[Literal["active", "paused"]] = None


class AskWarmStatus(_Model):
    """Whether a warm Ask session is ready or starting for this reader (Ask spec 19 S3)."""
    ready: bool
    warming: bool


MeasureInfo.model_rebuild()
