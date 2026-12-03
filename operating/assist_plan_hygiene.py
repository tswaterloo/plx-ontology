"""Assist plan & queue hygiene: recipient normalization, self-email guard, and read-time
deduplication shared by ``operating.assist_plan`` (write time) and ``operating.assist_matters``
(read time, so already-stored plans clean up immediately without waiting for re-planning)."""
from __future__ import annotations

import datetime as dt
import re
from typing import Any, Iterable, Mapping, Optional, Sequence

_EMAIL_IN_ANGLES = re.compile(r"<([^<>\s@]+@[^<>\s@]+\.[^<>\s@]+)>")
_EMAIL_PLAIN = re.compile(r"^[^<>\s@,;:()\"']+@[^<>\s@,;:()\"']+\.[^<>\s@,;:()\"']{2,}$")
_EMAIL_ANYWHERE = re.compile(r"([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_PAREN_CLAUSE = re.compile(r"\s*\([^)]*\)")
_LEADING_MATTER_PREFIX = re.compile(
    r"^(?:you\s+said\s*:\s*|(?:still\s+)?waiting\s+(?:for|on)\s+|awaiting\s+)",
    re.IGNORECASE,
)
_ARTICLE_WORD = re.compile(r"\b(?:a|an|the)\b", re.IGNORECASE)
_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_ID_CODE_RE = re.compile(r"\b[a-z]{0,4}\d{3,}[a-z0-9-]*\b", re.IGNORECASE)
_STACKED_SUBJ_PREFIX_RE = re.compile(r"^(?:\s*(?:re|fw|fwd|aw|sv)\s*:\s*)+", re.IGNORECASE)
_SINGLE_SUBJ_PREFIX_RE = re.compile(r"(re|fw|fwd|aw|sv)\s*:", re.IGNORECASE)
_CORRUPT_QTY_GARBAGE_RE = re.compile(
    r"\b(?:street|st|ave|avenue|road|rd|blvd|boulevard|drive|dr|court|ct|lane|ln|way|"
    r"ste|suite|floor|toronto|ontario|fax|tel|phone|ext|x\d+|www|http|https|"
    r"days?|weeks?|months?|years?|message|messages|asks?\s+for|"
    r"jan|january|feb|february|mar|march|apr|april|may|jun|june|jul|july|aug|august|"
    r"sep|sept|september|oct|october|nov|november|dec|december)\b",
    re.IGNORECASE,
)
_GREETING_RE = re.compile(r"^\s*(?:hi|hello|hey|dear)\s+([a-z][a-z.'-]{1,24})\b", re.IGNORECASE)
_BRACKET_SPAN_RE = re.compile(r"\[([^\[\]\n]{3,120})\]")
_REF_CODE_TOKEN_RE = re.compile(
    r"^(?:[A-Za-z]{0,5}[\s#_-]*\d[\w./-]*|"
    r"(?:po|so|or|order|lot|batch|inv|invoice|ref|case|ticket|item|sku|part|id|doc|quote)\s*#?\s*\d[\w./-]*)$",
    re.IGNORECASE,
)
_NON_PLACEHOLDER_TAGS = frozenset({
    "external", "internal", "confidential", "urgent", "fyi", "action required",
    "request received", "automated", "auto-reply", "out of office", "ooo", "forwarded",
    "attachment", "pdf", "spam", "warning", "caution", "redacted", "signature",
})
_SINGLE_WORD_PLACEHOLDERS = frozenset({
    "tbd", "tba", "tbc", "todo", "date", "time", "day", "day/time", "date/time", "yes/no",
    "price", "pricing", "amount", "total", "cost", "qty", "quantity", "status", "eta",
    "name", "number", "phone", "email", "address", "timeline", "schedule", "tracking",
    "carrier", "details", "reason", "answer", "reply", "notes", "link", "url",
    "placeholder", "insert", "confirm", "terms", "lead time",
})
_PLACEHOLDER_CUE_RE = re.compile(
    r"\b(?:your|answer|reply|insert|enter|add|attach|fill|specify|confirm|provide|"
    r"include|state|tbd|tba|tbc|todo|date|dates|time|timing|day|price|pricing|cost|"
    r"amount|total|quote|terms|status|paid|payment|receipt|qty|quantity|quantities|"
    r"number\s+of|size|options|lead\s+time|timeline|schedule|eta|ship|shipping|pickup|"
    r"ready|release|tracking|carrier|next\s+step|who|what|when|where|how|whether|"
    r"yes\s+or\s+no|company\s+name|contact\s+name|recipient\s+name|customer\s+name|"
    r"supplier\s+name)\b",
    re.IGNORECASE,
)

