"""The meeting reads shared by the app: the reader's upcoming meetings (``upcoming_meetings``,
``upcoming_meetings_pg``), the alert-section helpers the daily QC and audit packs use
(``operating.briefs_qc``) and the people exclusion the calendar reads with.

Everything is read as ONE reader: their own tool calls (``call``: ``plx.object``,
``plx.around``, ``plx.find`` dispatched as the reader, so every permission rule is the
primitives'), their own trimmed alert inbox, and only values whose markings the reader holds
(``held``). What could not be read becomes a section state and a typed gap, never a silent
empty section.

The meeting prep brief and the weekly operations review are not built here (owner 12-09: no
templates): each is one Ask answer written by the model as the person
(``operator_api.preset_answers``).

Evidence label of tests: ``isolated-fixture``.
"""

from __future__ import annotations
from operating.crypto.comms import relation as _comms_rel

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import re
from typing import Any, Callable, Iterable, Mapping, Sequence

from operating.cited_reads import CitedReads, text_of
from . import time_window

FINANCE = "finance"
MAX_ROWS = 10            # rows a section lists (the rest is "more", counted visibly)
MAX_SOURCES = 5          # citations one row or figure carries
MAX_TEXT = 160           # a subject or number as shown (untrusted text, clipped)
UPCOMING_DAYS = 14
BUDGET_SECONDS = 15.0     # each brief answers well under 20 s on the live store
MAX_LINKED = 200         # ids one hop reads (more: read_truncated)
MAX_READS = 150          # records one section reads one by one (the time budget bounds it too)

MEETING_TYPES = ("CalendarEvent", "Meeting")
PARTY_TYPES = ("Customer", "Supplier")
# The links from a meeting record to its outside parties (only those the schema declares
# are walked).
PARTY_LINKS = {"CalendarEvent": ("CalendarEvent.with_customer", "CalendarEvent.with_supplier"),
               "Meeting": ("Meeting.with_customer", "Meeting.with_supplier")}
# A late alert older than this is a stale record, not a current slip: Home folds it under
# "Older" (``operator_api.home_needs`` imports it).
STALE_ALERT_DAYS = 30
ITEM_NOTE = ("Your item access could not be checked, so nothing is shown here; this section "
             "may still have items.")
PRIORITY = {"high": 0, "medium": 1, "low": 2}


Call = Callable[[str, Mapping[str, Any]], Mapping[str, Any]]
Decide = Callable[[Sequence[str]], Mapping[str, Any]]


# ------------------------------------------------------------------------------- helpers

def type_of(object_id: str) -> str:
    if not isinstance(object_id, str):
        return ""
    if object_id.startswith("calendar-event://"):
        return "CalendarEvent"
    return object_id.split(":", 1)[0]


def _marks(value: Any) -> list[str] | None:
    if value is None:
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if isinstance(value, (list, tuple)) and all(isinstance(v, str) for v in value):
        return list(value)
    return None   # unreadable markings: no reader holds them


def held_all(markings: Any, held: frozenset[str]) -> bool:
    marks = _marks(markings)
    return marks is not None and set(marks) <= held


def _clip(value: Any, n: int = MAX_TEXT) -> str | None:
    words = text_of(value)
    if words is None:
        return None
    words = " ".join(str(words).split())[:n]
    return words or None


def _day(value: Any) -> date | None:
    raw = text_of(value)
    if not raw:
        return None
    return time_window.business_day(raw)


def _money(amount: Decimal) -> str:
    return format(amount.quantize(Decimal("0.01")), "f")


class Reads:
    """The reader's reads for one brief: ``CitedReads`` (budget, paging, typed gaps) with
    every cell checked against ``held``. Withheld counts are never passed on."""

    def __init__(self, call: Call, held: Iterable[str], *, budget_seconds: float | None,
                 clock: Callable[[], float] | None = None,
                 declared: frozenset[str] | None = None) -> None:
        kw: dict[str, Any] = {"budget_seconds": budget_seconds}
        if clock is not None:
            kw["clock"] = clock
        self.cited = CitedReads(lambda name, args, _actor: call(name, args), None,
                                max_records=MAX_LINKED, **kw)
        self.call = call
        self.held = frozenset(held)
        self.declared = declared
        self.today = datetime.now(timezone.utc).date()
        self._labels: dict[str, tuple[str, str | None]] = {}

    def finance(self) -> bool:
        return FINANCE in self.held

    def declares(self, link_type: str) -> bool:
        return self.declared is None or link_type in self.declared

    def cell(self, record: Any, *names: str) -> tuple[Any, str | None]:
        """(value, citation) of the first of ``names`` this reader holds the markings of."""
        for name in names:
            cell = (record.values or {}).get(name) if record is not None else None
            if not cell or cell.get("value") is None:
                continue
            if not held_all(cell.get("markings"), self.held):
                continue
            handle = (cell.get("citation") or {}).get("l1_handle")
            return cell["value"], handle if isinstance(handle, str) else None
        return None, None

    def linked(self, oid: str, link_type: str, direction: str = "reverse") -> list[str]:
        if not self.declares(link_type):
            return []
        return self.cited.around(oid, link_type, direction) or []

    def possible(self, oid: str, link_type: str) -> list[str]:
        """Lead-tier matches only (``possibly_related``): never a party."""
        if not self.declares(link_type) or self.cited.over():
            return []
        out = self.call("plx.around", {"from": oid, "path": [
            {"link_type": link_type, "direction": "forward"}]})
        rel = (out or {}).get("possibly_related") if isinstance(out, Mapping) else None
        return [o["object_id"] for o in (rel or {}).get("objects") or ()
                if isinstance(o, Mapping) and isinstance(o.get("object_id"), str)]

    def read(self, oid: str, props: Sequence[str] | None = None) -> Any:
        if self.cited.over():
            return None
        return self.cited.read(oid, props)

    def label(self, oid: str) -> tuple[str, str | None]:
        """The record's display words as this reader reads them, and its citation."""
        if oid in self._labels:
            return self._labels[oid]
        out = self.call("plx.object", {"object_id": oid}) if not self.cited.over() else None
        obj = (out or {}).get("object") if isinstance(out, Mapping) else None
        display = (obj or {}).get("display")
        words = _clip(display)
        handle = None
        if isinstance(display, Mapping):
            origin = display.get("origin") or {}
            handle = origin.get("citation") if isinstance(origin.get("citation"), str) else None
        res = (words or type_of(oid), handle)
        if obj is not None:
            self._labels[oid] = res
        return res

    def gaps(self) -> list[dict[str, str]]:
        """The typed gaps of the reads, without any count of what was withheld."""
        never = ("withheld_from_reader", "nothing_visible")
        return [dict(g) for g in self.cited.gaps
                if g.get("code") not in never and g.get("state") != "inaccessible"]


