"""Finding files: the captured mail attachments and SharePoint files a reader may open, by the
words of their name (and, for a SharePoint file, its folder path), or by the record they are
linked to; each opens its original through ``original``.

How a file is found and who sees it:

* Order (a search): files whose name has each typed word at the start of one of its words
  first, then those whose folder path does, then those holding a word only inside another word
  (``match_tier``), each the shortest name first; a record's files: newest first. Each listed
  file carries its day (a mail attachment's is its message's).
* Candidates are read from the business tables (``biz.attachments``, ``biz.sharepoint_files``)
  by every typed word inside the file's name (a SharePoint file's name or folder path), each
  word matched as text, never as a pattern (``%`` and ``_`` are escaped), through the tables'
  trigram indexes; or by the record handle a file is linked to (``records``). A candidate is
  never shown to anyone as it is read: it is a list for the gate.
* Every candidate goes through the reader's own host's item gate (``plx.page``'s
  ``items_gate``: ``_item_decision``, the one door of plx.read, plx.open and a page's linked
  files) before it is listed. A refused file is not listed and not counted; a file the gate
  failed on is not listed and the list says files were left out (``status`` partial). The
  same mail attachment sent many times (one content digest) is one file, shown as its newest
  copy the reader may open.
* The list is paged for display (``cursor``: where in the candidates the next page starts);
  every page reaches the next, so every file the reader may open is reachable (``more``).
  ``total`` is said once every candidate was decided (the last page), never estimated.
* A word shorter than ``MIN_WORD`` letters cannot use the index alone: a search needs one
  word of at least that length (said, as ``status`` invalid, never an empty list).

``original(backend, reader, handle)`` is the file itself: a mail attachment through
``_pw_mail_attachment`` and a SharePoint file through ``_pw_doc_bytes`` (both open only what
the reader's host opens now, ``_host_opens``). Its bytes are served as stored; a type a
browser could run (HTML, SVG, script) is only ever a download, never shown inline.

Evidence: isolated-fixture (``operator_api/tests/test_file_finder.py``); the lookups the pilot
profiles ask were measured on the live tables.
"""
from __future__ import annotations

import json
import logging
import mimetypes
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Optional, Sequence
from urllib.parse import quote

from operating import record_handles

from . import models as m

LOG = logging.getLogger("operator_api.file_finder")

MIN_WORD = 2            # allow 2-letter business codes (PO, SO, AR, AP, QA, QC) alongside longer words
MAX_QUERY = 200         # characters of a typed search (an input bound, like every search box)
CHUNK = 200             # candidates sent to the gate at once while a page fills (display paging)
PAGE_MOST = 100         # files one page shows at most (``limit``)
CANDIDATES_TTL = 120.0  # seconds a query's candidates are kept in the process (never shown as is)
CANDIDATES_KEPT = 64    # queries kept
GATE_SECONDS = 60.0     # a hung host: the gate call is given up and the list says it failed

# the types a browser shows inline without running anything of the file's own
INLINE_TYPES = frozenset({"application/pdf", "image/png", "image/jpeg", "image/gif",
                          "image/webp", "image/bmp", "text/plain"})

MAIL, SHAREPOINT = "mail_attachment", "sharepoint_file"


