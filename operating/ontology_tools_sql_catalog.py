"""plx.sql's description of what it reads (split from ``ontology_tools_sql``): the
rules the Ask is given, the generic and comms-derived tables, the record-type catalog
lines and the served views. ``ontology_tools_sql`` re-exports every name, so callers
and tests keep reading them there."""
from __future__ import annotations

import json
import time
from typing import Any, Sequence

from operating import record_lists
from operating.pg import business_views as bv
from operating.pg import sql_views


RULES = (
    "One SELECT per call over bare view names. One row per entity (copies joined, "
    "source-deleted excluded); a column holds a value only when every copy states the "
    "same, else a text column shows every copy's text joined with ' / ' (e.g. 'Croda "
    "Canada / CRODA': not a value of its own, so match a code or status on any copy's in "
    "value_copies) and a number, date or money column is empty: value_copies (jsonb, by "
    "property) lists every copy's (system, handle, value, captured_at), so read it when a "
    "column is empty, joined or copies may differ; value_disputes (jsonb, by column) names "
    "each column empty or joined because its copies differ, with every copy's (system, "
    "value): say each with its system, never pick one, and count such a row apart in a sum. "
    "Money sits beside "
    "<col>_currency (CAD/USD). Dates: "
    "America/New_York. pilot = true: a Business Central pilot record (BC issued it, no other "
    "system did). Where a row is held is only its source_systems, every system named, never "
    "inferred (comma-separated text, NOT text[]: LIKE '%bc%', never ANY()/@>). A named or "
    "linked record is reported in full whatever its flags. Text is "
    "case-sensitive: use ILIKE '%word%'. Array cols: domains @> ARRAY['example.com'] "
    "(lowercase, indexed); avoid unnest()+ILIKE. Mail per row: LATERAL (...LIMIT 1), not "
    "JOIN. emails.said is first 255 chars; full-text match: handle = "
    "ANY(mentions('emails'|'teams_messages'|'attachments', 'w1 w2')). Mail: filter "
    "emails.received_at (indexed; never scan on sent_at); the last N days is "
    "received_at > now() - interval 'N days' (from this moment, never from midnight); emails is "
    "one row per message and meetings one row per meeting (count(*) counts them; per-mailbox "
    "rows are email_copies / meeting_copies); who is on a message: sender plus "
    "addresses (To and Cc); whose mail or calendar is captured: mail_coverage; Teams: "
    "teams_messages.created_at; "
    "record arrays: records && ARRAY[...] or @>. plx.search and plx.open show times in New York (the offset is written); since/until "
    "read a bare date as a UTC day: for a New York day send the time with its offset. "
    "Joins: sales_invoices.order_handle = sales_orders.handle; sales_invoices.shipment_handle "
    "= shipments.handle; stock.product_handle = sales_order_lines.product_handle (LEFT JOIN, "
    "COALESCE(on_hand, 0)). Withheld columns read NULL. Select handle to cite.")
# the curated views that hold what was once read from the raw records: the raw relations
# (``sql_views.RAW``) are no model view (only repository-fixed reads use them); a type no
# curated view holds is read through the contracted other_records / other_record_links
RULES_GENERIC = (
    " SharePoint lists (attendance, QA/QC logs, schedules, warehouse tasks, bug trackers, "
    "expense/invoice lists) are in sharepoint_list_items (list_name, site, item_id, item_type, "
    "title, status, owner, assigned_to, due_date, updated_at, web_url, fields JSONB: custom "
    "columns via fields->>'Col'). Mission Control projects, tasks, approval gates and Planner "
    "tasks are in mission_control_items (item_kind ['project'/'task'/'approval'/'planner_task'], "
    "project, bucket, title, status, health, target, description, priority, owner, "
    "assigned_to, due_date, completed_at, updated_at, source_system, fields JSONB). Vendor "
    "Certificates of Analysis: certificates_of_analysis. Posted general-ledger lines: "
    "gl_postings; units of measure and conversions: unit_conversions; finished products: "
    "finished_products. Every captured record of every type is in records (as captured: "
    "type, label, fields jsonb, source, record_date; record_types catalogues the types and "
    "their fields) and its links in record_links; other_records holds the same records one "
    "row per real thing (twins collapsed, classed: record_type, label, fields jsonb, "
    "source_systems, record_class) with its settled links in other_record_links (from_handle "
    "/ to_handle). Numbers in fields: (fields->>'name')::numeric, money beside "
    "fields->>'name_currency'.")
RULES_TAIL = " Mail text, chats and documents: plx.search."
RULES_BASE = RULES
RULES = RULES_BASE + RULES_GENERIC + RULES_TAIL

# the generic relations' docs: the raw ones (``sql_views.RAW``) known to the internal readers'
# lineage (``ontology_tools_sql``'s ``known``), never offered to the model (``_dictionary``
# leaves them out); the contracted views over them (other_records, below) are offered
GENERIC_ABOUT = {
    "record_types": ("Catalog of captured record types. Generated from the ontology "
                     "(new sources and fields appear automatically).", {
                         "type": "text: the type's id (records.type)",
                         "name": "text: its plain name", "description": "text",
                         "systems": "text[]: the systems holding records of it",
                         "sources": "text[]: the source tables (records.source)",
                         "label_fields": "text[]: fields that name a record",
                         "date_fields": "text[]: fields that date a record; the first is its date of record",
                         "dates": "jsonb: [{field, role, means, dated_share, oldest, newest, "
                                  "future_share}]: each declared date, what it means (role "
                                  "record = the date of record, stamp = the system's own "
                                  "last-write day, other) and the share of the type's records "
                                  "that carry it; a type with none has no date of record "
                                  "(records.record_date is NULL)",
                         "identity_links": "text[]: link types joining copies of one thing",
                         "fields": "jsonb: [{name, kind, description}]",
                         "links_out": "jsonb: [{link_type, to}]",
                         "links_in": "jsonb: [{link_type, from}]",
                         "tables": "text[]: the views holding its records (a curated view, "
                                   "a mail/Teams view, or records)"}),
    "records": ("Current records of other types. For SharePoint lists prefer "
                "sharepoint_list_items first; for Mission Control / Planner tasks prefer "
                "mission_control_items first. Always filter records on type = '<Type>' (check "
                "record_types first; SharePoint lists also appear here with type = "
                "'SharePointListItem' — never claim no access to SharePoint lists without "
                "checking) and never self-join records.", {
        "record_id": "text: the record's id (record_links.from_id / to_id)",
        "handle": "text: the record's handle (join curated views' handle columns directly)",
        "type": "text: the record type (always filter on it; e.g. 'SharePointListItem' for "
                "SharePoint lists, 'PlannerTask' for Planner tasks)",
        "system": "text",
        "source": "text: the source table", "label": "text: its display name or number",
        "record_date": "text YYYY-MM-DD: its date of record (the first of record_types.date_fields); "
                       "where that date's record_types.dates role is stamp it is only the day the "
                       "source system last wrote the row, not a business date: never read it as "
                       "when the thing happened",
        "first_seen": "text: when it was first captured", "changed_at": "text",
        "fields": "jsonb: field -> value (the authority-first value of each field)"}),
    "record_links": ("Live links between captured records. Filter from_id or to_id = "
                     "ANY(ARRAY(SELECT record_id FROM records WHERE ...)), never a JOIN to records.", {
        "from_id": "text: records.record_id", "from_type": "text", "from_handle": "text",
        "link_type": "text", "to_id": "text: records.record_id", "to_type": "text",
        "to_handle": "text", "tier": "text: verified/reviewed/corroborated (solid), "
        "stored_by_text_join, lead (a guess)"}),
}
# the contracted views over the generic tables (``operating.pg.other_records``): no biz table
# of their name, only the guarded views
from operating.pg import other_records as _orr  # noqa: E402
GENERIC_ABOUT.update({
    _orr.NAME: (_orr.DOC, dict(_orr.COLUMN_DOCS)),
    _orr.LINKS: (_orr.LINK_DOC, {
        "from_id": "text: the record's id", "from_type": "text", "from_handle": "text: join "
        "other_records.handle", "link_type": "text", "to_id": "text", "to_type": "text",
        "to_handle": "text: the record at the other end (joins any view's handle)",
        "tier": "text: verified/reviewed/corroborated (solid) or stored_by_text_join; "
        "never a lead"})})
