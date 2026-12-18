"""Search and open over the communications tables (ARCH-FINAL-1117 section 14): the simple
Ask's ``plx.search`` / ``plx.open`` for mail and Teams.

One ranked top-k statement per search: the reader's guarded views (``business_comms.
view_ddl``: unit held, Freightcom decided at build, the people exclusion, hidden ids, the
Teams history window) joined to the text index. With query words, a row whose own header (a
mail's subject and addresses, a message's subject and sender, a file's name and folder) holds
every word ranks first, then the rows matched in their text; newest first within each
(``tier``: the cursor carries it). The permission predicate is
the view's, inside the statement: no scan-then-gate and no item gate inside a row-limited
walk. The words match the header (the table's own ``words``: subject and addresses, GIN)
or the body (``ontology.chunk_words`` of the version's document text, GIN); the statement
walks each view's newest rows first, checking each row's own words (a common word fills
its page there), and reads the word index's whole match only for the rows past the walk
when the walk found too few (a rare word): ``search_sql``.
Party (an address, a domain, a customer or supplier) and dates are plain predicates on the
table (GIN over ``addresses`` / ``domains`` / ``customers`` / ``suppliers``).

``open`` reads one row through the same view by its handle and that version's document text
in the same statement: no visible row, no text. Marked text fields are never read (fail
closed: the row's own marks are in its unit; a field's are not)."""
from __future__ import annotations
from operating.crypto.comms import body_col as _body

import datetime as dt
import re
import zlib
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

from operating.pg.comms_identity import COPIES, TABLE_OF

# view -> (hit kind, its date column, the contract's source name)
VIEWS = {"emails": ("email", "received_at", "graph_mail"),
         "teams_messages": ("teams_message", "created_at", "teams"),
         "sharepoint_files": ("sharepoint_file", "modified_at", "sharepoint")}
# Searched only, never opened here (``business_comms.FILES``: its rows are admitted only
# inside a search statement, and each is re-gated by the item gate): a file is opened the
# old way, whose own gates decide it
SEARCH_ONLY = frozenset({"sharepoint_files"})
# a row's title and sender, per view (default: its subject and sender)
_TITLE = {"sharepoint_files": "coalesce(nullif(btrim(e.path), ''), e.name)"}
# a Teams message's sender column holds the poster's raw JSON ({display_name, id, kind}): a
# hit shows the poster's name (``author``, read from the view when the result is made: the
# chunk header in the store names only the kind, "Teams user", ``chunking/projection._role``)
_SENDER = {"sharepoint_files": "NULL::text", "teams_messages": "e.author"}
# a hit's snippet around its first matched word (was 1,200 cut again to 500 unsaid, and 240
# before that): said cut (``truncated``) whenever the text goes on past it, so the model
# knows to plx.open it; sized so a page of hits fits what the client shows of one result
# (``mcp_server_evidence.CLIENT_SHOWN_CHARS``; 12-04, that 48,000 -> 400,000: 800 -> 2,000)
SNIPPET_CHARS = 2000
MAX_TERMS = 16
_WORD = re.compile(r"[^\W_]+", re.UNICODE)


class SearchInputError(ValueError):
    pass


@dataclass(frozen=True)
class Party:
    kind: str            # "address" | "domain" | "record"
    value: Any           # the address, the domain, or the biz handles of the record


def terms(query: str) -> list[str]:
    """The query's words (the word index's own folding happens in ``words.tsquery``)."""
    got = _WORD.findall(query or "")
    if not got:
        raise SearchInputError("the query has no word to search for")
    return got[:MAX_TERMS]


def tsquery(query: str) -> str:
    """Every word of ``query`` (AND), as the word index's tokenizer cuts it."""
    import sqlite3
    from operating.pg import words
    try:
        return words.tsquery(" ".join('"' + t.replace('"', '""') + '"' for t in terms(query)))
    except sqlite3.OperationalError as exc:
        raise SearchInputError(f"the query cannot be searched: {exc}") from None


def stem_tsquery(stems: Any) -> str | None:
    """Every word of the query by its stem: ``plainto_tsquery('english', query)``'s text
    (small words dropped) as a prefix of each stem of 3 letters or more ("renov*" finds
    "renovation" and "renovating"; a Porter final i, "happi", made "happ*"), the shorter
    exactly; None when it holds no stem."""
    import sqlite3
    from operating.pg import words
    got = re.findall(r"'((?:[^']|'')+)'", stems if isinstance(stems, str) else "")
    terms_ = []
    for stem in got[:MAX_TERMS]:
        stem = stem.replace("''", "'")
        stem = stem[:-1] if stem.endswith("i") and len(stem) > 3 else stem
        quoted = '"' + stem.replace('"', '""') + '"'
        terms_.append(quoted + "*" if len(stem) >= 3 else quoted)
    if not terms_:
        return None
    try:
        return words.tsquery(" ".join(terms_))
    except sqlite3.OperationalError:
        return None


def instant(text: str | None, *, end: bool = False) -> dt.datetime | None:
    """A ``since`` / ``until`` bound: a day (``until``: the whole day) or an instant. A day
    is the company's day (``business_views.BUSINESS_TZ``), midnight to midnight there, never
    UTC's: "yesterday" asked in the evening is the day the people lived."""
    if text is None:
        return None
    try:
        if len(text) == 10:
            from zoneinfo import ZoneInfo
            from operating.pg.business_views import BUSINESS_TZ
            day = dt.date.fromisoformat(text)
            at = dt.datetime.combine(day + dt.timedelta(days=1 if end else 0), dt.time(),
                                     tzinfo=ZoneInfo(BUSINESS_TZ))
            return at
        got = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise SearchInputError(f"not a date: {text[:40]}") from None
    return got if got.tzinfo else got.replace(tzinfo=dt.timezone.utc)


def party(value: str, pg: Any, biz: str) -> Party:
    """An address, ``@domain``, a biz handle (``api://...``) or a Customer / Supplier object
    id (its biz rows' handles by the lineage side table). Anything else fails closed."""
    v = value.strip()
    if "://" in v:
        return Party("record", [v])
    if re.match(r"^(Customer|Supplier):", v):
        if pg.execute("SELECT to_regclass(%s)", (f"{biz}.lineage",)).fetchone()[0]:
            rows = pg.execute(f"SELECT DISTINCT l.handle FROM {biz}.lineage l WHERE l.view IN "
                              "('customers', 'suppliers') AND l.object_ids @> "
                              "ARRAY[%s]::text[]", (v,)).fetchall()
        else:   # a schema before door v2: the business rows carry their object ids
            rows = pg.execute(f"SELECT handle FROM {biz}.customers WHERE object_ids @> "
                              f"ARRAY[%s]::text[] UNION SELECT handle FROM {biz}.suppliers "
                              "WHERE object_ids @> ARRAY[%s]::text[]", (v, v)).fetchall()
        if not rows:
            raise SearchInputError("that record has no customers or suppliers row")
        return Party("record", sorted(r[0] for r in rows))
    low = v.lower()
    if re.fullmatch(r"@?[a-z0-9-]+(?:\.[a-z0-9-]+)+", low):
        return Party("domain", low.lstrip("@"))
    if re.fullmatch(r"[^@\s]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+", low):
        return Party("address", low)
    raise SearchInputError("participant: an address, @domain, or a Customer or Supplier "
                           "object id")


_PRESENT_SQL = ("SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = "
                "c.relnamespace WHERE n.nspname = %s AND c.relname = ANY(%s)")
_TEAMS_MEMBERS = ["members", "addresses", "domains", "chat_topic"]
_TEAMS_MEMBERS_SQL = ("SELECT count(*) FROM information_schema.columns WHERE table_schema = %s "
                      "AND table_name = 'teams_messages' AND column_name = ANY(%s)")


# per guarded schema, the tables whose per-copy view it serves under the copies name, as
# its last ``present`` / ``served`` read said (every search and open reads them first)
_COPIES_SERVED: dict[str, frozenset[str]] = {}
_LOOKED_UP = [*VIEWS, *sorted(TABLE_OF)]


def _door(guarded: str, view: str) -> str:
    """The reader's door view of ``view`` in schema ``guarded``, one row per captured copy
    (the Ask's ``email_copies``; ``comms_identity.door_rel``): a search reads copies and
    keeps one per message itself (``_canonical_email_where``). A schema still served one
    per-copy view under the table's own name (before ``sql_views follow``): that one."""
    from operating.pg.comms_identity import door_rel
    if view in COPIES and view not in _COPIES_SERVED.get(guarded, frozenset(COPIES)):
        return f"{guarded}.{view}"
    return door_rel(guarded, view)


def _present(rows: Any, opening: bool = False, guarded: str | None = None) -> list[str]:
    names = {r[0] for r in rows}
    if guarded is not None:
        _COPIES_SERVED[guarded] = frozenset(t for t, c in COPIES.items() if c in names)
    return [v for v in VIEWS if v in names and not (opening and v in SEARCH_ONLY)]


def present(pg: Any, guarded: str, *, opening: bool = False) -> list[str]:
    """The comms views this schema serves (``opening``: those ``open`` reads)."""
    return _present(pg.execute(_PRESENT_SQL, (guarded, _LOOKED_UP)).fetchall(), opening,
                    guarded)


def teams_members_ready(pg: Any, schema: str) -> bool:
    """Whether ``schema.teams_messages`` carries the conversation member columns
    (``members``, ``addresses``, ``domains``, ``chat_topic``): safe before and after the
    Teams members train swaps."""
    row = pg.execute(_TEAMS_MEMBERS_SQL, (schema, _TEAMS_MEMBERS)).fetchone()
    return bool(row and int(row[0]) == 4)


def together(pg: Any, statements: Sequence[tuple[str, Sequence[Any]]],
             every: frozenset[int] = frozenset()) -> list[Any]:
    """The first row of each ``(sql, params)`` (all its rows for an index in ``every``),
    the statements sent at once and answered in one round trip (psycopg's pipeline) on
    ``pg`` (inside its transaction): the comms reads run on the standby across a link of
    40-90 ms a round trip (12-03), where a search's ~15 small statements one after the
    other (catalog facts, the planner's estimates) took 0.6-1.3 s of a pass before its one
    read. The same statements, the same answers, in order; a connection without a
    pipeline sends them one by one."""
    if not statements:
        return []
    pipeline = getattr(pg, "pipeline", None)
    if not callable(pipeline) or not callable(getattr(pg, "cursor", None)) \
            or not _pipelines():
        return [(lambda got: got.fetchall() if at in every else got.fetchone())(
            pg.execute(sql, tuple(params))) for at, (sql, params) in enumerate(statements)]
    with pipeline() as line:
        cursors = []
        for sql, params in statements:
            cursor = pg.cursor()
            cursor.execute(sql, tuple(params))
            cursors.append(cursor)
        line.sync()
        return [cursor.fetchall() if at in every else cursor.fetchone()
                for at, cursor in enumerate(cursors)]


def _pipelines() -> bool:
    import psycopg
    return bool(psycopg.Pipeline.is_supported())


def served(pg: Any, guarded: str, *, opening: bool = False, words: bool = True
           ) -> tuple[list[str], dict[str, dict[str, Any]], bool]:
    """(``present``, ``sidecar`` when ``words`` else {}, ``teams_members_ready``) of
    ``guarded``, read in two round trips (``together``) instead of five: the same
    statements as each alone."""
    from operating.pg import comm_text
    first = [(_PRESENT_SQL, (guarded, _LOOKED_UP)),
             (_TEAMS_MEMBERS_SQL, (guarded, _TEAMS_MEMBERS))]
    if words:
        first.append((comm_text.STATE_EXISTS_SQL, ()))
    got = together(pg, first, every=frozenset({0}))
    views = _present(got[0], opening, guarded)
    tm = bool(got[1] and int(got[1][0]) == 4)
    side: dict[str, dict[str, Any]] = {}
    if words and got[2][0] is not None:
        side = _side_of(comm_text.state_rows(pg.execute(comm_text.STATE_SQL).fetchall()))
    return views, side, tm


# rows of one table (its newest, in the dates) whose reader's rows are walked newest first
# for text matches before the word index's whole match is read (``search_sql``): a common
# word ("purchase order": 263,186 matched mails, 20.7 s to read them all) fills the page
# from the newest few hundred rows (0.1-1.4 s); a rare one finds its page in the word index
# (``_fallback``)
WALK_ROWS = 4000
# the walk is for a common word only: the planner's estimate of the word index's whole
# match (its column statistics, no row read, 0.5 ms) at or past this many text chunks.
# A rarer one reads that match at once (``PO100109``: 9,072 estimated, 0.2 s; walked, its
# 4,000 rows' own checks took 6.3 s); "purchase order" (121,662) or "invoice" walk. The
# planner's conjunction estimates run low (a 42,628 estimate read 274,600 chunks live), so
# the cut sits under the mid-frequency band rather than just inside it.
COMMON_CHUNKS = 30000

# the attachment pass walks (``attach_walks``) only when the word index's own match of
# every word holds at least this many text chunks, COUNTED by a probe that stops there, never
# the planner's estimate: estimates erred both ways (a 16,507 estimate read 46,215 chunks,
# 9.0 s, on "2026 January Petra"; "950023377" was estimated 10,301 chunks and holds 2, so its
# walk read every mail with attachments, ~4 s a batch, 15 min live on 12-09). Under it the
# index's whole match is read at once ("salicylic azelis": 799 chunks, 215 mails, 0.4 s).
ATTACH_COMMON_CHUNKS = 8000
# sharepoint_files has no comm_text sidecar, so apply the same conservative chunk threshold
# to keep multi-token SharePoint body searches from scanning 50k+ chunk_words rows unwalked.
SHAREPOINT_COMMON_CHUNKS = 8000


