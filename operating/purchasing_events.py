"""A purchase order's lifecycle steps read from its mail: sent, the supplier's acknowledgement,
the ETA it gives, shipped (carrier, tracking, BOL), delivered (proof of delivery) and the
supplier's invoice, each with the date it states, the exact words it was read from and the
message or attachment that holds them (Ross, 12-02: these steps are in the mail and never
reach the records; 0 of 590 Portal POs carry an expected date).

ONE READING PER MESSAGE (``assist.po_events``, migration 0096): a message is read once its
mail links to a purchase order, by the model, on its own text and the text of its
attachments, beside the purchase orders it may concern. Nothing here decides what a message
is from its shape: no supplier, word or file-name list; the model reads it and every event
it returns is kept only when

* its ``kind`` is one of ``KINDS`` and its PO one of the candidates the message was read
  with (identity is never the model's guess beyond that list);
* its ``quote`` stands word for word in the text it names (the message or attachment
  ``A<n>``), so every step opens on the exact words;
* its date, if any, is a real calendar date and its amount a Decimal.

A dropped event is counted on its row (``dropped``: why), never silently lost.

WHICH MESSAGES (``candidates``): a mail copy the existing linker joined to a PO record
(``biz.emails.records``), a mail whose attachment it joined (``biz.attachments.records``), or
a mail whose reading (``assist.readings.records``: the record numbers the model read in the
text) names a PO's number, matched on its digits to the Portal / FileMaker / BC / Sage
numbers of ``biz.purchase_orders`` (``po_number``, ``supplier_po_number``). A business row
already joins one order's twins across systems, so a candidate is one row; two rows sharing
a number (BC PO100411 at CRS and the Portal's PO100411 at Croda) are both given, each with
its supplier and date, and the model names which one (or none) the message is about.

WHAT REACHES THE MODEL: the readings' door (``assist_readings._rule``: every copy passes the
reader-independent half of the comms door under the people exclusion this process holds:
none, no run), unmarked text only, pay and HR text never (``assist_readings.screened``), the
prompt masked (``card_text.mask_served``); participants by side, never by address. A text
over the model's window is read in pages, every page (``PAGE_CHARS``), and said.

TYPED STATUS per message: ``ok`` (events may be empty: the message states none),
``screened`` (with why), ``failed`` (no answer, or an answer that is not the JSON asked
for; read again up to ``ATTEMPTS`` times). Every run's counts go to ``assist.po_event_runs``.

WHO SEES AN EVENT: ``<guarded>.po_events`` (``view_ddl``) shows an event only with a copy of
its message the reader's own guarded ``emails`` view shows now, as ``comms_findings`` does;
the purchasing loop reads it there and joins it to the POs the reader sees.

Run (the box, after each readings run: ``plx-assist-readings.service``)::

    python3 -m operating.purchasing_events run [--seconds 300]

Backfill without writing the database (a standby or the box read-only), then load::

    python3 -m operating.purchasing_events export --since 2026-08-25 --out DIR
    python3 -m operating.purchasing_events load DIR/po_events.jsonl

Evidence: isolated-fixture (``operating/tests/test_purchasing_events.py``)."""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
from decimal import Decimal, InvalidOperation
import json
import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

log = logging.getLogger(__name__)

SCHEMA = "assist"
TABLE = "po_events"
RUNS = "po_event_runs"
VIEW = "po_events"
READ_VER = 3              # 2: the supplier must match; recalled steps left out (12-02 precision check)
#                           3: a proforma invoice (PI) is its own step, never the bill (12-02: 4
#                              of 8 "invoice not in AP" checks were PIs AP had prepaid)
# a stored reading of an older version still current at this one: the SQL condition on its
# row ``r`` (version 2 readings hold no proforma step to tell apart unless they read an invoice)
STILL_CURRENT = {2: "NOT (r.events @> '[{\"kind\": \"invoiced\"}]'::jsonb)"}
# the steps a message can state; receipt and the AP invoice record come from the systems
KINDS = ("sent", "acknowledged", "eta", "shipped", "delivered", "invoiced", "proforma")
ETA_MEANS = ("ship", "ready", "arrive")
CERTAINTY = ("stated", "inferred")
PAGE_CHARS = 150_000         # of a message's text per call (the model's window, with room)
ATTEMPTS = 3
RETRY_HOURS = 24
PARALLEL = 6                 # model calls at once
SECONDS = 240.0              # one model call
RUN_SECONDS = 300
LOAD_ROWS = 1000
MIN_PO_QUOTE = 6
MAX_FIELD = 120
RUN_LOCK = 41071
MODEL_ENV = "PLX_PO_EVENTS_MODEL"
FEATURE = "po_events"
MIN_DIGITS = 4               # a number shorter than this names too many things to be a PO's

Read = Callable[[str], Optional[str]]


# --------------------------------------------------------------------------- the PO an event names
# An event names its PO by the business row's handle when the message was read
# (``<scheme>://<record>@<version>``). The version moves whenever the source is read again (a
# Portal handle carries its read generation: one Portal load moved every Portal PO's handle
# on 12-05, and 626 of 626 stored Portal PO handles then matched no record), so an event is
# matched to a PO by its record, the handle without its version: the one rule for every
# reader of these events, in Python (``record_key``) and in SQL (``record_key_sql``).
from operating.record_handles import record_key, record_key_sql  # noqa: E402  (the one rule)


def asked_join(rows: str) -> str:
    """``FROM`` text: ``rows`` (aliased ``ev``, its ``po_handle`` the handle an event was read
    against) joined by record (``record_key``) to the POs ``%(po)s`` (their current handles,
    aliased ``want.h``): select ``want.h AS po_handle``, as the callers group events by the
    handle they asked with."""
    return (f"{rows} ev JOIN (SELECT DISTINCT h FROM unnest(%(po)s::text[]) h) want ON "
            f"{record_key_sql('ev.po_handle')} = {record_key_sql('want.h')}")


COLUMNS = ("source", "message_key", "handles", "said_at", "mailboxes", "candidates",
           "events", "dropped", "text_basis", "read_ver", "model", "status", "reason",
           "attempts", "read_at")