GENERIC = tuple(GENERIC_ABOUT)
# views over the communications views (``operating.pg.comms_findings``): a statement naming
# one reads with the communications settings (its rows are those of messages the reader's
# own mail and Teams views show; unset, it shows nothing)
COMMS_DERIVED_ABOUT = {
    "comms_findings": (
        "Decisions, requests, complaints, and praise. Read out of mail and Teams messages "
        "(one row per item a message states; a message this reader cannot read shows none; "
        "the summary is a model's one-line reading: open the handle with plx.open to quote "
        "the message). Note: topic can classify payment/statement chasing under delivery, "
        "order, documents or other — filter by party/text, not topic alone.", {
            "kind": "text: decision, request, complaint or praise",
            "topic": "text: delivery, pricing, quality, documents, order, payment, product, "
                     "samples, packaging, schedule, stock, service or other",
            "summary": "text: one plain sentence saying what was decided, asked or "
                       "reported",
            "who": "text: who decided, asked or complained, as the message names them "
                   "('' not named)",
            "from_side": "text: who sent the message: us (our staff), customer, outside "
                         "(another party: supplier, carrier, vendor) or '' (unknown: a Teams "
                         "sender not matched to staff)",
            "said_at": "timestamptz: when the message was sent",
            "said_date": "date: its business date",
            "source": "text: email or teams",
            "sender": "text: the message's sender (an address for mail, a name in Teams)",
            "subject": "text: the mail subject or Teams chat topic",
            "thread": "text: the mail thread (emails.thread) or Teams chat id",
            "customers": "text[]: handles of customers rows the message is about (join "
                         "customers ON handle = ANY(customers))",
            "suppliers": "text[]: handles of suppliers rows it is about"}),
    "meeting_notes": (
        "What recorded Teams meetings settled: one row per summary sentence, decision, action "
        "item, open question and risk a model read out of a meeting transcript, each with the "
        "exact words it rests on (quote). A row shows only when this reader may read the "
        "transcript it came from (its attendees and organizer, people in the same department "
        "as one of them, full readers). Search it for any question a meeting may have said "
        "something useful about, not only questions about meetings: words @@ "
        "websearch_to_tsquery('english', '<words>'). Cite and open the transcript with "
        "plx.open on handle to read what was said around it (at: where in it).", {
            "kind": "text: summary, decision, action, question or risk",
            "text": "text: the item in one plain sentence (a model's reading; quote holds the "
                    "transcript's own words)",
            "quote": "text: the exact words of the transcript the item was read from",
            "said_by": "text: the speaker of that line ('' or NULL: the transcript has no "
                       "speaker names)",
            "owner_name": "text: for an action, the person who owns it (NULL: unassigned)",
            "owner_address": "text: that person's address",
            "owner_basis": "text: how the owner is known: speaker (they said it), named (the "
                           "words name them) or unassigned (the transcript does not show who)",
            "due": "date: for an action, the date said for it (NULL: none said)",
            "status": "text: for an action, open, overdue or done (done only with evidence: "
                      "the card sent, the record changed, or a later meeting saying so)",
            "records": "text[]: object ids of the records the item names (linked when one "
                       "record answers the name)",
            "meeting": "text: the meeting's subject", "meeting_start": "timestamptz",
            "meeting_date": "date: its business date",
            "ical_uid": "text: the meeting's id (join meetings / meeting_transcripts)",
            "at": "text: the transcript line it cites (t=hh:mm:ss or line=n)",
            "handle": "text: the transcript's handle (meeting_transcripts.handle): open it "
                      "with plx.open",
            "words": "tsvector: the item's words, for words @@ websearch_to_tsquery(...)"}),
    "teams_message_files": (
        "SharePoint files linked from Teams messages. One row per message and file (exact "
        "address match, no name guessing: a shared file not captured has no row). A row "
        "shows only when this reader may read the message AND the file (files: full readers "
        "only). Join teams_messages ON handle = message_handle and sharepoint_files ON "
        "handle = file_handle; open file_handle with plx.open or read it with plx.read_document.", {
            "message_handle": "text: the Teams message's handle (teams_messages.handle)",
            "file_handle": "text: the file's handle (sharepoint_files.handle)",
            "file_name": "text: the file's name", "file_path": "text: the file's path",
            "mime_type": "text: the file's type", "size": "numeric: bytes",
            "url": "text: the address the message names (the file's SharePoint address)",
            "via": "text: url_exact (the message's address is the file's) or url_owner_path "
                   "(the file in that person's OneDrive at that path)"}),
    "po_events": (
        "PO lifecycle steps extracted from mail. One row per step a message states, once per "
        "copy of the message this reader's own mail view shows (a message this reader cannot "
        "read shows none). quote is the message's exact words: open handle with plx.open to "
        "read it. The supplier's date (kind eta) is what the supplier said, never the "
        "requested-by date: eta_means says whether it ships, is ready or arrives that day.", {
            "message_key": "text: the message, once across its copies",
            "n": "bigint: the step's number within that message's reading",
            "po_handle": "text: purchase_orders.handle (join purchase_orders ON handle = "
                         "po_handle)",
            "kind": "text: sent, acknowledged, eta, shipped, delivered, invoiced (the "
                    "supplier's bill) or proforma (a proforma invoice or prepayment request, "
                    "not the bill)",
            "event_date": "date: the date the step states (NULL: the text gives none)",
            "eta_means": "text: for kind eta, ship, ready or arrive ('' not stated)",
            "supplier_ref": "text: the supplier's own order or confirmation number",
            "carrier": "text", "tracking": "text: tracking number", "bol": "text: bill of "
            "lading number", "invoice_number": "text: the supplier's invoice number",
            "amount": "text: the amount the message states (a decimal; currency beside it)",
            "currency": "text: the amount's currency ('' not stated)",
            "quote": "text: the exact words the step was read from",
            "cited_in": "text: message or attachment",
            "attachment": "text: the attachment's name when cited_in is attachment",
            "attachment_handle": "text: that attachment's handle",
            "confidence": "text: high (stated and named) or medium",
            "said_at": "timestamptz: when the message was sent",
            "mailbox": "text: the mailbox of the visible copy",
            "sender": "text: the message's sender", "subject": "text: the mail subject"}),
}


def _identity_about() -> dict[str, tuple[str, dict[str, str]]]:
    """The Ask's per-copy mail and meeting views and the capture coverage view: views over
    the communications views too (read with their settings)."""
    from operating.pg import capture_coverage, comms_identity, source_checked
    docs = comms_identity.ask_docs()
    return {"email_copies": docs["email_copies"], "meeting_copies": docs["meeting_copies"],
            "mail_coverage": capture_coverage.ASK_DOC,
            # when each source binding last confirmed its records (records.source)
            source_checked.VIEW: source_checked.ASK_DOC}