EMAIL_ACTS = frozenset({"reply", "forward", "new_message"})


def find_draft_placeholders(body: Any) -> list[str]:
    """Detect unfilled model placeholder brackets in an outgoing draft body (e.g.
    ``[who pays for what]``, ``[pricing for the four items]``, ``[quote terms]``,
    ``[your answer: yes or no]``, ``[date]``, ``[TBD]``) while ignoring legitimate
    SKU/order/PO/lot/reference codes (``[R-1623]``, ``[PO5482]``, ``[OR1000152132]``)
    and standard email/system tags (``[External]``, ``[cid:...]``, ``[link ...]``)."""
    text = str(body or "")
    if "[" not in text or "]" not in text:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for match in _BRACKET_SPAN_RE.finditer(text):
        inner = re.sub(r"\s+", " ", match.group(1)).strip()
        if not inner or not any(ch.isalpha() for ch in inner):
            continue
        low = inner.lower()
        if low.startswith(("cid:", "link ", "http://", "https://", "mailto:", "image")):
            continue
        if low in _NON_PLACEHOLDER_TAGS:
            continue
        if _REF_CODE_TOKEN_RE.fullmatch(inner):
            continue
        is_stub = False
        if low in _SINGLE_WORD_PLACEHOLDERS or re.match(r"^(?:tbd|tba|tbc|todo)\b", low):
            is_stub = True
        else:
            words = re.findall(r"[A-Za-z0-9]+", inner)
            if len(words) >= 2 and any(ch.islower() for ch in inner):
                if inner[0].islower() or _PLACEHOLDER_CUE_RE.search(inner):
                    is_stub = True
        if is_stub and low not in seen:
            seen.add(low)
            found.append(inner)
    return found


def downgrade_stub_draft(body: Any, *, ask: str = "") -> tuple[bool, str, str]:
    """When an outgoing draft body still contains unfilled model placeholder stubs,
    clear the ready-to-send body and surface the missing prompts in ``ask`` so the card
    becomes ``your_call`` instead of a sendable reply."""
    text = str(body or "").strip()
    existing_ask = str(ask or "").strip()
    if not text:
        return False, text, existing_ask
    stubs = find_draft_placeholders(text)
    if not stubs:
        return False, text, existing_ask
    listed = "; ".join(stubs[:5])
    prompt = f"Confirm before sending: {listed}."
    if existing_ask:
        merged = existing_ask if listed.lower() in existing_ask.lower() else f"{existing_ask} ({prompt})"
    else:
        merged = prompt
    return True, "", merged


def clean_draft_subject(subject: Any, *, is_reply: bool = False) -> str:
    """Collapse stacked ``Re:`` / ``RE:`` / ``Re:Re:`` / ``Fw:`` / ``FWD:`` prefixes into at
    most a single canonical prefix (``Re: `` or ``Fwd: ``)."""
    raw = str(subject or "").strip()
    if not raw:
        return ""
    m = _STACKED_SUBJ_PREFIX_RE.match(raw)
    prefix_chain = m.group(0) if m else ""
    core = re.sub(r"\s+", " ", raw[m.end():] if m else raw).strip()
    if not core:
        return ""
    if not prefix_chain:
        return f"Re: {core}" if is_reply else core
    tokens = [t.lower() for t in _SINGLE_SUBJ_PREFIX_RE.findall(prefix_chain)]
    if is_reply or any(t in ("re", "aw", "sv") for t in tokens):
        return f"Re: {core}"
    return f"Fwd: {core}"


