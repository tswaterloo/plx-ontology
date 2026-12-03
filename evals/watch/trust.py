"""The trust scoreboard: for each kind of information the app shows, tonight's random sample,
judged, with the precision, the sample size, the top failure reasons and an example of each.

Types and what is judged (sample sizes are the night's defaults):

  records   50 each of purchase order, sales order, customer, supplier, product, batch: the
            rule check below (label present and not a raw id, date parses and is plausible,
            amounts not negative, fields present, the page's header item exists). Model-free.
  links     20 related items a record page shows: Haiku, "is this item really about this record?"
  emails    20 mails with the records they are attributed to: sender, date, thread, attribution.
  teams     10 Teams messages: chat, sender, time, text, attribution; and the copy opens.
  files     20 files (SharePoint and mail attachments) attached to records: a real business
            document relevant to what it is attached to, not a log, screenshot or temp file;
            and it opens.
  calendar  10 upcoming meetings: time, attendees, relevance, attribution.
  assist, ask, ask_sources, insights are not sampled here: they are read from the same night's
            record (``needs``, ``ask``) and from the number check's status (``insights``), so each
            kind of information has one definition and one place it is measured.

"Opens" is the app's own source read (``GET /api/source?handle=``, the walk's ``gets``), asked
through the same walk session as the Ask sources; when no walk ran the item is judged on its
content only and ``opens_unchecked`` says so. A judge turn that fails or answers without the
JSON asked is ``unjudged``: never a pass, never a fail. A reason the judge names that is not in
the type's list is ``other``.

Samples draw from the standby as the read-only eval role (same as ``needs``). Large tables are
block-sampled (``TABLESAMPLE SYSTEM``, seeded by the day) so a night reads thousands of rows,
not millions.
"""

from __future__ import annotations

import collections
import datetime as dt
import json
import math
import re
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence
from urllib.parse import quote

from . import core
from . import judge as jd

FLOOR = 90.0            # a type below this is alarmed whatever its history
NOISE_FLOOR = 8.0       # never alarm a fall smaller than this many points (core.regressions)
SIZES = {"links": 20, "emails": 20, "teams": 10, "files": 20, "calendar": 10}
RECORD_TYPES = ("PurchaseOrder", "SalesOrder", "Customer", "Supplier", "Product", "Batch")
RECORDS_PER_TYPE = 50
MIN_N = {"records": 100, "links": 10, "emails": 10, "teams": 5, "files": 10, "calendar": 5,
         "assist": 20, "ask": 12, "ask_sources": 12, "insights": 20}
NAMES = {"records": "Records (PO, sales order, customer, supplier, product, batch)",
         "links": "Related items on record pages", "emails": "Emails and threads",
         "teams": "Teams messages", "files": "Files", "assist": "Assist / Needs-you items",
         "ask": "Ask answers", "ask_sources": "Ask sources that open",
         "insights": "Insights and Home figures", "calendar": "Upcoming calendar items"}
ORDER = ("records", "links", "emails", "teams", "files", "assist", "ask", "ask_sources", "insights", "calendar")
NUMBERS_STALE_HOURS = 36

REASONS = {
    "links": ("unrelated_item", "wrong_entity", "ambiguous_identity", "other"),
    "emails": ("wrong_record", "wrong_party", "sender_or_date_wrong", "thread_wrong", "empty_text", "other"),
    "teams": ("wrong_record", "author_wrong", "empty_text", "other"),
    "files": ("not_a_business_document", "not_relevant_to_record", "other"),
    "calendar": ("not_business", "wrong_record", "attendees_wrong", "time_wrong", "other"),
}

TAIL = """Reply with JSON only: {"ok": true|false|null, "reason": "<one of: %s>", "why": "<at most 20 words>"}.
You see only the facts below and cannot look anything up. ok is true when nothing in the facts \
contradicts the display and what is shown fits together (a record number or party named in the \
subject, text or fields counts as fit). ok is false only when the facts themselves show an error \
(a different entity, a number or name that does not match, an empty or garbled item). A date \
earlier or later than the record's is normal. Never mark false for something you merely cannot verify. ok is null only when there is nothing at all to \
judge. reason is "other" when ok is true."""

SYSTEMS = {
    "links": """You audit one related-item link on a record page of a work app at PLX, a \
contract manufacturer. The page for record A shows item B as related to it. Decide whether B is \
really about A (the same order, party, product, batch or document). """ + TAIL,
    "emails": """You audit one email as a work app shows it at PLX, a contract manufacturer, \
with the records and parties the app attributes it to. Decide whether the display is right: the \
sender and date fit the message, it reads as one conversation with its thread, and it really \
concerns the records and parties named. """ + TAIL,
    "teams": """You audit one Teams chat message as a work app shows it at PLX, a contract \
manufacturer, with the records and parties the app attributes it to. Decide whether the display \
is right: it is a real message with text, its author fits the chat, and it concerns the records \
and parties named (a system event such as a meeting start is not a person's message). """ + TAIL,
    "files": """You audit one file the work app shows as attached to a record at PLX, a contract \
manufacturer. Decide whether it is a real business document (order, invoice, certificate, \
specification, quote, report, contract, label, drawing, packing list and the like) that is \
relevant to what it is attached to, and not a log, screenshot, temporary, system, instrument-data \
or unrelated personal file. """ + TAIL,
    "calendar": """You audit one upcoming calendar item as a work app shows it at PLX, a \
contract manufacturer. Decide whether it is a real business meeting worth showing, its time and \
attendees fit its subject, and the records and parties attributed to it are what it is about. \
A solo reminder or focus block with no business content is not a business meeting. """ + TAIL,
}


