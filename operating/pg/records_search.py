"""``plx.search``'s records leg: the structured records of every system (``records``, the
generic door table ``generic_records`` builds) found by their label words, so a question
naming a customer, an item, an order or a task number finds it like a mail or a file.

One fixed statement over the reader's guarded ``records`` view (DOOR v2: the reader's held
access classes, ``ai_ok`` in the AI's schema, no excluded person's record), run through
``plx.sql``'s own door (``SqlTool.records_search``): the permission predicate is the view's,
inside the statement. Every word must be in the label (``ILIKE``, the trigram index on
``records.label``); the label that is exactly the query first, then the newest record
date. ``since``/``until`` bound the record date.

A hit: citation = the record's handle (``plx.open`` reads it through ``plx.read``), kind
``record``, title = its label, date = its record date, snippet = its type, system and id;
every text field an untrusted-text envelope citing the record."""
from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

SOURCE = "records"
KIND = "record"
MAX_TERMS = 8
_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_CURSOR = re.compile(r"^r1:([0-9]{1,5})$")
# the deepest match a cursor pages to (was 1,000); past it the search says it stopped
# (``depth_said``, reason "depth_cap"): narrower words or dates reach the rest
MAX_OFFSET = 10000
COLS = ("handle", "type", "system", "record_id", "label", "record_date")

# Non-ERP full-text chunk kinds already maintained in ``search.chunks`` with GIN ``tsv``
# (Mission Control tasks, SharePoint list items/receipts/invoices, calendar meetings,
# Planner tasks & record text, Portal text, Business Central text, and map-stage docs).
# Every candidate object_id/handle from ``search.chunks`` is ALWAYS re-gated back through
# the reader's guarded view (``records``, ``meetings``, ``attachments``, or
# ``sharepoint_files``) inside Door/comms settings before any row or snippet is returned.
CHUNK_KINDS = (
    "mc_task",
    "list_item",
    "meeting",
    "record_text",
    "portal_text",
    "bc_text",
    "map_stage",
)
SHAREPOINT_LIST_KINDS = ("list_item",)
SHAREPOINT_LIST_TYPES = ("SharePointListItem", "ExpenseReceipt", "VendorInvoiceEntry")
CHUNK_CAP = 80
CHUNK_EXTRA = 5
CHUNK_SNIPPET_CHARS = 500
CHUNK_MATCH_LABEL: dict[str, str] = {
    "mc_task": "every word, in Mission Control task",
    "list_item": "every word, in SharePoint list item",
    "meeting": "every word, in meeting",
    "record_text": "every word, in record text",
    "portal_text": "every word, in Portal record text",
    "bc_text": "every word, in Business Central record text",
    "map_stage": "every word, in document",
}


class SearchInputError(ValueError):
    pass


def terms(query: Any) -> list[str]:
    """The query's words to match in the label (module doc), or SearchInputError."""
    got = _WORD.findall(query if isinstance(query, str) else "")
    if not got:
        raise SearchInputError("the query has no word to search for")
    return got[:MAX_TERMS]


def _like(word: str) -> str:
    return "%" + re.sub(r"([\\%_])", r"\\\1", word) + "%"


def read_cursor(text: Any) -> int:
    m = _CURSOR.match(text) if isinstance(text, str) else None
    if not m or int(m.group(1)) > MAX_OFFSET:
        raise SearchInputError("not a cursor of this search")
    return int(m.group(1))