# a second walk stage, DEEPER times as deep, for a word the first stage found too few of
# but often enough to fill the page there ("purchase order" in Teams: 5 in its newest
# 4,000 messages; the word index's whole match, every document's chunks, took 18 s)
STAGES, DEEPER = 2, 16
# a party's search with query words (``search_sql``) first reads that party's own rows in
# the dates from its table (by the party's index, newest first, at most this many); when
# they are fewer, the page is those of them the reader's view shows that hold the words,
# each checked by its own header and text. A party has few rows: its 1,761 mails since
# January were read in 50 ms, where walking the newest rows of every mail for it and then
# the words' whole match ran 40-48 s and past the 25 s limit (5 of 555 calls, 11-21). A
# party with more rows reads the walk as before.
PARTY_ROWS = 2000
# A reader's own rows read one by one, the same bound and the same reason as a party's: the
# rows of the units a reader holds (a staff reader's own mailbox and chats), when they are at
# most this many in the dates, are each checked by their own header and text (``search_sql``'s
# ``own_rows``), never found by walking the newest rows of the whole table through the door.
READER_ROWS = PARTY_ROWS
# the tables whose text is short (about one text chunk a row: Teams, 215,475 chunks for
# 253,554 messages) read a common word's rows past the walk from their own rows, each row
# checked by its own text (live, all of Teams: 1.6 s), never from the word index's whole
# match, which is mostly mail's and the files' chunks ("purchase order" for Teams: 575,000
# chunks read, 27 s). A rare word (``walk_rows`` 1) still reads the word index (0.2 s).
# Either gives the same rows.
OWN_TEXT_VIEWS = frozenset({"teams_messages"})


def walk_rows(pg: Any, q: str | None, common_chunks: int | None = None) -> int:
    """The ``walk`` parameter of ``search_sql`` for the tsquery ``q``: ``WALK_ROWS`` for
    a common word (``COMMON_CHUNKS``), else 1 (the newest row; the word index then reads
    the rest). Either gives the same rows in the same order: only the time differs."""
    if common_chunks is None:
        common_chunks = COMMON_CHUNKS
    if q is None or common_chunks <= 0:
        return WALK_ROWS
    return _walk(_plan_of(pg.execute(*_walk_estimate(q)).fetchone()[0]), common_chunks)


def _walk_estimate(q: str) -> tuple[str, tuple[Any, ...]]:
    return ("EXPLAIN (FORMAT JSON) SELECT 1 FROM ontology.chunk_words w WHERE "
            "w.words @@ %s::tsquery", (q,))


def _walk(rows: int, common_chunks: int) -> int:
    return WALK_ROWS if rows >= common_chunks else 1


def _plan_of(plan: Any) -> int:
    if isinstance(plan, str):
        import json
        plan = json.loads(plan)
    return int(plan[0]["Plan"]["Plan Rows"])


# a view's header tier, or the text tier of a view whose text sits in the sidecar, is read
# from its own word index at once (no walk) when the index's whole match is under this many
# MESSAGES (the planner's estimate, no row read): the match is then read in tens of ms
# (emails header 34 ms, Teams sidecar 9 ms for 3,500 messages), where each walk read the
# newest ~3,900 rows through the guarded view (0.93 s a walk, 6 walks a statement). The old
# test counted text CHUNKS (``COMMON_CHUNKS``: "invoice payment" 68,577 estimated, 501,705
# real, for 4,500 + 3,500 messages), a count of another unit than the rows read. Either
# gives the same rows in the same order (``search_sql``'s ``direct``): only the time differs.
COMMON_MESSAGES = 50000


def _plan_rows(pg: Any, sql: str, params: Sequence[Any]) -> int:
    return _plan_of(pg.execute("EXPLAIN (FORMAT JSON) " + sql, tuple(params)).fetchone()[0])


def direct_reads(pg: Any, q: str | None, views: Sequence[str], side: Mapping[str, Any],
                 *, biz: str, whole: Mapping[str, str] | None = None,
                 words_rows: str | None = None) -> frozenset[tuple[str, int]]:
    """The (view, tier) pairs ``search_sql`` reads from the word index at once, with no walk
    (``COMMON_MESSAGES``): tier 1 (header) of every mail and Teams view whose header index
    matches fewer messages than that; tier 0 (text) of a sidecar view whose sidecar matches
    fewer, and whose rows dated before the sidecar's ``cov`` (read the old way, by chunks)
    are not more than that. Empty without query words or with the old test turned off.
    Row-level security on, the estimates are the whole table's, as with it off: ``whole``
    (view -> the relation of its dates, ``operating.pg.rls.dates_views``) and ``words_rows``
    (the function estimating a header word match, ``operating.pg.rls.words_rows``)."""
    return reads_plan(pg, q, views, side, biz=biz, whole=whole, words_rows=words_rows,
                      walk=False)[0]


def reads_plan(pg: Any, q: str | None, views: Sequence[str], side: Mapping[str, Any],
               *, biz: str, whole: Mapping[str, str] | None = None,
               words_rows: str | None = None, walk: bool = True
               ) -> tuple[frozenset[tuple[str, int]], int]:
    """(``direct_reads``, ``walk_rows``) of one pass: every planner estimate they read sent
    at once (``together``: one round trip, where they were 4-7 one after the other)."""
    asked: list[tuple[str, tuple[Any, ...]]] = []
    kinds: list[tuple[str, str, bool]] = []   # (what, view, explained)
    if q is not None and COMMON_MESSAGES > 0:
        for view in views:
            if view in SEARCH_ONLY:
                if view == "sharepoint_files":
                    asked.append((f"EXPLAIN (FORMAT JSON) SELECT 1 FROM {biz}.{view} b "
                                  "WHERE b.words @@ %s::tsquery", (q,)))
                    kinds.append(("header", view, True))
                continue
            if words_rows:
                asked.append((f"SELECT {words_rows}(%s, %s::tsquery)", (view, q)))
            else:
                asked.append((f"EXPLAIN (FORMAT JSON) SELECT 1 FROM {biz}.{view} b "
                              "WHERE b.words @@ %s::tsquery", (q,)))
            kinds.append(("header", view, not words_rows))
            if view in side:
                when = VIEWS[view][1]
                asked.append(("EXPLAIN (FORMAT JSON) SELECT 1 FROM biz.comm_text t WHERE "
                              "t.view = %s AND t.tsv @@ %s::tsquery", (view, q)))
                kinds.append(("text", view, True))
                asked.append((f"EXPLAIN (FORMAT JSON) SELECT 1 FROM "
                              f"{(whole or {}).get(view) or f'{biz}.{view}'} b "
                              f"WHERE b.{when} < %s::timestamptz", (side[view][f"cov_{view}"],)))
                kinds.append(("older", view, True))
    walked = walk and q is not None and COMMON_CHUNKS > 0
    if walked:
        asked.append(_walk_estimate(q))
        kinds.append(("walk", "", True))
    got = together(pg, asked)
    rows: dict[tuple[str, str], int] = {}
    for (what, view, explained), row in zip(kinds, got):
        rows[(what, view)] = _plan_of(row[0]) if explained else int(row[0])
    out: set[tuple[str, int]] = set()
    for (what, view), n in rows.items():
        if what == "header" and n < COMMON_MESSAGES:
            out.add((view, 1))
        if what == "text" and n + rows[("older", view)] < COMMON_MESSAGES:
            out.add((view, 0))
    chunk_cut = SHAREPOINT_COMMON_CHUNKS if list(views) == ["sharepoint_files"] else COMMON_CHUNKS
    steps = (_walk(rows[("walk", "")], chunk_cut) if walked
             else walk_rows(pg, q, chunk_cut) if walk else WALK_ROWS)
    # Tier 1 for sharepoint_files is gated above on its header estimate (< COMMON_MESSAGES)
    # so ubiquitous filename tokens ("pdf", "2025", "invoice") fall back to the bounded walk
    # instead of materializing 100k+ handles; tier 0 (chunk text) reads directly on rare
    # queries (steps <= 1) and via bounded walk on common queries.
    if q is not None and "sharepoint_files" in views and steps <= 1:
        out.add(("sharepoint_files", 0))
    return frozenset(out), steps


_UNIT_VIEWS: dict[tuple[str, str], tuple[float, frozenset[str]]] = {}
_UNIT_VIEWS_LOCK = __import__("threading").Lock()


def unit_views(pg: Any, views: Sequence[str], *, biz: str) -> frozenset[str]:
    """Those of ``views`` whose table carries the row's ``unit`` (the communications views'
    door column; ``search_sql``'s ``own_rows``), read from the catalog, kept a few minutes."""
    import time
    info = getattr(pg, "info", None)
    key = (f"{getattr(info, 'host', '')}/{getattr(info, 'dbname', '')}", biz)
    now = time.monotonic()
    with _UNIT_VIEWS_LOCK:
        hit = _UNIT_VIEWS.get(key)
    if hit is None or now - hit[0] > 300:
        rows = pg.execute("SELECT c.relname FROM pg_attribute a JOIN pg_class c ON c.oid = "
                          "a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace WHERE "
                          "n.nspname = %s AND a.attname = 'unit' AND NOT a.attisdropped",
                          (biz,)).fetchall()
        hit = (now, frozenset(str(r[0]) for r in rows))
        with _UNIT_VIEWS_LOCK:
            _UNIT_VIEWS[key] = hit
    return frozenset(v for v in views if v in hit[1])


# the views the comms text sidecar (``biz.comm_text``, migration 0074, ``comm_text``) serves
SIDE_VIEWS = frozenset({"emails", "teams_messages"})


def sidecar(pg: Any) -> dict[str, dict[str, Any]]:
    """The views the sidecar covers now, with the parameters ``search_sql`` reads for them
    (``cov_<view>``: rows dated before it are read the old way; ``mark_<view>``: text fields
    past it are read the old way). Empty: none built (migration 0074 or a first build not
    yet there), and the search reads as before."""
    from operating.pg import comm_text
    return _side_of(comm_text.state(pg))