# --------------------------------------------------------------------------- the tables
def ddl(s: str = SCHEMA) -> list[str]:
    """Migration 0096's tables (a test holds them equal to the file)."""
    from operating.assist_readings import READING_STATUSES   # one vocabulary of reading states
    kinds = ", ".join(f"'{k}'" for k in READING_STATUSES)
    return [
        f"CREATE SCHEMA IF NOT EXISTS {s}",
        f"CREATE TABLE IF NOT EXISTS {s}.{TABLE} (source text NOT NULL CHECK (source = "
        "'emails'), message_key text NOT NULL, handles text[] NOT NULL CHECK "
        "(cardinality(handles) > 0), said_at timestamptz NOT NULL, mailboxes text[] NOT NULL "
        "DEFAULT '{}', candidates text[] NOT NULL DEFAULT '{}', events jsonb NOT NULL DEFAULT "
        "'[]', dropped jsonb NOT NULL DEFAULT '[]', text_basis text NOT NULL DEFAULT '', "
        "read_ver smallint NOT NULL, model text NOT NULL DEFAULT '', status text NOT NULL "
        f"CHECK (status IN ({kinds})), reason text NOT NULL DEFAULT '', attempts smallint NOT "
        "NULL DEFAULT 1, read_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (source, "
        "message_key))",
        f"CREATE INDEX IF NOT EXISTS po_events_candidates ON {s}.{TABLE} USING gin (candidates)",
        f"CREATE INDEX IF NOT EXISTS po_events_handles ON {s}.{TABLE} USING gin (handles)",
        f"CREATE TABLE IF NOT EXISTS {s}.{RUNS} (run_at timestamptz PRIMARY KEY, status text "
        "NOT NULL, reason text NOT NULL DEFAULT '', counts jsonb NOT NULL DEFAULT '{}', "
        "seconds double precision)",
    ]


# ``_events_select``'s columns, in its order
EVENT_COLUMNS = ("message_key", "n", "po_handle", "kind", "event_date", "eta_means",
                 "supplier_ref", "carrier", "tracking", "bol", "invoice_number", "amount",
                 "currency", "quote", "cited_in", "attachment", "attachment_handle",
                 "confidence", "said_at", "handle", "mailbox", "sender", "subject", "withheld")


def _events_select(emails: str) -> str:
    """The one SELECT of the events view (``view_ddl``) and of the system's read of every
    event (``events_all_sql``): each event of an ``ok`` reading once per copy of its message
    that ``emails`` (a FROM item aliased ``e``: the reader's guarded mail view, or the store's
    own table with its comms columns opened) holds."""
    return (
        "SELECT "
        "f.message_key, ev.n, ev.item->>'po' AS po_handle, ev.item->>'kind' AS kind, "
        "(ev.item->>'date')::date AS event_date, coalesce(ev.item->>'eta_means', '') AS "
        "eta_means, coalesce(ev.item->>'supplier_ref', '') AS supplier_ref, "
        "coalesce(ev.item->>'carrier', '') AS carrier, coalesce(ev.item->>'tracking', '') AS "
        "tracking, coalesce(ev.item->>'bol', '') AS bol, coalesce(ev.item->>'invoice_number', "
        "'') AS invoice_number, ev.item->>'amount' AS amount, coalesce(ev.item->>'currency', "
        "'') AS currency, ev.item->>'quote' AS quote, coalesce(ev.item->>'where', 'message') "
        "AS cited_in, coalesce(ev.item->>'attachment', '') AS attachment, "
        "coalesce(ev.item->>'attachment_handle', '') AS attachment_handle, "
        "coalesce(ev.item->>'confidence', '') AS confidence, f.said_at, e.handle, e.mailbox, "
        "e.sender, e.subject, '{}'::text[] AS withheld FROM " + f"{SCHEMA}.{TABLE} f CROSS JOIN LATERAL "
        "jsonb_array_elements(f.events) WITH ORDINALITY ev(item, n) CROSS JOIN "
        "LATERAL (SELECT DISTINCT u AS handle FROM unnest(f.handles) u) h JOIN "
        f"{emails} e ON e.handle = h.handle AND e.handle = ANY(ARRAY(SELECT DISTINCT "
        f"unnest(handles) FROM {SCHEMA}.{TABLE} WHERE status = 'ok')) WHERE f.status = 'ok'")


def view_ddl(dst: str) -> str:
    """``CREATE VIEW <dst>.po_events``: each event of a reading once per copy of its message
    the reader's own guarded per-copy mail view (``email_copies``) shows now (security barrier, the inner view's
    rule read with the reader's settings): none shown, no row. ``handle`` and ``mailbox`` are
    that visible copy's (cite it, open it; "my" POs are those whose mail is in the reader's
    own mailbox); ``message_key`` and ``n`` name the event once across copies."""
    from operating.pg.comms_identity import door_rel   # one row per copy, as said above
    return (f"CREATE OR REPLACE VIEW {dst}.{VIEW} WITH (security_barrier) AS "
            + _events_select(door_rel(dst, "emails")))


def events_all_sql() -> str:
    """Every event of the POs ``%(po)s`` (handles), once per captured copy of its message
    (the store's own mail table, its comms columns opened: ``crypto.comms.relation``), in
    ``events_sql``'s columns and order, with the reading's ``read_ver``. The SYSTEM's read only (the Assist matters cycle
    opening each PO's work for the person it belongs to, ``operating.assist_record_checks``):
    never a reader's; a matter made from it is shown to a reader only through the door on
    every handle it cites."""
    from operating.crypto.comms import relation
    cols = ", ".join("want.h AS po_handle" if c == "po_handle" else f"ev.{c}"
                     for c in EVENT_COLUMNS)
    return (f"SELECT {cols}, f.read_ver FROM "
            f"{asked_join('(' + _events_select(relation('emails')) + ')')} JOIN "
            f"{SCHEMA}.{TABLE} f ON f.source = 'emails' AND f.message_key = ev.message_key "
            "ORDER BY ev.said_at, ev.message_key, ev.n, ev.handle")


def ensure(conn: Any, s: str = SCHEMA) -> str:
    """The tables (``ddl``) and the guarded view, in one transaction."""
    with conn.transaction():
        if conn.execute("SELECT to_regclass(%s) IS NULL OR to_regclass(%s) IS NULL",
                        (f"{s}.{TABLE}", f"{s}.{RUNS}")).fetchone()[0]:
            for stmt in ddl(s):
                conn.execute(stmt)
        if s == SCHEMA:
            create_view(conn)
    return s