def is_corrupt_prepared_document(doc: Mapping[str, Any]) -> bool:
    """True when a stored ``prepared_documents`` entry contains unfilled ``[TBD`` slots or
    regex-garbage ``grounded_facts`` (non-digit reference words like ``POPE``/``MONDAY`` or
    address/fax/date fragments parsed as quantities)."""
    if not isinstance(doc, Mapping):
        return True
    placeholders = doc.get("placeholders_needed")
    if isinstance(placeholders, (list, tuple)) and any(str(p or "").strip() for p in placeholders):
        return True

    texts: list[str] = []
    for key in ("summary", "title"):
        val = doc.get(key)
        if isinstance(val, str) and val:
            texts.append(val)
    for key in ("grounded_facts", "preview_lines"):
        seq = doc.get(key)
        if isinstance(seq, (list, tuple)):
            texts.extend(str(x) for x in seq if x)
    for sl in (doc.get("slides") or ()):
        if isinstance(sl, Mapping):
            for b in (sl.get("bullets") or ()):
                if b:
                    texts.append(str(b))
    for sec in (doc.get("sections") or ()):
        if isinstance(sec, Mapping):
            for ln in (sec.get("lines") or ()):
                if ln:
                    texts.append(str(ln))

    for t in texts:
        if "[tbd" in t.lower():
            return True

    for fact in (doc.get("grounded_facts") or ()):
        s = str(fact or "").strip()
        low = s.lower()
        if low.startswith("references:"):
            rest = s.split(":", 1)[1]
            tokens = [tok.strip() for tok in rest.split(",") if tok.strip()]
            if any(not any(ch.isdigit() for ch in tok) for tok in tokens):
                return True
        elif low.startswith("requested quantity:"):
            rest = s.split(":", 1)[1].strip()
            if _CORRUPT_QTY_GARBAGE_RE.search(rest):
                return True
    return False


def clean_prepared_documents(
    plan: Any,
    prepared: Any,
    clean_text: Any = None,
) -> list[dict[str, Any]]:
    """Extract normalized, non-corrupt prepared documents from ``plan`` / ``prepared``,
    suppressing legacy auto-generated stubs with ``[TBD`` slots or regex-garbage facts."""
    raw_items: list[Mapping[str, Any]] = []
    if isinstance(prepared, Mapping):
        for key in ("documents", "prepared_documents"):
            vals = prepared.get(key)
            if isinstance(vals, (list, tuple)):
                raw_items.extend(v for v in vals if isinstance(v, Mapping))
    if isinstance(plan, Mapping):
        for key in ("prepared_documents", "documents"):
            vals = plan.get(key)
            if isinstance(vals, (list, tuple)):
                raw_items.extend(v for v in vals if isinstance(v, Mapping))
    clean_fn = clean_text if callable(clean_text) else (lambda x: str(x or "").strip())
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for d in raw_items:
        if is_corrupt_prepared_document(d):
            continue
        file_id = str(d.get("file_id") or d.get("artifact_id") or d.get("id") or "").strip()
        name = clean_fn(d.get("name") or d.get("filename") or d.get("title") or "")
        kind = str(d.get("kind") or d.get("doc_type") or "").strip().lower()
        download_url = str(d.get("download_url") or "").strip()
        if not download_url and file_id:
            download_url = f"/api/instruct/files/{file_id}"
        summary = clean_fn(d.get("summary") or d.get("title") or "")
        if not (file_id or name or download_url):
            continue
        sig = (file_id, name, download_url)
        if sig in seen:
            continue
        seen.add(sig)
        out.append({
            "file_id": file_id,
            "name": name,
            "kind": kind,
            "download_url": download_url,
            "summary": summary,
        })
    return out


def is_self_addressed_draft(
    body: Any,
    raw_to: Any,
    *,
    owner_emails: Iterable[str] = (),
    owner_name: str = "",
    directory: Optional[Mapping[str, str]] = None,
) -> bool:
    """True when an outgoing draft targets ``owner_emails`` AND either has no non-self
    recipients left OR greets the owner by first name (wrong-owner attribution)."""
    clean_to, _unresolved, stripped_self = normalize_recipients(
        raw_to, owner_emails=owner_emails, directory=directory,
    )
    if not stripped_self:
        return False
    if not clean_to:
        return True
    first_names: set[str] = set()
    if owner_name and owner_name.strip():
        tok = owner_name.strip().split()[0].lower().strip(".,;:")
        if len(tok) >= 2:
            first_names.add(tok)
    for addr in owner_emails:
        em = extract_email(addr)
        if em:
            local = em.split("@", 1)[0]
            part = re.split(r"[._-]+", local)[0].lower()
            if len(part) >= 2 and part.isalpha():
                first_names.add(part)
    m_greet = _GREETING_RE.match(str(body or ""))
    if m_greet and m_greet.group(1).lower().strip(".,;:") in first_names:
        return True
    return False