def _side_of(got: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    return {v: {f"cov_{v}": st["covered_from"], f"mark_{v}": st["built_field_id"]}
            for v, st in got.items() if v in SIDE_VIEWS}


def _side_pieces(view: str, biz: str, when: str, ops: Sequence[tuple[str, str]],
                 checked: str, words_from: str = "wm w") -> tuple[str, str]:
    """(the handles whose text holds every word of ``q``, as one derived table ``b`` with
    ``handle`` and the date column; one row's own check) from the sidecar. Three parts, the
    same rows as the chunk word index's match: the sidecar's rows at or after the view's
    ``cov`` whose field is still unmarked (read now, so a marking set or lifted after the
    build is followed); the text fields past the sidecar's ``mark`` the sidecar has no row
    for yet, read the old way; and the rows dated before ``cov``, the old way."""
    cov, mark = f"%(cov_{view})s", f"%(mark_{view})s"
    on_t = "".join(f" AND t.at {op} %({name})s" for op, name in ops)
    on_b = "".join(f" AND b.{when} {op} %({name})s" for op, name in ops)
    words_pred = "" if words_from == "wm w" else " AND w.words @@ %(q)s::tsquery"
    old = ("FROM ontology.text_fields fd JOIN ontology.text_chunks c ON c.field_id = "
           "fd.field_id JOIN {src} ON w.chunk_id = c.chunk_id JOIN "
           f"{biz}.{view} b ON b.handle = fd.version_handle AND b.object_ids[1] = fd.object_id "
           f"WHERE fd.markings = '[]'{words_pred}{checked}")
    # an old-way read below ``cov`` is skipped (a gate on the window's own parameters) when
    # the window starts at or after it
    below = ("true" if not any(name == "since" for _, name in ops)
             else f"%(since)s::timestamptz < {cov}::timestamptz")
    # one field's own chunks checked for every word, by the field (``ts_match_vq`` is ``@@``
    # in a form the word index cannot serve): with the index the planner read its whole
    # match again for each field (a prefix stem query: 1.3-1.7 s a read, 58 fields: 75 s)
    field_has = ("(SELECT 1 FROM ontology.text_chunks c JOIN ontology.chunk_words w ON "
                 "w.chunk_id = c.chunk_id WHERE c.field_id = {f} AND "
                 "ts_match_vq(w.words, %(q)s::tsquery) LIMIT 1) IS NOT NULL")
    match = (
        f"SELECT b.handle FROM ("
        f"SELECT DISTINCT t.handle, t.at AS {when} FROM biz.comm_text t JOIN "
        f"ontology.text_fields fd ON fd.field_id = t.field_id AND fd.markings = '[]' "
        f"WHERE t.view = '{view}' AND t.whole AND "
        f"t.tsv @@ %(q)s::tsquery AND t.at >= {cov}{on_t} "
        # a field held in pieces (migration 0075): read the old way, so words that sit in two
        # pieces still match (a piece's own vector would miss them); the fields first (the
        # fence), then each one's text
        f"UNION ALL SELECT p.handle, p.{when} FROM (SELECT fd.field_id, b.handle, b.{when} "
        f"FROM biz.comm_text t JOIN ontology.text_fields fd ON fd.field_id = t.field_id AND "
        f"fd.markings = '[]' AND NOT t.whole JOIN {biz}.{view} b ON b.handle = t.handle WHERE "
        f"t.view = '{view}' AND t.part = 0 AND b.{when} >= {cov}{on_b} OFFSET 0) p WHERE "
        + field_has.format(f="p.field_id") +
        # this view's own fields past ``mark`` with no sidecar row, found first (the fence
        # keeps the planner from checking the words of every field past it, files' too, or
        # from reading the word index's whole match to keep a handful); then each one's text
        f" UNION ALL SELECT n.handle, n.{when} FROM (SELECT fd.field_id, b.handle, b.{when} "
        f"FROM ontology.text_fields fd JOIN {biz}.{view} b ON b.handle = fd.version_handle AND "
        f"b.object_ids[1] = fd.object_id WHERE fd.field_id > {mark} AND fd.markings = '[]' AND "
        f"b.{when} >= {cov}{on_b} AND NOT EXISTS (SELECT 1 FROM biz.comm_text t2 WHERE "
        "t2.handle = b.handle AND t2.field_id = fd.field_id) OFFSET 0) n WHERE "
        + field_has.format(f="n.field_id") +
        # the rows dated before ``cov``, the old way: only when the view holds any (a
        # one-time check), so the word index's whole match is never read for none
        f" UNION ALL SELECT b.handle, b.{when} "
        + old.format(src=words_from) + f" AND {below} AND EXISTS (SELECT 1 FROM {biz}.{view} o "
        f"WHERE o.{when} < {cov}) AND b.{when} < {cov}{on_b}"
        f") b WHERE b.{when} IS NOT NULL")
    # one row (``e.handle``): its sidecar row when it has one, else the old per-row read
    old_one = ("(SELECT 1 FROM ontology.text_fields fd JOIN ontology.text_chunks c ON "
               "c.field_id = fd.field_id JOIN ontology.chunk_words w ON w.chunk_id = "
               "c.chunk_id WHERE fd.version_handle = e.handle AND fd.object_id = "
               f"(SELECT b.object_ids[1] FROM {biz}.{view} b WHERE b.handle = e.handle) AND "
               f"fd.markings = '[]'{checked} AND w.words @@ %(q)s::tsquery LIMIT 1)")
    # a message with no sidecar text, or a field held in pieces, is read the old way; else the
    # sidecar's rows of its fields (each field's own check)
    own = ("(SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM biz.comm_text t0 WHERE t0.handle = "
           "e.handle AND t0.field_id IS NOT NULL) OR EXISTS (SELECT 1 FROM biz.comm_text t1 "
           "WHERE t1.handle = e.handle AND NOT t1.whole) THEN " + old_one + " ELSE (SELECT 1 "
           "FROM biz.comm_text t JOIN ontology.text_fields fd2 ON fd2.field_id = t.field_id "
           "AND fd2.markings = '[]' WHERE t.handle = e.handle AND t.tsv @@ %(q)s::tsquery "
           "LIMIT 1) END)")
    return match, own


# Plain (no-query) email floor sizing: evaluate canonical-copy dedup only on the newest
# ``GREATEST(k_own * PLAIN_FLOOR_MULT, PLAIN_FLOOR_MIN)`` raw rows first, with a one-time
# gated fallback below the floor if fewer than ``k_own`` visible canonical emails were found.
PLAIN_FLOOR_MULT = 20
PLAIN_FLOOR_MIN = 2000


def _email_dedup_key(alias: str = "e") -> str:
    """SQL expression for an email's deduplication key (evaluated AFTER Door/ACL filtering):
    exact indexed ``message_id`` when present (matching ``emails_ship_message_id_mailbox_idx``
    and ``emails_message_key_idx``), else normalized ``(lower(sender), lower(subject),
    date_trunc('minute', received_at))`` when sender or subject is non-empty, else the row's
    own handle so blank messages never collapse into each other."""
    return (
        f"CASE "
        f"WHEN {alias}.message_id IS NOT NULL AND {alias}.message_id <> '' "
        f"THEN 'mid:' || {alias}.message_id "
        f"WHEN nullif(btrim({alias}.sender), '') IS NOT NULL "
        f"OR nullif(btrim({alias}.subject), '') IS NOT NULL "
        f"THEN 'sig:' || coalesce(lower(btrim({alias}.sender)), '') || '|' "
        f"|| coalesce(lower(btrim({alias}.subject)), '') || '|' "
        f"|| coalesce(to_char(date_trunc('minute', {alias}.received_at AT TIME ZONE 'UTC'), "
        f"'YYYY-MM-DD\"T\"HH24:MI'), '') "
        f"ELSE 'h:' || {alias}.handle END"
    )


def count_sql(views: Sequence[str], *, guarded: str, biz: str, since: bool,
              until: bool, side: frozenset[str] = frozenset(),
              query: bool = True, party_kind: str | None = None,
              teams_members: bool = False) -> str:
    """One statement (named parameters q, party, since, until) counting every row of
    ``views`` the reader may read that matches the query words and/or party in the dates:
    how many a search matched in all, read from the word/party indexes (handles only,
    never a row). The read rule is ``business_comms._where`` over the comms table,
    the same definition the guarded view is made from; counting through the view itself
    paid its security-barrier predicate once for every matched handle (minutes for a
    common name). Files (``SEARCH_ONLY``) are re-gated row by row after the statement,
    so they are not counted here (the caller says so)."""
    from operating.pg import business_comms as bc
    from operating.pg import business_views as bv
    from operating.pg import sql_views
    ai = guarded == sql_views.guarded_schema(biz)
    parts = []
    for view in views:
        if view in SEARCH_ONLY:
            continue
        if party_kind is not None and not (view == "emails" or (teams_members and view == "teams_messages")):
            continue
        _kind, when, _ = VIEWS[view]
        dates = "".join(f" AND e.{when} {op} %({name})s" for on, op, name in (
            (since, ">=", "since"), (until, "<", "until")) if on)
        party_clause = f" AND {_PARTY[party_kind]}" if party_kind is not None else ""
        where, join = bc._where(bv.VIEWS[view], biz, guarded, ai=ai, a="e")
        count_expr = (f"count(DISTINCT {_email_dedup_key('e')})"
                      if view == "emails" else "count(*)")
        if not query:
            parts.append(f"(SELECT {count_expr} FROM {biz}.{view} e{join} WHERE e.{when} IS NOT NULL"
                         f"{dates}{party_clause} AND " + " AND ".join(where) + ")")
            continue
        window = "".join(f" AND b.{when} {op} %({name})s" for on, op, name in (
            (since, ">=", "since"), (until, "<", "until")) if on)
        header = (f"SELECT b.handle FROM {biz}.{view} b WHERE b.words @@ %(q)s::tsquery"
                  f"{window}")
        text = ("SELECT b.handle FROM ontology.text_fields fd JOIN ontology.text_chunks c ON "
                "c.field_id = fd.field_id JOIN ontology.chunk_words w ON w.chunk_id = "
                f"c.chunk_id JOIN {biz}.{view} b ON b.handle = fd.version_handle AND "
                "b.object_ids[1] = fd.object_id WHERE w.words @@ %(q)s::tsquery AND "
                f"fd.markings = '[]'{window}")
        if view in side:   # the sidecar's match (the same rows: ``_side_pieces``)
            text = _side_pieces(view, biz, when, [(op, name) for on, op, name in (
                (since, ">=", "since"), (until, "<", "until")) if on], "",
                words_from="ontology.chunk_words w")[0]
        parts.append(f"(SELECT {count_expr} FROM {biz}.{view} e{join} WHERE e.{when} IS NOT NULL"
                     f"{dates}{party_clause} AND " + " AND ".join(where) +
                     f" AND e.handle = ANY(ARRAY({header} UNION {text})))")
    return ("SELECT " + " + ".join(parts)) if parts else ""


def search_sql(views: Sequence[str], *, guarded: str, biz: str, query: bool,
               party_kind: str | None, since: bool, until: bool, cursor: bool,
               cursor_tier: int = 0, side: frozenset[str] = frozenset(),
               direct: frozenset[tuple[str, int]] = frozenset(),
               teams_members: bool = False, floor_from: Mapping[str, str] | None = None,
               header_only: bool = False, body_only: bool = False,
               own_rows: frozenset[str] = frozenset()) -> str:
    """The one statement (named parameters: q, party, since, until, c_at, c_h, k, k_own,
    walk; ``k_own`` <= ``k``: the rows read of mail and Teams, ``k`` of the files and in all).
    Its rows end with ``tier`` (1: the header holds every query word; 0: the text does, or
    no query words), in the order tier, date, handle, all descending; ``cursor_tier`` is the
    tier of the cursor's row (``read_cursor``).

    With query words each view gives up to three parts, each its newest ``k`` rows: the
    header rows (the table's own GIN); the text rows among the view's rows at or after the
    walk's floor (the ``walk``-th newest row of the table in the dates; each row checked by
    its own text, newest first, stopping at ``k``); and, only when those rows held fewer
    than ``k`` text rows and the table has rows below the floor, the text rows below it from
    the word index's whole match (``_fallback``: never read otherwise). The floor splits
    the reader's rows in two by (date, handle), so together they are the same rows, in the
    same order, as one read of every match: whatever the word's frequency, the page is
    found where it is cheap.

    ``side``: the views the text sidecar serves (``sidecar``): their word match is read from
    ``biz.comm_text`` (dated, by view) instead of the chunk word index's whole match; the
    parameters ``cov_<view>`` and ``mark_<view>`` come with it.

    ``direct``: the (view, tier) pairs read from the word index's match at once, with no walk
    stage (``direct_reads``, by the message-level estimate); the rest walk as ``walk`` says.
    The same rows either way.

    ``own_rows``: the views whose table carries the row's ``unit`` (``unit_views``): with
    query words and no party, the reader's own rows first (``READER_ROWS``), as a party's
    are: when the units the reader holds hold at most that many rows in the dates, those rows
    answer, each checked by its own header and text, and the walk is never read; else the
    walk answers. Same rows, same order: only the time differs.
    The same rows either way."""
    parts, ctes = [], []
    email_own_text: str | None = None
    for at, view in enumerate(views):
        kind, when, _ = VIEWS[view]
        mail = view == "emails"
        # its rows: ``k`` for the files (room for those the item gate refuses), ``k_own``
        # for mail and Teams (emails deduplicate inline via canonical-copy NOT EXISTS
        # before LIMIT so even 59-copy fan-outs return a full page of distinct messages).
        kk = "%(k)s" if view in SEARCH_ONLY else "%(k_own)s"
        # a files row's text only once a build or refresh read it for Freightcom
        # (``ai_ok``; a row admitted on its cells alone matches by name and folder)
        checked = " AND b.ai_ok" if view in SEARCH_ONLY else ""
        conds = []
        if party_kind is not None:
            if not (mail or (teams_members and view == "teams_messages")):
                continue
            conds.append(_PARTY[party_kind])
        # the dates (the walk's floor is read in them, never under a party's: a rare
        # party over the date index read every row)
        dates = ([f"e.{when} >= %(since)s"] if since else []) + (
            [f"e.{when} < %(until)s"] if until else []) + [f"e.{when} IS NOT NULL"]
        conds += dates
        after = f"(e.{when} < %(c_at)s OR (e.{when} = %(c_at)s AND e.handle < %(c_h)s))"
        cols = _cols(view, teams_members=teams_members, with_dedup=True)
        newest = f"ORDER BY e.{when} DESC, e.handle DESC"

        def part(tier: int, where: Sequence[str], source: str = f"{_door(guarded, view)} e",
                 cols: str = cols, newest: str = newest, kk: str = kk) -> str:
            return (f"(SELECT {cols}, {tier} AS tier FROM {source} WHERE "
                    + " AND ".join(where) + f" {newest} LIMIT {kk})")
        if not query:
            # no query words: every row is tier 0 (a cursor's tier is 0 then too)
            plain_scope = conds + ([after if cursor_tier == 0 else "true"] if cursor else [])
            if not mail:
                parts.append(part(0, plain_scope))
                continue
            dedup_plain = [_canonical_email_where(
                guarded=guarded, biz=biz, query=False, tier=0,
                party_kind=party_kind, since=since, until=until)]
            gate: list[str] = []
            if party_kind is not None:
                # Mirror the party-first path (PARTY_ROWS): look up a party's handles via
                # the GIN index on biz.<view> so handle = ANY(...) pushes cleanly through
                # security_barrier instead of scanning 3.3M rows when the party has < 2,000 hits.
                mine_of = f"party_{at}"
                on_b = [_PARTY[party_kind].replace("e.", "b.")] + (
                    [f"b.{when} >= %(since)s"] if since else []) + (
                    [f"b.{when} < %(until)s"] if until else []) + [f"b.{when} IS NOT NULL"] + (
                    [after.replace("e.", "b.")] if cursor and cursor_tier == 0 else [])
                ctes.append(f"{mine_of} AS MATERIALIZED (SELECT b.handle FROM {biz}.{view} b "
                            "WHERE " + " AND ".join(on_b) + f" ORDER BY b.{when} DESC, b.handle "
                            f"DESC LIMIT {PARTY_ROWS})")
                held = f"(SELECT count(*) FROM {mine_of})"
                parts.append(part(0, [f"{held} < {PARTY_ROWS}", *plain_scope,
                                      f"e.handle = ANY(ARRAY(SELECT handle FROM {mine_of}))",
                                      *dedup_plain]))
                gate = [f"{held} >= {PARTY_ROWS}"]
            # Floor-bounded plain email scan (B5): bound the initial dedup scan to the newest
            # GREATEST(k_own * PLAIN_FLOOR_MULT, PLAIN_FLOOR_MIN) rows via ``floor_from``
            # (RLS-safe) so wide date windows (e.g. 1 year) never run dedup over 1M+ rows
            # before Sort + LIMIT; a one-time-filtered fallback reads below the floor only if
            # the top slice held fewer than ``k_own`` visible canonical emails.
            pfloor, pfound = f"pfloor_{at}", f"pfound_{at}"
            fscope = dates + ([after, f"e.{when} <= %(c_at)s"] if cursor and cursor_tier == 0 else [])
            floor_rel = (floor_from or {}).get(view) or f"{biz}.{view}"
            ctes.append(
                f"{pfloor} AS MATERIALIZED (SELECT coalesce(x.at, '-infinity') AS at, "
                "coalesce(x.handle, '') AS handle, x.handle IS NOT NULL AS more "
                f"FROM (SELECT 1) o LEFT JOIN LATERAL ("
                f"SELECT e.{when} AS at, e.handle FROM {floor_rel} e WHERE "
                + " AND ".join([*gate, *fscope])
                + f" {newest} OFFSET GREATEST({kk} * {PLAIN_FLOOR_MULT}, {PLAIN_FLOOR_MIN}) - 1 "
                "LIMIT 1) x ON true)"
            )
            f_at, f_h = f"(SELECT f.at FROM {pfloor} f)", f"(SELECT f.handle FROM {pfloor} f)"
            ctes.append(
                f"{pfound} AS MATERIALIZED (SELECT e.handle FROM {_door(guarded, view)} e WHERE "
                + " AND ".join([*gate, *plain_scope, f"e.{when} >= {f_at}",
                                f"(e.{when}, e.handle) >= ({f_at}, {f_h})", *dedup_plain])
                + f" {newest} LIMIT {kk})"
            )
            parts.append(part(0, [*gate, *plain_scope,
                                  f"e.handle = ANY(ARRAY(SELECT handle FROM {pfound}))"]))
            short = f"(SELECT count(*) FROM {pfound}) < {kk} AND (SELECT f.more FROM {pfloor} f)"
            parts.append(part(0, [*gate, short, *plain_scope,
                                  f"e.{when} <= {f_at}",
                                  f"(e.{when}, e.handle) < ({f_at}, {f_h})",
                                  *dedup_plain]))
            continue
        # the dates bound the word match too (the outer read keeps its own bounds): a
        # common word over all time matched 150,908 mails (13.2 s) where the 3 days
        # asked held 91 (1.3 s), and every party search ran into its 25 s limit
        dated = cursor and cursor_tier == 0
        window = "".join(f" AND b.{when} {op} %({name})s" for on, op, name in (
            (since, ">=", "since"), (until, "<", "until"), (dated, "<=", "c_at")) if on)
        header = (f"SELECT b.handle FROM {biz}.{view} b WHERE b.words @@ %(q)s::tsquery"
                  f"{window}")
        # the text of the row's own object and version: the fields ``ai_ok`` decided
        # (``business_comms._text_ai``), never a same-citation copy under another object
        text = ("FROM ontology.text_fields fd JOIN ontology.text_chunks c ON c.field_id = "
                "fd.field_id JOIN ontology.chunk_words w ON w.chunk_id = c.chunk_id JOIN "
                f"{biz}.{view} b ON b.handle = fd.version_handle AND b.object_ids[1] = "
                f"fd.object_id WHERE w.words @@ %(q)s::tsquery AND fd.markings = '[]'{checked}")
        # one row's own checks, as subplans run per row (a LIMIT 1 subquery is never made
        # a join over the whole match): its header, its text
        own_header = (f"(SELECT 1 FROM {biz}.{view} b WHERE b.handle = e.handle AND "
                      "b.words @@ %(q)s::tsquery LIMIT 1)")
        own_text = f"(SELECT 1 {text} AND b.handle = e.handle LIMIT 1)"
        use_side = view in side
        if use_side:
            side_match, own_text = _side_pieces(view, biz, when, [
                (op, name) for on, op, name in ((since, ">=", "since"), (until, "<", "until"),
                                                (dated, "<=", "c_at")) if on], checked)
        if mail:
            email_own_text = own_text
        dedup_t1 = (_canonical_email_where(
            guarded=guarded, biz=biz, query=True, tier=1, party_kind=party_kind,
            since=since, until=until, own_text=own_text) if mail else None)
        dedup_t0 = (_canonical_email_where(
            guarded=guarded, biz=biz, query=True, tier=0, party_kind=party_kind,
            since=since, until=until, own_text=own_text) if mail else None)
        dedup_t1_walk = (_canonical_email_where(
            guarded=guarded, biz=biz, query=True, tier=1, party_kind=party_kind,
            since=since, until=until, own_text=own_text, at_col="e.at") if mail else None)
        dedup_t0_walk = (_canonical_email_where(
            guarded=guarded, biz=biz, query=True, tier=0, party_kind=party_kind,
            since=since, until=until, own_text=own_text, at_col="e.at") if mail else None)
        if party_kind is not None and not cursor:
            # the party's own rows first (``PARTY_ROWS``): from its table by the party's
            # index in the dates (handles only, never a row shown), then each through the
            # reader's view by handle with the same conditions, by its own header (tier 1)
            # or text (tier 0). Fewer than PARTY_ROWS: these parts answer and the walk below
            # is never read; else the walk answers and these are never read (one-time
            # filters). Same rows, same order: only the time differs.
            mine_of = f"party_{at}"
            on_b = [_PARTY[party_kind].replace("e.", "b.")] + (
                [f"b.{when} >= %(since)s"] if since else []) + (
                [f"b.{when} < %(until)s"] if until else []) + [f"b.{when} IS NOT NULL"]
            ctes.append(f"{mine_of} AS MATERIALIZED (SELECT b.handle FROM {biz}.{view} b "
                        "WHERE " + " AND ".join(on_b) + f" ORDER BY b.{when} DESC, b.handle "
                        f"DESC LIMIT {PARTY_ROWS})")
            held = f"(SELECT count(*) FROM {mine_of})"
            by_party = [f"{held} < {PARTY_ROWS}", *conds,
                        f"e.handle = ANY(ARRAY(SELECT handle FROM {mine_of}))"]
            parts.append(part(1, by_party + [f"{own_header} IS NOT NULL"]
                              + ([dedup_t1] if dedup_t1 else [])))
            parts.append(part(0, by_party + [f"{own_header} IS NULL",
                                             f"{own_text} IS NOT NULL"]
                              + ([dedup_t0] if dedup_t0 else [])))
            conds = [f"{held} >= {PARTY_ROWS}", *conds]
        elif party_kind is None and not cursor and view in own_rows:
            # the reader's own rows first (``READER_ROWS``): the handles of the rows in the
            # units they hold, from the table by its (unit, date) index (at most one past
            # the bound read: a reader of most units stops there), each then read through
            # the reader's view by handle with the same conditions. A walk of the table's
            # newest rows found none of a reader who holds few (12-16 live: a staff reader
            # with no mailbox walked every mail through the door, 4-5 min per statement)
            from operating.pg.business_comms import reader_units_from
            mine_of = f"mine_{at}"
            on_b = [f"b.unit = ANY(ARRAY(SELECT u.unit {reader_units_from(biz)}))"] + (
                [f"b.{when} >= %(since)s"] if since else []) + (
                [f"b.{when} < %(until)s"] if until else []) + [f"b.{when} IS NOT NULL"]
            ctes.append(f"{mine_of} AS MATERIALIZED (SELECT b.handle FROM {biz}.{view} b "
                        "WHERE " + " AND ".join(on_b) + f" LIMIT {READER_ROWS + 1})")
            held = f"(SELECT count(*) FROM {mine_of})"
            by_reader = [f"{held} <= {READER_ROWS}", *conds,
                         f"e.handle = ANY(ARRAY(SELECT handle FROM {mine_of}))"]
            if not body_only:
                parts.append(part(1, by_reader + [f"{own_header} IS NOT NULL"]
                                  + ([dedup_t1] if dedup_t1 else [])))
            if not header_only:
                parts.append(part(0, by_reader + [f"{own_header} IS NULL",
                                                  f"{own_text} IS NOT NULL"]
                                  + ([dedup_t0] if dedup_t0 else [])))
            conds = [f"{held} > {READER_ROWS}", *conds]
        # tier 1 (header rows) and tier 0 (text rows whose header lacks a word): a cursor
        # of tier 0 is past every header row; one of tier 1 has every text row still to come
        tiers = [] if (body_only or (cursor and cursor_tier == 0)) else [
            (1, conds + ([after] if cursor else []),
             f"{own_header} IS NOT NULL" + (f" AND {dedup_t1_walk}" if dedup_t1_walk else ""),
             f"{header}", [dedup_t1] if dedup_t1 else [])]
        # the text rows' match past the walk: the word index's (``match``), or, for a
        # common word in a table of short texts (``OWN_TEXT_VIEWS``), the table's own rows
        # each checked by its text (``own``)
        own = (f"SELECT b.handle FROM {biz}.{view} b WHERE (SELECT 1 FROM "
               "ontology.text_fields fd JOIN ontology.text_chunks c ON c.field_id = "
               "fd.field_id JOIN ontology.chunk_words w ON w.chunk_id = c.chunk_id WHERE "
               "fd.version_handle = b.handle AND fd.object_id = b.object_ids[1] AND "
               f"w.words @@ %(q)s::tsquery AND fd.markings = '[]'{checked} LIMIT 1) IS NOT "
               f"NULL{window}") if view in OWN_TEXT_VIEWS and not use_side else None
        # the word index's whole match read once for every view (``wm``): the same chunks
        # for each, and each view's scan of the index took 0.5 s (a stem query, 3 views)
        shared = ("FROM ontology.text_fields fd JOIN ontology.text_chunks c ON c.field_id = "
                  "fd.field_id JOIN wm ON wm.chunk_id = c.chunk_id JOIN "
                  f"{biz}.{view} b ON b.handle = fd.version_handle AND b.object_ids[1] = "
                  f"fd.object_id WHERE fd.markings = '[]'{checked}")
        if not header_only:
            tiers.append((0, conds + ([after] if dated else []),
                          f"{own_header} IS NULL AND {own_text} IS NOT NULL"
                          + (f" AND {dedup_t0_walk}" if dedup_t0_walk else ""),
                          side_match if use_side else f"SELECT b.handle {shared}{window}",
                          [f"{own_header} IS NULL"] + ([dedup_t0] if dedup_t0 else [])))
        # the walk's floors: the ``walk``-th newest row of the table itself in the dates
        # (the index on the date column read in order, ``walk`` rows), then (``STAGES``)
        # the ``walk * DEEPER``-th: each stage walks the reader's rows between its floor and
        # the one before. Not the reader's own ``walk`` newest rows: through the guarded
        # view (a unit list the planner cannot size) that read and sorted every row the
        # reader holds, 2.5 million mails for a full reader, 10 s per walk
        for tier, scope, check, match, keep in tiers:
            mine = own if tier == 0 else None
            fscope = dates + ([after, f"e.{when} <= %(c_at)s"] if after in scope else [])
            founds, top = [], None
            if (view, tier) in direct:
                # no walk: the word index's whole match (a few thousand messages: ``direct_reads``)
                # by handle through the reader's view, newest ``kk`` of them. A walk stage reads
                # the guarded view even for one row (0.9 s a stage on Teams, 4,267 units probed)
                parts.append(part(tier, [*scope, f"e.handle = ANY(ARRAY({match}))", *keep]))
                continue
            for stage in range(STAGES):
                found, floor = f"found_{at}_{tier}_{stage}", f"floor_{at}_{tier}_{stage}"
                ctes.append(_floor(floor, top, founds, fscope, biz=biz, view=view,
                                   floor_from=(floor_from or {}).get(view),
                                   when=when, newest=newest, depth=DEEPER ** stage, kk=kk))
                f_at, f_h = (f"(SELECT f.at FROM {floor} f)",
                             f"(SELECT f.handle FROM {floor} f)")
                rows = [*scope, f"e.{when} >= {f_at}", f"(e.{when}, e.handle) >= ({f_at}, {f_h})"]
                if top is not None:
                    t_at, t_h = (f"(SELECT f.at FROM {top} f)",
                                 f"(SELECT f.handle FROM {top} f)")
                    rows += [f"e.{when} <= {t_at}", f"(e.{when}, e.handle) < ({t_at}, {t_h})"]
                # each walked row checked in date order until ``k`` are found (a subquery's
                # order carries through: no sort, no row checked past)
                walk_extra = ", e.message_id, e.sender, e.subject" if mail else ""
                walk = (f"(SELECT e.handle, e.{when} AS at{walk_extra} FROM {_door(guarded, view)} e WHERE "
                        + " AND ".join(rows) + f" {newest})")
                ctes.append(f"{found} AS MATERIALIZED (SELECT e.handle FROM {walk} e WHERE "
                            f"{check} ORDER BY e.at DESC, e.handle DESC LIMIT {kk})")
                # the found rows by handle (an init plan: the view read by its handle
                # index, never a join against every row the reader holds)
                parts.append(part(tier, scope + [f"e.handle = ANY(ARRAY(SELECT handle FROM "
                                                 f"{found}))"]))
                founds.append(found)
                top = floor
            if mine is None:
                parts.append(_fallback(part, tier, scope, top, founds, when=when,
                                       match=match, keep=keep, kk=kk))
                continue
            # one or the other, by the word's walk (a one-time filter: the other's match
            # is never read)
            parts.append(_fallback(part, tier, ["%(walk)s <= 1", *scope], top, founds,
                                   when=when, match=match, keep=keep, kk=kk))
            parts.append(_fallback(part, tier, ["%(walk)s > 1", *scope], top, founds,
                                   when=when, match=mine, keep=keep, kk=kk))
    if not parts:
        return ""
    if query and not header_only:   # read only when a view's fallback runs (a materialized CTE is lazy)
        ctes.insert(0, "wm AS MATERIALIZED (SELECT w.chunk_id FROM ontology.chunk_words w "
                       "WHERE w.words @@ %(q)s::tsquery)")
    return (("WITH " + ", ".join(ctes) + " " if ctes else "")
            + _quoted(" UNION ALL ".join(parts), views, biz, query=query,
                      guarded=guarded, party_kind=party_kind,
                      since=since, until=until, email_own_text=email_own_text))


# a full reader's first page with query words also lists the mail whose attachment's own
# text holds every word (``attachment_sql``): a common word ("invoice payment") walks the
# attachments of the reader's mails newest first, ``ATTACH_BATCH`` mails at a time, until
# ``k`` are found, every mail in the dates was read, or ``ATTACH_WALK_BATCHES`` batches
# were read and the rest is read from the word index's match (no cap: the batch is only how
# much one statement reads; 4,000 mails took 0.2 s live, 11-19 under load ~24 s), a rarer one
# (``attach_walks`` false) reads the word index's whole attachment match at once ("QuikPAK orders
# appearing": 0.06 s), then those mails through the reader's view by handle: joined whole,
# the planner scanned the reader's 300k mails (live 11-20: past 25 s; by handle 0.07 s).
ATTACH_BATCH = 4000
# a walk that has read this many batches without its rows reads the rest from the word
# index's whole match at once (``attachment_mails_sql``): the same rows, newest first, at
# the match's cost, where a walk of words common in text but rare together in attachments
# read every mail with attachments (800k, ~4 s a batch with no hit; "invoice payment",
# filled in its first batch in 0.7 s, its whole match 83,186 mails in 70 s)
ATTACH_WALK_BATCHES = 4


def attach_walks(pg: Any, q: str) -> bool:
    """Whether the attachment pass for the tsquery ``q`` walks the reader's mails newest
    first (``attachment_sql`` ``common``) rather than reading the word index's whole match
    (``attachment_mails_sql``): the match of every word holds at least
    ``ATTACH_COMMON_CHUNKS`` chunks, counted (the index reads the words' AND itself: 1-6 ms
    rare, 0.1-0.5 s common). Either gives the same rows: only the time differs."""
    if ATTACH_COMMON_CHUNKS <= 0:
        return True
    (n,) = pg.execute("SELECT count(*) FROM (SELECT 1 FROM ontology.chunk_words w WHERE "
                      "w.words @@ %(q)s::tsquery LIMIT %(n)s) x",
                      {"q": q, "n": ATTACH_COMMON_CHUNKS}).fetchone()
    return int(n) >= ATTACH_COMMON_CHUNKS


def attachment_mails_sql() -> str:
    """The mails (handles) whose unmarked attachment text holds every word of ``q``, all
    of them: ``attachment_sql``'s ``mails`` for a rare word."""
    return ("SELECT split_part(fd.citation, '#', 1) AS mail FROM ontology.chunk_words w "
            "JOIN ontology.text_chunks c ON c.chunk_id = w.chunk_id JOIN "
            "ontology.text_fields fd ON fd.field_id = c.field_id WHERE w.words @@ "
            "%(q)s::tsquery AND fd.document_kind = 'attachment' AND fd.markings = '[]' "
            "GROUP BY 1")


def _attachment_where(party_kind: str | None, since: bool, until: bool) -> str:
    conds = ["e.attachments > 0", "e.received_at IS NOT NULL"]
    if party_kind is not None:
        conds.append(_PARTY[party_kind])
    conds += (["e.received_at >= %(since)s"] if since else []) + (
        ["e.received_at < %(until)s"] if until else [])
    return " AND ".join(conds)


def attachment_dates(pg: Any, guarded: str) -> str | None:
    """A date-only index for Ask's attachment walk, if readable in this transaction.

    As for search_sql, use the dates view under RLS. A role with only the
    guarded view can still run the original guarded floor unchanged.
    """
    from operating.pg import business_views as bv, rls, sql_views

    if guarded != sql_views.guarded_schema():
        return None
    dates = rls.dates_views(pg, bv.SCHEMA).get("emails", f"{bv.SCHEMA}.emails")
    row = pg.execute(
        "SELECT has_schema_privilege(n.oid, 'USAGE') AND "
        "has_column_privilege(c.oid, 'received_at', 'SELECT') "
        "FROM pg_class c JOIN pg_namespace n ON c.relnamespace = n.oid "
        "WHERE n.nspname = %s AND c.relname = %s", tuple(dates.split(".", 1))).fetchone()
    return dates if row and row[0] else None


def attachment_floor_sql(*, guarded: str, party_kind: str | None, since: bool, until: bool,
                         after: bool, dates: str | None = None) -> str:
    """Oldest visible copy and exact size of the next attachment batch.

    The barrier view can sort every eligible copy to pick one batch. Split it
    by a date from the same index as the plain mail search. Only the guarded
    view supplies handles, timestamps and counts. Complete the batch from
    strictly older dates if necessary, keeping timestamp ties together.
    """
    where = _attachment_where(party_kind, since, until)
    if after:
        where += " AND (e.received_at, e.handle) < (%(c_at)s, %(c_h)s)"
    read = (f"SELECT e.received_at AS at, e.handle FROM {_door(guarded, 'emails')} e "
            f"WHERE {where}")
    newest = " ORDER BY e.received_at DESC, e.handle DESC LIMIT "
    prefix = ""
    batch = read + newest + "%(walk)s"
    if dates:
        # A date is just a partition point. The guarded branches keep every
        # original predicate, including the exact (date, handle) cursor.
        span = ("e.received_at IS NOT NULL"
                + (" AND e.received_at >= %(since)s" if since else "")
                + (" AND e.received_at < %(until)s" if until else "")
                + (" AND e.received_at <= %(c_at)s" if after else ""))
        # Keep coalesce inside the scalar subquery so the index condition
        # crosses the security barrier. A short window has no older slice.
        prefix = (f"WITH edge AS MATERIALIZED (SELECT e.received_at FROM {dates} e "
                  f"WHERE {span} ORDER BY e.received_at DESC "
                  f"OFFSET %(walk)s * {PLAIN_FLOOR_MULT} - 1 LIMIT 1), "
                  f"recent AS MATERIALIZED ({read} AND e.received_at >= "
                  f"(SELECT coalesce(min(received_at), '-infinity') FROM edge){newest}%(walk)s) ")
        # LIMIT zero on a full recent batch avoids starting the older scan.
        batch = (f"SELECT * FROM recent UNION ALL ({read} AND e.received_at < "
                 f"(SELECT received_at FROM edge){newest}(%(walk)s - (SELECT count(*) FROM recent)))")
    return (f"{prefix}SELECT x.at, x.handle, count(*) OVER () AS n FROM ({batch}) x "
            "ORDER BY x.at, x.handle LIMIT 1")


def attachment_siblings_sql(*, guarded: str) -> str:
    """First matching chunk per file on precisely the guarded copies being retried.

    Use the citation index even for a rare word. The inputs are the mail handles
    from the current page, so no word-index rescan or second page cursor is needed.
    File permissions and version checks still apply to each returned candidate.
    """
    return (f"SELECT {_cols('emails')}, a.* FROM {_door(guarded, 'emails')} e "
            "CROSS JOIN LATERAL (SELECT DISTINCT ON (fd.citation, fd.version_handle, fd.object_id) "
            f"{_body('c.body', 'c.chunk_id')}, c.start, fd.sender_class, "
            "fd.version_handle AS attachment, fd.object_id AS attachment_id "
            "FROM ontology.text_fields fd JOIN ontology.text_chunks c ON c.field_id = fd.field_id "
            "WHERE fd.citation >= e.handle || '#attachment=' "
            "AND fd.citation < e.handle || '#attachment>' "
            "AND starts_with(fd.citation, e.handle || '#attachment=') "
            "AND starts_with(fd.version_handle, e.handle || '#attachment=') "
            "AND fd.document_kind = 'attachment' AND fd.markings = '[]' "
            "AND (SELECT w.words FROM ontology.chunk_words w WHERE w.chunk_id = c.chunk_id) "
            "@@ %(q)s::tsquery ORDER BY fd.citation, fd.version_handle, fd.object_id, "
            "c.start, c.chunk_id) a WHERE e.handle = ANY(%(sibling_mails)s::text[]) "
            "ORDER BY e.handle, a.attachment, a.attachment_id")


def attachment_sql(*, guarded: str, party_kind: str | None, since: bool, until: bool,
                   common: bool, after: bool = False, floor: bool = False) -> str:
    """The reader's mail (``guarded``.emails, the same door as ``search_sql``) whose
    attachment text holds every query word (parameters q, party, since, until, k, walk),
    newest first, at most ``k``, one row per mail: ``search_sql``'s columns with the first
    matching chunk of an unmarked attachment field of that mail version, then the
    attachment's version handle and object id (for ``attachment_check_sql``). An
    attachment's citation starts with its mail's handle and ``#attachment=``; ``common``:
    the walk of one batch (the mails below the cursor ``after`` (c_at, c_h) down to the
    ``floor`` (f_at, f_h): ``attachment_floor_sql``; the caller reads batch after batch),
    else the word index's attachment match of the mails ``mails``
    (``attachment_mails_sql``)."""
    where = _attachment_where(party_kind, since, until)
    piece = (f"{_body('c.body', 'c.chunk_id')}, c.start, fd.sender_class, "
             "fd.version_handle AS attachment, "
             "fd.object_id AS attachment_id")
    owned = ("starts_with(fd.citation, {h} || '#attachment=') AND fd.document_kind = "
             "'attachment' AND fd.markings = '[]'")
    if common:
        if after:
            where += " AND (e.received_at, e.handle) < (%(c_at)s, %(c_h)s)"
        if floor:
            where += " AND (e.received_at, e.handle) >= (%(f_at)s, %(f_h)s)"
        return (f"SELECT m.*, a.* FROM (SELECT {_cols('emails')} FROM {_door(guarded, 'emails')} e "
                f"WHERE {where} ORDER BY e.received_at DESC, e.handle DESC) m "
                f"CROSS JOIN LATERAL (SELECT {piece} FROM ontology.text_fields fd JOIN "
                "ontology.text_chunks c ON c.field_id = fd.field_id WHERE fd.citation >= "
                "m.handle || '#attachment=' AND fd.citation < m.handle || '#attachment>' AND "
                + owned.format(h="m.handle") + " AND (SELECT w.words FROM "
                "ontology.chunk_words w WHERE w.chunk_id = c.chunk_id) @@ %(q)s::tsquery "
                "ORDER BY fd.citation, c.start LIMIT 1) a "
                "ORDER BY m.at DESC, m.handle DESC LIMIT %(k)s")
    return ("WITH a AS MATERIALIZED (SELECT fd.citation, fd.document_kind, fd.markings, "
            f"fd.sender_class, fd.version_handle, fd.object_id, {_body('c.body', 'c.chunk_id')}, "
            "c.start, "
            "split_part(fd.citation, '#', 1) AS mail FROM ontology.chunk_words w JOIN "
            "ontology.text_chunks c ON c.chunk_id = w.chunk_id JOIN ontology.text_fields fd "
            "ON fd.field_id = c.field_id WHERE w.words @@ %(q)s::tsquery AND "
            "fd.document_kind = 'attachment' AND fd.markings = '[]' AND "
            "split_part(fd.citation, '#', 1) = ANY(%(mails)s::text[])) "
            f"SELECT DISTINCT ON (e.received_at, e.handle) {_cols('emails')}, "
            f"{piece.replace('c.', 'a.').replace('fd.', 'a.')} FROM a JOIN {_door(guarded, 'emails')} e "
            "ON e.handle = a.mail AND " + owned.format(h="e.handle").replace("fd.", "a.")
            + f" WHERE e.handle = ANY(%(mails)s::text[]) AND {where}"
            + (" AND (e.received_at, e.handle) < (%(c_at)s, %(c_h)s)" if after else "")
            + " ORDER BY "
            "e.received_at DESC, e.handle DESC, a.citation, "
            "a.start LIMIT %(k)s")


def listed_sql(biz: str) -> str:
    """The mail of ``handles`` whose own header or text holds every word of ``q``
    (``search_sql``'s rule: a word page lists it), each row read by its own handle and
    object: ``attachment_sql``'s rows that are not new."""
    return (f"SELECT b.handle FROM {biz}.emails b WHERE b.handle = ANY(%(handles)s::text[]) "
            "AND (b.words @@ %(q)s::tsquery OR EXISTS (SELECT 1 FROM ontology.text_fields "
            "fd JOIN ontology.text_chunks c ON c.field_id = fd.field_id WHERE fd.object_id = "
            "b.object_ids[1] AND fd.version_handle = b.handle AND fd.markings = '[]' AND "
            "(SELECT w.words FROM ontology.chunk_words w WHERE w.chunk_id = c.chunk_id) @@ "
            "%(q)s::tsquery))")


def attachment_blocked_sql() -> str:
    """The attachment objects of ``ids`` a reader is kept from on their own (the guarded
    view checks only the mail's object): in the people exclusion's objects, or one of
    the reader's hidden documents (``plx.reader_hidden``)."""
    # EXISTS, not IN: inside the OR an IN reads all of the exclusion (1.37M rows, 9.6 s
    # for 40 ids on 11-20); EXISTS looks each id up by its index (4 ms)
    # the people set's attachments: the owner's alone (``OWNER_KEY`` in the reader's
    # audience setting, as the guarded views decide it); the company's own-issued documents
    # are blocked for every reader
    from operating.pg.access_classes import OWNER_KEY
    owner = ("(SELECT '" + OWNER_KEY + "' = ANY(ARRAY(SELECT json_array_elements_text("
             "coalesce(nullif(current_setting('plx.reader_audience', true), ''), '[]')::json))))")
    return ("SELECT x FROM unnest(%(ids)s::text[]) x WHERE (EXISTS (SELECT 1 FROM "
            "ontology.people_excluded_objects p WHERE p.object_id = x) AND NOT " + owner + ")"
            " OR EXISTS (SELECT 1 FROM ontology.own_issued_documents oi WHERE oi.object_id = x)"
            " OR x IN (SELECT "
            "json_array_elements_text("
            "coalesce(nullif(current_setting('plx.reader_hidden', true), ''), '[]')::json))")


def tsquery_any(query: str) -> str | None:
    """Any word of ``query`` (OR), as ``tsquery`` cuts them; None for a one-word query
    (its every-word match is already the any-word one)."""
    import sqlite3
    from operating.pg import words
    got = list(dict.fromkeys(t.casefold() for t in terms(query)))
    if len(got) < 2:
        return None
    try:
        return words.tsquery(" OR ".join('"' + t.replace('"', '""') + '"' for t in got))
    except sqlite3.OperationalError as exc:
        raise SearchInputError(f"the query cannot be searched: {exc}") from None


def file_words_sql(biz: str) -> str:
    """How many of the query's words (parameter qs: one tsquery per word) each file row
    already read through the reader's guarded view (parameter hs: their handles) holds in
    its name and folder (the table's ``words``) or its text, read as ``search_sql`` reads it
    (the row's own object and version, unmarked fields, ``ai_ok``): the files' any-word
    rank. It ranks rows the reader was shown; it never adds one."""
    return (f"SELECT b.handle, count(DISTINCT t.i)::int FROM {biz}.sharepoint_files b "
            "CROSS JOIN unnest(%(qs)s::text[]) WITH ORDINALITY t(q, i) "
            "WHERE b.handle = ANY(%(hs)s::text[]) AND (b.words @@ t.q::tsquery OR (b.ai_ok "
            "AND EXISTS (SELECT 1 FROM ontology.text_fields fd JOIN ontology.text_chunks c "
            "ON c.field_id = fd.field_id JOIN ontology.chunk_words w ON w.chunk_id = "
            "c.chunk_id WHERE fd.version_handle = b.handle AND fd.object_id = "
            "b.object_ids[1] AND fd.markings = '[]' AND w.words @@ t.q::tsquery))) "
            "GROUP BY b.handle")


def words_held(row: Sequence[Any], words: Sequence[str]) -> int:
    """How many of the query ``words`` a search row holds in its title, sender and quoted
    chunk (a word's first letters, so a plural or tense still counts): the any-word
    match's rank."""
    view, handle, title, sender, _at, _dom, _addr, body, *_ = row
    text = " ".join(str(v) for v in (title, sender) if v).casefold()
    if body is not None:
        try:
            text += " " + zlib.decompress(bytes(body)).decode("utf-8", "replace").casefold()
        except zlib.error:
            pass
    stems = {w.casefold()[:max(4, len(w) - 2)] for w in words}
    # at a word's start: "mouth" is not held by "amount"
    return sum(1 for s in stems if re.search(r"(?<!\w)" + re.escape(s), text))


def meaning_sql(views: Sequence[str], *, guarded: str, biz: str, party_kind: str | None,
                since: bool, until: bool, teams_members: bool = False) -> str:
    """The rows of ``views`` the reader's guarded views hold for the objects a meaning
    search ranked (parameter ids: their object ids; q: the tsquery whose chunk is quoted
    first; q_all: the word search's own every-word tsquery), each with its quoted chunk
    and, last, whether the word search matches it (its header or its text, by
    ``search_sql``'s rule: a later word page lists such a row) and its object id: the same
    door as ``search_sql``, so a meaning hit is never a row the word search could not have
    shown this reader. A file's text is matched only once read for Freightcom (``ai_ok``),
    as in ``search_sql``."""
    parts = []
    for view in views:
        kind, when, _ = VIEWS[view]
        if party_kind is not None and not (view == "emails"
                                           or (teams_members and view == "teams_messages")):
            continue
        # the ranked objects' rows by the table's object id index (an init plan), then
        # read through the view by handle
        ok = " AND b.ai_ok" if view in SEARCH_ONLY else ""
        conds = [f"e.handle = ANY(ARRAY(SELECT b.handle FROM {biz}.{view} b WHERE "
                 f"b.object_ids[1] = ANY(%(ids)s::text[]){ok}))", f"e.{when} IS NOT NULL"]
        if party_kind is not None:
            conds.append(_PARTY[party_kind])
        conds += ([f"e.{when} >= %(since)s"] if since else []) + (
            [f"e.{when} < %(until)s"] if until else [])
        oid = f"(SELECT b.object_ids[1] FROM {biz}.{view} b WHERE b.handle = e.handle)"
        every = (f"(EXISTS (SELECT 1 FROM {biz}.{view} b WHERE b.handle = e.handle AND "
                 "b.words @@ %(q_all)s::tsquery) OR EXISTS (SELECT 1 FROM "
                 "ontology.text_fields fd JOIN ontology.text_chunks c ON c.field_id = "
                 "fd.field_id JOIN ontology.chunk_words w ON w.chunk_id = c.chunk_id JOIN "
                 f"{biz}.{view} b ON b.handle = fd.version_handle AND b.object_ids[1] = "
                 "fd.object_id WHERE b.handle = e.handle AND w.words @@ %(q_all)s::tsquery "
                 f"AND fd.markings = '[]'{ok}))")
        parts.append(f"(SELECT {_cols(view, teams_members=teams_members, with_dedup=True)}, "
                     f"0 AS tier, {every} AS every, {oid} AS oid FROM "
                     f"{_door(guarded, view)} e WHERE "
                     + " AND ".join(conds) + ")")
    if not parts:
        return ""
    return _quoted(" UNION ALL ".join(parts), views, biz, query=True, meaning=True,
                   guarded=guarded, party_kind=party_kind, since=since, until=until)


_PARTY = {"address": "e.addresses @> ARRAY[%(party)s]::text[]",
          "domain": "e.domains @> ARRAY[%(party)s]::text[]",
          "record": "(e.customers && %(party)s::text[] OR e.suppliers && %(party)s::text[])"}


def _cols(view: str, *, teams_members: bool = False, with_dedup: bool = False) -> str:
    """A search row's columns of the guarded view's row ``e``."""
    when = VIEWS[view][1]
    if view == "emails":
        addresses = "e.sender_domain, e.addresses"
    elif teams_members and view == "teams_messages":
        addresses = "NULL::text AS sender_domain, e.addresses"
    else:
        addresses = "NULL::text AS sender_domain, NULL::text[] AS addresses"
    title = ("coalesce(nullif(btrim(e.subject), ''), e.chat_topic)"
             if teams_members and view == "teams_messages"
             else _TITLE.get(view, "e.subject"))
    base = (f"'{view}'::text AS view, e.handle, {title} AS "
            f"title, {_SENDER.get(view, 'e.sender')} AS sender, e.{when} AS at, {addresses}")
    if not with_dedup:
        return base
    if view == "emails":
        return (f"{base}, {_email_dedup_key('e')} AS dedup_key, "
                "nullif(e.message_id, '') AS msg_id")
    return f"{base}, ('h:' || e.handle) AS dedup_key, NULL::text AS msg_id"


def _canonical_email_where(*, guarded: str, biz: str, query: bool, tier: int,
                           party_kind: str | None, since: bool, until: bool,
                           own_text: str | None = None,
                           at_col: str = "e.received_at") -> str:
    """True iff email row ``e`` is the canonical highest-ranked visible copy of its
    message (no other visible matching copy ``dup`` outranks ``e``). Split into TWO
    separate ``NOT EXISTS`` predicates (never an ``OR`` inside one subquery) so Postgres
    pushes ``dup.message_id = e.message_id`` through ``security_barrier`` straight into
    ``emails_ship_message_id_mailbox_idx``. Evaluated BEFORE ``LIMIT %(k_own)s`` so even
    high fan-out threads (15-59 copies) return a full page of distinct emails and never
    repeat copies on continuation pages."""
    dup_dates = (
        (" AND dup.received_at >= %(since)s" if since else "")
        + (" AND dup.received_at < %(until)s" if until else "")
    )
    dup_party = (f" AND {_PARTY[party_kind].replace('e.', 'dup.')}"
                 if party_kind is not None else "")
    newer = f"(dup.received_at > {at_col} OR (dup.received_at = {at_col} AND dup.handle > e.handle))"
    if not query:
        outranks = newer
    else:
        in_tier1 = (f"EXISTS (SELECT 1 FROM {biz}.emails bdup "
                    "WHERE bdup.handle = dup.handle AND bdup.words @@ %(q)s::tsquery)")
        if tier:
            outranks = f"({newer} AND {in_tier1})"
        else:
            dup_text = (own_text.replace("e.handle", "dup.handle") + " IS NOT NULL"
                        if own_text else "true")
            outranks = f"({in_tier1} OR ({newer} AND {dup_text}))"
    mid_check = (
        "(e.message_id IS NULL OR e.message_id = '' OR NOT EXISTS ("
        f"SELECT 1 FROM {_door(guarded, 'emails')} dup "
        "WHERE dup.message_id = e.message_id "
        "AND dup.handle <> e.handle "
        "AND dup.received_at IS NOT NULL "
        f"{dup_dates}{dup_party} AND {outranks}))"
    )
    sig_check = (
        "((e.message_id IS NOT NULL AND e.message_id <> '') "
        "OR (nullif(btrim(e.sender), '') IS NULL AND nullif(btrim(e.subject), '') IS NULL) "
        "OR NOT EXISTS ("
        f"SELECT 1 FROM {_door(guarded, 'emails')} dup "
        "WHERE (dup.message_id IS NULL OR dup.message_id = '') "
        "AND dup.handle <> e.handle "
        f"AND dup.received_at >= (date_trunc('minute', {at_col} AT TIME ZONE 'UTC') AT TIME ZONE 'UTC') "
        f"AND dup.received_at < (date_trunc('minute', {at_col} AT TIME ZONE 'UTC') AT TIME ZONE 'UTC') + interval '1 minute' "
        "AND coalesce(lower(btrim(dup.sender)), '') = coalesce(lower(btrim(e.sender)), '') "
        "AND coalesce(lower(btrim(dup.subject)), '') = coalesce(lower(btrim(e.subject)), '') "
        f"{dup_dates}{dup_party} AND {outranks}))"
    )
    return f"({mid_check} AND {sig_check})"


def _email_copies_expr(*, guarded: str, biz: str, query: bool,
                       party_kind: str | None, since: bool, until: bool,
                       own_text: str | None = None) -> str:
    """Count of visible matching mailbox copies for one winning row ``y`` (evaluated only
    on the final ``<= k`` rows via ``emails_ship_message_id_mailbox_idx``)."""
    dup_dates = (
        (" AND dup.received_at >= %(since)s" if since else "")
        + (" AND dup.received_at < %(until)s" if until else "")
    )
    dup_party = (f" AND {_PARTY[party_kind].replace('e.', 'dup.')}"
                 if party_kind is not None else "")
    dup_q = ""
    if query:
        in_tier1 = (f"EXISTS (SELECT 1 FROM {biz}.emails bdup "
                    "WHERE bdup.handle = dup.handle AND bdup.words @@ %(q)s::tsquery)")
        if own_text:
            dup_text = own_text.replace("e.handle", "dup.handle") + " IS NOT NULL"
            dup_q = f" AND ({in_tier1} OR {dup_text})"
        else:
            dup_q = f" AND {in_tier1}"
    return (
        "CASE "
        "WHEN y.view <> 'emails' THEN 1 "
        "WHEN y.msg_id IS NOT NULL THEN ("
        f"SELECT count(*)::int FROM {_door(guarded, 'emails')} dup "
        "WHERE dup.message_id = y.msg_id AND dup.received_at IS NOT NULL"
        f"{dup_dates}{dup_party}{dup_q}) "
        "WHEN nullif(btrim(y.sender), '') IS NOT NULL OR nullif(btrim(y.title), '') IS NOT NULL THEN ("
        f"SELECT count(*)::int FROM {_door(guarded, 'emails')} dup "
        "WHERE (dup.message_id IS NULL OR dup.message_id = '') "
        "AND dup.received_at >= (date_trunc('minute', y.at AT TIME ZONE 'UTC') AT TIME ZONE 'UTC') "
        "AND dup.received_at < (date_trunc('minute', y.at AT TIME ZONE 'UTC') AT TIME ZONE 'UTC') + interval '1 minute' "
        "AND coalesce(lower(btrim(dup.sender)), '') = coalesce(lower(btrim(y.sender)), '') "
        "AND coalesce(lower(btrim(dup.subject)), '') = coalesce(lower(btrim(y.title)), '')"
        f"{dup_dates}{dup_party}{dup_q}) "
        "ELSE 1 END"
    )


def _quoted(union: str, views: Sequence[str], biz: str, *, query: bool,
            meaning: bool = False, guarded: str = "",
            party_kind: str | None = None, since: bool = False,
            until: bool = False, email_own_text: str | None = None) -> str:
    """The rows of ``union`` (tier, date, handle descending; the first ``k``, or every
    one with its object id last for ``meaning``), preserving ``copies`` count across
    visible multi-mailbox copies, each with its quoted chunk: one holding the query words
    (q) first."""
    best = ("ORDER BY (w.words @@ %(q)s::tsquery) DESC, fd.field_id, c.start"
            if query else "ORDER BY fd.field_id, c.start")
    if meaning:
        # Meaning queries read a bounded candidate pool (%(ids)s): collapse copies here,
        # ranking by semantic rank (array_position) first so a lower-ranked copy never
        # bumps a rank-1 hit out of ``held``, and joining text_fields via biz.emails
        # object_ids[1] (indexed on text_fields_by_object, zero Seq Scan).
        inner = (
            "SELECT d.* FROM ("
            "SELECT g.*, row_number() OVER ("
            "PARTITION BY g.view, g.dedup_key "
            "ORDER BY array_position(%(ids)s::text[], g.oid) ASC NULLS LAST, "
            "(CASE WHEN g.copies > 1 AND g.view = 'emails' THEN "
            f"EXISTS (SELECT 1 FROM {biz}.emails bf "
            "JOIN ontology.text_fields fd "
            "ON fd.object_id = bf.object_ids[1] AND fd.version_handle = bf.handle "
            "WHERE bf.handle = g.handle AND fd.markings = '[]') "
            "ELSE true END) DESC, "
            "g.at DESC, g.handle DESC"
            ") AS _rn FROM ("
            "SELECT x.*, count(*) OVER (PARTITION BY x.view, x.dedup_key)::int AS copies, "
            "bool_or(x.every) OVER (PARTITION BY x.view, x.dedup_key) AS _any_every "
            f"FROM ({union}) x"
            ") g) d WHERE d._rn = 1 "
            "ORDER BY d.tier DESC, d.at DESC, d.handle DESC"
        )
        copies_out = "y.copies"
        meaning_out = ", y._any_every AS every, y.oid"
    else:
        inner = (
            f"SELECT * FROM ({union}) x "
            "ORDER BY x.tier DESC, x.at DESC, x.handle DESC LIMIT %(k)s"
        )
        copies_out = (
            f"{_email_copies_expr(guarded=guarded, biz=biz, query=query, party_kind=party_kind, since=since, until=until, own_text=email_own_text)} AS copies"
            if guarded and "emails" in views else "1::int AS copies"
        )
        meaning_out = ""
    return (
        "SELECT y.view, y.handle, y.title, y.sender, y.at, y.sender_domain, y.addresses, "
        f"s.body, s.start, s.sender_class, y.tier, {copies_out}{meaning_out} "
        f"FROM ({inner}) y LEFT JOIN LATERAL ("
        f"SELECT {_body('c.body', 'c.chunk_id')}, c.start, fd.sender_class FROM "
        "ontology.text_fields fd JOIN "
        "ontology.text_chunks c ON c.field_id = fd.field_id LEFT JOIN ontology.chunk_words w "
        "ON w.chunk_id = c.chunk_id WHERE fd.version_handle = y.handle AND fd.object_id IN ("
        + _objects(views, biz, "y") + ") AND fd.markings = '[]' "
        f"{best} LIMIT 1) s ON true ORDER BY y.tier DESC, y.at DESC, y.handle DESC")


def _floor(name: str, top: str | None, founds: Sequence[str], fscope: Sequence[str], *,
           biz: str, view: str, when: str, newest: str, depth: int, kk: str,
           floor_from: str | None = None) -> str:
    """One walk stage's floor (``search_sql``), one row always: the ``walk * depth``-th
    newest row of the table in the dates (``fscope``); no such row (the table holds no
    more) is the floor below every row, with nothing under it (``more`` false). A later
    stage is read only when the stages above it found some rows but fewer than ``k``, as
    many as promise ``k`` within it (found * DEEPER >= k; ``kk``: the view's ``k``), and
    more rows lie below them;
    otherwise its floor is the one above (an empty stage) and a rare word goes straight to
    the word index. A COALESCE in a walk's own condition is not pushed into the guarded
    (security barrier) view, so the floor's columns are never null. ``floor_from``: the relation
    the floor is read from in place of the table (row-level security on: the table-wide dates
    view, ``operating.pg.rls.dates_views``; a floor is a date of the table, never a reader's
    row)."""
    def read(*gate: str) -> str:
        return (f"SELECT e.{when} AS at, e.handle FROM {floor_from or f'{biz}.{view}'} e WHERE "
                + " AND ".join([*gate, *fscope])
                + f" {newest} OFFSET %(walk)s * {depth} - 1 LIMIT 1")
    if top is None:
        return (f"{name} AS MATERIALIZED (SELECT coalesce(x.at, '-infinity') AS at, "
                "coalesce(x.handle, '') AS handle, x.handle IS NOT NULL AS more FROM "
                f"(SELECT 1) o LEFT JOIN LATERAL ({read()}) x ON true)")
    n = " + ".join(f"(SELECT count(*) FROM {f})" for f in founds)
    run = f"t.more AND {n} > 0 AND {n} < {kk} AND ({n}) * {DEEPER} >= {kk}"
    return (f"{name} AS MATERIALIZED (SELECT CASE WHEN g.run THEN coalesce(x.at, '-infinity') "
            "ELSE t.at END AS at, CASE WHEN g.run THEN coalesce(x.handle, '') ELSE t.handle "
            "END AS handle, CASE WHEN g.run THEN x.handle IS NOT NULL ELSE t.more END AS more "
            f"FROM {top} t CROSS JOIN LATERAL (SELECT {run} AS run) g LEFT JOIN LATERAL "
            f"({read('g.run')}) x ON true)")


def _fallback(part: Any, tier: int, scope: Sequence[str], floor: str,
              founds: Sequence[str], *, when: str, match: str, keep: Sequence[str],
              kk: str) -> str:
    """The ``tier`` rows past the walked ones (``search_sql``), from the word index's whole
    match (``match``: handles, bounded by the dates) cut below the last walk stage's floor.
    Read only when the walk found fewer than ``k`` rows and rows lie below the floor (the
    table holds more rows than the walk): both are init plans of a one-time filter, so the
    match itself (an init plan too) is otherwise never run. ARRAY(...): the match is read
    once and the view's rows found by handle; as "IN (...)" the planner, taking the
    reader's rows for one, ran the match again per row of the window (a party search: 25 s
    timeout)."""
    last = f"(SELECT f.at FROM {floor} f)"
    last_h = f"(SELECT f.handle FROM {floor} f)"
    n = " + ".join(f"(SELECT count(*) FROM {f})" for f in founds)
    short = f"{n} < {kk} AND (SELECT f.more FROM {floor} f)"
    return part(tier, [short, *scope, f"(e.{when}, e.handle) < ({last}, {last_h})",
                       f"e.handle = ANY(ARRAY({match} AND b.{when} <= {last}))", *keep])


def _objects(views: Sequence[str], biz: str, row: str) -> str:
    """The object ids of ``row``'s comms row (its view's table by handle): the text read
    for it is its own object's (the object ``ai_ok`` read, ``business_comms._text_ai``)."""
    return " UNION ALL ".join(
        f"SELECT b.object_ids[1] FROM {biz}.{view} b WHERE {row}.view = '{view}' AND "
        f"b.handle = {row}.handle" + (" AND b.ai_ok" if view in SEARCH_ONLY else "")
        for view in views)


def open_sql(views: Sequence[str], *, guarded: str, biz: str,
             teams_members: bool = False) -> str:
    """One row by its handle through the guarded views and its document text (parameter
    h): no visible row, no text."""
    parts = []
    for view in views:
        kind, when, _ = VIEWS[view]
        if view == "emails":
            cols = "e.to_addresses, e.cc_addresses"
            subj = "e.subject"
        elif teams_members and view == "teams_messages":
            cols = "e.members, e.addresses"
            subj = "coalesce(nullif(btrim(e.subject), ''), e.chat_topic)"
        else:
            cols = "NULL::text[], NULL::text[]"
            subj = "e.subject"
        parts.append(f"SELECT '{view}'::text AS view, e.handle, {subj} AS subject, "
                     f"{_SENDER.get(view, 'e.sender')} AS sender, "
                     f"e.{when} AS at, {cols} FROM {_door(guarded, view)} e WHERE e.handle = %(h)s")
    return ("SELECT g.*, t.field_id, t.start, t.body, t.sender_class, t.field_path, "
            "t.text_digest FROM (" + " UNION ALL "
            .join(parts) + " LIMIT 1) g LEFT JOIN LATERAL (SELECT fd.field_id, c.start, "
            f"{_body('c.body', 'c.chunk_id')}, fd.sender_class, fd.field_path, fd.text_digest "
            "FROM ontology.text_fields fd JOIN ontology.text_chunks c "
            "ON c.field_id = fd.field_id WHERE fd.version_handle = g.handle AND fd.object_id IN ("
            + _objects(views, biz, "g") + ") AND fd.markings = '[]') "
            "t ON true ORDER BY t.field_id, t.start")


def live_fields_sql(views: Sequence[str], *, guarded: str, biz: str) -> str:
    """The text fields ``open_sql`` would serve of one row (parameter h) through the
    guarded views, without their stored text: field_id, field_path, text_digest,
    sender_class (the same row, object and unmarked-field filter as ``open_sql``), and the
    row's ``reply_to`` for a Teams message (a channel reply is read under its parent). Read
    when the text comes live (``operating.comms_live_text``), so it holds once the stored
    chunks are gone."""
    parts = []
    for view in views:
        reply = "e.reply_to" if view == "teams_messages" else "NULL::text"
        parts.append(f"SELECT '{view}'::text AS view, e.handle, {reply} AS reply_to FROM "
                     f"{_door(guarded, view)} e WHERE e.handle = %(h)s")
    return ("SELECT fd.field_id, fd.field_path, fd.text_digest, fd.sender_class, g.reply_to "
            "FROM (" + " UNION ALL ".join(parts) + " LIMIT 1) g JOIN ontology.text_fields fd "
            "ON fd.version_handle = g.handle AND fd.object_id IN ("
            + _objects(views, biz, "g") + ") AND fd.markings = '[]' ORDER BY fd.field_id")


def exists_sql(views: Sequence[str], *, biz: str,
               whole: Mapping[str, str] | None = None) -> str:
    """Whether a handle is a comms row at all (then ``open`` answers it, never the old
    read): parameter h. ``whole``: view -> the relation of its whole table's handles to read
    instead (row-level security on: ``operating.pg.rls.dates_views``; under the reader's
    policy another's message would read as no message at all)."""
    whole = whole or {}
    return "SELECT EXISTS (" + " UNION ALL ".join(
        f"SELECT 1 FROM {whole.get(v) or f'{biz}.{v}'} WHERE handle = %(h)s"
        for v in views) + ")"


def _iso(at: Any) -> str | None:
    if not isinstance(at, dt.datetime):
        return None
    at = at if at.tzinfo else at.replace(tzinfo=dt.timezone.utc)
    return at.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _text(value: Any, citation: str, cut: int = 20000) -> dict[str, Any]:
    text = str(value)
    out: dict[str, Any] = {"untrusted_text": text[:cut], "origin": {"citation": citation}}
    if len(text) > cut:
        out["truncated"] = True
    return out


def snippet(body: Any, words: Sequence[str]) -> tuple[str, bool] | None:
    """The body's window around its first matched word (whitespace folded) and whether the
    text goes on before or after it; None: no body, or one that cannot be read."""
    if body is None:
        return None
    try:
        text = zlib.decompress(bytes(body)).decode("utf-8", "replace")
    except zlib.error:
        return None
    return snippet_text(text, words)


def snippet_text(text: str, words: Sequence[str]) -> tuple[str, bool]:
    """``snippet`` of a text already read (a stored body, or one read live:
    ``operating.comms_live_text.snippets``)."""
    low = text.lower()
    at = min((i for i in (low.find(w.lower()) for w in words) if i >= 0), default=0)
    start = max(0, at - SNIPPET_CHARS // 3)
    end = start + SNIPPET_CHARS
    return " ".join(text[start:end].split()), start > 0 or end < len(text)


def hits(rows: Sequence[Sequence[Any]], *, words: Sequence[str], party_: Party | None
         ) -> list[dict[str, Any]]:
    """The statement's rows as ``plx.search`` hits."""
    out = []
    for view, handle, title, sender, at, sender_domain, addresses, body, _start, sclass, \
            *rest in rows:
        copies = (rest[1] if len(rest) >= 2
                  and isinstance(rest[0], int) and not isinstance(rest[0], bool)
                  and isinstance(rest[1], int) and not isinstance(rest[1], bool)
                  else 1)
        hit: dict[str, Any] = {"citation": handle, "kind": VIEWS[view][0],
                               "title": _text(title, handle, 500) if title else None,
                               "date": _iso(at)}
        if copies > 1:
            hit["copies"] = copies
        cls = sclass if sclass in ("internal", "external") else "unknown"
        hit["sender"] = ({"address": _text(sender, handle, 300), "sender_class": cls}
                         if sender else {"sender_class": cls})
        got = snippet(body, words)
        hit["snippet"] = None
        if got is not None and got[0]:
            hit["snippet"] = _text(got[0], handle, SNIPPET_CHARS)
            if got[1]:
                hit["snippet"]["truncated"] = True
        if party_ is not None and party_.kind in ("address", "domain"):
            if view == "teams_messages":
                hit["direction"] = "in_chat"
            else:
                mine = (sender == party_.value if party_.kind == "address"
                        else sender_domain == party_.value)
                hit["direction"] = "from_them" if mine else "to_them"
            hit["matched_by"] = party_.kind
        out.append(hit)
    return out


def attachment_hits(rows: Sequence[Sequence[Any]], *, words: Sequence[str],
                    party_: Party | None, depth: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Keep the mail hit and its cursor. Only a verified file version can cite its snippet."""
    from integrations.graph_evidence import mail_attachment_citation, parse_mail_attachment_citation

    out = hits(rows, words=words, party_=party_)
    verified = depth.get("verified_attachments") or ()
    for row, hit in zip(rows, out):
        if len(row) == 12 and (row[-1], row[-2]) in depth.get("stale_attachments", ()):
            # Keep the mail and its cursor. Never quote another file version as
            # the body of this message or evidence about the current attachment.
            hit["match"] = "indexed attachment version differs from the readable file"
            hit["snippet"] = None
            continue
        hit["match"] = "every word, in an attachment's text"
        if row[0] != "emails" or not hit["snippet"] or len(row) != 12:
            continue
        version, oid = row[-2:]
        if (not isinstance(version, str) or not isinstance(oid, str)
                or (oid, version) not in verified):
            continue
        try:
            parsed = parse_mail_attachment_citation(version)
        except ValueError:
            continue
        if (parsed["message_citation"] == hit["citation"]
                and mail_attachment_citation(hit["citation"], parsed["attachment_id"],
                                             parsed["sha256"]) == version):
            hit["snippet"]["origin"] = {"citation": version}
    return out


def attach_cursor(hit_row: Optional[Sequence[Any]]) -> str:
    """The cursor after ``hit_row`` in the stream of mail holding the words only in an
    attachment's text: ``a1:<date>|<handle>`` (the next page lists the ones older); None:
    the stream's start (past every date)."""
    if hit_row is None:
        return "a1:9999-12-31T00:00:00+00:00|~"
    return "a1:" + hit_row[4].astimezone(dt.timezone.utc).isoformat() + "|" + hit_row[1]


def read_attach_cursor(text: str) -> tuple[dt.datetime, str]:
    """(date, handle) of an ``attach_cursor``; anything else is refused."""
    found = re.fullmatch(r"a1:([0-9T:.+-]+)\|(.+)", text) if isinstance(text, str) else None
    if found is None:
        raise SearchInputError("not a cursor of this search")
    try:
        at = dt.datetime.fromisoformat(found.group(1))
    except ValueError:
        raise SearchInputError("not a cursor of this search") from None
    if at.tzinfo is None:
        raise SearchInputError("not a cursor of this search")
    return at, found.group(2)


def meaning_cursor(few: bool, pos: int, words_only: bool = False) -> str:
    """The cursor of the stream of rows past the ones a page showed beyond its word match:
    ``m1:<few 0|1>:<place>`` for the rows close in meaning (the place in the ranking's
    order the next page starts from; ``few``: the first page widened a search with fewer
    than ``WIDEN_BELOW`` word matches, which orders the rows by the words they hold first),
    ``m1:<few>:<place>:w`` for the rows holding SOME of the words when no ranking was had
    (newest first; ``few`` is always 1)."""
    return f"m1:{1 if few else 0}:{int(pos)}" + (":w" if words_only else "")


def read_meaning_cursor(text: str) -> tuple[bool, int, bool]:
    """(few, place, words only) of a ``meaning_cursor``; anything else is refused."""
    found = re.fullmatch(r"m1:([01]):([0-9]{1,6})(:w)?", text) if isinstance(text, str) else None
    if found is None:
        raise SearchInputError("not a cursor of this search")
    return found.group(1) == "1", int(found.group(2)), bool(found.group(3))


# rows a cursor may skip past its returned row (the file rows the item gate refused):
# past this many a search says it stopped (incomplete), never pages without end
MAX_SKIP = 2000


def cursor_of(hit_row: Optional[Sequence[Any]], skip: int = 0) -> str:
    """The cursor after ``hit_row`` (a row this reader was RETURNED; None: the search's
    start) and ``skip`` more rows past it (refused file rows: read again and refused
    again, so none is lost and the cursor never holds a refused row's handle or date):
    ``c1:<tier>|<date>|<handle>[|+<skip>]`` or ``c1:+<skip>`` (``search_sql``)."""
    if hit_row is None:
        return cursor_at(None, None, None, skip)
    return cursor_at(hit_row[10] if len(hit_row) > 10 else 0, hit_row[4], hit_row[1], skip)


def cursor_at(tier: Optional[int], at: Optional[dt.datetime], handle: Optional[str],
              skip: int = 0) -> str:
    """``cursor_of`` from its parts (``read_cursor``'s), ``handle`` None: the start."""
    if handle is None or at is None:
        return f"c1:+{int(skip)}"
    more = f"|+{int(skip)}" if skip else ""
    return f"c1:{1 if tier else 0}|" + at.astimezone(dt.timezone.utc).isoformat() + "|" \
        + handle + more


def read_cursor(text: str) -> tuple[Optional[int], Optional[dt.datetime], Optional[str],
                                     int]:
    """(tier, date, handle, rows to skip) of a ``cursor_of`` cursor (tier, date and handle
    None: from the start); anything else (another search's, or one made before rows were
    ranked by tier) is refused, never read as some other page."""
    bad = SearchInputError("not a cursor of this search")
    if not isinstance(text, str):
        raise bad
    start = re.fullmatch(r"c1:\+([1-9][0-9]{0,5})", text)
    if start:
        skip = int(start.group(1))
        if skip > MAX_SKIP:
            raise bad
        return None, None, None, skip
    skip = 0
    tail = re.search(r"\|\+([1-9][0-9]{0,5})$", text)
    if tail:
        skip, text = int(tail.group(1)), text[:tail.start()]
        if skip > MAX_SKIP:
            raise bad
    parts = text.split("|", 2)
    if len(parts) != 3 or parts[0] not in ("c1:0", "c1:1") or not parts[2]:
        raise bad
    try:
        return int(parts[0][3]), dt.datetime.fromisoformat(parts[1]), parts[2], skip
    except ValueError:
        raise bad from None


def assemble(rows: Sequence[Sequence[Any]]) -> str:
    """One item's document text from its stored pieces (as ``business_comms._text_ai``)."""
    fields: dict[int, str] = {}
    for field, start, body in rows:
        if field is None or body is None:
            continue
        fields[field] = fields.get(field, "")[:start] + zlib.decompress(
            bytes(body)).decode("utf-8", "replace")
    return "\n\n".join(fields[f] for f in sorted(fields))


def near_offset(text: str, words: Sequence[str], most: int) -> int | None:
    """Where a window of ``most`` characters starts to show the first place ``text``
    holds one of ``words`` (a word start, case folded): a quarter of the window before it,
    at a line or word break; None when it holds none of them."""
    found = [m.start() for w in words if w
             for m in [re.search(r"(?<!\w)" + re.escape(w), text, re.IGNORECASE)] if m]
    if not found:
        return None
    at = max(0, min(found) - most // 4)
    if at:
        brk = max(text.rfind("\n", 0, at + 1), text.rfind(" ", 0, at + 1))
        at = brk + 1 if brk >= 0 and min(found) - brk <= most // 2 else at
    return at


# A ``near`` window opens past the item's start; its first part (the newest message of a
# reply, the part that says how a thread came out) is served with it, ahead of the window
# (11-22: Ask opened a supplier's reply at the word "complaint", the window began in the
# quoted history, and the answer "Very happy to hear that!" above it was never shown). The
# head is the text of the first ``HEAD_MAX`` characters without its links (a safety
# notice's link alone is ~900: each is shown as ``LINK_GAP``), at most ``HEAD_WORDS``
# characters and at most half the window (a window under ``HEAD_MIN`` twice: no head).
HEAD_WORDS = 400
HEAD_MIN = 80
HEAD_MAX = 2500
_LINK = re.compile(r"<?(?:https?|mailto):[^\s<>]*>?", re.IGNORECASE)
HEAD_GAP = "\n[...]\n"
LINK_GAP = "<link>"


def head_pieces(text: str, most: int) -> list[tuple[int, int]]:
    """The ``(start, end)`` parts of ``text`` its head serves (``HEAD_WORDS``)."""
    room = min(HEAD_WORDS, most // 2 - len(HEAD_GAP))
    if room < HEAD_MIN:   # a window too small to hold a head as well: none
        return []
    cap, at, out = min(len(text), HEAD_MAX), 0, []
    for m in [*_LINK.finditer(text, 0, cap), None]:
        end = cap if m is None else m.start()
        take = min(end - at, room)
        if take > 0:
            out.append((at, at + take))
            room -= take + len(LINK_GAP)
        if m is None or room <= 0:
            break
        at = m.end()
    return out


def opened(rows: Sequence[Sequence[Any]], *, offset: int, most: int,
           near: Sequence[str] = ()) -> dict[str, Any]:
    """One opened item: its text (every field, joined as ``assemble`` joins them) from
    ``offset`` (with ``near`` words and no offset: from just before the first of them
    the text holds, ``near_offset``; ``near_found`` says whether one was), at most
    ``most`` characters, and what of each field that window served
    (``fields_served``: the field, its text digest, the field's own span served, the
    field's length and where that part starts in ``text``), so the session keeps it as
    it keeps a ``plx.read`` (``mcp_server_evidence._served_texts``). A ``near`` window
    that starts past the item's head serves the head first (``head_pieces``: the first
    ``head_chars`` of ``text``, ending in ``HEAD_GAP``), the window after it, both
    within ``most``."""
    view, handle, subject, sender, at, to, cc = rows[0][:7]
    text = assemble([(r[7], r[8], r[9]) for r in rows])
    found = near_offset(text, near, most) if near and not offset else None
    # (start, end) of ``text`` in the order served, and what is shown after each
    pieces: list[tuple[int, int, str]] = []
    if found is not None:
        offset = found
        head = head_pieces(text, most)
        if head and head[-1][1] < offset:
            pieces = [(a, b, LINK_GAP) for a, b in head]
            pieces[-1] = (*head[-1], HEAD_GAP)
            most -= sum(b - a + len(g) for a, b, g in pieces)
        elif head:   # the place asked about is in the head: the window starts at the top
            offset = 0
    pieces.append((offset, min(len(text), offset + most), ""))
    window = "".join(text[a:b] + gap for a, b, gap in pieces)
    out: dict[str, Any] = {"citation": handle, "kind": VIEWS[view][0],
                           "title": _text(subject, handle, 500) if subject else None,
                           "date": _iso(at),
                           "sender": _text(sender, handle, 300) if sender else None,
                           "text": {"untrusted_text": window, "origin": {"citation": handle}},
                           "text_offset": offset, "text_chars": len(text)}
    if len(pieces) > 1:
        out["head_chars"] = len(window) - (pieces[-1][1] - pieces[-1][0])
    if view == "teams_messages":
        if to:
            out["members"] = list(to)
        if cc:
            out["member_addresses"] = list(cc)
    else:
        if to:
            out["to"] = list(to)
        if cc:
            out["cc"] = list(cc)
    if near and not out.get("near_found"):
        out["near_found"] = found is not None
    if offset + most < len(text):
        out["text"]["truncated"] = True
        out["next_offset"] = offset + most
    if "[Sheet:" in text:
        sheets = [
            {"name": m.group(1).strip(), "offset": m.start()}
            for m in re.finditer(r"^\[Sheet:\s*([^\]]+?)\]\s*$", text, re.MULTILINE)
            if m.group(1).strip()
        ][:40]
        if sheets and (len(sheets) >= 2 or out.get("next_offset") is not None):
            out["sheets"] = sheets
    if not text:
        out["text_note"] = "no readable text is indexed for this item"
    served = []
    named = {r[7]: (r[11], r[12]) for r in rows if r[7] is not None and len(r) > 12}
    shown_at = 0   # where each piece starts in ``window``
    for lo_t, hi_t, gap in pieces:
        at_ = 0
        for field in sorted(named):
            length = len(assemble([(r[7], r[8], r[9]) for r in rows if r[7] == field]))
            lo, hi = max(lo_t, at_), min(hi_t, at_ + length)
            if hi > lo and isinstance(named[field][0], str):
                served.append({"field": named[field][0], "version": named[field][1],
                               "offset": lo - at_, "chars": hi - lo, "total_chars": length,
                               "at": shown_at + lo - lo_t})
            at_ += length + 2       # the "\n\n" ``assemble`` joins fields with
        shown_at += hi_t - lo_t + len(gap)
    if served:
        out["fields_served"] = served
    return out


def searched(views: Sequence[str], args: Mapping[str, Any], words: Sequence[str]
             ) -> dict[str, Any]:
    out: dict[str, Any] = {"sources": [VIEWS[v][2] for v in views] or ["graph_mail"]}
    for key in ("since", "until"):
        if args.get(key):
            out[key] = args[key]
    if args.get("participant"):
        out["participants"] = [args["participant"]] if re.match(
            r"^(?:[a-z0-9._%+'-]+@)?[a-z0-9-]+(?:\.[a-z0-9-]+)+$",
            str(args["participant"]).lstrip("@").lower()) else []
        out["participants"] = [p.lstrip("@").lower() for p in out["participants"]]
        if not out["participants"]:
            del out["participants"]
    if words:
        out["queries"] = [" ".join(words)[:200]]
    return out


def depth_said(query: str | None, attach: Mapping[str, Any], *, later: bool,
               attachments: bool, more: bool = False,
               exact_complete: bool = False, exact_returned: int = 0) -> str | None:
    """How deep a search with ``query`` looked, said to the model (``searched.depth``)
    where it did not read every match: the words past ``MAX_TERMS`` (not searched), the
    tier ordering (header matches newest first, then body-only matches newest first) when
    paginated, whether exact every-word matching already finished while only fuzzy/attachment
    extras continue, and the attachment pass. None when the search read everything it was
    asked for."""
    parts = []
    rest = _WORD.findall(query or "")[MAX_TERMS:]
    if rest:
        parts.append(f"only the first {MAX_TERMS} words were searched; not searched: "
                     + " ".join(rest))
    if query and more:
        parts.append("pages list header matches newest first, then body-only matches newest first")
    elif query and exact_complete:
        parts.append(f"all {exact_returned} exact every-word matches in this window are shown; "
                     "next_cursor continues only widened/meaning or attachment-only extras")
    if query and attachments:
        if later:
            parts.append("this later page lists the word matches only: mail holding the "
                         "words only in an attachment's text continues by its own cursor "
                         "(completeness.continue); matches close in meaning are on the "
                         "first page")
        elif attach.get("unread"):
            parts.append("attachment text search was incomplete, so mail holding the "
                         "words only in an attachment may be missing")
    return "; ".join(parts)[:600] or None


__all__ = ["Party", "SEARCH_ONLY", "depth_said", "SearchInputError", "VIEWS", "assemble", "stem_tsquery",
           "attachment_blocked_sql", "attachment_dates", "attachment_hits", "attach_cursor", "attach_walks", "read_attach_cursor", "attachment_floor_sql", "attachment_mails_sql", "attachment_siblings_sql", "attachment_sql", "listed_sql", "cursor_of", "exists_sql", "file_words_sql",
           "meaning_cursor", "read_meaning_cursor", "meaning_sql", "tsquery_any", "words_held",
           "hits", "instant", "open_sql", "opened", "party", "present", "read_cursor",
           "search_sql", "searched", "snippet", "teams_members_ready", "terms", "tsquery"]