def drop_view(write: Any, schema: Optional[str] = None) -> None:
    """Before the guarded mail view is dropped (a build's swap): this view reads it."""
    from operating.pg import sql_views
    write.execute(f"DROP VIEW IF EXISTS {sql_views.guarded_schema(schema)}.{VIEW}")


def create_view(write: Any, schema: Optional[str] = None) -> bool:
    """The guarded events view over the mail view served now, granted to plx.sql's role
    only. Nothing when the table, the guarded schema or its mail view is missing (fail
    closed: no view, no event is read)."""
    from operating.pg import sql_views
    from operating.pg.comms_identity import door_rel
    dst = sql_views.guarded_schema(schema)
    if write.execute("SELECT to_regclass(%s) IS NULL OR to_regclass(%s) IS NULL",
                     (f"{SCHEMA}.{TABLE}", door_rel(dst, "emails"))).fetchone()[0]:
        return False
    write.execute(view_ddl(dst))
    write.execute(f"REVOKE ALL ON {dst}.{VIEW} FROM PUBLIC")
    sql_views._grant(write, (sql_views.ROLE,), f"SELECT ON {dst}.{VIEW}")
    return True


# --------------------------------------------------------------------------- identity
def digits(raw: Any) -> str:
    """A PO number's digits ("PO#5550", "PO 5550-1" -> "5550", "PO10005701" -> "10005701"):
    the one key the Portal, FileMaker, BC and Sage numbers and a mail's are matched on. A
    suffix after a dash or slash is a release or line of the same order."""
    text = str(raw or "")
    text = re.split(r"[-/]", text.strip(), maxsplit=1)[0] if re.search(r"\d[-/]\d", text) \
        else text
    return re.sub(r"\D", "", text)


def numbers_of(pos: Iterable[Mapping[str, Any]]) -> dict[str, list[str]]:
    """digits -> the handles of the PO rows carrying that number (``MIN_DIGITS`` or more)."""
    out: dict[str, list[str]] = {}
    for p in pos:
        for raw in (p.get("po_number"), p.get("supplier_po_number")):
            d = digits(raw)
            if len(d) >= MIN_DIGITS and p.get("handle") and p["handle"] not in out.get(d, []):
                out.setdefault(d, []).append(p["handle"])
    return out


# --------------------------------------------------------------------------- what is read
PO_SQL = ("SELECT handle, po_number, supplier_po_number, supplier, order_date, status, "
          "source_systems FROM biz.purchase_orders WHERE handle IS NOT NULL")


def _graph_ref(handle: str) -> tuple[str, str]:
    """(mailbox, message ref) of a ``graph-mail://<mailbox>/<ref>@...`` handle."""
    rest = handle.split("://", 1)[-1]
    box, _, tail = rest.partition("/")
    return box, tail.split("@", 1)[0]


def candidates(pg: Any, *, since: dt.datetime, until: dt.datetime, covered: int,
               pos: Sequence[Mapping[str, Any]], stored: bool = True,
               seen: Sequence[str] = (), retry: Optional[dt.datetime] = None
               ) -> list[dict[str, Any]]:
    """The mail messages said in [since, until) that link to a PO and are due to be read
    (no reading at this code's version, or a failure whose next try is due), newest first:
    each with its copies, the door's verdict over every copy, and its candidate PO handles."""
    from operating import assist_readings as ar
    by_number = numbers_of(pos)
    handles = sorted({p["handle"] for p in pos})
    # a record link names the PO by the handle it had when the mail was linked, whose
    # version has since moved (a Portal load moves every Portal handle): by record
    current: dict[str, set[str]] = {}
    for h in handles:
        current.setdefault(record_key(h), set()).add(h)
    keys = sorted(current)

    def ours(recs: Any) -> set[str]:
        return {h for r in recs or () for h in current.get(record_key(r), ())}

    has_key = (f"EXISTS (SELECT 1 FROM unnest({{col}}) r WHERE {record_key_sql('r')} = "
               "ANY(%(k)s::text[]))")
    linked: dict[str, set[str]] = {}
    # 1. the linker's own record links on the mail
    for key, recs in pg.execute(
            "SELECT coalesce(e.message_id, e.handle), e.records FROM biz.emails e WHERE "
            "cardinality(e.records) > 0 AND e.received_at >= %(since)s AND e.received_at < "
            f"%(until)s AND {has_key.format(col='e.records')}",
            {"k": keys, "since": since, "until": until}).fetchall():
        found = ours(recs)
        if found:
            linked.setdefault(key, set()).update(found)
    # 2. the linker's record links on an attachment: its message
    want: dict[str, set[str]] = {}
    for h, recs, oid in pg.execute(
            "SELECT a.handle, a.records, a.object_ids[1] FROM biz.attachments a WHERE "
            "cardinality(a.records) > 0 AND a.seen_at >= %(since)s AND a.seen_at < %(until)s "
            f"AND {has_key.format(col='a.records')}",
            {"k": keys, "since": since - dt.timedelta(days=2), "until": until}).fetchall():
        found = ours(recs)
        if not found:
            continue
        try:
            meta = json.loads(str(oid).split(":", 2)[2])
        except (ValueError, IndexError):
            continue
        email_oid = ("Email:graph_mail.messages:" + json.dumps(
            {"id": meta.get("message_id"), "mailbox": meta.get("mailbox")},
            separators=(",", ":")))
        want.setdefault(email_oid, set()).update(found)
    if want:
        for key, oid in pg.execute(
                "SELECT coalesce(e.message_id, e.handle), e.object_ids[1] FROM biz.emails e "
                "WHERE e.object_ids[1] = ANY(%(o)s::text[]) AND e.received_at >= %(since)s "
                "AND e.received_at < %(until)s",
                {"o": sorted(want), "since": since, "until": until}).fetchall():
            linked.setdefault(key, set()).update(want.get(oid, ()))
    # 3. the record numbers the message's reading found in its text
    if pg.execute("SELECT to_regclass('assist.readings') IS NOT NULL").fetchone()[0]:
        for key, recs in pg.execute(
                "SELECT message_key, records FROM assist.readings WHERE source = 'emails' AND "
                "cardinality(records) > 0 AND said_at >= %(since)s AND said_at < %(until)s",
                {"since": since, "until": until}).fetchall():
            for rec in recs or ():
                for h in by_number.get(digits(rec), ()):
                    linked.setdefault(key, set()).add(h)
    keys = sorted(k for k in linked if k not in set(seen))
    if not keys:
        return []
    due = ""
    if stored:
        current = " OR ".join([f"r.read_ver >= {READ_VER}"] + [
            f"(r.read_ver = {v} AND {cond})"
            for v, cond in sorted(STILL_CURRENT.items())])
        due = (f"AND NOT EXISTS (SELECT 1 FROM {SCHEMA}.{TABLE} r WHERE r.source = 'emails' "
               f"AND r.message_key = coalesce(e.message_id, e.handle) AND ({current}) AND "
               f"(r.status <> 'failed' OR (r.attempts >= {ATTEMPTS} AND "
               "r.read_at >= %(retry)s)))")
    rows = pg.execute(
        "SELECT coalesce(e.message_id, e.handle) AS k, array_agg(e.handle ORDER BY e.handle), "
        "max(e.received_at), min(e.subject), min(e.sender), min(e.sender_domain), "
        "array_agg(DISTINCT e.mailbox), bool_or(e.is_bulk OR coalesce(e.bulk_sender, false)), "
        f"bool_and({ar._rule('e')}), (array_agg(e.handle ORDER BY e.handle))[1], "
        "(array_agg(e.object_ids[1] ORDER BY e.handle))[1] FROM biz.emails e WHERE "
        "coalesce(e.message_id, e.handle) = ANY(%(k)s::text[]) AND e.received_at >= %(since)s "
        f"AND e.received_at < %(until)s {due} GROUP BY 1 ORDER BY 3 DESC",
        {"k": keys, "since": since, "until": until, "covered": covered,
         "retry": retry or dt.datetime.now(dt.timezone.utc)}).fetchall()
    out = []
    for k, hs, said, subject, sender, domain, boxes, bulk, door, handle, oid in rows:
        out.append({"key": k, "handles": list(hs), "said": said, "subject": subject or "",
                    "sender": sender or "", "domain": (domain or "").lower(),
                    "mailboxes": sorted(b for b in boxes or () if b), "bulk": bool(bulk),
                    "door": bool(door), "handle": handle, "oid": oid,
                    "candidates": sorted(linked.get(k, ()))})
    return out