COMMS_DERIVED_ABOUT.update(_identity_about())
# the company picture (``operating.company_picture``, owner Option C 12-17): read with the
# communications settings, as each claim is shown only where its source's own view shows it
PICTURE_ABOUT = {
    "picture_claims": (
        "The company picture's evidence: one row per message reading, meeting item or record "
        "change the picture was built from, each in the topic a model placed it in. A row shows "
        "only when this reader may read its source (open the handle with plx.open to read it; "
        "the text is a model's one-line reading of it, or a record's fields that moved).", {
            "claim_id": "text: the claim's id (picture_links.claims, picture_topics)",
            "topic_id": "text: the topic it was placed in (picture_topics.topic_id); NULL: "
                        "the model left it out of every topic",
            "source": "text: email, teams, meeting or record",
            "said_at": "timestamptz: when its source said it", "said_date": "date",
            "text": "text: what it says (NULL: restricted, read only by id)",
            "people": "text[]: staff person ids it names (staff.person_id)",
            "records": "text[]: record ids it names (records.record_id)",
            "ended_by": "text: the later claim that ended it (NULL: none)",
            "ended_at": "timestamptz: when it was judged no longer to hold (NULL: it holds)",
            "handle": "text: its source's handle (open it with plx.open)",
            "handles": "text[]: every copy's handle",
            "restricted": "boolean: an hr, pii or legal source, linked by id only",
            "markings": "text[]: its source's markings"}),
    "picture_topics": (
        "The company picture: what a model judged belongs together across mail, Teams, "
        "meetings, tasks and records (a project, a task, a lease, a problem, a conversation: "
        "whatever it is). One row per topic of which this reader may read at least one claim. "
        "title and state are the model's words, shown only when this reader may read every "
        "claim they were written from (else NULL and named in withheld: read its claims in "
        "picture_claims).", {
            "topic_id": "text", "opened_at": "timestamptz",
            "last_evidence_at": "timestamptz: its newest claim",
            "faded_at": "timestamptz: when the model judged it over (NULL: live)",
            "state_at": "timestamptz: when its words were written",
            "title": "text: the model's title", "state": "text: the model's account of it",
            "claims_seen": "bigint: its claims this reader may read",
            "live_seen": "bigint: of those, the ones still holding",
            "people": "text[]: staff person ids its claims name (join staff ON person_id)",
            "records": "text[]: record ids its claims name",
            "withheld": "text[]: title and state when this reader may not read them"}),
    "picture_links": (
        "How company-picture topics relate to each other, to people and to records, as the "
        "model judged it. A row shows when this reader may read every claim it cites.", {
            "topic_id": "text", "target_kind": "text: topic, person or record",
            "target": "text: a topic_id, a staff person id or a record id",
            "relation": "text: the model's words for how they relate",
            "reason": "text: why", "claims": "text[]: the claims it cites",
            "made_at": "timestamptz",
            "withheld": "text[]: relation and reason (read by full readers only)"}),
}
COMMS_DERIVED_ABOUT.update(PICTURE_ABOUT)
# derived views no business table carries the name of: served when the guarded schema has them
_GUARDED_ONLY = tuple(_identity_about()) + (_orr.NAME, _orr.LINKS) + tuple(PICTURE_ABOUT)
COMMS_DERIVED = tuple(COMMS_DERIVED_ABOUT)
SNAPSHOT_ABOUT = {
    "ar_daily_snapshots": (
        "Daily open Sage AR balance snapshots. From customer_balances: one row "
        "per snapshot_date, currency, aging_bucket, document_type and access group (SUM over "
        "the rows you read for a day's total). Enables AR trend over time (net, gross, and "
        "overdue open balances). Business Central's aged receivables are not in this view.", {
            "snapshot_date": "date: the business day (America/New_York) the AR snapshot was taken",
            "currency": "text: currency code of the balances (e.g. CAD, USD)",
            "aging_bucket": "text: days_overdue bucket on snapshot_date: current, 1-30, 31-60, "
                            "61-90, over 90, or unknown",
            "document_type": "text: Sage AR document kind: invoice, credit note, receipt, "
                             "prepayment, unapplied cash, debit note, interest, other, or unknown",
            "document_count": "integer: number of open AR documents in this group on snapshot_date",
            "net_amount_due": "numeric: net remaining balance open on snapshot_date in currency "
                              "(credits, receipts and prepayments negative)",
            "gross_amount_due": "numeric: gross positive remaining balance open on snapshot_date "
                                "in currency (amount_due > 0)",
            "overdue_amount_due": "numeric: overdue positive remaining balance on snapshot_date "
                                  "in currency (amount_due > 0 and days_overdue > 0)"}),
    "po_value_snapshots": (
        "Change-tracked purchase order value snapshots going forward (from purchase_orders): one "
        "row per PO when first observed with a stated non-zero total and whenever its total, "
        "currency, status, record class or PO number changes on a later day. Sage clears a PO's amount when "
        "closed, so PO value history before the earliest snapshot_date in this view is NOT "
        "stated (never inferred as 0). One PO (po_object_id) has one row per day its value "
        "changed: always deduplicate to one row per po_object_id (e.g. SELECT DISTINCT ON "
        "(po_object_id) ... ORDER BY po_object_id, snapshot_date DESC for latest, or WHERE "
        "snapshot_date <= <date> for point-in-time) before joining purchase_orders on po_handle "
        "= purchase_orders.handle (po_handle is the order's current handle on every row) or "
        "summing; filter record_class = 'real' for business totals.", {
            "snapshot_date": "date: the business day (America/New_York) this PO value was recorded; "
                             "history before the earliest snapshot_date is not stated",
            "po_object_id": "text: the purchase order's record, the one key of its history "
                            "(a new version of the record is the same PO)",
            "po_handle": "text: the order's current purchase_orders row (join purchase_orders "
                         "on handle); kept current on every row",
            "po_version_handle": "text: the version of the order this snapshot read",
            "po_number": "text: canonical PO number at snapshot_date",
            "supplier": "text: supplier name at snapshot_date",
            "vendor_number": "text: vendor number on the PO at snapshot_date",
            "status": "text: PO status at snapshot_date (open, closed, draft, unknown)",
            "total": "numeric: stated PO total recorded on snapshot_date (never NULL, never 0)",
            "total_currency": "text: ISO currency of total (sums never mix currencies)",
            "total_basis": "text: how total was stated on a snapshot before 2026-12-10 (header, "
                           "lines); NULL since",
            "source_systems": "text: comma-separated source systems of the PO at snapshot_date",
            "record_class": "text: record class at snapshot_date (real, pilot, test)"}),
}
SNAPSHOT_TABLES = tuple(SNAPSHOT_ABOUT)
GENERIC_TABLES = ("records", "record_links")


_CATALOG: dict[str, Any] = {}


# the fields naming what kind of record a row is ("PaymentNotice", "received", "Open"):
# named in its catalog line so the Ask filters the type by them instead of searching text
CATALOG_KEYS = ("record_type", "family", "kind", "status", "state", "stage", "category",
                "document_type")


def catalog_keys(fields: Any) -> list[str]:
    """The ``CATALOG_KEYS`` a type's ``record_types.fields`` holds, in that order, at most 3
    (the catalog's own field list: no row of any record)."""
    if isinstance(fields, str):
        try:
            fields = json.loads(fields)
        except ValueError:
            return []
    names = {f.get("name") for f in fields or () if isinstance(f, dict)}
    return [k for k in CATALOG_KEYS if k in names][:3]


def date_bit(dates: Sequence[str], stamp: Any) -> str:
    """The prompt's words for a type's dates: the first two, each one that is only the
    source system's last-write day (``role`` stamp in ``record_types.dates``) said to be."""
    if not dates:
        return ""
    shown = list(dates[:2])
    marked = [f for f in shown if f in stamp]
    return f"date {'/'.join(shown)}" + (
        f" ({', '.join(marked)}: last-write stamp, not a business date)" if marked else "")


def model_tables(rtype: str, tables: Sequence[str] | None,
                 covered: frozenset[str] | None = None) -> list[str]:
    """The relations holding ``rtype`` that the model reads: ``tables`` less the raw ones
    (``sql_views.RAW``), and ``other_records`` where the raw ``records`` holds a type no
    curated view holds (``other_records.held_types``: from the registry, never a list)."""
    held = [t for t in tables or () if t not in sql_views.RAW]
    covered = _orr.held_types() if covered is None else covered
    if "records" in (tables or ()) and rtype not in covered and _orr.NAME not in held:
        held.append(_orr.NAME)
    return held