class FinderUnavailable(Exception):
    """The candidates or the gate could not be read now (503 with ``code``)."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


def words_of(q: str) -> list[str]:
    """The words of a typed search, lower case, each once, in the order typed."""
    out: list[str] = []
    for w in (q or "")[:MAX_QUERY].lower().split():
        w = w.strip(".,;:!?\"'()[]{}")
        if w and w not in out:
            out.append(w)
    return out


def _like(word: str) -> str:
    """``word`` as a LIKE operand matching it anywhere, as text (its ``%``, ``_`` and ``\\``
    escaped: the text is never a pattern)."""
    return "%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


SHORT_BRANCH_LIMIT = 600


def candidates_sql(n_words: int) -> str:
    """Both kinds of file whose name (a SharePoint file's name or folder path) holds each of
    ``n_words`` words, newest first: (kind, handle, name, content type, size, at, place, digest).
    Every word is a bound parameter (``w0``...); the statement has no text of the search."""
    mail = " AND ".join(f"a.name ILIKE %(w{i})s" for i in range(n_words))
    sp = " AND ".join(f"(s.name ILIKE %(w{i})s OR s.path ILIKE %(w{i})s)"
                      for i in range(n_words))
    return _union(mail, sp)


def candidates_sql_for(words: Sequence[str], *, scoped_mail: bool = False) -> str:
    """Index-accelerated candidate query: uses ``gin_trgm_ops`` (``ILIKE``) for words >= 3 chars
    and the ``words`` ``tsvector`` GIN index for 2-char codes (``PO``, ``SO``, ``QC``, ``QA``)
    so short-code searches never fall back to full sequential scans and time out.

    When ``scoped_mail`` is True (a reader with per-mailbox own-mail scope rather than
    full-mail access), the short-code attachment branch pre-filters via ``biz.comms_units``
    on ``a.unit`` (triggering a ``BitmapAnd`` across ``attachments_ship_words_idx`` and
    ``attachments_ship_unit_seen_at_idx`` — ~45 ms vs ~21 s unindexed ``audience_keys``)
    and orders newest-first by ``a.ver DESC NULLS LAST`` (the monotonic ontology version
    sequence, unlike ``written_xid`` which resets in heap order during table swaps) before
    ``LIMIT`` so a staff member sees their newest 2026 PO/QC attachments first without
    timing out."""
    if not any(len(w) < 3 for w in words):
        return candidates_sql(len(words))
    mail_parts: list[str] = []
    sp_parts: list[str] = []
    for i, w in enumerate(words):
        if len(w) < 3:
            mail_parts.append(f"a.words @@ plainto_tsquery('simple', %(t{i})s)")
            sp_parts.append(f"s.words @@ plainto_tsquery('simple', %(t{i})s)")
        else:
            mail_parts.append(f"a.name ILIKE %(w{i})s")
            sp_parts.append(f"(s.name ILIKE %(w{i})s OR s.path ILIKE %(w{i})s)")
    if scoped_mail:
        mail_parts.append(
            "a.unit = ANY(ARRAY(SELECT unit FROM biz.comms_units "
            "WHERE audience_key = ANY(%(mail_auds)s)))"
        )
    mail_where = " AND ".join(mail_parts)
    sp_where = " AND ".join(sp_parts)
    if all(len(w) < 3 for w in words):
        mail_order = "ORDER BY a.ver DESC NULLS LAST " if scoped_mail else ""
        return (
            f"SELECT * FROM ("
            f"(SELECT '{MAIL}' AS kind, a.handle, a.name, a.content_type, a.size, a.seen_at AS at, "
            "a.mailbox AS place, NULLIF(split_part(a.handle, 'sha256=', 2), '') AS digest, "
            "a.ver AS ver "
            f"FROM biz.attachments a WHERE a.handle IS NOT NULL AND {mail_where} "
            f"{mail_order}LIMIT {SHORT_BRANCH_LIMIT}) "
            "UNION ALL "
            f"(SELECT '{SHAREPOINT}' AS kind, s.handle, s.name, s.mime_type, s.size, s.modified_at AS at, "
            "s.path AS place, NULL::text AS digest, s.ver AS ver FROM biz.sharepoint_files s "
            f"WHERE s.handle IS NOT NULL AND {sp_where} "
            f"LIMIT {SHORT_BRANCH_LIMIT})"
            ") u ORDER BY at DESC NULLS LAST, ver DESC NULLS LAST, handle")
    return _union(mail_where, sp_where)


# A file names the record VERSION it was read against (``records``: versioned handles), and a
# load that re-reads a source moves every version (12-05 Portal load: the PO pages lost their
# linked files), so a record's files are those naming the record at ANY version: by record key
# (``operating.record_handles``) over the ``plx_ops.record_keys(records)`` GIN indexes
# (migrations 0111/0112). A store without them matches the versions the ontology still holds
# (``_VERSIONS``; logged by ``keys_function_ready``). ``record`` is a business row's handle
# (every record its row was read from, ``biz.lineage``), a record version's handle, or a
# record's object id.
_VERSIONS = (
    "(SELECT array_agg(DISTINCT v.l1_handle) FROM ontology.object_versions v WHERE v.object_id "
    "IN (SELECT unnest(l.object_ids) FROM biz.lineage l WHERE l.view = ANY(%(views)s) AND "
    + record_handles.same_record_sql("l.handle", record_handles.record_key_sql("%(record)s::text"))
    + " UNION SELECT v2.object_id FROM ontology.object_versions v2 WHERE "
    "v2.l1_handle = %(record)s UNION SELECT %(record)s::text))")
_VERSIONS_OID = (
    "(SELECT array_agg(DISTINCT v.l1_handle) FROM ontology.object_versions v WHERE v.object_id "
    "IN (SELECT unnest(l.object_ids) FROM biz.lineage l WHERE l.view = ANY(%(views)s) AND "
    "l.object_ids @> ARRAY[%(record)s]::text[] UNION SELECT %(record)s::text))")


def _keys(versions: str) -> str:
    """The record keys of ``versions`` (one per record) plus the asked handle's own: a row
    handle the lineage no longer holds at that version still names its record."""
    return (f"(SELECT array_agg(DISTINCT {record_handles.record_key_sql('x')}) FROM "
            f"(SELECT unnest({versions}) UNION SELECT %(record)s::text) AS u(x))")


def record_sql(by_object_id: bool = False, keys: bool = True) -> str:
    """Both kinds of file linked to one record (any version of it, see above). ``keys``:
    the store has 0111's ``plx_ops.record_keys`` (else exact versions)."""
    vers = _VERSIONS_OID if by_object_id else _VERSIONS
    if keys:
        want = _keys(vers)
        return _union(f"{record_handles.record_keys_sql('a.records')} && {want}",
                      f"{record_handles.record_keys_sql('s.records')} && {want}", dated=True)
    return _union(f"a.records && {vers}", f"s.records && {vers}", dated=True)


def _record_sql_for(by_object_id: bool, store: Any) -> Callable[[Any], str]:
    """``record_sql`` as the connection it runs on can read it (None: a test's reader)."""
    return lambda pg: record_sql(by_object_id, keys=pg is None or
                                 record_handles.keys_function_ready(pg, store))


def _union(mail_where: str, sp_where: str, dated: bool = False) -> str:
    """Both kinds of file under their conditions. A mail attachment's own ``seen_at`` is empty
    on every row (measured 12-02: 7,801 of 7,801 attachments named like "coa"): its day is its
    message's. ``dated``: read with each candidate (a record's files: the few linked to it);
    a word search reads none (one index lookup per attachment: "invoice" matched 69,285 and ran
    past 100 s), and the page's own files get theirs (``_days``)."""
    day = ("COALESCE(a.seen_at, (SELECT m.received_at FROM biz.emails m WHERE m.handle = "
           "split_part(a.handle, '#attachment=', 1) LIMIT 1))") if dated else "a.seen_at"
    return (
        f"SELECT '{MAIL}' AS kind, a.handle, a.name, a.content_type, a.size, {day} AS at, "
        "a.mailbox AS place, NULLIF(split_part(a.handle, 'sha256=', 2), '') AS digest, "
        "a.ver AS ver "
        f"FROM biz.attachments a WHERE a.handle IS NOT NULL AND {mail_where} "
        "UNION ALL "
        f"SELECT '{SHAREPOINT}' AS kind, s.handle, s.name, s.mime_type, s.size, s.modified_at, "
        "s.path, NULL::text, s.ver FROM biz.sharepoint_files s "
        f"WHERE s.handle IS NOT NULL AND {sp_where} "
        "ORDER BY at DESC NULLS LAST, ver DESC NULLS LAST, handle")


DAYS_SQL = ("SELECT handle, received_at, subject, sender FROM biz.emails "
            "WHERE handle = ANY(%(messages)s)")


@dataclass(frozen=True)
class Candidate:
    kind: str
    handle: str
    name: str
    content_type: Optional[str]
    size: Optional[int]
    at: Optional[str]
    place: Optional[str]
    digest: Optional[str]
    subject: Optional[str] = None
    sender: Optional[str] = None
    ver: Optional[int] = None
    to: tuple[str, ...] = ()


def _row(r: Sequence[Any]) -> Candidate:
    kind, handle, name, ctype, size, at, place, digest = r[:8]
    ver: Optional[int] = None
    subject: Optional[str] = None
    sender: Optional[str] = None
    if len(r) == 9 and (r[8] is None or isinstance(r[8], int)):
        ver = int(r[8]) if r[8] is not None else None
    else:
        subject = str(r[8]).strip() if len(r) > 8 and r[8] else None
        sender = str(r[9]).strip() if len(r) > 9 and r[9] else None
        if len(r) > 10 and r[10] is not None:
            ver = int(r[10])
    return Candidate(str(kind), str(handle), str(name or ""), ctype or None,
                     int(size) if size is not None else None,
                     at.isoformat() if hasattr(at, "isoformat") else (str(at) if at else None),
                     place or None, digest or None, subject=subject, sender=sender, ver=ver)


_TOKEN = re.compile(r"[^0-9a-z]+")


def _recency_key(at: Optional[str]) -> tuple[int, float]:
    """Sort newest ISO timestamps first; undated candidates follow dated ones."""
    if not at:
        return (1, 0.0)
    try:
        dt_val = datetime.fromisoformat(str(at).strip().replace("Z", "+00:00"))
        if dt_val.tzinfo is None:
            dt_val = dt_val.replace(tzinfo=timezone.utc)
        return (0, -dt_val.timestamp())
    except ValueError:
        return (1, 0.0)


def _token_hits_word(token: str, word: str, *, strict_short: bool = False) -> bool:
    if strict_short and len(word) == 2:
        return token == word or (token.startswith(word) and len(token) > 2 and token[2].isdigit())
    return token.startswith(word)


def match_tier(c: Candidate, words: Sequence[str]) -> int:
    """How closely a file's name holds the typed words: 0 every word begins a word of its
    name ("glycerin" in "Glycerin - COA.pdf", or exact/code-prefix for 2-letter codes like
    "PO" in "PO 100439.pdf" / "PO5563.pdf"), 1 of its name or folder, 2 only inside a word
    ("glycerin" in "ETHYLHEXYLGLYCERIN"). No words (a record's files): 0."""
    if not words:
        return 0
    name = [t for t in _TOKEN.split(c.name.lower()) if t]
    if all(any(_token_hits_word(t, w, strict_short=True) for t in name) for w in words):
        return 0
    place = name + [t for t in _TOKEN.split((c.place or "").lower()) if t] \
        if c.kind == SHAREPOINT else name
    return 1 if all(any(t.startswith(w) for t in place) for w in words) else 2


def ranked(cands: Sequence[Candidate], words: Sequence[str]) -> list[Candidate]:
    """``cands`` by how closely their names hold the words (``match_tier``), then newest
    first (``_recency_key`` by timestamp, then monotonic ``ver DESC`` for undated mail
    attachments before ``_days`` runs so 2026 POs/COAs always outrank short-named 2024
    ones), then shortest name and stable handle tie-break."""
    return sorted(cands, key=lambda c: (match_tier(c, words), _recency_key(c.at),
                                        -(c.ver or 0), len(c.name),
                                        c.name.lower(), c.handle))


def documents(cands: Sequence[Candidate]) -> list[list[Candidate]]:
    """The candidates as documents, in the order of each one's first copy: the copies of one
    mail attachment's content (one digest) are one document; every other file is its own."""
    out: list[list[Candidate]] = []
    by_digest: dict[str, list[Candidate]] = {}
    for c in cands:
        if c.kind == MAIL and c.digest:
            group = by_digest.get(c.digest)
            if group is None:
                group = by_digest[c.digest] = []
                out.append(group)
            group.append(c)
        else:
            out.append([c])
    return out


# ---- candidates (kept briefly per query: they are the same for every reader) --------------------

_KEPT: "dict[tuple, tuple[float, list[Candidate], Any]]" = {}
_KEPT_LOCK = threading.Lock()


def _read_candidates(backend: Any, reader: Any, sql: "str | Callable[[Any], str]",
                     params: dict[str, Any]) -> list[Candidate]:
    return [_row(r) for r in _read_candidates_raw(backend, reader, sql, params)]


def _read_candidates_raw(backend: Any, reader: Any, sql: "str | Callable[[Any], str]",
                         params: dict[str, Any]) -> list:
    """Rows of ``sql`` (``backend.file_candidates`` when a test gives one), read in one READ
    ONLY transaction on the page pool of the reader's store; never shown as they are.
    ``sql`` may be made for the connection it runs on (``_record_sql_for``)."""
    given = getattr(backend, "file_candidates", None)
    if callable(given):
        return list(given(sql(None) if callable(sql) else sql, params))
    from operating.page_reads import pool_for
    from operating.pg.pool import PoolTimeout
    from . import served, standby_reads
    try:
        door, dsn, _comms = served._door_for(backend, reader)
    except served.Unavailable as exc:
        raise FinderUnavailable(exc.code) from None
    decided = getattr(door, "decided", None)
    stamp = decided.get("stamp") if isinstance(decided, dict) else None
    target = standby_reads.read_dsn(dsn, min_door_stamp=stamp if isinstance(stamp, int) else None) or dsn

    def _run(conn_dsn: str) -> list:
        with pool_for(conn_dsn).connection() as pg:
            with pg.transaction():
                pg.execute("SET TRANSACTION READ ONLY")
                text = sql(pg) if callable(sql) else sql
                return list(pg.execute(text, params).fetchall())

    try:
        if target != dsn:
            try:
                return _run(target)
            except Exception:  # noqa: BLE001 - fall back to primary seamlessly
                standby_reads.mark_failed(target)
        return _run(dsn)
    except PoolTimeout:
        raise FinderUnavailable("busy") from None
    except Exception as exc:  # noqa: BLE001 - said to the reader as unavailable, and logged
        LOG.warning("file candidates not read: %s", type(exc).__name__)
        raise FinderUnavailable("unavailable") from None


def _candidates(backend: Any, reader: Any, key: tuple, sql: "str | Callable[[Any], str]",
                params: dict[str, Any]) -> list[Candidate]:
    now = time.monotonic()
    with _KEPT_LOCK:
        hit = _KEPT.get(key)
        if hit is not None and now - hit[0] < CANDIDATES_TTL and hit[2] is backend:
            return hit[1]
    got = _read_candidates(backend, reader, sql, params)
    with _KEPT_LOCK:
        _KEPT[key] = (now, got, backend)
        while len(_KEPT) > CANDIDATES_KEPT:
            _KEPT.pop(next(iter(_KEPT)))
    return got


# ---- the gate: the reader's own host decides each file -----------------------------------------

def gate(backend: Any, reader: Any, handles: Sequence[str]) -> tuple[set[str], set[str]]:
    """(the handles this reader may open, the ones the gate failed on): the reader's host's
    item gate (``plx.page`` ``items_gate``) in calls of at most ``ITEMS_GATE_MOST``.
    ``backend.file_gate`` replaces it in tests. No host for the reader: ``FinderUnavailable``."""
    given = getattr(backend, "file_gate", None)
    if callable(given):
        allowed, failed = given(reader, list(handles))
        return set(allowed), set(failed)
    from operating.page_reads import ITEMS_GATE_MOST
    from .page_sql import TOOL
    worker = getattr(backend, "access_worker", None) or getattr(backend, "reads", None)
    if worker is None or not callable(getattr(worker, "run", None)):
        raise FinderUnavailable("not_ready", "no host decides files for this reader")
    allowed: set[str] = set()
    failed: set[str] = set()
    todo = list(handles)
    for i in range(0, len(todo), ITEMS_GATE_MOST):
        part = todo[i:i + ITEMS_GATE_MOST]
        try:
            out = worker.run(reader, lambda view, part=part: view._call(
                TOOL, {"items_gate": part}), timeout=GATE_SECONDS)
        except TimeoutError:
            raise FinderUnavailable("timeout") from None
        if not isinstance(out, dict) or "error" in out:
            code = str(((out or {}).get("error") or {}).get("code") or "unreadable") \
                if isinstance(out, dict) else "unreadable"
            LOG.warning("file gate refused the call: %s", code)
            raise FinderUnavailable(code)
        allowed.update(h for h in out.get("allowed") or () if h in part)
        failed.update(h for h in out.get("failed") or () if h in part)
    return allowed, failed


# ---- the list -----------------------------------------------------------------------------------

def _inline(ctype: Optional[str], name: str) -> bool:
    t = (ctype or "").split(";", 1)[0].strip().lower() or (mimetypes.guess_type(name)[0] or "")
    return t in INLINE_TYPES


def _days(backend: Any, reader: Any, items: Sequence[Candidate]) -> list[Candidate]:
    """``items`` with each mail attachment's day, parent email subject, and sender read from
    its message (one indexed read of the page's allowed messages by their handles); values
    that cannot be read stay empty, and are logged."""
    from dataclasses import replace
    wanted = sorted({c.handle.split("#attachment=", 1)[0] for c in items
                     if c.kind == MAIL and (c.at is None or (c.subject is None and c.sender is None))})
    if not wanted:
        return list(items)
    try:
        rows = _read_candidates_raw(backend, reader, DAYS_SQL, {"messages": wanted})
    except FinderUnavailable as exc:
        LOG.warning("file days not read: %s", exc.code)
        return list(items)
    meta: dict[str, tuple[Optional[str], Optional[str], Optional[str]]] = {}
    for r in rows:
        if not r or len(r) < 2:
            continue
        h = str(r[0])
        at_raw = r[1]
        at_val = at_raw.isoformat() if hasattr(at_raw, "isoformat") else (str(at_raw) if at_raw else None)
        subj_val = " ".join(str(r[2]).split()).strip()[:160] if len(r) > 2 and r[2] else None
        sender_val = " ".join(str(r[3]).split()).strip()[:120] if len(r) > 3 and r[3] else None
        meta[h] = (at_val, subj_val or None, sender_val or None)
    out: list[Candidate] = []
    for c in items:
        if c.kind != MAIL:
            out.append(c)
            continue
        found = meta.get(c.handle.split("#attachment=", 1)[0])
        if found is None:
            out.append(c)
            continue
        at_val, subj_val, sender_val = found
        out.append(replace(
            c,
            at=c.at if c.at is not None else at_val,
            subject=c.subject if c.subject is not None else subj_val,
            sender=c.sender if c.sender is not None else sender_val,
        ))
    return out


def held(backend: Any, cands: Sequence[Candidate]) -> dict[str, str]:
    """Whether each file's original is kept (``held``) or only the text it was read into
    (``text_only``: originals dropped for disk, 29,473 of 70,954 SharePoint PDFs on 11-21), read
    from the capture stores the file route opens them from; ``unknown`` when a store cannot be
    read (logged), never guessed. ``backend.file_held`` replaces it in tests."""
    given = getattr(backend, "file_held", None)
    if callable(given):
        return dict(given([c.handle for c in cands]))
    out = {c.handle: "unknown" for c in cands}
    mail_dir = getattr(backend, "mail_capture_dir", None)
    sp_dir = getattr(backend, "sharepoint_capture_dir", None)
    mails = [c for c in cands if c.kind == MAIL]
    files = [c for c in cands if c.kind == SHAREPOINT]
    try:
        if mails and mail_dir:
            from integrations import capture_mail as cm
            from pathlib import Path
            store = cm.MailCaptureStore.open_read_only(Path(mail_dir))
            try:
                for c in mails:
                    row = store.db.execute("SELECT content_sha256 FROM attachments WHERE "
                                           "l1_handle = ?", (c.handle,)).fetchone()
                    if row is not None and row["content_sha256"]:
                        out[c.handle] = "text_only" if store.original_dropped(
                            row["content_sha256"]) else "held"
            finally:
                getattr(store, "close", store.db.close)()
        if files and sp_dir:
            from integrations import capture_sharepoint as cs
            from integrations.live_source_guard import parse_handle
            from pathlib import Path
            from urllib.parse import unquote
            store = cs.SharePointCaptureStore.open_read_only(Path(sp_dir))
            try:
                for c in files:
                    (drive, item), version, _x = parse_handle(c.handle.split("#", 1)[0],
                                                              "sharepoint", 2)
                    row = store.current(unquote(drive), unquote(item))
                    if row is None or row.get("etag") != unquote(version):
                        continue   # changed since: the file route says so when opened
                    digest = row.get("content_sha256")
                    out[c.handle] = "held" if digest and not store.original_dropped(digest) \
                        else "text_only"
            finally:
                getattr(store, "close", store.db.close)()
    except Exception as exc:  # noqa: BLE001 - said per file as unknown, and logged
        LOG.warning("file originals not looked up: %s", type(exc).__name__)
    return out


def hit(c: Candidate, original: str = "unknown") -> m.FileHit:
    h = quote(c.handle, safe="")
    place = c.place if c.kind == SHAREPOINT else None
    if place and "/" in place:
        place = place.rsplit("/", 1)[0] or "/"
    if c.kind == MAIL:
        ctx_parts = [p for p in (c.subject, c.sender) if p]
        context = " · ".join(ctx_parts) if ctx_parts else None
    else:
        context = place
    return m.FileHit(
        handle=c.handle, name=c.name, kind=c.kind,
        system="SharePoint" if c.kind == SHAREPOINT else "Mail attachment",
        at=c.at, size=c.size, content_type=c.content_type, folder=place,
        subject=c.subject, sender=c.sender, to=list(c.to), context=context,
        viewable=_inline(c.content_type, c.name) and original != "text_only",
        original=original,
        open_url=f"/source?handle={h}", file_url=f"/api/files/original?handle={h}")


def _page(backend: Any, reader: Any, cands: Sequence[Candidate], start: int, limit: int,
          *, words: Sequence[str] = (), keep_order: bool = False) -> m.FileList:
    """One page of the documents in ``cands`` this reader may open, from document ``start``
    (``keep_order``: in the candidates' own order, else ``ranked``)."""
    docs = documents(cands)
    items: list[Candidate] = []
    failed_any = False
    i = start
    while i < len(docs) and len(items) < limit:
        batch, handles = [], []
        while i < len(docs) and len(handles) < CHUNK:
            batch.append(docs[i])
            handles.extend(c.handle for c in docs[i])
            i += 1
        allowed, failed = gate(backend, reader, handles)
        failed_any = failed_any or bool(failed)
        stop = None
        for n, doc in enumerate(batch):
            first = next((c for c in doc if c.handle in allowed), None)
            if first is None:
                continue
            if len(items) == limit:
                stop = n
                break
            items.append(first)
        if stop is not None:   # the page is full: the next one starts at the first not shown
            i -= len(batch) - stop
            break
    more = i < len(docs)
    total = None
    if not more and start == 0:
        total = len(items)
    items = _days(backend, reader, items)
    if not keep_order:
        items = ranked(items, words)
    kept = held(backend, items)
    return m.FileList(items=[hit(c, kept.get(c.handle, "unknown")) for c in items], total=total, more=more, next=str(i) if more else None,
                      status="partial" if failed_any else "ok",
                      why=("Some files could not be checked for your access just now, so "
                           "they are left out; try again in a minute.") if failed_any else None)


def _reader_mail_audiences(backend: Any, reader: Any) -> Optional[list[str]]:
    """Return this reader's specific ``mail:*`` audience keys when they hold per-mailbox
    mail scope (not ``mail:*`` wildcard), so short-code candidate queries don't exhaust
    ``SHORT_BRANCH_LIMIT`` on other employees' mailboxes before ``gate()`` runs."""
    if callable(getattr(backend, "file_candidates", None)):
        return None
    from . import served
    try:
        _door, _dsn, comms = served._door_for(backend, reader)
    except Exception as exc:  # noqa: BLE001 - fall back to unscoped query + authoritative gate
        LOG.debug("file_finder: mail audiences unavailable (%s)", type(exc).__name__)
        return None
    raw = (comms or {}).get("plx.reader_audience") if isinstance(comms, dict) else None
    if not raw:
        return None
    try:
        auds = json.loads(raw) if isinstance(raw, str) else list(raw)
    except Exception as exc:  # noqa: BLE001
        LOG.debug("file_finder: plx.reader_audience parse failed (%s)", type(exc).__name__)
        return None
    mail_auds = sorted({str(a) for a in auds if isinstance(a, str) and a.startswith("mail:")})
    if not mail_auds or "mail:*" in mail_auds:
        return None
    return mail_auds


PRE_DATE_LIMIT = 200    # undated mail attachments dated via biz.emails before search ranking


def _explicit_extensions(raw_query: str) -> set[str]:
    """Lower-case extensions the user explicitly typed with a leading dot (e.g. ``.log``)."""
    return {m.group(1).lower() for m in re.finditer(r"(?:^|\s)\.([a-z0-9]{1,12})\b", raw_query or "", re.I)}


_INTERNAL_CI_FOLDER_RE = re.compile(
    r"(?:^|/)plx mission control(?:/|$)|(?:^|/)prj-ci-[a-z0-9_-]+(?:/|$)", re.I,
)


def _is_internal_ci_artifact(name: str, path: Optional[str]) -> bool:
    """Exclude internal ``/PLX Mission Control/`` dev/CI artifacts (e.g. ``PRJ-CI-V2-...``)
    from business file search results."""
    if path:
        norm = str(path).replace("\\", "/")
        if _INTERNAL_CI_FOLDER_RE.search(norm):
            return True
    return bool(_INTERNAL_CI_FOLDER_RE.search(str(name or "").replace("\\", "/")))


def _extension(c: Candidate) -> str:
    base = c.name.rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[-1].lower() if "." in base.strip(".") else ""


def _layout_sql(pg: Any) -> str:
    from operating import mail_layout
    return mail_layout.DIGESTS_SQL if pg is None or mail_layout.ready(pg) else \
        "SELECT NULL, NULL, NULL, NULL, NULL, NULL WHERE false"


def _layout_handles(backend: Any, reader: Any, cands: Sequence[Candidate]) -> set[str]:
    """The mail candidates that are inline copies of bytes the model read as a picture of a
    mail's layout (``operating.mail_layout.match``: a copy attached on purpose stays listed).
    ``backend.file_layout`` (the layout digests) replaces the read in tests. A read that fails
    hides nothing: logged, and every candidate stays listed."""
    from operating import mail_layout
    mail = [c for c in cands if c.kind == MAIL and c.digest]
    digests = sorted({c.digest for c in mail})
    if not digests:
        return set()
    given = getattr(backend, "file_layout", None)
    if callable(given):
        chosen = set(given(digests))
        return {c.handle for c in mail if c.digest in chosen}
    if callable(getattr(backend, "file_candidates", None)):
        return set()   # a test's candidates with no layout given: nothing is a layout picture
    try:
        rows = _read_candidates_raw(backend, reader, _layout_sql, {"d": digests})
    except FinderUnavailable as exc:
        LOG.warning("mail layout pictures not read (%s): none left out of this list", exc.code)
        return set()
    return set(mail_layout.match([r for r in rows if r and r[0]], [c.handle for c in mail]))


def _is_business_candidate(c: Candidate, explicit_exts: set[str]) -> bool:
    """Exclude build/config/code/log/instrument/personal/screenshot/CI/UUID-image artifacts
    from ``/api/files`` search unless the user explicitly asked for that file extension."""
    from operating import record_evidence as rev
    path = c.place if c.kind == SHAREPOINT else None
    if _is_internal_ci_artifact(c.name, path):
        return False
    base = c.name.rsplit("/", 1)[-1]
    ext = base.rsplit(".", 1)[-1].lower() if "." in base.strip(".") else ""
    if ext and ext in explicit_exts:
        return True
    return not (rev.is_system_artifact(c.name, path) or rev.is_non_business_artifact(c.name, path))


def _hydrate_search_dates(backend: Any, reader: Any, cands: Sequence[Candidate],
                          words: Sequence[str]) -> list[Candidate]:
    """Populate ``received_at`` (plus subject/sender) from ``biz.emails`` for the top undated
    mail attachments before ranking, so newest emailed COAs/SDSs are ordered properly by date
    beside SharePoint files instead of trailing behind old dated SharePoint files."""
    undated = [c for c in cands if c.kind == MAIL and c.at is None]
    if not undated:
        return list(cands)
    ordered = sorted(undated, key=lambda c: (match_tier(c, words), -(c.ver or 0),
                                             len(c.name), c.name.lower(), c.handle))
    picked: list[Candidate] = []
    seen_msgs: set[str] = set()
    for c in ordered:
        msg_h = c.handle.split("#attachment=", 1)[0]
        if msg_h not in seen_msgs:
            if len(seen_msgs) >= PRE_DATE_LIMIT:
                break
            seen_msgs.add(msg_h)
        picked.append(c)
    hydrated = {c.handle: c for c in _days(backend, reader, picked)}
    return [hydrated.get(c.handle, c) for c in cands]


def search(backend: Any, reader: Any, q: str, cursor: str = "", limit: int = 25) -> m.FileList:
    """The files this reader may open whose name holds every word of ``q`` (see the module)."""
    ws = words_of(q)
    if not ws or not any(len(w) >= MIN_WORD for w in ws):
        return m.FileList(items=[], total=None, more=False, next=None, status="invalid",
                          why=f"Type a word of at least {MIN_WORD} letters to find files.")
    start = _cursor(cursor)
    limit = max(1, min(PAGE_MOST, int(limit)))
    params: dict[str, Any] = {f"w{i}": _like(w) for i, w in enumerate(ws)}
    for i, w in enumerate(ws):
        if len(w) < 3:
            params[f"t{i}"] = w
    mail_auds = _reader_mail_audiences(backend, reader) if all(len(w) < 3 for w in ws) else None
    if mail_auds:
        params["mail_auds"] = mail_auds
        sql = candidates_sql_for(ws, scoped_mail=True)
        cache_key: tuple = ("q", tuple(ws), tuple(mail_auds))
    else:
        sql = candidates_sql_for(ws)
        cache_key = ("q", tuple(ws))
    explicit_exts = _explicit_extensions(q)
    cands = [c for c in _candidates(backend, reader, cache_key, sql, params)
             if _is_business_candidate(c, explicit_exts)]
    # a signature logo or social icon is not a file anyone sent: listed only when its
    # extension was typed (as a system file is)
    layout = _layout_handles(backend, reader, cands)
    cands = [c for c in cands if c.handle not in layout or _extension(c) in explicit_exts]
    cands = _hydrate_search_dates(backend, reader, cands, ws)
    page = _page(backend, reader, ranked(cands, ws), start, limit, words=ws)
    return page.model_copy(update={"items": _with_links(backend, reader, page.items)})


_MIRROR_LOG_RE = re.compile(
    r"(?:^|[/_-])(?:po_gold_mirror|po_mirror|so_mirror|gold_etl|sync_log|mirror)[^/]*\.log$",
    re.IGNORECASE,
)


def _is_internal_mirror_log(c: Candidate) -> bool:
    """True for internal mirror/ETL ``.log`` dumps (e.g. ``po_gold_mirror_*.log``) that
    must never pollute a record's files panel or its unconfirmed file count."""
    name = (c.name or "").strip().lower()
    if not name.endswith(".log"):
        return False
    place = (c.place or "").replace("\\", "/").lower()
    if "/tmp/sync_logs" in place or "/sync_logs" in place or "/plx-customer-portal/" in place:
        return True
    return bool(_MIRROR_LOG_RE.search(name))


def for_record(backend: Any, reader: Any, record: str, cursor: str = "", limit: int = 25
               ) -> m.FileList:
    """The files that are the record ``record``'s (its handle or object id) evidence, this
    reader may open (``operating.record_evidence``: a firm link, or a mention with a second
    fact). Internal mirror ``.log`` dumps are excluded before judging; a file that only
    mentions it, or another system file, is not listed: the page says how many."""
    start = _cursor(cursor)
    limit = max(1, min(PAGE_MOST, int(limit)))
    from operating.page_reads import RESOLVABLE
    by_oid = "://" not in (record or "")
    raw_cands = _candidates(backend, reader, ("record", record),
                            _record_sql_for(by_oid, getattr(backend, "dsn", None) or id(backend)),
                            {"record": record, "views": sorted(RESOLVABLE)})
    cands = [c for c in raw_cands if not _is_internal_mirror_log(c)]
    verdicts = _evidence(backend, reader, record, cands)
    kept = [c for c in cands if (verdicts.get(c.handle) or {}).get("shown") == "evidence"]
    page = _page(backend, reader, kept, start, limit)
    page = page.model_copy(update={"items": _with_links(backend, reader, page.items)})
    # counted only among the files this reader may open: a count never tells of a file
    # its reader could not see
    others = sorted({c.handle for c in cands
                     if (verdicts.get(c.handle) or {}).get("shown") != "evidence"})
    unconfirmed = len(gate(backend, reader, others)[0]) if others and start == 0 else 0
    if unconfirmed:
        said = ("1 more file mentions it but nothing else ties it to this record (or it is "
                "a system file or a picture of a mail's signature): not listed" if unconfirmed == 1
                else f"{unconfirmed} more files mention it but nothing else ties them to this "
                "record (or they are system files or pictures of a mail's signature): not listed")
        page.why = f"{page.why} {said}." if page.why else f"{said}."
    return page


def _evidence(backend: Any, reader: Any, record: str, cands: Sequence[Candidate]
              ) -> dict[str, dict[str, Any]]:
    """Each candidate's verdict about the record (``record_evidence.assess``), read on the
    reader's store; ``backend.file_evidence`` replaces it in tests. Unreadable: no verdict,
    so nothing is listed as the record's (said as unavailable, never as none)."""
    given = getattr(backend, "file_evidence", None)
    if callable(given):
        return given(record, [c.handle for c in cands])
    if not cands:
        return {}
    from operating import record_evidence
    from operating.page_reads import pool_for
    from operating.pg.pool import PoolTimeout
    from . import served
    try:
        _door, dsn, _comms = served._door_for(backend, reader)
    except served.Unavailable as exc:
        raise FinderUnavailable(exc.code) from None
    try:
        with pool_for(dsn).connection() as pg:
            with pg.transaction():
                pg.execute("SET TRANSACTION READ ONLY")
                root = record_evidence.root_of_row(pg, record)
                if root is None:
                    return {}
                got = record_evidence.assess(pg, root, [{"citation": c.handle}
                                                        for c in {c.handle: c for c in cands}.values()])
    except PoolTimeout:
        raise FinderUnavailable("busy") from None
    except Exception as exc:  # noqa: BLE001 - said to the reader as unavailable, and logged
        LOG.warning("file evidence not read: %s", type(exc).__name__)
        raise FinderUnavailable("unavailable") from None
    return {h: v.as_dict() for h, v in got.items()}


# ---- the documents a record went out or came in as ----------------------------------------------

# Every mail attachment whose captured text holds the record's number as one phrase (the search
# index's chunks of kind ``attachment``; a page of an attachment is cited ``<attachment>&page=<n>``,
# ``ontology_tools_evidence.covered_pages``), with its message's day, subject, sender and
# recipients. A file whose text also holds one of the record's ``also`` values comes first, then
# the earliest sent (the original send before its forwards). Candidates only: each goes through
# the gate before it is shown.
CARRYING_SQL = (
    "WITH raw AS MATERIALIZED ("
    " SELECT c.source_handle, c.kind, c.tsv"
    " FROM search.chunks c"
    " WHERE c.tsv @@ phraseto_tsquery('simple', %(number)s)"
    "), hits AS ("
    " SELECT regexp_replace(r.source_handle, '(#attachment=[^#]*)&page=[0-9]+$', '\\1') AS h,"
    "        bool_or(EXISTS (SELECT 1 FROM unnest(%(also)s::text[]) w"
    "                        WHERE r.tsv @@ phraseto_tsquery('simple', w))) AS also"
    " FROM raw r"
    " WHERE r.kind = 'attachment'"
    " GROUP BY 1) "
    f"SELECT '{MAIL}' AS kind, a.handle, a.name, a.content_type, a.size, "
    "COALESCE(e.sent_at, e.received_at) AS at, a.mailbox AS place, "
    "NULLIF(split_part(a.handle, 'sha256=', 2), '') AS digest, e.subject, e.sender, a.ver, "
    "e.to_addresses "
    "FROM hits JOIN biz.attachments a ON a.handle = hits.h "
    "LEFT JOIN biz.emails e ON e.handle = split_part(a.handle, '#attachment=', 1) "
    "ORDER BY hits.also DESC, COALESCE(e.sent_at, e.received_at) ASC NULLS LAST, a.handle")


def _record_number(backend: Any, reader: Any, record: str) -> Optional[dict[str, Any]]:
    """The record's number, its ``also`` values and its copy's date, read through the reader's
    own door from the view that defines it (``original_documents.record_number``): None when
    the reader may not read it or no document view holds it. ``backend.document_number``
    replaces it in tests."""
    given = getattr(backend, "document_number", None)
    if callable(given):
        return given(reader, record)
    from operating import call_limits
    from operating.ontology_tools_sql import Busy, Door, ToolError, scoped_read
    from operating.page_reads import pool_for
    from operating.pg import business_views as bv, sql_views
    from operating.pg.pool import PoolTimeout
    from . import original_documents as od
    from . import served, standby_reads
    try:
        door, dsn, _comms = served._door_for(backend, reader)
    except served.Unavailable as exc:
        raise FinderUnavailable(exc.code) from None
    views = od.document_views()
    schema = sql_views.page_schema(bv.SCHEMA)
    decided = getattr(door, "decided", None)
    stamp = decided.get("stamp") if isinstance(decided, dict) else None
    target = standby_reads.read_dsn(dsn, min_door_stamp=stamp if isinstance(stamp, int) else None) or dsn

    def _run(conn_dsn: str) -> Optional[dict[str, Any]]:
        # Use a fresh Door over the held grant and ``as_role=True`` (``plx_page_reader``, which
        # holds SELECT on ``biz_page.*``; ``plx_api`` itself does not).
        with pool_for(conn_dsn).connection() as pg:
            return scoped_read(pg, Door(door.grant),
                               lambda c: od.record_number(c, schema, record, views),
                               0.0, person=True, as_role=True, lock_ms=200,
                               raw=True)   # the build stamp: ``view_state``

    try:
        if target != dsn:
            try:
                return _run(target)
            except (PoolTimeout, Busy, ToolError, Exception) as exc:
                if isinstance(exc, ToolError) and not isinstance(exc, Busy) \
                        and exc.code not in ("unavailable", "not_ready", "timeout"):
                    raise
                standby_reads.mark_failed(target)
        for attempt in range(2):
            try:
                return _run(dsn)
            except Busy:
                if attempt == 1 or call_limits.cancelled():
                    raise
                time.sleep(0.15)
    except PoolTimeout:
        raise FinderUnavailable("busy") from None
    except Busy:
        raise FinderUnavailable("busy") from None
    except Exception as exc:  # noqa: BLE001 - said to the reader as unavailable, and logged
        LOG.warning("record number not read: %s", type(exc).__name__)
        raise FinderUnavailable("unavailable") from None


def for_document(backend: Any, reader: Any, record: str, cursor: str = "", limit: int = 25
                 ) -> m.FileList:
    """The files the record ``record`` (its handle) went out or came in as, this reader may
    open: mail attachments whose text holds its number (``CARRYING_SQL``), each with its link
    into Outlook through the reader's own copy where they hold one. ``searched_for``: the
    number; ``as_of``: when the copy of the record read here was last built."""
    start = _cursor(cursor)
    limit = max(1, min(PAGE_MOST, int(limit)))
    got = _record_number(backend, reader, record)
    if not got or not got.get("number"):
        return m.FileList(items=[], total=0)
    rows = _read_candidates_raw(backend, reader, CARRYING_SQL,
                                {"number": got["number"], "also": list(got.get("also") or ())})
    cands = []
    for r in rows:
        c = _row(r[:11])
        to = tuple(str(x) for x in (r[11] or ()) if x) if len(r) > 11 else ()
        cands.append(Candidate(c.kind, c.handle, c.name, c.content_type, c.size, c.at, c.place,
                               c.digest, subject=c.subject, sender=c.sender, ver=c.ver, to=to))
    page = _page(backend, reader, cands, start, limit, keep_order=True)
    items = _with_links(backend, reader, page.items)
    return page.model_copy(update={"items": items, "searched_for": got["number"],
                                   "as_of": got.get("as_of")})


def _with_links(backend: Any, reader: Any, items: Sequence[m.FileHit]) -> list[m.FileHit]:
    """``items`` with each file's place in its own system, for this reader (the one resolver,
    ``source_links``): a mail attachment's message in Outlook through the reader's own copy
    only, a SharePoint file where its permissions name the reader. None where it would not
    open for them (the file still opens here). 12-16: only the "went out as" list carried
    them, so a record's files and a search never offered Outlook or SharePoint."""
    if not items:
        return list(items)
    from .card_evidence import link_reader
    from .source_links import resolve_external_links_batch
    try:
        links = resolve_external_links_batch(
            [{"handle": f.handle} for f in items],
            state_dir=getattr(backend, "state_dir", None), reader=link_reader(backend, reader))
    except Exception as exc:  # noqa: BLE001 - the files are still listed; said in the log
        LOG.warning("file links not resolved: %s", type(exc).__name__)
        return list(items)
    return [f.model_copy(update={"external_url": links[f.handle][0],
                                 "external_label": links[f.handle][1]})
            if f.handle in links else f for f in items]


def _cursor(cursor: str) -> int:
    if not cursor:
        return 0
    if not cursor.isdigit() or len(cursor) > 9:
        raise ValueError("invalid_cursor")
    return int(cursor)


# ---- the file itself ----------------------------------------------------------------------------

@dataclass(frozen=True)
class Original:
    name: str
    content: bytes
    media_type: str
    inline: bool


def original(backend: Any, reader: Any, handle: str) -> Original:
    """The original bytes of a mail attachment or SharePoint file this reader's host opens now.
    ``LookupError("not_found")``: not one they may open (or no such file); ``LookupError(
    "original_not_held")``: they may open it but only its text was kept (the source page shows
    the text). Any other handle is refused (``ValueError``)."""
    if handle.startswith("graph-mail://") and "#attachment=" in handle:
        got = backend._pw_mail_attachment(reader, handle)
        if got is None:
            raise LookupError("not_found")
        name, data, _text = got
        if data is None:
            raise LookupError("original_not_held")
    elif handle.startswith("sharepoint://"):
        got = backend._pw_doc_bytes(reader, handle)
        if got is None:
            # opened but changed since, or only its text was kept: the text route says which
            text = backend._pw_doc_text(reader, handle)
            raise LookupError("original_not_held" if text is not None else "not_found")
        name, data = got[0], got[1]
    else:
        raise ValueError("unsupported")
    guessed = (mimetypes.guess_type(name)[0] or "application/octet-stream").lower()
    inline = guessed in INLINE_TYPES
    return Original(name=name, content=data,
                    media_type=guessed if inline else "application/octet-stream", inline=inline)