def extract_email(raw: Any) -> str:
    """Return a normalized lowercase email address if ``raw`` carries a valid email address
    (bare ``user@domain.tld``, ``mailto:user@domain.tld``, or ``Name <user@domain.tld>``),
    else ``""``."""
    text = str(raw or "").strip()
    if not text or "@" not in text:
        return ""
    if text.lower().startswith("mailto:"):
        text = text[7:].strip()
    m = _EMAIL_IN_ANGLES.search(text)
    if m:
        cand = m.group(1).strip().strip(".,;:'\"").lower()
        return cand if _EMAIL_PLAIN.match(cand) else ""
    bare = text.strip("<>.,;:'\"").lower()
    if _EMAIL_PLAIN.match(bare):
        return bare
    m_any = _EMAIL_ANYWHERE.search(text)
    if m_any:
        cand = m_any.group(1).strip(".,;:'\"").lower()
        return cand if _EMAIL_PLAIN.match(cand) else ""
    return ""


def _clean_name_candidate(raw: str) -> str:
    """Strip parenthetical disclaimers and trailing title/org clauses from a non-email string."""
    s = _PAREN_CLAUSE.sub("", str(raw or "")).strip()
    for sep in (";", ",", " - ", " — ", " – "):
        if sep in s:
            head = s.split(sep, 1)[0].strip()
            if head:
                s = head
    return re.sub(r"\s+", " ", s).strip(" .,:;'\"")


def owner_emails_of(
    owner_person: Any,
    addresses: Optional[Mapping[str, Iterable[str]]] = None,
) -> frozenset[str]:
    """All lowercase email addresses belonging to ``owner_person``."""
    owner = str(owner_person or "").strip().lower()
    if not owner:
        return frozenset()
    out: set[str] = set()
    direct = extract_email(owner)
    if direct:
        out.add(direct)
    tail = owner.rsplit(":", 1)[-1]
    if addresses:
        for addr, holders in addresses.items():
            low_addr = extract_email(addr)
            if not low_addr:
                continue
            holder_set = {str(h or "").strip().lower() for h in (holders or ()) if h}
            if owner in holder_set or tail in holder_set:
                out.add(low_addr)
    return frozenset(out)


def build_recipient_directory(
    names: Optional[Mapping[str, str]] = None,
    addresses: Optional[Mapping[str, Iterable[str]]] = None,
    extra_emails: Iterable[str] = (),
) -> dict[str, str]:
    """Build an unambiguous lookup mapping normalized display names, unique first names,
    unique email local-parts, and staff IDs to lowercase email addresses.

    Ambiguous keys (e.g. two staff sharing the same first name) are never mapped."""
    buckets: dict[str, set[str]] = {}

    def _add(key: str, email: str) -> None:
        k = re.sub(r"\s+", " ", str(key or "").strip().lower())
        if len(k) >= 2 and email:
            buckets.setdefault(k, set()).add(email)

    def _register_email(email: str, display: str = "") -> None:
        clean_email = extract_email(email)
        if not clean_email:
            return
        local = clean_email.split("@", 1)[0]
        _add(local, clean_email)
        if "." in local or "_" in local:
            spaced = re.sub(r"[._]+", " ", local).strip()
            if spaced:
                _add(spaced, clean_email)
        shown = re.sub(r"\s+", " ", str(display or "").strip())
        if shown and "@" not in shown:
            _add(shown, clean_email)
            parts = shown.split()
            if len(parts) >= 2 and len(parts[0]) >= 2:
                _add(parts[0], clean_email)

    name_map = {str(k or "").strip().lower(): str(v or "").strip()
                for k, v in (names or {}).items() if k and v}
    if addresses:
        for raw_addr, holders in addresses.items():
            clean_addr = extract_email(raw_addr)
            if not clean_addr:
                continue
            holder_list = [str(h or "").strip().lower() for h in (holders or ()) if h]
            display = name_map.get(clean_addr, "")
            if not display and len(holder_list) == 1:
                display = name_map.get(holder_list[0], "")
            _register_email(clean_addr, display)
            if len(holder_list) == 1:
                _add(holder_list[0], clean_addr)
    for k, v in name_map.items():
        if "@" in k:
            _register_email(k, v)
    for raw in extra_emails or ():
        clean = extract_email(raw)
        if clean:
            _register_email(clean, name_map.get(clean, ""))

    return {k: next(iter(emails)) for k, emails in buckets.items() if len(emails) == 1}