def catalog_lines(pg: Any = None) -> list[str]:
    """The record types a model-readable view holds as prompt lines, one per system: each
    type with its plain name, the fields that label and date it and the curated or
    communications view holding it (a type the raw ``records`` alone holds is no line: the
    model reads no raw relation, ``sql_views.RAW``); generated from the served
    catalog (``<biz>.record_types``, read by the store's role: no row of any record, no
    count). Kept per process until the catalog is built again; none when it cannot be read
    (the prompt then lists the views alone)."""
    try:
        if pg is None:
            from operating.pg import pool
            with pool.connect(connect_timeout=3, options="-c statement_timeout=2000") as c:
                return catalog_lines(c)
        if pg.execute("SELECT to_regclass(%s)", (f"{bv.SCHEMA}.record_types",)
                      ).fetchone()[0] is None:
            return []
        # the catalog's build and where each type is held (``generic_views.mark_tables``
        # moves ``tables`` without a new catalog build)
        (built,) = pg.execute(f"SELECT max(built_at) || md5(string_agg(type || ':' || "
                              "array_to_string(tables, ','), ';' ORDER BY type)) FROM "
                              f"{bv.SCHEMA}.record_types").fetchone()
        if _CATALOG.get("built") == built and built is not None:
            return list(_CATALOG["lines"])
        from operating.pg import generic_views
        rows = pg.execute(
            f"SELECT t.type, t.name, t.systems, t.label_fields, t.date_fields, t.tables, "
            f"t.fields, t.dates FROM "
            f"{bv.SCHEMA}.record_types t WHERE cardinality(t.tables) > 0 AND "
            f"{generic_views.listed_sql('t')} ORDER BY t.type").fetchall()
    except Exception:  # noqa: BLE001 - no catalog: the views alone
        return []
    by_system: dict[str, list[str]] = {}
    covered = _orr.held_types()
    for row in rows:
        tid, name, systems, labels, dates, tables = row[:6]
        fields = row[6] if len(row) > 6 else None
        # the date of record says what it is when it is only the system's last-write stamp
        stamp = {d.get("field") for d in (row[7] if len(row) > 7 and row[7] else [])
                 if d.get("role") == "stamp"}
        # the views holding it the model may read; a type held by none is no line
        held = model_tables(tid, tables, covered)
        if not held:
            continue
        bits = [f"label {'/'.join(labels[:2])}" if labels else "",
                date_bit(dates, stamp),
                "in " + "/".join(held),
                # the fields that say what kind of record a row is (field names only)
                "kinds by " + "/".join(keys) if (keys := catalog_keys(fields)) else ""]
        shown = f"{tid} ({name}" + "".join(f"; {b}" for b in bits if b) + ")"
        for system in (systems or ["unknown"]):
            by_system.setdefault(str(system), []).append(shown)
    lines = [f"- {system}: " + ", ".join(sorted(types))
             for system, types in sorted(by_system.items())]
    _CATALOG.update(built=built, lines=lines)
    return list(lines)


_SERVED: dict[str, Any] = {}
SERVED_RECHECK_SECONDS = 60.0


def served_views(names: Sequence[str] | None = None, pg: Any = None) -> frozenset[str] | None:
    """Which of the views ``names`` (default: every view of ``_dictionary``) the served
    schema holds now (a business table built, the mail and Teams tables once their build
    is served, ``records`` once the generic build is): what the Ask's prompt lists, so the
    model is never sent to a table it would be refused (11-18: emails/teams_messages and
    records listed while not built, every mail question spent its calls on
    'unknown view'). Read by the store's role (no row of any table), kept per process
    ``SERVED_RECHECK_SECONDS``; None when it cannot be read (the prompt lists them all)."""
    wanted = tuple(names if names is not None else _dictionary())
    held = _SERVED.get(wanted)
    if held is not None and time.monotonic() - held[0] < SERVED_RECHECK_SECONDS:
        return held[1]
    try:
        if pg is None:
            from operating.pg import pool
            with pool.connect(connect_timeout=3, options="-c statement_timeout=2000") as c:
                return served_views(wanted, c)
        # a business table, or a view over the guarded communications views that the
        # guarded schema holds (``email_copies``, ``mail_coverage``: no table of that name)
        rows = pg.execute("SELECT name FROM unnest(%s::text[]) name WHERE "
                          "to_regclass(%s || '.' || name) IS NOT NULL OR (name = ANY(%s) AND "
                          "to_regclass(%s || '.' || name) IS NOT NULL)",
                          (list(wanted), bv.SCHEMA, list(_GUARDED_ONLY),
                           sql_views.guarded_schema())).fetchall()
    except Exception:  # noqa: BLE001 - not known: every view listed, as before
        return None
    got = frozenset(r[0] for r in rows)
    _SERVED[wanted] = (time.monotonic(), got)
    return got


def view_names() -> tuple[str, ...]:
    """Every view the model is told it may query (the names of ``_dictionary``)."""
    return tuple(_dictionary())


