"""The work log: one append-only timeline of what each person does and receives in the
Workbench, linked to the records and people involved, searchable, resumable and the
assistant's memory of that person's work.

**One log, no copies.** Every existing path keeps its own store (the actions journal, the
autopilot queue and its decisions journal, the write intents journal, the watchlists, the
feedback store, the AI watcher's item states); after it succeeds the API appends one
event here naming that store and the item's id there (``source``, ``source_id``). An
event says who (the reader key and name), what (``kind`` and ``verb`` from ``VERBS``; an
unknown pair is refused), when, the records (``event_record`` indexes them for the record
page) and the people (addresses) it involved, and its ``thread``: what "continue"
reopens (``ask:<conversation>``, ``autopilot:<item>``, ``card:<card>``,
``write:<intent>``, ``record:<type>/<id>``). Ask answers were never kept anywhere
durable, so an Ask event keeps the question and the answer as its reader saw it
(``detail``): continuing a session rebuilds it from the log.

**Organise.** A person names, pins, attaches to a case or closes a thread of their own
(``thread``: the only mutable rows; events are append-only, triggers refuse an update or
delete).

**Follow-through.** A message sent through the approvals desk or by an accepted autopilot
item opens a loop (``awaiting``: the reader's mailbox, the recipients, the thread, due
``REPLY_HOURS`` after sending, the autopilot's own reply window). Its state is read, never
stored: ``answered`` when the autopilot's inbound tracking (``operating.autopilot.Queue``
``inbound``: mailbox, thread and sender digests, no text) holds a message in the same
thread or from a recipient to that mailbox after the send; ``closed`` when the person
closed it; ``overdue`` after the window, with a nudge and a follow-up the person can ask
to draft; else ``waiting``.

**Who sees what.** A person reads only their own log; the owner (the owner-open reader,
``Backend._is_owner``) may read everyone's. The people exclusion is fail closed both ways:
with the guard unavailable nothing is written and nothing is shown; an event whose actor
or any person it names is excluded (or undecided inside the company's domains) is never
written, and a row is re-checked against the guard on every read. Text is cleaned as the
feedback store cleans it (no secret-looking string, no excluded person's id or address).

**Memory.** ``recall`` reads one person's log for a window, a record or words (the
memory-recall eval reads it); no text here decides what a question is about.

**Sealed Ask history** (security plan v4, record door; ``PLX_RECORD_SEAL``, off by default):
with it on, an Ask event's question (``title``) and its kept answer are written sealed for the
asking person (``operating.record_door.context.seal_value``, owner = the reader key's
``employee:<oid>``); ``detail`` then holds only what the log's own SQL reads (service,
outcome, status, ids, the answer's timing and step count) plus ``_sealed``. Every read opens a
page's sealed values in one door call per column (``_unseal``); word searches over Ask text
run on the opened text (``_word_match``) when sealing is not off. A value the reader may not
open shows as such (``not_opened``), never as empty. A service session's ask (no person) is
written plain. Chat names (``thread.name``) are not sealed yet.

Stored at ``<state>/work-log/work-log.sqlite`` (``PLX_WORK_LOG_DIR`` overrides; memory
without a state directory), 0600 in a 0700 folder.
"""

from __future__ import annotations

from decimal import Decimal
import json
from collections import OrderedDict
import logging
import os
import re
import secrets
import sqlite3
import sys
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional, Sequence

from operating import declared_schema as _schemas
from operating.declared_schema import work_log as _WORK_LOG
from operating.app_tables import rows as _rows

from . import feedback as fb
from .ask_drafts import linked_records
from operating.file_modes import keep_private, make_absent

log = logging.getLogger("operator_api.work_log")

VERBS: dict[str, frozenset[str]] = {
    "ask": frozenset({"asked", "failed", "stopped"}),
    "alert": frozenset({"seen", "dismissed", "snoozed", "reopened", "rated"}),
    "autopilot": frozenset({"prepared", "edited", "accepted", "rejected", "snoozed",
                            "sent"}),
    "action": frozenset({"sent", "replied", "forwarded", "messaged", "follow_up", "done",
                         "snoozed", "dismissed", "assigned", "prepared"}),
    "write": frozenset({"prepared", "approved", "executed"}),
    "watch": frozenset({"followed", "unfollowed", "rule_added", "rule_removed"}),
    "note": frozenset({"noted", "rated"}),
    "save": frozenset({"saved", "unsaved"}),
}
KINDS = tuple(VERBS)
REPLY_HOURS = 72          # operating.autopilot.REPLY_HOURS: the window a reply counts in
MAX_DETAIL = 2_000_000    # an Ask answer as JSON (2 MB)
EVENT_BATCH = 500         # matching rows read (and exclusion-checked) at a time (API-008)
# What an answer too large to keep whole keeps (API-010): the rendered answer, charts,
# instruction and drafts; ``_kept`` says it is partial.
_KEPT_CORE = ("question", "conversation_id", "answer_id", "outcome", "latency_ms",
              "direct_answer", "charts", "documents", "work_items", "instruction", "drafts",
              "answer", "markdown", "summary", "_door_mark", "_sql_tables", "service")
PARTIAL_TURN = ("This answer was too large to keep in full: its drafts and the question "
                "are kept. Ask again to see the whole answer.")


SEAL_TABLE = "work_log.event"
# what the log's own SQL reads of an Ask event (chats, observed, status): kept plain beside the
# sealed answer
_PLAIN_META = ("service", "outcome", "status", "answer_id", "conversation_id", "latency_ms",
               "_kept")


def _owner_oid(reader_key: Any) -> str:
    key = str(reader_key or "")
    return key[len("employee:"):] if key.startswith("employee:") and "," not in key else ""


def _seal_key(reader_key: str, at: str, thread: str, source_id: Optional[str]) -> str:
    return f"{reader_key}|{at}|{thread}|{source_id or ''}"


def _review_numbers(review: Any) -> Optional[dict[str, Any]]:
    if not isinstance(review, Mapping):
        return None
    cost = review.get("cost") if isinstance(review.get("cost"), Mapping) else {}
    steps = review.get("steps")
    return {"stream_ms": review.get("stream_ms"), "error": review.get("error"),
            "cost": {"cost_usd_estimate": cost.get("cost_usd_estimate")},
            "steps": [{}] * len(steps) if isinstance(steps, list) else None}


def _sealed_ask(reader_key: str, at: str, thread: str, source_id: Optional[str], title: str,
                detail: Optional[str]) -> tuple[str, Optional[str]]:
    """(title, detail) of an Ask event as stored: sealed when ``PLX_RECORD_SEAL`` is on and
    the reader is a person; else as given."""
    from operating.record_door import sealed
    from operating.record_door.context import seal_value
    oid = _owner_oid(reader_key)
    if sealed.mode() != "on" or not oid:
        return title, detail
    key = _seal_key(reader_key, at, thread, source_id)
    try:
        parsed = json.loads(detail) if detail else None
    except ValueError:
        parsed = None
    meta = {k: parsed[k] for k in _PLAIN_META if isinstance(parsed, dict) and k in parsed}
    review = _review_numbers(parsed.get("_review")) if isinstance(parsed, dict) else None
    if review is not None:
        meta["_review"] = review
    stored = {**meta, "_sealed": seal_value(SEAL_TABLE, "detail", key, oid, detail)} \
        if detail is not None else None
    return (seal_value(SEAL_TABLE, "title", key, oid, title),
            json.dumps(stored, ensure_ascii=False) if stored is not None else None)


def _unseal(rows: Iterable[Any]) -> list[dict[str, Any]]:
    """``rows`` as dicts with sealed Ask titles and answers opened through the record door:
    one call per column for all of them. A value not opened: ``title`` "" and ``detail`` the
    plain meta plus ``_not_opened`` (why), and ``not_opened`` on the row."""
    from operating.record_door import sealed
    out = [dict(r) for r in rows]
    holders = []
    for r in out:
        d = r.get("detail")
        inner = None
        if isinstance(d, str) and '"_sealed"' in d:
            try:
                parsed = json.loads(d)
                inner = parsed.get("_sealed") if isinstance(parsed, dict) else None
            except ValueError:
                inner = None
            if not sealed.is_sealed(inner):
                inner = None
        holders.append(inner)
    if not any(sealed.is_sealed(r.get("title")) for r in out) and not any(holders):
        return out
    from operating.record_door.context import NotOpened, open_values
    keys = [(_seal_key(r.get("reader"), r.get("at"), r.get("thread"), r.get("source_id")),
             _owner_oid(r.get("reader"))) for r in out]
    titles = open_values(SEAL_TABLE, "title", [(k, o, r.get("title"))
                                               for (k, o), r in zip(keys, out)],
                         purpose="ask history")
    details = open_values(SEAL_TABLE, "detail", [(k, o, h) for (k, o), h in zip(keys, holders)],
                          purpose="ask history")
    for r, t, d, h in zip(out, titles, details, holders):
        if isinstance(t, NotOpened):
            r["title"], r["not_opened"] = "", t.why
        else:
            r["title"] = t
        if h is None:
            continue
        if isinstance(d, NotOpened):
            meta = json.loads(r["detail"])
            meta.pop("_sealed", None)
            r["detail"] = json.dumps({**meta, "_not_opened": d.why})
            r["not_opened"] = d.why
        else:
            r["detail"] = d
    return out


# what ``WorkLog.asks_reduced`` holds for every reader together (a memory bound on a kept
# result, not on what is read: a result larger than this is read anew each time)
ASKS_KEPT_BYTES = 128 << 20


def _word_match(row: Mapping[str, Any], words: Sequence[str], *extra: Any) -> bool:
    """Any of ``words`` in the row's (opened) title, Ask detail or ``extra`` texts."""
    said = " ".join([str(row.get("title") or ""), *[str(x or "") for x in extra],
                     str(row.get("detail") or "") if row.get("kind", "ask") == "ask"
                     else ""]).lower()
    return any(w in said for w in words)


def _sealing() -> bool:
    from operating.record_door import sealed
    return sealed.mode() != "off"


def _trimmed_full_detail(detail: Mapping[str, Any]) -> Optional[str]:
    """Try keeping the complete AnswerPayload by stripping internal ``_review`` traces, then
    the re-render source ``_raw`` (it repeats the cited rows; without it the answer reopens
    as first printed), and only then capping oversized ``cited`` tables before falling back
    to partial truncation."""
    slim = {k: v for k, v in detail.items() if k != "_review"}
    text = json.dumps(slim, ensure_ascii=False, default=str)
    if len(text) <= MAX_DETAIL:
        return text
    if slim.pop("_raw", None) is not None:
        text = json.dumps(slim, ensure_ascii=False, default=str)
        if len(text) <= MAX_DETAIL:
            return text
    if isinstance(slim.get("cited"), list) and slim["cited"]:
        trimmed_cited = []
        for tbl in slim["cited"][:10]:
            if isinstance(tbl, Mapping):
                rows = tbl.get("rows")
                trimmed_cited.append({
                    **tbl,
                    "rows": list(rows)[:15] if isinstance(rows, list) else rows,
                })
            else:
                trimmed_cited.append(tbl)
        slim = {**slim, "cited": trimmed_cited}
        text = json.dumps(slim, ensure_ascii=False, default=str)
        if len(text) <= MAX_DETAIL:
            return text
    return None


def _kept_detail(detail: Any) -> str:
    """``detail`` as JSON within ``MAX_DETAIL``: whole, else trimmed of bulky review/cited
    tails while keeping the full payload, else its core (API-010) with every handle the whole
    one cites (so a re-check of its sources stays complete; drafts go when those cannot be
    decided), else only that it was not kept."""
    whole = json.dumps(detail, ensure_ascii=False, default=str)
    if len(whole) <= MAX_DETAIL:
        return whole
    if not isinstance(detail, dict):
        return json.dumps({"_kept": "none"})
    trimmed = _trimmed_full_detail(detail)
    if trimmed is not None:
        return trimmed
    from .ask_drafts import cited_handles
    core = {k: detail[k] for k in _KEPT_CORE if k in detail}
    try:
        core["_cited"] = {"citations": cited_handles(detail)}
    except ValueError:
        core.pop("drafts", None)
        core["_cited"] = {"system": "undecided", "quote": "a source without a handle"}
    core["_kept"] = "partial"
    for extra in ("facts", "subjects", "follow_ups", "not_found", "hidden", "freshness",
                  "coverage", "latency_ms", "cited_more", "definitions"):   # what a draft's typed values are checked against & answer metadata
        if extra in detail:
            wider = {**core, extra: detail[extra]}
            if len(json.dumps(wider, ensure_ascii=False, default=str)) <= MAX_DETAIL:
                core = wider
    text = json.dumps(core, ensure_ascii=False, default=str)
    if len(text) <= MAX_DETAIL:
        return text
    return json.dumps({"_kept": "none", "question": str(detail.get("question") or "")[:2000],
                       "conversation_id": detail.get("conversation_id"),
                       "answer_id": detail.get("answer_id"),
                       "outcome": detail.get("outcome") or "answered",
                       "latency_ms": detail.get("latency_ms") if isinstance(detail.get("latency_ms"), int) else 0},
                      default=str)
_THREAD = re.compile(r"^(ask|autopilot|card|write|record|alert|case):[A-Za-z0-9_.:/@#-]{1,400}$")
_CASE = re.compile(r"^[A-Za-z0-9_.:-]{1,120}$")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _instant(text: Any) -> Optional[datetime]:
    try:
        moment = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def valid_thread(thread: Any) -> bool:
    return isinstance(thread, str) and bool(_THREAD.match(thread))


# ---- the people exclusion -------------------------------------------------------------------

def exclusion() -> Any:
    return fb.exclusion()