def _iter_raw_recipients(raw_to: Any) -> list[str]:
    if raw_to is None:
        return []
    if isinstance(raw_to, str):
        text = raw_to.strip()
        if not text:
            return []
        if "@" in text and ("," in text or ";" in text):
            parts = [p.strip() for p in re.split(r"[,;]+", text) if p.strip()]
            if parts and all("@" in p for p in parts):
                return parts
        return [text]
    if isinstance(raw_to, (list, tuple, set)):
        return [str(t).strip() for t in raw_to if str(t or "").strip()]
    return []


def normalize_recipients(
    raw_to: Any,
    *,
    owner_emails: Iterable[str] = (),
    directory: Optional[Mapping[str, str]] = None,
) -> tuple[list[str], list[str], bool]:
    """Normalize ``raw_to`` into ``(valid_non_self_emails, unresolved_names, stripped_self)``.

    - Extracts valid email addresses (including ``Name <addr>``).
    - Resolves unambiguous display names / local-parts via ``directory``.
    - Strips any recipient matching ``owner_emails`` (case-insensitive).
    - Never leaves bare non-email prose strings (anything lacking ``@``) in the returned
      recipient list."""
    owners = {e for e in (extract_email(x) or str(x or "").strip().lower() for x in owner_emails) if e}
    lookup = directory or {}
    clean: list[str] = []
    seen: set[str] = set()
    unresolved: list[str] = []
    stripped_self = False

    for raw in _iter_raw_recipients(raw_to):
        email = extract_email(raw)
        if not email:
            low = raw.strip().lower()
            cand = _clean_name_candidate(raw)
            cand_low = cand.lower()
            resolved = lookup.get(low) or lookup.get(cand_low)
            if not resolved and " " in cand_low:
                first = cand_low.split()[0]
                resolved = lookup.get(first)
            if resolved:
                email = extract_email(resolved)
            else:
                if cand and cand not in unresolved:
                    unresolved.append(cand)
                continue
        if not email:
            continue
        if email in owners:
            stripped_self = True
            continue
        if email not in seen:
            seen.add(email)
            clean.append(email)
    return clean, unresolved, stripped_self


def sanitize_to_list(
    raw_to: Any,
    *,
    owner_emails: Iterable[str] = (),
    directory: Optional[Mapping[str, str]] = None,
) -> list[str]:
    """Return only valid, non-self email recipients from ``raw_to``."""
    clean, _unresolved, _stripped_self = normalize_recipients(
        raw_to, owner_emails=owner_emails, directory=directory,
    )
    return clean


def sanitize_plan_acts(
    acts: Sequence[Mapping[str, Any]],
    *,
    owner_emails: Iterable[str] = (),
    directory: Optional[Mapping[str, str]] = None,
    owner_name: str = "",
) -> list[dict[str, Any]]:
    """Normalize ``acts[].to`` and drop email/reply/forward acts addressed to the owner.

    - Resolves unambiguous display names to emails when known in ``directory``.
    - Strips unresolved bare non-email strings from ``to`` (never ships broken strings lacking ``@``).
    - Strips any recipient matching ``owner_emails``; if a ``reply`` / ``forward`` / ``new_message``
      act originally addressed only the owner (no remaining non-self recipients and no unresolved
      external target), OR targeted the owner and greeted them by first name (wrong-owner
      attribution), drops that self-directed act cleanly."""
    out: list[dict[str, Any]] = []
    for a in acts or ():
        if not isinstance(a, Mapping):
            continue
        act_copy = dict(a)
        act_name = str(act_copy.get("act") or "").strip().lower()
        raw_to = act_copy.get("to")
        clean, unresolved, stripped_self = normalize_recipients(
            raw_to, owner_emails=owner_emails, directory=directory,
        )
        if act_name in EMAIL_ACTS and stripped_self:
            if (not clean and not unresolved) or is_self_addressed_draft(
                act_copy.get("body"), raw_to, owner_emails=owner_emails,
                owner_name=owner_name, directory=directory,
            ):
                continue
        act_copy["to"] = clean
        if unresolved and not clean:
            act_copy["unresolved_to"] = unresolved
        out.append(act_copy)
    return out