ATTACH_SQL = ("SELECT a.handle, a.name, a.object_ids[1], a.message_ref, ({rule}) FROM "
              "biz.attachments a WHERE a.message_ref = ANY(%(r)s::text[]) ORDER BY a.handle")


def attachments_of(pg: Any, messages: Sequence[Mapping[str, Any]], covered: int
                   ) -> dict[str, list[dict[str, Any]]]:
    """message key -> its attachments, one per content (copies in several mailboxes are one
    file: the ``sha256`` the handle carries, else the name), each with the door's verdict."""
    from operating import assist_readings as ar
    refs: dict[str, str] = {}
    for m in messages:
        for h in m["handles"]:
            refs[_graph_ref(h)[1]] = m["key"]
    out: dict[str, list[dict[str, Any]]] = {m["key"]: [] for m in messages}
    if not refs:
        return out
    seen: dict[str, set[str]] = {}
    for h, name, oid, ref, door in pg.execute(
            ATTACH_SQL.format(rule=ar._rule("a")), {"r": sorted(refs), "covered": covered}
            ).fetchall():
        key = refs.get(ref)
        if key is None:
            continue
        same = re.search(r"sha256=([0-9a-f]{16,})", h or "")
        ident = same.group(1) if same else f"name:{name}"
        if ident in seen.setdefault(key, set()):
            continue
        seen[key].add(ident)
        out[key].append({"handle": h, "name": name or "attachment", "oid": oid,
                         "door": bool(door)})
    return out


def po_line(n: int, p: Mapping[str, Any]) -> str:
    nums = " / ".join(dict.fromkeys(str(x) for x in (p.get("po_number"),
                                                    p.get("supplier_po_number")) if x))
    return (f"P{n}: purchase order {nums}; supplier {p.get('supplier') or 'unknown'}; "
            f"ordered {p.get('order_date') or 'date unknown'}; held in "
            f"{p.get('source_systems') or 'unknown'}")


SYSTEM = """You read one email of a manufacturer (Petra) with the text of its attachments, \
and list the purchase-order lifecycle steps it states for the purchase orders listed with it.

Steps (kind):
- sent: we send the purchase order to the supplier (our own message giving or attaching it).
- acknowledged: the supplier acknowledges, accepts or confirms our order ("we received your \
PO", an order confirmation or acknowledgement document); their order, sales order or \
confirmation number goes in supplier_ref.
- eta: the supplier (or the carrier) says when the goods WILL ship, be ready for pickup, \
or arrive (eta_means: ship, ready or arrive; date: that date). A date of something that \
already happened is not an eta; a date we request is not an eta.
- shipped: the goods have left or were picked up (date shipped; carrier, tracking or PRO \
number, BOL number when stated). A bill of lading, waybill or carrier pickup document of \
the order is a shipped step (its ship date), never an acknowledgement.
- delivered: the goods were delivered or received at our dock (a proof of delivery, a \
signed BOL, a warehouse note that it arrived); date: when delivered.
- invoiced: the supplier's invoice for this order, its bill for the goods or services \
(invoice_number, amount as digits, currency, date: the invoice date).
- proforma: a proforma invoice (PI) or a request to pay before the goods ship (a deposit \
or prepayment request): not the bill. Same fields as invoiced.

Rules:
- Only steps this message or its attachments state. A request is not a step: us asking \
for an ETA or confirmation is not an eta or acknowledged. A purchase order document we \
send states our requested date: that is not a supplier eta. A customer's order, a quote \
or a sale is not a purchase-order step.
- po: the P-number of the listed purchase order the step is about. If the text does not \
let you tell which listed order it is, or the listed order's supplier is not the company \
the step is about (another supplier's order, a customer's order, a number that only looks \
alike), leave the step out. Never invent an order.
- A step is what this message (or its attachment) itself communicates now. An internal \
discussion that cites an old confirmation, a dispute over a past order, or a forwarded \
document only referred back to is not a new step: leave out what it merely recalls.
- date: YYYY-MM-DD. Resolve "Wednesday", "next week Tuesday", "11/25" against the \
message's date; leave it null when the text gives no date for the step (for sent and \
acknowledged the message's own date is used when the text gives none: put null).
- quote: copy, word for word, the shortest exact words of the text (6 to 200 characters) \
that state the step. where: "message" or the attachment's tag (A1, A2...).
- certainty: "stated" when the text names the order (its number or a reference to it) \
and the step; "inferred" when the order is only implied by the thread.
- Every field you do not find: null. Return JSON only, no prose:
{"events": [{"po": "P1", "kind": "eta", "date": "2026-12-05", "eta_means": "ship", \
"supplier_ref": null, "carrier": null, "tracking": null, "bol": null, \
"invoice_number": null, "amount": null, "currency": null, "quote": "...", \
"where": "message", "certainty": "stated"}]}
An email that states no step: {"events": []}."""