# The view docs as the train-B docs change writes them (what each column holds, no
# system-of-record or pilot verdict), served to the model until train B carries that branch:
# its SYSTEMS_DOC edit moves every view's fingerprint, so only a Spark train may change the view
# code. (view, column) -> doc; column "" is the view's about. HOLD (guardrail 5): delete this
# mapping in the first landing after train B's swap; owner ASK, logged in DEFERRED-1122.
DOC_UNTIL_TRAIN: dict[tuple[str, str], str] = {
    ('assembly_orders', 'item_code'):
        'text: finished product item code (sparse: ~11% filled; raw-material and packaging '
        'components and damage live in records WHERE type = \'AssemblyOrderComponent\' via record_links)',
    ('assembly_orders', 'order_number'):
        "text: the assembly order code (code, else mo_code, else ao_code) when every copy "
        "states the same; where the Portal and FileMaker copies state different codes, "
        "every copy's code joined with ' / ' (no copy is chosen, no other code fills it): "
        "value_copies -> 'code' lists each, so count orders by handle and look a code up in "
        "value_copies too",
    ('assembly_orders', 'status'):
        "text: status as stated when every copy states the same (Realized, RELEASED, "
        "Cancelled, ...); where the copies state different ones, every copy's joined with "
        "' / ' ('Realized / Planned': no one status): value_copies -> 'status' lists each; "
        "a filter on status keeps those rows apart and says 'systems disagree: X vs Y', "
        "never counts them under one copy's status (never LIKE '%Realized%')",
    ('assembly_orders', 'product'):
        'text: finished product name (sparse: ~11% filled; check linked SalesOrder / AssemblyOrderComponent)',
    ('attachments', ''):
        'Mail attachments by mailbox copy, with email_copies.handle before #attachment= in handle. '
        'One row per visible attachment per copy. The parent copy matches on '
        "email_copies.handle = split_part(attachments.handle, '#attachment=', 1). "
        "mentions('attachments', ...) matches the filename alone or an indexed text chunk "
        'of that file version. Extracted text can omit content from the original file. '
        'The attachment handle opens the file with plx.open or plx.read_document.',
    ('attachments', 'records'):
        'list: business record handles linked to the file or inherited from its parent email. '
        'A link alone does not establish that the file mentions the record.',
    ('attachments', 'customers'):
        'list: customers.handle values linked to the file or inherited from its parent email.',
    ('attachments', 'suppliers'):
        'list: suppliers.handle values linked to the file or inherited from its parent email.',
    ('attachments', 'seen_at'):
        'timestamp: always NULL. The parent copy has email_copies.received_at and '
        'email_copies.received_date when known.',
    ('attachments', 'message_ref'):
        'text: Graph message ID for this mailbox copy. The separate email_copies.message_id '
        'is the Internet Message-ID shared across copies.',
    ('batches', ''):
        'Every production batch once (Portal and FileMaker copies joined): lot, bulk product, '
        'production lifecycle status (\'Committed\', \'Realized\', \'Allocated\', \'Released\', '
        'etc.), boolean on_hold flag (QC hold), dates, quantities, and 24 h QC readings. '
        '"Committed on-hold batches" means status = \'Committed\' AND on_hold = true.',
    ('batches', 'status'):
        "text: batch production lifecycle state as stated (e.g. 'Committed', 'Realized', "
        "'Allocated', 'Released', etc.); for committed on-hold batches filter "
        "status = 'Committed' AND on_hold = true",
    ('batches', 'on_hold'):
        "boolean: QC hold flag from quality_status (true when hold/quarantine, false when "
        "released, NULL otherwise); combine with status (status = 'Committed' AND on_hold = "
        "true) for committed on-hold batches",
    ('batches', 'source_systems'):
        'text: the systems holding a copy of this row, sorted and comma separated: bc (Bu'
        "siness Central), filemaker, portal (the Portal app), sage; e.g. 'bc,filemaker,po"
        "rtal' (one system's rows: source_systems LIKE '%bc%'); the row's other columns a"
        "re the joined thing's. 'bc,portal' is held in Business Central and the Portal",
    ('comms_findings', ''):
        'Decisions, requests, complaints and praise read out of mail and Teams messages '
        '(one row per item a message states; a message this reader cannot read shows none; '
        'open the handle with plx.open to quote the message). topic is classifier-assigned '
        'across 13 buckets so payment/statement threads may sit under delivery, order, '
        'documents or other: filter by suppliers && party_handles or text, not topic alone.',
    ('comms_findings', 'topic'):
        'text: delivery, pricing, quality, documents, order, payment, product, samples, '
        'packaging, schedule, stock, service or other (classifier-assigned: search by '
        'party/text too, never rely on topic = \'payment\' alone for chasing mail)',
    ('customer_balances', ''):
        'What customers owe now: open-AR-only view of unpaid Sage AR documents with remaining '
        'balance, aged by due date, in their own currency (no status column — every row is open; '
        'use receivable_documents for paid/open status or AR history; Business Central aged '
        'receivables are not in this view). Filter days_overdue > 90 (or aging_bucket = \'over 90\') '
        'for the over-90 aging bucket — distinct from total open AR balance across all buckets.',
    ('customer_balances', 'days_overdue'):
        'integer: as_of - due_date in days (Sage datedue; 0 or less: not yet due). Overdue '
        '= amount_due > 0 AND days_overdue > 0; filter days_overdue > 90 for the over-90 '
        'aging bucket (distinct from total open AR balance across all buckets). Credits, '
        'receipts, and prepayments (amount_due < 0) are never overdue; net only when asked',
    ('customer_balances', 'source_systems'):
        'text: the systems holding a copy of this row, sorted and comma separated: bc (Bu'
        "siness Central), filemaker, portal (the Portal app), sage; e.g. 'bc,filemaker,po"
        "rtal' (one system's rows: source_systems LIKE '%bc%'); the row's other columns a"
        "re the joined thing's. 'bc,portal' is held in Business Central and the Portal",
    ('customers', 'chain'):
        'text: parent chain or brand name (~50% filled: sibling store or legacy accounts '
        'frequently have chain IS NULL; filter (name ILIKE ... OR chain ILIKE ...), not '
        'chain alone)',
    ('customers', 'chain_code'):
        'text: billing/parent chain customer code (~11% filled: absent on many sibling accounts)',
    ('customers', 'currency'):
        "text: the customer's billing currency when every copy of the account states the "
        "same; EMPTY where its copies state different currencies (no copy is chosen): "
        "value_copies -> 'currency' lists each copy's (system, value), so a filter or "
        "group on currency also reads value_copies and says 'systems disagree: X vs Y'",
    ('customers', 'party_handles'):
        'list: every handle of the same business entity; join comms by e.customers && '
        'party_handles and orders/balances by customer_handle = ANY(party_handles) so sibling '
        'or store accounts are not missed',
    ('emails', 'is_bulk'):
        'boolean: automated/newsletter/bulk sender flag; filter NOT is_bulk when counting or '
        'reviewing human correspondence',
    ('freight_bills', 'amount'):
        'money: billed freight amount (sparse: ~5% filled; check carrier invoices in '
        'supplier_invoices too)',
    ('lots', 'qc_status'):
        'text: QC disposition as FileMaker states it (Released, Quarantine, Rejected, Expired, '
        'Finished): a source word, not the lot\'s state; read status for that. on_hold is NULL '
        '(not recorded) for Finished, Expired and Rejected, so filter on_hold = true for holds '
        'and say how many are NULL',
    ('lots', 'status'):
        'text: the lot\'s one state from QC and what is left: rejected, on_hold, consumed '
        '(nothing remains, or QC says finished), expired (QC says expired), released; NULL = '
        'QC states nothing or a word not known (status_reason says which). The stored value '
        'does not judge the expiry date (it ages between rebuilds): for "available" or '
        '"expired" lots read the state as ' + record_lists.LOT_STATE_SQL + ', never status '
        'alone or qc_status',
    ('lots', 'remaining_quantity'):
        'numeric: quantity remaining (net of the FileMaker raw-material ledger for the lot\'s '
        'lab ID); NULL = no source states it (packaging and bulk lots), NOT zero',
    ('meeting_transcripts', ''):
        'Teams meeting transcripts this reader may read (recorded meetings only: absence of '
        'rows never means no meeting or promise occurred). What each meeting settled is in '
        'meeting_notes; search the spoken words with plx.search and open the handle.',
    ('customers', 'source_systems'):
        'text: the systems holding a copy of this row, sorted and comma separated: bc (Bu'
        "siness Central), filemaker, portal (the Portal app), sage; e.g. 'bc,filemaker,po"
        "rtal' (one system's rows: source_systems LIKE '%bc%'); the row's other columns a"
        "re the joined thing's. 'bc,portal' is held in Business Central and the Portal",
    ('products', 'category'):
        "text: item category: the item's category, read from Sage's item master first (it"
        's codes are product lines such as PLABEL, LIQUID, VCARE; no Sage category table '
        "is captured, so the code stands), else from BC's item category (PACK, FG, DIST, "
        'RAW: a different, coarser list)',
    ('products', 'source_systems'):
        'text: the systems holding a copy of this row, sorted and comma separated: bc (Bu'
        "siness Central), filemaker, portal (the Portal app), sage; e.g. 'bc,filemaker,po"
        "rtal' (one system's rows: source_systems LIKE '%bc%'); the row's other columns a"
        "re the joined thing's. 'bc,portal' is held in Business Central and the Portal",
    ('purchase_order_lines', 'expected_date'):
        'date: expected receipt date (sparse: ~8% filled)',
    ('purchase_order_lines', 'item_code'):
        'text: item code (sparse: ~8% filled; match description ILIKE too)',
    ('purchase_order_lines', 'line_total'):
        'money: extended line amount (~50% filled; unpriced BC lines carry NULL; a migrated '
        "line no origin line checks is served as the source states it with amount_basis "
        "'migrated_unverified' beside it: the figure may be an extended amount, so keep such "
        'lines apart from a sum or report them separately)',
    ('purchase_order_lines', 'source_systems'):
        'text: the systems holding a copy of this row, sorted and comma separated: bc (Bu'
        "siness Central), filemaker, portal (the Portal app), sage; e.g. 'bc,filemaker,po"
        "rtal' (one system's rows: source_systems LIKE '%bc%'); the row's other columns a"
        "re the joined thing's. 'bc,portal' is held in Business Central and the Portal",
    ('purchase_order_lines', 'unit_price'):
        'money: unit price (~50% filled; NULL on unpriced BC lines; on '
        "amount_basis 'migrated_unverified' lines it is the source's own figure, not "
        'verified) — always check uom when comparing per-kg vs per-drum prices)',
    ('purchase_order_lines', 'portal_po_number'):
        'text: Portal synthetic migrated PO number (e.g. PO100083) when canonical po_number '
        'uses the FileMaker fm_po_number (e.g. PO5148); NULL otherwise',
    ('purchase_order_lines', 'uom'):
        'text: unit of measure (~50% filled)',
    ('purchase_orders', 'po_number'):
        'text: canonical PO number of the order of record (for FileMaker-migrated Portal POs '
        'with fm_po_number, uses fm_po_number like PO5148 so Portal synthetic PO100xxx never '
        'collides with BC PO100xxx; otherwise Portal, else Sage/FileMaker; BC for a BC pilot '
        'order). Pair with supplier; check portal_po_number for legacy Portal re-numbered PO100xxx',
    ('purchase_orders', 'portal_po_number'):
        'text: the Portal\'s own PO number as the Portal states it (a FileMaker order\'s Portal copy '
        'carries a synthetic PO100xxx, e.g. PO100083 for FileMaker PO5148); NULL when the order '
        'has no Portal copy',
    ('purchase_orders', 'supplier_po_number'):
        'text: legacy/FileMaker (or Sage) PO number printed on the PO the supplier received '
        'and quotes in mail/invoices. When po_number and supplier_po_number differ, show '
        'both (canonical po_number followed by supplier_po_number in parentheses)',
    ('purchase_orders', 'days_late'):
        'integer: as_of - requested_date as of the view refresh date (may lag today); use '
        '{{days(requested_date, today)}} for live days late as of today',
    ('purchase_orders', 'verdict'):
        "text: a rule's reading of the stated dates: late (past a date a record or the "
        "supplier stated), at_risk, neither or unknown (verdict_reason; no stated date: "
        "no_requested_date, never a date worked out from a lead time). Whether an order is really late is your judgment from the "
        "facts (dates and date_basis, receipts, supplier mail), shown with your reasoning",
    ('purchase_orders', 'status'):
        "text: open, closed, draft, or unknown. Open POs are status = 'open' ONLY — never "
        "lump status = 'unknown' or 'draft' into open counts",
    # live 12-03 (0ee929a862): "held in BC and issued by no other system" was said as "exist
    # only in the Business Central pilot" of 106001, which the Portal holds too
    ('purchase_orders', 'pilot'):
        'boolean: true: a Business Central pilot order: BC issued it and no other system did '
        '(another copy, if any, a never-sent draft). Where it is held is its source_systems, '
        'never this flag. Whether one is a test is what its records say, never this flag. '
        'Include both pilot = true and pilot = false rows by default in counts, lists, and '
        'totals (never filter WHERE pilot IS NOT TRUE unless asked); transparently note and '
        'break out pilot = true rows alongside totals using source_systems',
    ('purchase_orders', 'promised_date'):
        'date: vendor promised delivery date (~0% filled across POs; sparse)',
    ('purchase_orders', 'purchaser'):
        'text: purchaser code (~43% filled overall, <1% on open POs: lead with the NULL '
        'count before citing mail/comms mentions as a proxy; never claim one person is the '
        'only purchaser across all POs without checking closed rows)',
    ('purchase_orders', 'requested_date'):
        'date: a date someone STATED (a record\'s requested-by or line date, or the '
        'supplier\'s promise; date_basis is its origin), never worked out; most open POs have '
        'none: lead with the undated count before late totals (an estimate from a lead time, '
        'if a question needs one, is yours to work out and say as one)',
    ('purchase_orders', 'source_systems'):
        'text: the systems holding a copy of this row, sorted and comma separated: bc (Bu'
        "siness Central), filemaker, portal (the Portal app), sage; e.g. 'bc,filemaker,po"
        "rtal' (one system's rows: source_systems LIKE '%bc%'); the row's other columns a"
        "re the joined thing's. 'bc,portal' is held in Business Central and the Portal "
        '(even when copy numbers differ, e.g. BC 106001 / Portal PO2-FM106)',
    ('receivable_documents', ''):
        'Every Sage AR document ever booked, paid or open: invoice, credit note, receipt '
        'and the rest, with its date, due date and the date Sage shows it paid (paid_date'
        '). For the invoices owed on a past day D: sum original_amount of the invoices wi'
        "th document_date <= D and (status = 'open' or paid_date > D), per currency. Appr"
        'oximate: Sage dates only the final payment (paid_date), so a part payment before'
        ' D is not netted, and receipts and prepayments (live 11-22: 25,407 and 1,526 of '
        'them) and 416 invoices Sage marks paid carry no paid date, so restrict history t'
        "o document_type = 'invoice' and say so. What is owed today is customer_balances."
        " Business Central's aged receivables are not in this view.",
    ('receivable_documents', 'source_systems'):
        'text: the systems holding a copy of this row, sorted and comma separated: bc (Bu'
        "siness Central), filemaker, portal (the Portal app), sage; e.g. 'bc,filemaker,po"
        "rtal' (one system's rows: source_systems LIKE '%bc%'); the row's other columns a"
        "re the joined thing's. 'bc,portal' is held in Business Central and the Portal",
    ('sales_invoice_lines', ''):
        'Every line of every customer invoice (sales_invoices: Sage first; Business Centr'
        'al lines carry pilot = true): product, quantity and its unit, revenue (before ta'
        'x, after the invoice discount), cost and margin per line, each in its own curren'
        'cy. Sage states unit cost in the home currency (CAD): a line sold in another cur'
        "rency has its cost converted at its own invoice's exchange rate for the margin ("
        'margin_basis = cost_converted_at_invoice_rate; cost stays as stated, in CAD).',
    ('sales_invoice_lines', 'category'):
        "text: the product's category: the item's category, read from Sage's item master "
        'first (its codes are product lines such as PLABEL, LIQUID, VCARE; no Sage catego'
        "ry table is captured, so the code stands), else from BC's item category (PACK, F"
        'G, DIST, RAW: a different, coarser list)',
    ('sales_invoice_lines', 'line_type'):
        'text: item or misc (~40k rows are misc such as freight/fees with no item_code: '
        'never use item-only line filters to determine a customer\'s last invoice date)',
    ('sales_invoice_lines', 'pilot'):
        'boolean: true: an invoice line Business Central issued and no other system did '
        '(Business Central is in a pilot)',
    ('sales_invoice_lines', 'source_systems'):
        'text: the systems holding a copy of this row, sorted and comma separated: bc (Bu'
        "siness Central), filemaker, portal (the Portal app), sage; e.g. 'bc,filemaker,po"
        "rtal' (one system's rows: source_systems LIKE '%bc%'); the row's other columns a"
        "re the joined thing's. 'bc,portal' is held in Business Central and the Portal",
    ('sales_invoices', ''):
        'Every customer invoice once. Sage first; Business Central invoices carry pilot ='
        " true. A Sage credit note is a negative row here (document_kind = credit_note): "
        'a sum of subtotal nets credits; count invoices and customers invoiced only with '
        "document_kind = 'invoice'. Each amount in the invoice's own currency; total incl"
        'udes tax, subtotal is before tax. Note: due_date, remaining, status and tax are ~99.9% NULL here; '
        'open AR balances and due dates live in customer_balances and receivable_documents.',
    ('sales_invoices', 'document_kind'):
        "text: invoice or credit_note (a Sage credit note is a negative invoice). Count of "
        "invoices or of customers invoiced: document_kind = 'invoice' only; sums of "
        'subtotal or total over both net the credits',
    ('sales_invoice_lines', 'document_kind'):
        "text: invoice or credit_note (a credit note is one negative line, line_type = "
        "credit_note, with no cost and no margin). Sums of revenue over both net the "
        "credits; count invoices with document_kind = 'invoice' only",
    ('sales_invoices', 'due_date'):
        'date: due date (~99.9% NULL on sales_invoices; read due_date from '
        'customer_balances or receivable_documents)',
    ('sales_invoices', 'status'):
        'text: invoice status (~99.9% NULL on sales_invoices; check customer_balances or '
        'receivable_documents for paid/open status)',
    ('sales_invoices', 'pilot'):
        'boolean: true: an invoice Business Central issued and no other system did '
        '(Business Central is in a pilot)',
    ('sales_invoices', 'order_handle'):
        'text: canonical sales_orders.handle this invoice bills (join sales_orders ON '
        'sales_orders.handle = sales_invoices.order_handle), via SalesInvoice.bills / '
        'SalesInvoice.posted_for_order',
    ('sales_invoices', 'shipment_handle'):
        'text: canonical shipments.handle this invoice bills (join shipments ON '
        'shipments.handle = sales_invoices.shipment_handle), via SalesInvoice.for_shipment, '
        'SalesInvoiceLine.of_shipment, or the billed order\'s unambiguous Shipment.ships link',
    ('sales_invoices', 'source_systems'):
        'text: the systems holding a copy of this row, sorted and comma separated: bc (Bu'
        "siness Central), filemaker, portal (the Portal app), sage; e.g. 'bc,filemaker,po"
        "rtal' (one system's rows: source_systems LIKE '%bc%'); the row's other columns a"
        "re the joined thing's. 'bc,portal' is held in Business Central and the Portal",
    ('sales_order_lines', 'item_code'):
        'text: canonical item code from the linked Product (matches products.item_code and '
        'stock.item_code), falling back to raw line item code when unlinked; raw source ERP '
        'code is preserved in source_item_code',
    ('sales_order_lines', 'source_item_code'):
        'text: raw item code as stated on the source order line (e.g. Sage sage_item_code), '
        'preserved alongside canonical item_code',
    ('sales_order_lines', 'source_systems'):
        'text: the systems holding a copy of this row, sorted and comma separated: bc (Bu'
        "siness Central), filemaker, portal (the Portal app), sage; e.g. 'bc,filemaker,po"
        "rtal' (one system's rows: source_systems LIKE '%bc%'); the row's other columns a"
        "re the joined thing's. 'bc,portal' is held in Business Central and the Portal",
    ('sales_orders', ''):
        'Every customer order once (Portal, FileMaker, Sage and BC copies joined by settled '
        'identity links), its status and value. status = \'open\' is the total open order '
        'count across systems; open_state says what is owed (outstanding, '
        'nothing_outstanding, copy_of_record): report plain status = \'open\' total first, '
        'then break down by open_state and system. No column says whether an order is '
        'stale or really late: judge that from last_activity, days_since_activity, '
        'required_date, days_late, invoices and shipments, and show the facts.',
    ('sales_orders', 'status'):
        "text: open, closed, draft or unknown (never guessed open). status = 'open' is the "
        "total open order count across systems; report that plain total first, then break "
        "down by open_state and system",
    ('sales_orders', 'open_state'):
        "text: what an open order's records say is owed, a fact: outstanding (something "
        "still owed), nothing_outstanding (header open, every line shipped), or "
        "copy_of_record (non-Sage duplicate of a Sage order of record). Empty when not "
        "open. Never a judgment of whether anyone is working it (tables built before 12-08 "
        "may still say live or stale: read both as outstanding). Report plain status = "
        "'open' total first, then break down by open_state / system",
    ('sales_orders', 'undated'):
        "boolean: for an open order, true when it has no usable required date "
        "(required_date_note says why): no days_late can be worked out; say how many open "
        "owed orders are undated beside any late count. Empty when not open",
    ('sales_orders', 'of_record'):
        'boolean: true: a Sage order header carries the order; false: held only in FileMa'
        'ker order entry, the Portal or BC',
    ('sales_orders', 'source_systems'):
        'text: the systems holding a copy of this row, sorted and comma separated: bc (Bu'
        "siness Central), filemaker, portal (the Portal app), sage; e.g. 'bc,filemaker,po"
        "rtal' (one system's rows: source_systems LIKE '%bc%'); the row's other columns a"
        "re the joined thing's. 'bc,portal' is held in Business Central and the Portal",
    ('sales_orders', 'status_basis'):
        "text: sage: Sage's own order-complete code (1/2 open, 3/4/5 complete) for a Sage"
        ' order; rule: the cross-system sales-order rule (Portal, FileMaker and BC copies'
        ')',
    ('staff', 'source_systems'):
        'text: the systems holding a copy of this row, sorted and comma separated: bc (Bu'
        "siness Central), filemaker, portal (the Portal app), sage; e.g. 'bc,filemaker,po"
        "rtal' (one system's rows: source_systems LIKE '%bc%'); the row's other columns a"
        "re the joined thing's. 'bc,portal' is held in Business Central and the Portal",
    ('stock', ''):
        'Stock on hand, one row per item, as its system of record states it: Sage (summed '
        'over locations), else FileMaker latest month-start count, else Portal warehouse '
        'lots, in that source\'s unit. on_hand is NULL (status not_stated), never 0, when no '
        'source states it; negative is kept as stated (status negative); lots in different '
        'units are not added (status mixed_units). BC\'s pilot figure is not read. Never sum '
        'on_hand across on_hand_unit. Use LEFT JOIN stock from products and say how many '
        'items are not_stated beside any total.',
    ('stock', 'product_handle'):
        'text: canonical product handle (equals handle and products.handle; join '
        'sales_order_lines.product_handle or products.handle)',
    ('stock', 'stock_source'):
        'text: system stating on_hand: sage, filemaker or portal (NULL when not stated)',
    ('stock', 'on_hand'):
        'numeric: quantity on hand in on_hand_unit; NULL = not stated (NOT zero); may be '
        'negative as the source states it',
    ('stock', 'as_of'):
        'date: the source\'s own day for the figure (Sage last change of the record, FileMaker '
        'count month, Portal last lot change), NOT the day the view was built',
    ('stock', 'source_systems'):
        'text: the systems holding a copy of this row, sorted and comma separated: bc (Bu'
        "siness Central), filemaker, portal (the Portal app), sage; e.g. 'bc,filemaker,po"
        "rtal' (one system's rows: source_systems LIKE '%bc%'); the row's other columns a"
        "re the joined thing's. 'bc,portal' is held in Business Central and the Portal",
    ('supplier_balances', ''):
        'What PLX owes suppliers now: every open (unpaid) Sage AP document with its remain'
        'ing balance, aged by due date, in its own currency (prepayments and credit notes'
        " negative). The rows are Sage's (source_systems sage); Business Central's purcha"
        'se invoices are in supplier_invoices (source_systems bc). Includes non-trade '
        'payees (tax_payroll, finance, expense, capital, other, unknown via payee_class): '
        'never silently drop non-trade payees and never present an unsplit total as trade — '
        'show the full AP breakdown by payee_class and label top rows with their payee_class.',
    ('supplier_balances', 'days_overdue'):
        'integer: as_of - due_date as of the view refresh date (may lag today); for live '
        'overdue as of today filter due_date < CURRENT_DATE and use {{days(due_date, today)}}',
    ('supplier_balances', 'document_type'):
        "text: the document's kind by Sage's own type (txttrxtype): invoice, debit note, "
        'credit note, interest, unapplied cash, prepayment, payment; other: a type Sage n'
        'ames that is none of these. A count or total of invoices (bills) is document_typ'
        "e = 'invoice'; payments, prepayments, unapplied cash and credit notes are not in"
        'voices; a Business Central purchase invoice is an invoice',
    ('supplier_balances', 'source_systems'):
        'text: the systems holding a copy of this row, sorted and comma separated: bc (Bu'
        "siness Central), filemaker, portal (the Portal app), sage; e.g. 'bc,filemaker,po"
        "rtal' (one system's rows: source_systems LIKE '%bc%'); the row's other columns a"
        "re the joined thing's. 'bc,portal' is held in Business Central and the Portal",
    ('supplier_invoices', ''):
        'Every supplier AP document once: Sage AP ledgers hold both invoice and payment rows '
        '(plus debit/credit notes, interest, prepayments; document_type tells them apart, '
        'paid flags settled rows) and Business Central purchase invoices (source_systems bc, '
        'pilot = true). Includes non-trade payees (tax_payroll, finance, expense, capital, '
        'other, unknown via payee_class): never silently drop non-trade payees and never '
        'present an unsplit total as trade — show the full AP breakdown by payee_class and '
        'label top rows with their payee_class. Third-party or customer-supplied vendor bills often have blank/NULL '
        'po_number: audit ALL paid invoices in the period, not only rows with a PO number or '
        'the largest rows. When po_number or description is blank and the question asks what '
        'invoices or shipments were for (or for BOLs/PODs), also search attachments by '
        'filename or document number and inspect matching PDFs with plx.read_document instead '
        'of stopping at email body text. Amounts in document currency.',
    ('supplier_invoices', 'paid'):
        'boolean: true when fully paid (Sage swpaid = 1, BC amount_due = 0); filter '
        "document_type = 'invoice' AND paid = true to audit all paid vendor bills in a "
        "period (separate from document_type = 'payment' remittance rows)",
    ('supplier_invoices', 'po_number'):
        'text: the PO this bill references when stated (often blank/NULL on third-party, '
        'freight, service, or customer-supplied vendor bills — never filter po_number IS NOT '
        'NULL when auditing all paid invoices in a period)',
    ('supplier_invoices', 'document_type'):
        "text: the document's kind by Sage's own type (txttrxtype): invoice, debit note, "
        'credit note, interest, unapplied cash, prepayment, payment; other: a type Sage n'
        'ames that is none of these. A count or total of invoices (bills) is document_typ'
        "e = 'invoice'; payments, prepayments, unapplied cash and credit notes are not in"
        'voices; a Business Central purchase invoice is an invoice',
    ('supplier_invoices', 'payee_class'):
        "text: who the payable is owed to, by the GL account Sage posts the vendor's invo"
        "ices to (the vendor's default account's group category): trade (inventory and co"
        'st of sales: raw materials, packaging, freight in, product testing), expense (se'
        'rvices, freight out, rent, IT, consulting), capital (fixed assets), tax_payroll '
        '(source deductions, sales tax, workplace insurance, income tax), finance (cards,'
        ' lenders), other, or unknown (no default account in Sage, e.g. card issuers). Tr'
        "ade payables = payee_class 'trade'; a Business Central invoice: unknown",
    ('supplier_invoices', 'pilot'):
        'boolean: true: a Business Central record (included by default; do not filter '
        'WHERE pilot IS NOT TRUE unless asked—break out pilot = true rows beside totals)',
    ('supplier_invoices', 'source_systems'):
        'text: the systems holding a copy of this row, sorted and comma separated: bc (Bu'
        "siness Central), filemaker, portal (the Portal app), sage; e.g. 'bc,filemaker,po"
        "rtal' (one system's rows: source_systems LIKE '%bc%'); the row's other columns a"
        "re the joined thing's. 'bc,portal' is held in Business Central and the Portal",
    ('shipments', 'delivery_date'):
        'date: delivery date (0% filled; carrier tracking/costs are empty on shipments — '
        'check freight_bills or carrier invoices in supplier_invoices)',
    ('shipments', 'freight_cost'):
        'money: freight cost on shipments (0% filled; check freight_bills or carrier '
        'invoices in supplier_invoices)',
    ('suppliers', ''):
        'Every supplier once. Portal, FileMaker, Sage and BC vendor copies joined (each keeps '
        'its own codes; check source_systems before naming Sage vs BC). Note: suppliers has '
        'no payment-terms column; terms must be read from captured supplier agreements/emails.',
    ('suppliers', 'lead_time_days'):
        'integer: quoted lead time in days (sparse: ~3.3% filled)',
    ('suppliers', 'party_handles'):
        'list: every handle of the same vendor business across Sage/BC/Portal/FileMaker; '
        'supplier_balances/orders may hold one copy handle while emails.suppliers holds '
        'another — join mail via e.suppliers && party_handles',
    ('suppliers', 'source_systems'):
        'text: the systems holding a copy of this row, sorted and comma separated: bc (Bu'
        "siness Central), filemaker, portal (the Portal app), sage; e.g. 'bc,filemaker,po"
        "rtal' (one system's rows: source_systems LIKE '%bc%'); the row's other columns a"
        "re the joined thing's. 'bc,portal' is held in Business Central and the Portal",
    ('teams_messages', 'subject'):
        'text: always NULL (0% filled) on teams_messages — filter on `said` or `chat_topic` '
        '(~19% filled) or search with plx.search(sources=[\'teams\'])',
}


