"""The app's briefs (``operating.briefs``): a meeting prep brief per calendar event, meeting,
customer or supplier, the upcoming meetings to prepare, and the weekly review, each read
as the signed-in reader (their own tool calls, their own trimmed alert list, their
markings) on the read worker. No model call; an optional summary is a question for the
answer path (``/api/ask``) with its claim checks, never written here."""

from __future__ import annotations

from datetime import date, timedelta
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional
from urllib.parse import quote

from operating import briefs as br
from operating import card_actions as ca

from . import models as m
from .auth import Reader
from .errors import UserFacing

from .page_core import (
    ENRICH_PRIORITY,
    clean_enum,
    clean_location,
    clean_money_amount,
    clean_person,
    clean_subject,
    clean_text,
    fix_po_prefix,
)

BRIEF_TIMEOUT_SECONDS = 90
UPCOMING_CACHE_FRESH_SECONDS = 60.0
UPCOMING_CACHE_STALE_SECONDS = 1800.0
UPCOMING_PG_TIMEOUT_MS = 5000
_CALENDAR_AUTO_RESPONSE_RE = re.compile(
    r"^(?:(?:re|fw|fwd)\s*:\s*)*(?:accepted|declined|tentative|cancell?ed|invitation|new\s+time\s+proposed)\s*:",
    re.IGNORECASE,
)
_QUOTED_CALENDAR_RSVP_RE = re.compile(
    r'wrote\s+"(?:(?:re|fw|fwd)\s*:\s*)*(?:accepted|declined|tentative|cancell?ed|invitation|new\s+time\s+proposed)\s*:',
    re.IGNORECASE,
)
_WHY_SENDER_SUBJECT_RE = re.compile(r'^\s*([^"]+?)\s+wrote\s+"([^"]*)"', re.IGNORECASE)
_COS_SYSTEM_BRIEF_RE = re.compile(
    r"(?:cos@petrasoap\.com|\b(?:staging|gha\s+dispatch|github\s+actions?|email[- ]relay|"
    r"merge[- ]class|health\s+check|status\s+report|stale\s+views?|storage[- ]finalize|"
    r"work[- ]routing|ci\s+red|uat\s+loop\s+failed)\b)",
    re.IGNORECASE,
)
_AUTO_RECEIPT_OR_BOT_SENDER_RE = re.compile(
    r"(?:^(?:\*)?(?:quickbooks|billing-noreply|statements?|noreply|no-reply|do-not-reply|"
    r"order-confirmation|shipmentconfirmation|report-phishing)@"
    r"|@notifications?\.|@notification\.intuit\.com$)",
    re.IGNORECASE,
)
_AUTO_RECEIPT_SUBJECT_RE = re.compile(
    r"(?:^\s*\[request\s+received\]|\(custom\s+statement\s+print\)|^report#[a-z0-9_-]+"
    r"|^(?:re:\s*)?(?:automatic\s+reply|auto-?reply|out\s+of\s+office)\b"
    r"|\bshared\s+[\"'][^\"']+[\"']\s+with\s+you\b"
    r"|^advance\s+ship\s+notification\s+for\b"
    r"|^your\s+order\s*#?\s*[a-z0-9-]+\s+has\s+been\s+placed\b"
    r"|^order\s+confirmation\s+for\b"
    r"|\bmorning\s+headcount\s+logged\b)",
    re.IGNORECASE,
)


def _extract_reply_sender_subject(why: str) -> tuple[str, str]:
    """Parse ``<sender> wrote "<subject>" ...`` from a ``needs_my_reply`` alert sentence."""
    match = _WHY_SENDER_SUBJECT_RE.match(str(why or ""))
    if not match:
        return "", ""
    return match.group(1).strip(), match.group(2).strip()


def _is_reply_noise(text: Any = "", *, sender: Any = "", subject: Any = "") -> bool:
    """True for calendar auto-responses (Accepted/Declined/Tentative/Canceled/Invitation),
    automated billing/statement/ticket-receipt notices, or Chief-of-Staff / staging / GHA
    relay notices."""
    s_sender = str(sender or "").strip().lower()
    s_subject = str(subject or "").strip()
    s_text = str(text or "").strip()
    if not s_sender and not s_subject and s_text:
        parsed_sender, parsed_subject = _extract_reply_sender_subject(s_text)
        s_sender = parsed_sender.lower()
        s_subject = parsed_subject
    if s_subject and _CALENDAR_AUTO_RESPONSE_RE.match(s_subject):
        return True
    if s_text and (_CALENDAR_AUTO_RESPONSE_RE.match(s_text) or _QUOTED_CALENDAR_RSVP_RE.search(s_text)):
        return True
    if s_sender and _AUTO_RECEIPT_OR_BOT_SENDER_RE.search(s_sender):
        return True
    if s_subject and _AUTO_RECEIPT_SUBJECT_RE.search(s_subject):
        return True
    if s_text and _AUTO_RECEIPT_SUBJECT_RE.search(s_text):
        return True
    if s_sender == "cos@petrasoap.com":
        return True
    combined = " ".join(x for x in (s_sender, s_subject, s_text) if x)
    if "cos@petrasoap.com" in combined.lower():
        return True
    if _COS_SYSTEM_BRIEF_RE.search(combined) and (
        not s_sender or "@petrasoap.com" in s_sender or "staging" in combined.lower()
    ):
        return True
    return False
# The weekly review is read whole (owner 11-23, no limit on what a page reads): no time
# budget cuts it, so a finished week is always kept for its reader (``WeeklyArchive``) and
# every later visit is the archive row. It was cut at 45 s (a visit) and 300 s (the read-ahead),
# a cut page was never kept, and the page took 53-60 s on every visit.


def _slim_source(source: m.Source) -> m.Source:
    """Omit redundant default ``/source?handle=...`` URL when ``handle`` is present:
    ``SourceChip`` computes ``sourceHref(source.handle)`` directly, while external URLs
    and ``&field=`` links are preserved verbatim."""
    url = source.open_url
    if source.handle and url and url.startswith("/source?handle=") and "&" not in url:
        return source.model_copy(update={"open_url": None})
    return source


def enrich_brief_links(brief: m.Brief, backend: Any, reader: Any = None) -> m.Brief:
    """Attach direct BC/Portal/Outlook/Teams/SharePoint links via ``portal_ids`` + ``source_links``."""
    from .ask_evidence import fill_portal_ids, link_reader_for
    from .portal_ids import finder as portal_ids_finder
    from .source_links import resolve_external_links_batch
    asked: dict[str, dict[str, Any]] = {}
    for s, obj in [*((x, brief.subject) for x in brief.subject_sources), *((x, r.object) for sec in brief.sections for r in sec.rows for x in r.sources), *((x, None) for sec in brief.sections for f in sec.figures for x in f.sources)]:
        if s.handle and not (s.open_url or "").startswith("https://") and s.handle not in asked:
            tok = ((obj.label if obj else s.label) or "").split()[-1:] or [""]
            asked[s.handle] = {"handle": s.handle, "record_type": obj.type if obj else None, "number": tok[0] if any(c.isdigit() for c in tok[0]) else None, "_fields": dict(s.fields or {})}
    if not asked: return brief
    items = list(asked.values())
    try:
        fill_portal_ids(items, portal_ids_finder(backend))
        links = resolve_external_links_batch([{"handle": a["handle"], "fields": a["_fields"], "record_type": a["record_type"], "number": a["number"]} for a in items], state_dir=getattr(backend, "state_dir", None), reader=link_reader_for(backend, reader) if reader is not None else None)
    except Exception: return brief  # noqa: BLE001 - brief still serves with in-app source drawers
    if not links: return brief
    _up = lambda ss: [s.model_copy(update={"open_url": links[s.handle][0]}) if s.handle in links and links[s.handle][0] and (not s.open_url or (s.open_url.startswith("/source?handle=") and "&" not in s.open_url)) else s for s in ss]
    return brief.model_copy(update={"subject_sources": _up(brief.subject_sources), "sections": [sec.model_copy(update={"rows": [r.model_copy(update={"sources": _up(r.sources)}) for r in sec.rows], "figures": [f.model_copy(update={"sources": _up(f.sources)}) for f in sec.figures]}) for sec in brief.sections]})


def _sources(raw: Any) -> list[m.Source]:
    from .backend import suggestion_source
    out = []
    for item in raw or ():
        source = suggestion_source(item)
        if source is not None:
            out.append(_slim_source(source))
    return out


def _ref(object_id: Optional[str], label: Optional[str] = None) -> Optional[m.ObjectRef]:
    from .backend import object_url
    if not isinstance(object_id, str) or not object_id:
        return None
    kind = br.type_of(object_id)
    fallback = clean_enum(kind, "object_type") or kind
    clean_lbl = clean_subject(label, fallback=fallback, max_len=200) if label else fallback
    return m.ObjectRef(object_id=object_id, type=kind, label=clean_lbl,
                       open_url=object_url(kind, object_id))


def brief_url(object_id: str) -> str:
    return f"/meetings/brief/{quote(br.type_of(object_id), safe='')}/{quote(object_id, safe='')}"


LATE_ROWS = 100   # the late list's page; the rest open from the section's link (Home's Late list)


def late_from_home(brief: m.Brief, late: Any) -> m.Brief:
    """The review's "Late purchase orders (open now)" as Home's Late list counts them (the
    same reader-scoped read, ``late_list``): the review's own section read another alert
    store and said nothing while Home listed late orders. ``late`` failing leaves the
    section as the review had it."""
    try:
        got = late()
    except Exception:  # noqa: BLE001 - the section keeps what the review read
        return brief
    if getattr(got, "reading", False):
        # Home's first read for this reader is still going on: its empty list is no
        # finding, so the section never says "nothing late" (or a 0) meanwhile
        section = m.BriefSection(
            key="late_pos", title="Late purchase orders (open now)", state="unread",
            note="Still reading the late purchase orders; open the review again in a moment.")
        sections = [section if s.key == "late_pos" else s for s in brief.sections]
        if not any(s.key == "late_pos" for s in brief.sections):
            sections.insert(1, section)
        return brief.model_copy(update={"sections": sections})
    from . import page_sql
    rows = []
    for po in got.items:
        live_days = page_sql._purchase_order_live_days_late(
            {"status": "open", "verdict": "late", "requested_date": po.due_date,
             "days_late": po.days_late},
        )
        eff_days = live_days if isinstance(live_days, int) and live_days > 0 else po.days_late
        days_word = "1 day late" if eff_days == 1 else f"{eff_days} days late"
        bits = [clean_text(po.supplier) if po.supplier else "",
                days_word if eff_days else "",
                f"expected {po.due_date}" if po.due_date else ""]
        po_label = clean_text(fix_po_prefix("PO", po.label)) or po.label
        rows.append(m.BriefRow(
            label=po_label, detail=", ".join(b for b in bits if b) or None, date=po.due_date,
            amount=po.amount,
            object=m.ObjectRef(object_id=po.object_id, type=po.object_id.split(":", 1)[0],
                               label=po_label, open_url=po.open_url),
            sources=po.sources))
    section = m.BriefSection(
        key="late_pos", title="Late purchase orders (open now)",
        state="shown" if rows else "empty", rows=rows, more=max(0, got.total - len(rows)),
        more_href="/late",
        note=" ".join(x for x in ("The same list as Home's Late, longest late first.",
                                  got.dating.words if got.dating else "") if x),
        figures=[m.BriefFigure(label="Late purchase orders", value=str(got.total),
                               unit="records")] if got.total else [])
    sections = [section if s.key == "late_pos" else s for s in brief.sections]
    if not any(s.key == "late_pos" for s in brief.sections):
        sections.insert(1, section)
    return brief.model_copy(update={"sections": sections})


_AGED_BUCKET_RE = re.compile(
    r"^aged\s+(receivable|payable)\s*\(([^)]+)\)$", re.IGNORECASE
)
_STATUS_BIT_RE = re.compile(r"\bstatus\s+(open|closed|draft|unknown|active)\b", re.IGNORECASE)
_ORGANISED_BY_GROUP_RE = re.compile(
    r"^Organised by\s+[^@\s]+@group\.calendar\.google\.com$", re.IGNORECASE
)


def _clean_brief_row_label(raw: Any) -> str:
    text = clean_text(raw, strip_email_noise=False)
    if text == "PO PurchaseOrder":
        return "Purchase order"
    if text == "Order SalesOrder":
        return "Sales order"
    if text.startswith(("Mail: ", "Meeting: ", "Teams: ")):
        prefix, _, rest = text.partition(": ")
        cleaned_rest = clean_subject(rest, fallback="(no subject)" if prefix != "Teams" else "Teams chat", max_len=200)
        return f"{prefix}: {cleaned_rest}"
    text = re.sub(r"^(Decision|Action item|Issue|Note)\s+\(other\):\s*", r"\1: ", text)
    return text or "Item"