def prompt_of(m: Mapping[str, Any], pos: Sequence[Mapping[str, Any]], text: str,
              attachments: Sequence[tuple[str, str, str]], ours: Sequence[str],
              page: Optional[tuple[int, int]] = None) -> str:
    """The user prompt: the candidate POs, the message's date, side and subject, its own text
    and each attachment's (``tag, name, text``). Participants by side, never by address."""
    side = "us (Petra)" if m.get("domain") in set(ours) else \
        f"outside ({m.get('domain') or 'unknown domain'})"
    said = m["said"]
    when = said.astimezone(dt.timezone(dt.timedelta(hours=-5))) if isinstance(
        said, dt.datetime) and said.tzinfo else said
    lines = ["Purchase orders this message may concern:",
             *(po_line(i + 1, p) for i, p in enumerate(pos)), "",
             f"Message date: {when:%A %Y-%m-%d %H:%M} (Toronto)" if isinstance(
                 when, dt.datetime) else f"Message date: {when}",
             f"From: {side}", f"Subject: {m.get('subject') or ''}"]
    if page is not None:
        lines.append(f"(This is part {page[0]} of {page[1]} of a long message: read this "
                     "part only.)")
    lines += ["Text:", "<<<", text or "(no text of its own)", ">>>"]
    for tag, name, body in attachments:
        lines += [f"Attachment {tag} \"{name}\":", "<<<", body, ">>>"]
    return "\n".join(lines)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def _field(raw: Any) -> str:
    text = re.sub(r"\s+", " ", str(raw or "")).strip()
    return text[:MAX_FIELD] if text and text.lower() not in ("null", "none", "n/a") else ""


def checked(raw: Any, pos: Sequence[Mapping[str, Any]], texts: Mapping[str, str]
            ) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """(the events kept, the dropped ones with why) of one model answer. ``texts``: the
    message's text under "message" and each attachment's under its tag. Fail closed: an
    event with an unknown kind or PO, words not in the text it names, a date that is not a
    date or an amount that is not a number is dropped (and said)."""
    if not isinstance(raw, Mapping) or not isinstance(raw.get("events"), list):
        raise ValueError("not the events JSON asked for")
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, str]] = []
    texts_n = {k: _norm(v) for k, v in texts.items()}
    for ev in raw["events"]:
        if not isinstance(ev, Mapping):
            dropped.append({"why": "not_an_object"})
            continue
        kind = str(ev.get("kind") or "")
        ref = str(ev.get("po") or "")
        why = ""
        idx = int(ref[1:]) - 1 if re.fullmatch(r"P\d{1,3}", ref) else -1
        if kind not in KINDS:
            why = "unknown_kind"
        elif not 0 <= idx < len(pos):
            why = "unknown_po"
        quote = re.sub(r"\s+", " ", str(ev.get("quote") or "")).strip()
        where = str(ev.get("where") or "message")
        if not why:
            if where not in texts_n:
                why = "unknown_source"
            elif len(quote) < MIN_PO_QUOTE or _norm(quote) not in texts_n[where]:
                why = "quote_not_in_text"
        day: Optional[str] = None
        if not why and ev.get("date") not in (None, "", "null"):
            try:
                day = dt.date.fromisoformat(str(ev["date"])[:10]).isoformat()
            except ValueError:
                why = "bad_date"
        amount: Optional[str] = None
        if not why and ev.get("amount") not in (None, "", "null"):
            try:
                amount = str(Decimal(re.sub(r"[,\s$]", "", str(ev["amount"]))))
            except InvalidOperation:
                why = "bad_amount"
        if why:
            dropped.append({"why": why, "kind": kind[:20], "po": ref[:8]})
            continue
        po = pos[idx]
        named = any(d and d in re.sub(r"\D", "", texts.get(where, "") + " " +
                                      texts.get("subject", ""))
                    for d in (digits(po.get("po_number")), digits(po.get("supplier_po_number")))
                    if len(d) >= MIN_DIGITS)
        certainty = str(ev.get("certainty") or "")
        out = {"po": po["handle"], "kind": kind, "date": day, "quote": quote[:300],
               "where": "message" if where == "message" else "attachment",
               "confidence": "high" if certainty == "stated" and named else "medium"}
        if where != "message":
            out["attachment"] = texts.get(f"{where}:name", "")
            out["attachment_handle"] = texts.get(f"{where}:handle", "")
        if kind == "eta" and str(ev.get("eta_means") or "") in ETA_MEANS:
            out["eta_means"] = str(ev["eta_means"])
        for f in ("supplier_ref", "carrier", "tracking", "bol", "invoice_number", "currency"):
            if _field(ev.get(f)):
                out[f] = _field(ev.get(f))
        if amount is not None:
            out["amount"] = amount
        kept.append(out)
    return kept, dropped


def reply_json(reply: str) -> Any:
    """The JSON object a model reply holds (fenced or bare); ValueError when none."""
    text = str(reply or "").strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    if fence:
        text = fence.group(1)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ValueError("no JSON object in the reply")
    return json.loads(text[start:end + 1])