def day(value: Any) -> str | None:
    """A ``since``/``until`` as the record date's own YYYY-MM-DD text."""
    if value is None:
        return None
    if not isinstance(value, str) or not re.match(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise SearchInputError("since/until must be a date (YYYY-MM-DD)")
    return value[:10]


# A word the label's trigram index can find (``records.label`` gin_trgm_ops): 3 letters
# or more; a shorter one is only checked on the rows the others found.
INDEXED_LETTERS = 3
# The labels read for candidates (``candidates_sql``): at least this many, and PER_ROW per
# row a page needs, so a reader shown a quarter of the matches still fills it from them.
CANDIDATES = 1000
PER_ROW = 4


def indexed(words: Sequence[str]) -> list[int]:
    """The positions of ``words`` the label index finds (``INDEXED_LETTERS``)."""
    return [i for i, w in enumerate(words) if len(w) >= INDEXED_LETTERS]


def order_sql(label: str = "label", day: str = "record_date", handle: str = "handle") -> str:
    """The one order of every hit: the label that is exactly the query first, then the
    newest record date, then the handle (the candidates' and the hits' own)."""
    return f"lower({label}) = lower(%(q)s) DESC, {day} DESC NULLS LAST, {handle}"


# The candidates read the store's own table, which holds only the date the build wrote; the
# declared day of a record built before the declarations is in ``<biz>.record_dates`` (the
# guarded view shows ``COALESCE(day, record_date)``): the candidates read the same day, or a
# since/until search (and the newest-first cut of the candidates) would miss those records.
DAY = "COALESCE(d.day, r.record_date)"


def dated_from(biz: str) -> str:
    return (f"{biz}.records r LEFT JOIN {biz}.record_dates d ON d.type = r.type AND "
            "d.rid = r.rid AND d.ver = r.ver")


def candidates(off: int, k: int) -> int:
    return max(CANDIDATES, PER_ROW * (off + k))


def candidates_sql(positions: Sequence[int], *, biz: str, since: bool, until: bool,
                   whole: bool = False) -> str:
    """The handles of the records whose label holds the words at ``positions`` (each found
    by the label index), in the hits' order, at most ``%(cap)s``: read from the store's own
    table, never shown (``SqlTool.records_search`` reads the hits through the reader's
    guarded view by these handles). Why: the guarded view is a security barrier and ILIKE
    is not leakproof, so a label match through it was never pushed to the index: every
    search planned a scan of all records and was refused as too broad (live: "Azelis",
    "Univar" found nothing)."""
    if not positions:
        raise SearchInputError("no word the label index finds")
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", biz):
        raise SearchInputError("not a schema name")
    where = [f"r.label ILIKE %(w{i})s ESCAPE '\\'" for i in positions]
    if whole:   # each word also whole (``whole``: the patterns ``r0..``)
        where += [f"lower(r.label) ~ %(r{i})s" for i in positions]
    if since:
        where.append(f"{DAY} >= %(since)s")
    if until:
        where.append(f"{DAY} <= %(until)s")
    return (f"SELECT r.handle FROM {dated_from(biz)} WHERE " + " AND ".join(where)
            + " AND r.handle IS NOT NULL ORDER BY " + order_sql("r.label", DAY, "r.handle")
            + " LIMIT %(cap)s")


def search_sql(n_words: int, *, since: bool, until: bool, among: bool = False) -> str:
    """The statement (``records`` resolves to the reader's guarded view through the
    session's search path); parameters ``w0..``, ``q``, ``since``, ``until``, ``k``,
    ``off`` and, ``among``: ``hs``, the candidates' handles (``candidates_sql``; equality
    on the handle is leakproof, so the view reads them by its handle index)."""
    if n_words < 1:
        raise SearchInputError("the query has no word to search for")
    where = [f"label ILIKE %(w{i})s ESCAPE '\\'" for i in range(n_words)]
    if among:
        where.insert(0, "handle = ANY(%(hs)s::text[])")
    if since:
        where.append("record_date >= %(since)s")
    if until:
        where.append("record_date <= %(until)s")
    return (f"SELECT {', '.join(COLS)} FROM records WHERE " + " AND ".join(where)
            + " ORDER BY " + order_sql() + " LIMIT %(k)s OFFSET %(off)s")


# A record whose label is spelled close to the whole query (``close_candidates_sql``):
# pg_trgm similarity at least this ("Federated Coop Alberni" finds "Federated
# Co-operatives Ltd. Alberni", 0.54); at most CLOSE_CAP candidates read.
CLOSE_SIMILARITY = 0.4
CLOSE_CAP = 200
CLOSE_MIN_LETTERS = 4


def close_candidates_sql(*, biz: str, trgm: str, since: bool, until: bool) -> str:
    """The handles of the records whose label is spelled close to the whole query ``q``
    (pg_trgm ``%``, its threshold set by the caller's transaction to ``CLOSE_SIMILARITY``;
    the label's trigram index), closest first, at most ``%(cap)s``: read from the store's
    own table like ``candidates_sql``, never shown (the hits are read through the reader's
    guarded view by these handles, ``among_sql``). ``trgm``: the schema pg_trgm is
    installed in."""
    if not (re.fullmatch(r"[a-z_][a-z0-9_]*", biz) and re.fullmatch(r"[a-z_][a-z0-9_]*", trgm)):
        raise SearchInputError("not a schema name")
    where = [f"r.label OPERATOR({trgm}.%%) %(q)s", "r.handle IS NOT NULL"]
    if since:
        where.append(f"{DAY} >= %(since)s")
    if until:
        where.append(f"{DAY} <= %(until)s")
    return (f"SELECT r.handle FROM {dated_from(biz)} WHERE " + " AND ".join(where)
            + f" ORDER BY {trgm}.similarity(r.label, %(q)s) DESC, r.handle LIMIT %(cap)s")


# A record whose label holds every word of the query by its stem (English stemming, the
# small words dropped: "calibrating the pH meter" finds "pH meter calibration"): the
# stems of 3 letters or more found by the label's trigram index, every stem then checked
# on the label's own English words (``stem_candidates_sql``).
STEM_MIN_LETTERS = 3
# A word of the query with this many digits names a record ("purchase order 5626" for
# "PO#5626"): few labels hold every word, the labels holding every such word are added.
IDENT_MIN_DIGITS = 3


def numbers(words: Sequence[str]) -> list[str]:
    """The words of the query that name a record by number (``IDENT_MIN_DIGITS``)."""
    return [w for w in words if sum(ch.isdigit() for ch in w) >= IDENT_MIN_DIGITS]


def stems(tsquery: Any) -> list[str]:
    """The ILIKE patterns of the stems (``plainto_tsquery('english', q)``'s text) the label
    index finds: a Porter stem is the word's start but for a final y made i ("happi")."""
    got = re.findall(r"'((?:[^']|'')+)'", tsquery if isinstance(tsquery, str) else "")
    out = []
    for stem in got[:MAX_TERMS]:
        stem = stem.replace("''", "'")
        stem = stem[:-1] if stem.endswith("i") and len(stem) > STEM_MIN_LETTERS else stem
        if len(stem) >= STEM_MIN_LETTERS:
            out.append(_like(stem))
    return out


TYPE_GROUPS = 3


def lexemes(tsquery: Any) -> set[str]:
    """The lexemes of a ``plainto_tsquery('english', ...)`` text."""
    return {m.replace("''", "'") for m in re.findall(
        r"'((?:[^']|'')+)'", tsquery if isinstance(tsquery, str) else "")}


def named_types(type_stems: Sequence[Sequence[Any]], word_stems: Mapping[str, set]
                ) -> list[tuple[list[str], list[str]]]:
    """The record types the query names by the stems of their plain name ("assembly
    orders for tubes": AssemblyOrder's "assembly order"), the types sharing a name
    together, the longest names first, at most ``TYPE_GROUPS``; each with the query's other
    words (those not of its name), never empty: (types, words)."""
    held = set().union(*word_stems.values()) if word_stems else set()
    groups: dict[frozenset, list[str]] = {}
    for rtype, stems_ in type_stems:
        name = frozenset(stems_)
        if name and name <= held:
            groups.setdefault(name, []).append(str(rtype))
    out = []
    for name, types in sorted(groups.items(), key=lambda g: (-len(g[0]), sorted(g[0]))):
        rest = [w for w, st in word_stems.items() if st and not st <= name]
        if rest:
            out.append((sorted(types), rest))
    return out[:TYPE_GROUPS]


SMALL_WORDS = frozenset(
    "the and for from with that this into onto over about what when where which who whom "
    "our your their them they its was were are has have had not any all".split())


def whole(word: str) -> str:
    """A case-blind POSIX pattern for ``word`` standing whole in a label: a number not
    inside a longer number ("1030" in "ORDER #1030", "PO1030", not "10300022"), a code
    not inside a longer code."""
    edge = "0-9" if word.isdigit() else "0-9a-z"
    return f"(^|[^{edge}]){re.escape(word.lower())}([^{edge}]|$)"


def by_number(rows: Sequence[Sequence[Any]], idents: Sequence[str],
              words: Sequence[str]) -> list[Any]:
    """``rows`` (``hits``' shape) whose label holds every number word of ``idents`` whole
    (not inside a longer number or code: "1030" is not in "10300022"), the ones whose
    type or label holds more of the query's other words first, else in their order."""
    want = {w.lower() for w in idents}
    rest = [w.lower()[:4] for w in words if w not in idents and len(w) >= INDEXED_LETTERS
            and w.lower() not in SMALL_WORDS]
    kept = []
    for row in rows:
        label = str(row[4] or "")
        runs = {x.lower() for x in re.findall(r"[0-9]+|[^\W\d_]+", label)}
        runs |= {x.lower() for x in _WORD.findall(label)}
        if want <= runs:
            text = f"{row[1]} {label}".lower()
            kept.append((-sum(w in text for w in rest), len(kept), row))
    return [row for *_, row in sorted(kept, key=lambda k: k[:2])]


def stem_candidates_sql(n_stems: int, *, biz: str, since: bool, until: bool,
                        typed: bool = False) -> str:
    """The handles of the records whose label holds every stem of ``%(stq)s`` (the
    query's ``plainto_tsquery('english', ...)``), the patterns ``s0..`` (``stems``) by the
    label index first, in the hits' order, at most ``%(cap)s``: read from the store's own
    table like ``candidates_sql``, never shown (the hits are read through the reader's
    guarded view by these handles, ``among_sql``)."""
    if n_stems < 1:
        raise SearchInputError("no stem the label index finds")
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", biz):
        raise SearchInputError("not a schema name")
    where = [f"r.label ILIKE %(s{i})s ESCAPE '\\'" for i in range(n_stems)]
    where += ["to_tsvector('english'::regconfig, r.label) @@ %(stq)s::tsquery",
              "r.handle IS NOT NULL"]
    if typed:   # only records of the types ``%(types)s`` (``named_types``)
        where.append("r.type = ANY(%(types)s::text[])")
    if since:
        where.append(f"{DAY} >= %(since)s")
    if until:
        where.append(f"{DAY} <= %(until)s")
    return (f"SELECT r.handle FROM {dated_from(biz)} WHERE " + " AND ".join(where)
            + " ORDER BY " + order_sql("r.label", DAY, "r.handle") + " LIMIT %(cap)s")


def among_sql(*, since: bool, until: bool) -> str:
    """The reader's guarded ``records`` rows among the handles ``hs``, in their order
    (``close_candidates_sql``), at most ``%(k)s``."""
    where = ["handle = ANY(%(hs)s::text[])"]
    if since:
        where.append("record_date >= %(since)s")
    if until:
        where.append("record_date <= %(until)s")
    return (f"SELECT {', '.join(COLS)} FROM records WHERE " + " AND ".join(where)
            + " ORDER BY array_position(%(hs)s::text[], handle), handle LIMIT %(k)s")


def among_ids_sql(*, since: bool, until: bool, with_withheld: bool = True) -> str:
    """The reader's guarded ``records`` rows among ``record_id`` candidates ``ids``, in
    their candidate order, at most ``%(k)s``. Equality on ``record_id`` is leakproof so
    PG pushes it into ``records_new_record_id_idx`` inside the security-barrier Door view."""
    cols = (*COLS, "withheld") if with_withheld else COLS
    where = ["record_id = ANY(%(ids)s::text[])"]
    if since:
        where.append("record_date >= %(since)s")
    if until:
        where.append("record_date <= %(until)s")
    return (f"SELECT {', '.join(cols)} FROM records WHERE " + " AND ".join(where)
            + " ORDER BY array_position(%(ids)s::text[], record_id), handle LIMIT %(k)s")


def chunk_candidates_sql(*, since: bool = False, until: bool = False) -> str:
    """Bounded lexical retrieval over ``search.chunks`` using the existing ``chunks_tsv_gin``
    and ``chunks_kind`` indexes (BitmapAnd + top-N heapsort; measured 71-475 ms on standby PG).
    Deterministic order (newest ``occurred_at`` first, then ``object_id``). Candidates are
    NEVER returned directly: every ``object_id`` / ``source_handle`` is re-gated through the
    reader's guarded view (``records``, ``meetings``, ``attachments``, or ``sharepoint_files``)."""
    where = [
        "c.kind = ANY(%(kinds)s::text[])",
        "c.markings = '{}'::text[]",
        "c.tsv @@ plainto_tsquery('english'::regconfig, %(q)s)",
    ]
    if since:
        where.append("(c.occurred_at IS NULL OR c.occurred_at >= %(since)s::timestamptz)")
    if until:
        where.append("(c.occurred_at IS NULL OR c.occurred_at < (%(until)s::date + 1)::timestamptz)")
    return (
        "SELECT c.object_id, c.kind, c.source_handle, c.title, c.occurred_at, "
        "left(c.body, 1200) "
        "FROM search.chunks c "
        "WHERE " + " AND ".join(where) + " "
        "ORDER BY c.occurred_at DESC NULLS LAST, c.object_id "
        "LIMIT %(cap)s"
    )


def meetings_by_handles_sql(guarded: str, *, since: bool, until: bool,
                            rel: str | None = None) -> str:
    """The reader's guarded meeting copies (one row per calendar copy: the handles are
    copies'; ``rel``: that view as the schema serves it now, ``comms_identity.copies_rel``,
    else its copies name) among candidate ``calendar-event://`` handles ``hs``, in candidate
    order, at most ``%(k)s``. Enforces the full ``meetings`` comms Door."""
    from operating.pg.comms_identity import door_rel
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", guarded):
        raise SearchInputError("not a schema name")
    where = ["handle = ANY(%(hs)s::text[])"]
    if since:
        where.append("start_date >= %(since)s::date")
    if until:
        where.append("start_date <= %(until)s::date")
    return (
        f"SELECT handle, subject, organizer, start_at, start_date "
        f"FROM {rel or door_rel(guarded, 'meetings')} WHERE " + " AND ".join(where)
        + " ORDER BY array_position(%(hs)s::text[], handle), handle LIMIT %(k)s"
    )


def typed_label_candidates_sql(positions: Sequence[int], *, biz: str, since: bool,
                               until: bool) -> str:
    """Label-indexed candidate handles restricted to ``r.type = ANY(%(types)s::text[])``
    (e.g., SharePoint List types for ``sources=['sharepoint']``)."""
    if not positions:
        raise SearchInputError("no word the label index finds")
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", biz):
        raise SearchInputError("not a schema name")
    where = ["r.type = ANY(%(types)s::text[])"] + [
        f"r.label ILIKE %(w{i})s ESCAPE '\\'" for i in positions
    ]
    if since:
        where.append(f"{DAY} >= %(since)s")
    if until:
        where.append(f"{DAY} <= %(until)s")
    return (f"SELECT r.handle FROM {dated_from(biz)} WHERE " + " AND ".join(where)
            + " AND r.handle IS NOT NULL ORDER BY " + order_sql("r.label", DAY, "r.handle")
            + " LIMIT %(cap)s")


def params(words: Sequence[str], query: str, *, since: str | None, until: str | None,
           k: int, off: int) -> dict[str, Any]:
    out: dict[str, Any] = {f"w{i}": _like(w) for i, w in enumerate(words)}
    out.update(q=query.strip(), since=since, until=until, k=k, off=off)
    return out


def _text(value: Any, citation: str, cut: int = 500) -> dict[str, Any]:
    text = str(value)
    out: dict[str, Any] = {"untrusted_text": text[:cut], "origin": {"citation": citation}}
    if len(text) > cut:
        out["truncated"] = True
    return out


def chunk_snippet(body: Any, words: Sequence[str], fallback: str, *, citation: str
                  ) -> dict[str, Any]:
    """Window of ``body`` around the first matched query word (whitespace folded); falls back
    to ``fallback`` when ``body`` is absent or empty."""
    if not isinstance(body, str) or not body.strip():
        return _text(fallback, citation)
    clean = " ".join(body.split())
    if not clean:
        return _text(fallback, citation)
    low = clean.lower()
    at = min((i for i in (low.find(w.lower()) for w in words if w) if i >= 0), default=0)
    start = max(0, at - CHUNK_SNIPPET_CHARS // 3)
    end = start + CHUNK_SNIPPET_CHARS
    window = clean[start:end]
    out: dict[str, Any] = {"untrusted_text": window, "origin": {"citation": citation}}
    if start > 0 or end < len(clean):
        out["truncated"] = True
    return out


def hits(rows: Sequence[Sequence[Any]]) -> list[dict[str, Any]]:
    """The statement's rows as ``plx.search`` hits (module doc)."""
    out = []
    for handle, rtype, system, record_id, label, record_date in rows:
        date = record_date if isinstance(record_date, str) and re.match(
            r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$", record_date) else None
        out.append({"citation": handle, "kind": KIND,
                    "title": _text(label, handle) if label else None,
                    "date": date,
                    "snippet": _text(f"{rtype} in {system}, id {record_id}", handle)})
    return out


def chunk_hits(rows: Sequence[Sequence[Any]], chunk_meta: Mapping[str, Mapping[str, Any]],
               words: Sequence[str]) -> list[dict[str, Any]]:
    """Guarded ``records`` rows found via ``search.chunks``, formatted as ``plx.search`` hits.
    Never quotes chunk body or title when the guarded row reports any ``withheld`` column,
    and fails closed (treats ``withheld`` as unknown/present) when a 6-column row omits it."""
    out = []
    for row in rows:
        handle, rtype, system, record_id, label, record_date = row[:6]
        withheld = row[6] if len(row) > 6 else ("unknown",)
        meta = chunk_meta.get(record_id) or {}
        kind = str(meta.get("kind") or "record_text")
        date = record_date if isinstance(record_date, str) and re.match(
            r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$", record_date) else None
        fallback = f"{rtype} in {system}, id {record_id}"
        safe_body = None if withheld else meta.get("body")
        title_val = label or (None if withheld else meta.get("title")) or fallback
        out.append({
            "citation": handle,
            "kind": KIND,
            "title": _text(title_val, handle) if title_val else None,
            "date": date,
            "snippet": chunk_snippet(safe_body, words, fallback, citation=handle),
            "match": CHUNK_MATCH_LABEL.get(kind, "every word, in record text"),
        })
    return out


def meeting_hits(rows: Sequence[Sequence[Any]], chunk_meta: Mapping[str, Mapping[str, Any]],
                 words: Sequence[str]) -> list[dict[str, Any]]:
    """Guarded ``meetings`` rows found via ``search.chunks`` (kind='meeting'), formatted as
    ``plx.search`` hits."""
    out = []
    for handle, subject, organizer, start_at, start_date in rows:
        meta = chunk_meta.get(handle) or {}
        date: str | None = None
        if hasattr(start_at, "isoformat"):
            import datetime as _dt
            at = start_at if start_at.tzinfo else start_at.replace(tzinfo=_dt.timezone.utc)
            date = at.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        elif start_date is not None:
            ds = start_date.isoformat() if hasattr(start_date, "isoformat") else str(start_date)
            if re.match(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$", ds):
                date = ds
        fallback = f"Meeting organized by {organizer}" if organizer else "Calendar meeting"
        out.append({
            "citation": handle,
            "kind": KIND,
            "title": _text(subject, handle) if subject else None,
            "date": date,
            "snippet": chunk_snippet(meta.get("body"), words, fallback, citation=handle),
            "match": CHUNK_MATCH_LABEL["meeting"],
        })
    return out


def searched(args: Mapping[str, Any], words: Sequence[str], *, capped: bool = False,
             source: str = SOURCE) -> dict[str, Any]:
    out: dict[str, Any] = {"sources": [source], "queries": [" ".join(words)[:200]]}
    for key in ("since", "until"):
        if args.get(key):
            out[key] = args[key]
    depth = depth_said(args.get("query"), capped=capped)
    if depth:
        out["depth"] = depth
    return out


def depth_said(query: Any, *, capped: bool) -> str | None:
    """Where a records search did not read every match, said (``searched.depth``): the
    words past ``MAX_TERMS`` (not searched) and, ``capped``, pages stopping at the
    ``MAX_OFFSET``-th match. None when it read everything it was asked for."""
    parts = []
    rest = _WORD.findall(query if isinstance(query, str) else "")[MAX_TERMS:]
    if rest:
        parts.append(f"records: only the first {MAX_TERMS} words were searched; not "
                     "searched: " + " ".join(rest))
    if capped:
        parts.append(f"records: pages stop at the {MAX_OFFSET:,}th match; more words or "
                     "since/until reach the rest")
    return "; ".join(parts)[:600] or None


__all__ = ["CHUNK_CAP", "CHUNK_EXTRA", "CHUNK_KINDS", "CHUNK_MATCH_LABEL", "CLOSE_CAP",
           "SHAREPOINT_LIST_KINDS", "SHAREPOINT_LIST_TYPES",
           "by_number", "CLOSE_SIMILARITY", "KIND", "SOURCE", "SearchInputError", "among_ids_sql",
           "among_sql", "candidates", "candidates_sql", "chunk_candidates_sql", "chunk_hits",
           "chunk_snippet", "depth_said", "close_candidates_sql", "day", "hits", "indexed",
           "meeting_hits", "meetings_by_handles_sql", "numbers", "whole", "params",
           "read_cursor", "search_sql", "searched", "stem_candidates_sql",
           "typed_label_candidates_sql", "lexemes", "named_types", "stems", "terms"]