def _actor_ids(reader: Any) -> list[str]:
    """The identities that name ``reader`` (object ids, addresses, principal keys)."""
    session = getattr(reader, "session", None)
    ids = [*getattr(session, "identities", ()), getattr(session, "subject_oid", None),
           getattr(reader, "email", None), *fb._UUID.findall(str(getattr(reader, "key", "") or ""))]
    return [str(v) for v in ids if v]


def _actor_excluded(guard: Any, reader: Any) -> bool:
    """Whether the reader is (or cannot be told from) an excluded person: fail closed
    (``feedback.person_excluded``: their object id decides)."""
    return fb.person_excluded(guard, _actor_ids(reader))


def _person_excluded(guard: Any, value: str) -> bool:
    value = value.strip().lower()
    if "@" in value:
        return fb._excluded_address(guard, value)
    if fb._UUID.fullmatch(value):
        return fb._excluded_id(guard, value)
    return False


def _row_excluded(guard: Any, row: Mapping[str, Any]) -> bool:
    if guard is None or getattr(guard, "unavailable", "absent"):
        return True
    if any(fb._excluded_id(guard, o.lower()) for o in fb._UUID.findall(row["reader"])):
        return True
    return any(_person_excluded(guard, p) for p in json.loads(row["people"] or "[]"))


# ---- the store ------------------------------------------------------------------------------

_CHAT_FOCUS_PREFIX_RE = re.compile(r"^focus\s+on\s+[^:]{1,80}:\s*", re.IGNORECASE)
_PORTED_HEADER_RE = re.compile(r"\[Ported\s+context:\s*([^\]]+?)\]", re.IGNORECASE)
_PORTED_FOOTER_RE = re.compile(
    r"---\s*Use the ported context above together with verified workspace records to answer\.\s*",
    re.IGNORECASE,
)
_PORTED_TRUNC_RE = re.compile(r"^\[Ported\s+context:\s*(.+)$", re.IGNORECASE)


def _strip_ported_context_prefix(text: str) -> str:
    """Strip a wire-encoded ``[Ported context: Kind - Title] ... --- Use the ported
    context above ...`` block so Ask chat sidebar titles show the user's clean question."""
    if not text:
        return ""
    header_m = _PORTED_HEADER_RE.search(text)
    if header_m is not None:
        before = text[: header_m.start()].strip()
        if not before or _CHAT_FOCUS_PREFIX_RE.fullmatch(before + " "):
            from_header = text[header_m.start() :]
            footer_m = _PORTED_FOOTER_RE.search(from_header)
            if footer_m is not None:
                after = from_header[footer_m.end() :].strip()
                if after:
                    return after
            inner = header_m.group(1).strip()
            if " - " in inner:
                _, _, title = inner.partition(" - ")
                if title.strip():
                    return title.strip()
            return inner
    trunc_m = _PORTED_TRUNC_RE.match(text)
    if trunc_m is not None:
        inner = trunc_m.group(1).rstrip("]").strip()
        if " - " in inner:
            _, _, title = inner.partition(" - ")
            if title.strip():
                return title.strip()
        return inner
    return text
_CHAT_FILLER_RE = re.compile(  # guard-ok: display-only conversational filler stripping for Ask chat sidebar titles; never routes or classifies meaning
    r"^(?:"
    r"(?:hey|hi|hello)(?:\s+there)?\b[\s,:-]*|"
    r"(?:no\s+any\s+other|no|nope|nah|wait|actually|ok|okay|well)\b[\s,:-]*|"
    r"please\b[\s,:-]*|"
    r"(?:can|could|would|will)\s+you(?:\s+please)?\b[\s,:-]*|"
    r"(?:figure|find)\s+out(?:\s+(?:the|our))?\b[\s,:-]*|"
    r"(?:help\s+me(?:\s+to)?|i\s+(?:want|need)\s+to)\b[\s,:-]*|"
    r"(?:show|give|tell|find|get|list)\s+me(?:\s+(?:a\s+list\s+of|all\s+of|all|about|of))?\b[\s,:-]*|"
    r"(?:find|list)\s+all(?:\s+of)?\b[\s,:-]*|"
    r"(?:pull|look)\s+up\b[\s,:-]*|"
    r"(?:make|build|create)\s+(?:me\s+)?(?:a\s+)?(?:nice\s+)?|"
    r"what\s+are\s+(?:the\s+)?(?=[\w].{4,})"
    r")",
    re.IGNORECASE,
)
_CHAT_DANGLING_LEAD_RE = re.compile(  # guard-ok: strips orphan leading preposition left only after filler stripping in Ask chat titles
    r"^(?:of|about|for)\s+(?=\S)",
    re.IGNORECASE,
)
_CHAT_SECOND_CLAUSE_RE = re.compile(  # guard-ok: display-only clause trimming for long rambling Ask chat titles
    r"\s+(?:and|also)\s+(?:figure|tell|explain|show|why|can\s+you|what|how|create)\b.*$",
    re.IGNORECASE,
)
_CHAT_PAREN_ASIDE_RE = re.compile(r"\s*\([^)]{1,40}\)")
_CHAT_SENTENCE_SPLIT_RE = re.compile(
    r"(?:[?!]|"
    r"(?<!\bDr)(?<!\bMr)(?<!\bMs)(?<!\bVs)(?<!\bSt)(?<!\bJr)(?<!\bSr)(?<!\bCo)(?<!\bNo)"
    r"(?<!\bMrs)(?<!\bInc)(?<!\bLtd)(?<!\bEtc)\.)(?:\s+|$)",
    re.IGNORECASE,
)
_CHAT_TRAILING_FILLERS = frozenset({  # guard-ok: English grammatical connectors trimmed only at the end of a clipped Ask chat title
    "and", "or", "the", "a", "an", "of", "in", "for", "to", "with", "which",
    "that", "right", "by", "on", "at", "from", "is", "are", "was", "were",
    "but", "so", "if", "as", "into", "about", "why", "how", "vs", "did",
})


def _clean_chat_title(raw: Optional[str], max_len: int = 54, *, named: bool = False) -> str:
    """Clean a first Ask prompt into a crisp, deterministic sidebar title: takes the primary
    question clause, strips leading conversational filler, parenthetical meta-asides, and
    rambling trailing clauses, preserves proper noun capitalization, and trims on word
    boundaries. When ``named=True`` (explicit user-given title), whitespace is normalized
    and trimmed without stripping words."""
    text = " ".join(str(raw or "").split())
    if not text:
        return "Untitled"
    if named:
        return text if len(text) <= max_len else text[:max_len].rstrip(" ,;:-")
    text = _strip_ported_context_prefix(text)
    text = _CHAT_FOCUS_PREFIX_RE.sub("", text).strip()
    parts = [p.strip() for p in _CHAT_SENTENCE_SPLIT_RE.split(text) if p.strip()]
    if len(parts) > 1 and len(parts[0]) >= 10 and len(parts[0].split()) >= 2:
        text = parts[0]
    stripped_any_filler = False
    for _ in range(6):
        stripped = _CHAT_FILLER_RE.sub("", text).strip(" ,;:-")
        if not stripped or stripped == text:
            break
        text = stripped
        stripped_any_filler = True
    if stripped_any_filler:
        after_prep = _CHAT_DANGLING_LEAD_RE.sub("", text).strip(" ,;:-")
        if after_prep and len(after_prep.split()) >= 2:
            text = after_prep
    without_clause = _CHAT_SECOND_CLAUSE_RE.sub("", text).strip(" ,;:-")
    if without_clause and len(without_clause.split()) >= 3:
        text = without_clause
    without_paren = _CHAT_PAREN_ASIDE_RE.sub("", text).strip(" ,;:-")
    if without_paren and len(without_paren.split()) >= 2:
        text = " ".join(without_paren.split())
    text = text.rstrip(" ?!.,;:-").strip()
    if not text:
        fallback = " ".join(str(raw or "").split()).rstrip(" ?!.,;:-").strip()
        text = fallback or "Untitled"
    text = text[0].upper() + text[1:]
    was_clipped = len(text) > max_len
    if not was_clipped:
        return text
    cut = text[:max_len]
    if " " in cut:
        word_cut = cut.rsplit(" ", 1)[0].rstrip(" ,;:-")
        if len(word_cut.split()) >= 2 or len(word_cut) >= max_len // 2:
            words = word_cut.split()
            while len(words) > 2 and (
                words[-1].lower().rstrip(",;:-") in _CHAT_TRAILING_FILLERS
                or (len(words[-1]) == 1 and words[-1].lower() not in ("a", "i"))
            ):
                words.pop()
            return " ".join(words).rstrip(" ,;:-")
    return cut.rstrip(" ,;:-")


clean_chat_title = _clean_chat_title

_AUTO_TITLE_SYSTEM = (
    "Write a concise 3 to 6 word title for this business question and answer. "
    "Preserve proper noun capitalization (company names, people, PO/order numbers). "
    "Reply with only the plain title text: no quotes, no markdown, no trailing period."
)


def _sanitize_auto_title(raw: Optional[str], max_len: int = 60) -> Optional[str]:
    """Validate and clean a model-generated sidebar chat title; None when unusable."""
    if not isinstance(raw, str):
        return None
    line = next((ln.strip() for ln in raw.splitlines() if ln.strip()), "")
    line = line.strip(" \t\"'`#*").rstrip(" .?!,;:-").strip()
    line = " ".join(line.split())
    if not line or len(line) < 3 or len(line) > 80 or len(line.split()) > 10:
        return None
    if len(line) > max_len:
        cut = line[:max_len]
        if " " in cut:
            line = cut.rsplit(" ", 1)[0].rstrip(" ,;:-")
        else:
            line = cut.rstrip(" ,;:-")
    return line or None


def default_auto_titler(*, binary: str = "claude", model: Optional[str] = None,
                        seconds: float = 8.0) -> Callable[[str, str], Optional[str]]:
    """Lightweight Haiku ``claude -p`` chat auto-titler (``--tools ""``, non-blocking when
    invoked from a daemon thread, fails silently to None)."""
    from operating import humanize as _hz
    call = _hz.rewriter(
        binary=binary,
        model=model or os.environ.get("PLX_AUTO_TITLE_MODEL") or _hz.MODEL,
        seconds=seconds,
        feature="ask_auto_title",
        system_prompt=_AUTO_TITLE_SYSTEM,
        caller="operator_api.work_log",
    )

    def title_for(question: str, answer_preview: str = "") -> Optional[str]:
        q_clean = " ".join(str(question or "").split())[:400]  # guard-ok: bounded prompt excerpt for Haiku title generation
        if not q_clean:
            return None
        a_clean = " ".join(str(answer_preview or "").split())[:400]  # guard-ok: bounded answer excerpt for Haiku title generation
        prompt = f"Question: {q_clean}" + (f"\nAnswer summary: {a_clean}" if a_clean else "")
        try:
            return _sanitize_auto_title(call(prompt))
        except Exception:  # guard-ok: background auto-titler fails silently to deterministic fallback
            return None

    return title_for


# A script that asks through a person's own login (an agent's replay or audit) declares itself
# with this request header; its asks are logged as always but kept off that person's chats list
# (``thread_hidden``). A client's own label, not a permission: it can only hide what that same
# reader asked, and a person's app never sends it. Service sessions (ops_canary, ops_measure)
# write no work-log event at all (``WorkLog.record``).
MACHINE_ASK_HEADER = "X-PLX-Machine-Ask"
MACHINE_ASK: ContextVar[bool] = ContextVar("plx_machine_ask", default=False)