def claude_call(model: str, *, seconds: float = SECONDS,
                call: Optional[Callable[..., Any]] = None) -> Read:
    """One ``claude -p`` turn per prompt, no tools, no settings, on the Workbench's own
    access-token config (``chat_ask_model``; nothing is called when it fails
    ``credential_path_safe``), the prompt masked; every call goes to the model ledger.
    Returns the reply text, or None (no answer)."""
    from operating import chat_ask_model as cam
    run = call or subprocess.run

    def read(prompt: str) -> Optional[str]:
        from operating import humanize, model_ledger
        from operating.agent_environment import agent_environment
        from operating.card_text import mask_model
        exe = os.environ.get(cam.BINARY_ENV) or cam.BINARY
        home = os.environ.get(cam.HOME_ENV) or cam.CLAUDE_HOME
        if not cam.credential_path_safe(exe, home):
            log.error("po events: the model's config is not safe; nothing called")
            return None
        masked = mask_model(prompt)
        argv = [exe, "-p", "--setting-sources", "", "--tools", "", "--no-session-persistence",
                "--max-turns", "1", "--output-format", "json", "--system-prompt", SYSTEM,
                "--exclude-dynamic-system-prompt-sections", "--model", model]
        started = time.monotonic()
        try:
            env = dict(agent_environment(os.environ))
            env["HOME"] = home
            env["CLAUDE_CONFIG_DIR"] = os.path.join(home, ".claude")
            from operating.card_text import run_model   # the one masked model entry
            done = run_model(argv, runner=run, input=masked, capture_output=True, text=True, timeout=seconds,
                       env=env, cwd=humanize.neutral_dir(), start_new_session=True)
            reply = json.loads(done.stdout or "{}")
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            model_ledger.record(FEATURE, prompt=masked, ok=False,
                                seconds=time.monotonic() - started, reason=type(exc).__name__)
            return None
        good = isinstance(reply, dict) and not reply.get("is_error") \
            and isinstance(reply.get("result"), str)
        turns, tokens = model_ledger.usage_of(reply)
        model_ledger.record(FEATURE, prompt=masked, ok=good, turns=turns, tokens=tokens,
                            seconds=time.monotonic() - started)
        return reply["result"] if good else None
    return read


def from_environ(environ: Mapping[str, str]) -> tuple[Optional[Read], str]:
    """(the live reader, its model); (None, '') when ``PLX_PO_EVENTS_MODEL`` is off. Unset:
    sonnet (12-02 pilot on 6 real messages: haiku took a BOL's order number for an
    acknowledgement and tied one "COMMERCIAL INVOICE" heading to two orders; sonnet missed
    neither and found a delivery haiku missed)."""
    name = str(environ.get(MODEL_ENV) or "sonnet").strip()
    if name.lower() in ("off", "none", "0"):
        return None, ""
    return claude_call(name), name