def item_recipient_context(
    row: Mapping[str, Any],
    names: Optional[Mapping[str, str]] = None,
    addresses: Optional[Mapping[str, Iterable[str]]] = None,
) -> tuple[frozenset[str], dict[str, str]]:
    """Derive ``(owner_emails, directory)`` for read-time hygiene in ``assist_matters.item_of``."""
    owners = owner_emails_of(row.get("owner_person"), addresses)
    extras: list[str] = []
    sender = extract_email(row.get("sender"))
    if sender:
        extras.append(sender)
    directory = build_recipient_directory(names, addresses, extra_emails=extras)
    return owners, directory


def canonical_title_key(title: Any) -> str:
    """Normalize a matter title for conservative duplicate detection across threads."""
    s = str(title or "").strip().lower()
    s = _LEADING_MATTER_PREFIX.sub("", s)
    s = _ARTICLE_WORD.sub(" ", s)
    s = _NON_ALNUM.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


def distinct_codes(text: Any) -> frozenset[str]:
    """Extract numeric/alphanumeric record codes (3+ digits) so distinct orders/POs never dedupe."""
    return frozenset(m.group(0).lower() for m in _ID_CODE_RE.finditer(str(text or "")))


def _as_dt(val: Any) -> Optional[dt.datetime]:
    if isinstance(val, dt.datetime):
        return val if val.tzinfo is not None else val.replace(tzinfo=dt.timezone.utc)
    if isinstance(val, str) and val.strip():
        try:
            parsed = dt.datetime.fromisoformat(val.strip().replace("Z", "+00:00"))
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=dt.timezone.utc)
        except ValueError:
            return None
    return None


_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_FYI_LINK_SUMMARY_RE = re.compile(
    r"\basks?\s+(?:you|[A-Z][a-z]+)\s+to\s+"
    r"(?:go\s+through|read|check\s+out|look\s+at|take\s+a\s+look\s+at|browse)\s+"
    r"(?:the\s+|these\s+|some\s+|a\s+few\s+|two\s+|three\s+|four\s+|five\s+|\d+\s+)?"
    r"(?:[a-z0-9-]+\s+){0,3}(?:links?|articles?|posts?|videos?|blogs?|docs?|guides?|resources?|reads?)\b",
    re.IGNORECASE,
)
_PASSIVE_LINK_MSG_RE = re.compile(
    r"^(?:(?:hi|hello|hey|dear)\s+[a-z][a-z.'-]*[,!:\s]+)?"
    r"(?:(?:please|kindly)\s+)?"
    r"(?:go\s+through\s+(?:these|this|the\s+links?)|"
    r"check\s+(?:these|this)\s+out|"
    r"check\s+out\s+(?:these|this)(?:\s+(?:links?|articles?|posts?|guides?|resources?))?|"
    r"(?:take|have)\s+a\s+look\s+at\s+(?:these|this)(?:\s+(?:links?|articles?|posts?|guides?|resources?))?|"
    r"fyi(?:\s+only)?|"
    r"for\s+your\s+(?:reading|info|information|reference)|"
    r"(?:worth\s+a\s+read|good\s+read|interesting\s+read)|"
    r"thought\s+you\s+might\s+(?:find\s+this\s+interesting|like\s+this))"
    r"(?:\s+(?:when\s+you\s+(?:get|have)\s+a\s+chance|links?|articles?|docs?))?[.!\s]*$",
    re.IGNORECASE,
)
_VAGUE_CASUAL_PING_RE = re.compile(
    r"^(?:(?:hi|hello|hey)\s+[a-z][a-z.'-]*[,!:\s]+)?"
    r"(?:how(?:'s|\u2019s|\s+is)\s+it\s+(?:looking|going)|"
    r"how\s+are\s+(?:things|you)(?:\s+looking|\s+going)?|"
    r"(?:just\s+)?checking\s+in|"
    r"any\s+updates?|"
    r"status|ping|bump|"
    r"(?:are\s+)?you\s+around|"
    r"got\s+a\s+(?:sec|second|min|minute)|"
    r"free\s+to\s+(?:chat|talk)|"
    r"quick\s+chat|"
    r"thoughts)"
    r"[.?!\s]*$",
    re.IGNORECASE,
)
_ATTACHMENT_CUE_RE = re.compile(
    r"\b(?:attached|attachment|attachments|enclosed|artwork|proof|proofs|wire\s+form|"
    r"spec\s+sheet|pdf|docx|xlsx|pptx|spreadsheet|file\s+attached)\b",
    re.IGNORECASE,
)
_ACTIONABLE_BUSINESS_CUE_RE = re.compile(
    r"(?:\b(?:po|so|or|qt|in|bc|ao|task|sr|lot|batch|inv|rfq)[\s#_-]*\d{2,}"
    r"|\b\d{4}-\d{2}-\d{2}\b"
    r"|\b(?:by|before)\s+\d{1,2}(?::\d{2})?(?:\s*(?:am|pm))?\b"
    r"|\b(?:approve|approval|approved|sign|signature|sign-?off|confirm|confirmation|"
    r"review|feedback|spec|specs|sop|sops|quote|pricing|price|"
    r"invoice|invoices|payment|pay|paid|ship|shipping|shipment|customs|eta|purchase\s+order|"
    r"sales\s+order|batch|batches|formula|sample|samples|nda|contract|agreement|deadline|"
    r"due\s+(?:today|tomorrow|monday|tuesday|wednesday|thursday|friday|by)|"
    r"by\s+(?:today|tomorrow|noon|eod|end\s+of\s+day|monday|tuesday|wednesday|thursday|friday)|"
    r"asap|urgent|release|commit|repost|budget|refund|credit|inventory|recall|hold|coa|"
    r"certificate|audit|delivery|deliver|pickup|truck|freight|reschedule|invite|access|"
    r"locked|production|filling|shippers?|packaging)\b)",
    re.IGNORECASE,
)