class WorkLog:
    """One SQLite file (or memory) behind one lock."""

    def __init__(self, directory: Optional[Path], *,
                 guard: Callable[[], Any] = exclusion,
                 clock: Callable[[], datetime] = _now,
                 auto_titler: Optional[Callable[[str, str], Optional[str]]] = None) -> None:
        self.directory = Path(directory) if directory is not None else None
        self.guard, self.clock = guard, clock
        self.auto_titler = auto_titler
        self._last_title_thread: Optional[threading.Thread] = None
        self._lock = threading.RLock()
        # ``asks_reduced``: per reader and use, the reduced scan with its stamp and size
        self._asks_kept: "OrderedDict[tuple[Any, ...], tuple[tuple[Any, ...], list[Any], int]]" \
            = OrderedDict()
        self._asks_kept_bytes = 0
        if self.directory is None:
            self._conn = sqlite3.connect(":memory:", check_same_thread=False,
                                         isolation_level=None)
        else:
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            keep_private(self.directory, 0o700)
            path = self.directory / "work-log.sqlite"
            make_absent(path, 0o600)   # never opened when it exists (its SQLite locks)
            keep_private(path, 0o600)
            self._conn = sqlite3.connect(str(path), timeout=30, check_same_thread=False,
                                         isolation_level=None)
            self._conn.execute("PRAGMA journal_mode = WAL")
            for side in ("-wal", "-shm"):
                extra = path.with_name(path.name + side)
                if extra.exists():
                    keep_private(extra, 0o600)
        self._conn.row_factory = sqlite3.Row
        _schemas.apply(self._conn, _WORK_LOG)
        # where follow-through reads replies (``operating.autopilot.Queue`` inbound)
        self.inbound_path: Callable[[], Optional[Path]] = lambda: None

    @classmethod
    def for_backend(cls, backend: Any) -> "WorkLog":
        override = os.environ.get("PLX_WORK_LOG_DIR")
        state = getattr(backend, "state_dir", None)
        data = getattr(backend, "data_dir", None)
        directory = (Path(override) if override else Path(state) / "work-log" if state
                     else Path(data) / "work-log" if data else None)
        mode = (os.environ.get("PLX_AUTO_TITLE") or "").strip().lower()
        want_titler = (
            mode in ("1", "on", "true")
            or (mode not in ("0", "off", "false") and directory is not None
                and "unittest" not in sys.modules)
        )
        store = cls(directory, auto_titler=default_auto_titler() if want_titler else None)
        queue = getattr(backend, "_ap_queue_path", None)
        if callable(queue):
            store.inbound_path = queue
        return store

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- writes --

    def record(self, reader: Any, *, kind: str, verb: str, title: str, thread: str,
               source: str, source_id: Optional[str] = None,
               records: Iterable[Mapping[str, Any]] = (), people: Iterable[str] = (),
               detail: Any = None, awaiting: Optional[Mapping[str, Any]] = None,
               once: Optional[str] = None) -> Optional[int]:
        """Append one event; its seq, or None when nothing may be written (the exclusion
        unavailable, the actor or a person excluded) or ``once`` was written before.
        An unknown kind, verb or thread is refused (ValueError)."""
        if verb not in VERBS.get(kind, ()):
            raise ValueError("work_log_verb_unknown")
        if not valid_thread(thread):
            raise ValueError("work_log_thread_invalid")
        if getattr(getattr(reader, "session", None), "canary", False):
            return None   # the Ask canary's service session is nobody's work
        guard = self.guard()
        if _actor_excluded(guard, reader):
            return None
        people = sorted({str(p).strip().lower() for p in people if p and str(p).strip()})
        if any(_person_excluded(guard, p) for p in people):
            return None
        refs, ids = [], []
        for r in records:
            oid = str(r.get("object_id") or "").strip()
            if not oid or oid in ids or len(oid) > 700:
                continue
            ids.append(oid)
            refs.append({"object_id": oid, "type": str(r.get("type") or r.get("object_type")
                                                       or "")[:60] or None,
                         "label": fb.clean(r.get("label"), guard, 300)})
        service = getattr(getattr(reader, "session", None), "service", None)
        if isinstance(detail, dict) and isinstance(service, str):
            # a service session's event (the quality walk) is marked by its session, so what
            # counts people's own asks (the watch's speed line) leaves it out
            detail = {**detail, "service": service}
        # a service's ask is also listed by seq (``ask_service``), so the chats list never
        # reads every answer to find them (12-15: /api/ask/chats 2.5 s on a first load)
        service_ask = kind == "ask" and isinstance(detail, dict) and detail.get("service") is not None
        if isinstance(detail, (dict, list)):
            detail = _kept_detail(detail)
        else:
            detail = fb.clean(detail, guard, 4000)
        at = _iso(self.clock())
        shown_title = fb.clean(title, guard, 300) or verb
        if kind == "ask":
            shown_title, detail = _sealed_ask(
                reader.key, at, thread, str(source_id)[:400] if source_id else None,
                shown_title, detail)
        row = (at, reader.key, fb.clean(reader.display_name, guard, 120), kind,
               verb, shown_title, detail, thread, source,
               (str(source_id)[:400] if source_id else None),
               json.dumps(refs, ensure_ascii=False), json.dumps(people),
               json.dumps(dict(awaiting), sort_keys=True) if awaiting else None, once)
        with self._lock:
            # a savepoint: its own transaction, or one step of a ``batch``
            self._conn.execute("SAVEPOINT event")
            try:
                cur = self._conn.execute(
                    "INSERT INTO event (at, reader, reader_name, kind, verb, title, detail, "
                    "thread, source, source_id, records, people, awaiting, once) VALUES "
                    "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", row)
                seq = cur.lastrowid
                self._conn.executemany("INSERT OR IGNORE INTO event_record VALUES (?, ?)",
                                       [(seq, oid) for oid in ids])
                if service_ask:
                    self._conn.execute("INSERT OR IGNORE INTO ask_service (seq) VALUES (?)",
                                       (seq,))
                if kind == "ask" and verb == "asked":
                    # asked again in a deleted chat: it is back on the chats list (a run
                    # that ended unanswered, logged at its end, never brings back a chat
                    # deleted while it ran)
                    self._conn.execute("DELETE FROM thread_hidden WHERE reader = ? AND "
                                       "thread = ?", (reader.key, thread))
                    if MACHINE_ASK.get() or isinstance(service, str):
                        # a script's ask (declared by its client, ``MACHINE_ASK_HEADER``) or a
                        # service session (quality walk): kept in the log for measurement, never
                        # listed as a chat in the person's sidebar
                        self._conn.execute(
                            "INSERT OR REPLACE INTO thread_hidden (reader, thread, at) "
                            "VALUES (?, ?, ?)", (reader.key, thread, _iso(self.clock())))
            except BaseException as error:
                self._conn.execute("ROLLBACK TO event")
                self._conn.execute("RELEASE event")
                if isinstance(error, sqlite3.IntegrityError):
                    return None   # ``once`` already written
                raise
            self._conn.execute("RELEASE event")
        return seq

    @contextmanager
    def batch(self) -> Iterator[None]:
        """Several events in one transaction (one disk sync)."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    def organise(self, reader_key: str, thread: str, *, name: Any = None,
                 pinned: Optional[bool] = None, case_id: Any = None,
                 closed: Optional[bool] = None, running: bool = False) -> dict[str, Any]:
        """Name, pin, attach to a case or close one of the reader's own threads (KeyError:
        no event of theirs is in it). ``running``: the caller holds a run of this reader's
        under way in it (``ask_runs``), whose first event is not logged yet: the name or pin
        is kept for the thread now and holds once the answer lands (12-08: a chat renamed
        while its first answer ran was "not found")."""
        if not valid_thread(thread):
            raise ValueError("work_log_thread_invalid")
        if case_id not in (None, "") and not (isinstance(case_id, str)
                                             and _CASE.match(case_id)):
            raise ValueError("work_log_case_invalid")
        with self._lock:
            if not running and self._conn.execute(
                    "SELECT 1 FROM event WHERE reader = ? AND thread = ? LIMIT 1",
                    (reader_key, thread)).fetchone() is None:
                raise KeyError("work_log_thread_not_found")
            meta = self._meta(reader_key, thread)
            if name is not None:
                meta["name"] = fb.clean(name, self.guard(), 120)
            if pinned is not None:
                meta["pinned"] = bool(pinned)
            if case_id is not None:
                meta["case_id"] = case_id or None
            if closed is not None:
                meta["closed_at"] = _iso(self.clock()) if closed else None
            self._conn.execute(
                "INSERT INTO thread (reader, thread, name, pinned, case_id, closed_at, at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(reader, thread) DO UPDATE SET "
                "name = excluded.name, pinned = excluded.pinned, case_id = excluded.case_id, "
                "closed_at = excluded.closed_at, at = excluded.at",
                (reader_key, thread, meta["name"], int(meta["pinned"]), meta["case_id"],
                 meta["closed_at"], _iso(self.clock())))
        return meta

    def set_auto_title(self, reader_key: str, thread: str, title: str) -> bool:
        """Persist an automatically generated title for an unnamed Ask thread.

        NEVER overwrites an existing user-given title (``named=True`` / non-empty
        ``thread.name``), even if renamed concurrently while the model call was in flight."""
        if not valid_thread(thread) or not thread.startswith("ask:"):
            return False
        cleaned_raw = _sanitize_auto_title(title)
        if not cleaned_raw:
            return False
        guard = self.guard()
        if guard is None or getattr(guard, "unavailable", "absent"):
            return False
        cleaned = fb.clean(cleaned_raw, guard, 80)
        if not cleaned:
            return False
        with self._lock:
            if self._conn.execute(
                "SELECT 1 FROM event WHERE reader = ? AND thread = ? LIMIT 1",
                (reader_key, thread),
            ).fetchone() is None:
                return False
            meta = self._meta(reader_key, thread)
            if meta["name"]:
                return False
            self._conn.execute(
                "INSERT INTO thread (reader, thread, name, pinned, case_id, closed_at, at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(reader, thread) DO UPDATE SET "
                "name = CASE WHEN COALESCE(thread.name, '') = '' THEN excluded.name "
                "ELSE thread.name END, "
                "at = CASE WHEN COALESCE(thread.name, '') = '' THEN excluded.at ELSE thread.at END",
                (reader_key, thread, cleaned, int(meta["pinned"]), meta["case_id"],
                 meta["closed_at"], _iso(self.clock())))
            row = self._conn.execute(
                "SELECT name FROM thread WHERE reader = ? AND thread = ?",
                (reader_key, thread),
            ).fetchone()
            return bool(row is not None and row["name"] == cleaned)

    def schedule_auto_title(self, reader_key: str, thread: str, question: str,
                            answer_preview: str = "") -> Optional[threading.Thread]:
        """Launch a non-blocking daemon thread to auto-name an unnamed Ask thread after
        Turn 1 finishes. Returns the thread (or None when skipped)."""
        titler = self.auto_titler
        if titler is None or not valid_thread(thread) or not thread.startswith("ask:"):
            return None
        with self._lock:
            if self._meta(reader_key, thread)["name"]:
                return None
            asked_count = self._conn.execute(
                "SELECT count(*) FROM event WHERE reader = ? AND thread = ? "
                "AND kind = 'ask' AND verb = 'asked'",
                (reader_key, thread),
            ).fetchone()[0]
            if asked_count != 1:
                return None

        def _run() -> None:
            try:
                titled = titler(question, answer_preview)
                if titled:
                    self.set_auto_title(reader_key, thread, titled)
            except Exception:  # noqa: BLE001 - background auto-titler never raises
                log.debug("ask auto-title skipped for %s", thread, exc_info=True)

        t = threading.Thread(target=_run, name="plx-ask-title", daemon=True)
        self._last_title_thread = t
        t.start()
        return t

    def hide(self, reader_key: str, thread: str, *, running: bool = False) -> None:
        """Delete one of the reader's own Ask conversations from their chats list (its
        events stay in the log; KeyError: no event of theirs is in it). ``running``: a run
        of theirs is under way in it (``organise``): it stays deleted once its answer lands."""
        if not valid_thread(thread) or not thread.startswith("ask:"):
            raise ValueError("work_log_thread_invalid")
        with self._lock:
            if not running and self._conn.execute(
                    "SELECT 1 FROM event WHERE reader = ? AND thread = ? LIMIT 1",
                    (reader_key, thread)).fetchone() is None:
                raise KeyError("work_log_thread_not_found")
            self._conn.execute("INSERT OR REPLACE INTO thread_hidden (reader, thread, at) "
                               "VALUES (?, ?, ?)", (reader_key, thread, _iso(self.clock())))

    def chats(self, reader_key: str, q: Optional[str] = None, limit: int = 100
              ) -> Optional[list[dict[str, Any]]]:
        """The reader's own Ask conversations, pinned first, then the most recently asked:
        each its title (the name they gave it, else its first question), whether it is
        pinned, how many questions it holds and when the last was asked. ``q``: every word
        in its name or one of its questions. A deleted one (``hide``) is left out, and so
        is a question the people exclusion now hides; None while the exclusion cannot
        decide (fail closed)."""
        guard = self.guard()
        if guard is None or getattr(guard, "unavailable", "absent"):
            return None
        with self._lock:
            rows = self._conn.execute(
                "SELECT e.seq, e.reader, e.people, e.verb, e.thread, e.title, e.at, "
                "e.source_id FROM event e "
                "WHERE e.reader = ? AND e.kind = 'ask' AND e.thread LIKE 'ask:%' AND "
                "e.thread != 'ask:failed' AND "
                "e.thread NOT IN (SELECT thread FROM thread_hidden WHERE reader = ?) AND "
                "e.seq NOT IN (SELECT seq FROM ask_service) "
                "ORDER BY e.seq", (reader_key, reader_key)).fetchall()
            meta = {r["thread"]: r for r in self._conn.execute(
                "SELECT thread, name, pinned FROM thread WHERE reader = ? AND thread LIKE "
                "'ask:%'", (reader_key,))}
        found: dict[str, dict[str, Any]] = {}
        for r in _unseal(r for r in rows if not _row_excluded(guard, r)):
            if r["verb"] == "failed":
                continue    # a failed ask alone is no chat in the list (it still opens)
            # a question the person stopped is one they asked in the chat: listed, as it
            # was while it ran
            chat = found.setdefault(r["thread"], {"thread": r["thread"], "first": r["title"],
                                                  "questions": [], "last_at": r["at"]})
            chat["questions"].append(str(r["title"] or ""))
            chat["last_at"], chat["seq"] = max(chat["last_at"], r["at"]), r["seq"]
        words = [w.lower() for w in (q or "").split()[:8]]
        out = []
        for chat in found.values():
            kept = meta.get(chat["thread"])
            name = kept["name"] if kept is not None else None
            said = " ".join([name or "", *chat["questions"]]).lower()
            if any(w not in said for w in words):
                continue
            out.append({"seq": chat["seq"], "conversation_id": chat["thread"][len("ask:"):],
                        "title": name or _clean_chat_title(chat["first"]), "named": bool(name),
                        "question": chat["questions"][-1] or None,
                        "pinned": bool(kept is not None and kept["pinned"]),
                        "questions": len(chat["questions"]), "last_at": chat["last_at"]})
        out.sort(key=lambda c: (c["pinned"], c["last_at"], c.pop("seq")), reverse=True)
        return out[:limit]

    # -- thread shares (ACL-safe Ask sharing) --

    def _owner_key_excluded(self, guard: Any, owner_key: str) -> bool:
        """Whether a share's owner (their reader key's object ids and addresses) is excluded:
        an object id in the key decides, an address counts where the guard decides it or
        when the key holds no object id (``feedback.person_excluded``; an address alone
        before shut out an owner whose key named both under a guard of object ids)."""
        if guard is None or getattr(guard, "unavailable", "absent"):
            return True
        if any(fb._excluded_id(guard, o.lower()) for o in fb._UUID.findall(owner_key or "")):
            return True
        parts = [p.strip().lower() for p in str(owner_key or "").split(",") if p.strip()]
        return fb.person_excluded(guard, [*parts, *fb._UUID.findall(owner_key or "")])

    def _share_row_excluded(self, guard: Any, row: Mapping[str, Any],
                            recipient_ids: Iterable[Any] = ()) -> bool:
        """True if either the owner or recipient on a share row is excluded (fail closed).
        ``recipient_ids``: the recipient's own identities when known (their object id, as
        the reader reading it or from the directory): the object id then decides and the
        address counts only where the guard decides it (``feedback.person_excluded``); a
        guard of object ids alone would otherwise withhold every colleague's address."""
        if self._owner_key_excluded(guard, str(row["owner_key"] or "")):
            return True
        rec_email = str(row["recipient_email"] or "").strip().lower()
        ids = [str(v) for v in recipient_ids if v]
        if ids:
            if fb.person_excluded(guard, [*ids, *([rec_email] if rec_email else [])]):
                return True
        elif rec_email and _person_excluded(guard, rec_email):
            return True
        rec_key = str(row["recipient_key"] or "").strip().lower()
        if any(fb._excluded_id(guard, o.lower()) for o in fb._UUID.findall(rec_key)):
            return True
        return False

    def owns_ask_thread(self, owner_key: str, thread: str) -> bool:
        """True iff ``owner_key`` has at least one non-failed, non-excluded Ask turn in ``thread``."""
        if not valid_thread(thread) or not thread.startswith("ask:"):
            return False
        guard = self.guard()
        if guard is None or getattr(guard, "unavailable", "absent"):
            return False
        with self._lock:
            rows = self._conn.execute(
                "SELECT seq, reader, people FROM event "
                "WHERE reader = ? AND thread = ? AND kind = 'ask' AND verb = 'asked' "
                "ORDER BY seq DESC LIMIT 50",
                (owner_key, thread),
            ).fetchall()
        return any(not _row_excluded(guard, r) for r in rows)

    def share_thread(self, owner_reader: Any, thread: str, *, recipient_key: str,
                     recipient_email: str = "", recipient_name: str = "",
                     owner_name: Optional[str] = None,
                     note: Optional[str] = None,
                     recipient_oid: str = "") -> dict[str, Any]:
        """Share one of ``owner_reader``'s own Ask threads with a cleared colleague
        (``recipient_oid``: their object id, which decides them; else their address does).
        Raises KeyError if ``owner_reader`` does not own a valid non-excluded Ask turn in
        the thread; PermissionError if the people exclusion is unavailable or blocks either person."""
        if not valid_thread(thread) or not thread.startswith("ask:"):
            raise ValueError("work_log_thread_invalid")
        guard = self.guard()
        if guard is None or getattr(guard, "unavailable", "absent") \
                or _actor_excluded(guard, owner_reader):
            raise PermissionError("people_exclusion_unavailable")
        rec_key = str(recipient_key or "").strip().lower()
        rec_email = str(recipient_email or "").strip().lower()
        if not rec_key:
            raise ValueError("recipient_required")
        rec_oid = str(recipient_oid or "").strip().lower()
        if rec_oid and fb.person_excluded(guard, [rec_oid, *([rec_email] if rec_email else [])]):
            raise PermissionError("recipient_excluded")
        if not rec_oid and rec_email and _person_excluded(guard, rec_email):
            raise PermissionError("recipient_excluded")
        clean_note = fb.clean(note, guard, 300) if note and str(note).strip() else None
        resolved_owner = owner_name or owner_reader.display_name
        clean_owner = fb.clean(resolved_owner, guard, 120) or "Colleague"
        rec_name = fb.clean(recipient_name, guard, 120) or rec_email or "Colleague"
        now_iso = _iso(self.clock())
        with self._lock:
            self._conn.execute("SAVEPOINT share_thread")
            try:
                ev_rows = self._conn.execute(
                    "SELECT seq, reader, people FROM event "
                    "WHERE reader = ? AND thread = ? AND kind = 'ask' AND verb = 'asked' "
                    "ORDER BY seq DESC LIMIT 50",
                    (owner_reader.key, thread),
                ).fetchall()
                if not any(not _row_excluded(guard, r) for r in ev_rows):
                    raise KeyError("work_log_thread_not_found")
                existing = self._conn.execute(
                    "SELECT id FROM thread_shares WHERE owner_key = ? AND thread = ? "
                    "AND recipient_key = ? AND revoked_at IS NULL LIMIT 1",
                    (owner_reader.key, thread, rec_key),
                ).fetchone()
                if existing is not None:
                    share_id = str(existing["id"])
                    self._conn.execute(
                        "UPDATE thread_shares SET owner_name = ?, recipient_email = ?, "
                        "recipient_name = ?, note = ?, shared_at = ? WHERE id = ?",
                        (clean_owner, rec_email, rec_name, clean_note, now_iso, share_id),
                    )
                else:
                    share_id = "sh_" + secrets.token_hex(12)
                    self._conn.execute(
                        "INSERT INTO thread_shares (id, thread, owner_key, owner_name, "
                        "recipient_key, recipient_email, recipient_name, note, shared_at, revoked_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                        (share_id, thread, owner_reader.key, clean_owner, rec_key, rec_email,
                         rec_name, clean_note, now_iso),
                    )
            except BaseException:
                self._conn.execute("ROLLBACK TO share_thread")
                self._conn.execute("RELEASE share_thread")
                raise
            self._conn.execute("RELEASE share_thread")
        return {
            "id": share_id,
            "thread": thread,
            "conversation_id": thread[len("ask:"):],
            "owner_key": owner_reader.key,
            "owner_name": clean_owner,
            "recipient_key": rec_key,
            "recipient_email": rec_email,
            "recipient_name": rec_name,
            "note": clean_note,
            "shared_at": now_iso,
        }

    def revoke_share(self, owner_key: str, thread: str, recipient_key: str) -> bool:
        """Revoke an active share created by ``owner_key`` for ``thread`` and ``recipient_key``."""
        if not valid_thread(thread) or not thread.startswith("ask:"):
            raise ValueError("work_log_thread_invalid")
        rec_key = str(recipient_key or "").strip().lower()
        now_iso = _iso(self.clock())
        with self._lock:
            cur = self._conn.execute(
                "UPDATE thread_shares SET revoked_at = ? WHERE owner_key = ? AND thread = ? "
                "AND recipient_key = ? AND revoked_at IS NULL",
                (now_iso, owner_key, thread, rec_key),
            )
            return cur.rowcount > 0

    def thread_shares_by_owner(self, owner_key: str, thread: str, *,
                               recipient_oid_of: Optional[Callable[[str], Optional[str]]] = None
                               ) -> list[dict[str, Any]]:
        """Active shares created by ``owner_key`` on ``thread`` (re-checked against exclusion;
        ``recipient_oid_of``: a recipient key's object id, from the directory, which decides)."""
        guard = self.guard()
        if guard is None or getattr(guard, "unavailable", "absent"):
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, thread, owner_key, owner_name, recipient_key, recipient_email, "
                "recipient_name, note, shared_at FROM thread_shares "
                "WHERE owner_key = ? AND thread = ? AND revoked_at IS NULL "
                "ORDER BY shared_at DESC",
                (owner_key, thread),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            oid = None
            if recipient_oid_of is not None:
                try:
                    oid = recipient_oid_of(str(r["recipient_key"] or ""))
                except Exception as error:  # noqa: BLE001 - unknown: the address decides, as before
                    log.warning("share recipient object id not read: %s", type(error).__name__)
                    oid = None
            if self._share_row_excluded(guard, r, [oid] if oid else ()):
                continue
            rec_email = str(r["recipient_email"] or "").strip().lower()
            out.append({
                "id": r["id"],
                "thread": r["thread"],
                "conversation_id": r["thread"][len("ask:"):],
                "recipient_key": r["recipient_key"],
                "recipient_email": rec_email,
                "recipient_name": r["recipient_name"] or rec_email or "Colleague",
                "note": r["note"],
                "shared_at": r["shared_at"],
            })
        return out

    def active_share_for(self, thread: str, recipient_keys: Iterable[str], *,
                         recipient_emails: Iterable[str] = (),
                         recipient_reader: Any = None) -> Optional[dict[str, Any]]:
        """The active (non-revoked) share granting a recipient read access to ``thread``,
        or None if absent, revoked, or blocked by the people exclusion (fail closed)."""
        guard = self.guard()
        if guard is None or getattr(guard, "unavailable", "absent"):
            return None
        if recipient_reader is not None and _actor_excluded(guard, recipient_reader):
            return None
        keys = sorted({str(k).strip().lower() for k in recipient_keys if k and str(k).strip()})
        emails = sorted({str(e).strip().lower() for e in recipient_emails if e and "@" in str(e)})
        if not keys and not emails:
            return None
        clauses: list[str] = []
        args: list[Any] = [thread]
        if keys:
            clauses.append("lower(recipient_key) IN (SELECT value FROM json_each(?))")
            args.append(json.dumps(keys))
        if emails:
            clauses.append("lower(recipient_email) IN (SELECT value FROM json_each(?))")
            args.append(json.dumps(emails))
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, thread, owner_key, owner_name, recipient_key, recipient_email, "
                "recipient_name, note, shared_at FROM thread_shares "
                f"WHERE thread = ? AND revoked_at IS NULL AND ({' OR '.join(clauses)}) "
                "ORDER BY shared_at DESC",
                args,
            ).fetchall()
        reader_ids = _actor_ids(recipient_reader) if recipient_reader is not None else []
        for r in rows:
            if self._share_row_excluded(guard, r, reader_ids):
                continue
            return {
                "id": r["id"],
                "thread": r["thread"],
                "owner_key": r["owner_key"],
                "owner_name": r["owner_name"],
                "recipient_key": r["recipient_key"],
                "recipient_email": r["recipient_email"],
                "recipient_name": r["recipient_name"],
                "note": r["note"],
                "shared_at": r["shared_at"],
            }
        return None

    def shared_with(self, recipient_keys: Iterable[str], *,
                    recipient_emails: Iterable[str] = (),
                    recipient_reader: Any = None,
                    limit: int = 100) -> Optional[list[dict[str, Any]]]:
        """Ask threads shared WITH this recipient (active, non-revoked, non-excluded owners
        and recipients), newest shared_at first. None while the people exclusion cannot
        decide (fail closed)."""
        guard = self.guard()
        if guard is None or getattr(guard, "unavailable", "absent"):
            return None
        if recipient_reader is not None and _actor_excluded(guard, recipient_reader):
            return []
        keys = sorted({str(k).strip().lower() for k in recipient_keys if k and str(k).strip()})
        emails = sorted({str(e).strip().lower() for e in recipient_emails if e and "@" in str(e)})
        if not keys and not emails:
            return []
        clauses: list[str] = []
        args: list[Any] = []
        if keys:
            clauses.append("lower(recipient_key) IN (SELECT value FROM json_each(?))")
            args.append(json.dumps(keys))
        if emails:
            clauses.append("lower(recipient_email) IN (SELECT value FROM json_each(?))")
            args.append(json.dumps(emails))
        reader_ids = _actor_ids(recipient_reader) if recipient_reader is not None else []
        with self._lock:
            share_rows = self._conn.execute(
                "SELECT id, thread, owner_key, owner_name, recipient_key, recipient_email, "
                "note, shared_at FROM thread_shares "
                f"WHERE revoked_at IS NULL AND ({' OR '.join(clauses)}) "
                "ORDER BY shared_at DESC",
                args,
            ).fetchall()
            out: list[dict[str, Any]] = []
            seen_threads: set[str] = set()
            for sh in share_rows:
                thread = str(sh["thread"])
                if not thread.startswith("ask:") or thread in seen_threads:
                    continue
                if self._share_row_excluded(guard, sh, reader_ids):
                    continue
                owner_key = str(sh["owner_key"])
                ev_rows = self._conn.execute(
                    "SELECT seq, reader, people, verb, title, at FROM event "
                    "WHERE reader = ? AND thread = ? AND kind = 'ask' AND verb = 'asked' "
                    "ORDER BY seq",
                    (owner_key, thread),
                ).fetchall()
                kept_ev = [e for e in ev_rows if not _row_excluded(guard, e)]
                if not kept_ev:
                    continue
                meta = self._meta(owner_key, thread)
                name = meta["name"]
                seen_threads.add(thread)
                out.append({
                    "id": sh["id"],
                    "conversation_id": thread[len("ask:"):],
                    "thread": thread,
                    "title": name or _clean_chat_title(kept_ev[0]["title"]),
                    "named": bool(name),
                    "questions": len(kept_ev),
                    "last_at": max(str(e["at"]) for e in kept_ev),
                    "owner_name": sh["owner_name"] or "Colleague",
                    "note": sh["note"],
                    "shared_at": sh["shared_at"],
                })
                if len(out) >= limit:
                    break
        return out

    # -- reads --

    def thread_state(self, reader_key: str, thread: str) -> dict[str, Any]:
        """The name and pin the reader gave one of their threads and whether they deleted it
        (a chat still running is listed from its run: ``organise(running=True)``)."""
        with self._lock:
            meta = self._meta(reader_key, thread)
            hidden = self._conn.execute("SELECT 1 FROM thread_hidden WHERE reader = ? AND "
                                        "thread = ?", (reader_key, thread)).fetchone()
        return {"name": meta["name"], "pinned": meta["pinned"], "hidden": hidden is not None}

    def _meta(self, reader_key: str, thread: str) -> dict[str, Any]:
        row = _rows.WORK_LOG_THREAD.first(self._conn, {"reader": reader_key, "thread": thread})
        return {"name": row["name"] if row else None, "pinned": bool(row and row["pinned"]),
                "case_id": row["case_id"] if row else None,
                "closed_at": row["closed_at"] if row else None}

    def events(self, *, reader: Optional[str], q: Optional[str] = None,
               kind: Optional[str] = None, record: Optional[str] = None,
               thread: Optional[str] = None, since: Optional[str] = None,
               until: Optional[str] = None, case_id: Optional[str] = None,
               pinned: bool = False, open_loops: bool = False, limit: int = 50,
               offset: int = 0, sends: bool = False
               ) -> tuple[list[dict[str, Any]], Optional[int]]:
        """Events newest first (``reader``: only theirs; None: everyone's, the owner's
        view) and how many match; ([], None) while the exclusion cannot decide."""
        guard = self.guard()
        if guard is None or getattr(guard, "unavailable", "absent"):
            return [], None
        if kind is not None and kind not in VERBS:
            raise ValueError("work_log_kind_unknown")
        where, args = ["1"], []
        if reader is not None:
            where.append("e.reader = ?")
            args.append(reader)
        if kind:
            where.append("e.kind = ?")
            args.append(kind)
        if sends:   # API-006: a message that went out, whichever path sent it
            where.append(SEND_SQL)
        if record:
            where.append("e.seq IN (SELECT seq FROM event_record WHERE object_id = ?)")
            args.append(record)
            # a chat its reader deleted leaves the record's list too (it stays in the full log)
            where.append("NOT (e.kind = 'ask' AND EXISTS (SELECT 1 FROM thread_hidden h "
                         "WHERE h.reader = e.reader AND h.thread = e.thread))")
        if thread:
            where.append("e.thread = ?")
            args.append(thread)
        if since:
            where.append("e.at >= ?")
            args.append(since)
        if until:
            where.append("e.at < ?")
            args.append(until)
        if case_id:
            where.append("t.case_id = ?")
            args.append(case_id)
        if pinned:
            where.append("t.pinned = 1")
        if open_loops:
            where.append("e.awaiting IS NOT NULL AND t.closed_at IS NULL")
        words = [w.lower() for w in (q or "").split()[:8]]
        sealing = _sealing() and bool(words)
        for word in ([] if sealing else (q or "").split()[:8]):
            like = "%" + word.lower().replace("\\", "\\\\").replace("%", "\\%") \
                .replace("_", "\\_") + "%"
            where.append("(lower(e.title) LIKE ? ESCAPE '\\' OR lower(e.records) LIKE ? "
                         "ESCAPE '\\' OR lower(coalesce(t.name, '')) LIKE ? ESCAPE '\\' "
                         "OR (e.kind = 'ask' AND lower(coalesce(e.detail, '')) LIKE ? "
                         "ESCAPE '\\'))")
            args += [like] * 4
        sql = (" FROM event e LEFT JOIN thread t ON t.reader = e.reader AND "
               "t.thread = e.thread WHERE " + " AND ".join(where))
        if sealing:
            # sealed Ask text cannot be matched in SQL: every candidate is opened (one door
            # call per column) and the words matched on what the reader may see
            with self._lock:
                rows = self._conn.execute(
                    "SELECT e.*, t.name AS t_name, t.pinned AS t_pinned, t.case_id AS t_case, "
                    "t.closed_at AS t_closed" + sql + " ORDER BY e.seq DESC", args).fetchall()
            kept = [r for r in rows if not _row_excluded(guard, r)]
            opened = _unseal(kept)
            hits = [(r, o) for r, o in zip(kept, opened)
                    if all(_word_match(o, [w], o.get("records"), o.get("t_name"))
                           for w in words)]
            return ([self._event(r, o) for r, o in hits[offset:offset + limit]], len(hits))
        with self._lock:
            # the guard re-checks every match now (an exclusion added later hides a row):
            # the light columns of all of them, then the page's rows in full
            # in bounded batches (API-008): only the page's seqs and a count are held
            cursor = self._conn.execute("SELECT e.seq, e.reader, e.people" + sql
                                        + " ORDER BY e.seq DESC", args)
            page, matched = [], 0
            while True:
                batch = cursor.fetchmany(EVENT_BATCH)
                if not batch:
                    break
                for r in batch:
                    if _row_excluded(guard, r):
                        continue
                    if offset <= matched < offset + limit:
                        page.append(r["seq"])
                    matched += 1
            cursor.close()
            rows = self._conn.execute(
                "SELECT e.*, t.name AS t_name, t.pinned AS t_pinned, t.case_id AS t_case, "
                "t.closed_at AS t_closed FROM event e LEFT JOIN thread t ON t.reader = "
                "e.reader AND t.thread = e.thread WHERE e.seq IN (SELECT value FROM "
                "json_each(?)) ORDER BY e.seq DESC", (json.dumps(page),)).fetchall()
        return [self._event(r, o) for r, o in zip(rows, _unseal(rows))], matched

    def observed(self) -> Optional[dict[str, Any]]:
        """How the Ask has been doing, from what each answer kept beside it (``_review``: the
        stream's time and the steps it took) and the questions that ended in an error: per day
        the answers, the failures, the median and slowest time and the median steps, and every
        failure with when, the question and the error. None while the people exclusion cannot
        decide (fail closed). Nothing is sampled or cut: every ask is counted."""
        guard = self.guard()
        if guard is None or getattr(guard, "unavailable", "absent"):
            return None
        days: dict[str, dict[str, Any]] = {}
        failures: list[dict[str, Any]] = []
        with self._lock:
            cursor = self._conn.execute(
                "SELECT e.seq, e.at, e.reader, e.people, e.verb, e.title, e.source_id, e.thread, "
                "json_extract(e.detail, '$._review.stream_ms') AS ms, "
                "json_extract(e.detail, '$._review.error') AS err, "
                "json_extract(e.detail, '$._review.cost.cost_usd_estimate') AS cost, "
                "json_array_length(json_extract(e.detail, '$._review.steps')) AS steps, "
                "json_extract(e.detail, '$.assistant_unavailable') AS unavailable "
                "FROM event e WHERE e.kind = 'ask' AND e.source = 'ask' ORDER BY e.seq")
            for r in cursor:
                if _row_excluded(guard, r):
                    continue
                day = days.setdefault(str(r["at"])[:10], {"day": str(r["at"])[:10], "answered": 0,
                                                          "failed": 0, "unavailable": 0, "ms": [],
                                                          "steps": [], "costs": []})
                if r["verb"] == "stopped":
                    continue      # ended before an answer, not by a fault: neither count
                if r["verb"] == "failed":
                    day["failed"] += 1
                    failures.append({"at": r["at"], "question": r["title"] or "",
                                     "error": r["err"] or "unknown",
                                     "_row": {k: r[k] for k in ("reader", "at", "thread",
                                                                "source_id", "title")}})
                    continue
                day["answered"] += 1
                if r["unavailable"]:
                    day["unavailable"] += 1
                if r["ms"] is not None:
                    day["ms"].append(int(r["ms"]))
                if r["steps"] is not None:
                    day["steps"].append(int(r["steps"]))
                if r["cost"] is not None:
                    day["costs"].append(Decimal(str(r["cost"])))
        out = []
        for day in sorted(days.values(), key=lambda d: d["day"], reverse=True):
            ms, steps = sorted(day.pop("ms")), sorted(day.pop("steps"))
            costs = day.pop("costs")
            out.append({**day,
                        # the model run's own reported cost, summed over the answers that
                        # carry one; the rest (answered before cost was kept) are not zeros
                        "cost_usd": f"{sum(costs, Decimal(0)):.4f}" if costs else None,
                        "cost_answers": len(costs),
                        "median_ms": ms[len(ms) // 2] if ms else None,
                        "slowest_ms": ms[-1] if ms else None,
                        "median_steps": steps[len(steps) // 2] if steps else None})
        for failure, opened in zip(failures, _unseal(f.pop("_row") for f in failures)):
            failure["question"] = opened.get("title") or ""   # a sealed question, opened
        return {"days": out, "failures": list(reversed(failures))}

    def ask_detail(self, reader_key: str, answer_id: str) -> Optional[dict[str, Any]]:
        """The reader's own Ask answer (its ``detail``) by answer id; None when it is not
        theirs, was not kept, or the people exclusion cannot decide (fail closed)."""
        guard = self.guard()
        if guard is None or getattr(guard, "unavailable", "absent"):
            return None
        with self._lock:
            row = _rows.WORK_LOG_EVENT.first(
                self._conn, {"reader": reader_key, "kind": "ask", "source": "ask",
                             "source_id": str(answer_id)}, order_by=("seq",), descending=True)
        if row is None or _row_excluded(guard, row):
            return None
        row = _unseal([row])[0]
        try:
            detail = json.loads(row["detail"] or "null")
        except ValueError:
            return None
        return detail if isinstance(detail, dict) else None

    def asks_matching(self, reader: Optional[str], words: Sequence[str]
                      ) -> Optional[list[dict[str, Any]]]:
        """Every kept Ask answer (``kind`` ask, ``verb`` asked) whose question or kept answer
        holds any of ``words`` (case-insensitive; none: every one), newest first, as rows
        (``seq``, ``at``, ``reader``, ``reader_name``, ``title``, ``detail`` JSON text):
        ``reader``'s own, or everyone's (None: the owner's read). A chat its reader deleted is
        left out; every row passes the people exclusion now. None while the exclusion cannot
        decide (fail closed: nothing shown). Nothing is cut: every match is returned
        (``plx.history`` pages them)."""
        guard = self.guard()
        if guard is None or getattr(guard, "unavailable", "absent"):
            return None
        return [{k: r[k] for k in ("seq", "at", "reader", "reader_name", "title", "detail")}
                for r in self.asks_matching_unchecked(
                    reader, words, keep=lambda row: not _row_excluded(guard, row))]

    def asks_reduced(self, reader: str, name: str, words: Sequence[str],
                     reduce: Callable[[dict[str, Any]], Any]) -> Optional[list[Any]]:
        """``reduce(row)`` of every ``asks_matching(reader, words)`` row, kept per reader and
        ``name`` (one entry per reader for each use, never per search words) while nothing the
        scan reads has changed (events are only appended; a hidden chat changes its stamp), so
        the scan of a heavy asker's whole records (76 MB, 145 ms live 12-15) runs once. Only
        what ``reduce`` keeps is held (never the records), all entries together within
        ``ASKS_KEPT_BYTES``, least recently used first out. The people exclusion is decided
        on every call, never kept. None while it cannot decide (fail closed)."""
        guard = self.guard()
        if guard is None or getattr(guard, "unavailable", "absent"):
            return None
        key = (reader, name)              # one per person and use, never per words
        with self._lock:
            stamp = self._asks_stamp(reader)
            hit = self._asks_kept.get(key)
            if hit is not None and hit[0] == stamp:
                self._asks_kept.move_to_end(key)
                kept = hit[1]
            else:
                kept = None
        if kept is None:
            rows = self.asks_matching_unchecked(reader, words)
            kept = [(r["reader"], r["people"], reduce(r)) for r in rows]
            size = sum(len(json.dumps(k[2], default=str)) + len(k[0] or "") + len(k[1] or "")
                       for k in kept)
            with self._lock:
                old = self._asks_kept.pop(key, None)
                if old is not None:
                    self._asks_kept_bytes -= old[2]
                if size <= ASKS_KEPT_BYTES:
                    self._asks_kept[key] = (stamp, kept, size)
                    self._asks_kept_bytes += size
                    while self._asks_kept_bytes > ASKS_KEPT_BYTES and self._asks_kept:
                        _k, (_s, _v, n) = self._asks_kept.popitem(last=False)
                        self._asks_kept_bytes -= n
        return [v for rdr, people, v in kept
                if v is not None and not _row_excluded(guard, {"reader": rdr, "people": people})]

    def asks_matching_unchecked(self, reader: Optional[str], words: Sequence[str], *,
                                keep: Optional[Callable[[Any], bool]] = None
                                ) -> list[dict[str, Any]]:
        """``asks_matching``'s rows opened, with ``people``; ``keep`` (the people exclusion)
        decided before any is opened. Without it the caller decides the exclusion on every
        use (``asks_reduced``)."""
        where = ["e.kind = 'ask'", "e.verb = 'asked'",
                 "NOT EXISTS (SELECT 1 FROM thread_hidden h WHERE h.reader = e.reader "
                 "AND h.thread = e.thread)"]
        args: list[Any] = []
        if reader is not None:
            where.append("e.reader = ?")
            args.append(reader)
        said = [w.lower() for w in words if w and w.strip()]
        sealing = _sealing()
        if said and not sealing:
            ors = []
            for word in said:
                like = "%" + word.replace("\\", "\\\\").replace("%", "\\%") \
                    .replace("_", "\\_") + "%"
                ors.append("lower(e.title) LIKE ? ESCAPE '\\' OR "
                           "lower(coalesce(e.detail, '')) LIKE ? ESCAPE '\\'")
                args += [like, like]
            where.append("(" + " OR ".join(ors) + ")")
        with self._lock:
            rows = self._conn.execute(
                "SELECT e.seq, e.at, e.reader, e.reader_name, e.title, e.detail, e.people, "
                "e.thread, e.source_id FROM event e WHERE " + " AND ".join(where)
                + " ORDER BY e.seq DESC", args).fetchall()
        opened = _unseal(r for r in rows if keep is None or keep(r))
        if said and sealing:
            opened = [r for r in opened if _word_match(r, said)]
        return opened

    def _asks_stamp(self, reader: Optional[str]) -> tuple[Any, ...]:
        """What ``asks_matching``'s scan depends on, read cheaply (under ``_lock``): the
        newest event (one reader's, or anyone's) and the hidden-chat rows."""
        if reader is None:
            ev = self._conn.execute("SELECT max(seq) FROM event").fetchone()
            hid = self._conn.execute("SELECT count(*), max(at) FROM thread_hidden").fetchone()
        else:
            ev = self._conn.execute("SELECT max(seq) FROM event WHERE reader = ?",
                                    (reader,)).fetchone()
            hid = self._conn.execute("SELECT count(*), max(at) FROM thread_hidden "
                                     "WHERE reader = ?", (reader,)).fetchone()
        return (ev[0], hid[0], hid[1])

    def written(self, keys: Sequence[str]) -> set[str]:
        """Which of these ``once`` keys are already in the log."""
        with self._lock:
            return {r[0] for r in self._conn.execute(
                "SELECT once FROM event WHERE once IN (SELECT value FROM json_each(?))",
                (json.dumps(list(keys)),))}

    def _event(self, row: sqlite3.Row, opened: Optional[Mapping[str, Any]] = None
               ) -> dict[str, Any]:
        """One event as served; ``opened``: the same row through ``_unseal`` (its sealed
        title and detail opened), else the row as stored."""
        out = {k: row[k] for k in ("seq", "at", "reader", "reader_name", "kind", "verb",
                                   "title", "thread", "source", "source_id")}
        if opened is not None:
            out["title"] = opened.get("title")
            if opened.get("not_opened"):
                out["not_opened"] = opened["not_opened"]
        out["records"] = json.loads(row["records"] or "[]")
        out["people"] = json.loads(row["people"] or "[]")
        out["thread_name"], out["pinned"] = row["t_name"], bool(row["t_pinned"])
        out["case_id"] = row["t_case"]
        out["detail"] = opened.get("detail") if opened is not None else row["detail"]
        if out["kind"] == "action" and out["verb"] != "prepared" and \
                _outcome(row) == "dry_run":
            # Logged before dry runs had their own verb: it was never sent, never say so.
            out["verb"] = "prepared"
        out["loop"] = self.loop(row, closed_at=row["t_closed"]) if row["awaiting"] else None
        return out

    # -- follow-through --

    def loop(self, row: Mapping[str, Any], *, closed_at: Optional[str]) -> dict[str, Any]:
        waiting = json.loads(row["awaiting"])
        sent = _instant(row["at"])
        due = _instant(waiting.get("due"))
        out = {"state": "waiting", "due": waiting.get("due"), "answered_at": None,
               "nudge": None}
        if closed_at:
            return {**out, "state": "closed"}
        answered, how = self._reply_at(waiting, row["at"])
        if answered and how in ("thread", "recipient"):
            return {**out, "state": "answered", "answered_at": answered}
        if answered:   # API-007: mail from a recipient, not in the thread: maybe a reply
            out["possible_reply_at"] = answered
        if due is not None and self.clock() >= due:
            waited = max(1, int((self.clock() - sent).total_seconds() // 86400)) if sent else 1
            who = ", ".join(waiting.get("to") or ()) or "them"
            out.update(state="overdue", nudge=(
                f"No reply from {who} in {waited} day{'s' if waited != 1 else ''}."))
            subject = waiting.get("subject")
            out["follow_up"] = ("Draft a short, polite follow-up to " + who
                                + (f" about \"{subject}\"" if subject else "")
                                + f", sent {row['at'][:10]}, asking for an answer.")
        return out

    def _reply_at(self, waiting: Mapping[str, Any], sent_at: str
                  ) -> tuple[Optional[str], Optional[str]]:
        """(the first reply after ``sent_at`` the autopilot's inbound tracking holds, how
        it was matched): ``thread`` when it is in the sent message's conversation (the
        inbound tracking keys mail by its conversation id); when the conversation is
        known, mail from a recipient outside it is only ``counterpart`` (a possible reply,
        API-007). With no conversation known (a new message, or a reply whose message
        could not be resolved to its conversation; a stored message handle is no
        conversation key) mail from a recipient answers it (``recipient``): nothing
        better tells a reply apart, and a real reply must never read as unanswered.
        (None, None) when it holds none or cannot be read."""
        path = self.inbound_path()
        mailbox = str(waiting.get("mailbox") or "").lower()
        if not path or not mailbox or not Path(path).exists():
            return None, None
        from operating.autopilot_records import _digest
        threads = [_digest("thread", t) for t in waiting.get("threads") or ()
                   if t and not _is_handle(t)]
        parties = [_digest("party", a.lower()) for a in waiting.get("to") or () if a]
        if not threads and not parties:
            return None, None
        try:
            conn = sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True, timeout=5)
            try:
                for how, column, values in (
                        ("thread", "thread", threads),
                        ("counterpart" if threads else "recipient", "counterpart", parties)):
                    if not values:
                        continue
                    found = conn.execute(
                        f"SELECT MIN(at) FROM inbound WHERE lower(owner) = ? AND at > ? AND "
                        f"{column} IN (SELECT value FROM json_each(?))",
                        (mailbox, sent_at, json.dumps(values))).fetchone()
                    if found and found[0]:
                        return found[0], how
            finally:
                conn.close()
        except sqlite3.Error:
            return None, None
        return None, None


def _is_handle(value: Any) -> bool:
    """A source handle (``graph-mail://...``), never a conversation id."""
    return "://" in str(value)


def conversation_in(read: Any) -> Optional[str]:
    """The conversation id a mail source read carries (the read itself, or its row,
    record, fields or values), None when it names none."""
    if not isinstance(read, Mapping):
        return None
    for place in (read, *(read.get(k) for k in ("row", "record", "fields", "values"))):
        if isinstance(place, Mapping):
            for key in ("conversation_id", "row.conversation_id", "conversationId"):
                value = place.get(key)
                if isinstance(value, str) and value.strip() and not _is_handle(value):
                    return value.strip()
    return None


def awaiting_reply(mailbox: Optional[str], to: Sequence[str], *, subject: Any = None,
                   threads: Sequence[Any] = (), at: Optional[datetime] = None,
                   answers: Sequence[Any] = (), answered_at: Any = None
                   ) -> Optional[dict[str, Any]]:
    """The loop a sent message opens (None without a mailbox or a recipient). ``answers``:
    the message it answered (and ``answered_at``, when that one arrived), so a later
    message of the thread is not taken as answered by it."""
    if not mailbox or not to:
        return None
    sent = at or _now()
    out = {"mailbox": mailbox.lower(), "to": sorted({a.lower() for a in to}),
           "threads": [str(t) for t in threads if t],
           "subject": str(subject)[:200] if subject else None,
           "due": _iso(sent + timedelta(hours=REPLY_HOURS))}
    named = [str(a) for a in answers if a]
    if named:
        out["answers"] = named
        out["answered_at"] = str(answered_at) if answered_at else None
    return out


# ---- continue -------------------------------------------------------------------------------

def resume(thread: str, events: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Where "continue" takes the person, and for an Ask session its turns (oldest first),
    rebuilt from the log."""
    scheme, _, ref = thread.partition(":")
    href = {"ask": f"/ask?c={ref}", "autopilot": f"/autopilot?item={ref}",
            "write": "/my-work", "card": "/", "alert": "/"}.get(scheme)
    if scheme == "record" and ref.startswith("page/"):
        href = "/" + ref[len("page/"):]
    elif scheme == "record":
        if ":" in ref and "/" not in ref:
            from .serving import object_url
            href = object_url(ref.split(":", 1)[0], ref)
        else:
            href = "/object/" + ref
    elif href is None:
        href = "/work-log"
    turns = []
    if scheme == "ask":
        for event in sorted(events, key=lambda e: e["seq"]):
            if event.get("verb") in ENDED_VERBS:
                turns.append(_ended_turn(event))
                continue
            if event.get("verb") != "asked":
                continue
            try:
                answer = json.loads(event.get("detail") or "null")
            except ValueError:
                answer = None
            kept_review = answer.get("_review") if isinstance(answer, dict) else None
            order = kept_review.get("asked_at") if isinstance(kept_review, Mapping) else None
            if isinstance(answer, dict) and answer.get("_kept") in ("partial", "none"):
                # API-010: when partial keeps a valid direct_answer with decidable cited
                # handles, render it with safe defaults for omitted fields (and preserve
                # _cited so kept_turns still re-verifies every source handle). Undecidable
                # or empty-body partial rows stay withheld (fail closed).
                cited_meta = answer.get("_cited")
                undecided = isinstance(cited_meta, dict) and cited_meta.get("system") == "undecided"
                body = str(answer.get("direct_answer") or "").strip()
                if answer.get("_kept") == "partial" and body and not undecided:
                    restored = {
                        "outcome": "answered",
                        "facts": [],
                        "not_found": [],
                        "work_items": [],
                        "hidden": {"count": 0, "by_owner": [], "message": None},
                        "conflicts": [],
                        "freshness": {},
                        "subjects": [],
                        "did_you_mean": [],
                        "follow_ups": [],
                        "proposals": [],
                        "attachments": [],
                        "prepared": [],
                        "drafts": [],
                        "charts": [],
                        "documents": [],
                        "coverage": [],
                        "untraced": [],
                        "working": [],
                        "cited": [],
                        "cited_more": 0,
                        "definitions": [],
                        "latency_ms": 0,
                        **{k: v for k, v in answer.items()
                           if not (k in ("outcome", "latency_ms") and v is None)},
                    }
                    restored.pop("_review", None)
                    turns.append({"question": restored.get("question") or event["title"],
                                  "answer": restored, "at": event["at"], "_seq": event["seq"],
                                  "_order": order})
                else:
                    turns.append({"question": answer.get("question") or event["title"],
                                  "answer": None, "withheld": PARTIAL_TURN, "at": event["at"],
                                  "_seq": event["seq"], "_order": order})
            elif isinstance(answer, dict):
                answer = dict(answer)
                if answer.get("outcome") is None:
                    answer["outcome"] = "answered"
                if not isinstance(answer.get("latency_ms"), int):
                    review = answer.get("_review") if isinstance(answer.get("_review"), Mapping) else {}
                    sms = review.get("stream_ms")
                    answer["latency_ms"] = sms if isinstance(sms, int) else 0
                answer.pop("_review", None)    # the usage review's, not the person's view
                turns.append({"question": answer.get("question") or event["title"],
                              "answer": answer, "at": event["at"], "_seq": event["seq"],
                              "_order": order})
    # a run that ended unanswered is logged when it ends, which can be after a follow-up
    # sent over it was answered: each turn in the order it was asked (``asked_at``, kept
    # with each turn since 12-15; an older turn by when it was kept)
    turns.sort(key=lambda t: _asked_order(t.pop("_order", None), t.get("at")))
    return {"href": href, "turns": turns}


def _asked_order(asked_at: Any, at: Any) -> float:
    if isinstance(asked_at, (int, float)) and not isinstance(asked_at, bool):
        return float(asked_at)
    moment = _instant(at)
    return moment.timestamp() if moment is not None else 0.0


ENDED_VERBS = ("failed", "stopped")
# how a turn that ended before its answer ended (``AskRun.ended_reason``): the reason kept,
# else (an older row) by its verb
_ENDED_REASONS = ("stopped", "restart", "stalled", "error")


def _ended_turn(event: Mapping[str, Any]) -> dict[str, Any]:
    """A turn whose run ended before its answer (``ask_failed``, ``ask_stopped``): the
    question as asked and how it ended, never an answer."""
    try:
        detail = json.loads(event.get("detail") or "null")
    except ValueError:
        detail = None
    detail = detail if isinstance(detail, dict) else {}
    verb = event.get("verb")
    reason = detail.get("ended")
    if reason not in _ENDED_REASONS:
        reason = "error" if verb == "failed" else "stopped"
    ended: dict[str, Any] = {"reason": reason}
    if isinstance(detail.get("message"), str) and detail["message"].strip():
        ended["message"] = detail["message"]
    docs = detail.get("documents")
    if isinstance(docs, list) and docs:
        from .models import AskDocument
        kept = []
        for d in docs:
            try:
                kept.append(AskDocument.model_validate(d).model_dump(mode="json"))
            except (ValueError, TypeError) as error:
                # said in the log; the turn still opens with the files that read
                log.warning(json.dumps({"ask_ended_document_unreadable": type(error).__name__,
                                        "thread": str(event.get("thread") or "")[:90]}))
        if kept:
            ended["documents"] = kept
    review = detail.get("_review") if isinstance(detail.get("_review"), Mapping) else {}
    steps: list[str] = []
    for s in review.get("steps") or ():
        said = str(s.get("message") or "") if isinstance(s, Mapping) else ""
        if said and (not steps or steps[-1] != said):
            steps.append(said)
    if steps:
        ended["steps"] = steps
    return {"question": detail.get("question") or event.get("title") or "", "answer": None,
            "ended": ended, "at": event["at"], "_seq": event["seq"],
            "_order": detail.get("asked_at")}


# ---- memory: one person's own log ---------------------------------------------------------

def recall(store: WorkLog, reader_key: str, *, since: Optional[str] = None,
           until: Optional[str] = None, words: Optional[str] = None,
           kind: Optional[str] = None, sends: bool = False, open_loops: bool = False,
           limit: int = 12) -> dict[str, Any]:
    """The reader's own events, newest first (nothing here parses a question): ``since`` /
    ``until`` ISO times, ``words`` a record number or words the entries name, ``kind`` one
    of ``KINDS``, ``sends`` only messages that went out, ``open_loops`` only those still
    waiting for a reply. ``total`` None: the exclusion cannot decide (nothing shown)."""
    events, total = store.events(reader=reader_key, q=(words or "").strip() or None,
                                 kind=kind or None, sends=sends, since=since or None,
                                 until=until or None, open_loops=open_loops, limit=limit)
    return {"events": events, "total": total}


_SAY = {"asked": "Asked", "seen": "Read", "dismissed": "Dismissed", "snoozed": "Snoozed",
        "reopened": "Reopened", "rated": "Rated", "prepared": "Prepared for you",
        "failed": "Asked, no answer", "stopped": "Asked, stopped", "edited": "Edited", "accepted": "Approved",
        "rejected": "Rejected", "sent": "Sent",
        "replied": "Replied", "forwarded": "Forwarded", "messaged": "Messaged",
        "follow_up": "Follow-up set", "done": "Marked done", "assigned": "Assigned",
        "approved": "Approved", "executed": "Ran", "followed": "Started watching",
        "unfollowed": "Stopped watching", "rule_added": "Added an alert rule",
        "rule_removed": "Removed an alert rule", "noted": "Noted", "saved": "Saved",
        "unsaved": "Unsaved"}


# A dry run (``status: dry_run``) of an action: nothing went out or changed.
_SAY_KIND = {("action", "prepared"): "Prepared (not sent)"}


def say(event: Mapping[str, Any]) -> str:
    verb = _SAY_KIND.get((event.get("kind"), event["verb"])) or \
        _SAY.get(event["verb"], event["verb"])
    line = f"{verb}: {event['title']}"
    loop = event.get("loop") or {}
    if loop.get("state") == "overdue":
        line += f" ({loop['nudge']})"
    elif loop.get("state") == "answered":
        line += " (they replied)"
    elif loop.get("state") == "waiting":
        line += " (waiting for a reply)"
    if loop.get("possible_reply_at") and loop.get("state") in ("waiting", "overdue"):
        line += (f" (mail from them arrived {str(loop['possible_reply_at']).strip()} outside "
                 "the thread: check whether it answers)")
    return line


# ---- the paths that write it ----------------------------------------------------------------

_ACTION_VERB = {"send_email": "sent", "reply_in_thread": "replied", "forward": "forwarded",
                "teams_message": "messaged", "create_follow_up": "follow_up",
                "mark_done": "done", "snooze": "snoozed", "dismiss": "dismissed",
                "assign": "assigned"}
# A message that went out (API-006), across the paths that send: an autopilot item sent,
# or a card action sent, replied, forwarded or messaged whose recorded status is ``sent``
# (an older event without a status: when it opened a reply loop, as ``_went_out``).
SENT_SQL = ("((e.kind = 'autopilot' AND e.verb = 'sent') OR (e.kind = 'action' AND e.verb "
            "IN ('sent', 'replied', 'forwarded', 'messaged') AND coalesce(CASE WHEN "
            "json_valid(e.detail) THEN json_extract(e.detail, '$.status') END, CASE WHEN "
            "e.awaiting IS NOT NULL THEN 'sent' END) = 'sent'))")
# What "what did I send" lists: what went out, and a dry run of a send, which reads
# "Prepared (not sent)" (API-005); never a snooze, dismissal, assignment or follow-up.
SEND_SQL = ("(" + SENT_SQL + " OR (e.kind = 'action' AND (e.verb = 'prepared' OR (e.verb "
            "IN ('sent', 'replied', 'forwarded', 'messaged') AND CASE WHEN "
            "json_valid(e.detail) THEN json_extract(e.detail, '$.status') END = "
            "'dry_run'))))")
_DONE = frozenset({"sent", "dry_run", "follow_up", "done", "snoozed", "dismissed",
                   "assigned"})
_DECISION_VERB = {"accept": "accepted", "edit": "edited", "reject": "rejected",
                  "snooze": "snoozed"}
_ALERT_VERB = {"dismissed": "dismissed", "snoozed": "snoozed", "open": "reopened"}


def _dump(value: Any) -> dict[str, Any]:
    return value.model_dump(mode="json") if hasattr(value, "model_dump") else dict(value)


def _ref(found: Mapping[str, Any]) -> list[dict[str, Any]]:
    oid = found.get("object_id")
    return [{"object_id": oid, "type": found.get("object_type") or found.get("type"),
             "label": found.get("label") or found.get("subject_label")}] if oid else []


class Notes:
    """What each existing path appends after it succeeded. A failure to write the log is
    logged and never fails the person's own action (it already happened)."""

    def __init__(self, store: WorkLog, mailbox: Callable[[Any], Optional[str]],
                 conversation_of: Optional[Callable[[Any, str], Optional[str]]] = None
                 ) -> None:
        self.store, self.mailbox = store, mailbox
        # (reader, mail handle) -> the conversation id of that message, as the reader
        # may open it (None: unknown); a card reply's loop is matched on it
        self.conversation_of = conversation_of
        # the person's memory (``operator_api.memory``), told what each path did; None:
        # nothing remembered beyond this log
        self.memory: Any = None

    def _remember(self, what: str, reader: Any, *args: Any) -> None:
        if self.memory is None:
            return
        try:
            self.memory.observe(what, reader, *args)
        except Exception as error:  # noqa: BLE001 - memory never fails the action
            log.error("memory not told (%s): %s", what, type(error).__name__)

    def _conversation(self, reader: Any, replied: Any) -> Optional[str]:
        """The conversation a reply or forward continues: a cited message handle
        resolved to its conversation id (None when it cannot be); a bare id as given."""
        if not replied:
            return None
        if not _is_handle(replied):
            return str(replied)
        if self.conversation_of is None:
            return None
        try:
            got = self.conversation_of(reader, str(replied))
        except Exception:  # noqa: BLE001 - unknown: recipient mail answers it
            return None
        return got if isinstance(got, str) and got and not _is_handle(got) else None

    def _put(self, reader: Any, **event: Any) -> Optional[int]:
        try:
            return self.store.record(reader, **event)
        except Exception as error:  # noqa: BLE001 - the log never fails the action
            log.error("work log event not written (%s %s): %s", event.get("kind"),
                      event.get("verb"), type(error).__name__, exc_info=error)
            return None

    def ask(self, reader: Any, answer: Any, review: Optional[Mapping[str, Any]] = None,
            *, door_mark: Optional[str] = None, raw: Optional[str] = None,
            untrusted_by: Sequence[str] = (), about: Sequence[str] = ()) -> None:
        """An answer as its reader saw it.
        ``door_mark``: the reader's permission door digest at answer time so reopening a
        saved turn that cites ephemeral ``sql://`` results can re-verify permissions fail-closed.
        ``raw``: what the answer's text was printed from (``ask_rerender.checked``), kept
        beside it (``_raw``) so a reopen prints it with the host's code of the day it is
        reopened; never in memory. ``untrusted_by``: what tainted the session that answered
        (``operating.taint``), kept (``_untrusted_by``) so a session reading the answer later
        is tainted by it (``ask_history``). ``about``: the record it was asked on, told
        to the person's memory (the records its turn is about)."""
        data = _dump(answer)
        if review:
            data = {**data, "_review": dict(review)}
        if door_mark:
            data = {**data, "_door_mark": str(door_mark)}
        # Empty slots distinguish search-only turns from legacy turns with no provenance.
        if getattr(answer, "_sql_tables", ()) or (
                data.get("cited") and getattr(answer, "_sql_tables", None) == ()):
            # Preserve this even if a large turn loses review traces or tables.
            data = {**data, "_sql_tables": list(answer._sql_tables)}
        if raw:
            data = {**data, "_raw": str(raw)}
        if untrusted_by:
            data = {**data, "_untrusted_by": [str(s) for s in untrusted_by]}
        thread = f"ask:{data['conversation_id']}"
        seq = self._put(reader, kind="ask", verb="asked", title=data.get("question") or "",
                        thread=thread, source="ask",
                        source_id=data.get("answer_id"),
                        records=linked_records(data), detail=data,
                        once=f"ask:{data.get('answer_id')}")
        self._remember("answer", reader, {**{k: v for k, v in data.items()
                                             if k not in ("_review", "_door_mark", "_raw",
                                                          "_untrusted_by", "_sql_tables")},
                                          "_about": [str(a) for a in about if a],
                                          "_machine": bool(MACHINE_ASK.get())})
        service = data.get("service") or getattr(getattr(reader, "session", None), "service", None)
        if seq is not None and not MACHINE_ASK.get() and not service:
            raw_preview = str(data.get("direct_answer") or data.get("summary")
                              or data.get("answer") or data.get("markdown") or "")
            # the titler is a model: the host's tables and cards go as their captions
            # (``ask_show.placeholders``), never a record's cells as the answer's words
            from .ask_show import placeholders
            preview = placeholders(raw_preview)[:400]  # guard-ok: bounded answer excerpt for background auto-titler
            self.store.schedule_auto_title(
                reader.key, thread, str(data.get("question") or ""), preview)

    def ask_failed(self, reader: Any, request: Any, code: str, *,
                   steps: Sequence[Mapping[str, Any]] = (), stream_ms: int = 0,
                   message: Optional[str] = None, asked_at: Optional[float] = None) -> None:
        """A question that ended in an error (no answer): kept so the usage review sees it
        and reopening the chat shows the question with what the person was told
        (``message``), to ask again."""
        self._ask_ended(reader, request, "failed", "error", message=message,
                        asked_at=asked_at,
                        review={"error": str(code)[:80], "steps": list(steps),
                                "stream_ms": stream_ms})

    def ask_stopped(self, reader: Any, request: Any, reason: str, *,
                    steps: Sequence[Mapping[str, Any]] = (), stream_ms: int = 0,
                    asked_at: Optional[float] = None,
                    documents: Sequence[Mapping[str, Any]] = ()) -> None:
        """A question whose run ended before its answer without failing: the person
        stopped it (Stop, or a follow-up sent over it: ``stopped``), the Workbench
        restarted under it (``restart``) or it went silent (``stalled``). Kept so the chat
        reopens with the question as it ended, on any device and after a reload (12-15: a
        chat stopped before its first answer could not be opened), with the files it had
        made by then."""
        self._ask_ended(reader, request, "stopped", reason, asked_at=asked_at,
                        documents=[dict(d) for d in documents],
                        review={"stopped": str(reason)[:40], "steps": list(steps),
                                "stream_ms": stream_ms})

    def _ask_ended(self, reader: Any, request: Any, verb: str, reason: str, *,
                   review: Mapping[str, Any], message: Optional[str] = None,
                   asked_at: Optional[float] = None,
                   documents: Sequence[Mapping[str, Any]] = ()) -> None:
        conversation = getattr(request, "conversation_id", None) or "failed"
        thread = f"ask:{conversation}"
        detail: dict[str, Any] = {"question": request.question,
                                  "outcome": "error" if verb == "failed" else "stopped",
                                  "ended": str(reason)[:40], "_review": dict(review)}
        if message:
            detail["message"] = str(message)[:400]
        if isinstance(asked_at, (int, float)):
            detail["asked_at"] = float(asked_at)
        if documents:
            detail["documents"] = list(documents)
        self._put(reader, kind="ask", verb=verb, title=request.question or "",
                  thread=thread if valid_thread(thread) else "ask:failed", source="ask",
                  detail=detail)

    def alert_state(self, reader: Any, done: Any, request: Any) -> None:
        data = _dump(done)
        title = "Briefing item " + {"dismissed": "dismissed", "snoozed": "snoozed",
                                    "open": "put back"}[data["state"]]
        if getattr(request, "reason", None):
            title += f": {request.reason}"
        self._put(reader, kind="alert", verb=_ALERT_VERB[data["state"]], title=title,
                  thread=f"alert:{data['item_id']}", source="ai_watcher",
                  source_id=data["item_id"])

    def alerts_read(self, reader: Any, alert_ids: Sequence[str], marked: int) -> None:
        if not marked:
            return
        ids = [a for a in list(alert_ids)[:50] if valid_thread(f"alert:{a}")]
        done = self.store.written([f"seen:{reader.key}:{a}" for a in ids])
        for alert in ids:
            if f"seen:{reader.key}:{alert}" not in done:
                self._put(reader, kind="alert", verb="seen", title="Alert read",
                          thread=f"alert:{alert}", source="watchlists", source_id=alert,
                          once=f"seen:{reader.key}:{alert}")

    def item_rated(self, reader: Any, body: Any) -> None:
        self._put(reader, kind="alert", verb="rated",
                  title=f"Marked {body.verdict.replace('_', ' ')}: "
                        f"{body.label or body.item_id}",
                  thread=f"alert:{body.item_id}" if valid_thread(f"alert:{body.item_id}")
                  else "alert:item", source="feedback", source_id=body.item_id,
                  records=_ref({"object_id": body.object_id, "object_type": body.object_type,
                                "label": body.label}))

    def answer_rated(self, reader: Any, body: Any, entry: Mapping[str, Any]) -> None:
        conversation = (entry.get("context") or {}).get("conversation_id")
        thread = f"ask:{conversation}" if conversation else "ask:rated"
        self._put(reader, kind="note", verb="rated",
                  title=("Rated an answer " + ("up" if (body.rating or 0) > 0 else "down")
                         + (f": {entry.get('question')}" if entry.get("question") else "")),
                  thread=thread if valid_thread(thread) else "ask:rated",
                  source="feedback", source_id=entry.get("id"))
        self._remember("feedback", reader, body.rating, getattr(body, "note", None),
                       entry.get("question"), entry.get("id"), conversation)

    def note(self, reader: Any, body: Any, entry: Mapping[str, Any]) -> None:
        records = _ref({"object_id": body.object_id, "object_type": body.object_type,
                        "label": body.label})
        page = str(getattr(body, "page", None) or "").strip().lstrip("/")
        # the screen it was given on, when it names no record
        thread = (f"record:{body.object_type or 'record'}/{body.object_id}" if records
                  else f"record:page/{page}" if page and valid_thread(f"record:page/{page}")
                  else "record:note/general")
        self._put(reader, kind="note", verb="noted", title=body.note,
                  thread=thread if valid_thread(thread) else "record:note/general",
                  source="feedback", source_id=entry.get("id"), records=records)
        self._remember("note", reader, body.note, [r["object_id"] for r in records],
                       entry.get("id"))

    def autopilot_prepared(self, reader: Any, area: Any) -> None:
        """Each item prepared for the reader, once, when they first see it."""
        items = [i for i in _dump(area).get("items") or () if i.get("mine")]
        done = self.store.written([f"prepared:{reader.key}:{i['item_id']}" for i in items])
        items = [i for i in items if f"prepared:{reader.key}:{i['item_id']}" not in done]
        if not items:
            return
        try:
            with self.store.batch():
                for item in items:
                    self._put(reader, kind="autopilot", verb="prepared", title=item["title"],
                              thread=f"autopilot:{item['item_id']}", source="autopilot_queue",
                              source_id=item["item_id"],
                              records=_ref(item.get("happened") or {}),
                              once=f"prepared:{reader.key}:{item['item_id']}")
        except Exception as error:  # noqa: BLE001 - the log never fails the view
            log.error("work log: prepared items not written: %s", type(error).__name__)
            return
        for item in items:
            self._remember("prepared", reader, item)

    def autopilot_decided(self, reader: Any, item: Any) -> None:
        data = _dump(item)
        decision = data.get("decision") or {}
        verb = _DECISION_VERB.get(decision.get("decision"))
        if verb is None:
            return
        common = dict(thread=f"autopilot:{data['item_id']}", source="autopilot_decisions",
                      source_id=data["item_id"], records=_ref(data.get("happened") or {}))
        title = data["title"] + (f" ({decision['outcome'].replace('_', ' ')})"
                                 if decision.get("outcome") else "")
        self._put(reader, kind="autopilot", verb=verb, title=title, **common)
        self._remember("autopilot", reader, data)
        draft = (data.get("prepared") or {}).get("draft") or {}
        to = [t.get("address") if isinstance(t, Mapping) else t for t in draft.get("to") or ()]
        # a send only when the email's own action is done, never the first action's outcome
        if verb == "accepted" and decision.get("sent") is True and to:
            happened = data.get("happened") or {}
            self._put(reader, kind="autopilot", verb="sent", title=data["title"],
                      people=[a for a in to if a], **common,
                      awaiting=awaiting_reply(self.mailbox(reader), [a for a in to if a],
                                              subject=draft.get("subject"),
                                              threads=[happened.get("conversation_id")],
                                              at=self.store.clock(),
                                              answers=[happened.get("object_id")],
                                              answered_at=happened.get("at")))

    def action(self, reader: Any, result: Any, row: Optional[Mapping[str, Any]],
               card: Optional[Mapping[str, Any]]) -> None:
        data = _dump(result)
        if data.get("replayed") or data.get("status") not in _DONE:
            return
        row = row or {}
        subject = (card or {}).get("subject") or {}
        to = [*(row.get("to") or ()), *(row.get("cc") or ())]
        if row.get("assignee"):
            to.append(row["assignee"])
        outbound = data["kind"] in ("send_email", "reply_in_thread", "forward")
        title = row.get("subject") or row.get("card_label") or data.get("text") or \
            data["kind"].replace("_", " ")
        verb = "prepared" if data["status"] == "dry_run" else _ACTION_VERB[data["kind"]]
        self._put(reader, kind="action", verb=verb, title=title,
                  thread=f"card:{data['card_id']}" if valid_thread(f"card:{data['card_id']}")
                  else "card:unknown", source="actions_journal",
                  source_id=f"{data['card_id']}#{data.get('seq')}",
                  records=_ref({"object_id": subject.get("object_id") or subject.get("id"),
                                "object_type": subject.get("type")
                                or subject.get("object_type"),
                                "label": subject.get("label")}),
                  people=to, detail={"status": data["status"]},
                  awaiting=awaiting_reply(self.mailbox(reader), row.get("to") or (),
                                          subject=row.get("subject"),
                                          threads=[self._conversation(
                                              reader, row.get("in_reply_to"))],
                                          at=self.store.clock())
                  if outbound and data["status"] == "sent" else None)
        self._remember("action", reader, data["kind"], data["status"], title,
                       list(row.get("to") or ()),
                       [r["object_id"] for r in _ref({"object_id": subject.get("object_id")
                                                      or subject.get("id")})],
                       f"{data['card_id']}#{data.get('seq')}")

    def write(self, reader: Any, verb: str, view: Any) -> None:
        data = _dump(view)
        if data.get("replayed"):
            return
        intent = data.get("intent") or {}
        iid = intent.get("intent_id") or "unknown"
        self._put(reader, kind="write", verb=verb,
                  title=data.get("text") or f"{intent.get('operation')} in "
                                            f"{str(intent.get('system') or '').upper()}",
                  thread=f"write:{iid}", source="write_intents", source_id=iid,
                  detail={"status": data.get("status")},
                  records=[{"object_id": intent["record_id"],
                            "type": intent.get("entity_set"), "label": None}]
                  if intent.get("record_id") else ())

    def watch(self, reader: Any, verb: str, found: Any) -> None:
        data = _dump(found)
        if "rule_id" in data:
            title = data.get("description") or data.get("text") or "Alert rule"
            self._put(reader, kind="watch", verb=verb, title=title,
                      thread=f"record:rule/{data['rule_id']}", source="watchlists",
                      source_id=data["rule_id"])
            return
        thread = f"record:{data.get('object_type') or 'record'}/{data['object_id']}"
        self._put(reader, kind="watch", verb=verb,
                  title=data.get("label") or data["object_id"],
                  thread=thread if valid_thread(thread) else "record:watch/unknown",
                  source="watchlists", source_id=data["object_id"], records=_ref(data))


# ---- time saved (O-03) ------------------------------------------------------------------------

# What one event of the log saved its person, in the minutes the same work takes by hand
# (``operating.autopilot_replay.MINUTES``, the weights the day-coverage measure uses): the
# basis it counts under and that basis's words. Everything else (reading, dismissing,
# snoozing, watching, notes, a dry-run send, a question asked: an answer is not work done,
# and a timed-out or test question would count as much as a useful one) saves nothing.
SAVED_BASIS: dict[tuple[str, str], str] = {
    ("autopilot", "sent"): "mail_sent", ("action", "sent"): "mail_sent",
    ("action", "replied"): "mail_sent", ("action", "forwarded"): "mail_sent",
    ("action", "messaged"): "teams_sent", ("autopilot", "accepted"): "record",
    ("write", "executed"): "record"}
SAVED_WORDS = {"mail_sent": "messages sent from a prepared draft",
               "teams_sent": "Teams messages sent from a prepared draft",
               "record": "entries done for you (an accepted autopilot item without a "
                         "message, a write made live)"}
SAVED_METHOD = ("An estimate, not a measurement: each thing the Workbench did for a person "
                "counts the minutes the same work takes by hand in the autopilot replay's "
                "weights ({weights}). Only work that was used counts: a message actually "
                "sent (a dry run counts nothing), an autopilot item accepted, a write "
                "made live in the business system (a would-write counts nothing). Questions "
                "asked, reading, dismissing and watching count nothing. Weeks start "
                "Monday, US Eastern.")
SAVED_TZ = "America/New_York"


def saved_minutes() -> dict[str, int]:
    from operating.autopilot_replay import MINUTES
    return {b: int(MINUTES[b]) for b in sorted(set(SAVED_BASIS.values()))}


def _week_start(at: datetime) -> str:
    from zoneinfo import ZoneInfo
    local = at.astimezone(ZoneInfo(SAVED_TZ))
    return (local.date() - timedelta(days=local.weekday())).isoformat()


def _outcome(row: Mapping[str, Any]) -> Optional[str]:
    """The status an action or write event recorded (``Notes.action``/``Notes.write``)."""
    try:
        detail = json.loads(row["detail"] or "null")
    except (TypeError, ValueError):
        return None
    status = detail.get("status") if isinstance(detail, dict) else None
    return status if isinstance(status, str) else None


def _went_out(row: Mapping[str, Any]) -> bool:
    """An action counts only when its message was sent, a write only when it was written
    live: a dry run (``dry_run``), a would-write record or an event that does not say how
    it ended counts nothing. A mail event logged before the outcome was recorded counts
    when it opened a reply loop, which only a sent message does."""
    if row["kind"] == "action":
        status = _outcome(row)
        if status is None:
            return row["verb"] in ("sent", "replied", "forwarded") and bool(row["awaiting"])
        return status == "sent"
    if row["kind"] == "write":
        return _outcome(row) == "written"
    return True


def time_saved(store: "WorkLog", *, reader: Optional[str], weeks: int = 4,
               now: Optional[datetime] = None) -> Optional[dict[str, Any]]:
    """Per person and week (``weeks`` of them, the current one last), the minutes the
    Workbench saved them (``SAVED_BASIS``) and how many of each basis; ``reader``: only
    theirs, None: everyone's (the owner's view). None while the people exclusion cannot
    decide (fail closed). An autopilot item accepted and then sent counts once, as the
    message."""
    from zoneinfo import ZoneInfo
    guard = store.guard()
    if guard is None or getattr(guard, "unavailable", "absent"):
        return None
    weeks = max(1, min(int(weeks), 12))
    now = now or store.clock()
    local = now.astimezone(ZoneInfo(SAVED_TZ))
    first = local.date() - timedelta(days=local.weekday() + 7 * (weeks - 1))
    starts = [(first + timedelta(days=7 * i)).isoformat() for i in range(weeks)]
    since = datetime(first.year, first.month, first.day,
                     tzinfo=ZoneInfo(SAVED_TZ)).astimezone(timezone.utc)
    pairs = " OR ".join("(kind = ? AND verb = ?)" for _ in SAVED_BASIS)
    args: list[Any] = [_iso(since)] + [v for pair in SAVED_BASIS for v in pair]
    where = f"at >= ? AND ({pairs})"
    if reader is not None:
        where += " AND reader = ?"
        args.append(reader)
    with store._lock:
        rows = store._conn.execute(
            "SELECT seq, at, reader, reader_name, kind, verb, source_id, people, awaiting, "
            "detail "
            f"FROM event WHERE {where} ORDER BY seq", args).fetchall()
    sent_items = {(r["reader"], r["source_id"]) for r in rows
                  if r["kind"] == "autopilot" and r["verb"] == "sent"}
    weights = saved_minutes()
    people: dict[str, dict[str, Any]] = {}
    for r in rows:
        if _row_excluded(guard, r):
            continue
        if not _went_out(r):
            continue   # a dry run, a would-write or an outcome not on the event
        if r["kind"] == "autopilot" and r["verb"] == "accepted" \
                and (r["reader"], r["source_id"]) in sent_items:
            continue   # counted once, as its message
        at = _instant(r["at"])
        if at is None:
            continue
        week = _week_start(at)
        if week not in starts:
            continue
        basis = SAVED_BASIS[(r["kind"], r["verb"])]
        person = people.setdefault(r["reader"], {
            "reader": r["reader"], "name": r["reader_name"],
            "weeks": {s: {"minutes": 0, "items": {}} for s in starts}})
        slot = person["weeks"][week]
        slot["minutes"] += weights[basis]
        slot["items"][basis] = slot["items"].get(basis, 0) + 1
    out = []
    for person in people.values():
        out.append({"reader": person["reader"], "name": person["name"],
                    "weeks": [{"start": s, **person["weeks"][s]} for s in starts]})
    out.sort(key=lambda p: (-p["weeks"][-1]["minutes"], -sum(w["minutes"]
                                                              for w in p["weeks"]),
                            str(p["name"] or "")))
    words = ", ".join(f"{SAVED_WORDS[b].split(' (')[0]} {m} min"
                      for b, m in weights.items())
    return {"weeks": starts, "people": out, "minutes": weights,
            "basis": dict(SAVED_WORDS), "method": SAVED_METHOD.format(weights=words)}


SCORECARD_VERBS = ("prepared", "accepted", "edited", "rejected")


def autopilot_days(store: "WorkLog", *, reader: str, days: int = 14,
                   now: Optional[datetime] = None) -> Optional[list[dict[str, Any]]]:
    """The reader's daily autopilot scorecard from their own log, newest day first (US
    Eastern days, ``days`` of them, today included): items prepared for them (logged when
    first shown), accepted, edited and rejected. An item is counted once per verb (its
    first event of that verb). None while the people exclusion cannot decide (fail
    closed)."""
    from zoneinfo import ZoneInfo
    guard = store.guard()
    if guard is None or getattr(guard, "unavailable", "absent"):
        return None
    days = max(1, min(int(days), 60))
    tz = ZoneInfo(SAVED_TZ)
    today = (now or store.clock()).astimezone(tz).date()
    first = today - timedelta(days=days - 1)
    since = datetime(first.year, first.month, first.day, tzinfo=tz).astimezone(timezone.utc)
    marks = ",".join("?" for _ in SCORECARD_VERBS)
    with store._lock:
        rows = store._conn.execute(
            "SELECT seq, at, reader, reader_name, kind, verb, source_id, people, awaiting, "
            f"detail FROM event WHERE at >= ? AND reader = ? AND kind = 'autopilot' AND "
            f"verb IN ({marks}) ORDER BY seq",
            [_iso(since), reader, *SCORECARD_VERBS]).fetchall()
    slots = {(first + timedelta(days=i)).isoformat(): dict.fromkeys(SCORECARD_VERBS, 0)
             for i in range(days)}
    seen: set[tuple[str, str]] = set()
    for r in rows:
        if _row_excluded(guard, r):
            continue
        at = _instant(r["at"])
        key = (r["verb"], str(r["source_id"]))
        if at is None or key in seen:
            continue
        seen.add(key)
        day = at.astimezone(tz).date().isoformat()
        if day in slots:
            slots[day][r["verb"]] += 1
    return [{"day": d, **slots[d]} for d in sorted(slots, reverse=True)]