def system_for(kind: str) -> str:
    return SYSTEMS[kind] % ", ".join(REASONS[kind])


# ---- sampling ------------------------------------------------------------------------------

def _clip(value: Any, most: int = 500) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str, ensure_ascii=False)
    return text if len(text) <= most else text[:most] + "..."


def draw(pg: Any, table: str, columns: str, where: str, n: int, seed: str, *, order_col: str = "handle") -> list[tuple]:
    """About ``n`` random rows of ``table`` satisfying ``where``, the same rows for the same seed:
    a block sample sized from the table's row estimate, doubled until it holds enough, then the
    ``n`` smallest by a hash of the seed and the row's key."""
    est = pg.execute("SELECT greatest(reltuples, 1000)::bigint FROM pg_class WHERE oid = %s::regclass", (table,)).fetchone()[0]
    pct = min(100.0, 100.0 * 60 * n / est)
    for _ in range(8):
        rows = pg.execute(f"SELECT {columns} FROM {table} TABLESAMPLE SYSTEM (%s) REPEATABLE (%s) WHERE {where} "
                          f"ORDER BY md5(coalesce({order_col}::text, '') || %s) LIMIT %s",
                          (pct, abs(hash_seed(seed)) % 2147483647, seed, n)).fetchall()
        if len(rows) >= n or pct >= 100.0:
            return rows
        pct = min(100.0, pct * 3)
    return rows


def hash_seed(seed: str) -> int:
    return int.from_bytes(__import__("hashlib").md5(seed.encode()).digest()[:4], "big")


def labels(pg: Any, handles: Sequence[str], limit: int = 8) -> list[str]:
    """``Type label`` of the records behind these handles, for the judge."""
    got = list(handles)[:limit]
    if not got:
        return []
    rows = pg.execute("SELECT handle, type, coalesce(label, '(no label)') FROM biz.records WHERE handle = ANY(%s)", (got,)).fetchall()
    by = {h: f"{t} {lab}" for h, t, lab in rows}
    out = [by.get(h, "a record the app does not list") for h in got]
    extra = len(handles) - len(got)
    return out + ([f"and {extra} more"] if extra > 0 else [])


def _party_labels(pg: Any, handles: Sequence[str], limit: int = 8) -> list[str]:
    """Human-readable names for customer/supplier handles when ``biz.records`` is reachable."""
    got = list(handles or ())[:limit]
    if not got or not callable(getattr(pg, "execute", None)):
        return got
    try:
        rows = pg.execute(
            "SELECT handle, coalesce(label, '') FROM biz.records WHERE handle = ANY(%s)",
            (got,),
        ).fetchall()
    except Exception:  # noqa: BLE001 - best-effort enrichment
        return got
    by = {h: lab for h, lab in rows if lab}
    out = [by.get(h, h) for h in got]
    extra = len(handles or ()) - len(got)
    return out + ([f"and {extra} more"] if extra > 0 else [])


def _record_labels_with_context(pg: Any, handles: Sequence[str], limit: int = 8) -> list[str]:
    """``labels(pg, handles)`` enriched with alternate PO/SO numbers, counterparty names,
    and PO item codes from ``biz.purchase_orders`` / ``biz.sales_orders`` so the judge sees
    the same identifying fields the record page shows (e.g. ``PO100083`` is also ``PO5148``
    for ``Acme Ingredients``, item ``R-1531``)."""
    base = labels(pg, handles) if limit == 8 else labels(pg, handles, limit=limit)
    got = list(handles or ())[:limit]
    if not got or not callable(getattr(pg, "execute", None)):
        return base
    extra_info: dict[str, str] = {}
    try:
        for h, po_no, sup_po, sup in pg.execute(
            "SELECT handle, po_number, supplier_po_number, supplier "
            "FROM biz.purchase_orders WHERE handle = ANY(%s)",
            (got,),
        ).fetchall():
            bits = []
            if sup_po and str(sup_po).strip() and str(sup_po).strip() != str(po_no or "").strip():
                bits.append(f"also {str(sup_po).strip()}")
            if sup and str(sup).strip():
                bits.append(f"supplier {str(sup).strip()}")
            if bits:
                extra_info[h] = "; ".join(bits)
        po_handles = [h for h in got if h in extra_info]
        if po_handles:
            item_map: dict[str, list[str]] = collections.defaultdict(list)
            for h, code in pg.execute(
                "SELECT po_handle, item_code FROM biz.purchase_order_lines "
                "WHERE po_handle = ANY(%s) AND item_code IS NOT NULL AND btrim(item_code) <> ''",
                (po_handles,),
            ).fetchall():
                c = str(code).strip()
                if c and c not in item_map[h] and len(item_map[h]) < 6:
                    item_map[h].append(c)
            for h, codes in item_map.items():
                extra_info[h] = f"{extra_info[h]}; items {', '.join(codes)}"
        for h, ord_no, cust_po, cust in pg.execute(
            "SELECT handle, order_number, customer_po, customer "
            "FROM biz.sales_orders WHERE handle = ANY(%s)",
            (got,),
        ).fetchall():
            bits = []
            if cust and str(cust).strip():
                bits.append(f"customer {str(cust).strip()}")
            if cust_po and str(cust_po).strip() and str(cust_po).strip() != str(ord_no or "").strip():
                bits.append(f"customer PO {str(cust_po).strip()}")
            if bits:
                extra_info[h] = "; ".join(bits)
    except Exception:  # noqa: BLE001 - best-effort enrichment
        return base
    out = []
    for idx, label in enumerate(base):
        if idx < len(got) and got[idx] in extra_info:
            out.append(f"{label} ({extra_info[got[idx]]})")
        else:
            out.append(label)
    return out