def _source(handle: str | None) -> list[dict[str, str]]:
    return [{"handle": handle}] if isinstance(handle, str) and handle else []


def _row(label: str, *, detail: str | None = None, day: date | None = None,
         amount: tuple[Decimal, str] | None = None, object_id: str | None = None,
         sources: Iterable[str | None] = (), who: str | None = None) -> dict[str, Any]:
    handles = list(dict.fromkeys(h for h in sources if isinstance(h, str) and h))
    return {"label": label[:MAX_TEXT], "detail": detail, "date": day.isoformat() if day else None,
            "who": who,
            "amount": ({"amount": _money(amount[0]), "currency": amount[1]} if amount else None),
            "object_id": object_id, "sources": [{"handle": h} for h in handles[:MAX_SOURCES]]}


def _section(key: str, title: str, rows: list[dict[str, Any]], *, state: str | None = None,
             note: str | None = None, figures: list[dict[str, Any]] | None = None,
             partial: bool = False, limit: int = MAX_ROWS) -> dict[str, Any]:
    # every row is kept here: ``finish`` decides them for the reader, then truncates to
    # ``limit`` (a row the reader may not open is never counted in "more")
    return {"key": key, "title": title, "state": state, "note": note, "rows": list(rows),
            "more": 0, "figures": figures or [], "_partial": partial, "_limit": limit}


def _handles_of(item: Mapping[str, Any]) -> list[str]:
    return [s["handle"] for s in item.get("sources") or () if isinstance(s, Mapping)
            and isinstance(s.get("handle"), str)]


def finish(sections: list[dict[str, Any]], decide: Decide | None, reads: "Reads"
           ) -> list[dict[str, Any]]:
    """Decide every row and figure for the reader on all its citations (``decide``: None
    means the reader's reads were decided already), drop what it may not open, then
    truncate to each section's limit (``MAX_ROWS``) and set its state. A decision that
    fails withholds every section (fail closed)."""
    refused: set[str] | None = set()
    if decide is not None:
        handles = sorted({h for s in sections for item in s["rows"] + s["figures"]
                          for h in _handles_of(item)})
        try:
            decided = decide(handles) if handles else {}
            refused = {h for h in handles if not isinstance(decided, Mapping)
                       or h not in decided or decided[h] is not None}
        except Exception:  # noqa: BLE001 - an undecidable item is never shown
            refused = None
            reads.cited.add({"code": "read_failed", "state": "unknown",
                             "subject": "item access",
                             "detail": "the reader's item access could not be checked; "
                                       "no section is shown"})
    out = []
    for s in sections:
        partial = s.pop("_partial", False)
        limit = s.pop("_limit", MAX_ROWS)
        if refused is None and s["state"] is None and (s["rows"] or s["figures"]):
            s.update(state="unread", note=ITEM_NOTE, rows=[], figures=[])
        if refused:
            s["rows"] = [r for r in s["rows"] if not set(_handles_of(r)) & refused]
            s["figures"] = [dict(f, value=None, previous=None, delta=None, sources=[],
                                 note="not readable for you")
                            if set(_handles_of(f)) & refused else f for f in s["figures"]]
        rows = s["rows"]
        s["rows"], s["more"] = rows[:limit], max(0, len(rows) - limit)
        if s["state"] is None:
            s["state"] = "partial" if partial else (
                "shown" if rows or s["figures"] else "empty")
        out.append(s)
    return out


# ------------------------------------------------------------------------------- alerts

def _cite_handles(gap: Mapping[str, Any]) -> list[str]:
    out: list[str] = []
    for group in gap.get("groups") or ():
        for cite in group or ():
            if isinstance(cite, (list, tuple)) and cite and isinstance(cite[0], str):
                out.append(cite[0])
    for cite in gap.get("citations") or ():
        if isinstance(cite, str) and cite:
            out.append(cite)
    return list(dict.fromkeys(out))


def alert_label(kind: str) -> str:
    try:
        from operating import briefing as bf
        spec = bf.EVENT_TYPES.get(bf.TYPE_OF_KIND.get(kind, ""), {})
        return str(spec.get("label") or kind.replace("_", " "))
    except Exception:  # noqa: BLE001
        return kind.replace("_", " ")


def _carried_note_re() -> Any:
    """Every not-current note the alert list appends to a finding's words
    (``proactive_engine_inbox.CARRIED_WORDS``, in parentheses): a brief says it once per
    section or review (``carried_note``), never on every row."""
    from operating.proactive_engine_inbox import CARRIED_WORDS
    alts = "|".join(re.escape(w).replace(r"\{checked\}", "[^)]*").replace(r"\{failed\}", "[^)]*")
                    for w in CARRIED_WORDS.values())
    return re.compile(r"\s*\((?:" + alts + r")\)", re.IGNORECASE)


_BRIEF_RECHECK_NOTE_RE = _carried_note_re()
# why a carried alert is not current, said once over the alerts it holds for.
# Internal rule-version updates (``older_code``) are omitted from executive briefs: every
# deploy bumps rule hashes across ~1,800 historical alerts, which is internal engineering
# telemetry rather than a data-freshness problem for the CEO.
CARRIED_SAID = {"older_data": "last checked before the newest data came in",
                "check_failed": "from a check that failed",
                "check_incomplete": "from a check that did not finish"}


