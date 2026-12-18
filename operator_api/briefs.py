"""The app's meeting reads (``operating.briefs``): the upcoming meetings to prepare (each
linking to its prep brief, an Ask answer: ``preset_answers``), meeting follow-ups and
action items, record packs, approvals and reply triage, each read as the signed-in reader
(their own tool calls, their own trimmed alert list, their markings) on the read worker.
The weekly review and the meeting prep brief are not built here: each is one Ask answer
(``operator_api.preset_answers``)."""

from __future__ import annotations

from datetime import date
import logging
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
    clean_person,
    clean_subject,
    clean_text,
)

LOG = logging.getLogger("operator_api.briefs")
BRIEF_TIMEOUT_SECONDS = 90
UPCOMING_CACHE_FRESH_SECONDS = 60.0
UPCOMING_CACHE_STALE_SECONDS = 1800.0
UPCOMING_PG_TIMEOUT_MS = 5000


def _slim_source(source: m.Source) -> m.Source:
    """Omit redundant default ``/source?handle=...`` URL when ``handle`` is present:
    ``SourceChip`` computes ``sourceHref(source.handle)`` directly, while external URLs
    and ``&field=`` links are preserved verbatim."""
    url = source.open_url
    if source.handle and url and url.startswith("/source?handle=") and "&" not in url:
        return source.model_copy(update={"open_url": None})
    return source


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


def _held(view: Any) -> frozenset[str] | None:
    grant = getattr(getattr(view, "access", None), "grant", None)
    if grant is None:
        return None
    with view._request():
        return grant()[1]


# how long each reader's week took to build here (seconds, the last ``WEEKLY_TIMES_KEPT``):
# the estimate the page shows while a first review is built (an archive read is not a build).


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
        record = mf.seen(record, viewer)   # never an item marked hr for a reader without it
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
    raw = with_event_links(raw, who, state_dir)
    return m.UpcomingMeetings(
        meetings=[upcoming_entry(e) for e in raw],
        calendar_status=cal_status,
        calendar_note=cal_note,
    )


def with_event_links(raw: list, who: Any, state_dir: Any) -> list:
    """Each meeting with its own places, as the capture stored them (12-16 measure: the
    Postgres list read a join link only out of the location's text, so 2 of 2 of the owner's
    Teams meetings had no Join): ``join_url`` from the event's stored Teams join link when the
    row has none, and ``outlook_url`` the event in the reader's own Outlook calendar (the one
    resolver: only their own calendar's copy opens for them). A private event keeps neither."""
    from .card_evidence import link_reader
    from .source_links import calendar_join_urls, resolve_external_links_batch
    handles = {id(e): next((s.get("handle") for s in e.get("sources") or ()
                            if isinstance(s, Mapping) and str(s.get("handle") or "")
                            .startswith("calendar-event://")), None) for e in raw}
    wanted = [h for h in handles.values() if h]
    if not wanted or state_dir is None:
        return raw
    try:
        joins = calendar_join_urls(wanted, state_dir=Path(state_dir))
        links = resolve_external_links_batch([{"handle": h} for h in wanted],
                                             state_dir=Path(state_dir),
                                             reader=link_reader(None, who))
    except Exception:  # noqa: BLE001 - the meetings still show; their links are missing, logged
        LOG.warning("meeting links not resolved", exc_info=True)
        return raw
    out = []
    for e in raw:
        h = handles.get(id(e))
        if not h or e.get("private"):
            out.append(e)
            continue
        extra: dict[str, Any] = {}
        if not e.get("join_url") and e.get("online") and joins.get(h):
            extra["join_url"] = joins[h]
        if h in links:
            extra["outlook_url"] = links[h][0]
        out.append({**e, **extra} if extra else e)
    return out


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
        online=bool(e.get("online")), join_url=e.get("join_url"),
        outlook_url=e.get("outlook_url"), agenda=agenda,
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