def is_low_signal_fyi_or_casual_ping(item: Any) -> bool:
    """True for non-actionable passive FYI reading/link drops (e.g. 'Kindly go through these'
    + URLs with no attachments, records, approval, review/feedback, or deadline) and
    ultra-vague internal chat check-in pings (e.g. 'How's it looking' with no business record,
    deadline, or structured decision).

    Conservative by design: never drops items with a due date, structured decision points,
    attachments/records, external emails, urgent call requests, or explicit review/approval/
    quote/order/shipment/deadline cues."""
    if isinstance(item, Mapping):
        channel = str(item.get("channel") or "").strip().lower()
        title = str(item.get("title") or "").strip()
        subject = str(item.get("subject") or "").strip()
        summary = str(item.get("summary") or "").strip()
        ask = str(item.get("ask") or "").strip()
        note = str(item.get("note") or "").strip()
        message = str(item.get("message") or "").strip()
        due_at = item.get("due_at")
        decisions = item.get("decisions") or ()
        options = item.get("options") or ()
        todos = item.get("todos") or ()
        prepared_docs = item.get("prepared_documents") or ()
        links = item.get("links") or ()
        sources_detail = item.get("sources_detail") if isinstance(item.get("sources_detail"), Mapping) else {}
    else:
        channel = str(getattr(item, "channel", "") or "").strip().lower()
        title = str(getattr(item, "title", "") or "").strip()
        subject = str(getattr(item, "subject", "") or "").strip()
        summary = str(getattr(item, "summary", "") or "").strip()
        ask = str(getattr(item, "ask", "") or "").strip()
        note = str(getattr(item, "note", "") or "").strip()
        message = str(getattr(item, "message", "") or "").strip()
        due_at = getattr(item, "due_at", None)
        decisions = getattr(item, "decisions", ()) or ()
        options = getattr(item, "options", ()) or ()
        todos = getattr(item, "todos", ()) or ()
        prepared_docs = getattr(item, "prepared_documents", ()) or ()
        links = getattr(item, "links", ()) or ()
        sources_detail = getattr(item, "sources_detail", None)
        if not isinstance(sources_detail, Mapping):
            sources_detail = {}

    if due_at:
        return False
    if decisions or todos:
        return False

    has_attachments_or_records = bool(
        prepared_docs
        or sources_detail.get("attachments")
        or sources_detail.get("records")
        or any(
            isinstance(lk, Mapping) and str(lk.get("href") or "").startswith("/")
            for lk in links
        )
    )

    # Strip synthetic stub-downgrade prefix ("Confirm before sending: ...") so the word
    # "Confirm" added by downgrade_stub_draft never disguises a vague casual ping as a
    # genuine confirmation request.
    ask_for_cues = re.sub(r"^confirm\s+before\s+sending\s*:\s*", "", ask, flags=re.IGNORECASE).strip()
    combined = " ".join(x for x in (title, subject, summary, note, ask_for_cues, message[:600]) if x)
    if not combined:
        return False
    # Never filter anything referencing a real business record, order, PO, invoice, approval, review, or deadline.
    if _ACTIONABLE_BUSINESS_CUE_RE.search(combined):
        return False
    if has_attachments_or_records or _ATTACHMENT_CUE_RE.search(combined):
        return False

    # 1. Passive FYI reading/link drops (e.g. "Kindly go through these" + URLs,
    #    "X asks you to go through three ... links").
    msg_no_urls = re.sub(r"\s+", " ", _URL_RE.sub(" ", message)).strip()
    non_url_lines = [
        ln.strip() for ln in message.splitlines()
        if ln.strip() and not _URL_RE.fullmatch(ln.strip())
    ]
    short_msg = " ".join(non_url_lines).strip() if non_url_lines else msg_no_urls
    if _FYI_LINK_SUMMARY_RE.search(f"{title} {summary} {ask_for_cues} {subject}") and "?" not in msg_no_urls:
        return True
    if bool(_URL_RE.search(message)) and short_msg and len(short_msg.split()) <= 20 and "?" not in short_msg:
        if _PASSIVE_LINK_MSG_RE.match(short_msg):
            return True
        if non_url_lines and _PASSIVE_LINK_MSG_RE.match(non_url_lines[-1]):
            # Multi-line link share whose only prose line is a passive reading cue
            prose_words = sum(len(re.findall(r"[A-Za-z]+", _URL_RE.sub(" ", ln))) for ln in non_url_lines)
            if prose_words <= 14:
                return True

    # 2. Ultra-vague internal chat check-in pings (e.g. "How's it looking", "checking in")
    #    restricted strictly to internal chat (never external senders or real email threads)
    #    and never dropping urgent call requests ("Call my cell").
    side = str(sources_detail.get("side") or "").strip().lower()
    is_internal_chat = channel in ("teams", "chat") and side not in ("customer", "supplier", "outside")
    if is_internal_chat and not options:
        candidate = short_msg or msg_no_urls
        if candidate and len(candidate.split()) <= 6 and _VAGUE_CASUAL_PING_RE.match(candidate):
            return True

    return False