def carried_note(gaps: Iterable[Mapping[str, Any]]) -> str | None:
    """One sentence for the alerts that are not current (their ``carried``): how many, why,
    and when the oldest of them was last checked; None when every one is current."""
    from operating import briefing as bf
    stamps: dict[str, list[str]] = {}
    for g in gaps:
        c = g.get("carried")
        if isinstance(c, Mapping) and c.get("reason") in CARRIED_SAID:
            stamps.setdefault(c["reason"], []).append(str(c.get("last_checked") or ""))
    parts = []
    for reason, said in sorted(stamps.items()):
        n = len(said)
        oldest = bf.at_words(min((t for t in said if t), default=None))
        parts.append(f"{n} {'alert' if n == 1 else 'alerts'} {CARRIED_SAID[reason]}"
                     + (f" (the oldest was checked {oldest})" if oldest else ""))
    return ("These may be out of date: " + "; ".join(parts) + ".") if parts else None
_BRIEF_RAW_TABLES: tuple[tuple[Any, str], ...] = (
    (re.compile(r"\bSage\s+Oe\s+invoice\s+(?:header|detail)s?\b", re.IGNORECASE), "Sage sales invoices"),
    (re.compile(r"\bSage\s+Oe\s+order\s+(?:header|detail)s?\b", re.IGNORECASE), "Sage sales orders"),
    (re.compile(r"\bSage\s+Ar\s+customers?\b", re.IGNORECASE), "Sage customers"),
    (re.compile(r"\bSage\s+Po\s+purchase\s+order(?:s|\s+header|\s+detail)?\b", re.IGNORECASE), "Sage purchase orders"),
    (re.compile(r"\bsage\.oe_inv_[hd]\b", re.IGNORECASE), "Sage sales invoices"),
    (re.compile(r"\bsage\.oe_ord_[hd]\b", re.IGNORECASE), "Sage sales orders"),
)


def _clean_brief_prose(text: Any) -> str:
    """Strip internal rule-recheck annotations and raw ERP table names from Weekly Review
    and brief prose."""
    out = str(text or "").strip()
    if not out:
        return ""
    out = _BRIEF_RECHECK_NOTE_RE.sub("", out)
    for pat, repl in _BRIEF_RAW_TABLES:
        out = pat.sub(repl, out)
    return " ".join(out.split()).strip()


def _alert_subject_from_gap(g: Mapping[str, Any], reads: Any = None) -> str:
    """Build a concrete, human-readable subject identifier (batch code, assembly order,
    product, customer, PO/SO number) for a Weekly Review / brief alert row so rows never
    render anonymously as 10 identical generic alert labels."""
    parts: list[str] = []
    ev = g.get("event") if isinstance(g.get("event"), Mapping) else {}
    subj = str(g.get("subject_label") or "").strip()
    oid = g.get("object_id") if isinstance(g.get("object_id"), str) else None

    for key, prefix in (
        ("batch_code", "Batch "),
        ("lot_number", "Lot "),
        ("assembly_order", "AO "),
        ("assembly_number", "AO "),
        ("work_order", "WO "),
        ("po_number", "PO "),
        ("order_number", "SO "),
        ("invoice_number", "Invoice "),
        ("document_number", "Doc "),
    ):
        val = str(ev.get(key) or "").strip()
        if val:
            label = val if val.lower().startswith(prefix.strip().lower()) else f"{prefix}{val}"
            parts.append(label)
            break

    if not parts and subj:
        parts.append(subj)
    elif not parts and oid:
        if reads is not None and callable(getattr(reads, "label", None)):
            try:
                resolved_label = str(reads.label(oid)[0] or "").strip()
                if resolved_label and resolved_label != oid:
                    parts.append(resolved_label)
            except Exception:  # noqa: BLE001 - fall back to object_id tail
                pass
        if not parts and ":" in oid:
            otype, tail = oid.split(":", 1)
            code = tail.rsplit(":", 1)[-1].strip()
            if code and not re.fullmatch(r"[0-9a-f-]{24,36}", code, re.I):
                parts.append(f"{otype} {code}" if otype in ("Batch", "Lot") and not code.lower().startswith(otype.lower()) else code)

    product = str(ev.get("product") or ev.get("item_name") or ev.get("product_name") or "").strip()
    customer = str(ev.get("customer") or ev.get("customer_name") or "").strip()
    supplier = str(ev.get("supplier") or ev.get("supplier_name") or "").strip()
    primary_low = " ".join(parts).lower()
    if product and product.lower() not in primary_low:
        parts.append(product)
    party = customer or supplier
    if party and party.lower() not in " ".join(parts).lower():
        parts.append(party)
    return " — ".join(p for p in parts if p)


def _alert_rows(gaps: Iterable[Mapping[str, Any]], reads: Any = None) -> list[dict[str, Any]]:
    ranked = sorted(gaps, key=lambda g: (
        PRIORITY.get(str((g.get("follow_up") or {}).get("priority")), 3),
        -int((g.get("follow_up") or {}).get("days_late") or 0), str(g.get("id"))))
    out: list[dict[str, Any]] = []
    for g in ranked:
        kind_lbl = alert_label(str(g.get("kind")))
        detail = _clip(_clean_brief_prose(g.get("summary")), 300)
        subj = _alert_subject_from_gap(g, reads=reads) if reads is not None else ""
        if subj:
            label = subj if subj.lower() in detail.lower() else f"{kind_lbl}: {subj}"
            if kind_lbl.lower() in subj.lower():
                label = subj
        else:
            label = kind_lbl
        out.append(_row(
            _clip(label, MAX_TEXT) or kind_lbl,
            detail=detail,
            object_id=g.get("object_id") if isinstance(g.get("object_id"), str) else None,
            sources=_cite_handles(g),
        ))
    return out


UNREAD_NOTE = ("Your alert list could not be read, so nothing is shown here; this section "
               "may still have items.")


def alerts_read(alerts: Mapping[str, Any] | None, reads: "Reads") -> bool:
    """Whether the reader's alert list read; when not, a ``read_failed`` gap says so."""
    if isinstance(alerts, Mapping) and alerts.get("status") == "read":
        return True
    status = alerts.get("status") if isinstance(alerts, Mapping) else None
    reads.cited.add({"code": "read_failed", "state": "unknown", "subject": "alert list",
                     "detail": f"the alert list did not read (status {str(status)[:40]}); "
                               "the alert sections could not be read"})
    return False