def _as_day(value: Any) -> Optional[date]:
    """The calendar day of an ISO time (a need's ``at``); None when it is not one."""
    from datetime import datetime
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except ValueError:
        return None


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

    def _judged_replies(self, reader: Reader) -> Optional[dict[str, Any]]:
        """The reader's "needs my reply" list from the model's judgement: every message the
        per-person Autopilot pass chose work for (``needs_you``'s events: the reader's own
        directory ids and the role pools open to them), in the model's order, its title and
        reason as the line. The ``needs_my_reply`` rule is retired (12-09); nothing here
        reads a subject or a sender's shape to decide anything. None: the judgement could
        not be read now (said, never an empty list)."""
        from operating import needs_judgement as nj
        from .needs_you import _events
        try:
            got, part, answered = _events(self, reader)
        except Exception as exc:  # noqa: BLE001 - said as not read, never as none
            LOG.warning("replies: the judgement could not be read: %s", type(exc).__name__)
            return None
        if part.status in ("failed",):
            return None
        if not got and part.status != "ok":
            # nothing judged or read for them (the Autopilot queue not run, an item unreadable):
            # said as not read, never "no replies owed"
            return None
        today = self.today() if getattr(self, "today", None) else date.today()
        lines: list[dict[str, Any]] = []
        for n in nj.order(got):
            if n.source != "message" or n.key in answered:
                continue
            at = _as_day(n.at)
            days = max(0, (today - at).days) if at else 0
            sender = n.sender if "@" in (n.sender or "") else ""
            lines.append({
                "id": f"need:{n.event_id or n.key}", "kind": n.capability or "message",
                "summary": clean_text(": ".join(x for x in (n.title, " ".join(n.why)) if x),
                                      strip_email_noise=True),
                "channel": "teams" if n.channel.lower() == "teams" else "mail",
                "sent": n.at or None, "subject": None, "days": days, "records_named": {},
                "customer_tier": None, "chases": 0,
                "rank": [nj.WHEN_WORDS.index(n.when) if n.when in nj.WHEN_WORDS
                         else len(nj.WHEN_WORDS), 0, 0, min(days, 99)],
                "new_inquiry": False, "object_id": n.object_id or None,
                "citations": list(n.records),
                "draft": {"channel": "email", "status": "draft_not_sent", "sent": False,
                          "to": [{"address": sender}] if sender else [],
                          "subject": "", "body": ""},
            })
        return {"as_of": today.isoformat(), "total": len(lines), "lines": lines,
                "sent": 0, "writes": 0}

    def reply_triage(self, reader: Reader) -> m.ReplyTriage:
        raw = self._judged_replies(reader)
        if raw is None:
            raise alerts_not_read()
        lines = raw["lines"]
        decided = self._decided_at_source(lines)
        if decided:
            lines = [x for x in lines if str(x.get("object_id") or "") not in decided]
            raw = {**raw, "lines": lines, "total": len(lines)}
        self._with_drafts(reader, lines)
        for line in lines:
            card = reply_card(line)
            if card is not None:
                line["card_id"] = card["id"]
                line["offers"] = ca.offers(card)
        return m.ReplyTriage(**{k: v for k, v in raw.items() if k != "schema"})

    def _decided_at_source(self, lines: Iterable[Mapping[str, Any]]) -> set[str]:
        """The ``object_id`` of each line about a Mission Control approval that Mission
        Control no longer holds as pending (approved, rejected, withdrawn, superseded): the
        decision was made, so nothing is owed. An approval whose status is not read (no
        Postgres, not in ``biz.mission_control_items`` yet, a failed read) keeps its line."""
        wanted = {oid: gate for oid, gate in
                  ((str(x.get("object_id") or ""), mc_approval_gate(x.get("object_id")))
                   for x in lines) if gate}
        if not wanted:
            return set()
        provider = getattr(self, "pg", None)
        if not getattr(self, "pg_dsn", None) or not callable(provider):
            return set()
        try:
            pool = provider()
            if pool is None:
                return set()
            with pool.connection() as conn:
                rows = conn.execute(
                    "SELECT item_id, status FROM biz.mission_control_items "
                    "WHERE item_kind = 'approval' AND item_id = ANY(%s)",
                    (sorted(set(wanted.values())),)).fetchall()
        except Exception:  # noqa: BLE001 - unread status keeps the line
            LOG.warning("mission control approval status not read", exc_info=True)
            return set()
        status = {str(gate): str(st or "").strip().lower() for gate, st in rows}
        return {oid for oid, gate in wanted.items()
                if status.get(gate) not in (None, "", "pending")}

    def _with_drafts(self, reader: Reader, lines: list[dict[str, Any]]) -> None:
        """The model's drafts the background job kept for these lines (``reply_drafts``), in
        place: read, never waited on; the holding sentence stays until one is ready."""
        from operating import reply_drafts as rd
        rd.attach(lines, rd.kept_for(getattr(self, "state_dir", None), self._my_oids(reader),
                                     lines))

    def reply_card_of(self, reader: Reader, card_id: str) -> Optional[dict[str, Any]]:
        """The reply card ``card_id`` rebuilt from this reader's own list (None: gone)."""
        raw = self._judged_replies(reader)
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
        # None: no time limit
        return self.reads.run(reader, job, timeout=timeout,  # type: ignore
                              priority=priority, long=long or priority >= ENRICH_PRIORITY)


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


def mc_approval_gate(object_id: Any) -> Optional[str]:
    """The Mission Control approval gate id an ``MCApproval`` object id names
    (``MCApproval:<table>:{"id": "apg_...", ...}``), else None."""
    import json
    text = str(object_id or "")
    type_name, _, rest = text.partition(":")
    if type_name != "MCApproval":
        return None
    _, _, key = rest.partition(":")
    try:
        gate = json.loads(key).get("id") if key.startswith("{") else None
    except (ValueError, AttributeError):
        return None
    return str(gate) if gate else None