def dedupe_list_items(
    items: Sequence[dict[str, Any]],
    *,
    window_days: int = 14,
) -> list[dict[str, Any]]:
    """Suppress exact-title open duplicates for the same owner & matter kind within
    ``window_days`` at read time, keeping the newest (or drafted) card and never collapsing
    cards referencing different order/PO/lot codes."""
    if len(items) < 2:
        return list(items)
    kept: list[dict[str, Any]] = []
    seen: dict[tuple[str, str, str, str], list[tuple[int, Optional[dt.datetime], frozenset[str]]]] = {}
    window_sec = max(0, int(window_days)) * 86400

    for item in items:
        kind = str(item.get("kind_of_matter") or "").strip().lower()
        title_key = canonical_title_key(item.get("summary") or item.get("subject") or "")
        if kind not in ("promise", "wait") or len(title_key) < 8:
            kept.append(item)
            continue
        owner = str(item.get("owner") or "").strip().lower()
        cp = re.sub(r"\s+", " ", str(item.get("sender") or "").strip().lower())
        sig = (owner, kind, title_key, cp)
        basis = _as_dt(item.get("basis_at"))
        codes = distinct_codes(
            f"{item.get('summary') or ''} {item.get('subject') or ''} {item.get('note') or ''}"
        )
        matched_idx: Optional[int] = None
        for idx, prev_basis, prev_codes in seen.get(sig, ()):
            if prev_codes != codes:
                continue
            if basis is not None and prev_basis is not None:
                if abs((prev_basis - basis).total_seconds()) > window_sec:
                    continue
            matched_idx = idx
            break
        if matched_idx is not None:
            prev_item = kept[matched_idx]
            prev_rich = bool(prev_item.get("body") or prev_item.get("ask"))
            cur_rich = bool(item.get("body") or item.get("ask"))
            if cur_rich and not prev_rich:
                kept[matched_idx] = item
            continue
        pos = len(kept)
        kept.append(item)
        seen.setdefault(sig, []).append((pos, basis, codes))
    return kept