_SOURCE_SYSTEMS_NOTE = (
    " (comma-separated text, NOT text[] — filter with source_systems LIKE '%bc%', "
    "never ANY(source_systems), unnest(source_systems), or @>)"
)


def _dictionary() -> dict[str, Any]:
    out = {}
    for name, entry in bv.dictionary().items():
        cols = {c: DOC_UNTIL_TRAIN.get((name, c), doc) for c, doc in entry["columns"].items()}
        if bv.SYSTEMS_COL in cols and "NOT text[]" not in cols[bv.SYSTEMS_COL]:
            cols[bv.SYSTEMS_COL] = cols[bv.SYSTEMS_COL] + _SOURCE_SYSTEMS_NOTE
        entry = {**entry, "about": DOC_UNTIL_TRAIN.get((name, ""), entry["about"])}
        for cname, kind, cdoc in sql_views.SHOWN_COMMON:
            cols[cname] = f"{kind}: {cdoc}"
        doc_entry: dict[str, Any] = {"about": entry["about"], "columns": cols}
        for key in ("stands_for", "stood_for_by"):
            if key in entry:
                doc_entry[key] = entry[key]
        out[name] = doc_entry
    # the Ask's mail and meetings are one row per message and per meeting
    # (``comms_identity``): their own documentation replaces the tables' (per copy)
    from operating.pg import comms_identity
    for name, (about, cols) in comms_identity.ask_docs().items():
        if name not in out:
            continue
        cols = {c: DOC_UNTIL_TRAIN.get((name, c), doc) for c, doc in cols.items()}
        for cname, kind, cdoc in sql_views.SHOWN_COMMON:
            cols.setdefault(cname, f"{kind}: {cdoc}")
        out[name] = {"about": about, "columns": cols}
    from operating.pg import coa_identity
    if coa_identity.VIEW in out:
        coa_cols = dict(out[coa_identity.VIEW]["columns"])
        coa_cols.update(coa_identity.EXTRA_DOCS)
        out[coa_identity.VIEW] = {**out[coa_identity.VIEW], "about": coa_identity.DEDUP_ABOUT,
                                  "columns": coa_cols}
    # the raw relations (``sql_views.RAW``) are no view the model reads; the contracted
    # views over them (``other_records``, ``other_record_links``) are
    offered = {n: e for n, e in GENERIC_ABOUT.items() if n not in sql_views.RAW}
    for name, (about, cols) in {**offered, **COMMS_DERIVED_ABOUT, **SNAPSHOT_ABOUT}.items():
        cols = dict(cols)
        for cname, kind, cdoc in sql_views.SHOWN_COMMON:
            cols[cname] = f"{kind}: {cdoc}"
        out[name] = {"about": about, "columns": cols}
    return out