def _clean_brief_row_detail(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if _ORGANISED_BY_GROUP_RE.match(text):
        return "Organised by shared calendar"
    aged = _AGED_BUCKET_RE.match(text)
    if aged:
        side = aged.group(1).lower()
        bucket = clean_enum(aged.group(2), "aging_bucket") or aged.group(2)
        return f"Aged {side} ({bucket})"
    text = _STATUS_BIT_RE.sub(lambda m_: clean_enum(m_.group(1), "status") or m_.group(1), text)
    cleaned = clean_text(text, max_len=300, strip_email_noise=True)
    return cleaned or None


def brief_model(raw: Mapping[str, Any]) -> m.Brief:
    sections = []
    for s in raw.get("sections") or ():
        rows = []
        for r in s.get("rows") or ():
            amt = None
            if r.get("amount"):
                a = dict(r["amount"])
                cleaned_amt = clean_money_amount(a.get("amount"))
                if cleaned_amt is not None:
                    a["amount"] = cleaned_amt
                amt = m.Money(**a)
            who = r.get("who")
            who_clean = "Your note" if who == "Your note" else clean_person(who)
            rows.append(m.BriefRow(
                label=_clean_brief_row_label(r["label"]),
                detail=_clean_brief_row_detail(r.get("detail")),
                date=r.get("date"),
                who=who_clean,
                amount=amt,
                object=_ref(r.get("object_id"), None),
                sources=_sources(r.get("sources")),
            ))
        figures = [m.BriefFigure(**{**f, "sources": _sources(f.get("sources"))})
                   for f in s.get("figures") or ()]
        note = clean_text(s.get("note")) if s.get("note") else None
        sections.append(m.BriefSection(key=s["key"], title=clean_text(s["title"]) or s["title"],
                                       state=s["state"], note=note or None, rows=rows,
                                       more=s.get("more", 0), figures=figures))
    subject = raw.get("subject") or {}
    clean_title = clean_subject(raw.get("title") or "", fallback="", max_len=200)
    subj_label = clean_subject(subject.get("label"), fallback=clean_title, max_len=200) if subject.get("label") else None
    question = None
    if raw.get("kind") == "meeting" and subj_label:
        question = (f"Prepare me for the meeting \"{subj_label}\": read everything about "
                    "its people and topics (earlier meetings' notes and transcripts, mail, Teams, "
                    "the records, my open work and my own notes) and tell me what I should know "
                    "and what I have to do.")
    elif raw.get("kind") == "weekly":
        question = f"Summarise the {(clean_title or 'weekly review').lower()}."
    gaps = [
        m.BriefGap(**{
            **g,
            **({"what": clean_text(g["what"])} if g.get("what") else {}),
            **({"reason": clean_text(g["reason"])} if g.get("reason") else {}),
        })
        for g in raw.get("gaps") or ()
    ]
    return m.Brief(kind=raw["kind"], title=clean_title,
                   subject=_ref(subject.get("object_id"), subj_label),
                   subject_sources=_sources(raw.get("subject_sources")),
                   when=raw.get("when"), as_of=raw["as_of"],
                   parties=[r for r in (_ref(p["object_id"], p.get("label"))
                                        for p in raw.get("parties") or ()) if r],
                   possible_parties=[r for r in (_ref(p["object_id"], p.get("label"))
                                                 for p in raw.get("possible_parties") or ())
                                     if r],
                   sections=sections, gaps=gaps,
                   basis=clean_text(raw.get("basis") or ""), summary_question=question,
                   stored_at=raw.get("stored_at"))


def _held(view: Any) -> frozenset[str] | None:
    grant = getattr(getattr(view, "access", None), "grant", None)
    if grant is None:
        return None
    with view._request():
        return grant()[1]


WEEKLY_FILE = "weekly-reviews.sqlite"
# how long each reader's week took to build here (seconds, the last ``WEEKLY_TIMES_KEPT``):
# the estimate the page shows while a first review is built (an archive read is not a build).
WEEKLY_TIMES_FILE = "weekly-build-seconds.json"
WEEKLY_TIMES_KEPT = 20


def _alerts(view: Any, *, resolved: bool = False,
            only: Optional[Iterable[str]] = None) -> Mapping[str, Any]:
    """The reader's alerts of the briefing's kinds; ``only``: of those, just these (a page
    that shows a few kinds never reads and decides the rest)."""
    from operating import briefing as bf
    if only is not None:
        wanted = set(only)
        kinds = [k for k in bf.EVENT_KINDS if k in wanted] or ["\x00none"]
        return view.gap_inbox(kinds=kinds, limit=bf.MAX_READ)
    if not resolved:
        return view.gap_inbox(kinds=list(bf.EVENT_KINDS), limit=bf.MAX_READ)
    try:
        out = view.gap_inbox(kinds=list(bf.EVENT_KINDS), limit=bf.MAX_READ,
                             states=["open", "acknowledged", "resolved"])
        return {**out, "with_resolved": True}
    except TypeError:   # a workspace without the states option: open alerts only
        return view.gap_inbox(kinds=list(bf.EVENT_KINDS), limit=bf.MAX_READ)


def _decide(view: Any) -> Any:
    """The reader's item decisions (``access.decide``), each call inside its request; a
    workspace without them decides nothing open (fail closed)."""
    decide = getattr(getattr(view, "access", None), "decide", None)
    if decide is None:
        return lambda handles: {h: {"reason": "undecided"} for h in handles}
    return decide


def meeting_brief_of(view: Any, object_id: str, who: Any = None, state_dir: Any = None,
                     *, store: Any = None, reader: Optional[str] = None,
                     refresh: bool = False) -> Optional[dict[str, Any]]:
    """The meeting brief as this reader reads it, whole (no time budget: Guardrail 1). With
    a ``store`` and the reader's key: the kept brief when the grant is the same and every
    source it shows still opens (``MeetingBriefStore``), else built now and kept.
    ``refresh``: built now whatever is kept. The brief carries ``kept`` (it came from the
    store) and ``kept_age`` (seconds)."""
    held = _held(view)
    if held is None:
        return None
    decide = _decide(view)
    grant = None
    if store is not None and reader:
        with view._request():
            grant = _grant_key(view, held)
        kept = store.get(reader, object_id, grant, decide) if grant and not refresh else None
        if kept is not None:
            from .meeting_briefs import age_seconds
            raw = with_carried_items(kept, held, who, state_dir)
            raw["kept"] = True
            raw["kept_age"] = age_seconds(kept.get("stored_at"))
            return raw
    alerts = _alerts(view)
    with view._request():
        brief = br.meeting_brief(view._call, held, alerts, object_id, decide=decide,
                                 people=_people(), budget_seconds=None)
    if store is not None and reader and grant:
        if (brief.get("budget") or {}).get("stopped") or not store.put(reader, object_id,
                                                                       grant, brief):
            import logging
            logging.getLogger("operator_api").info("meeting brief not kept")
    return with_carried_items(brief, held, who, state_dir)


def _viewer(who: Any, held: frozenset[str]) -> Any:
    """The signed-in reader as a follow-up viewer: their principals, address, markings."""
    from operating import meeting_followup as mf
    session = getattr(who, "session", None)
    principals = set(getattr(session, "principals", ()) or ())
    identities = {str(i).lower() for i in getattr(session, "identities", ()) or ()}
    principals |= {"employee:" + i for i in identities if "@" not in i}  # the subject's ids
    base = mf.Viewer.of(principals, held, getattr(who, "email", None))
    return mf.Viewer(base.oids, base.addresses | {i for i in identities if "@" in i},
                     base.held, base.owner)


def _follow_ups(state_dir: Any) -> Any:
    from operating import meeting_followup as mf
    state_dir = state_dir or os.environ.get("PLX_WORKBENCH_STATE_DIR")
    return mf.FollowUps(state_dir) if state_dir else None


def _follow_up_stamp(state_dir: Any) -> Optional[str]:
    """The follow-up store as it stands (each record file and its change time), so a new,
    changed or closed action item is a new upcoming-meetings page key; None without a
    store, ``"unreadable"`` when it cannot be listed (never a stale page for it)."""
    import hashlib
    store = _follow_ups(state_dir)
    if store is None:
        return None
    try:
        entries = sorted((p.name, p.stat().st_mtime_ns) for p in Path(store.dir).glob("*"))
    except OSError:
        return "unreadable"
    return hashlib.sha256(repr(entries).encode()).hexdigest()[:16]


def with_carried_items(brief: Any, held: frozenset[str], who: Any, state_dir: Any) -> Any:
    """The meeting brief with the open action items of the series' earlier meetings (meeting
    follow-ups the reader may see) in its "Last meeting" section."""
    if not isinstance(brief, dict) or brief.get("kind") != "meeting":
        return brief
    store = _follow_ups(state_dir)
    if store is None or who is None:
        return brief
    from operating import meeting_followup as mf
    meeting = {"title": (brief.get("subject") or {}).get("label") or brief.get("title"),
               "start": brief.get("when") or ""}
    rows = mf.carried_items(store, meeting, _viewer(who, held))
    for section in brief.get("sections") or ():
        if section.get("key") == "notes" and rows:
            section["rows"] = list(section.get("rows") or ()) + [
                {**r, "sources": list(r.get("sources") or ())} for r in rows]
            section["state"] = "shown"
            section["note"] = None
    return brief


def follow_up_of(view: Any, meeting_id: str, who: Any, state_dir: Any
                 ) -> Optional[dict[str, Any]]:
    from operating import meeting_followup as mf
    held, store = _held(view), _follow_ups(state_dir)
    if held is None or store is None:
        return None
    record = store.get(meeting_id)
    if record is None:
        return None
    with view._request():
        return mf.page(record, _viewer(who, held), view._call, held, decide=_decide(view))


def meeting_card_of(view: Any, card_id: str, who: Any, state_dir: Any
                    ) -> Optional[dict[str, Any]]:
    """The drafted message of a meeting action item (card id ``meeting:<item id>``), rebuilt
    now from a follow-up this reader may see (never from the request)."""
    from operating import meeting_followup as mf
    held, store = _held(view), _follow_ups(state_dir)
    if held is None or store is None or not card_id.startswith("meeting:"):
        return None
    viewer = _viewer(who, held)
    for record in store.all():
        if not mf.visible(record, viewer):
            continue
        for action in record.get("actions") or ():
            if "meeting:" + action["id"] != card_id:
                continue
            with view._request():
                work = mf.prepare(record["meeting"], action, view._call, held,
                                  decide=_decide(view))
            return work.get("card")
    return None


def action_items_of(view: Any, person: Optional[str], who: Any, state_dir: Any
                    ) -> Optional[list[dict[str, Any]]]:
    from operating import meeting_followup as mf
    held, store = _held(view), _follow_ups(state_dir)
    if held is None or store is None:
        return None
    return mf.my_items(store, _viewer(who, held), person)


WEEKLY_ARCHIVE_VERSION = "v3"


def _grant_key(view: Any, held: frozenset[str]) -> Optional[str]:
    """The reader's grant now (reader-scoped policy, owner-open, people exclusion rule
    stamp and held markings): a kept week is served only under the same one. None: never kept."""
    from . import weekly_cache
    return weekly_cache.grant_key(view, held, WEEKLY_ARCHIVE_VERSION)


def weekly_review_of(view: Any, week: Optional[date], *, archive: Any = None,
                     reader: Optional[str] = None, today: Optional[date] = None,
                     built: Any = None, alerts_cache: Any = None) -> Optional[dict[str, Any]]:
    """The weekly review as this reader reads it, whole (no time budget; ``built(seconds)``
    is told how long a build took, never an archive read); a finished week is
    kept in ``archive`` for ``reader`` and served from it while the grant is the same and
    every source it shows still opens for the reader."""
    held = _held(view)
    if held is None:
        return None
    today = today or date.today()
    start = br.week_of(week) if week else br.week_of(today) - timedelta(days=7)
    decide = _decide(view)
    grant = None
    if archive is not None and reader:
        with view._request():
            grant = _grant_key(view, held)
            kept = archive.get(reader, start, grant, decide) if grant else None
        if kept is not None:
            return kept
    import time
    began = time.monotonic()
    alerts = None
    alerts_key = None
    if alerts_cache is not None:
        from .backend import reader_key
        with view._request():
            alerts_key = reader_key(view, ("weekly_alerts_resolved",), watcher=False)
        if alerts_key is not None:
            cached = alerts_cache.get(alerts_key)
            if isinstance(cached, Mapping):
                alerts = cached
    if alerts is None:
        alerts = _alerts(view, resolved=True)
        if alerts_cache is not None and alerts_key is not None and isinstance(alerts, Mapping):
            if alerts.get("status") == "read":
                alerts_cache.put(alerts_key, alerts)
    kept = archive is not None and bool(reader) and grant is not None \
        and start + timedelta(days=7) <= today
    with view._request():
        raw = br.weekly_review(view._call, held, alerts, week=start, today=today,
                               decide=decide, people=_people(), budget_seconds=None)
    if built is not None:
        built(time.monotonic() - began)
    import logging
    log = logging.getLogger("operator_api")
    if archive is not None and reader and grant:
        if archive.put(reader, start, grant, raw, today):
            log.info("weekly review of %s kept", start.isoformat())
        elif kept:
            log.info("weekly review not kept: %s", "cut (%s)" % (raw.get("budget") or {}).get(
                "stopped") if (raw.get("budget") or {}).get("stopped") else "archive unwritable")
    elif archive is not None:
        log.info("weekly review not kept: %s", "no reader" if not reader else "no grant")
    return raw


def _people() -> Any:
    """The people exclusion the calendar and meeting briefs read with: the API's read-path
    guard (``feedback.address_guard``: the mail capture's directory attached, an outsider's
    address decided by the tenant's mail domains), as mail and search decide addresses.
    The passes' bare guard (``br.env_people``) decides no address at all, so every meeting
    naming anyone was dropped: the owner's Meetings page said "No meetings" over 81 events
    in the next two weeks (owner walk 11-17)."""
    from .feedback import address_guard
    return address_guard()


class _CachedFollowUps:
    """Single-request wrapper over ``FollowUps`` that runs ``store.all()`` (with live
    ``readmit`` exclusion re-checking) once per request instead of N*M times per meeting."""

    def __init__(self, records: list[dict[str, Any]]) -> None:
        self._records = records

    def all(self) -> list[dict[str, Any]]:
        return self._records


def _attach_open_items(raw: list[dict[str, Any]], who: Any, held: frozenset[str],
                       state_dir: Any) -> list[dict[str, Any]]:
    store = _follow_ups(state_dir) if who is not None else None
    if store is None or not raw:
        return raw
    from operating import meeting_followup as mf
    viewer = _viewer(who, held)
    if any(not (e.get("private") or e.get("people_withheld")) for e in raw):
        try:
            cached_store: Any = _CachedFollowUps(store.all())
        except Exception:  # noqa: BLE001 - fall back cleanly on unreadable store
            cached_store = store
    else:
        cached_store = store
    for e in raw:
        if e.get("private") or e.get("people_withheld"):
            continue
        meeting = {"title": e.get("label"), "start": e.get("start") or "",
                   "organizer": e.get("organizer") or {}}
        try:
            e["open_items"] = mf.carried_items(cached_store, meeting, viewer)[:10]
        except Exception:  # noqa: BLE001 - an unreadable store shows no item
            e["open_items"] = []
    return raw


def _grant_of(view: Any) -> Optional[tuple[Any, frozenset[str]]]:
    grant = getattr(getattr(view, "access", None), "grant", None)
    if grant is None:
        return None
    with view._request():
        may_read, held = grant()
    if held is None:
        return None
    return may_read, frozenset(held)


def upcoming_of(view: Any, who: Any = None, state_dir: Any = None, *,
                pg: Any = None) -> Optional[list[dict[str, Any]]]:
    """The reader's calendar from the start of today (business time) for two weeks, each meeting
    with the open action items of its series' earlier meetings the reader may see.

    When ``pg`` (a Postgres pool provider) is supplied and ``biz.meetings`` is available,
    reads directly from Postgres via ``br.upcoming_meetings_pg`` (fast btree index) with the
    same fail-closed access, marking, and people checks, falling back to the legacy ontology
    search path only when Postgres ``biz.meetings`` is unavailable."""
    from datetime import datetime
    import logging
    grant = getattr(getattr(view, "access", None), "grant", None)
    if grant is None:
        return None
    with view._request():
        may_read, held = grant()
    if held is None:
        return None
    from zoneinfo import ZoneInfo
    from operating.time_window import BUSINESS_TZ
    since = datetime.now(ZoneInfo(BUSINESS_TZ)).replace(hour=0, minute=0, second=0,
                                                        microsecond=0)
    # the reader's own meetings (their addresses and object ids): one who may read every
    # calendar is not shown everyone's
    viewer = _viewer(who, held) if who is not None else None
    mine = None if viewer is None else (
        {a for a in viewer.addresses if a} | {o.rpartition(":")[2] for o in viewer.oids if o})
    raw: Optional[list[dict[str, Any]]] = None
    if pg is not None and callable(may_read):
        try:
            pool = pg() if callable(pg) else pg
            with pool.connection() as conn:
                raw = br.upcoming_meetings_pg(
                    conn, held, may_read=may_read, people=_people(),
                    since=since, reader=mine or None,
                )
        except Exception as exc:  # noqa: BLE001 - fall back to ontology path if PG unavailable
            logging.getLogger("operator_api.briefs").warning(
                "upcoming meetings PG fast path unavailable (%s): falling back",
                type(exc).__name__,
            )
            raw = None
    if raw is None:
        with view._request():
            raw = br.upcoming_meetings(view._call, held, people=_people(), since=since,
                                       reader=mine or None)
    return _attach_open_items(raw, who, frozenset(held), state_dir)


_GUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _reader_mailbox_oids(who: Any) -> list[str]:
    """The signed-in reader's own Entra object ids (never anyone else's)."""
    if who is None:
        return []
    session = getattr(who, "session", None)
    raw_vals: list[str] = []
    subj = getattr(session, "subject_oid", None)
    if isinstance(subj, str):
        raw_vals.append(subj)
    for ident in getattr(session, "identities", ()) or ():
        if isinstance(ident, str):
            raw_vals.append(ident)
    for prin in getattr(session, "principals", ()) or ():
        if isinstance(prin, str) and prin.startswith("employee:"):
            raw_vals.append(prin.split(":", 1)[1])
    oids = sorted({v.strip().lower() for v in raw_vals if _GUID_RE.match(v.strip().lower())})
    return oids


def _calendar_connection_status(
    who: Any, state_dir: Any,
) -> tuple[Optional[str], Optional[str]]:
    """Inspect only the signed-in reader's own calendar capture state in
    ``<state_dir>/meetings-capture/capture.db`` so ``/meetings`` tells the user honestly
    when their calendar is blocked or not connected instead of saying 'No meetings'."""
    oids = _reader_mailbox_oids(who)
    if not oids:
        return None, None
    root = state_dir or os.environ.get("PLX_WORKBENCH_STATE_DIR")
    if not root:
        return None, None
    db_path = Path(root) / "meetings-capture" / "capture.db"
    if not db_path.is_file():
        return None, None
    import sqlite3
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        try:
            units = [f"meetings:calendar:{oid}" for oid in oids]
            placeholders = ",".join("?" for _ in units)
            rows = conn.execute(
                f"SELECT state, reason FROM runs "
                f"WHERE kind = 'calendar_event' AND unit IN ({placeholders}) "
                f"ORDER BY run_id DESC LIMIT 1",
                units,
            ).fetchall()
            if rows:
                state, reason = rows[0][0], rows[0][1] or ""
                if reason.startswith("blocked:"):
                    return (
                        "blocked",
                        "Calendar sync does not have permission to read your mailbox yet. "
                        "Ask an admin to check calendar access for your account.",
                    )
                if reason == "no_calendar":
                    return (
                        "no_calendar",
                        "No Exchange calendar was found for your account.",
                    )
                if state == "complete" and not reason:
                    return "connected", None
                return None, None
            any_cal = conn.execute(
                "SELECT 1 FROM runs WHERE kind = 'calendar_event' LIMIT 1"
            ).fetchone()
            if any_cal:
                return (
                    "not_synced",
                    "Your calendar hasn't been synced into Workbench yet.",
                )
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - capture store probe is best-effort
        return None, None
    return None, None


def upcoming_model(view: Any, who: Any = None, state_dir: Any = None, *,
                   pg: Any = None) -> m.UpcomingMeetings:
    """``upcoming_of`` as the route's model (no meeting for a reader without a grant)."""
    try:
        raw = upcoming_of(view, who, state_dir, pg=pg) or []
    except TypeError:
        raw = upcoming_of(view, who, state_dir) or []
    cal_status, cal_note = _calendar_connection_status(who, state_dir)
    return m.UpcomingMeetings(
        meetings=[upcoming_entry(e) for e in raw],
        calendar_status=cal_status,
        calendar_note=cal_note,
    )


def upcoming_entry(e: Mapping[str, Any]) -> m.UpcomingMeeting:
    def invitee(p: Any) -> Optional[m.MeetingInvitee]:
        if not isinstance(p, Mapping):
            return None
        cleaned = dict(p)
        if cleaned.get("name"):
            cleaned["name"] = clean_person(cleaned["name"]) or clean_text(cleaned["name"]) or None
        return m.MeetingInvitee(**{**cleaned, "sources": _sources(p.get("sources"))})
    attendees = [a for a in (invitee(p) for p in e.get("attendees") or ()) if a]
    parties = [r for r in (_ref(p.get("object_id"), p.get("label"))
                           for p in e.get("parties") or ()) if r]
    label = clean_subject(e["label"], fallback="(no subject)", max_len=200)
    agenda = clean_text(e.get("agenda"), max_len=280, strip_email_noise=True) or None
    if agenda and agenda.lower() == label.lower():
        agenda = None
    return m.UpcomingMeeting(
        object=_ref(e["object_id"], label), start=e.get("start"), end=e.get("end"),
        all_day=bool(e.get("all_day")), location=clean_location(e.get("location")),
        online=bool(e.get("online")), join_url=e.get("join_url"), agenda=agenda,
        organizer=invitee(e.get("organizer")), attendees=attendees,
        is_organizer=bool(e.get("is_organizer")), private=bool(e.get("private")),
        people_withheld=bool(e.get("people_withheld")), parties=parties,
        open_items=[m.MeetingOpenItem(label=clean_text(i["label"]),
                                      detail=clean_text(i.get("detail"), strip_email_noise=True) or None,
                                      date=i.get("date"), sources=_sources(i.get("sources")))
                    for i in e.get("open_items") or ()],
        brief_url=brief_url(e["object_id"]), sources=_sources(e.get("sources")))


PACK_CARD = "pack:"
NUDGE_CARD = "nudge:"


def nudge_card(item: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """A queue item's nudge as a card ``ActionDesk`` accepts (sent only through its preview
    and the reader's confirm); addressed to the first approver, cited by the alert."""
    nudge = item.get("nudge") or {}
    cites = [c for c in item.get("citations") or () if isinstance(c, str)]
    if nudge.get("channel") != "email" or not item.get("id"):
        return None
    to = [t["address"] for t in nudge.get("to") or () if t.get("address")]
    card_id = NUDGE_CARD + str(item["id"])
    if len(card_id) > 200:
        return None
    headline = clean_text(item.get("summary") or "", max_len=300, strip_email_noise=True)
    return {"id": card_id, "headline": headline,
            "subject": {"label": clean_subject(headline, fallback="Approval waiting", max_len=200)},
            "action": {"text": ""},
            "draft": {"channel": "email",
                      "to": {"address": to[0], "source": cites[0]} if to and cites else None,
                      "subject": clean_subject(nudge.get("subject"), fallback="") or nudge.get("subject"),
                      "body": nudge.get("body"), "facts": []},
            "teams_draft": None, "playbook": True}


def record_pack_of(view: Any, object_id: str, environ: Mapping[str, str]
                   ) -> Optional[dict[str, Any]]:
    """The record's document pack as this reader reads it (``operating.document_pack``)."""
    from operating import document_pack as dp
    held = _held(view)
    if held is None:
        return None
    with view._request():
        try:
            return dp.build(view._call, held, object_id, decide=_decide(view),
                            environ=environ)
        except dp.PackRefused:
            return None


def approvals_of(view: Any, today: Optional[date] = None) -> Optional[dict[str, Any]]:
    """The approvals queue from this reader's own trimmed alert list."""
    from operating import proactive_threads as pt
    found = _alerts(view)
    if not isinstance(found, Mapping) or found.get("status") != "read":
        return None
    return pt.approvals_queue(found.get("gaps") or (), today or date.today())


REPLY_CARD = "reply:"


BLANK = re.compile(r"\[[^\[\]\n]{1,60}\]")


def reply_card(line: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """A triage line's drafted reply as a card ``ActionDesk`` accepts (sent only through its
    preview and the reader's confirm); addressed to the asker, cited by the alert."""
    draft = line.get("draft") or {}
    cites = [c for c in line.get("citations") or () if isinstance(c, str)]
    if draft.get("channel") != "email" or not line.get("id"):
        return None
    to = [t["address"] for t in draft.get("to") or () if t.get("address")]
    card_id = REPLY_CARD + str(line["id"])
    if len(card_id) > 200:
        return None
    body = draft.get("body")
    # a model draft's [bracketed blanks] are the person's to fill: the send refuses while any
    # is still in the text (``card_actions.review``)
    blanks = (sorted(set(BLANK.findall(body))) if line.get("drafted_by") == "model"
              and isinstance(body, str) else [])
    return {"id": card_id,
            "headline": clean_text(line.get("summary") or "", max_len=300, strip_email_noise=True),
            "subject": {"label": clean_subject(line.get("subject"), fallback="Needs your reply", max_len=200)},
            "action": {"text": ""},
            "draft": {"channel": "email",
                      "to": {"address": to[0], "source": cites[0]} if to and cites else None,
                      "subject": clean_subject(draft.get("subject"), fallback="") or draft.get("subject"),
                      "body": body, "facts": [],
                      "blanks": blanks},
            "teams_draft": None, "playbook": True}


def _reader_reply_identities(reader: Any, extra: Iterable[str] = ()) -> list[str]:
    """All lowercase mailbox/OID/address tokens belonging to ``reader`` for scoping
    ``biz.alerts`` ``needs_my_reply`` rows."""
    from operating.proactive_commitments import owner_ids
    session = getattr(reader, "session", None)
    principals = ",".join(sorted(getattr(session, "principals", ()) or ()))
    tokens: set[str] = {o.lower() for o in owner_ids(principals) if o}
    for raw in (
        getattr(reader, "email", None),
        getattr(session, "subject_oid", None),
        *(getattr(session, "identities", ()) or ()),
        *extra,
    ):
        val = str(raw or "").strip().lower()
        if val and val != "unknown":
            tokens.add(val)
    return sorted(tokens)


def _pg_replies_from_pool(
    pool_or_fn: Any,
    reader: Any,
    view: Any,
    *,
    today: Optional[date] = None,
    extra_identities: Iterable[str] = (),
    grant_override: Optional[tuple[Any, Any]] = None,
    doors: Any = None,
) -> Optional[dict[str, Any]]:
    """Read open ``needs_my_reply`` / ``reply_owed`` alerts from Postgres ``biz.alerts``,
    strictly fail-closed on ``view.access.grant()`` (or pre-decided door ``grant_override``),
    comms units, people exclusion, and the reader's own mailboxes/identities."""
    from contextlib import nullcontext
    from operating.pg import alerts as pg_alerts
    my_tokens = _reader_reply_identities(reader, extra=extra_identities)
    if not my_tokens:
        return None
    if grant_override is not None:
        may_read, held = grant_override
    else:
        grant = getattr(getattr(view, "access", None), "grant", None)
        if grant is None:
            return None
        req_ctx = view._request() if callable(getattr(view, "_request", None)) else nullcontext()
        try:
            with req_ctx:
                may_read, held = grant()
        except Exception:  # noqa: BLE001 - fail closed
            return None
    held_set = set(held or ())
    if callable(may_read):
        def _allows(ak: str) -> bool:
            try:
                return bool(may_read(ak))
            except Exception:  # noqa: BLE001 - fail closed
                return False
    else:
        may_set = set(may_read or ())
        if not may_set:
            return None
        def _allows(ak: str) -> bool:
            return ak in may_set
    ref_today = today or date.today()
    people_guard = _people()
    if people_guard is not None and getattr(people_guard, "unavailable", None):
        return None
    allowed_handles: Optional[set[str]] = None
    excluded_handles: set[str] = set()
    try:
        pool = pool_or_fn() if callable(pool_or_fn) else pool_or_fn
        if pool is None:
            return None
        with pool.connection() as conn:
            tx_fn = getattr(conn, "transaction", None)
            def _subtx() -> Any:
                return tx_fn() if callable(tx_fn) else nullcontext()

            unit_rows = conn.execute(
                "SELECT unit, audience_key, marks FROM biz.comms_units"
            ).fetchall()
            units = [
                int(u) for u, ak, marks in unit_rows
                if _allows(ak) and set(marks or ()) <= held_set
            ]
            if not units:
                return {
                    "as_of": ref_today.isoformat(), "total": 0,
                    "lines": [], "sent": 0, "writes": 0,
                }
            # Expand mailbox keys via biz.staff (plx_api-readable) and biz.mailbox_owners
            # (when permitted); each optional query runs in its own savepoint so a privilege
            # denial never poisons the Postgres transaction before pg_alerts.read().
            mailboxes = set(my_tokens)
            staff_names: dict[str, str] = {}
            try:
                with _subtx():
                    st_rows = conn.execute(
                        "SELECT person_id, email, name FROM biz.staff "
                        "WHERE email IS NOT NULL AND trim(email) <> ''"
                    ).fetchall()
                for pid, email, sname in st_rows or ():
                    pid_l = str(pid or "").strip().lower()
                    email_l = str(email or "").strip().lower()
                    sname_c = str(sname or "").strip()
                    if email_l and sname_c:
                        staff_names[email_l] = sname_c
                    if (pid_l and pid_l in mailboxes) or (email_l and email_l in mailboxes):
                        if pid_l:
                            mailboxes.add(pid_l)
                        if email_l:
                            mailboxes.add(email_l)
            except Exception:  # noqa: BLE001 - biz.staff optional in minimal fixtures
                pass
            try:
                with _subtx():
                    mb_rows = conn.execute(
                        "SELECT mailbox, addrs FROM biz.mailbox_owners "
                        "WHERE lower(mailbox) = ANY(%s) OR EXISTS ("
                        "  SELECT 1 FROM unnest(addrs) a WHERE lower(a) = ANY(%s)"
                        ")",
                        (my_tokens, my_tokens),
                    ).fetchall()
                for mb, addrs in mb_rows or ():
                    if mb:
                        mailboxes.add(str(mb).strip().lower())
                    for a in (addrs or ()):
                        if a:
                            mailboxes.add(str(a).strip().lower())
            except Exception:  # noqa: BLE001 - table optional or restricted to plx_api
                pass
            rows = pg_alerts.read(
                conn, classes=(), units=units,
                mailboxes=sorted(mailboxes), me=sorted(mailboxes),
                kinds=["reply_owed"], state="open", ai=False, limit=bf_max(),
            )
            # Fail-closed people-exclusion filtering on reply alert handles:
            # 1) Prefer the reader's guarded ``biz_person.emails`` door when ``doors`` is present
            #    (enforces ACL + people exclusion under plx_api without needing raw biz.emails);
            #    run the door lookup AFTER releasing ``conn`` so we never hold 2 pool connections.
            # 2) Otherwise query ``biz.emails`` + ``ontology.people_excluded_objects``; NEVER
            #    swallow InsufficientPrivilege / query errors into an empty exclusion set!
            door_lookup: Optional[tuple[list[str], Any, Any]] = None
            if rows:
                handles = [str(r["handle"]) for r in rows if r.get("handle")]
                if handles and doors is not None:
                    held_door = doors.get(reader)
                    if held_door is None and callable(getattr(doors, "decide_now", None)):
                        held_door = doors.decide_now(reader)
                    if held_door is not None and len(held_door) >= 3 and held_door[2]:
                        door_lookup = (handles, held_door[1], held_door[2])
                if handles and door_lookup is None:
                    with _subtx():
                        ex_rows = conn.execute(
                            "SELECT e.handle FROM biz.emails e "
                            "WHERE e.handle = ANY(%s) AND ("
                            "  e.excluded IS TRUE OR EXISTS ("
                            "    SELECT 1 FROM unnest(coalesce(e.object_ids, '{}')) o(id) "
                            "    JOIN ontology.people_excluded_objects p ON p.object_id = o.id"
                            "  )"
                            ")",
                            (handles,),
                        ).fetchall()
                    excluded_handles = {str(r[0]) for r in ex_rows or () if r and r[0]}
        if door_lookup is not None:
            door_handles, door_dsn, comms = door_lookup
            from operating.ontology_tools_sql import scoped_read
            from operating.page_reads import pool_for
            from operating.pg import business_views as bv, sql_views
            person_schema = sql_views.person_schema(bv.SCHEMA)

            def _read_allowed(pconn: Any) -> set[str]:
                found = pconn.execute(
                    f"SELECT handle FROM {person_schema}.emails "
                    "WHERE handle = ANY(%(handles)s)",
                    {"handles": door_handles},
                ).fetchall()
                return {str(r[0]) for r in found or () if r and r[0]}

            with pool_for(door_dsn).connection() as door_pg:
                allowed_handles = scoped_read(
                    door_pg, None, _read_allowed, 3.0,
                    person=True, as_role=False, extra=comms, lock_ms=200,
                )
    except Exception:  # noqa: BLE001 - fail closed, fall back to gap_inbox if needed
        return None
    lines: list[dict[str, Any]] = []
    for row in rows:
        if row.get("rule") and row.get("rule") != "needs_my_reply" and row.get("kind") != "reply_owed":
            continue
        handle = str(row.get("handle") or "")
        if allowed_handles is not None and (not handle or handle not in allowed_handles):
            continue
        if handle and handle in excluded_handles:
            continue
        since = row.get("since")
        days = max(0, (ref_today - since.date()).days) if since is not None else 0
        why_clean = clean_text(row["why"], strip_email_noise=True)
        sender, parsed_subject = _extract_reply_sender_subject(why_clean)
        if (
            sender
            and "@" in sender
            and people_guard is not None
            and not getattr(people_guard, "unavailable", None)
        ):
            try:
                inner = getattr(people_guard, "_guard", people_guard)
                decides = getattr(inner, "decides", None)
                domains_fn = getattr(people_guard, "known_domains", None)
                has_dir = bool(callable(domains_fn) and domains_fn()) or bool(
                    callable(decides) and decides(sender)
                )
                if has_dir and people_guard.is_excluded(sender):
                    continue
            except Exception:  # noqa: BLE001
                continue
        subject_clean = clean_subject(parsed_subject, fallback="") if parsed_subject else None
        if (
            days > pg_alerts.REPLY_DAYS
            or pg_alerts.is_automated_reply_alert(why_clean, sender=sender, subject=parsed_subject)
            or _is_reply_noise(why_clean, sender=sender, subject=parsed_subject)
        ):
            continue
        # Replace a raw staff email address at the start of the summary with their display name
        # while keeping the exact email address in draft.to.
        summary_text = why_clean
        if sender and "@" in sender:
            display_name = staff_names.get(sender.strip().lower())
            if display_name and why_clean.lower().startswith(sender.strip().lower() + " wrote "):
                summary_text = display_name + why_clean[len(sender.strip()):]
        draft_subject = (
            subject_clean if subject_clean and subject_clean.lower().startswith("re:")
            else (f"Re: {subject_clean}" if subject_clean else "Re: Needs your reply")
        )
        lines.append({
            "id": f"pg:{row['rule']}:{row['handle']}",
            "kind": row["kind"],
            "summary": summary_text,
            "channel": "mail",
            "sent": since.isoformat() if since is not None else None,
            "subject": subject_clean,
            "days": days,
            "records_named": {},
            "customer_tier": None,
            "chases": 0,
            "rank": [0, 0, 0, min(days, 99)],
            "new_inquiry": False,
            "object_id": row["handle"],
            "citations": [row["handle"]],
            "draft": {
                "channel": "email", "status": "draft_not_sent", "sent": False,
                "to": [{"address": sender}] if sender and "@" in sender else [],
                "subject": draft_subject, "body": "",
            },
        })
    return {
        "as_of": ref_today.isoformat(), "total": len(lines),
        "lines": lines, "sent": 0, "writes": 0,
    }


def replies_of(view: Any, today: Optional[date] = None, *, pg: Any = None,
               reader: Any = None) -> Optional[dict[str, Any]]:
    """The reader's "needs my reply" list: reads live Postgres ``biz.alerts``
    (``rule = 'needs_my_reply'``, ``state = 'open'``) when Postgres and ``reader`` are
    available, falling back to ``view.gap_inbox(...)`` only when Postgres is unavailable."""
    if pg is not None and reader is not None:
        live = _pg_replies_from_pool(pg, reader, view, today=today)
        if live is not None:
            return live
    from operating import inbox_triage as it
    found = view.gap_inbox(kinds=list(it.TRIAGE_KINDS), limit=bf_max())
    if not isinstance(found, Mapping) or found.get("status") != "read":
        return None
    return it.triage(found.get("gaps") or (), today or date.today())


def label_changes_of(view: Any, object_id: str) -> Optional[dict[str, Any]]:
    from operating import label_changes as lc
    found = view.gap_inbox(kinds=list(lc.KINDS), limit=bf_max())
    if not isinstance(found, Mapping) or found.get("status") != "read":
        return None
    return lc.item_section(found.get("gaps") or (), object_id)


def label_revisions_of(view: Any, object_id: str) -> Optional[dict[str, Any]]:
    from operating import label_revisions as lr
    found = view.gap_inbox(kinds=list(lr.KINDS), limit=bf_max())
    if not isinstance(found, Mapping) or found.get("status") != "read":
        return None
    return lr.history(found.get("gaps") or (), object_id)


def bf_max() -> int:
    from operating import briefing as bf
    return bf.MAX_READ


def labour_held(reader: Reader) -> bool:
    """Whether the reader holds hr or ops-management (the host's grants file, read now), or
    is the owner-open reader (full read over every source and every mailbox, decided by the
    access layer at sign-in; nothing in a request can claim it): the owner sees labour
    hours without a separate grant."""
    from operating import labour_hours as lh
    from operator_api.feedback import owner_open
    if owner_open(reader.session):
        return True
    return lh.holds_labour(getattr(reader.session, "principals", ()) or (), lh.load_grants())


_LABOUR_CACHE_LOCK = threading.Lock()
_LABOUR_CACHE: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
_LABOUR_CACHE_TTL_S = 60.0

_WORKLOAD_ROWS_LOCK = threading.Lock()
_WORKLOAD_ROWS_CACHE: dict[tuple[str, int, int], tuple[float, tuple[dict[str, Any], ...]]] = {}
_WORKLOAD_ROWS_TTL_S = 30.0


def _file_sig(path: Optional[Path]) -> Optional[tuple[str, int, int]]:
    if path is None:
        return None
    try:
        st = os.stat(path)
        wal = Path(str(path) + "-wal")
        wal_m = 0
        try:
            wst = os.stat(wal)
            wal_m = wst.st_mtime_ns ^ wst.st_size
        except OSError:
            pass
        return (str(path), st.st_mtime_ns ^ wal_m, st.st_size)
    except OSError:
        return None


def labour_page_of(state_dir: Any, reader: Reader, weeks: Optional[int] = None
                   ) -> dict[str, Any]:
    from operating import labour_hours as lh
    held = labour_held(reader)
    if not held or state_dir is None:
        return lh.labour_page(None, held, weeks)
    db_path = Path(state_dir) / "labour" / "labour.db"
    sig = _file_sig(db_path)
    if sig is not None:
        cache_key = (sig, held, weeks)
        now = time.monotonic()
        with _LABOUR_CACHE_LOCK:
            hit = _LABOUR_CACHE.get(cache_key)
            if hit is not None and now - hit[0] < _LABOUR_CACHE_TTL_S:
                return dict(hit[1])
    out = lh.labour_page(lh.open_store(state_dir), held, weeks)
    if sig is not None:
        with _LABOUR_CACHE_LOCK:
            _LABOUR_CACHE[(sig, held, weeks)] = (time.monotonic(), dict(out))
            if len(_LABOUR_CACHE) > 32:
                oldest = min(_LABOUR_CACHE, key=lambda k: _LABOUR_CACHE[k][0])
                _LABOUR_CACHE.pop(oldest, None)
    return out


def labour_answer_of(state_dir: Any, reader: Reader, question: str) -> dict[str, Any]:
    from operating import labour_hours as lh
    held = labour_held(reader)
    return lh.answer(question, lh.open_store(state_dir) if held else None, held)


# The reader's alert list (the gap inbox) not read on this server: not "not found or no
# access", which the app says for a 404 not_found (the UX walk of 11-13 showed Team's
# approvals as "you don't have access" while the alert run had not run)
def alerts_not_read() -> UserFacing:
    return UserFacing("alerts_not_read", "Your alert list could not be read.", 404)

class BriefsMixin:
    """The briefs routes' backend (``WorkspaceBackend`` mixes it in)."""

    def record_pack_dict(self, reader: Reader, object_id: str) -> Optional[dict[str, Any]]:
        env = self._actions_env() if hasattr(self, "_actions_env") else {}  # type: ignore
        return self._brief_run(reader, lambda view: record_pack_of(view, object_id, env))

    def record_pack(self, reader: Reader, object_type: str, object_id: str) -> m.RecordPack:
        from operating import document_pack as dp
        if object_type not in dp.PACK_TYPES or br.type_of(object_id) != object_type:
            raise UserFacing("not_found", "A document pack is made for an order, a purchase "
                             "order, an invoice, a shipment, a receipt or a lot.", 404)
        raw = self.record_pack_dict(reader, object_id)
        if raw is None:
            raise UserFacing("not_found", "That record is not one you can open.", 404)
        card_id = PACK_CARD + object_id
        email = raw["draft"]
        return m.RecordPack(
            object_id=raw["object_id"], object_type=raw["object_type"], label=raw["label"],
            documents=[m.RecordPackDocument(**{k: v for k, v in d.items()
                                               if k in m.RecordPackDocument.model_fields})
                       for d in raw["documents"]],
            expected=raw["expected"], missing=raw["missing"],
            missing_labels=raw["missing_labels"], records_read=raw["records_read"],
            links=[m.PlaybookLink(**link) for link in raw["links"]],
            card_id=card_id if len(card_id) <= 200 else None,
            draft=m.RecordPackDraft(**email), draft_missing=raw["draft_missing"],
            offers=[m.CardActionOffer(**o) for o in ca.offers(raw["card"])],
            gaps=raw["gaps"], basis=raw["basis"], sent=False, writes=0)

    def meeting_follow_up(self, reader: Reader, meeting_id: str) -> m.MeetingFollowUp:
        raw = self._brief_run(reader, lambda view: follow_up_of(
            view, meeting_id, reader, getattr(self, "state_dir", None)))
        if raw is None:
            raise UserFacing("not_found", "That meeting is not one you attended.", 404)
        for action in raw.get("actions") or ():
            card = (action.get("prepared") or {}).get("card")
            if card:
                action["prepared"]["offers"] = ca.offers(card)
        return m.MeetingFollowUp(follow_up=raw)

    def meeting_card(self, reader: Reader, card_id: str) -> Optional[dict[str, Any]]:
        return self._brief_run(reader, lambda view: meeting_card_of(
            view, card_id, reader, getattr(self, "state_dir", None)))

    def my_action_items(self, reader: Reader, person: Optional[str]) -> m.MyActionItems:
        from operating import meeting_followup as mf
        state_dir = getattr(self, "state_dir", None)
        worker = getattr(self, "access_worker", None)
        if worker is not None and not worker.stopped.is_set():
            # action_items_of only needs the reader's held markings (no ontology tool calls):
            # read them on the fast access worker so follow-ups never stall behind slow walks
            # on self.reads.
            held = worker.run(reader, _held, timeout=15, priority=-1)
            store = _follow_ups(state_dir) if held is not None else None
            raw = mf.my_items(store, _viewer(reader, held), person) if store is not None else None
        else:
            raw = self._brief_run(reader, lambda view: action_items_of(
                view, person, reader, state_dir))
        if raw is None:
            raise UserFacing("not_found", "No meeting follow-ups are kept here.", 404)
        return m.MyActionItems(person=person, items=raw)

    def _pg_approvals(self, reader: Reader) -> Optional[dict[str, Any]]:
        """Fast, reader-scoped approvals queue over the Postgres door (``biz_page.records``
        for pending ``MCApproval`` records and ``biz_page.alerts`` for open approval alerts),
        strictly through the reader's own ``Door``. Returns None when doors are not configured."""
        doors = getattr(self, "doors", None)
        if doors is None:
            return None
        held = doors.get(reader)
        if held is None and callable(getattr(doors, "decide_now", None)):
            held = doors.decide_now(reader)
        if held is None:
            return None
        door_obj, dsn = held[0], held[1]
        from operating import proactive_threads as pt
        from operating.ontology_tools_sql import Door, scoped_read
        from operating.page_reads import pool_for
        from operating.pg import business_views as bv, sql_views
        today = self.today() if getattr(self, "today", None) else date.today()
        page_schema = sql_views.page_schema(bv.SCHEMA)
        people_guard = _people()

        def _is_excluded(addr: str) -> bool:
            if not addr or people_guard is None or getattr(people_guard, "unavailable", None):
                return False
            try:
                return bool(people_guard.is_excluded(addr))
            except Exception:  # noqa: BLE001 - fail closed on undecidable person
                return True

        def _read_fn(conn: Any) -> tuple[list[dict[str, Any]], dict[str, str]]:
            from contextlib import nullcontext
            tx_fn = getattr(conn, "transaction", None)
            staff_names: dict[str, str] = {}
            try:
                with (tx_fn() if callable(tx_fn) else nullcontext()):
                    for em, nm in conn.execute(
                        f"SELECT lower(email), name FROM {page_schema}.staff "
                        "WHERE email IS NOT NULL AND name IS NOT NULL"
                    ).fetchall():
                        if em and nm:
                            staff_names[str(em).strip().lower()] = str(nm).strip()
            except Exception:  # noqa: BLE001
                pass
            found_rows: list[dict[str, Any]] = []
            try:
                with (tx_fn() if callable(tx_fn) else nullcontext()):
                    mc_rows = conn.execute(
                        f"SELECT handle, name, fields FROM {page_schema}.records "
                        "WHERE type = 'MCApproval' "
                        "  AND lower(coalesce(fields->>'status', '')) = 'pending' "
                        "ORDER BY coalesce(fields->>'requested_at', '') ASC, handle LIMIT 200"
                    ).fetchall()
                for h_val, r_name, fields in mc_rows or ():
                    f = fields if isinstance(fields, Mapping) else {}
                    req_by = str(f.get("requested_by") or "").strip()
                    approver = str(f.get("approver") or f.get("assigned_to") or f.get("waiting_on") or "").strip()
                    if (req_by and _is_excluded(req_by)) or (approver and _is_excluded(approver)):
                        continue
                    req_at = str(f.get("requested_at") or "").strip()
                    days = 0
                    if req_at:
                        try:
                            d_parsed = date.fromisoformat(req_at[:10])
                            days = max(0, (today - d_parsed).days)
                        except ValueError:
                            days = 0
                    title = str(f.get("reason") or f.get("title") or r_name or "Pending approval").strip()
                    wait_list = [approver] if approver else ([req_by] if req_by else [])
                    wait_disp = [staff_names.get(w.lower(), w) for w in wait_list]
                    found_rows.append({
                        "id": f"mc-approval:{h_val}",
                        "kind": "mc_approval_pending",
                        "state": "open",
                        "summary": clean_text(title, max_len=240) or "Pending approval",
                        "object_id": str(h_val),
                        "citations": [str(h_val)],
                        "event": {
                            "channel": "mission_control",
                            "days": days,
                            "family": str(f.get("action_type") or f.get("category") or "mission_control"),
                            "asked_by": staff_names.get(req_by.lower(), req_by) if req_by else None,
                            "waiting_on": wait_disp,
                        },
                    })
            except Exception:  # noqa: BLE001
                pass
            return found_rows, staff_names

        def _after_ids(conn: Any, payload: tuple[list[dict[str, Any]], dict[str, str]]
                       ) -> dict[str, str]:
            items_in = payload[0]
            handles = [r["object_id"] for r in items_in if r.get("object_id")]
            if not handles:
                return {}
            out: dict[str, str] = {}
            for h_val, oid in conn.execute(
                "SELECT l1_handle, object_id FROM ontology.object_versions "
                "WHERE l1_handle = ANY(%s) AND superseded_at IS NULL",
                (handles,),
            ).fetchall():
                out.setdefault(str(h_val), str(oid))
            return out

        try:
            with pool_for(dsn).connection() as pg:
                (gap_rows, _staff), id_map = scoped_read(   # MC approvals: raw records
                    pg, Door(door_obj.grant), _read_fn, 3.0,
                    person=True, as_role=True, lock_ms=200, after=_after_ids, raw=True,
                )
        except Exception:  # noqa: BLE001 - fall back cleanly if door/pool busy
            return None
        for r in gap_rows:
            if r["object_id"] in id_map:
                r["object_id"] = id_map[r["object_id"]]
        return pt.approvals_queue(gap_rows, today)

    def approvals_queue(self, reader: Reader) -> m.ApprovalsQueue:
        raw = self._pg_approvals(reader)
        if raw is None:
            raw = self._brief_run(reader, lambda view: approvals_of(view), priority=ENRICH_PRIORITY)
        if raw is None:
            raise alerts_not_read()
        for group in raw["groups"]:
            for item in group["items"]:
                card = nudge_card(item)
                if card is not None:
                    item["card_id"] = card["id"]
                    item["offers"] = ca.offers(card)
        return m.ApprovalsQueue(**{k: v for k, v in raw.items() if k != "schema"})

    def nudge_card_of(self, reader: Reader, card_id: str) -> Optional[dict[str, Any]]:
        """The nudge card ``card_id`` rebuilt from this reader's own queue (None: gone)."""
        raw = self._pg_approvals(reader)
        if raw is None:
            raw = self._brief_run(reader, lambda view: approvals_of(view))
        for group in (raw or {}).get("groups") or ():
            for item in group["items"]:
                card = nudge_card(item)
                if card is not None and card["id"] == card_id:
                    return card
        return None

    def _pg_replies_fast(self, reader: Reader) -> Optional[dict[str, Any]]:
        """Read open reply-owed alerts directly from Postgres using the pre-decided door
        grant without queuing behind slow reads on ``self.reads``."""
        if not getattr(self, "pg_dsn", None) or not callable(getattr(self, "pg", None)):
            return None
        resolved = self._upcoming_fast_grant(reader)
        if resolved is None:
            return None
        today = self.today() if getattr(self, "today", None) else date.today()
        return _pg_replies_from_pool(
            self.pg, reader, None, today=today,
            extra_identities=self._my_oids(reader),
            grant_override=resolved,
            doors=getattr(self, "doors", None),
        )

    def reply_triage(self, reader: Reader) -> m.ReplyTriage:
        raw = self._pg_replies_fast(reader)
        if raw is None:
            raw = self._brief_run(
                reader,
                lambda view: self._pg_replies(reader, view) or replies_of(view),
                priority=ENRICH_PRIORITY,
            )
        if raw is None:
            raise alerts_not_read()
        lines = raw["lines"] = self._owed_lines(reader, raw["lines"])
        raw["total"] = len(lines)
        self._with_drafts(reader, lines)
        for line in lines:
            card = reply_card(line)
            if card is not None:
                line["card_id"] = card["id"]
                line["offers"] = ca.offers(card)
        return m.ReplyTriage(**{k: v for k, v in raw.items() if k != "schema"})

    def _pg_replies(self, reader: Reader, view: Any) -> Optional[dict[str, Any]]:
        """Read open ``reply_owed`` (``needs_my_reply``) alerts from ``biz.alerts`` when
        Postgres is configured, strictly fail-closed on ``view.access.grant()``, comms
        units, people exclusion, and own mailboxes."""
        if not getattr(self, "pg_dsn", None) or not callable(getattr(self, "pg", None)):
            return None
        today = self.today() if getattr(self, "today", None) else date.today()
        return _pg_replies_from_pool(
            self.pg, reader, view, today=today, extra_identities=self._my_oids(reader),
            doors=getattr(self, "doors", None),
        )

    def _owed_lines(self, reader: Reader, lines: list[dict[str, Any]]
                    ) -> list[dict[str, Any]]:
        """The lines whose message the triage model did not read as owed nothing (fyi,
        automated, notice: ``operating.autopilot_triage``, kept for the reader's own
        mailboxes in the autopilot queue); a message with no reading stays. Stale (>14 days),
        calendar auto-responses, and automated Microsoft / Teams / Planner / system
        notifications are always dropped."""
        from operating import autopilot_triage as at
        from operating.pg import alerts as pg_alerts
        lines = [
            x for x in lines
            if int(x.get("days") or 0) <= pg_alerts.REPLY_DAYS
            and not pg_alerts.is_automated_reply_alert(
                x.get("summary") or "",
                sender=x.get("sender") or "",
                subject=x.get("subject") or "",
            )
            and not _is_reply_noise(
                x.get("summary") or "",
                sender=x.get("sender") or "",
                subject=x.get("subject") or "",
            )
        ]
        state = getattr(self, "state_dir", None)
        if not state or not lines:
            return lines
        kinds = at.readings(Path(state) / "autopilot" / "autopilot.sqlite",
                            sorted(self._my_oids(reader)),
                            [str(x.get("object_id") or "") for x in lines])
        return [x for x in lines if kinds.get(str(x.get("object_id") or ""), "reply")
                == "reply"]

    def _with_drafts(self, reader: Reader, lines: list[dict[str, Any]]) -> None:
        """The model's drafts the background job kept for these lines (``reply_drafts``), in
        place: read, never waited on; the holding sentence stays until one is ready."""
        from operating import reply_drafts as rd
        rd.attach(lines, rd.kept_for(getattr(self, "state_dir", None), self._my_oids(reader),
                                     lines))

    def reply_card_of(self, reader: Reader, card_id: str) -> Optional[dict[str, Any]]:
        """The reply card ``card_id`` rebuilt from this reader's own list (None: gone)."""
        raw = self._pg_replies_fast(reader)
        if raw is None:
            raw = self._brief_run(
                reader,
                lambda view: self._pg_replies(reader, view) or replies_of(view),
            )
        lines = (raw or {}).get("lines") or []
        # the same kept model draft the list shows: the send dialog sends what the person
        # read on the line, never the holding body
        self._with_drafts(reader, lines)
        for line in lines:
            card = reply_card(line)
            if card is not None and card["id"] == card_id:
                return card
        return None

    def _kept_gap_inbox(self, view: Any, tag: str, kinds: Sequence[str], *,
                        object_id: Optional[str] = None) -> Optional[Mapping[str, Any]]:
        """Read ``view.gap_inbox(kinds=kinds)`` once per reader and inbox state (kept in
        ``page_cache`` under ``reader_key``) so opening record pages does not rescan the
        proactive inbox on every ``/api/label-revisions`` or ``/api/label-changes`` call.
        When ``object_id`` is given, filter strictly to that record so unrelated SharePoint/
        attachment citations on other records are never decided."""
        from .backend import reader_key
        cache = getattr(self, "page_cache", None)
        key = None
        if cache is not None:
            with view._request():
                key = reader_key(view, (tag, object_id) if object_id is not None else (tag,),
                                 watcher=False)
            held = cache.get(key) if key is not None else None
            if isinstance(held, Mapping):
                return held
        if object_id is not None:
            try:
                found = view.gap_inbox(kinds=list(kinds), object_id=object_id, limit=bf_max())
            except TypeError:
                found = view.gap_inbox(kinds=list(kinds), limit=bf_max())
        else:
            found = view.gap_inbox(kinds=list(kinds), limit=bf_max())
        if not isinstance(found, Mapping) or found.get("status") != "read":
            return None
        if cache is not None and key is not None:
            cache.put(key, found)
        return found

    def label_changes(self, reader: Reader, object_id: str) -> m.LabelChanges:
        from operating import label_changes as lc

        def _read(view: Any) -> Optional[dict[str, Any]]:
            found = self._kept_gap_inbox(view, "label_changes_inbox", lc.KINDS,
                                         object_id=object_id)
            return None if found is None else lc.item_section(found.get("gaps") or (), object_id)

        raw = self._brief_run(reader, _read)
        if raw is None:
            raise alerts_not_read()
        return m.LabelChanges(**raw)

    def label_revisions(self, reader: Reader, object_id: str) -> m.LabelRevisions:
        from operating import label_revisions as lr

        def _read(view: Any) -> Optional[dict[str, Any]]:
            found = self._kept_gap_inbox(view, "label_revisions_inbox", lr.KINDS,
                                         object_id=object_id)
            return None if found is None else lr.history(found.get("gaps") or (), object_id)

        raw = self._brief_run(reader, _read)
        if raw is None:
            raise alerts_not_read()
        return m.LabelRevisions(**raw)

    @staticmethod
    def _my_oids(reader: Reader) -> frozenset[str]:
        from operating.proactive_commitments import owner_ids
        principals = ",".join(sorted(getattr(reader.session, "principals", ()) or ()))
        return frozenset(owner_ids(principals))

    def answer_bank(self, reader: Reader, question: Optional[str] = None) -> m.DocList:
        """Past questionnaire answers any customer may get, read as this reader."""
        from .record_documents import answer_bank
        today = self.today() if getattr(self, "today", None) else date.today()
        got = self._brief_run(reader, lambda view: answer_bank(view, question, today))
        return got if isinstance(got, m.DocList) else m.DocList(
            view="answer_bank", title="Answers any customer may get", complete=False,
            error="The list could not be read.")

    def _is_owner(self, reader: Reader) -> bool:
        """The owner-open reader: ``feedback.owner_open``, the one owner test (S-16). The
        session carries the full-read code the access layer set when it resolved the signed-in
        reader, only for a grant over every source and every mailbox that is usable now
        (``EmployeeEntitlement.full_read_code``; the same rule as ``unrestricted``); nothing
        in a request can claim it. A view-as session is never treated as the owner."""
        if getattr(getattr(reader, "session", None), "view_as", False):
            return False
        from operator_api.feedback import owner_open
        return owner_open(getattr(reader, "session", None))

    def _workload_grants(self) -> Any:
        from operating import inbox_triage as it
        data_dir = getattr(self, "data_dir", None)
        return it.WorkloadGrants(Path(data_dir) / it.GRANTS_FILE) if data_dir else None

    def workload(self, reader: Reader) -> m.Workload:
        """Counts per team for every signed-in reader; per person only the reader's own and
        the people of teams the owner granted the reader. The people exclusion fails closed:
        unavailable, nobody is counted per person or by team for their threads."""
        from operating import inbox_triage as it
        from operating import proactive_engine as pe
        from operating.proactive_commitments import OWNER_KINDS, owner_ids
        grants = self._workload_grants()
        store = getattr(self, "store_path", None)
        inbox = pe.inbox_path(store) if store else None
        rows: Any = []
        if inbox is not None:
            sig = _file_sig(inbox)
            cached_rows = None
            if sig is not None:
                now_mono = time.monotonic()
                with _WORKLOAD_ROWS_LOCK:
                    hit = _WORKLOAD_ROWS_CACHE.get(sig)
                    if hit is not None and now_mono - hit[0] < _WORKLOAD_ROWS_TTL_S:
                        cached_rows = hit[1]
            if cached_rows is not None:
                rows = cached_rows
            else:
                loaded = tuple(it.open_rows(inbox))
                rows = loaded
                if sig is not None:
                    with _WORKLOAD_ROWS_LOCK:
                        _WORKLOAD_ROWS_CACHE[sig] = (time.monotonic(), loaded)
                        if len(_WORKLOAD_ROWS_CACHE) > 4:
                            oldest = min(_WORKLOAD_ROWS_CACHE, key=lambda k: _WORKLOAD_ROWS_CACHE[k][0])
                            _WORKLOAD_ROWS_CACHE.pop(oldest, None)
        from .team_view import (HIDDEN_ENV, OWNER_IDS_FILE, _learn_owner, _learned_owners,
                                _listed, hidden_people, snapshot)
        guard = it.excluded_by(br.env_people())
        data_dir = getattr(self, "data_dir", None)
        owners_file = Path(data_dir) / OWNER_IDS_FILE if data_dir else None
        if self._is_owner(reader):
            _learn_owner(owners_file, owner_ids(",".join(sorted(
                getattr(reader.session, "principals", ()) or ()))))
        snap = snapshot(self._team_file()) if hasattr(self, "_team_file") else None
        hidden = hidden_people(_listed(HIDDEN_ENV), _learned_owners(owners_file),
                               (snap or {}).get("people"), (snap or {}).get("domains") or ())

        def excluded(oid: str) -> bool:   # the owner is counted in no people view
            return oid in hidden or guard(oid)
        principals = ",".join(sorted(getattr(reader.session, "principals", ()) or ()))
        raw = it.workload(rows, reader=owner_ids(principals),
                          grants=grants.load() if grants else {"teams": {}, "managers": {}},
                          owner_kinds=OWNER_KINDS, excluded=excluded)
        # a name for each person already shown (the reader's own, a granted team's people)
        names = (snap or {}).get("people") or {}
        for row in raw.get("people") or ():
            row["name"] = str((names.get(row["person"]) or {}).get("name") or "") or None
        return m.Workload(**{k: v for k, v in raw.items() if k != "schema"})

    def _grants_owner(self, reader: Reader) -> Any:
        """The grants file for the owner (``_is_owner``: ``feedback.owner_open``) only: 403
        for everyone else, a listed full reader too (its read policy is unrestricted, but
        assigning who sees other people's workload is the owner's), 404 with no data
        directory."""
        if not self._is_owner(reader):
            raise UserFacing("forbidden", "Only the owner assigns workload grants.", 403)
        grants = self._workload_grants()
        if grants is None:
            raise UserFacing("not_found", "No data directory is configured.", 404)
        return grants

    def _grants_gone(self, reader: Reader) -> Any:
        """Who the grant sheet never shows: the owner, the hidden list and the people
        exclusion. The exclusion unavailable: 503, before anything is read or written."""
        people = br.env_people()
        if people is None or getattr(people, "unavailable", None):
            raise UserFacing("people_exclusion_unavailable", "The list of people the Workbench "
                             "leaves out isn't loaded, so the grants can't be read or changed. "
                             "Nothing was changed.", 503)
        _everyone, _me, gone, _known = self._team_scope(reader)  # type: ignore[attr-defined]
        return gone

    def workload_grant_sheet(self, reader: Reader) -> m.WorkloadGrantSheet:
        """The owner's grant editor: each person of the team snapshot the exclusion clears,
        with their team and the teams they see per person. Entries for people the sheet
        never shows are counted, not listed; an assignment keeps them as they are."""
        from .team_view import snapshot
        grants = self._grants_owner(reader)
        current = grants.load()
        gone = self._grants_gone(reader)
        teams, managers = current["teams"], current["managers"]
        people = {oid: str((row or {}).get("name") or "") for oid, row in (
            (snapshot(self._team_file()) or {}).get("people") or {}).items()}  # type: ignore[attr-defined]
        listed = {o for o in set(people) | set(teams) | set(managers) if not gone(o)}
        rows = [m.WorkloadGrantPerson(oid=o, name=people.get(o) or None, team=teams.get(o),
                                      sees=managers.get(o, []), in_snapshot=o in people)
                for o in sorted(listed, key=lambda o: ((people.get(o) or "~").lower(), o))]
        held = sum(1 for o in set(teams) | set(managers) if gone(o))
        codes = sorted(set(teams.values()) | {t for v in managers.values() for t in v})
        return m.WorkloadGrantSheet(people=rows, teams=codes, held_back=held)

    def assign_workload_grants(self, reader: Reader, body: m.WorkloadGrants) -> m.WorkloadGrants:
        """Only the owner-open reader assigns teams and grants. The body is the whole
        assignment, except that entries for people the sheet never shows (the owner, the
        hidden list, the people exclusion) are kept as they are: the editor cannot see them,
        so it can neither change nor drop them."""
        from operating import inbox_triage as it
        grants = self._grants_owner(reader)
        try:
            wanted = it.validate(body.model_dump())
        except it.GrantsInvalid as bad:
            raise UserFacing("invalid_request", str(bad), 422)
        gone = self._grants_gone(reader)
        current = grants.load()
        for part in ("teams", "managers"):
            wanted[part] = {o: v for o, v in wanted[part].items() if not gone(o)}
            wanted[part].update({o: v for o, v in current[part].items() if gone(o)})
        try:
            kept = grants.assign(wanted)
        except it.GrantsInvalid as bad:
            raise UserFacing("invalid_request", str(bad), 422)
        return m.WorkloadGrants(teams={o: t for o, t in kept["teams"].items() if not gone(o)},
                                managers={o: v for o, v in kept["managers"].items()
                                          if not gone(o)})

    def _brief_run(self, reader: Reader, job: Any, *, priority: int = 0,
                   timeout: Optional[float] = BRIEF_TIMEOUT_SECONDS, long: bool = False) -> Any:
        # an old-engine enrichment read (``ENRICH_PRIORITY``) is a long read; ``timeout``
        # None: no time limit (the weekly review, whole whatever it takes)
        return self.reads.run(reader, job, timeout=timeout,  # type: ignore
                              priority=priority, long=long or priority >= ENRICH_PRIORITY)

    def _partial_meeting_brief_from_pg(
        self, reader: Reader, object_type: str, object_id: str
    ) -> Optional[dict[str, Any]]:
        """Best-effort fast partial brief built strictly through the reader's Postgres door
        (``biz_person.meetings`` / ``biz_person.emails``) when full prep timed out."""
        doors = getattr(self, "doors", None)
        if doors is None:
            return None
        held = doors.get(reader)
        if held is None and callable(getattr(doors, "decide_now", None)):
            held = doors.decide_now(reader)
        if held is None or len(held) < 3 or not held[2]:
            return None
        door_obj, dsn, comms = held[0], held[1], held[2]
        from operating import meeting_brief_door as mbd
        from operating.ontology_tools_sql import Door, scoped_read
        from operating.page_reads import pool_for
        from operating.pg import business_views as bv, sql_views
        person_schema = sql_views.person_schema(bv.SCHEMA)
        today = self.today() if getattr(self, "today", None) else date.today()
        try:
            with pool_for(dsn).connection() as pg:
                handle = mbd._resolve_subject_handle(pg, object_type, object_id, bv.SCHEMA)
                if not handle:
                    return None
                if object_type in br.MEETING_TYPES:
                    def _read_min(conn: Any) -> Optional[dict[str, Any]]:
                        mrow = conn.execute(
                            f"SELECT subject, start_at, organizer, attendees, handle "
                            f"FROM {person_schema}.meetings WHERE handle = %s LIMIT 1",
                            (handle,),
                        ).fetchone()
                        if mrow is None and handle.startswith("calendar-event://"):
                            pfx = mbd._calendar_event_handle_prefix(handle)
                            if pfx:
                                mrow = conn.execute(
                                    f"SELECT subject, start_at, organizer, attendees, handle "
                                    f"FROM {person_schema}.meetings "
                                    f"WHERE handle >= %s AND handle < %s ORDER BY handle DESC LIMIT 1",
                                    (pfx, mbd._prefix_upper(pfx)),
                                ).fetchone()
                        if mrow is None:
                            return None
                        return {
                            "title": mrow[0] or "Meeting",
                            "when": mrow[1].isoformat(timespec="seconds") if hasattr(mrow[1], "isoformat") else (str(mrow[1]) if mrow[1] else None),
                            "organizer": mrow[2], "attendees": list(mrow[3] or ()), "handle": mrow[4],
                        }
                    info = scoped_read(pg, None, _read_min, 2.5, person=True, as_role=False, extra=comms, lock_ms=200)
                else:
                    tbl = "customers" if object_type == "Customer" else "suppliers"
                    def _read_party(conn: Any) -> Optional[dict[str, Any]]:
                        prow = conn.execute(f"SELECT name FROM {tbl} WHERE handle = %s LIMIT 1", (handle,)).fetchone()
                        return {"title": (prow[0] if prow and prow[0] else object_type), "when": None, "handle": handle}
                    info = scoped_read(pg, Door(door_obj.grant), _read_party, 2.5, person=True, as_role=True, lock_ms=200)
                if info is None:
                    return None
        except Exception:  # noqa: BLE001
            return None
        is_party = object_type in br.PARTY_TYPES
        title = str(info.get("title") or ("Account prep" if is_party else "Meeting prep"))
        return {
            "kind": "meeting", "title": title,
            "subject": {"object_id": object_id, "type": object_type, "label": title},
            "subject_sources": [info["handle"]] if info.get("handle") else [],
            "when": info.get("when"), "as_of": today.isoformat(),
            "parties": [], "possible_parties": [],
            "sections": [{
                "key": "notes", "title": "Account context" if is_party else "Meeting context",
                "state": "partial",
                "note": (
                    "Full brief timed out while loading linked records; showing basic account details."
                    if is_party else
                    "Full brief timed out while loading linked records; showing the calendar event details."
                ),
                "rows": [], "more": 0, "figures": [],
            }],
            "gaps": [],
            "basis": (
                "Partial brief from account records (full cross-system prep timed out)."
                if is_party else
                "Partial brief from calendar records (full cross-system prep timed out)."
            ),
        }

    def meeting_brief(self, reader: Reader, object_type: str, object_id: str) -> m.Brief:
        """The brief, built fast through the reader's Postgres door (``operating.
        meeting_brief_door``) when available; else drawn from the one prepared ahead or built
        via a bounded primitives fallback (<= 8s). The person's own notes about the meeting
        and its parties are added to the draw."""
        from operating import meeting_brief_door as mbd
        from . import meeting_briefs as mb
        if object_type not in br.MEETING_TYPES + br.PARTY_TYPES \
                or br.type_of(object_id) != object_type:
            raise UserFacing("not_found", "A brief is prepared for a calendar event, a "
                             "meeting, a customer or a supplier.", 404)
        if getattr(self, "doors", None) is not None:
            try:
                raw = mbd.build_for_reader(self, reader, object_id)
            except br.BriefRefused:
                raise UserFacing("not_found", "That record is not one you can open.", 404)
            except mbd.DoorUnavailable:
                raw = None
            if raw is not None:
                held = self._door_held_markings(reader)
                raw = with_carried_items(raw, held, reader, getattr(self, "state_dir", None))
                return enrich_brief_links(self._with_notes(reader, brief_model(raw)), self, reader)
        store = self._meeting_store()
        try:
            raw = self._brief_run(reader, lambda view: meeting_brief_of(
                view, object_id, reader, getattr(self, "state_dir", None), store=store,
                reader=reader.key), timeout=8.0, long=True)
        except br.BriefRefused:
            raw = None
        except (TimeoutError, UserFacing):
            raw = self._partial_meeting_brief_from_pg(reader, object_type, object_id)
            if raw is None:
                raise UserFacing(
                    "timeout",
                    "Meeting prep took too long to gather linked records; try again in a moment.",
                    504,
                )
        if raw is None:
            raise UserFacing("not_found", "That record is not one you can open.", 404)
        if raw.get("kept") and raw.get("kept_age", 0) > mb.REFRESH_AFTER:
            self._prepare_ahead(reader, [object_id], refresh=True)
        return enrich_brief_links(self._with_notes(reader, brief_model(raw)), self, reader)

    def _door_held_markings(self, reader: Reader) -> frozenset[str]:
        doors = getattr(self, "doors", None)
        if doors is None:
            return frozenset()
        held = doors.get(reader)
        if held is None and callable(getattr(doors, "decide_now", None)):
            held = doors.decide_now(reader)
        if held is None:
            return frozenset()
        return frozenset(getattr(getattr(held[0], "grant", None), "held", ()) or ())

    def _meeting_store(self) -> Any:
        from . import meeting_briefs as mb
        data_dir = getattr(self, "data_dir", None)
        return mb.MeetingBriefStore(Path(data_dir) / mb.DIR) if data_dir is not None else None

    def _with_notes(self, reader: Reader, brief: m.Brief) -> m.Brief:
        """``brief`` with the reader's own notes about it (``your_notes``, first section)."""
        from . import meeting_briefs as mb
        store = getattr(self, "memory", None)
        ids = {r.object_id for r in [brief.subject, *brief.parties] if r is not None}
        if store is None or not ids:
            return brief
        try:
            items = store.items(reader, limit=None, about=sorted(ids))
        except Exception:  # noqa: BLE001 - said in the section, never an empty one
            import logging
            logging.getLogger("operator_api").warning("brief notes unreadable", exc_info=True)
            section = m.BriefSection(key="your_notes", title="Your notes", state="unread",
                                     note="Your notes could not be read just now.")
            return brief.model_copy(update={"sections": [section, *brief.sections]})
        raw = mb.notes_section(items, ids)
        section = m.BriefSection(
            key=raw["key"], title=raw["title"], state=raw["state"], note=raw["note"],
            rows=[m.BriefRow(**r) for r in raw["rows"]])
        return brief.model_copy(update={"sections": [section, *brief.sections]})

    def _prepare_ahead(self, reader: Reader, object_ids: list[str], *,
                       refresh: bool = False) -> None:
        """Build and keep these briefs for ``reader`` on a single bounded background worker,
        deduplicated per (reader, object_id), with a finite timeout so old-engine link walks
        never saturate the live read workers or balloon API memory."""
        from concurrent.futures import ThreadPoolExecutor
        import logging
        log = logging.getLogger("operator_api")
        store = self._meeting_store()
        if store is None or not object_ids:
            return
        lock = self.__dict__.get("_brief_ahead_lock")
        if lock is None:
            lock = threading.Lock()
            self.__dict__["_brief_ahead_lock"] = lock
        inflight = self.__dict__.setdefault("_brief_ahead_inflight", set())
        pool = self.__dict__.get("_brief_ahead_pool")
        if pool is None:
            pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="brief-ahead")
            self.__dict__["_brief_ahead_pool"] = pool

        todo: list[str] = []
        with lock:
            for oid in dict.fromkeys(object_ids):
                slot = (reader.key, oid)
                if slot not in inflight:
                    inflight.add(slot)
                    todo.append(oid)
        if not todo:
            return

        def run() -> None:
            for oid in todo:
                slot = (reader.key, oid)
                try:
                    self._brief_run(reader, lambda view, oid=oid: meeting_brief_of(
                        view, oid, None, None, store=store, reader=reader.key,
                        refresh=refresh), timeout=45.0, priority=ENRICH_PRIORITY, long=True)
                except Exception as error:  # noqa: BLE001 - built on open instead
                    log.info("meeting brief not prepared ahead: %s", type(error).__name__)
                finally:
                    with lock:
                        inflight.discard(slot)
        try:
            pool.submit(run)
        except RuntimeError:
            with lock:
                for oid in todo:
                    inflight.discard((reader.key, oid))

    def _weekly_archive(self) -> Any:
        data_dir = getattr(self, "data_dir", None)
        return br.WeeklyArchive(data_dir / WEEKLY_FILE) if data_dir is not None else None

    def _weekly_ahead(self, reader: Reader) -> Any:
        """Last week's review for ``reader`` as ``/api/brief/weekly`` reads it, kept in the
        archive (read whole once, served from there after); nothing when no archive."""
        archive = self._weekly_archive()

        def job(view: Any) -> None:
            if archive is None:
                return
            from . import weekly_cache
            weekly_cache.mark_began(self, reader.key, None)
            try:
                weekly_review_of(view, None, archive=archive, reader=reader.key,
                                 built=self._weekly_took)
            except Exception as error:  # noqa: BLE001 - read when opened instead
                import logging
                import traceback
                where = traceback.extract_tb(error.__traceback__)[-1]
                logging.getLogger("operator_api.warm").info(
                    "weekly review not read ahead: %s at %s:%s", type(error).__name__,
                    Path(where.filename).name, where.lineno)
            finally:
                weekly_cache.clear_began(self, reader.key, None)
        return job

    def _weekly_times(self) -> Any:
        data_dir = getattr(self, "data_dir", None)
        return data_dir / WEEKLY_TIMES_FILE if data_dir is not None else None

    def _weekly_seconds(self) -> Optional[float]:
        """The usual time one reader's week took to build here (the median of the last
        ``WEEKLY_TIMES_KEPT`` builds, kept in ``WEEKLY_TIMES_FILE``); None before any."""
        import json
        import statistics
        path = self._weekly_times()
        try:
            seen = [float(x) for x in json.loads(path.read_text())] if path else []
        except (OSError, ValueError, TypeError):
            return None   # none measured yet (or unreadable): no estimate is given
        return statistics.median(seen) if seen else None

    def _weekly_took(self, seconds: float) -> None:
        import json
        import logging
        path = self._weekly_times()
        if path is None:
            return
        try:
            try:
                seen = [float(x) for x in json.loads(path.read_text())]
            except (OSError, ValueError, TypeError):
                seen = []
            tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps((seen + [round(seconds, 1)])[-WEEKLY_TIMES_KEPT:]))
            os.replace(tmp, path)
        except OSError as error:
            logging.getLogger("operator_api").warning(
                "weekly review build time not kept: %s", type(error).__name__)

    def weekly_reading(self, reader: Reader, week: Optional[date] = None) -> m.Brief:
        """The weekly review as shown while its first build goes on (nothing of the
        reader's data in it): ``reading`` and, anchored to when this build started,
        about when it will be ready."""
        from datetime import datetime, timezone
        from . import weekly_cache
        now = datetime.now(timezone.utc)
        ready = weekly_cache.anchored_ready_about(
            self, reader.key, week, self._weekly_seconds(), now=now,
        )
        return m.Brief(kind="weekly", title="Weekly review", as_of=now.isoformat(timespec="seconds"),
                       sections=[], basis="This review is being built from every record you may "
                       "read; nothing is left out, so the first one takes a few minutes.",
                       reading=True, ready_about=ready)

    def weekly_review(self, reader: Reader, week: Optional[date], *,
                      ahead: bool = False) -> m.Brief:
        """``ahead``: the warm-up's screen read (the same read, whole, kept in the archive).
        Finished weeks stored under the same ACL serve immediately via the fast worker
        (stale-while-revalidate when only the archive format version bumped)."""
        from . import weekly_cache
        archive = self._weekly_archive()
        today = date.today()
        start = br.week_of(week) if week else br.week_of(today) - timedelta(days=7)
        if start > today:
            raise UserFacing("invalid_request", "That week has not started yet.", 422)
        if not ahead and archive is not None and start + timedelta(days=7) <= today:
            hit = weekly_cache.fast_archive_hit(
                self, reader, start, archive,
                held_fn=_held, grant_fn=_grant_key, decide_fn=_decide,
            )
            if hit is not None:
                state, raw = hit
                weekly_cache.clear_began(self, reader.key, week)
                model = brief_model(raw)
                if state == "stale":
                    weekly_cache.refresh_archive_bg(
                        self, reader, week, start, archive,
                        build_fn=lambda view: weekly_review_of(
                            view, week, archive=archive, reader=reader.key,
                            built=self._weekly_took,
                            alerts_cache=getattr(self, "page_cache", None)),
                    )
                    model = model.model_copy(update={"stale_since": raw.get("stored_at")})
                return enrich_brief_links(late_from_home(model, lambda: self.late_list(reader, limit=LATE_ROWS)), self, reader)
        weekly_cache.mark_began(self, reader.key, week)
        try:
            raw = self.weekly_run(reader, lambda view: weekly_review_of(
                view, week, archive=archive, reader=reader.key, built=self._weekly_took,
                alerts_cache=getattr(self, "page_cache", None)))
        except br.BriefRefused:
            raise UserFacing("invalid_request", "That week has not started yet.", 422)
        finally:
            weekly_cache.clear_began(self, reader.key, week)
        if raw is None:
            raise UserFacing("not_found", "The weekly review needs a signed-in reader.", 404)
        return enrich_brief_links(late_from_home(brief_model(raw), lambda: self.late_list(reader, limit=LATE_ROWS)), self, reader)

    def labour(self, reader: Reader, weeks: Optional[int] = None) -> m.LabourPage:
        """Department and week labour hours (``operating.labour_hours``): only for a reader
        holding the hr or ops-management grant; read from the aggregates store alone.
        ``weeks``: the last that many weeks (0 or none: every week)."""
        return m.LabourPage(**labour_page_of(getattr(self, "state_dir", None), reader, weeks))

    def _upcoming_cache_store(self) -> tuple[threading.Lock, dict[Any, tuple[float, Any, m.UpcomingMeetings]]]:
        lock = self.__dict__.get("_upcoming_mem_lock")
        if lock is None:
            lock = threading.Lock()
            self.__dict__["_upcoming_mem_lock"] = lock
        cache = self.__dict__.get("_upcoming_mem_cache")
        if cache is None:
            cache = {}
            self.__dict__["_upcoming_mem_cache"] = cache
        return lock, cache

    def _upcoming_fast_grant(self, reader: Reader) -> Optional[tuple[Any, frozenset[str]]]:
        """Resolve ``(may_read, held)`` without touching the slow ``self.reads`` pool:
        first from the pre-decided ``doors`` cache, then from the fast ``access_worker``."""
        from operating.pg.access_classes import FULL_KEY
        doors = getattr(self, "doors", None)
        if doors is not None and callable(getattr(doors, "get", None)):
            try:
                got = doors.get(reader)
            except Exception:  # noqa: BLE001
                got = None
            if isinstance(got, tuple) and got and getattr(got[0], "grant", None) is not None:
                grant = got[0].grant
                keys = frozenset(getattr(grant, "keys", ()) or ())
                held = frozenset(getattr(grant, "held", ()) or ())
                if FULL_KEY in keys:
                    return (lambda _a: True), held
                return (lambda a, allowed=keys: a in allowed), held
        worker = getattr(self, "access_worker", None)
        if worker is not None and hasattr(worker, "stopped") and not worker.stopped.is_set():
            try:
                return worker.run(reader, _grant_of, timeout=5.0, priority=-1)
            except Exception:  # noqa: BLE001
                return None
        return None

    def _upcoming_pg_fast(self, reader: Reader) -> Optional[m.UpcomingMeetings]:
        """Fast Postgres ``biz.meetings`` read that bypasses ``self.reads`` entirely so slow
        endpoints never starve ``/api/brief/meetings``."""
        from datetime import datetime
        import logging
        from zoneinfo import ZoneInfo
        from operating.time_window import BUSINESS_TZ
        pg_dsn = getattr(self, "pg_dsn", None)
        pg_fn = getattr(self, "pg", None)
        if not (isinstance(pg_dsn, str) and pg_dsn and callable(pg_fn)):
            return None
        resolved = self._upcoming_fast_grant(reader)
        if resolved is None:
            return None
        may_read, held = resolved
        if not callable(may_read):
            return None
        since = datetime.now(ZoneInfo(BUSINESS_TZ)).replace(
            hour=0, minute=0, second=0, microsecond=0,
        )
        viewer = _viewer(reader, held) if reader is not None else None
        mine = None if viewer is None else (
            {a for a in viewer.addresses if a} | {o.rpartition(":")[2] for o in viewer.oids if o}
        )
        try:
            pool = pg_fn()
            with pool.connection() as conn:
                with conn.transaction():
                    conn.execute("SET TRANSACTION READ ONLY")
                    conn.execute(f"SET LOCAL statement_timeout = {UPCOMING_PG_TIMEOUT_MS}")
                    raw = br.upcoming_meetings_pg(
                        conn, held, may_read=may_read, people=_people(),
                        since=since, reader=mine or None,
                    )
        except Exception as exc:  # noqa: BLE001 - fall back to cached or read-worker path
            logging.getLogger("operator_api.briefs").warning(
                "upcoming meetings direct PG fast path failed (%s): falling back",
                type(exc).__name__,
            )
            return None
        if raw is None:
            return None
        state_dir = getattr(self, "state_dir", None)
        _attach_open_items(raw, reader, held, state_dir)
        cal_status, cal_note = _calendar_connection_status(reader, state_dir)
        return m.UpcomingMeetings(
            meetings=[upcoming_entry(e) for e in raw],
            calendar_status=cal_status,
            calendar_note=cal_note,
        )

    def upcoming_meetings(self, reader: Reader) -> m.UpcomingMeetings:
        raw_state = getattr(self, "state_dir", None)
        state_dir = raw_state if isinstance(raw_state, (str, os.PathLike)) else None
        reader_id = getattr(reader, "key", None) or getattr(reader, "email", None) or id(reader)
        cache_key = (reader_id, getattr(reader, "mode", None))
        stamp = _follow_up_stamp(state_dir) if (reader is not None and state_dir is not None) else None
        now = time.monotonic()
        stale_fallback: Optional[m.UpcomingMeetings] = None

        use_cache = isinstance(getattr(self, "__dict__", None), dict) and (
            "_upcoming_mem_cache" in self.__dict__
            or hasattr(type(self), "reads")
            or isinstance(getattr(self, "pg_dsn", None), str)
        )
        if use_cache:
            lock, cache = self._upcoming_cache_store()
            with lock:
                hit = cache.get(cache_key)
            if hit is not None:
                cached_at, cached_stamp, cached_model = hit
                age = now - cached_at
                if age < UPCOMING_CACHE_FRESH_SECONDS and cached_stamp == stamp:
                    return cached_model.model_copy(deep=True)
                if age < UPCOMING_CACHE_STALE_SECONDS:
                    stale_fallback = cached_model.model_copy(deep=True)

        # Fast path: query Postgres biz.meetings directly BEFORE entering self._brief_run
        fast = self._upcoming_pg_fast(reader) if isinstance(getattr(self, "pg_dsn", None), str) else None
        if isinstance(fast, m.UpcomingMeetings):
            if use_cache:
                lock, cache = self._upcoming_cache_store()
                with lock:
                    cache[cache_key] = (time.monotonic(), stamp, fast.model_copy(deep=True))
            return fast

        try:
            got = self._brief_run(reader, lambda view: self._upcoming_cached(view, reader)) \
                or m.UpcomingMeetings(meetings=[])
            if use_cache:
                lock, cache = self._upcoming_cache_store()
                with lock:
                    cache[cache_key] = (time.monotonic(), stamp, got.model_copy(deep=True))
            return got
        except (br.CalendarNotRead, TimeoutError):
            if stale_fallback is not None:
                return stale_fallback
            # a failed search is never an empty calendar: the page offers to try again
            raise UserFacing("busy", "Your calendar could not be read just now. Try again "
                                     "in a minute.", 503) from None
        except UserFacing as exc:
            if exc.status == 503 and stale_fallback is not None:
                return stale_fallback
            raise

    def _upcoming_cached(self, view: Any, who: Any = None) -> m.UpcomingMeetings:
        """The reader's upcoming meetings as read last for them this hour (``page_key``:
        their policy, the store state and the exclusion; the hour, as the list starts
        now; the reader themself and the follow-up store as it stands, as each meeting
        carries the open action items this reader may see), when every source it shows
        still opens for them; else read now and kept."""
        from datetime import datetime, timezone
        from .backend import page_key
        from .page_parts import page_handles
        state_dir = getattr(self, "state_dir", None)
        hour = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H")
        with view._request():
            key = page_key(view, ("upcoming_meetings", hour, getattr(who, "key", None),
                                  _follow_up_stamp(state_dir) if who is not None else None))
        pg_provider = self.pg if getattr(self, "pg_dsn", None) and callable(getattr(self, "pg", None)) else None
        return self.page_cache.kept(view, key, lambda: upcoming_model(view, who, state_dir, pg=pg_provider),
                                    page_handles,
                                    copy=lambda model: model.model_copy(deep=True))