def _alert_section(key: str, title: str, gaps: Iterable[Mapping[str, Any]], read: bool, *,
                   limit: int | None = None, note: str | None = None,
                   figures: list[dict[str, Any]] | None = None,
                   reads: Any = None, carried: bool = True) -> dict[str, Any]:
    """A section of alerts; ``carried``: its own note says which are not current
    (``carried_note``; False when the brief says it once for every section)."""
    if not read:
        return _section(key, title, [], state="unread", note=UNREAD_NOTE)
    gaps = list(gaps)
    rows = _alert_rows(gaps, reads=reads)
    said = " ".join(p for p in (_clean_brief_prose(note) if note else None,
                                carried_note(gaps) if carried else None) if p) or None
    return _section(key, title, rows[:limit] if limit else rows, note=said, figures=figures)


def gate_alerts(gaps: list[Mapping[str, Any]], decide: Decide | None
                ) -> list[Mapping[str, Any]] | None:
    """The alerts whose every citation this reader may open (``decide``), before anything
    is counted; None when the decision fails (the alert sections are then unread)."""
    if decide is None or not gaps:
        return gaps
    handles = sorted({h for g in gaps for h in _cite_handles(g)})
    try:
        decided = decide(handles)
        refused = {h for h in handles if h not in decided or decided[h] is not None}
    except Exception:  # noqa: BLE001
        return None
    return [g for g in gaps if not set(_cite_handles(g)) & refused]


def visible_alerts(alerts: Mapping[str, Any] | None) -> list[Mapping[str, Any]]:
    """The reader's trimmed inbox alerts (already decided for this reader), only well-formed
    ones carrying a citation."""
    if not isinstance(alerts, Mapping) or alerts.get("status") != "read":
        return []
    out: list[Mapping[str, Any]] = []
    for g in alerts.get("gaps") or ():
        if not (isinstance(g, Mapping) and isinstance(g.get("kind"), str) and _cite_handles(g)):
            continue
        out.append(g)
    return out


# ------------------------------------------------------------------------ people guard

def people_unavailable(people: Any) -> str | None:
    """Why the people exclusion cannot decide now (None: it can). No guard at all is
    unavailable: the sections that rest on people's mail, chats and meetings fail closed."""
    if people is None:
        return "exclusion_not_loaded"
    try:
        code = getattr(people, "unavailable")
    except Exception:  # noqa: BLE001
        return "exclusion_not_loaded"
    return str(code) if code else None


def env_people() -> Any:
    """The people exclusion as the passes load it (environment, then the protected env
    file); None when it cannot be built (fail closed)."""
    try:
        from integrations.people_exclusion import PeopleExclusion, environ_with_exclusion
        return PeopleExclusion.from_env(environ_with_exclusion())
    except Exception:  # noqa: BLE001
        return None


import re as _re


UPCOMING_PROPS = ("subject", "start", "end", "is_cancelled", "is_all_day", "location",
                  "body_preview", "content", "organizer", "attendees", "is_online_meeting",
                  "online_meeting", "is_organizer", "mailbox", "ical_uid")
MAX_AGENDA = 600          # agenda words shown per meeting (the capture keeps 2,000 at most)
MAX_ATTENDEES = 40
MAX_OWN_IDS = 8           # the reader's addresses and object ids their meetings are found by
JOIN_PREFIX = "https://teams.microsoft.com/"


# Where an invitation's join-and-dial-in footer starts (Teams, Zoom, Webex, Google Meet):
# the meeting's own words are what comes before it; the join link is its own button.
_INVITE_FOOTER = _re.compile(
    r"_{8,}|Microsoft Teams (?:meeting|Need help)|Join (?:Zoom Meeting|the meeting now|on your "
    r"computer|Webex meeting|with Google Meet)|-::~:~::", _re.IGNORECASE)


def _agenda(value: Any) -> str | None:
    """A meeting's agenda words: its body before the invitation footer, clipped; None when
    the body is only that footer."""
    words = text_of(value)
    if words is None:
        return None
    return _clip(_INVITE_FOOTER.split(str(words), maxsplit=1)[0], MAX_AGENDA)


def _json_cell(value: Any) -> Any:
    """A json property's value as data: the store hands it back as data or as its text."""
    if isinstance(value, (list, Mapping)) and not (isinstance(value, Mapping)
                                                   and "untrusted_text" in value):
        return value
    words = text_of(value)
    if not isinstance(words, str) or not words.strip():
        return None
    try:
        return json.loads(words)
    except ValueError:
        return None


def _invitee(raw: Any, role: str) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    name, address = _clip(raw.get("name"), 120), _clip(raw.get("address"), 254)
    if not name and not address:
        return None
    kind = (_clip(raw.get("type"), 32) or "").lower()
    response = (_clip(raw.get("response"), 32) or "").lower()
    return {"name": name or address, "address": address,
            "role": role if role == "organizer" else (kind if kind in (
                "required", "optional", "resource") else "required"),
            "response": response if response in ("accepted", "declined",
                                                  "tentativelyaccepted", "none",
                                                  "notresponded", "organizer") else None}


def _invitees(reads: "Reads", record: Any, people: Any) -> tuple[bool, dict | None, list]:
    """(keep the event, organizer, attendees) as this reader may see them. An address the
    people exclusion names, or one it cannot decide, drops the whole event (as the capture
    does); a mailbox's own domain marks who is inside the company."""
    org_raw, o_handle = reads.cell(record, "organizer")
    att_raw, a_handle = reads.cell(record, "attendees")
    mailbox, _ = reads.cell(record, "mailbox")
    organizer = _invitee(_json_cell(org_raw), "organizer")
    listed = _json_cell(att_raw)
    attendees = [a for a in (_invitee(x, "attendee") for x in (
        listed if isinstance(listed, list) else ())[:MAX_ATTENDEES]) if a]
    # the company's own mail domains: the mailbox's when it is an address, else the ones
    # the exclusion's directory holds (a mailbox named by its object id has no domain:
    # read as one, every person was marked outside the company)
    box = str(text_of(mailbox) or "")
    homes = {box.rpartition("@")[2].lower()} if "@" in box else _home_domains(people)
    for person in [organizer, *attendees]:
        if person is None or not person["address"]:
            continue
        try:
            if people.is_excluded(person["address"]):
                return False, None, []
        except Exception:  # noqa: BLE001 - undecidable: never shown
            return False, None, []
        domain = person["address"].rpartition("@")[2].lower()
        person["outside"] = bool(homes and domain and domain not in homes)
    org_address = (organizer or {}).get("address")
    attendees = [a for a in attendees if not org_address or a["address"] != org_address]
    if organizer is not None:
        organizer["sources"] = _source(o_handle)
    for person in attendees:
        person["sources"] = _source(a_handle)
    return True, organizer, attendees


