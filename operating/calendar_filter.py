"""Calendar meeting hygiene: distinguish business meetings from solo personal blocks,
reminders, out-of-office markers, and public holidays, and clean raw HTML/SafeLinks
from meeting locations.

Shared by ``operating.briefs`` (the app's ``/api/brief/meetings`` serving path) and
``evals.watch.trust`` (the nightly calendar trust audit) so both apply one definition.
"""
from __future__ import annotations

import html
import re
import urllib.parse
from typing import Any, Mapping, Optional

_TAG_RE = re.compile(r"<[^>]+>")
_SAFELINK_RE = re.compile(
    r"https?://[^\s]*safelinks\.protection\.outlook\.com/\?[^\s\"'<>]+",
    re.IGNORECASE,
)
_AVANAN_RE = re.compile(
    r"https?://url\.avanan\.click/[^\s]*?___(https?://[^\s]+?)___",
    re.IGNORECASE,
)

_COUNTRY_LOCATIONS = frozenset({
    "canada",
    "united states",
    "us",
    "usa",
    "united kingdom",
    "uk",
    "australia",
    "mexico",
})

_SOLO_PERSONAL_BLOCK_RE = re.compile(
    r"^(?:"
    r"focus(?:\s+time|\s+block)?|"
    r"lunch(?:\s+break)?|dinner|breakfast|coffee(?:\s+break)?|break|"
    r"busy(?:\s*[-–—]\s*\w+)?|"
    r"do\s+not\s+book|dnb|hold|block|blocked|no\s+meetings?|"
    r"commute|driving|drive|gym|workout|exercise|personal|private|errands?|"
    r"catch\s+up\s+on\s+(?:messages|emails?|mail|inbox|slack|teams)|"
    r"check\s+(?:messages|emails?|mail|inbox)|"
    r"admin\s+time|quiet\s+time|deep\s+work|reading\s+time|work\s+block"
    r")$",
    re.IGNORECASE,
)

_SOLO_REMINDER_RE = re.compile(
    r"^(?:talk|speak|chat|call|text|email|message|ping|check\s+in)"
    r"\s+(?:to|with)\s+[A-Za-z][A-Za-z.'-]*(?:\s+[A-Za-z][A-Za-z.'-]*)?$",
    re.IGNORECASE,
)

_SOLO_OOO_OR_HOLIDAY_RE = re.compile(
    r"\b(?:"
    r"vacation(?:\s+day)?|pto|ooo|out\s+of\s+(?:the\s+)?office|sick\s+day|"
    r"day\s+off(?:\s+work)?|personal\s+day|paid\s+time\s+off|annual\s+leave|"
    r"parental\s+leave|maternity\s+leave|bereavement|time\s+off|office\s+closed|"
    r"christmas\s+(?:day|eve)|boxing\s+day|new\s+year'?s?\s+(?:day|eve)|"
    r"good\s+friday|easter\s+(?:sunday|monday)|victoria\s+day|canada\s+day|"
    r"independence\s+day|civic\s+holiday|labou?r\s+day|thanksgiving(?:\s+day)?|"
    r"memorial\s+day|family\s+day|remembrance\s+day|veterans\s+day|juneteenth|"
    r"bank\s+holiday|statutory\s+holiday|public\s+holiday|"
    r"birthday|anniversary|fan\s*fest\s+tickets?"
    r")\b",
    re.IGNORECASE,
)

_SOLO_ALLDAY_OFF_RE = re.compile(r"^[A-Za-z][A-Za-z .'-]{1,24}\s+off$", re.IGNORECASE)


def clean_location(location: Any) -> Optional[str]:
    """Strip raw HTML tags/entities and unwrap Outlook SafeLinks / Avanan URLs."""
    if not isinstance(location, str):
        return None
    raw = location.strip()
    if not raw:
        return None
    text = html.unescape(_TAG_RE.sub(" ", raw))

    def _unwrap_safelink(match: re.Match[str]) -> str:
        url = match.group(0)
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        target = (qs.get("url") or [""])[0]
        if target:
            av = _AVANAN_RE.search(target)
            return av.group(1) if av else target
        return url

    text = _SAFELINK_RE.sub(_unwrap_safelink, text)
    text = _AVANAN_RE.sub(lambda m: m.group(1), text)
    text = " ".join(text.split()).strip()
    return text or None


def _addr_of(entry: Any) -> str:
    if isinstance(entry, Mapping):
        return str(entry.get("address") or entry.get("email") or "").strip().lower()
    return str(entry or "").strip().lower()


def has_other_attendees(organizer: Any, attendees: Any) -> bool:
    """True when ``attendees`` includes at least one address distinct from ``organizer``."""
    org = _addr_of(organizer)
    for item in attendees or ():
        addr = _addr_of(item)
        if addr and addr != org:
            return True
    return False


def is_business_meeting(
    subject: Any,
    *,
    organizer: Any = None,
    attendees: Any = None,
    is_all_day: bool = False,
    is_online: bool = False,
    location: Any = None,
    records: Any = None,
    customers: Any = None,
    suppliers: Any = None,
    is_cancelled: bool = False,
) -> bool:
    """Whether a calendar event is a real business meeting or work session worth showing.

    Cancelled events, blank subjects, and solo personal blocks (focus time, lunch, busy
    holds, bare 'Talk to <name>' / 'Catch up on messages' reminders, birthdays, public
    holidays, and out-of-office / vacation markers) return False. Multi-attendee meetings,
    events linked to records or parties, and specific solo operational sessions (e.g.
    'Filling line C&S', 'Stability Testing', 'Lab weekly calibration') return True.
    """
    if is_cancelled:
        return False
    subj = str(subject or "").strip()
    if not subj or subj.lower().startswith(("canceled:", "cancelled:")):
        return False
    if records or customers or suppliers:
        return True
    if has_other_attendees(organizer, attendees):
        return True
    if _SOLO_PERSONAL_BLOCK_RE.match(subj):
        return False
    if _SOLO_OOO_OR_HOLIDAY_RE.search(subj):
        return False
    cleaned_loc = clean_location(location)
    if is_all_day:
        if _SOLO_ALLDAY_OFF_RE.match(subj):
            return False
        if (cleaned_loc or "").lower() in _COUNTRY_LOCATIONS:
            return False
    if not is_online and not cleaned_loc and _SOLO_REMINDER_RE.match(subj):
        return False
    return True