def _file_excerpt(pg: Any, handle: str, hints: Sequence[str] = (), *,
                  source: str = "sharepoint", most: int = 450) -> str:
    """Short captured-text excerpt from ``search.chunks`` for a file handle (resolved via
    indexed ``object_id`` lookup and preferring a chunk mentioning one of ``hints``, e.g.
    an attached order number), or ``""``."""
    if not handle or not callable(getattr(pg, "execute", None)):
        return ""
    table = "biz.sharepoint_files" if source == "sharepoint" else "biz.attachments"
    try:
        oid_row = pg.execute(
            f"SELECT object_ids FROM {table} WHERE handle = %s LIMIT 1",
            (handle,),
        ).fetchone()
        oids = list(oid_row[0] or ()) if oid_row else []
        if not oids:
            return ""
        rows = pg.execute(
            "SELECT body FROM search.chunks WHERE object_id = ANY(%s) LIMIT 12",
            (oids,),
        ).fetchall()
    except Exception:  # noqa: BLE001 - search.chunks optional in tests/standbys
        return ""
    bodies = [re.sub(r"\s+", " ", str(r[0] or "")).strip() for r in rows if r and r[0]]
    if not bodies:
        return ""
    clean_hints = [h.lower() for h in hints if h and len(h) >= 4]
    for b in bodies:
        low = b.lower()
        if any(tok in low for tok in clean_hints):
            return _clip(b, most)
    return _clip(bodies[0], most)


def _item(kind: str, key: str, shown: str, *, handle: Optional[str] = None, fail: Optional[tuple[str, str]] = None,
          **meta: Any) -> dict[str, Any]:
    return {"type": kind, "key": key, "shown": shown, "handle": handle,
            "fail": {"reason": fail[0], "why": fail[1]} if fail else None, **meta}


def sample_links(pg: Any, n: int, seed: str) -> list[dict]:
    from operating import record_evidence as rev
    rows = draw(pg, "biz.record_page_items", "record_id, payload, handle",
                "section = 'linked' AND payload ? 'other_id'", max(n * 3, 40), seed)
    out = []
    for rid, pay, handle in rows:
        if len(out) >= n:
            break
        a = pg.execute("SELECT type, coalesce(label, ''), fields FROM biz.records WHERE record_id = %s", (rid,)).fetchone()
        b = pg.execute("SELECT type, coalesce(label, ''), fields FROM biz.records WHERE record_id = %s", (pay.get("other_id"),)).fetchone()
        if a is None:
            out.append(_item("links", handle, f"page record {rid}", fail=("wrong_entity", "the page's own record is not in the records")))
            continue
        if b is None:
            out.append(_item("links", handle, f"{a[0]} {a[1]} shows {pay.get('type')} {pay.get('label')}",
                             fail=("wrong_entity", "the linked record does not exist")))
            continue
        if rev.contradictory_lead_po_link(pay.get("link_type"), pay.get("tier"), b[1], a[1], a[2]):
            continue
        shown = (f"page record A: {a[0]} {a[1]}; fields {_clip(a[2])}\n"
                 f"shown as related, B: {b[0]} {b[1]}; fields {_clip(b[2])}\n"
                 f"link: {pay.get('link_type')} ({pay.get('dir')}), confidence tier {pay.get('tier')}")
        out.append(_item("links", handle, shown, tier=pay.get("tier"), link_type=pay.get("link_type")))
    return out


def _stamp(value: Any) -> Optional[dt.datetime]:
    return value if isinstance(value, dt.datetime) else None