def pages(text: str, most: int = PAGE_CHARS) -> list[str]:
    """``text`` in pages of at most ``most`` characters, cut at a line where one is near."""
    out: list[str] = []
    while len(text) > most:
        cut = text.rfind("\n", most // 2, most)
        cut = most if cut < 0 else cut
        out.append(text[:cut])
        text = text[cut:]
    out.append(text)
    return out


def read_one(m: Mapping[str, Any], pos: Sequence[Mapping[str, Any]], own: str,
             files: Sequence[tuple[str, str, str, str]], ours: Sequence[str], read: Read
             ) -> dict[str, Any]:
    """One message's reading: every page of its text and attachments read (``files``:
    tag, name, handle, text), events checked against the text each page holds."""
    parts: list[tuple[str, str]] = [("message", own)] + [(t, b) for t, _n, _h, b in files]
    names = {t: n for t, n, _h, _b in files}
    # pack whole parts into calls; a part over a page is read in pages of its own
    calls: list[list[tuple[str, str]]] = [[]]
    size = 0
    for tag, body in parts:
        chunks = pages(body)
        for i, chunk in enumerate(chunks):
            if size + len(chunk) > PAGE_CHARS and calls[-1]:
                calls.append([])
                size = 0
            calls[-1].append((tag, chunk))
            size += len(chunk)
    events: list[dict[str, Any]] = []
    dropped: list[dict[str, str]] = []
    for n, call in enumerate(calls):
        own_part = next((b for t, b in call if t == "message"), "")
        atts = [(t, names[t], b) for t, b in call if t != "message"]
        prompt = prompt_of(m, pos, own_part, atts, ours,
                           page=(n + 1, len(calls)) if len(calls) > 1 else None)
        reply = read(prompt)
        if reply is None:   # one more try: a call that answers nothing is often a blip
            time.sleep(3)
            reply = read(prompt)
        if reply is None:
            raise RuntimeError("no_model_answer")
        texts: dict[str, str] = {"message": own_part, "subject": m.get("subject") or ""}
        for t, b in call:
            if t != "message":
                texts[t] = b
                texts[f"{t}:name"] = names[t]
                texts[f"{t}:handle"] = next(h for tt, _n, h, _b in files if tt == t)
        try:
            kept, lost = checked(reply_json(reply), pos, texts)
        except ValueError as exc:
            raise RuntimeError(f"bad_answer: {exc}") from None
        events += kept
        dropped += lost
    seen: set[str] = set()
    unique = []
    for e in events:
        k = json.dumps([e["po"], e["kind"], e.get("date"), e["quote"].lower()])
        if k not in seen:
            seen.add(k)
            unique.append(e)
    return {"events": unique, "dropped": dropped,
            "text_basis": "whole" if len(calls) == 1 else f"pages({len(calls)})"}


def _row(m: Mapping[str, Any], now: dt.datetime, model: str, **kw: Any) -> dict[str, Any]:
    row = {"source": "emails", "message_key": m["key"], "handles": list(m["handles"]),
           "said_at": m["said"], "mailboxes": list(m.get("mailboxes") or []),
           "candidates": list(m.get("candidates") or []), "events": [], "dropped": [],
           "text_basis": "", "read_ver": READ_VER, "model": model, "status": "ok",
           "reason": "", "attempts": 1, "read_at": now}
    row.update(kw)
    return row


def read_messages(pg: Any, *, covered: int, read: Read, model: str, since: dt.datetime,
                  until: dt.datetime, now: dt.datetime, seconds: float, stored: bool = True,
                  seen: Sequence[str] = (), put: Callable[[list[dict[str, Any]]], None],
                  parallel: int = PARALLEL) -> dict[str, Any]:
    """Read every due message (newest first) until ``seconds`` are up; ``put`` keeps each
    batch of rows. The counts say what was read, screened, failed, withheld and left."""
    from operating import assist_readings as ar
    started = time.monotonic()
    pos = [dict(zip(("handle", "po_number", "supplier_po_number", "supplier", "order_date",
                     "status", "source_systems"), r)) for r in pg.execute(PO_SQL).fetchall()]
    by_handle = {p["handle"]: p for p in pos}
    ours = ar.staff_of(pg, "biz").domains
    todo = candidates(pg, since=since, until=until, covered=covered, pos=pos, stored=stored,
                      seen=seen, retry=now - dt.timedelta(hours=RETRY_HOURS))
    counts: dict[str, Any] = {"due": len(todo), "read": 0, "events": 0, "dropped": 0,
                              "withheld": 0, "screened": {}, "failed": {}, "left": 0}
    ready: list[tuple[dict, list, str, list]] = []
    rows: list[dict[str, Any]] = []
    withheld = [m for m in todo if not m["door"]]
    counts["withheld"] = len(withheld)
    todo = [m for m in todo if m["door"]]
    atts = attachments_of(pg, todo, covered)
    texts = ar.message_texts(pg, [(m["handle"], m["oid"]) for m in todo] +
                             [(a["handle"], a["oid"]) for m in todo for a in atts[m["key"]]
                              if a["door"]])
    for m in todo:
        text, why = texts.get((m["handle"], m["oid"]), (None, "no_text"))
        reason = "bulk" if m["bulk"] else (why if text is None else ar.screened(
            text, m["subject"]))
        if reason:
            counts["screened"][reason] = counts["screened"].get(reason, 0) + 1
            rows.append(_row(m, now, model, status="screened", reason=reason))
            continue
        own, _left = ar.own_text(text, mail=True)
        files = []
        for i, a in enumerate(a for a in atts[m["key"]] if a["door"]):
            body, _w = texts.get((a["handle"], a["oid"]), (None, ""))
            if body and not ar.screened(body, a["name"]):
                files.append((f"A{len(files) + 1}", a["name"], a["handle"], body))
        cands = [by_handle[h] for h in m["candidates"] if h in by_handle]
        ready.append((m, cands, own, files))
    if rows:
        put(rows)
        rows = []
    with cf.ThreadPoolExecutor(max_workers=max(1, parallel)) as pool:
        futures: dict[Any, dict] = {}
        queue = list(ready)
        while queue or futures:
            while queue and len(futures) < parallel and \
                    time.monotonic() - started < seconds:
                m, cands, own, files = queue.pop(0)
                futures[pool.submit(read_one, m, cands, own, files, ours, read)] = m
            if not futures:
                break
            done, _ = cf.wait(list(futures), return_when=cf.FIRST_COMPLETED)
            for f in done:
                m = futures.pop(f)
                try:
                    got = f.result()
                except Exception as exc:  # noqa: BLE001 - the message fails and says why
                    reason = str(exc) if isinstance(exc, RuntimeError) else \
                        f"{type(exc).__name__}"
                    key = reason.split(":", 1)[0]
                    counts["failed"][key] = counts["failed"].get(key, 0) + 1
                    rows.append(_row(m, now, model, status="failed", reason=reason[:300]))
                else:
                    counts["read"] += 1
                    counts["events"] += len(got["events"])
                    counts["dropped"] += len(got["dropped"])
                    rows.append(_row(m, now, model, **got))
            if len(rows) >= 20:
                put(rows)
                rows = []
        counts["left"] = len(queue)
    if rows:
        put(rows)
    counts["seconds"] = round(time.monotonic() - started, 1)
    return counts


# --------------------------------------------------------------------------- storage
def put_rows(pg: Any, rows: Sequence[Mapping[str, Any]]) -> None:
    """Upsert readings (one row per message): a failure adds an attempt to the failure it
    replaces; an older or older-code reading never replaces a stored one, and a failure never
    replaces a reading."""
    keyed = {(r["source"], r["message_key"]): {c: r.get(c) for c in COLUMNS} for r in rows}
    t = f"{SCHEMA}.{TABLE}"
    cols = ", ".join(COLUMNS)
    sets = ", ".join(f"{c} = EXCLUDED.{c}" for c in COLUMNS
                     if c not in ("source", "message_key", "attempts"))
    pg.execute(
        f"INSERT INTO {t} ({cols}) SELECT {cols} FROM jsonb_populate_recordset(NULL::{t}, "
        f"%s::jsonb) ON CONFLICT (source, message_key) DO UPDATE SET {sets}, attempts = CASE "
        f"WHEN EXCLUDED.status = 'failed' AND {t}.status = 'failed' THEN {t}.attempts + 1 "
        f"ELSE EXCLUDED.attempts END WHERE ({t}.read_ver, {t}.read_at) <= (EXCLUDED.read_ver, "
        f"EXCLUDED.read_at) AND NOT (EXCLUDED.status = 'failed' AND {t}.status <> 'failed' "
        f"AND {t}.read_ver >= EXCLUDED.read_ver)",
        (json.dumps(list(keyed.values()), default=str),))


def prune(pg: Any, covered: int) -> int:
    """Delete readings none of whose copies passes the door now (a person excluded, a
    message removed or re-marked since). Never by age."""
    from operating import assist_readings as ar
    return pg.execute(
        f"DELETE FROM {SCHEMA}.{TABLE} f WHERE NOT EXISTS (SELECT 1 FROM unnest(f.handles) "
        f"u(h) JOIN biz.emails e ON e.handle = u.h WHERE {ar._rule('e')})",
        {"covered": covered}).rowcount


def _covered(pg: Any, environ: Optional[Mapping[str, str]]) -> Optional[int]:
    from integrations.people_exclusion import environ_with_exclusion
    from operating import assist_readings as ar
    return ar._covered(pg, environ_with_exclusion(environ))


def run(dsn: str, *, read: Optional[Read] = None, model: str = "", days: int = 365,
        seconds: float = RUN_SECONDS, now: Optional[dt.datetime] = None,
        environ: Optional[Mapping[str, str]] = None) -> dict[str, Any]:
    """One incremental run on the box: prune, then read what is due, newest first, for up to
    ``seconds`` (what it did not reach is counted, ``left``, and read by the next run)."""
    import psycopg
    when = now or dt.datetime.now(dt.timezone.utc)
    out: dict[str, Any] = {"status": "ok", "reason": ""}
    started = time.monotonic()
    with psycopg.connect(dsn, autocommit=True) as pg:
        if not pg.execute("SELECT pg_try_advisory_lock(%s)", (RUN_LOCK,)).fetchone()[0]:
            return {**out, "status": "skipped", "reason": "another run is reading"}
        ensure(pg)
        covered = _covered(pg, environ)
        if covered is None:
            out.update(status="blocked", reason="the people exclusion is not decided here")
            _run_row(pg, when, out, started)
            return out
        out["pruned"] = prune(pg, covered)
        if read is None:
            read, model = from_environ(os.environ if environ is None else environ)
        if read is None:
            out.update(status="off", reason=f"{MODEL_ENV} is off: nothing was read")
            _run_row(pg, when, out, started)
            return out
        try:
            counts = read_messages(pg, covered=covered, read=read, model=model,
                                   since=when - dt.timedelta(days=days),
                                   until=when + dt.timedelta(days=1), now=when,
                                   seconds=seconds, put=lambda rows: put_rows(pg, rows))
        except Exception as exc:  # noqa: BLE001 - the run is failed and says why, then raises
            out.update(status="failed", reason=f"{type(exc).__name__}: {exc}")
            _run_row(pg, when, out, started)
            raise
        out.update(counts)
        if counts["failed"].get("no_model_answer") and not counts["read"]:
            out.update(status="failed", reason="no model call answered")
        elif counts["left"]:
            out["reason"] = f"{counts['left']} messages not reached this run: the next reads them"
        _run_row(pg, when, out, started)
    return out


def _run_row(pg: Any, when: dt.datetime, out: Mapping[str, Any], started: float) -> None:
    counts = {k: v for k, v in out.items() if k not in ("status", "reason")}
    pg.execute(f"INSERT INTO {SCHEMA}.{RUNS} (run_at, status, reason, counts, seconds) VALUES "
               "(%s, %s, %s, %s, %s) ON CONFLICT (run_at) DO NOTHING",
               (when, out["status"], str(out.get("reason") or ""),
                json.dumps(counts, default=str), round(time.monotonic() - started, 2)))


def export(dsn: str, out_dir: Path, *, since: dt.datetime, until: dt.datetime,
           read: Optional[Read] = None, model: str = "", seconds: float = 6 * 3600,
           environ: Optional[Mapping[str, str]] = None, parallel: int = PARALLEL
           ) -> dict[str, Any]:
    """Read [since, until) from a database it never writes into ``out_dir/po_events.jsonl``;
    a second export into the same folder skips what it holds (a failure is read again)."""
    import psycopg
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "po_events.jsonl"
    done: list[str] = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            if row.get("status") != "failed":
                done.append(row["message_key"])
    if read is None:
        read, model = from_environ(os.environ if environ is None else environ)
    if read is None:
        return {"status": "off", "reason": f"{MODEL_ENV} is off"}
    with psycopg.connect(dsn, autocommit=True) as pg, path.open("a", encoding="utf-8") as fh:
        covered = _covered(pg, environ)
        if covered is None:
            return {"status": "blocked", "reason": "the people exclusion is not decided here"}

        def put(rows: list[dict[str, Any]]) -> None:
            for r in rows:
                fh.write(json.dumps(r, default=str) + "\n")
            fh.flush()
        counts = read_messages(pg, covered=covered, read=read, model=model, since=since,
                               until=until, now=dt.datetime.now(dt.timezone.utc),
                               seconds=seconds, stored=False, seen=done, put=put,
                               parallel=parallel)
    (out_dir / "counts.json").write_text(json.dumps(counts, default=str, indent=1))
    return {"status": "ok", **counts}


def load(dsn: str, path: Path) -> dict[str, int]:
    """Put an export's readings in place (``put_rows``: a later or newer stored one stays)."""
    import psycopg
    given = 0
    with psycopg.connect(dsn, autocommit=True) as pg:
        ensure(pg)
        rows: list[dict[str, Any]] = []
        with pg.transaction():
            for line in path.read_text(encoding="utf-8").splitlines():
                rows.append(json.loads(line))
                given += 1
                if len(rows) >= LOAD_ROWS:
                    put_rows(pg, rows)
                    rows = []
            if rows:
                put_rows(pg, rows)
        kept = pg.execute(f"SELECT count(*) FROM {SCHEMA}.{TABLE}").fetchone()[0]
    return {"given": given, "readings": int(kept)}


# --------------------------------------------------------------------------- consumers
def events_sql(schema: str) -> str:
    """The events of the POs ``%(po)s`` (handles), one row per copy the reader's guarded view
    shows (``view_ddl``)."""
    # the view is read whole and the POs picked after it (OFFSET 0: the condition is not
    # pushed into the view). Pushed in, a few POs made the planner join the reader's guarded
    # mail view row by row (12-02, one PO: 7.4-11.7 s on a standby, ~15 s live per
    # plx.po_lifecycle call); the whole view, every PO's events, reads in ~50 ms.
    return (f"SELECT message_key, n, want.h AS po_handle, kind, event_date, eta_means, "
            "supplier_ref, carrier, tracking, bol, invoice_number, amount, currency, quote, "
            "cited_in, attachment, attachment_handle, confidence, said_at, handle, mailbox, "
            f"sender, subject FROM {asked_join(f'(SELECT * FROM {schema}.{VIEW} OFFSET 0)')} "
            "ORDER BY said_at, message_key, n, handle")


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="python3 -m operating.purchasing_events")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("install")
    r = sub.add_parser("run")
    r.add_argument("--seconds", type=float, default=RUN_SECONDS)
    r.add_argument("--days", type=int, default=365)
    e = sub.add_parser("export")
    e.add_argument("--since", required=True)
    e.add_argument("--until", default="")
    e.add_argument("--out", required=True)
    e.add_argument("--seconds", type=float, default=6 * 3600)
    e.add_argument("--parallel", type=int, default=PARALLEL)
    ld = sub.add_parser("load")
    ld.add_argument("path")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    from operating.pg import config
    dsn = config.dsn()
    if a.cmd == "install":
        import psycopg
        with psycopg.connect(dsn, autocommit=True) as pg:
            ensure(pg)
        print(json.dumps({"installed": f"{SCHEMA}.{TABLE}"}))
        return 0
    if a.cmd == "run":
        out = run(dsn, seconds=a.seconds, days=a.days)
    elif a.cmd == "export":
        since = dt.datetime.fromisoformat(a.since).replace(tzinfo=dt.timezone.utc)
        until = dt.datetime.fromisoformat(a.until).replace(tzinfo=dt.timezone.utc) if a.until \
            else dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)
        out = export(dsn, Path(a.out), since=since, until=until, seconds=a.seconds,
                     parallel=a.parallel)
    else:
        out = load(dsn, Path(a.path))
    print(json.dumps(out, default=str, sort_keys=True))
    return 0 if out.get("status") not in ("failed", "blocked") else 1


if __name__ == "__main__":
    sys.exit(main())