def _home_domains(people: Any) -> set[str]:
    """The company's mail domains as the exclusion's directory holds them (none known:
    nobody is marked outside)."""
    try:
        return {str(d).lower() for d in people.known_domains()}
    except Exception:  # noqa: BLE001 - no directory: unknown, never guessed
        return set()


def _own(record: Any, reads: "Reads", reader: frozenset[str]) -> bool:
    """Whether the event is the reader's: its mailbox is theirs, or one of their addresses
    organizes or attends it (``reader``: their lowercase addresses and object ids)."""
    mailbox, _ = reads.cell(record, "mailbox")
    if str(text_of(mailbox) or "").strip().lower() in reader:
        return True
    org_raw, _ = reads.cell(record, "organizer")
    att_raw, _ = reads.cell(record, "attendees")
    listed = _json_cell(att_raw)
    people = [_json_cell(org_raw), *(listed if isinstance(listed, list) else ())]
    return any(isinstance(p, Mapping) and str(p.get("address") or "").strip().lower()
               in reader for p in people)


def _join_url(raw: Any) -> str | None:
    online = _json_cell(raw)
    url = online.get("join_url") if isinstance(online, Mapping) else None
    return url if isinstance(url, str) and url.startswith(JOIN_PREFIX) and len(url) <= 4096 \
        else None


class CalendarNotRead(RuntimeError):
    """The calendar search failed or ran out of time before it found anything: what it
    would list is unknown, never "no meetings" (owner walk 11-17 P4: the Meetings page said
    "No meetings today or in the next two weeks" over 195 captured events)."""


def upcoming_meetings(call: Call, held: Iterable[str], *, now: datetime | None = None,
                      days: int = UPCOMING_DAYS, limit: int = 60, people: Any = None,
                      since: datetime | None = None,
                      reader: Iterable[str] | None = None) -> list[dict[str, Any]]:
    """Calendar events from ``since`` (default: now) to ``days`` days ahead this reader may
    read, soonest first: subject, start and end, where (room or Teams), the organizer and
    attendees with their invite role and response, the agenda words, and the customers and
    suppliers the event is linked to, each cited.

    ``reader`` (their addresses and object ids): only the reader's own meetings (``_own``),
    each once: one meeting held in several mailboxes the reader may read (the same iCal
    UID and start) is listed once, from the reader's own mailbox when it is there. A
    reader who may read every calendar was shown everyone's focus time and lunch, each
    shared meeting once per mailbox (owner walk 11-17).

    People fail closed: with the exclusion unavailable no organizer, attendee or agenda is
    shown (``people_withheld``); an event naming an excluded or undecidable address is not
    listed at all. A private or confidential event shows its time only. A search that
    failed, or found nothing before its time ran out, raises ``CalendarNotRead``."""
    now = now or datetime.now(timezone.utc)
    since = since or now
    reads = Reads(call, held, budget_seconds=BUDGET_SECONDS, declared=None)
    end = now + timedelta(days=days)
    blocked = people_unavailable(people)
    window = [
        {"property": "start", "op": "gte", "value": since.strftime("%Y-%m-%dT%H:%M:%S")},
        {"property": "start", "op": "lt", "value": end.strftime("%Y-%m-%dT%H:%M:%S")}]
    own_ids = frozenset(str(r).strip().lower() for r in reader if str(r).strip()) \
        if reader is not None else None
    ids: list[str] | None
    if not own_ids:
        ids = reads.cited.find("CalendarEvent", window, empty_gap=False)
    else:
        # the reader's own events found by who they are (their mailbox; an address of
        # theirs in the organizer or the attendees), each then read and checked
        # (``_own``): reading every event the reader may read one by one took 15 s for
        # the owner's 81 (11-17), and past ``max_records`` would cut theirs off
        ids = []
        for ident in sorted(own_ids)[:MAX_OWN_IDS]:
            narrow = [("organizer", "contains"), ("attendees", "contains")] if "@" in ident \
                else [("mailbox", "eq")]
            for prop, op in narrow:
                found = reads.cited.find("CalendarEvent", [*window, {
                    "property": prop, "op": op, "value": ident}], empty_gap=False)
                if found is None:
                    ids = None
                    break
                ids += [i for i in found if i not in ids]
            if ids is None:
                break
    if ids is None or (not ids and reads.cited.over()):
        raise CalendarNotRead("calendar search " + ("failed" if ids is None else "timed out"))
    out = []
    seen: dict[tuple[str, str], int] = {}   # (iCal UID, start) -> its index in ``out``
    for oid in ids[:MAX_READS]:
        record = reads.read(oid, UPCOMING_PROPS)
        start, s_handle = reads.cell(record, "start")
        cancelled, _ = reads.cell(record, "is_cancelled")
        if start is None or str(text_of(cancelled)).lower() == "true":
            continue
        if own_ids is not None and not _own(record, reads, own_ids):
            continue
        uid = str(text_of(reads.cell(record, "ical_uid")[0]) or "")
        twin = seen.get((uid, str(text_of(start)))) if uid else None
        box = str(text_of(reads.cell(record, "mailbox")[0]) or "").strip().lower()
        if twin is not None and not (own_ids is not None and box in own_ids):
            continue   # held in another mailbox already listed
        organizer, attendees = None, []
        if not blocked:
            keep, organizer, attendees = _invitees(reads, record, people)
            if not keep:
                continue
        subject, _ = reads.cell(record, "subject")
        finish, _ = reads.cell(record, "end")
        content, _ = reads.cell(record, "content")
        private = str(text_of(content) or "") == "withheld_sensitivity"
        location, l_handle = reads.cell(record, "location")
        agenda, g_handle = reads.cell(record, "body_preview")
        online, _ = reads.cell(record, "is_online_meeting")
        join, _ = reads.cell(record, "online_meeting")
        all_day, _ = reads.cell(record, "is_all_day")
        mine, _ = reads.cell(record, "is_organizer")
        parties = []
        if not private:
            for link in PARTY_LINKS["CalendarEvent"]:
                for party in reads.linked(oid, link, "forward"):
                    if type_of(party) in PARTY_TYPES and party not in {
                            p["object_id"] for p in parties}:
                        parties.append({"object_id": party, "type": type_of(party),
                                        "label": reads.label(party)[0]})
        show_people = not blocked and not private
        if uid:
            seen[(uid, str(text_of(start)))] = len(out) if twin is None else twin
        entry = {
            "object_id": oid, "label": _clip(subject) or "(no subject)",
            "start": text_of(start), "end": text_of(finish),
            "all_day": str(text_of(all_day)).lower() == "true",
            "location": None if private else _clip(location, 200),
            "online": str(text_of(online)).lower() == "true",
            "join_url": None if private else _join_url(join),
            "agenda": _agenda(agenda) if show_people else None,
            "organizer": organizer if show_people else None,
            "attendees": attendees if show_people else [],
            "is_organizer": str(text_of(mine)).lower() == "true",
            "private": private, "people_withheld": bool(blocked),
            "parties": parties,
            "sources": _dedupe(_source(s_handle) + (
                _source(l_handle) if location is not None and not private else []) + (
                _source(g_handle) if agenda is not None and show_people else []))}
        if twin is None:
            out.append(entry)
        else:
            out[twin] = entry   # the reader's own mailbox's copy of a meeting listed
    out.sort(key=lambda e: e["start"] or "")
    return out[:limit]