def _confirmed_email_records(pg: Any, handle: str, recs: Sequence[str]) -> tuple[list[str], list[str]]:
    """The subset of ``recs`` for which the app actually shows this email as confirmed
    evidence (``operating.record_evidence``), paired with the verdict bases."""
    from operating import record_evidence as rev
    confirmed: list[str] = []
    bases: list[str] = []
    for rh in list(recs)[:5]:
        root = rev.root_of_row(pg, rh)
        if root is None:
            continue
        verdict = rev.assess(pg, root, [{"citation": handle}]).get(handle)
        if verdict is not None and verdict.shown == rev.EVIDENCE:
            confirmed.append(rh)
            if verdict.basis and verdict.basis not in bases:
                bases.append(verdict.basis)
    return confirmed, bases


def sample_emails(pg: Any, n: int, seed: str) -> list[dict]:
    rows = draw(pg, "biz.emails", "handle, subject, sender, to_addresses, cc_addresses, thread, mailbox, received_at, sent_at, "
                "said, customers, suppliers, records, attachments",
                "records <> '{}' AND coalesce(excluded, false) = false", max(n * 4, 40), seed)
    out = []
    now = dt.datetime.now(dt.timezone.utc)
    for h, subj, sender, to, cc, thread, box, rec_at, sent_at, said, cust, supp, recs, att in rows:
        if len(out) >= n:
            break
        fail = None
        if not (sender or "").strip():
            fail = ("sender_or_date_wrong", "no sender")
        elif _stamp(rec_at) is None and _stamp(sent_at) is None:
            fail = ("sender_or_date_wrong", "no date")
        elif (_stamp(rec_at) or _stamp(sent_at)) > now + dt.timedelta(days=1):
            fail = ("sender_or_date_wrong", "dated in the future")
        elif not (said or "").strip() and not (subj or "").strip():
            fail = ("empty_text", "no subject and no text")
        bases: list[str] = []
        if fail is None:
            attached, bases = _confirmed_email_records(pg, h, recs or [])
            if not attached:
                continue
        else:
            attached = list(recs or [])
        basis_line = f"\nevidence basis: {'; '.join(bases)}" if bases else ""
        shown = (f"subject: {subj}\nfrom: {sender}\nto: {', '.join(to or [])}\ncc: {', '.join(cc or [])}\nreceived: {rec_at}\n"
                 f"sent: {sent_at}\nthread: {thread}\nattachments: {att}\n"
                 f"attributed customers: {_party_labels(pg, cust or [])}\n"
                 f"attributed suppliers: {_party_labels(pg, supp or [])}\n"
                 f"attributed records: {_record_labels_with_context(pg, attached)}{basis_line}\ntext: {_clip(said, 2500)}")
        out.append(_item("emails", h, shown, fail=fail))
    return out


def sample_teams(pg: Any, n: int, seed: str) -> list[dict]:
    rows = draw(pg, "biz.teams_messages", "handle, chat, chat_topic, chat_type, sender, author, created_at, said, members, records, "
                "customers, suppliers, message_type", "coalesce(excluded, false) = false AND (records <> '{}' OR customers <> '{}' OR suppliers <> '{}')",
                n, seed)
    out = []
    for h, chat, topic, ctype, sender, author, at, said, members, recs, cust, supp, mtype in rows:
        fail = None
        if not (chat or "").strip():
            fail = ("other", "no chat")
        elif mtype == "message" and not (sender or author or "").strip():
            fail = ("author_wrong", "no sender")
        elif _stamp(at) is None:
            fail = ("other", "no time")
        elif not (said or "").strip():
            fail = ("empty_text", "no text")
        shown = (f"kind: {mtype}\nchat: {topic or '(no topic)'} ({ctype}); members: {_clip(members, 300)}\nsender: {sender}\nauthor: {author}\n"
                 f"time: {at}\nattributed customers: {cust}; suppliers: {supp}; records: {labels(pg, recs or [])}\ntext: {_clip(said, 1500)}")
        out.append(_item("teams", h, shown, handle=h, fail=fail))
    return out


def _confirmed_file_records(pg: Any, handle: str, name: Any, path: Any,
                            recs: Sequence[str]) -> list[str]:
    """The subset of ``recs`` for which the app actually shows this file as attached evidence
    (``operating.record_evidence``: excluding system/instrument artifacts and unconfirmed
    mentions that record pages and ``/api/files?record=...`` already hide)."""
    from operating import record_evidence as rev
    if not (name or "").strip():
        return list(recs)
    if rev.is_system_artifact(name, path) or rev.is_non_business_artifact(name, path):
        return []
    confirmed: list[str] = []
    for rh in list(recs)[:5]:
        root = rev.root_of_row(pg, rh)
        if root is None:
            continue
        verdict = rev.assess(pg, root, [{"citation": handle}]).get(handle)
        if verdict is not None and verdict.shown == rev.EVIDENCE:
            confirmed.append(rh)
    return confirmed


