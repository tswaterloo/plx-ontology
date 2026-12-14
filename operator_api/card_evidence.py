"""Why and evidence for one Assist card (an item on the reader's list): the exact messages,
records and files the card stands on, each with the line that bears on it and a link into its
original system (or, where none exists, the reason in words).

Vince (12-02): he clicks approvals without enough context to verify them. A card already
carries its reasoning (the plan's ``why``) and the handles it was prepared from (the matter's
cited messages and records); neither was shown. This module puts them in front of him:

* every cited handle is opened again **as the reader** (``backend.source``: the same gate as
  the ``/source`` page); one the reader may not open is counted, never named;
* each opened source is ranked by how much the card's own words depend on it
  (``rank``): the message the card is about first, then the sources sharing the most
  distinctive terms with the card (identifiers and dates weigh most, terms common to the
  whole thread least). A source sharing none of them is not listed (no padding); how many
  there were is said (``not_used``);
* each listed source carries a verbatim quote (the sentence that shares most of those terms)
  and what it shares (``why``), so a person sees why it is there;
* a link opens the original (Outlook through the reader's own copy, Teams, SharePoint,
  Mission Control); where none exists ``no_link`` says why (``source_links.no_link_reason``).

Nothing is written or sent. Evidence: isolated-fixture
(``operator_api/tests/test_card_evidence.py``) and real items read through the app;
live-unverified until walked after deploy.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import logging
import math
import re
import sqlite3
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from operating.crypto import app_seal

from . import models as m
from .errors import UserFacing
from .source_links import LinkReader, no_link_reason

LOG = logging.getLogger(__name__)

QUOTE_CHARS = 240        # a quote is one passage; the whole original opens from the item
READ_PARALLEL = 8        # sources opened at once (every cited source is opened: no cap)

_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9#./-]*[A-Za-z0-9]|[A-Za-z0-9]")
_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")
# words that carry no claim of their own (articles, pronouns, auxiliaries, greetings)
_STOP = frozenset("""
a about above after again all also am an and any are as at be because been before being below
between both but by can could did do does doing done down during each few for from further had
has have having he her here hers him his how i if in into is it its itself just let me more most
my no nor not now of off on once only or other our ours out over own same she should so some
such than that the their theirs them then there these they this those through to too under until
up very was we were what when where which while who whom why will with would you your yours
hi hello thanks thank regards please dear best kind cheers yes ok okay re fw fwd sent get got
one two new also still need needs needed like know see make made want go going come back
confirmed confirm date dates order orders pass along attached find update updated status
department requested
""".split())

_REC_NUM = re.compile(r"\b(?:PO|SO|OR|IN|INV|WO)[#\s-]*(\d{4,})\b", re.IGNORECASE)


def _record_nums(text: str) -> set[str]:
    """Explicit business document numbers (PO/SO/OR/IN/WO + 4+ digits), normalized to digits."""
    return {m.group(1).lstrip("0") or m.group(1) for m in _REC_NUM.finditer(str(text or ""))}


def _terms(text: str) -> dict[str, str]:
    """Distinctive terms of a text: ``{key: as written}``; a key is the term's letters and
    digits in lower case ("PO#4344" and "po4344" are one term). Words of 3+ letters that are
    not stop words, and any term holding a digit."""
    out: dict[str, str] = {}
    for w in _WORD.findall(str(text or "")):
        key = re.sub(r"[^a-z0-9]", "", w.lower())
        if not key:
            continue
        has_digit = any(c.isdigit() for c in key)
        if not has_digit and (len(key) < 3 or key in _STOP):
            continue
        if has_digit and len(key) < 2:
            continue
        out.setdefault(key, w)
    return out


def _weight(key: str) -> float:
    """An identifier, amount or date (a term with a digit) is worth three words."""
    return 3.0 if any(c.isdigit() for c in key) else 1.0


def _flat(text: str) -> str:
    return " ".join(str(text or "").split())


def _quote(text: str, keys: Mapping[str, float]) -> tuple[str, list[str], float]:
    """The passage of ``text`` sharing most weight with ``keys``: ``(quote, terms as written,
    score)``; verbatim, cut to ``QUOTE_CHARS`` around its first shared term."""
    best: tuple[float, str, list[str]] = (0.0, "", [])
    for raw in _SPLIT.split(str(text or "")):
        sent = _flat(raw)
        if not sent:
            continue
        got = _terms(sent)
        shared = [k for k in got if k in keys]
        score = sum(keys[k] for k in shared)
        if score > best[0]:
            best = (score, sent, [got[k] for k in shared])
    score, sent, shown = best
    if not sent:
        return "", [], 0.0
    if len(sent) > QUOTE_CHARS:
        room = QUOTE_CHARS - 2           # an ellipsis each side at most
        low = sent.lower()
        first = min((low.find(w.lower()) for w in shown if low.find(w.lower()) >= 0), default=0)
        start = max(0, min(first - 40, len(sent) - room))
        end = start + room
        sent = ("…" if start else "") + sent[start:end].strip() + ("…" if end < len(sent) else "")
    return sent, shown, score


MIN_SCORE = 1.5          # one distinctive identifier, or two distinctive words
RELATIVE = 0.3           # a source holding under 30% of the best source's share is not relied on


_DATE_ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_MONTH_NAMES = (
    "", "jan", "feb", "mar", "apr", "may", "jun",
    "jul", "aug", "sep", "oct", "nov", "dec",
)


def _named_by_who_and_date(claims_low: str, source: Mapping[str, Any]) -> bool:
    """True when ``claims_low`` explicitly cites this message by both its author (name or
    email local-part) and its date (``YYYY-MM-DD``, ``MM-DD``, or ``Mon D``), e.g.
    ``"Laura's 2026-12-01 reply"`` or ``"Laura's 12-01 reply"``."""
    who = str(source.get("who") or "").strip().lower()
    when = str(source.get("when") or "").strip()
    if not who or not when:
        return False
    dm = _DATE_ISO.search(when)
    if not dm:
        return False
    yyyy, mm, dd = dm.group(1), dm.group(2), dm.group(3)
    mon = _MONTH_NAMES[int(mm)] if 1 <= int(mm) <= 12 else ""
    d_nozero = str(int(dd))
    date_forms = [f"{yyyy}-{mm}-{dd}", f"{mm}-{dd}", f"{mm}/{dd}"]
    if mon:
        date_forms += [f"{mon} {d_nozero}", f"{mon} {dd}", f"{d_nozero} {mon}", f"{dd} {mon}"]
    if not any(df in claims_low for df in date_forms):
        return False
    local = who.split("@", 1)[0]
    who_tokens = [
        tok for tok in re.findall(r"[a-z]{3,}", f"{local} {who.split('<', 1)[0]}")
        if tok not in _STOP and tok not in ("com", "net", "org", "petrasoap", "petra")
    ]
    return any(re.search(rf"\b{re.escape(tok)}\b", claims_low) for tok in set(who_tokens))


def _first_sentence(text: str) -> str:
    for raw in _SPLIT.split(str(text or "")):
        sent = _flat(raw)
        if sent:
            return sent[:QUOTE_CHARS] if len(sent) <= QUOTE_CHARS else sent[:QUOTE_CHARS - 1].strip() + "…"
    return ""


def rank(claims: Sequence[str], sources: Sequence[Mapping[str, Any]], *,
         basis: str = "", reader: Optional[LinkReader] = None
         ) -> tuple[list[dict[str, Any]], int, int]:
    """``(evidence, not_used, repeated)``: the opened ``sources`` (each ``handle, system, kind, title,
    who, when, text, open_url, external_url, external_label``) that the ``claims`` (the
    card's own words) depend on, most first, each as an ``EvidenceItem`` with ``excerpt``
    (the verbatim passage), ``why`` and ``no_link``. ``basis``: the words of the message the
    card is about; the source holding them comes first. The rest are counted, never listed:
    ``not_used``, a source sharing too little with the claims (under ``MIN_SCORE``, or under
    ``RELATIVE`` of the best source); ``repeated``, one whose bearing passage repeats one
    already listed (a copy in another mailbox, or a reply quoting it)."""
    claim_terms: dict[str, str] = {}
    claim_rec_nums: set[str] = set()
    claims_low = " ".join(str(c or "") for c in claims).lower()
    for c in claims:
        claim_rec_nums |= _record_nums(c)
        for k, w in _terms(c).items():
            claim_terms.setdefault(k, w)
    # a message's own words are what it says; its subject line is the thread's, shared by every
    # message in it (a file's name is all a file without text has)
    bodies = [str(s.get("text") or "").strip() or str(s.get("title") or "") for s in sources]
    # a term in most of the sources (the parties, the thread's topic) says little about which
    # one a claim stands on: its weight falls with how many hold it
    n = max(1, len(sources))
    held: dict[str, int] = {}
    for t in bodies:
        for k in _terms(t):
            if k in claim_terms:
                held[k] = held.get(k, 0) + 1
    keys = {k: _weight(k) * (1.0 if n < 3 else math.log(1 + n / held.get(k, 1)) / math.log(1 + n))
            for k in claim_terms}
    basis_flat = _flat(basis).lower()
    # the copy that opens for the reader (it has a link) is read first, so it is the one kept
    order = sorted(range(len(sources)), key=lambda j: not sources[j].get("external_url"))
    found: list[tuple[int, float, tuple[str, int], dict[str, Any], str, list[str], bool]] = []
    for pos, i in enumerate(order):
        s, body = sources[i], bodies[i]
        is_basis = bool(basis_flat) and len(basis_flat) >= 8 and basis_flat in _flat(body).lower()
        if is_basis:
            quote, shown, score = _quote(body, {k: 1.0 for k in _terms(basis)})
            quote = quote or _flat(basis)[:QUOTE_CHARS]     # words too plain to score ("Let me know.")
            # a later reply quoting the message holds its words too: the earliest is the message
            found.append((0, -score, (str(s.get("when") or "~"), pos), dict(s), quote, shown, False))
        else:
            quote, shown, score = _quote(body, keys)
            explicit = _named_by_who_and_date(claims_low, s)
            if explicit and not quote:
                quote = _first_sentence(body)
            found.append((1, -(score + (4.0 if explicit else 0.0)), ("", pos), dict(s), quote, shown, explicit))
    best = max((-t[1] for t in found if t[0] == 1), default=0.0)
    found.sort(key=lambda t: t[:3])
    out: list[dict[str, Any]] = []
    quoted: set[str] = set()
    not_used = repeated = 0
    for tier, neg, _i, s, quote, shown, explicit in found:
        score = -neg
        # If the card names specific PO/order numbers and this supporting source names only
        # *different* PO/order numbers (e.g. PO 100481 card pulling an unrelated RE: PO#5553 mail),
        # reject it so unrelated documents never masquerade as evidence.
        if tier == 1 and claim_rec_nums:
            src_nums = _record_nums(f"{s.get('title') or ''} {s.get('text') or ''}")
            if src_nums and not (src_nums & claim_rec_nums):
                not_used += 1
                continue
        # enough in its own right (terms at full weight), and enough beside the best source
        own = sum(_weight(re.sub(r"[^a-z0-9]", "", w.lower())) for w in set(shown))
        if tier == 1 and not explicit and (own < MIN_SCORE or score < RELATIVE * best):
            not_used += 1
            continue
        said = " ".join(re.findall(r"[a-z0-9]+", quote.lower()))   # a quoted copy ("> ...") is the same words
        if said and said in quoted:
            repeated += 1
            continue
        quoted.add(said)
        from .source_links import describe_source_link
        ext = s.get("external_url") or None
        honest = describe_source_link(
            s["handle"], s.get("system") or "",
            external_url=ext, external_label=s.get("external_label") if ext else None,
            reader=reader,
            no_link_override=s.get("copy_note") if not ext else None,
        )
        out.append({
            "handle": s["handle"], "system": s.get("system") or "File",
            "kind": s.get("kind") or "Source", "title": s.get("title") or s.get("kind") or "Source",
            "who": s.get("who"), "when": s.get("when"),
            "excerpt": quote or None, "opened": True,
            "open_url": s.get("open_url"),
            "external_url": honest["external_url"], "external_label": honest["external_label"],
            # the message the card is about says so; a supporting source carries no line (the
            # words it shares with the card explain nothing to a person)
            "why": "The message this card is about" if tier == 0 else None,
            "no_link": honest["no_link"],
            "opens_copy": honest["opens_copy"],
            "copy_label": honest["copy_label"],
        })
    return out, not_used, repeated


# ---------------------------------------------------------------- the reader's links


def link_reader(backend: Any, reader: Any) -> LinkReader:
    """The reader's own mailboxes and a finder for their copy of a message (``LinkReader``)."""
    from .autopilot_area import _principals
    from operating.proactive_commitments import owner_ids
    from . import assist_routes

    mailboxes = frozenset(owner_ids(_principals(reader)))
    session = getattr(reader, "session", None)
    identities = frozenset(str(i).strip().lower() for i in (
        *(getattr(session, "identities", ()) or ()), getattr(reader, "email", None) or "",
        getattr(session, "email", None) or "", getattr(session, "subject_oid", None) or "")
        if str(i).strip())
    pool = assist_routes._pool(backend)
    if pool is None or not mailboxes:
        return LinkReader(mailboxes=mailboxes, identities=identities)

    def find_copies(handles: Sequence[str], boxes: frozenset[str]) -> Mapping[str, str]:
        from operating.crypto.comms import relation
        emails = relation("emails")
        with pool.connection() as pg:
            pg.execute("SET LOCAL statement_timeout = '4s'")
            rows = pg.execute(
                f"SELECT o.handle, c.handle FROM {emails} o JOIN {emails} c "
                "ON c.message_id = o.message_id AND c.mailbox = ANY(%(boxes)s) "
                "WHERE o.handle = ANY(%(handles)s) AND o.message_id IS NOT NULL",
                {"boxes": sorted(boxes), "handles": list(handles)}).fetchall()
            pg.rollback()
        return {str(a): str(b) for a, b in rows if a and b}

    return LinkReader(mailboxes=mailboxes, find_copies=find_copies, identities=identities)


# ---------------------------------------------------------------- one card


def _texts(item: Mapping[str, Any]) -> list[str]:
    out = [str(item.get(k) or "") for k in ("why", "ask", "body", "summary", "subject", "note")]
    out += [str(f) for f in item.get("facts") or ()]
    for o in item.get("options") or ():
        if isinstance(o, Mapping):
            out += [str(o.get(k) or "") for k in ("label", "reply", "why", "risk")]
    for d in item.get("decisions") or ():
        if isinstance(d, Mapping):
            out.append(str(d.get("question") or ""))
            for o in d.get("options") or ():
                if isinstance(o, Mapping):
                    out += [str(o.get(k) or "") for k in ("label", "why", "risk")]
    for t in item.get("todos") or ():
        if isinstance(t, Mapping):
            out += [str(t.get(k) or "") for k in ("record", "what")]
    return [t for t in out if t.strip()]


def _queue_citations(state: Optional[Path], item_id: str) -> list[str]:
    """A queue card's (``ap_...``) cited handles, from the autopilot queue store."""
    if state is None:
        return []
    db = Path(state) / "autopilot" / "autopilot.sqlite"
    if not db.is_file():
        return []
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
        try:
            row = conn.execute("SELECT citations FROM items WHERE item_id = ?", (item_id,)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        LOG.warning("card evidence: the queue store could not be read", exc_info=True)
        raise UserFacing("source_unavailable", "This card's sources could not be read just now.", 503)
    try:
        got = json.loads(row[0]) if row and row[0] else []
    except ValueError:
        got = []
    return [str(h) for h in got if isinstance(h, str) and "://" in h]


def _plan_handles(plan: Any) -> list[str]:
    """Handles opened by the planner (``plan.opened_handles``) or prepared session
    (``plan.prepared.reads``), excluding web URLs and expired session-only refs."""
    if not isinstance(plan, Mapping):
        return []
    prepared = plan.get("prepared") if isinstance(plan.get("prepared"), Mapping) else {}
    raw = [*(plan.get("opened_handles") or ()), *(prepared.get("reads") or ())]
    out: list[str] = []
    for h in raw:
        s = str(h or "").strip()
        if _HANDLE.match(s) and not s.startswith(("http://", "https://")) and not _SESSION_ONLY.match(s):
            out.append(s)
    return out


def _legacy_thread_handles(pg: Any, sources: Any, *, limit: int = 50) -> list[str]:
    """For plans stored before ``plan.opened_handles`` was recorded, collect the thread's
    non-excluded message handles so messages named in ``plan.why`` (e.g. a later reply) can
    still be opened and ranked through the reader's permission door."""
    readings = (sources or {}).get("readings") if isinstance(sources, Mapping) else None
    if not isinstance(readings, list) or not readings:
        return []
    last = readings[-1]
    if not isinstance(last, (list, tuple)) or len(last) < 2:
        return []
    src, mkey = str(last[0] or ""), str(last[1] or "")
    if src not in ("emails", "teams_messages") or not mkey:
        return []
    try:
        trow = pg.execute(
            "SELECT thread_key FROM assist.readings WHERE source = %s AND message_key = %s",
            (src, mkey),
        ).fetchone()
        tkey = str(trow[0] or "").strip() if trow else ""
        if not tkey:
            return []
        from operating.crypto.comms import relation as comms_rel
        if src == "emails":
            rel = comms_rel("emails", named=True)
            rows = pg.execute(
                f"SELECT DISTINCT ON (coalesce(message_id, handle)) handle "
                f"FROM {rel} WHERE thread = %s AND NOT coalesce(excluded, false) AND ai_ok "
                "ORDER BY coalesce(message_id, handle), received_at DESC NULLS LAST LIMIT %s",
                (tkey, limit),
            ).fetchall()
        else:
            rel = comms_rel("teams_messages", named=True)
            rows = pg.execute(
                f"SELECT handle FROM {rel} "
                "WHERE chat = %s AND NOT coalesce(excluded, false) AND ai_ok "
                "ORDER BY created_at DESC NULLS LAST LIMIT %s",
                (tkey, limit),
            ).fetchall()
        return [str(r[0]) for r in rows if r and r[0]]
    except Exception:  # noqa: BLE001 - optional enrichment; basis handles still stand
        return []


def _prefer_reader_copies(handles: Sequence[str], lr: Optional[LinkReader]) -> list[str]:
    """For ``graph-mail://`` handles pointing at another mailbox, substitute the reader's own
    copy of the same message when ``lr.find_copies`` finds one, so the reader opens their own
    copy with a working Outlook link instead of hitting a permission error on another mailbox."""
    if lr is None or not lr.mailboxes or not callable(lr.find_copies):
        return list(handles)
    foreign: list[str] = []
    for h in handles:
        if h.startswith("graph-mail://"):
            mbx = h[len("graph-mail://"):].split("/", 1)[0].strip().lower()
            if mbx and mbx not in lr.mailboxes:
                foreign.append(h)
    if not foreign:
        return list(handles)
    try:
        copies = lr.find_copies(foreign, lr.mailboxes) or {}
    except Exception:  # noqa: BLE001 - fail safe: keep original handles for backend.source gate
        return list(handles)
    return list(dict.fromkeys(copies.get(h, h) for h in handles))


def _matter_detail(backend: Any, item_id: str) -> tuple[list[str], str, str]:
    """A matter's cited handles (the door decided every one readable before the card was
    listed), its plan's opened handles, its plan's reasoning and the quoted message, as stored."""
    from . import assist_routes
    pool = assist_routes._pool(backend)
    if pool is None:
        raise UserFacing("source_unavailable", "The Assist store is not connected here.", 503)
    with pool.connection() as pg:
        # the plan and the quote are sealed values: opened in the statement (as assist_matters does)
        quote = app_seal.opened_sql(
            "v.quote", "assist.readings", "quote", "v",
            row_key_sql="v.source || '|' || (v.sources->'readings'->-1->>1)")
        plan = app_seal.opened_sql("v.plan", "assist.matters", "plan", "v")
        row = pg.execute(f"SELECT v.handles, v.sources, {plan}, {quote} "
                         "FROM assist.matter_items v WHERE v.matter_id = %s", (item_id,)).fetchone()
        legacy_thread: list[str] = []
        if row is not None:
            _h, _s, _p, _q = row
            if isinstance(_p, Mapping) and "opened_handles" not in _p and not _plan_handles(_p):
                legacy_thread = _legacy_thread_handles(pg, _s)
        pg.rollback()
    if row is None:
        raise UserFacing("not_found", "That item is not on your list.", 404)
    handles, sources, plan, quote = row
    cites = list(handles or ())
    cites += [str(h) for h in (sources or {}).get("records") or () if str(h).count("://")]
    cites += _plan_handles(plan)
    cites += legacy_thread
    why = str((plan or {}).get("why") or "") if isinstance(plan, Mapping) else ""
    return list(dict.fromkeys(cites)), why, str(quote or "")


def _opened(backend: Any, reader: Any, handles: Sequence[str]) -> tuple[list[dict[str, Any]], int]:
    """Each handle opened as the reader (``backend.source``: the ``/source`` page's gate);
    ``(sources, not_opened)``: one the reader may not open (or that is gone) is counted."""
    def one(h: str) -> Optional[dict[str, Any]]:
        try:
            sv = backend.source(reader, h, 0)
        except Exception:  # noqa: BLE001 - not found and no access read the same: counted
            return None
        fields = sv.fields or {}
        from .ask_evidence import display_text
        who = display_text(fields.get("sender") or fields.get("from") or fields.get("organizer"))
        return {"handle": sv.handle or h, "system": sv.system, "kind": sv.label,
                "title": display_text(sv.title) or sv.label, "who": who, "when": sv.as_of,
                "text": sv.text or " ".join(f"{k}: {v}" for k, v in fields.items()),
                "open_url": f"/source?handle={_q(sv.handle or h)}",
                "external_url": sv.external_url, "external_label": sv.external_label,
                "copy_note": sv.copy_note}

    if not handles:
        return [], 0
    with ThreadPoolExecutor(max_workers=min(READ_PARALLEL, len(handles)),
                            thread_name_prefix="card-evidence") as ex:
        got = list(ex.map(one, handles))
    opened = [g for g in got if g is not None]
    return opened, len(got) - len(opened)


def _q(h: str) -> str:
    from urllib.parse import quote
    return quote(h, safe="")


def for_item(backend: Any, reader: Any, item_id: str) -> m.CardEvidence:
    """``GET /api/autopilot/items/{id}/evidence``: the card must be on the reader's list as
    the list shows it (else 404, the same as a card that does not exist)."""
    from . import assist_routes
    if str(item_id).startswith("ap_"):
        listed = [i for i in backend._prepared_read(reader).items if i.item_id == item_id]
        if not listed:
            raise UserFacing("not_found", "That item is not on your list.", 404)
        item = listed[0].model_dump()
        handles, why, basis = _queue_citations(backend._apa_state(), item_id), "", str(item.get("message") or "")
    else:
        got = assist_routes.matters_list(backend, reader, all_ages=True, include_queue=False,
                                         matter_id=item_id)
        listed = [i for i in got.items if i.item_id == item_id]
        if not listed:
            raise UserFacing("not_found", "That item is not on your list.", 404)
        item = listed[0].model_dump()
        handles, why, basis = _matter_detail(backend, item_id)
    item["why"] = why or item.get("why") or ""
    lr = link_reader(backend, reader)
    resolved_handles = _prefer_reader_copies(handles, lr)
    sources, not_opened = _opened(backend, reader, resolved_handles)
    evidence, not_used, repeated = rank(_texts(item) + [basis], sources, basis=basis,
                                        reader=lr)
    return m.CardEvidence(
        item_id=item_id, why=item["why"] or None,
        evidence=[m.EvidenceItem(**e) for e in evidence],
        cited=len(resolved_handles), not_used=not_used, repeated=repeated, not_opened=not_opened)


_HANDLE = re.compile(r"^[a-z][a-z0-9-]*://\S+$")
_SESSION_ONLY = re.compile(r"^[a-z][a-z0-9-]*://r\.[a-z2-7]{10}$")


def _piece_handles(piece: Mapping[str, Any]) -> list[str]:
    """The records and messages a job piece cites (what its plan named and what it read), once each.
    A web address is a page the piece read, not a record of ours, and is not listed here."""
    out: list[str] = []
    for h in [*(piece.get("planned_records") or ()), *(piece.get("reads") or ())]:
        h = str(h or "").strip()
        if _HANDLE.match(h) and not h.startswith(("http://", "https://")):
            out.append(h)
    return list(dict.fromkeys(out))


def for_piece(backend: Any, reader: Any, job: Mapping[str, Any], n: int) -> m.CardEvidence:
    """``GET /api/assist/jobs/{id}/pieces/{n}/evidence``: the same evidence as an item's (each cited
    source opened as the reader, ranked by what the piece's own words depend on, with its line,
    who and when, and its link), for one piece of the reader's own job. A short reference that
    only meant something inside the session that wrote it (``teams-chat://r.xxxx``: jobs kept
    before 12-02) cannot be opened and is counted in ``not_opened``, never listed as a source."""
    piece = next((p for p in job.get("pieces") or () if p.get("n") == n), None)
    if piece is None:
        raise UserFacing("not_found", "That piece is not on this job.", 404)
    handles = _piece_handles(piece)
    openable = [h for h in handles if not _SESSION_ONLY.match(h)]
    lost = len(handles) - len(openable)
    ask = piece.get("ask") if isinstance(piece.get("ask"), Mapping) else {}
    claims = [str(piece.get(k) or "") for k in ("title", "why", "summary", "reply", "note", "instruction")]
    claims.append(str(ask.get("question") or ask.get("ask") or ""))
    for o in (ask.get("options") or ()):
        if isinstance(o, Mapping):
            claims += [str(o.get(k) or "") for k in ("label", "reply", "why", "risk")]
    for t in piece.get("todos") or ():
        if isinstance(t, Mapping):
            claims += [str(t.get(k) or "") for k in ("record", "what")]
    basis = str(piece.get("message") or "")
    sources, not_opened = _opened(backend, reader, openable)
    evidence, not_used, repeated = rank([c for c in claims if c.strip()] + [basis], sources, basis=basis,
                                        reader=link_reader(backend, reader))
    return m.CardEvidence(
        item_id=f"{job.get('job_id')}:{n}", why=str(piece.get("why") or "") or None,
        evidence=[m.EvidenceItem(**e) for e in evidence],
        cited=len(handles), not_used=not_used, repeated=repeated, not_opened=not_opened + lost)