def _marks_allowed(rec_marks: Any, held: frozenset[str]) -> bool:
    """Whether every marking in ``rec_marks`` (each a JSON array string or list) is in
    ``held``. Fail closed on any malformed entry."""
    if not rec_marks:
        return True
    for entry in rec_marks:
        if entry is None:
            continue
        if isinstance(entry, str):
            raw = entry.strip()
            if not raw or raw == "[]":
                continue
            try:
                parsed = json.loads(raw)
            except ValueError:
                return False
            if not isinstance(parsed, list):
                return False
            marks = parsed
        elif isinstance(entry, (list, tuple, set, frozenset)):
            marks = entry
        else:
            return False
        for mk in marks:
            if mk and str(mk) not in held:
                return False
    return True


def _pg_join_url(location: Any) -> str | None:
    if not isinstance(location, str):
        return None
    m = _re.search(r"https://teams\.microsoft\.com/[^\s<>\"']+", location)
    if not m:
        return None
    url = m.group(0).rstrip(".,;)")
    return url if url.startswith(JOIN_PREFIX) and len(url) <= 4096 else None


def _pg_iso(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        if val.tzinfo is None:
            val = val.replace(tzinfo=timezone.utc)
        return val.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    text = str(val).strip()
    return text or None


def _pg_parties(pg: Any, customer_handles: set[str], supplier_handles: set[str]
                ) -> dict[str, dict[str, str]]:
    """Resolve ``biz.meetings`` customer/supplier handles into ``{handle: {object_id, type, label}}``."""
    out: dict[str, dict[str, str]] = {}
    all_handles = sorted(customer_handles | supplier_handles)
    if not all_handles:
        return out
    try:
        # Resolve display names from biz.customers / biz.suppliers and object_ids from
        # ontology.object_versions when present.
        names: dict[str, tuple[str, str]] = {}
        if customer_handles and pg.execute("SELECT to_regclass('biz.customers')").fetchone()[0] is not None:
            for h, name in pg.execute(
                "SELECT handle, name FROM biz.customers WHERE handle = ANY(%s)",
                (sorted(customer_handles),),
            ).fetchall():
                if h:
                    names[str(h)] = ("Customer", str(name or "").strip())
        if supplier_handles and pg.execute("SELECT to_regclass('biz.suppliers')").fetchone()[0] is not None:
            for h, name in pg.execute(
                "SELECT handle, name FROM biz.suppliers WHERE handle = ANY(%s)",
                (sorted(supplier_handles),),
            ).fetchall():
                if h:
                    names[str(h)] = ("Supplier", str(name or "").strip())
        oid_by_handle: dict[str, tuple[str, str]] = {}
        if pg.execute("SELECT to_regclass('ontology.object_versions')").fetchone()[0] is not None \
                and pg.execute("SELECT to_regclass('ontology.objects')").fetchone()[0] is not None:
            for h, oid, otype in pg.execute(
                "SELECT v.l1_handle, o.object_id, o.object_type "
                "FROM ontology.object_versions v "
                "JOIN ontology.objects o ON o.object_id = v.object_id "
                "WHERE v.l1_handle = ANY(%s) AND v.superseded_at IS NULL "
                "ORDER BY v.l1_handle, o.object_id",
                (all_handles,),
            ).fetchall():
                if h and str(h) not in oid_by_handle:
                    oid_by_handle[str(h)] = (str(oid), str(otype))
        for h in all_handles:
            kind, label = names.get(h, ("Customer" if h in customer_handles else "Supplier", ""))
            oid, otype = oid_by_handle.get(h, (f"{kind}:pg:{h}", kind))
            if otype in PARTY_TYPES:
                out[h] = {"object_id": oid, "type": otype, "label": label or otype}
    except Exception:  # noqa: BLE001 - party links are enrichment; meetings still show
        return out
    return out


def upcoming_meetings_pg(pg: Any, held: Iterable[str], *,
                         may_read: Callable[[str], bool] | None = None,
                         now: datetime | None = None, days: int = UPCOMING_DAYS,
                         limit: int = 60, people: Any = None,
                         since: datetime | None = None,
                         reader: Iterable[str] | None = None) -> list[dict[str, Any]] | None:
    """Fast indexed read of upcoming meetings from Postgres ``biz.meetings`` (uses the
    ``start_at`` btree index instead of scanning ``ontology.value_cells``).

    Enforces the same fail-closed access, marking, reader-ownership, deduplication, and
    people-exclusion rules as ``upcoming_meetings``. Returns ``None`` when ``biz.meetings``
    or ``may_read`` is unavailable so the caller can fall back to the ontology path."""
    if pg is None or not callable(may_read):
        return None
    if pg.execute("SELECT to_regclass('biz.meetings') IS NULL").fetchone()[0]:
        return None
    now = now or datetime.now(timezone.utc)
    since = since or now
    end = now + timedelta(days=days)
    held_set = frozenset(str(m) for m in held)
    blocked = people_unavailable(people)
    own_ids = frozenset(str(r).strip().lower() for r in reader if str(r).strip()) \
        if reader is not None else None
    rows = pg.execute(
        "SELECT handle, object_ids, start_at, end_at, subject, organizer, attendees, "
        "location, is_cancelled, is_online, is_organizer, is_all_day, ical_uid, "
        "mailbox, audience_keys, rec_marks, customers, suppliers "
        f"FROM {_comms_rel('meetings', named=True)} "
        "WHERE start_at >= %s AND start_at < %s "
        "AND COALESCE(excluded, false) = false "
        "AND COALESCE(is_cancelled, false) = false "
        "ORDER BY start_at, handle",
        (since, end),
    ).fetchall()
    homes_global = set() if blocked else _home_domains(people)
    kept_rows: list[tuple[Any, ...]] = []
    cust_handles: set[str] = set()
    supp_handles: set[str] = set()
    from . import calendar_filter as _cf
    for r in rows:
        (handle, object_ids, start_at, end_at, subject, organizer_addr, attendees_raw,
         location, is_cancelled, is_online, is_organizer, is_all_day, ical_uid,
         mailbox, audience_keys, rec_marks, customers, suppliers) = r
        if is_cancelled or start_at is None or not _cf.is_business_meeting(
            subject, organizer=organizer_addr, attendees=attendees_raw, is_all_day=bool(is_all_day),
            is_online=bool(is_online), location=location, customers=customers, suppliers=suppliers):
            continue
        auds = [str(a) for a in (audience_keys or ()) if a]
        if not auds or not all(may_read(a) for a in auds):
            continue
        if not _marks_allowed(rec_marks, held_set):
            continue
        box = str(mailbox or "").strip().lower()
        org_low = str(organizer_addr or "").strip().lower()
        att_list = [str(a).strip().lower() for a in (attendees_raw or ()) if str(a or "").strip()]
        if own_ids is not None:
            if box not in own_ids and org_low not in own_ids and not any(a in own_ids for a in att_list):
                continue
        kept_rows.append(r)
        for ch in customers or ():
            if ch:
                cust_handles.add(str(ch))
        for sh in suppliers or ():
            if sh:
                supp_handles.add(str(sh))

    party_map = _pg_parties(pg, cust_handles, supp_handles) if kept_rows else {}
    out: list[dict[str, Any]] = []
    seen: dict[tuple[str, str], int] = {}
    for r in kept_rows:
        (handle, object_ids, start_at, end_at, subject, organizer_addr, attendees_raw,
         location, _is_cancelled, is_online, is_organizer, is_all_day, ical_uid,
         mailbox, _audience_keys, _rec_marks, customers, suppliers) = r
        start_iso = _pg_iso(start_at)
        end_iso = _pg_iso(end_at)
        uid = str(ical_uid or "").strip()
        box = str(mailbox or "").strip().lower()
        twin = seen.get((uid, start_iso or "")) if uid else None
        if twin is not None and not (own_ids is not None and box in own_ids):
            continue
        org_low = str(organizer_addr or "").strip().lower()
        att_addrs = [str(a).strip().lower() for a in (attendees_raw or ()) if str(a or "").strip()]
        organizer = None
        attendees: list[dict[str, Any]] = []
        if not blocked:
            homes = {box.rpartition("@")[2].lower()} if "@" in box else homes_global
            check_addrs = ([org_low] if org_low else []) + att_addrs
            excluded_any = False
            for addr in check_addrs:
                if not addr:
                    continue
                try:
                    if people.is_excluded(addr):
                        excluded_any = True
                        break
                except Exception:  # noqa: BLE001 - fail closed
                    excluded_any = True
                    break
            if excluded_any:
                continue
            src = _source(handle)
            if org_low:
                dom = org_low.rpartition("@")[2].lower()
                organizer = {
                    "name": org_low, "address": org_low, "role": "organizer",
                    "response": None, "outside": bool(homes and dom and dom not in homes),
                    "sources": src,
                }
            for addr in att_addrs[:MAX_ATTENDEES]:
                if org_low and addr == org_low:
                    continue
                dom = addr.rpartition("@")[2].lower()
                attendees.append({
                    "name": addr, "address": addr, "role": "required",
                    "response": None, "outside": bool(homes and dom and dom not in homes),
                    "sources": src,
                })
        private = False
        show_people = not blocked and not private
        oids = [str(o) for o in (object_ids or ()) if o]
        oid = oids[0] if oids else f"CalendarEvent:pg:{handle}"
        parties: list[dict[str, str]] = []
        seen_parties: set[str] = set()
        for ph in (*(customers or ()), *(suppliers or ())):
            info = party_map.get(str(ph))
            if info and info["object_id"] not in seen_parties:
                seen_parties.add(info["object_id"])
                parties.append(dict(info))
        if uid:
            seen[(uid, start_iso or "")] = len(out) if twin is None else twin
        clean_loc = None if private else _cf.clean_location(location)
        entry = {
            "object_id": oid,
            "label": _clip(subject) or "(no subject)",
            "start": start_iso,
            "end": end_iso,
            "all_day": bool(is_all_day),
            "location": _clip(clean_loc, 200),
            "online": bool(is_online),
            "join_url": _pg_join_url(clean_loc),
            "agenda": None,
            "organizer": organizer if show_people else None,
            "attendees": attendees if show_people else [],
            "is_organizer": bool(is_organizer) or (
                own_ids is not None and bool(org_low) and org_low in own_ids
            ),
            "private": private,
            "people_withheld": bool(blocked),
            "parties": parties,
            "sources": _dedupe(_source(handle)),
        }
        if twin is None:
            out.append(entry)
        else:
            out[twin] = entry
    out.sort(key=lambda e: e["start"] or "")
    return out[:limit]


def _dedupe(sources: list[dict[str, str]]) -> list[dict[str, str]]:
    seen, out = set(), []
    for s in sources:
        if s["handle"] not in seen:
            seen.add(s["handle"])
            out.append(s)
    return out[:MAX_SOURCES]


# ------------------------------------------------------------------------- weekly review


def _failed(reads: Reads, subject: str, out: Any) -> bool:
    """Whether a tool answer is an error or a refusal (its gap recorded)."""
    if not isinstance(out, Mapping):
        reads.cited._error(subject, {"code": "malformed_result"})
        return True
    problem = out.get("error") or out.get("refused")
    if problem:
        reads.cited._error(subject, problem if isinstance(problem, Mapping) else {})
        return True
    return False


def _figure(label: str, value: str | None, *, unit: str, previous: str | None = None,
            delta: str | None = None, currency: str | None = None,
            sources: Iterable[str] = (), note: str | None = None) -> dict[str, Any]:
    handles = list(dict.fromkeys(h for h in sources if isinstance(h, str)))
    return {"label": label, "value": value, "unit": unit, "currency": currency,
            "previous": previous, "delta": delta, "note": note,
            "sources": [{"handle": h} for h in handles[:MAX_SOURCES]]}


# ------------------------------------------------------------------------- weekly archive


# ------------------------------------------------------------------------------ QC packs

QC_DAILY_SCHEMA = "plx-qc-daily/v1"
QC_AUDIT_SCHEMA = "plx-qc-audit/v1"
QUALITY = "quality_controlled"
QC_MODE = "qc_compliance"
QC_ROWS = 40             # rows an audit or daily pack section lists (one printed page)
QC_HOLD_KINDS = frozenset({"quality_hold_aging", "lot_on_hold"})
STATUS_WORDS = {"missed": "missed its cycle", "overdue": "overdue",
                "upcoming": "due soon", "late": "done late"}
QC_BASIS = ("Counted from the quality records you may read, no model call: Planner tasks of "
            "quality plans (or titled calibration, swab, sanitation, pest control) and "
            "FileMaker production schedule slots. A check done after its due day but before "
            "the next one fell due is late; after that, or still open then, it missed its "
            "cycle.")


def _quality_marked(keys: Sequence[tuple[str, str]]) -> list[dict[str, Any]]:
    return [{"key": k, "title": t, "state": "quality_marked", "rows": [], "more": 0,
             "figures": [], "note": "Quality records: shown only to readers who hold "
                                    "quality_controlled."} for k, t in keys]


def _qc_read(reads: Reads, view: str) -> Mapping[str, Any] | None:
    out = reads.call("plx.aggregate", {"mode": QC_MODE, "view": view,
                                       "measure": {"op": "count"}, "object_type": "PlannerTask"})
    return None if _failed(reads, f"QC compliance ({view})", out) else out


def _text_of(cell: Any) -> tuple[str | None, str | None]:
    """The words of an untrusted text envelope (clipped) and its citation."""
    if not isinstance(cell, Mapping):
        return None, None
    origin = cell.get("origin") or {}
    return _clip(cell.get("untrusted_text"), 120), (origin.get("citation") if isinstance(
        origin.get("citation"), str) else None)


def _counts_detail(row: Mapping[str, Any]) -> str:
    share = row.get("on_time_share")
    return (f"{row.get('judged', 0)} due: {row.get('on_time', 0)} on time, "
            f"{row.get('late', 0)} late, {row.get('missed', 0)} missed, "
            f"{row.get('overdue', 0)} overdue" + (f" ({share}% on time)" if share else ""))


def _area_figures(checks: Mapping[str, Any]) -> list[dict[str, Any]]:
    out = []
    for row in [*(checks.get("by_area") or ()), {**(checks.get("totals") or {}),
                                                 "area": "all"}]:
        if not isinstance(row, Mapping) or not row.get("judged"):
            continue
        out.append(_figure(f"On time, {str(row['area']).replace('_', ' ')}",
                           row.get("on_time_share"), unit="percent",
                           note=_counts_detail(row)))
    return out


def _held_figure(out: Mapping[str, Any], *, alerts: bool) -> dict[str, Any]:
    holds = out.get("holds") or {}
    return _figure("Batches on quality hold", str(int(holds.get("batches_held") or 0)),
                   unit="records", note="Counted once per batch across systems. No hold "
                   "date is stored, so no age is shown" + ("; the aging alerts listed count "
                                                          "from the first order waiting on "
                                                          "the batch." if alerts else "."))


def _idle_plans(out: Mapping[str, Any], today: date) -> str:
    """The open checks left out because their Planner plan is no longer kept, flagged once
    as the compliance question it is: not live misses, never hidden."""
    idle = out.get("idle_plans") or {}
    n = int(idle.get("open") or 0)
    if not n:
        return ""
    since = _day(idle.get("last_activity"))
    when = (f"since {since.day} {since:%b}" + (f" {since:%Y}" if since.year != today.year
                                              else "")) if since else "in a long time"
    titles = [str(t) for t in idle.get("titles") or () if str(t).strip()]
    plans = int(idle.get("plans") or 1)
    which = (f"The {titles[0]} in Planner" if plans == 1 and titles
             else f"{plans} Planner QC plans" if plans > 1 else "A Planner QC plan")
    return (f"{which} {'has' if plans == 1 else 'have'}n't been ticked or added to {when}: "
            f"{n:,} open {'check' if n == 1 else 'checks'}, not counted as missed. Confirm "
            f"whether these checks still run or the plan moved. ")


def _left_out(out: Mapping[str, Any], key: str) -> str:
    n = int((out.get("trimmed") or {}).get(key) or 0)
    return f" {n} more not listed (the answer's size limit)." if n else ""