def sample_files(pg: Any, n: int, seed: str) -> list[dict]:
    half = max(n // 2, 1)
    out = []
    sp_pool = draw(pg, "biz.sharepoint_files",
                   "handle, name, path, mime_type, size, modified_at, content_status, records, customers, suppliers",
                   "coalesce(excluded, false) = false AND records <> '{}'", max(half * 8, 40), seed)
    for h, name, path, mime, size, at, status, recs, cust, supp in sp_pool:
        if len(out) >= half:
            break
        fail = ("not_a_business_document", "no file name") if not (name or "").strip() else None
        if fail is None:
            attached = _confirmed_file_records(pg, h, name, path, recs or [])
            if not attached:
                continue
        else:
            attached = list(recs or [])
        rec_labels = _record_labels_with_context(pg, attached)
        hints = [tok for lab in rec_labels for tok in re.findall(r"[A-Za-z0-9-]{4,}", lab)]
        excerpt = _file_excerpt(pg, h, hints, source="sharepoint") if status == "captured" else ""
        excerpt_line = f"\ncaptured text excerpt: {excerpt}" if excerpt else ""
        shown = (f"SharePoint file: {name}\npath: {path}\ntype: {mime}; size: {size}; modified: {at}; text read: {status}\n"
                 f"attached to: {rec_labels}; customers {_party_labels(pg, cust or [])}; "
                 f"suppliers {_party_labels(pg, supp or [])}{excerpt_line}")
        out.append(_item("files", h, shown, handle=h, fail=fail))
    want_att = n - len(out)
    att_pool = draw(pg, "biz.attachments",
                    "handle, name, extension, content_type, size, message_ref, records, customers, suppliers",
                    "coalesce(excluded, false) = false AND records <> '{}'", max(want_att * 4, 20), seed)
    for h, name, ext, ctype, size, ref, recs, cust, supp in att_pool:
        if len(out) >= n:
            break
        fail = ("not_a_business_document", "no file name") if not (name or "").strip() else None
        if fail is None:
            attached = _confirmed_file_records(pg, h, name, None, recs or [])
            if not attached:
                continue
        else:
            attached = list(recs or [])
        rec_labels = _record_labels_with_context(pg, attached)
        hints = [tok for lab in rec_labels for tok in re.findall(r"[A-Za-z0-9-]{4,}", lab)]
        excerpt = _file_excerpt(pg, h, hints, source="attachment")
        excerpt_line = f"\ncaptured text excerpt: {excerpt}" if excerpt else ""
        shown = (f"Mail attachment: {name}\ntype: {ctype or ext}; size: {size}\nattached to: {rec_labels}; "
                 f"customers {_party_labels(pg, cust or [])}; suppliers {_party_labels(pg, supp or [])}{excerpt_line}")
        out.append(_item("files", h, shown, handle=h, fail=fail))
    return out


def sample_calendar(pg: Any, n: int, seed: str, now: Optional[dt.datetime] = None) -> list[dict]:
    from operating import calendar_filter as cf
    now = now or dt.datetime.now(dt.timezone.utc)
    pool = max(n * 4, 40)
    rows = pg.execute(
        "SELECT handle, subject, organizer, attendees, location, start_at, end_at, is_all_day, is_online, mailbox, records, customers, suppliers "
        "FROM biz.meetings WHERE start_at > %s AND start_at < %s AND NOT coalesce(is_cancelled, false) AND NOT coalesce(excluded, false) "
        "ORDER BY md5(coalesce(handle, '') || %s) LIMIT %s", (now, now + dt.timedelta(days=30), seed, pool)).fetchall()
    out = []
    for h, subj, org, att, loc, start, end, allday, online, box, recs, cust, supp in rows:
        if len(out) >= n:
            break
        fail = None
        if end is not None and end < start:
            fail = ("time_wrong", "ends before it starts")
        elif not (subj or "").strip():
            fail = ("not_business", "no subject")
        elif not att and not (org or "").strip():
            fail = ("attendees_wrong", "no organizer and no attendees")
        if fail is None and not cf.is_business_meeting(
            subj, organizer=org, attendees=att, is_all_day=bool(allday),
            is_online=bool(online), location=loc, records=recs, customers=cust, suppliers=supp,
        ):
            continue
        clean_loc = cf.clean_location(loc)
        shown = (f"subject: {subj}\norganizer: {org}\nattendees: {_clip(att, 600)}\nstarts: {start}; ends: {end}; all day: {allday}; "
                 f"online: {online}; location: {clean_loc}\ncalendar of: {box}\nattributed records: {labels(pg, recs or [])}; "
                 f"customers {cust}; suppliers {supp}")
        out.append(_item("calendar", h, shown, fail=fail))
    return out


SAMPLERS: dict[str, Callable[..., list[dict]]] = {
    "links": sample_links, "emails": sample_emails, "teams": sample_teams, "files": sample_files, "calendar": sample_calendar}


# ---- records: the rule check (model-free) --------------------------------------------------

RAW_ID = re.compile(r"^(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|\{.*\}|\[.*\]|[a-z_]+://\S*|null|none|undefined|nan)$", re.I)
AMOUNT_KEY = re.compile(r"(^|_)(total|amount|cost|price|quantity|qty|balance)(_|$)", re.I)


def record_problems(label: Any, record_date: Any, fields: Any, today: dt.date) -> list[tuple[str, str]]:
    """What is wrong with one record as its page would show it: (reason, detail) pairs."""
    bad: list[tuple[str, str]] = []
    text = (label or "").strip() if isinstance(label, str) else ""
    if not text:
        bad.append(("label_missing", "no label to show"))
    elif RAW_ID.match(text):
        bad.append(("label_is_a_raw_id", text[:60]))
    if record_date not in (None, ""):
        try:
            d = dt.date.fromisoformat(str(record_date)[:10])
            if d.year < 1990 or d > today + dt.timedelta(days=366 * 2):
                bad.append(("date_implausible", str(record_date)[:30]))
        except ValueError:
            bad.append(("date_unparseable", str(record_date)[:30]))
    if not isinstance(fields, Mapping) or not any(v not in (None, "") for v in fields.values()):
        bad.append(("no_fields", "no field has a value"))
    else:
        for k, v in fields.items():
            if AMOUNT_KEY.search(k) and isinstance(v, (int, float)) and not isinstance(v, bool) and v < 0:
                bad.append(("negative_amount", f"{k} = {v}"))
                break
            if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
                bad.append(("bad_number", k))
                break
    return bad


def check_records(pg: Any, seed: str, per_type: int = RECORDS_PER_TYPE, today: Optional[dt.date] = None) -> dict[str, Any]:
    from operating.pg.generic_records import fallback_record_label
    today = today or dt.date.today()
    per: dict[str, dict] = {}
    failures: list[dict] = []
    for t in RECORD_TYPES:
        rows = pg.execute("SELECT record_id, label, record_date, fields, handle FROM biz.records WHERE type = %s AND biz "
                          "ORDER BY md5(record_id || %s) LIMIT %s", (t, seed, per_type)).fetchall()
        ok = 0
        for rid, label, rdate, fields, handle in rows:
            shown_label = label or fallback_record_label(t, label, fields)
            bad = record_problems(shown_label, rdate, fields, today)
            ok += not bad
            for reason, why in bad:
                failures.append({"type": "records", "record_type": t, "key": rid, "shown": f"{t} {shown_label}", "reason": reason, "why": why})
        per[t] = {"n": len(rows), "ok": ok, "pct": round(100.0 * ok / len(rows), 1) if rows else None}
    return {"by_record_type": per, "failures": failures,
            "n": sum(p["n"] for p in per.values()), "ok": sum(p["ok"] for p in per.values())}


# ---- judging -------------------------------------------------------------------------------

def judge(items: Sequence[dict], kind: str, spend: jd.Spend, ask: Callable[..., Optional[dict]] = jd.verdict) -> list[dict]:
    """Each item with its ``verdict``: ok True/False, reason, why; or ``unjudged`` (the item's
    own rule failure stands, and an item the judge could not answer is neither pass nor fail)."""
    out = []
    for it in items:
        row = dict(it)
        if it["fail"]:
            row["verdict"] = {"ok": False, **it["fail"], "by": "rule"}
        else:
            v = ask(system_for(kind), it["shown"], spend, f"trust.{kind}")
            ok = v.get("ok") if isinstance(v, dict) else None
            if isinstance(ok, bool):
                reason = v.get("reason")
                row["verdict"] = {"ok": ok, "reason": reason if reason in REASONS[kind] else "other",
                                  "why": str(v.get("why") or "")[:200], "by": "judge"}
            else:
                row["verdict"] = {"ok": None, "by": "judge", "reason": "unjudged" if v is None else "too_thin"}
        out.append(row)
    return out


def open_paths(items: Sequence[dict]) -> list[dict]:
    """The walk's ``gets`` that read each item's source the way the app opens it."""
    return [{"id": f"trust:{it['type']}:{it['key']}", "path": f"/api/source?handle={quote(it['handle'], safe='')}"}
            for it in items if it.get("handle")]


def apply_opens(rows: list[dict], walked: Optional[Mapping[str, Any]]) -> None:
    """Fold the walk's source reads into the verdicts: a source that does not open fails the item
    (``does_not_open``); with no walk the item says ``opens_unchecked``."""
    got = {g["id"]: g for g in (walked or {}).get("gets", ())}
    for r in rows:
        if not r.get("handle"):
            continue
        g = got.get(f"trust:{r['type']}:{r['key']}")
        if g is None:
            r["opens"] = "unchecked"
            continue
        status = g.get("status")
        if isinstance(status, str) and status.startswith("not_read"):
            r["opens"] = "unchecked"      # the walk left it unread (the box was busy): never a pass or a fail
            continue
        r["opens"] = "yes" if status == 200 else "no"
        if status != 200 and r["verdict"].get("ok") is not False:
            r["verdict"] = {"ok": False, "reason": "does_not_open", "why": f"source read answered {status}", "by": "walk"}


# ---- the table -----------------------------------------------------------------------------

def block(rows: Sequence[Mapping[str, Any]], *, failures: Optional[Sequence[Mapping[str, Any]]] = None) -> dict[str, Any]:
    """n (judged), ok, precision %, unjudged, the top reasons each with a count and an example."""
    judged = [r for r in rows if r["verdict"].get("ok") is not None]
    ok = sum(1 for r in judged if r["verdict"]["ok"])
    bad = [r for r in judged if not r["verdict"]["ok"]]
    why = collections.defaultdict(list)
    for r in bad:
        why[r["verdict"]["reason"]].append(r)
    reasons = [{"reason": k, "count": len(v), "example": {"item": _clip(v[0]["shown"], 160).replace("\n", " | "),
                                                          "why": v[0]["verdict"].get("why", "")}}
               for k, v in sorted(why.items(), key=lambda kv: -len(kv[1]))[:3]]
    return {"n": len(judged), "ok": ok, "pct": round(100.0 * ok / len(judged), 1) if judged else None,
            "unjudged": len(rows) - len(judged), "reasons": reasons,
            "opens_unchecked": sum(1 for r in rows if r.get("opens") == "unchecked")}


def records_block(res: Mapping[str, Any]) -> dict[str, Any]:
    n, ok = res["n"], res["ok"]
    by = collections.defaultdict(list)
    for f in res["failures"]:
        by[f["reason"]].append(f)
    # a record with two problems counts once as a failure; the reasons count every problem
    failing = len({f["key"] for f in res["failures"]})
    reasons = [{"reason": k, "count": len(v), "example": {"item": f"{v[0]['shown']} ({v[0]['record_type']})", "why": v[0]["why"]}}
               for k, v in sorted(by.items(), key=lambda kv: -len(kv[1]))[:3]]
    return {"n": n, "ok": n - failing, "pct": round(100.0 * (n - failing) / n, 1) if n else None, "unjudged": 0,
            "reasons": reasons, "by_record_type": res["by_record_type"]}


def run(pg: Any, seed: str, spend: jd.Spend, *, sizes: Mapping[str, int] = SIZES, ask: Callable[..., Optional[dict]] = jd.verdict,
        only: Optional[set[str]] = None) -> dict[str, Any]:
    """Sample and judge every sampled type. Returns {"types": {kind: block}, "rows": {kind: [...]},
    "failed": {kind: reason}}; a type whose sampling raised is in ``failed`` (said, not scored)."""
    types: dict[str, Any] = {}
    rows: dict[str, list] = {}
    failed: dict[str, str] = {}
    only = only if only is not None else set(SAMPLERS) | {"records"}
    if "records" in only:
        try:
            res = check_records(pg, seed)
            types["records"] = records_block(res)
            rows["records"] = res["failures"]
        except Exception as exc:  # noqa: BLE001 - the failure is the finding
            failed["records"] = f"{type(exc).__name__}: {exc}"[:200]
    for kind, fn in SAMPLERS.items():
        if kind not in only:
            continue
        try:
            items = fn(pg, sizes[kind], seed)
        except Exception as exc:  # noqa: BLE001
            failed[kind] = f"{type(exc).__name__}: {exc}"[:200]
            continue
        if not items:
            failed[kind] = "the sample was empty"
            continue
        rows[kind] = judge(items, kind, spend, ask)
    return {"types": types, "rows": rows, "failed": failed}


def finish(result: dict[str, Any], walked: Optional[Mapping[str, Any]]) -> None:
    """After the walk read the sources: fold the opens in and block every judged type."""
    for kind, rs in result["rows"].items():
        if kind == "records":
            continue
        apply_opens(rs, walked)
        result["types"][kind] = block(rs)


# ---- the scoreboard ------------------------------------------------------------------------

def from_numbers(path: Path, now: dt.datetime) -> tuple[Optional[dict], Optional[str]]:
    """The number check's last status as the insights block: matches over every figure checked
    (a figure that could not be read counts as not right), the mismatches as the reasons."""
    try:
        d = json.loads(path.read_text())
        checked = dt.datetime.fromisoformat(str(d["checked_at"]))
        results = d["results"]
    except (OSError, ValueError, KeyError, TypeError):
        return None, "the number check has no readable status"
    if checked.tzinfo is None:
        checked = checked.replace(tzinfo=dt.timezone.utc)
    if now - checked > dt.timedelta(hours=NUMBERS_STALE_HOURS):
        return None, f"the number check last ran {checked.isoformat()[:16]}"
    bad = [r for r in results if r.get("status") != "match"]
    by = collections.defaultdict(list)
    for r in bad:
        by[r.get("status")].append(r)
    reasons = [{"reason": k, "count": len(v), "example": {"item": str(v[0].get("label")),
                                                          "why": f"page {v[0].get('page')} vs database {v[0].get('truth')}"
                                                                 + (f" ({v[0].get('detail')})" if v[0].get("detail") else "")[:160]}}
               for k, v in sorted(by.items(), key=lambda kv: -len(kv[1]))[:3]]
    n = len(results)
    return {"n": n, "ok": n - len(bad), "pct": round(100.0 * (n - len(bad)) / n, 1) if n else None, "unjudged": 0,
            "reasons": reasons, "checked_at": checked.isoformat()}, None


def needs_reasons(res: Optional[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Why the night's Needs-you items failed the judge (the first thing the judge said was wrong,
    in the app's words), with a count and an example each, from the full ``needs`` result."""
    words = {"real_ask": "not a real ask", "right_owner": "belongs to someone else", "still_open": "already done or answered",
             "action_sensible": "next step does not fit"}
    by: dict[str, list] = collections.defaultdict(list)
    for p in ((res or {}).get("people") or {}).values():
        for i in ((p.get("precision") or {}).get("items") or ()):
            v = i.get("verdict")
            if not v:
                continue
            for key in ("real_ask", "right_owner", "still_open", "action_sensible"):
                if v.get(key) is False:
                    by[words[key]].append(i)
                    break
    return [{"reason": k, "count": len(v), "example": {"item": _clip(v[0].get("title"), 120), "why": str(v[0]["verdict"].get("why") or "")}}
            for k, v in sorted(by.items(), key=lambda kv: -len(kv[1]))[:3]]


def assemble(record: Mapping[str, Any], sampled: Mapping[str, Any], numbers: Optional[dict],
             needs_full: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """The night's table: one block per information type, from this module's samples and from the
    night's Ask, Needs-you and number-check results. A type not measured tonight is absent (the
    table says so); nothing is filled in."""
    t: dict[str, Any] = dict(sampled)
    a = record.get("ask")
    if a and a.get("pct") is not None:
        t["ask"] = {"n": a.get("n"), "ok": a.get("ok"), "pct": a.get("pct"), "unjudged": a.get("unanswered", 0),
                    "reasons": [{"reason": k, "count": v, "example": {}} for k, v in list((a.get("misses") or {}).items())[:3]]}
        if a.get("sources_open_pct") is not None and a.get("sources_n"):
            t["ask_sources"] = {"n": a["sources_n"], "ok": round(a["sources_n"] * a["sources_open_pct"] / 100), "pct": a["sources_open_pct"],
                                "unjudged": 0, "reasons": []}
    p = ((record.get("needs") or {}).get("all") or {}).get("precision") or {}
    if p.get("pct") is not None:
        t["assist"] = {"n": p["n"], "ok": round(p["n"] * p["pct"] / 100), "pct": p["pct"], "unjudged": 0,
                       "reasons": needs_reasons(needs_full)}
    if numbers:
        t["insights"] = numbers
    return t


def regressions(history: Sequence[Mapping[str, Any]], record: Mapping[str, Any], measured: Sequence[str],
                nights: int = 7) -> list[dict[str, Any]]:
    """A type that fell below its last-7-night mean by more than its noise (``core.regressions``),
    or sits below ``FLOOR``; a type that could not be measured tonight is ``unmeasured``."""
    out = core.regressions(history, record, metrics=[(f"trust.{k}.pct", MIN_N.get(k, 5)) for k in measured], nights=nights,
                           floor=NOISE_FLOOR)
    have = {r["metric"] for r in out}
    for k in measured:
        b = (record.get("trust") or {}).get(k) or {}
        pct, n = b.get("pct"), b.get("n")
        if pct is not None and (n or 0) >= MIN_N.get(k, 5) and pct < FLOOR and f"trust.{k}.pct" not in have:
            out.append({"metric": f"trust.{k}.pct", "tonight": pct, "baseline": FLOOR, "floor": True, "n": n, "nights": 0})
    return out


def table(day: str, trust: Mapping[str, Any], failed: Mapping[str, str], regs: Sequence[Mapping[str, Any]]) -> str:
    fell = {r["metric"].split(".")[1] for r in regs if not r.get("unmeasured")}
    lines = [f"# Trust scoreboard {day}", "", "| Information | n | precision | top failure reasons (count, example) |", "|---|---|---|---|"]
    for k in ORDER:
        b = trust.get(k)
        if not b:
            lines.append(f"| {NAMES[k]} | 0 | not measured | {failed.get(k, 'not run tonight')} |")
            continue
        rs = "; ".join(f"{r['reason']} x{r['count']}" + (f" (e.g. {r['example'].get('item')}: {r['example'].get('why')})" if r["example"].get("item") else "")
                       for r in b.get("reasons", ())) or "none"
        pct = "n/a" if b.get("pct") is None else f"{b['pct']}%" + (" ALARM" if k in fell else "")
        lines.append(f"| {NAMES[k]} | {b.get('n')} | {pct} | {rs.replace('|', '/')} |")
    return "\n".join(lines) + "\n"


def summary(trust: Mapping[str, Any], failed: Mapping[str, str]) -> str:
    """A few plain sentences for the owner: the worst first, what is unmeasured."""
    got = sorted(((b["pct"], k, b) for k, b in trust.items() if b.get("pct") is not None), key=lambda x: x[0])
    if not got:
        return "Nothing was measured tonight."
    bits = [f"{NAMES[k]}: {pct:g}% of {b.get('n')} checked right" + (f"; mostly {b['reasons'][0]['reason'].replace('_', ' ')}" if b.get("reasons") and pct < 100 else "")
            for pct, k, b in got]
    miss = [NAMES[k] for k in ORDER if k not in trust]
    txt = "Trust scoreboard, worst first. " + ". ".join(bits) + "."
    if miss:
        txt += " Not measured tonight: " + ", ".join(miss) + "."
    return txt
