"""The query results an Ask answer cites (``sql://<id>``), kept as long as the answer is and
opened as a page a business reader can follow: how the figure was worked out, the result,
and the records behind it, each opening in its own system.

``plx.sql`` holds a result's rows only in the reading session's own host (``RESULTS``, in
memory, the last few reads of that session): once the answer is given, nothing served its
``sql://`` handle, so every cited query result read as not found (12-02 quality watch: all
three revenue answers, a PO's open state, a batch's realized date). Here the answer's own
record of each result it read (its ``cited`` tables: the statement, the columns and the rows
the session got) is kept under the result's id when the answer is kept (``keep``), beside
the work log and as durable as it.

Opening one (``open_source``) is decided as a kept answer turn is (``kept_turns``):
- only the reader the answer was given to opens it; anyone else reads it as not found
  (no existence oracle);
- the rows are shown as the answer read them only while the reader's permission door is
  the one it was read under (``door_mark``); after any change, or when the answer kept only
  some of the rows, the statement is read again as the reader now (``insights.read_sql``:
  their door, every row), and the page says so;
- the records behind it are read as the reader now, through the same door, a page at a time
  with every page reachable (``text_offset``): a record they may not read is never listed.

The statement itself is always in the payload: the app shows it to Advanced readers only, as
Insights does; everyone else reads it in words (``conditions``)."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

from . import models as m
from .errors import RecordNotFound

LOG = logging.getLogger("operator_api.ask_queries")

RECORDS_PAGE = 200      # records shown per page; ``records_next`` reaches every one
_RID = re.compile(r"^sql://([0-9a-f]{20})$")
_LOCK = threading.Lock()
_STORES: dict[str, "QueryStore"] = {}


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def rid_of(handle: Any) -> Optional[str]:
    """The result id of a kept-able ``sql://`` handle (``plx.sql``'s 20 hex digits); None
    for anything else (a row reference, a made-up handle)."""
    got = _RID.match(str(handle or ""))
    return got.group(1) if got else None


class QueryStore:
    """``<state>/ask-queries/queries.sqlite`` (0600 in a 0700 folder), one row per result."""

    def __init__(self, directory: Path) -> None:
        from operating import declared_schema
        from operating.declared_schema import ask_queries as schema
        from operating.file_modes import keep_private, make_absent
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        keep_private(directory, 0o700)
        self.path = directory / "queries.sqlite"
        make_absent(self.path, 0o600)
        keep_private(self.path, 0o600)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), timeout=30, check_same_thread=False,
                                     isolation_level=None)
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.row_factory = sqlite3.Row
        declared_schema.apply(self._conn, schema)

    def put(self, row: Mapping[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO query (rid, at, reader, door_mark, answer_id, about, "
                "statement, columns, rows, records, as_of, measure) VALUES (?, ?, ?, ?, ?, ?, "
                "?, ?, ?, ?, ?, ?)",
                (row["rid"], row["at"], row["reader"], row.get("door_mark"),
                 row.get("answer_id"), row["about"], row["statement"],
                 json.dumps(row["columns"]), json.dumps(row["rows"]), int(row["records"]),
                 row.get("as_of"), json.dumps(row["measure"]) if row.get("measure") else None))
            if row.get("described"):
                self._conn.execute("INSERT OR IGNORE INTO described (rid, words) VALUES (?, ?)",
                                   (row["rid"], row["described"]))

    def get(self, rid: str) -> Optional[dict[str, Any]]:
        with self._lock:
            got = self._conn.execute("SELECT * FROM query WHERE rid = ?", (rid,)).fetchone()
        if got is None:
            return None
        out = dict(got)
        with self._lock:
            said = self._conn.execute("SELECT words FROM described WHERE rid = ?",
                                      (rid,)).fetchone()
        out["described"] = said[0] if said is not None else None
        out["columns"] = json.loads(out["columns"])
        out["rows"] = json.loads(out["rows"])
        out["measure"] = json.loads(out["measure"]) if out.get("measure") else None
        return out

    def door_parts(self, mark: str) -> Optional[dict[str, Any]]:
        """The door's parts kept under ``mark`` (``ask_reopen_door``), or None."""
        with self._lock:
            got = self._conn.execute("SELECT reader, body FROM door_parts WHERE mark = ?",
                                     (mark,)).fetchone()
        return dict(got) if got is not None else None

    def put_door_parts(self, mark: str, reader: str, body: bytes) -> None:
        with self._lock:
            self._conn.execute("INSERT OR IGNORE INTO door_parts (mark, reader, at, body) "
                               "VALUES (?, ?, ?, ?)", (mark, reader, _iso_now(), body))

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def store_for(backend: Any) -> Optional[QueryStore]:
    """The store under the backend's state directory (one per directory); None without one."""
    state = getattr(backend, "state_dir", None) or getattr(
        getattr(backend, "agent_ask", None), "state_dir", None)
    if not state:
        return None
    directory = Path(state) / "ask-queries"
    with _LOCK:
        got = _STORES.get(str(directory))
        if got is None:
            got = _STORES[str(directory)] = QueryStore(directory)
        return got


# ---------------------------------------------------------------------------- keeping

_UNSAFE_TALLY_SQL = re.compile(r"\b(?:group\s+by|distinct|limit|union)\b", re.I)


def _tally_from_table(table: Mapping[str, Any]) -> Optional[dict[str, int]]:
    """Fast-path ``source_systems`` tally computed directly from a cited table's own exact
    rows when the statement is a single-view non-grouped/non-distinct/non-limited/non-union
    SELECT with ``source_systems`` selected and all rows present (0 ms, no extra PG call)."""
    cols = [str(c) for c in (table.get("columns") or ())]
    if "source_systems" not in cols:
        return None
    rows = table.get("rows")
    if not isinstance(rows, list) or not rows:
        return None
    profile = table.get("profile") if isinstance(table.get("profile"), Mapping) else {}
    if profile:
        if not profile.get("exact") or profile.get("grouped_by"):
            return None
        rows_read = profile.get("rows_read")
        if isinstance(rows_read, int) and len(rows) < rows_read:
            return None
    else:
        records = table.get("records")
        if isinstance(records, int) and len(rows) < records:
            return None
    query = str(table.get("query") or "")
    if not query or _UNSAFE_TALLY_SQL.search(query):
        return None
    from operating.pg import business_views as bv
    trace = traced(query, tuple(bv.VIEWS))
    if trace is None or trace.get("grouped_by"):
        return None
    idx = cols.index("source_systems")
    tally: dict[str, int] = {}
    for row in rows:
        if isinstance(row, (list, tuple)) and idx < len(row):
            for name in _systems_in(row[idx]):
                tally[name] = tally.get(name, 0) + 1
    return tally or None


_SAVED = re.compile(r"(sql://[0-9a-f]{20})#saved=(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.([0-9a-f]{64})")
_SAVED_LABEL = "Saved query row"
_SAVED_NOTE = "The query didn’t identify a single original record."


def saved_row(handle: str) -> Optional[tuple[str, int, int]]:
    """Result, saved slot and original absolute row number. These never grant access."""
    match = _SAVED.fullmatch(handle)
    if match is None:
        return None
    try:
        return match[1], int(match[2]), int(match[3])
    except ValueError:
        return None


def _row_handle(saved: Mapping[str, Any], slot: int, offset: int) -> Optional[str]:
    """Bind the link to the row as stored, including its column labels and provenance."""
    rows, columns = saved.get("rows"), saved.get("columns")
    if not isinstance(rows, list) or not 0 <= slot < len(rows):
        return None
    row = rows[slot]
    if not (isinstance(row, list) and isinstance(columns, list) and columns
            and len(row) == len(columns)):
        return None
    body = [saved["rid"], saved["at"], saved.get("as_of"), saved["statement"],
            columns, slot, offset, row]
    digest = hashlib.sha256(json.dumps(body).encode()).hexdigest()
    return f"sql://{saved['rid']}#saved={slot}.{offset}.{digest}"


def _row_links(store: QueryStore, reader: Any, mark: str, table: Mapping[str, Any],
               slots: set[tuple[int, int]]) -> dict[tuple[int, int], str]:
    # INSERT OR IGNORE can retain a prior copy. Check the actual saved result once
    # before advertising any links. Never issue a new read of the underlying data.
    rid = rid_of(table["result"])
    saved = store.get(rid) if rid else None
    if (not saved or saved["reader"] != reader.key or saved.get("door_mark") != mark
            or saved["statement"] != table["query"] or saved.get("as_of") != table.get("as_of")
            or saved["columns"] != table.get("columns")):
        return {}
    rows = table.get("rows") or []
    links = {}
    for slot, offset in slots:
        handle = _row_handle(saved, slot, offset)
        if handle and 0 <= slot < len(rows) and rows[slot] == saved["rows"][slot]:
            links[(slot, offset)] = handle
    return links


def keep(backend: Any, reader: Any, answer: Any, door_mark: Optional[str]
         ) -> dict[str, dict[str, Any]]:
    """Keep every query result the answer cites a table of (``CitedTable.result``) for its
    reader; returns ``{handle: {"systems", "words"}}`` for each one kept: the systems its
    records are held in (read as the reader, ``view_systems``; None when not known) and the
    figure's working in plain words (``describe``). A failure is logged and leaves that
    handle out (``finish`` says it does not open), never fails the answer."""
    from concurrent.futures import ThreadPoolExecutor

    data = answer.model_dump(mode="json") if hasattr(answer, "model_dump") else dict(answer)
    tables = [t for t in data.get("cited") or () if isinstance(t, Mapping)
              and rid_of(t.get("result")) and isinstance(t.get("query"), str)]
    if not tables:
        return {}
    try:
        store = store_for(backend)
    except (OSError, sqlite3.Error) as error:
        LOG.error("ask queries: the store could not be opened (%s: %s); the answer's query "
                  "results will not open", type(error).__name__, error)
        return {}
    if store is None:
        LOG.warning("ask queries: no state directory; the answer's query results will not open")
        return {}
    has_evidence = "evidence" in data and isinstance(data.get("evidence"), list)
    ev_rids = (
        {str(it.get("handle") or "") for it in data["evidence"]
         if isinstance(it, Mapping) and str(it.get("handle") or "").startswith("sql://")}
        if has_evidence else None
    )
    requested: dict[str, set[tuple[int, int]]] = {}
    if door_mark and reader.key:
        for item in getattr(answer, "evidence", ()) or ():
            origin = getattr(item, "_query_row", None)
            if origin:
                requested.setdefault(origin[0], set()).add((origin[1], origin[2]))
    stored: list[Mapping[str, Any]] = []
    for t in tables:
        try:
            store.put({"rid": rid_of(t["result"]), "at": _iso_now(), "reader": reader.key,
                       "door_mark": door_mark, "answer_id": data.get("answer_id"),
                       "about": str(t.get("about") or ""), "statement": t["query"],
                       "described": t.get("described"),
                       "columns": list(t.get("columns") or []),
                       "rows": list(t.get("rows") or []),
                       "records": int(t.get("records") or len(t.get("rows") or [])),
                       "as_of": t.get("as_of"), "measure": t.get("measure")})
            stored.append(t)
        except (sqlite3.Error, TypeError, ValueError) as error:
            LOG.error("ask queries: %s not kept (%s: %s)", t.get("result"),
                      type(error).__name__, error)
            continue

    tallies: dict[str, Optional[dict[str, int]]] = {}
    need_pg: list[Mapping[str, Any]] = []
    for t in stored:
        res_id = t["result"]
        if ev_rids is not None and res_id not in ev_rids:
            tallies[res_id] = None
            continue
        inline = _tally_from_table(t)
        if inline is not None:
            tallies[res_id] = inline
        else:
            need_pg.append(t)

    if len(need_pg) == 1:
        t0 = need_pg[0]
        tallies[t0["result"]] = view_systems(backend, reader, t0["query"])
    elif len(need_pg) > 1:
        with ThreadPoolExecutor(max_workers=min(4, len(need_pg)),
                                thread_name_prefix="ask-queries-sys") as pool:
            futs = [(t["result"], pool.submit(view_systems, backend, reader, t["query"]))
                    for t in need_pg]
            for res_id, fut in futs:
                try:
                    tallies[res_id] = fut.result()
                except Exception:  # noqa: BLE001 - fail-open to unknown system
                    tallies[res_id] = None

    kept: dict[str, dict[str, Any]] = {}
    for t in stored:
        tally = tallies.get(t["result"])
        systems = ordered_systems(tally) if tally else None
        kept[t["result"]] = {"systems": systems, "system": system_of_tally(tally or {}),
                             "words": describe(t["query"], list(t.get("columns") or []),
                                               systems)}
        slots = requested.get(t["result"])
        if slots and door_mark:
            try:
                kept[t["result"]]["row_links"] = _row_links(store, reader, door_mark, t, slots)
            except (sqlite3.Error, TypeError, ValueError) as error:
                LOG.warning("ask queries: saved row links unavailable (%s)", type(error).__name__)
    return kept


NOT_KEPT = ("This result was not kept with the answer (its statement could not be kept or is "
            "not known), so it does not open.")


def finish(answer: Any, kept: Mapping[str, Mapping[str, Any]], advanced: bool) -> Any:
    """The answer's cited query results as its reader sees them: one kept opens (its link
    stays), its system is the systems its records are held in (never a view's guess: one
    system, that one; several, the one holding most of them, the rest named in its words; a
    tie or not known, ``Query``), and a reader who is not Advanced
    reads what it covers in plain words, never the statement's text; one not kept has no
    link and says why."""
    items = getattr(answer, "evidence", None)
    if not items:
        return answer
    changed = False
    out = []
    for it in items:
        h = getattr(it, "handle", "")
        origin = getattr(it, "_query_row", None)
        if (origin and h.startswith("record://") and not it.open_url and not it.external_url):
            rid, slot, offset = origin
            row = kept.get(rid, {}).get("row_links", {}).get((slot, offset))
            if row:
                from .serving import open_url
                it = it.model_copy(update={
                    "handle": row, "open_url": open_url(row), "system": "Query",
                    "kind": _SAVED_LABEL, "title": f"{_SAVED_LABEL} · {it.title}",
                    "no_link": _SAVED_NOTE, "opens_copy": True, "copy_label": _SAVED_LABEL,
                    "external_label": None,
                })
                changed = True
        if not h.startswith("sql://"):
            out.append(it)
            continue
        got = kept.get(h)
        update: dict[str, Any] = {}
        if got is None:
            if getattr(it, "open_url", None):
                update.update(open_url=None, no_link=NOT_KEPT)
            if it.system != "Query":
                update["system"] = "Query"
            if not advanced:
                update["excerpt"] = None
        else:
            update["system"] = got.get("system") or "Query"
            # every reader's card says it in words (owner 12-05: never a statement's text
            # under an answer); an Advanced reader opens the statement on its page
            if got.get("words"):
                update["excerpt"] = got.get("words")
        if update:
            it = it.model_copy(update=update)
            changed = True
        out.append(it)
    return answer.model_copy(update={"evidence": out}) if changed else answer


def _get(o: Any, k: str) -> Any:
    return o.get(k) if isinstance(o, Mapping) else getattr(o, k, None)


def _put(o: Any, k: str, v: Any) -> None:
    if isinstance(o, dict):
        o[k] = v
    else:
        setattr(o, k, v)


def _kept_inspect(answer: Any, cited: Sequence[Any]) -> None:
    """A turn kept before the answer's untraced figures were sorted (``ask_inspect.kept``):
    sorted now against the rows the turn kept. Logged when it cannot be; left as it was."""
    from . import ask_inspect, ask_refs
    got = _get(answer, "inspect")
    if not isinstance(got, Mapping) or "not_found" in got:
        return
    try:
        events = [{"type": "tool_call", "name": ask_inspect.TOOL,
                   "result": {"columns": list(_get(t, "columns") or []),
                              "rows": list(_get(t, "rows") or [])}} for t in cited]
        untraced = [str(u) for u in _get(answer, "untraced") or []]
        _put(answer, "inspect", ask_inspect.kept(
            dict(got), untraced, ask_refs.backing(events) if untraced else None,
            str(_get(answer, "direct_answer") or "")))
    except Exception as error:  # noqa: BLE001 - the kept line stays as it was, logged
        LOG.warning("ask present: kept figure check not sorted (%s)", type(error).__name__)


def present(answer: Any) -> Any:
    """An answer (the payload, or a kept turn's dict) as people read its working: each
    cited query's conditions in words (``work.said``), each agreed measure's plain wording
    (``plain``, from the catalogue) and each query card's words (``describe``), never a
    statement's text. In place; the answer's figures, text and sources are not changed.
    Run on every answer as it is given and on every kept turn as it is reopened (turns kept
    before this existed). A part that cannot be worded keeps what it had, said in the log."""
    if answer is None:
        return answer
    from operating import measures as ms
    cited = _get(answer, "cited") or []
    by_result: dict[str, Any] = {}
    for t in cited:
        sql = _get(t, "query")
        work = _get(t, "work")
        if _get(t, "result"):
            by_result[str(_get(t, "result"))] = t
        if not isinstance(sql, str) or not sql.strip() or work is None:
            continue
        # always worded again: the words are a presentation of the statement, and a turn kept
        # under older wording reads as people read it now
        try:
            _reads, said, grouped = worded(sql, list(_get(t, "columns") or []))
            _put(work, "said", said)
            _put(work, "grouped", grouped)
            _put(work, "parts", worded_parts(sql))
        except Exception as error:  # noqa: BLE001 - its conditions stay unsaid, logged
            LOG.warning("ask present: conditions not worded (%s)", type(error).__name__)
    _kept_inspect(answer, cited)
    # a kept turn's sources stay as they were kept: machine files were judged when it was
    # answered, by file name and folder (``sources_left_out``), and a kept source carries only
    # its display title, which never decides that (a "Price list 2026.11" is a business file)
    from . import ask_backs
    ask_backs.backs(answer)     # what each source backs and where it was read
    for d in _get(answer, "definitions") or []:
        mid = _get(d, "id")
        if mid and not _get(d, "plain"):
            plain = ms.plain_of(str(mid))
            if plain:
                _put(d, "plain", plain)
    for it in _get(answer, "evidence") or []:
        h = str(_get(it, "handle") or "")
        t = by_result.get(h) if h.startswith("sql://") else None
        sql = _get(t, "query") if t is not None else None
        if not isinstance(sql, str) or not sql.strip():
            continue
        system = _get(it, "system")
        cols = list(_get(t, "columns") or [])
        try:
            bare = describe(sql, cols, None)
            had = str(_get(it, "excerpt") or "")
            if had.lower().endswith(bare.lower()):
                continue        # already its words (``finish``), with the systems it holds
            words = describe(sql, cols, [system] if system in SYSTEM_WORDS else None)
        except Exception as error:  # noqa: BLE001 - the card keeps what it had, logged
            LOG.warning("ask present: card not worded (%s)", type(error).__name__)
            continue
        _put(it, "excerpt", words)
    return answer


def mark_unkept(answer: Any, kept: Any) -> Any:
    """``finish`` for an Advanced reader (the statement's own words kept)."""
    return finish(answer, {h: {} for h in kept} if not isinstance(kept, Mapping) else kept,
                  True)


SYSTEM_WORDS = {"Sage": "Sage 300", "BC": "BC", "FileMaker": "FileMaker", "Portal": "Portal"}


SYSTEMS_SEP = " | "


def systems_tally(text: Any) -> dict[str, int]:
    """``{system: records}`` from the ``<source_systems>:<n>`` groups ``systems_select`` reads
    (one record held in two systems counts for both). Empty when nothing was read."""
    out: dict[str, int] = {}
    for part in str(text or "").split(SYSTEMS_SEP):
        value, _, n = part.rpartition(":")
        if not n.strip().isdigit():
            continue
        for name in _systems_in(value):
            out[name] = out.get(name, 0) + int(n)
    return out


def _systems_in(value: Any) -> list[str]:
    from .ask_evidence import _systems_of
    return list(dict.fromkeys(_systems_of(value)))


def systems_select(base: str) -> str:
    """The scalar sub-select that reads, in the statement already reading ``base`` (a CTE of
    the records with their ``source_systems``), how many records each system holds."""
    return (f"(SELECT string_agg(s.v, '{SYSTEMS_SEP}') FROM (SELECT concat(source_systems, "
            f"':', count(*)) AS v FROM {base} GROUP BY source_systems) s)")


def ordered_systems(tally: Mapping[str, int]) -> list[str]:
    return sorted(tally, key=lambda x: list(SYSTEM_WORDS).index(x) if x in SYSTEM_WORDS else 9)


def system_of_tally(tally: Mapping[str, int]) -> str:
    """The one system a result's chip names: the only system holding its records, else the
    system holding the most of them (the others are named in its words), else ``Query``
    (none known, or two holding the same number)."""
    if not tally:
        return "Query"
    top = sorted(tally.values(), reverse=True)
    if len(top) > 1 and top[0] == top[1]:
        return "Query"
    return next(k for k, v in tally.items() if v == top[0])


def view_systems(backend: Any, reader: Any, sql: str) -> Optional[dict[str, int]]:
    """``{system: records}`` the records behind a traced statement are held in (their
    ``source_systems``), read as the reader through their door; None when the statement is
    not traced to one view, the view has no systems column, or the read fails (logged)."""
    from operating.pg import business_views as bv
    from . import insights
    from .errors import UserFacing
    trace = traced(sql, tuple(bv.VIEWS))
    if trace is None or "source_systems" not in {c.name for c in bv.VIEWS[trace["view"]].cols}:
        return None
    where = f" WHERE {trace['where']}" if trace.get("where") else ""
    try:
        got = insights.read_sql(
            backend, reader, f"SELECT source_systems, count(*) AS records FROM "
                             f"{trace['from']}{where} GROUP BY source_systems")
    except (UserFacing, LookupError, ValueError, TimeoutError) as error:
        LOG.warning("ask queries: the systems behind a result were not read (%s: %s)",
                    type(error).__name__, getattr(error, "message", error))
        return None
    tally: dict[str, int] = {}
    for r in _rows_of(got):
        n = int(r[1] or 0) if len(r) > 1 and str(r[1] or "0").isdigit() else 0
        for name in _systems_in(r[0] if r else None):
            tally[name] = tally.get(name, 0) + n
    return tally


# ---------------------------------------------------------------------------- the words

_OPS = {"=": "is", "<>": "is not", "!=": "is not"}
_DATE_OPS = {">=": "is on or after", ">": "is after", "<": "is before", "<=": "is on or before"}
_NUM_OPS = {">=": "is at least", ">": "is more than", "<": "is less than", "<=": "is at most"}
_DATE_TEXT = re.compile(r"^\d{4}-\d{2}-\d{2}")


def words_of(name: str) -> str:
    """A column or view name as words (``invoice_date`` -> ``invoice date``)."""
    return str(name).rsplit(".", 1)[-1].strip('"').replace("_", " ").strip()


def _literal(tok: Any) -> Optional[str]:
    if tok.kind == "string":
        return tok.text[1:-1].replace("''", "'")
    if tok.kind == "number":
        return tok.text
    if tok.kind == "word" and tok.text.lower() in ("true", "false"):
        return "yes" if tok.text.lower() == "true" else "no"
    return None


def _ident(toks: Sequence[Any]) -> Optional[str]:
    """A column named alone (``col``, ``t.col``, ``"col"``) as words; None for anything else."""
    parts = [t for t in toks if not (t.kind == "punct" and t.text == ".")]
    if not parts or len(parts) > 2 or any(t.kind not in ("word", "qident") for t in parts):
        return None
    if len(toks) != 2 * len(parts) - 1:
        return None
    return words_of(parts[-1].text)


def _op_at(toks: Sequence[Any], i: int) -> Optional[tuple[str, int]]:
    """The comparison operator starting at token ``i`` (``=``, ``<>``, ``!=``, ``<``, ``<=``,
    ``>``, ``>=``; a two-character one is two touching tokens) and its length in tokens."""
    t = toks[i]
    if t.kind != "punct" or t.text not in "=<>!":
        return None
    nxt = toks[i + 1] if i + 1 < len(toks) else None
    if nxt is not None and nxt.kind == "punct" and nxt.start == t.end and \
            t.text + nxt.text in ("<=", ">=", "<>", "!="):
        return t.text + nxt.text, 2
    return (t.text, 1) if t.text in "=<>" else None


def condition_words(text: str) -> str:
    """One condition of a WHERE clause (``sql_work.filters``) in words, when it is one of the
    plain shapes (a column compared with a value, in a list, empty or not, between two
    values, matching a pattern, a yes/no column); otherwise which columns it looks at and
    that the exact rule is in the statement."""
    from operating import sql_work
    toks = list(sql_work.tokens(text) or [])
    neg = False
    while toks:   # outer brackets, NOTs, and trailing IS [NOT] TRUE/FALSE: ((pilot) IS NOT TRUE)
        if len(toks) >= 2 and toks[0].text == "(" and toks[-1].text == ")" and \
                _balanced(toks[1:-1]):
            toks = toks[1:-1]
        elif toks[0].kind == "word" and toks[0].text.lower() == "not":
            neg, toks = not neg, toks[1:]
        elif len(toks) >= 4 and [t.text.lower() for t in toks[-3:] if t.kind == "word"] == ["is", "not", "true"]:
            neg, toks = not neg, toks[:-3]
        elif len(toks) >= 4 and [t.text.lower() for t in toks[-3:] if t.kind == "word"] == ["is", "not", "false"]:
            toks = toks[:-3]
        elif len(toks) >= 3 and [t.text.lower() for t in toks[-2:] if t.kind == "word"] == ["is", "false"]:
            neg, toks = not neg, toks[:-2]
        elif len(toks) >= 3 and [t.text.lower() for t in toks[-2:] if t.kind == "word"] == ["is", "true"]:
            toks = toks[:-2]
        else:
            break
    low = [t.text.lower() if t.kind == "word" else t.text for t in toks]
    said = _plain(toks, low)
    if said is None:
        said = _either(toks)
    if said is None:
        col = _ident(toks)
        if col:
            said, neg = (f"{col} is no", False) if neg else (f"{col} is yes", neg)
    if said is None:
        cols: list[str] = []
        for k, t in enumerate(toks):
            if t.kind in ("word", "qident") and t.text.lower() not in _SQL_WORDS and \
                    not (k + 1 < len(toks) and toks[k + 1].text in ("(", ".")):
                w = words_of(t.text)
                if w and w not in cols:
                    cols.append(w)
        return (FURTHER + (" on " + ", ".join(cols) if cols else "")
                + " (the exact rule is in the statement)")
    return f"not ({said})" if neg else said


# a condition only the statement can say: named by the columns it looks at, counted in a sentence
FURTHER = "a further condition"

# a list of values longer than this is said as its count (never a wall of quoted values)
LISTED_MOST = 3


def _values_said(values: Sequence[Any], joiner: str = "or") -> str:
    """Values as a person reads them: up to ``LISTED_MOST`` named ("1752, 1853 or 1855"),
    more as their count ("one of 11 listed values")."""
    vals = [str(v) for v in values]
    if len(vals) > LISTED_MOST:
        return f"one of {len(vals)} listed values"
    if len(vals) == 1:
        return vals[0]
    return ", ".join(vals[:-1]) + f" {joiner} " + vals[-1]


def _quoted(value: str) -> str:
    return f"\u201c{value}\u201d"


def _contained(pattern: str) -> Optional[str]:
    """The text a ``'%text%'`` pattern looks for, when it is only that."""
    inner = pattern[1:-1]
    if len(pattern) > 2 and pattern[0] == pattern[-1] == "%" and not set("%_") & set(inner):
        return inner
    return None


def _recent(rest: Sequence[Any]) -> Optional[str]:
    """``current_date - 365``, ``now() - interval '12 months'``, ``current_date - interval
    '30 days'``: 'the last 365 days'; None for anything else."""
    low = [t.text.lower() for t in rest]
    if not low or low[0] not in ("current_date", "now", "current_timestamp"):
        return None
    k = 3 if low[:3] == ["now", "(", ")"] else 1
    if len(low) < k + 2 or low[k] != "-":
        return None
    tail = rest[k + 1:]
    if len(tail) == 1 and tail[0].kind == "number":
        n, unit = int(float(tail[0].text)), "day"
    elif len(tail) == 2 and low[k + 1] == "interval" and tail[1].kind == "string":
        got = re.match(r"^\s*(\d+)\s+(day|week|month|year)s?\s*$", str(_literal(tail[1])), re.I)
        if not got:
            return None
        n, unit = int(got.group(1)), got.group(2).lower()
    else:
        return None
    return f"the last {unit}" if n == 1 else f"the last {n} {unit}s"


def _either(toks: Sequence[Any]) -> Optional[str]:
    """``a OR b OR c`` (top level) when every part is a plain shape: 'a or b or c'."""
    parts: list[list[Any]] = [[]]
    depth = 0
    for t in toks:
        if t.kind == "punct" and t.text in "([":
            depth += 1
        elif t.kind == "punct" and t.text in ")]":
            depth -= 1
        if depth == 0 and t.kind == "word" and t.text.lower() == "or":
            parts.append([])
            continue
        parts[-1].append(t)
    if len(parts) < 2 or not all(parts):
        return None
    said = []
    for part in parts:
        low = [t.text.lower() if t.kind == "word" else t.text for t in part]
        got = _plain(part, low) or _ident(part)   # a yes/no column alone: by its name
        if got is None:
            return None
        said.append(got)
    said = list(dict.fromkeys(said))
    lead = _common_lead(said)
    if lead:
        return lead + " or ".join(x[len(lead):] for x in said)
    # a part that is itself a choice ("is a or b") keeps its own "or" apart from the next
    return (", or " if any(" or " in x for x in said) else " or ").join(said)


def _common_lead(said: Sequence[str]) -> Optional[str]:
    """The column and verb every part shares ("name contains "), so it is said once."""
    for verb in (" contains ", " is ", " matches "):
        heads = {x.split(verb, 1)[0] + verb if verb in x else None for x in said}
        if len(heads) == 1 and None not in heads:
            return heads.pop()
    return None


# a typed literal's type word (``DATE '2026-11-01'``): the literal says the value alone
_TYPE_WORDS = frozenset({"date", "timestamp", "timestamptz"})  # guard-ok: SQL's typed-literal keywords (syntax of the statement), not the meaning of any business text
# today as a statement names it
_TODAY = (["current_date"], ["current_timestamp"], ["now", "(", ")"], ["current", "date"])


def _untyped(toks: Sequence[Any]) -> list[Any]:
    """``toks`` without the type word of a typed literal (``DATE '2026-11-01'``)."""
    return [t for k, t in enumerate(toks)
            if not (t.kind == "word" and t.text.lower() in _TYPE_WORDS
                    and k + 1 < len(toks) and toks[k + 1].kind == "string")]


def _value_words(value: str) -> str:
    """A literal as people read it: a whole day as its day ("1 Nov 2026"), else as written."""
    day = _day(value)
    return _day_words(day) if day is not None else value


def _plain(toks: Sequence[Any], low: Sequence[str]) -> Optional[str]:
    toks = _untyped(toks)
    low = [t.text.lower() if t.kind == "word" else t.text for t in toks]
    for i in range(1, len(toks)):
        got = _op_at(toks, i)
        if got is None:
            continue
        op, size = got
        col, rest = _ident(toks[:i]), toks[i + size:]
        recent = _recent(rest) if col and op in (">=", ">") else None
        if recent:
            return f"{col} in {recent}"
        if col and op in _DATE_OPS and [t.text.lower() for t in rest] in _TODAY:
            return f"{col} {_DATE_OPS[op]} today"
        value = _literal(rest[0]) if len(rest) == 1 else None
        if not col or value is None:
            return None
        if op in _OPS:
            return f"{col} {_OPS[op]} {value}"
        return f"{col} {(_DATE_OPS if _DATE_TEXT.match(value) else _NUM_OPS)[op]} {_value_words(value)}"
    if len(low) >= 3 and list(low[-2:]) == ["is", "null"] and low[-3] != "not":
        col = _ident(toks[:-2])
        return f"no {col} is recorded" if col else None
    if len(low) >= 4 and list(low[-3:]) == ["is", "not", "null"]:
        col = _ident(toks[:-3])
        return f"{col} is recorded" if col else None
    for k, w in enumerate(low):
        if k == 0 or w not in ("between", "in", "like", "ilike"):
            continue
        negated = low[k - 1] == "not"
        col = _ident(toks[:k - 1] if negated else toks[:k])
        tail = toks[k + 1:]
        if not col:
            return None
        if w == "between" and len(tail) == 3 and tail[1].text.lower() == "and":
            a, b = _literal(tail[0]), _literal(tail[2])
            if a is not None and b is not None and not negated \
                    and _day(a) is not None and _day(b) is not None:
                return f"{col} from {_value_words(a)} to {_value_words(b)}"   # a window
            if a is not None and b is not None:
                return f"{col} is {'not ' if negated else ''}from {_value_words(a)} to {_value_words(b)}"
        if w == "in" and len(tail) >= 3 and tail[0].text == "(" and tail[-1].text == ")":
            values = [_literal(t) for t in tail[1:-1] if t.text != ","]
            if values and None not in values:
                said = _values_said(dict.fromkeys(values))
                lead = "is not" if negated else "is"
                return f"{col} {lead} {said}"
        if w in ("like", "ilike") and len(tail) == 1 and _literal(tail[0]) is not None:
            pattern = str(_literal(tail[0]))
            inner = _contained(pattern)
            if inner is not None:
                return f"{col} {'does not contain' if negated else 'contains'} {_quoted(inner)}"
            return f"{col} {'does not match' if negated else 'matches'} {pattern}"
        # col ILIKE ANY (ARRAY['%a%', '%b%']): contains any of them
        tl = [t.text.lower() for t in tail]
        if w in ("like", "ilike") and tl[:4] == ["any", "(", "array", "["] and tl[-2:] == ["]", ")"]:
            values = [_literal(t) for t in tail[4:-2] if t.text != ","]
            if values and None not in values:
                inner = [_contained(str(v)) for v in values]
                if None not in inner:
                    said = _values_said(dict.fromkeys(_quoted(str(v)) for v in inner))
                    return f"{col} {'does not contain' if negated else 'contains'} {said}"
                return f"{col} {'does not match' if negated else 'matches'} " + _values_said(
                    dict.fromkeys(str(v) for v in values))
        return None
    return None


_SQL_WORDS = frozenset("""and or not in is null like ilike between any all array true false
case when then else end as select from where exists distinct cast interval date timestamp
current_date now coalesce lower upper trim at time zone date_trunc to_jsonb jsonb text
current_timestamp""".split())


def _balanced(toks: Sequence[Any]) -> bool:
    depth = 0
    for t in toks:
        if t.kind == "punct" and t.text == "(":
            depth += 1
        elif t.kind == "punct" and t.text == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


# ---------------------------------------------------------------------------- the records

_CLAUSE_END = frozenset({"group", "order", "limit", "offset", "having", "window", "union",
                         "intersect", "except", "fetch", "for"})
_UNTRACEABLE = frozenset({"having", "limit", "offset", "fetch", "union", "intersect", "except"})


def traced(sql: str, known: Iterable[str]) -> Optional[dict[str, Any]]:
    """The one business view a statement reads its rows from and the WHERE that keeps them,
    when the statement is one SELECT over one view (any columns, sums or groups of it):
    then the records behind its result are exactly that view's rows the WHERE keeps.
    ``{"view", "from", "where", "grouped_by"}`` as spans of its text; None for anything else
    (a join, a subquery or CTE as the source, a set operation, a HAVING, LIMIT or OFFSET that
    keeps only some groups or rows): its records cannot be listed one by one."""
    from operating import sql_work
    text = sql.strip().rstrip(";").strip()
    toks = sql_work.tokens(text)
    if not toks or toks[0].kind != "word" or toks[0].text.lower() != "select":
        return None
    depth_at, depth = [], 0
    for t in toks:
        if t.kind == "punct" and t.text == ")":
            depth -= 1
        depth_at.append(depth)
        if t.kind == "punct" and t.text == "(":
            depth += 1
    top = [(k, t.text.lower() if t.kind == "word" else t.text) for k, t in enumerate(toks)
           if depth_at[k] == 0]
    if any(w in _UNTRACEABLE for _k, w in top):
        return None
    froms = [k for k, w in top if w == "from"]
    if len(froms) != 1:
        return None
    k = froms[0] + 1
    names = {v.lower(): v for v in known}
    # the view: name, schema.name, or "name"; then an optional alias
    if k >= len(toks) or toks[k].kind not in ("word", "qident"):
        return None
    j = k
    if j + 2 < len(toks) and toks[j + 1].text == "." and toks[j + 2].kind in ("word", "qident"):
        j += 2
    view = toks[j].text.strip('"').lower()
    if view not in names:
        return None
    end = j + 1
    if end < len(toks) and toks[end].kind == "word" and toks[end].text.lower() == "as":
        end += 1
    if end < len(toks) and toks[end].kind in ("word", "qident") and \
            toks[end].text.lower() not in ({"where"} | _CLAUSE_END):
        end += 1
    rest = toks[end:]
    if rest and not (rest[0].kind == "word" and rest[0].text.lower() in ({"where"} | _CLAUSE_END)):
        return None     # a comma, JOIN, TABLESAMPLE or anything else after the one view
    from_text = text[toks[k].start:toks[end - 1].end]
    where = None
    if rest and rest[0].text.lower() == "where":
        w0 = end + 1
        stop = next((q for q in range(w0, len(toks)) if depth_at[q] == 0
                     and toks[q].kind == "word" and toks[q].text.lower() in _CLAUSE_END),
                    len(toks))
        if stop <= w0:
            return None
        where = text[toks[w0].start:toks[stop - 1].end]
    grouped: list[str] = []
    for q, w in top:
        if w == "group" and q + 1 < len(toks) and toks[q + 1].text.lower() == "by":
            stop = next((r for r in range(q + 2, len(toks)) if depth_at[r] == 0
                         and toks[r].kind == "word" and toks[r].text.lower() in _CLAUSE_END),
                        len(toks))
            grouped = [s.strip() for s in text[toks[q + 2].start:toks[stop - 1].end].split(",")
                       if s.strip()] if stop > q + 2 else []
    return {"view": names[view], "from": from_text, "where": where, "grouped_by": grouped}


def _named_columns(sql: str, view_cols: Sequence[str]) -> list[str]:
    """The view's columns the statement names, in the view's order."""
    from operating import sql_work
    named = {t.text.strip('"').lower() for t in (sql_work.tokens(sql) or ())
             if t.kind in ("word", "qident")}
    return [c for c in view_cols if c.lower() in named]


def _cell(value: Any) -> Optional[str]:
    from .simple_ask import _cell_text
    return _cell_text(value)


def _rows_of(out: Mapping[str, Any]) -> list[list[Optional[str]]]:
    return [[_cell(c) for c in (r.get("cells") or [])] for r in out.get("rows") or ()
            if isinstance(r, Mapping)]


def _doc_word(number_column: str) -> str:
    """'invoice' for ``invoice_number``: what a line's document is called."""
    return words_of(number_column[:-len("_number")] if number_column.endswith("_number")
                    else number_column)


def _truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in ("true", "t", "1")


def _records(backend: Any, reader: Any, trace: Mapping[str, Any], sql: str, offset: int,
             by_line: bool = False) -> dict[str, Any]:
    """One page of the records behind a traced statement, read as the reader now, with how
    many there are and where they are held, in ONE read (each read of the reader's door costs
    about a second, so the page, its count and its systems are never three).

    A view whose first column is a document's number paired with that document's handle
    (``ask_evidence.paired_handle``: the lines of an invoice) lists one row per document: its
    number, the header columns every one of its lines agrees on (the leading ones of the
    view: the date and customer), the sum of each money column the statement names in its own
    currency, and its line count; each opens the document. The sums are the statement's own
    ``sum`` grouped by document, so they add up to its figure. ``by_line``: one row per line
    instead, each opening its document. A view without such a pairing lists its own rows.
    ``systems`` is ``{system: records}`` (popped by the caller)."""
    from operating.pg import business_views as bv
    from . import insights
    from .ask_evidence import paired_handle
    from .serving import open_url
    from .source_links import resolve_external_links_batch
    view = bv.VIEWS[trace["view"]]
    cols = [c.name for c in view.cols]
    kinds = {c.name: c.kind for c in view.cols}
    pair = paired_handle(cols[0], cols)
    systems = "source_systems" in cols
    where = f" WHERE {trace['where']}" if trace.get("where") else ""
    grouped = pair is not None and not by_line
    head = f"{trace['from']}{where}"
    sys_col = ["source_systems"] if systems else []
    sys_out = f", {systems_select('k')} AS plx_systems" if systems else ", NULL AS plx_systems"
    named = _named_columns(sql, cols)
    if grouped:
        num = cols[0]
        lead: list[str] = []
        for c in cols[1:]:
            if kinds[c] not in ("text", "date") or c == "handle" or c.endswith("_handle") \
                    or c == "source_systems":
                break
            lead.append(c)
        money = [c for c in named if kinds.get(c) == "money"]
        cur = list(dict.fromkeys(f"{c}_currency" for c in money if f"{c}_currency" in cols))
        inner = ", ".join(dict.fromkeys(["handle", f"{pair} AS opens", f"{num} AS num", *lead,
                                         *money, *cur, *sys_col]))
        oks = [f"(count(DISTINCT {c}) <= 1) AS plx_ok{i}" for i, c in enumerate(lead)]
        mins = [f"min(CAST({c} AS text)) AS {c}" for c in lead]
        sums = [f"sum({c}) AS {c}" for c in money]
        keys = ", ".join(["opens", "num", *cur])
        pick = ", ".join([*mins, *oks, *sums, *cur, "min(handle) AS handle", "count(*) AS plx_lines"])
        flags = "".join(f", (SELECT bool_and(plx_ok{i}) FROM d) AS plx_all{i}"
                        for i in range(len(lead)))
        page_sql = (
            f"WITH k AS (SELECT {inner} FROM {head}), "
            f"d AS (SELECT opens, num, {pick} FROM k GROUP BY {keys}) "
            f"SELECT p.*, (SELECT count(*) FROM d) AS plx_total, "
            f"(SELECT sum(plx_lines) FROM d) AS plx_nlines{flags}{sys_out} "
            f"FROM (SELECT * FROM d ORDER BY {keys} LIMIT {RECORDS_PAGE} OFFSET {int(offset)}) p")
    else:
        shown = [c for c in dict.fromkeys([cols[0], *named])
                 if c != "handle" and not c.endswith("_handle")]
        # newest first by the first date shown (else the view's first), a blank or junk key
        # (no two letters or digits in a row) last, then by its number
        day = next((c for c in shown if kinds.get(c) in ("date", "timestamp")), None) or next(
            (c.name for c in view.cols if c.kind in ("date", "timestamp")), None)
        sort_cols = [day] if day and day not in shown else []
        inner = ", ".join(dict.fromkeys(["handle", f"{pair or 'handle'} AS opens", *shown,
                                         *sort_cols, *sys_col]))
        junk_last = f"(CAST({cols[0]} AS text) IS NULL OR CAST({cols[0]} AS text) !~ '[[:alnum:]]{{2}}')"
        order = ", ".join(x for x in (junk_last, f"{day} DESC NULLS LAST" if day else "",
                                      cols[0], "handle") if x)
        page_sql = (
            f"WITH k AS (SELECT {inner} FROM {head}) "
            f"SELECT p.*, (SELECT count(*) FROM k) AS plx_total{sys_out} "
            f"FROM (SELECT * FROM k ORDER BY {order} LIMIT {RECORDS_PAGE} "
            f"OFFSET {int(offset)}) p")
    got = insights.read_sql(backend, reader, page_sql)
    names = [str(c) for c in got.get("columns") or []]
    at = {n: i for i, n in enumerate(names)}
    rows = _rows_of(got)
    first = rows[0] if rows else None

    def cell(row: Sequence[Any], name: str) -> Optional[str]:
        return row[at[name]] if name in at and at[name] < len(row) else None

    total_n = int(cell(first, "plx_total") or 0) if first else (0 if offset == 0 else None)
    tally = systems_tally(cell(first, "plx_systems")) if first else {}
    if grouped:
        shown_head = [num, *(c for i, c in enumerate(lead) if all(
            _truthy(cell(first, f"plx_all{j}")) for j in range(i + 1)))] if first else [num]
        columns = [*shown_head, *(c for m_ in money for c in (m_, f"{m_}_currency")
                                  if c == m_ or c in cur), "lines"]
        feed = {num: "num", "lines": "plx_lines"}
    else:
        columns, feed = shown, {}
    handles = [(cell(r, "opens") or cell(r, "handle")) for r in rows]
    from .ask_evidence import fill_portal_ids
    from .portal_ids import finder as portal_ids_finder
    asked = [{"handle": h, "_fields": {}} for h in dict.fromkeys(h for h in handles if h)]
    fill_portal_ids(asked, portal_ids_finder(backend))   # a Portal row's live-Portal id
    from .ask_evidence import link_reader_for
    links = resolve_external_links_batch(
        [{"handle": a["handle"], "fields": a["_fields"]} for a in asked],
        state_dir=getattr(backend, "state_dir", None), reader=link_reader_for(backend, reader))
    records = []
    for r, target in zip(rows, handles):
        if not target:
            continue
        ext = links.get(target) or (None, None)
        cells = [cell(r, feed.get(c, c)) for c in columns]
        records.append(m.SourceQueryRecord(
            handle=target, label=str(cells[0] or target)[:200], cells=cells,
            open_url=open_url(target),
            external_url=ext[0] or None, external_label=ext[1] or None))
    nxt = offset + len(rows)
    lines_n = (int(cell(first, "plx_nlines") or 0) if grouped and first
               else total_n if not grouped else None)
    return {"records_columns": columns, "records": records, "records_total": total_n,
            "records_offset": offset,
            "records_next": nxt if total_n is not None and nxt < total_n and rows else None,
            "records_group": _doc_word(cols[0]) if pair else None,
            "records_by_line": bool(pair) and not grouped,
            "records_lines": lines_n, "systems": tally}


# ---------------------------------------------------------------------------- opening

_FOCUS = re.compile(r"^(sql://[0-9a-f]{20})#rows=([0-9]{1,5}(?:,[0-9]{1,5}){0,99})$")


def _literal_sql(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _select_columns(sql: str) -> list[Optional[str]]:
    """Each top-level item of the statement's SELECT list: the column it reads when it is a
    bare (or table-qualified) column, with or without an alias; else None."""
    from operating import sql_work
    toks = sql_work.tokens(sql.strip()) or []
    out: list[Optional[str]] = []
    depth, item, started = 0, [], False
    for t in toks:
        word = t.text.lower() if t.kind == "word" else t.text
        if not started:
            started = word == "select"
            continue
        if t.kind == "punct" and t.text == "(":
            depth += 1
        elif t.kind == "punct" and t.text == ")":
            depth -= 1
        if depth == 0 and (word == "from" or (t.kind == "punct" and t.text == ",")):
            out.append(_bare_column(item))
            item = []
            if word == "from":
                break
            continue
        item.append(t)
    return out


def _bare_column(item: Sequence[Any]) -> Optional[str]:
    texts = [t.text for t in item]
    if len(texts) >= 2 and texts[-2].lower() == "as":
        texts = texts[:-2]
    if len(texts) == 3 and texts[1] == ".":
        texts = texts[2:]
    if len(texts) == 1 and item and item[0].kind in ("word", "qident"):
        return texts[0].strip('"')
    return None


def _groups_where(trace: Mapping[str, Any], columns: Sequence[str],
                  rows: Sequence[Sequence[Any]], view_cols: Sequence[str],
                  selected: Sequence[Optional[str]] = ()) -> Optional[str]:
    """The condition keeping the view's rows of the result ``rows`` (groups of a grouped
    statement): each group's key columns (its GROUP BY, by name or position) equal to the
    row's values, as text. None when the statement groups by anything other than the view's
    own columns (its records are then the whole statement's)."""
    keys: list[tuple[int, str]] = []
    names = {c.lower(): c for c in view_cols}

    def reads(at: int, named: str) -> Optional[str]:
        # the column the select item at ``at`` reads (an alias names the result, not the
        # view); None for a calculated value, even one renamed to a view column's name
        # ("date_trunc('month', invoice_date) AS invoice_date"): its value is not the column's
        if len(selected) == len(columns):   # one select item per result column (no "*")
            return selected[at]
        return named

    for g in trace.get("grouped_by") or ():
        g = str(g).strip().strip('"')
        if g.isdigit():
            at = int(g) - 1
            if not 0 <= at < len(columns):
                return None
            col = reads(at, str(columns[at]))
        else:
            col = g.split(".")[-1]
            if col in columns:
                at = list(columns).index(col)
                col = reads(at, col)
            elif col in selected:
                at = list(selected).index(col)
            else:
                return None
        if col is None or col.lower() not in names:
            return None
        keys.append((at, names[col.lower()]))
    if not keys or not rows:
        return None
    ors = []
    for r in rows:
        ands = []
        for at, col in keys:
            v = r[at] if at < len(r) else None
            ands.append(f'"{col}" IS NULL' if v is None or str(v) == "" else
                        f'lower(CAST("{col}" AS text)) = {_literal_sql(str(v).lower())}')
        ors.append("(" + " AND ".join(ands) + ")")
    return "(" + " OR ".join(ors) + ")"


def _access_changed(backend: Any, reader: Any, kept: Mapping[str, Any]) -> bool:
    """Whether the reader's access differs from the one the answer was read under: their
    door's parts now against the parts kept for its mark (``ask_reopen_door``). Unknown
    (no parts kept, or a read that fails, logged) is not said as a change."""
    mark = kept.get("door_mark")
    if not mark:
        return False
    try:
        from .ask_reopen_door import kept_parts, moved, parts_now
        then = kept_parts(backend, str(mark), str(getattr(reader, "key", "")))
        now = parts_now(backend, reader) if then is not None else None
        differ = moved(then, now) if then is not None and now is not None else []
        if differ:
            LOG.info("ask source: access changed since the answer (%s)", ", ".join(differ[:8]))
        return bool(differ)
    except Exception as error:  # noqa: BLE001 - not said as a change, logged
        LOG.warning("ask source: access change not read (%s)", type(error).__name__)
        return False


def _row_current(backend: Any, reader: Any, saved: Mapping[str, Any],
                 slot: int, offset: int) -> bool:
    """Verify exactly one original result row under this reader's current grants.

    A raw source may mask cells independently of a view's permission digest. A
    changed position, value or label cannot stand for the row the answer read.
    Only the stored statement and the verified integer offset enter the read.
    """
    from . import insights
    from .errors import UserFacing
    from .simple_ask import _column_names

    statement = saved["statement"].strip().rstrip(";").strip()
    query = f"SELECT * FROM (\n{statement}\n) AS saved_result OFFSET {offset} LIMIT 1"
    try:
        current = insights.read_sql(backend, reader, query)
    except UserFacing:
        return False
    # Validate the bounded response before normalization. _rows_of drops
    # malformed entries, and True compares equal to a numeric count of one.
    if not isinstance(current, Mapping) or "error" in current or current.get("truncated"):
        return False
    count = current.get("row_count", 1)
    if type(count) is not int or count != 1:
        return False
    rows, columns = current.get("rows"), current.get("columns")
    if not (isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], Mapping)
            and not rows[0].get("truncated") and isinstance(columns, list)):
        return False
    cells = rows[0].get("cells")
    if not isinstance(cells, list) or len(cells) != len(columns):
        return False

    def complete(value: Any) -> bool:
        if isinstance(value, Mapping):
            return not value.get("truncated") and isinstance(value.get("untrusted_text"), str)
        if isinstance(value, list):
            return all(complete(cell) for cell in value)
        return value is None or isinstance(value, (str, int, float))

    return (all(isinstance(c, (str, Mapping)) and complete(c) for c in columns)
            and all(complete(cell) for cell in cells)
            and _column_names(columns) == saved["columns"]
            and _rows_of(current) == [saved["rows"][slot]])


def kept_for(backend: Any, reader: Any, handle: str) -> dict[str, Any]:
    """The kept result ``handle`` when it was kept for this reader; else ``RecordNotFound``
    (another reader's, unknown and never kept read the same)."""
    row = saved_row(handle)
    rid = rid_of(row[0] if row else handle)
    store = store_for(backend) if rid else None
    kept = store.get(rid) if store is not None and rid else None
    if kept is None or kept.get("reader") != getattr(reader, "key", None):
        raise RecordNotFound("citation_unresolvable_for_actor")
    if row:
        door = getattr(backend, "_ask_door_mark", None)
        mark = kept.get("door_mark")
        if (not mark or not callable(door) or door(reader) != mark
                or _row_handle(kept, row[1], row[2]) != handle
                or not _row_current(backend, reader, kept, row[1], row[2])):
            raise RecordNotFound("citation_unresolvable_for_actor")
        kept = {**kept, "rows": [kept["rows"][row[1]]], "records": 1}
    return kept


def open_source(backend: Any, reader: Any, handle: str, text_offset: int,
                advanced: bool = False, by_line: bool = False) -> m.SourceView:
    """The kept query result ``handle`` as this reader may open it (module docstring);
    ``RecordNotFound`` when it is not one kept for them. ``advanced``: the statement itself
    is in the page (an Advanced reader's, as Insights shows it); else only its words.
    ``by_line``: the records of a document's lines one per line, not grouped by document."""
    from operating.pg import business_views as bv
    from operating import sql_work
    from . import insights
    from .errors import UserFacing
    shown_handle = handle
    focus: list[int] = []
    at_rows = _FOCUS.match(handle)
    if at_rows:
        # the rows of the result the answer's figures came from (``ask_backs``): their records
        handle = at_rows.group(1)
        focus = [int(x) for x in at_rows.group(2).split(",") if x]
    kept = kept_for(backend, reader, handle)
    if saved_row(handle):
        # Only this exact row, verified by kept_for. No statement or adjacent rows.
        q = m.SourceQuery(about=_SAVED_LABEL, reads=[_SAVED_LABEL], conditions=[],
                          answered_at=kept["at"], rows_from="answer", rows_note=_SAVED_NOTE,
                          columns=kept["columns"], rows=kept["rows"], row_count=1)
        return m.SourceView(handle=handle, system="Query", label=_SAVED_LABEL, kind="text",
                            title=_SAVED_LABEL, text=_SAVED_NOTE, query=q,
                            as_of=kept.get("as_of") or kept["at"])
    from operating.pg import raw_sources
    sql = kept["statement"]
    known = tuple(bv.VIEWS)
    work = sql_work.work(sql, known) or {"views": [], "filters": [], "more_filters": 0}
    trace = traced(sql, known)
    focus_labels: list[str] = []
    if trace is not None and focus:
        narrowed = _groups_where(trace, kept["columns"], [kept["rows"][i] for i in focus
                                                          if 0 <= i < len(kept["rows"])],
                                 [c.name for c in bv.VIEWS[trace["view"]].cols],
                                 _select_columns(sql))
        if narrowed:
            trace = {**trace, "where": f"({trace['where']}) AND {narrowed}" if trace.get("where")
                     else narrowed}
            focus_labels = [str(kept["rows"][i][0] if kept["rows"][i] else "") for i in focus
                            if 0 <= i < len(kept["rows"])]
    reads, conditions, grouped = worded(sql, kept["columns"])
    if kept.get("described"):
        # how the figure was got, in the session's own words (owner 12-09): what people read
        # in place of conditions worded from the statement; the statement stays Advanced only
        conditions, grouped = [str(kept["described"])], []
    measure = kept.get("measure") if isinstance(kept.get("measure"), Mapping) else None
    door_fn = getattr(backend, "_ask_door_mark", None)
    door_now = door_fn(reader) if callable(door_fn) else None
    same_door = bool(kept.get("door_mark")) and door_now == kept.get("door_mark")
    columns, rows = kept["columns"], kept["rows"]
    rows_from, note = "answer", None
    whole = len(rows) >= int(kept.get("records") or 0)
    # Paging changes only the records underneath. Every page also returns the
    # result rows. A stale door or per-row raw permissions require a live read
    # on every page, even when the answer had the whole result.
    verify = not same_door or raw_sources.named_any(sql)
    if verify or (text_offset == 0 and not whole):
        try:
            from .simple_ask import _column_names
            again = insights.read_sql(backend, reader, sql)
            columns = _column_names(again.get("columns") or [])
            rows, rows_from = _rows_of(again), "now"
            if verify and focus:
                # Do not disclose old group labels or use them to look up
                # records unless the focused rows are still visible in full.
                if columns != kept["columns"] or any(
                        i >= len(kept["rows"]) or kept["rows"][i] not in rows for i in focus):
                    raise RecordNotFound("citation_unresolvable_for_actor")
            note = ("Read again now with your access, which has changed since the answer was "
                    "given." if not same_door and _access_changed(backend, reader, kept)
                    else f"Read again now: the answer kept {len(kept['rows'])} of its "
                    f"{kept['records']} rows." if same_door and not whole else "Read again now.")
        except UserFacing as error:
            if verify:
                raise RecordNotFound("citation_unresolvable_for_actor") from None
            note = (f"Only the {len(rows)} rows the answer kept are shown; reading the rest "
                    f"again failed: {error.message}")
    systems: Optional[list[str]] = None
    records: dict[str, Any] = {}
    records_note = None
    if trace is None:
        records_note = ("This figure combines several reads (a join, a sub-query, or "
                        "a cut to some groups or rows), so its records cannot be "
                        "listed one by one here; the rows above are the result itself.")
    else:
        # one read for the page of records, how many there are and where they are held
        try:
            records = _records(backend, reader, trace, sql, text_offset, by_line)
        except UserFacing as error:
            records_note = f"The records behind it could not be read: {error.message}"
    tally = records.pop("systems", None) or {}
    systems = ordered_systems(tally) or None
    if systems:
        reads = [f"{systems_words(systems)} {r}" for r in reads]
    query: dict[str, Any] = {
        "about": kept.get("about") or "business records", "reads": reads,
        "conditions": conditions,
        "grouped_by": grouped, "systems": list(systems or []),
        "measure": (f"{measure.get('name')}: {measure.get('definition')}"
                    if measure and measure.get("name") else None),
        "statement": sql if advanced else None, "answered_at": kept["at"], "rows_from": rows_from,
        "rows_note": note, "columns": columns, "rows": rows, "row_count": len(rows)}
    query.update(records)
    if records_note:
        query["records_note"] = records_note
    if focus_labels:
        query["records_for"] = focus_labels
    q = m.SourceQuery(**query)
    return m.SourceView(handle=shown_handle, system=system_of_tally(tally), label="How this figure was worked out",
                        kind="text", title=q.about, text=summary(q),
                        as_of=kept.get("as_of") or kept["at"], text_offset=text_offset,
                        next_offset=None, query=q)


def _day(value: str) -> Optional["date"]:
    """The day a date literal names, when it is a whole day (a date, or midnight of one in
    any zone: '2026-10-01 00:00 America/New_York'); None otherwise."""
    from datetime import date
    got = re.match(r"^(\d{4})-(\d{2})-(\d{2})(?:[ T]00:00(?::00)?(?:\s+\S+)?)?$", value.strip())
    if not got:
        return None
    try:
        return date(int(got.group(1)), int(got.group(2)), int(got.group(3)))
    except ValueError:
        return None


def _day_words(d: Any) -> str:
    return f"{d.day} {d.strftime('%b')} {d.year}"


def _compare(text: str) -> Optional[tuple[str, str, str]]:
    """``(column, operator, value)`` for a condition that is one column compared with one
    value (``invoice_date >= '2026-10-01'``); None for anything else."""
    from operating import sql_work
    toks = list(sql_work.tokens(text) or [])
    for i in range(1, len(toks)):
        got = _op_at(toks, i)
        if got is None:
            continue
        op, size = got
        parts = [t for t in toks[:i] if not (t.kind == "punct" and t.text == ".")]
        rest = toks[i + size:]
        if parts and len(parts) <= 2 and all(t.kind in ("word", "qident") for t in parts) \
                and len(rest) == 1 and _literal(rest[0]) is not None:
            return parts[-1].text.strip('"').lower(), op, str(_literal(rest[0]))
        return None
    return None


def _link(text: str) -> bool:
    """A condition that is one column equal to another (``s.item_code = h.item_code``): it
    matches rows of two tables up (a join), it keeps no value of its own."""
    from operating import sql_work
    toks = list(sql_work.tokens(text) or [])
    while len(toks) >= 2 and toks[0].text == "(" and toks[-1].text == ")" and _balanced(toks[1:-1]):
        toks = toks[1:-1]
    for i in range(1, len(toks)):
        got = _op_at(toks, i)
        if got is not None:
            return got[0] == "=" and _ident(toks[:i]) is not None \
                and _ident(toks[i + got[1]:]) is not None
    return False


def _flag(text: str) -> Optional[tuple[str, bool]]:
    """``(column, kept_value)`` for a yes/no column condition (``pilot``, ``NOT (pilot)``)."""
    from operating import sql_work
    toks = list(sql_work.tokens(text) or [])
    want = True
    while toks:
        if len(toks) >= 2 and toks[0].text == "(" and toks[-1].text == ")" and _balanced(toks[1:-1]):
            toks = toks[1:-1]
        elif toks[0].kind == "word" and toks[0].text.lower() == "not":
            want, toks = not want, toks[1:]
        elif len(toks) >= 4 and [t.text.lower() for t in toks[-3:] if t.kind == "word"] == ["is", "not", "true"]:
            want, toks = not want, toks[:-3]
        elif len(toks) >= 4 and [t.text.lower() for t in toks[-3:] if t.kind == "word"] == ["is", "not", "false"]:
            toks = toks[:-3]
        elif len(toks) >= 3 and [t.text.lower() for t in toks[-2:] if t.kind == "word"] == ["is", "false"]:
            want, toks = not want, toks[:-2]
        elif len(toks) >= 3 and [t.text.lower() for t in toks[-2:] if t.kind == "word"] == ["is", "true"]:
            toks = toks[:-2]
        else:
            break
    if any(t.kind in ("word", "qident") and t.text.strip('"').lower() == "record_class" for t in toks) \
            and re.search(r"=\s*'pilot'$", " ".join(t.text for t in toks)):
        return "pilot", want   # the record class that is pilot (``measures.bc_pilot_sql``): the pilot flag's words
    parts = [t for t in toks if not (t.kind == "punct" and t.text == ".")]
    if parts and len(parts) <= 2 and len(toks) == 2 * len(parts) - 1 and \
            all(t.kind in ("word", "qident") for t in parts):
        return parts[-1].text.strip('"').lower(), want
    return None


def _col_doc(view: Optional[str], col: str) -> Optional[str]:
    """A column's own documentation (``business_views``), its first clause: what a true
    value of a yes/no column means ('a Business Central record')."""
    from operating.pg import business_views as bv
    if not view or view not in bv.VIEWS:
        return None
    doc = next((c.doc for c in bv.VIEWS[view].cols if c.name == col), None)
    if not doc:
        return None
    doc = re.sub(r"^true:\s*", "", doc.strip(), flags=re.I)
    doc = re.split(r"\s\(|;|,", doc, maxsplit=1)[0].strip()
    doc = re.sub(r"^(a|an|the)\s+", "", doc, flags=re.I)
    return re.sub(r"\s+(record|row)s?$", "", doc, flags=re.I).strip() or None


_ENUM_ITEM = re.compile(r"(?:^|,\s*|\s+or\s+)([a-z][a-z_-]*)\s+\(")


def _values_of(views: Sequence[str], col: str) -> Optional[list[str]]:
    """The values a column can hold, as its own documentation lists them ("open (...),
    closed (...), draft (...) or unknown (...)"), from the first view read that has it; None
    when no view documents a list."""
    from operating.pg import business_views as bv
    for view in views:
        v = bv.VIEWS.get(view)
        doc = next((c.doc for c in v.cols if c.name == col), None) if v else None
        if not doc:
            continue
        depth, top = 0, []
        for ch in doc:            # the list is the doc's top level (bracketed notes left out)
            depth += (ch == "(") - (ch == ")")
            top.append(ch if depth == 0 or ch == "(" and depth == 1 else "")
        got = _ENUM_ITEM.findall("".join(top))
        if len(got) >= 2:
            return list(dict.fromkeys(got))
    return None


def _enum_condition(text: str) -> Optional[tuple[str, str, set[str]]]:
    """``col = 'a'`` or ``col IN ('a', 'b')`` (not negated, ``t.col`` too): the column's
    qualifier (its table or alias, "" when unqualified), the column and its values."""
    from operating import sql_work
    toks = list(sql_work.tokens(text) or [])
    while len(toks) >= 2 and toks[0].text == "(" and toks[-1].text == ")" and _balanced(toks[1:-1]):
        toks = toks[1:-1]
    qual = ""
    if len(toks) >= 3 and toks[1].kind == "punct" and toks[1].text == "." \
            and toks[0].kind in ("word", "qident") and toks[2].kind in ("word", "qident"):
        qual, toks = toks[0].text.strip('"').lower(), toks[2:]
    if len(toks) < 3 or toks[0].kind not in ("word", "qident"):
        return None
    col = toks[0].text.strip('"').lower()
    if toks[1].text == "=" and len(toks) == 3 and toks[2].kind == "string":
        return qual, col, {str(_literal(toks[2]))}
    if toks[1].kind == "word" and toks[1].text.lower() == "in" and len(toks) >= 4 \
            and toks[2].text == "(" and toks[-1].text == ")":
        vals = [t for t in toks[3:-1] if t.text != ","]
        if vals and all(t.kind == "string" for t in vals):
            return qual, col, {str(_literal(t)) for t in vals}
    return None


def worded(sql: str, columns: Sequence[str]) -> tuple[list[str], list[str], list[str]]:
    """``(reads, conditions, grouped_by)`` of a statement in plain words: the records it
    reads; each condition (a day range on one column as one range, a yes/no column by what
    its documentation says it means, any other plain shape by ``condition_words``); what it
    totals by. Never the statement's own text. A condition that only matches rows of two
    tables up (a join, or a join column's "is filled in") is not said (``_matching``)."""
    from operating.pg import business_views as bv
    from operating import sql_work
    known = tuple(bv.VIEWS)
    work = sql_work.work(sql, known) or {"views": [], "filters": [], "more_filters": 0}
    trace = traced(sql, known)
    view = (trace or {}).get("view") or (work["views"][0] if len(work["views"]) == 1 else None)
    reads = [words_of(v) for v in work["views"]] or ["the business records"]
    linked = _linked(sql)
    said = _said([f["text"] for f in work["filters"] if not _matching(f["text"], linked)],
                 work["views"], view)
    if work.get("more_filters"):
        said.append(f"{work['more_filters']} more conditions")
    grouped = [words_of(_grouped(g, columns)) for g in (trace or {}).get("grouped_by", [])]
    return reads, said, grouped


def worded_parts(sql: str) -> list[str]:
    """A statement whose conditions narrow different tables in different parts of it (a
    CTE or sub-select each over its own table: held lots, released lots, unmade batches):
    each part as "<table> where <its conditions>", so conditions on two reads are never said
    as one ("qc status is Quarantine ..., qc status is Released"). [] when its conditions
    narrow one table, or one part (then ``worded``'s conditions say it whole)."""
    from operating.pg import business_views as bv
    from operating import sql_work
    known = tuple(bv.VIEWS)
    work = sql_work.work(sql, known) or {"views": [], "filters": [], "more_filters": 0}
    linked = _linked(sql)
    spans = sql_work.filters(sql)[0]
    groups: dict[tuple[int, Optional[str]], list[str]] = {}
    for (a, b), f in zip(spans, work["filters"]):
        if _matching(f["text"], linked):
            continue
        groups.setdefault(_scope(sql, a, known), []).append(f["text"])
    if len(groups) < 2:
        return []
    out: list[str] = []
    for (_at, table), texts in groups.items():
        said = _said(texts, [table] if table else work["views"], table)
        if not said:
            continue
        joined = said[0] if len(said) == 1 else ", ".join(said[:-1]) + " and " + said[-1]
        out.append(f"{words_of(table)} where {joined}" if table else joined)
    return out if len(out) > 1 else []


def _scope(sql: str, at: int, known: Sequence[str]) -> tuple[int, Optional[str]]:
    """The part of ``sql`` a filter starting at offset ``at`` narrows: ``(where its SELECT's
    FROM is, the business view its column reads)`` (the view: the alias or table its column
    is written with, else the part's only table, else None)."""
    from operating import sql_work
    toks = list(sql_work.tokens(sql) or [])
    depth_at, depth = [], 0
    for t in toks:
        if t.kind == "punct" and t.text == ")":
            depth -= 1
        depth_at.append(depth)
        if t.kind == "punct" and t.text == "(":
            depth += 1
    k = next((i for i, t in enumerate(toks) if t.start >= at), len(toks))
    if k >= len(toks):
        return (-1, None)
    d = depth_at[k]
    # the FROM of the SELECT whose WHERE holds it: back from it at its depth
    start = -1
    for i in range(k - 1, -1, -1):
        if depth_at[i] < d:
            break
        if depth_at[i] == d and toks[i].kind == "word" and toks[i].text.lower() == "from":
            start = i
            break
    if start < 0:
        return (-1, None)
    names: dict[str, str] = {}
    tables: list[str] = []
    knowns = {v.lower(): v for v in known}
    for i in range(start, k):
        w = toks[i].text.lower() if toks[i].kind == "word" else ""
        if depth_at[i] != d or w not in ("from", "join") or i + 1 >= k:
            continue
        name = toks[i + 1].text.strip('"').lower()
        table = knowns.get(name)
        tables.append(table or "")
        names[name] = table or ""
        j = i + 2
        if j < k and toks[j].kind == "word" and toks[j].text.lower() == "as":
            j += 1
        if j < k and toks[j].kind in ("word", "qident") and \
                toks[j].text.lower() not in _SQL_WORDS | _CLAUSE_END | {"join", "on", "left",
                                                                         "right", "inner", "full",
                                                                         "cross", "using"}:
            names[toks[j].text.strip('"').lower()] = table or ""
    qual = None
    if k + 2 < len(toks) and toks[k + 1].text == "." and toks[k].kind in ("word", "qident"):
        qual = toks[k].text.strip('"').lower()
    elif toks[k].text == "(" and k + 3 < len(toks) and toks[k + 2].text == ".":
        qual = toks[k + 1].text.strip('"').lower()
    table = names.get(qual) if qual else (tables[0] if len(tables) == 1 else None)
    return (start, table or None)


def _linked(sql: str) -> set[str]:
    """The columns ``sql`` matches rows of two tables up on (``a.x = b.y`` anywhere: a JOIN's
    ON or a WHERE), by name."""
    from operating import sql_work
    toks = list(sql_work.tokens(sql) or [])
    out: set[str] = set()
    for i in range(1, len(toks) - 1):
        got = _op_at(toks, i)
        if got is None or got[0] != "=":
            continue
        left = toks[max(0, i - 3):i]
        right = toks[i + got[1]:i + got[1] + 3]
        lcol = _tail_ident(left, end=True)
        rcol = _tail_ident(right, end=False)
        if lcol and rcol:
            out.update({lcol, rcol})
    return out


def _tail_ident(toks: Sequence[Any], end: bool) -> Optional[str]:
    """A column written ``t.col`` (or ``col`` alone) at the end (``end``) or start of ``toks``."""
    if end:
        if len(toks) >= 3 and toks[-2].text == "." and toks[-1].kind in ("word", "qident") \
                and toks[-3].kind in ("word", "qident"):
            return toks[-1].text.strip('"').lower()
        return None
    if len(toks) >= 3 and toks[1].text == "." and toks[0].kind in ("word", "qident") \
            and toks[2].kind in ("word", "qident"):
        return toks[2].text.strip('"').lower()
    return None


def _matching(text: str, linked: set[str]) -> bool:
    """A condition that only matches rows up: a join (``_link``), or a column the statement
    joins on required to be filled in (no row without it could be matched)."""
    if _link(text):
        return True
    from operating import sql_work
    toks = list(sql_work.tokens(text) or [])
    while len(toks) >= 2 and toks[0].text == "(" and toks[-1].text == ")" and _balanced(toks[1:-1]):
        toks = toks[1:-1]
    low = [t.text.lower() if t.kind == "word" else t.text for t in toks]
    if len(low) >= 4 and low[-3:] == ["is", "not", "null"]:
        parts = [t for t in toks[:-3] if not (t.kind == "punct" and t.text == ".")]
        if parts and len(parts) <= 2 and all(t.kind in ("word", "qident") for t in parts):
            return parts[-1].text.strip('"').lower() in linked
    return False


def _said(texts: Sequence[str], views: Sequence[str], view: Optional[str]) -> list[str]:
    """Conditions (each one AND-part's text) in words, merged as ``worded`` says them."""
    from datetime import timedelta
    said: list[str] = []
    lows: dict[str, Any] = {}
    highs: dict[str, Any] = {}
    rest: list[str] = []
    sets: dict[tuple[str, str], set[str]] = {}
    raws: dict[tuple[str, str], list[str]] = {}
    for text in texts:
        cmp_ = _compare(text)
        day = _day(cmp_[2]) if cmp_ else None
        # each bound on a column: the conditions all hold, so the latest start and the
        # earliest end (a bound the statement repeats is said once)
        if cmp_ and day is not None and cmp_[1] in (">=", ">"):
            low = day + timedelta(days=1) if cmp_[1] == ">" else day
            lows[cmp_[0]] = max(low, lows.get(cmp_[0], low))
            continue
        if cmp_ and day is not None and cmp_[1] in ("<", "<="):
            high = day - timedelta(days=1) if cmp_[1] == "<" else day
            highs[cmp_[0]] = min(high, highs.get(cmp_[0], high))
            continue
        flag = _flag(text)
        doc = _col_doc(view, flag[0]) if flag else None
        if flag and doc:
            rest.append(f"{doc} records left out" if not flag[1] else f"only {doc} records")
            continue
        enum = _enum_condition(text)
        values = _values_of(views, enum[1]) if enum else None
        if enum and values and enum[2] <= set(values):
            # the same column (of the same table or alias) narrowed twice is the values both
            # allow, said once
            key = (enum[0], enum[1])
            sets[key] = sets[key] & enum[2] if key in sets else set(enum[2])
            raws.setdefault(key, []).append(text)
            continue
        rest.append(condition_words(text))
    for col in dict.fromkeys([*lows, *highs]):
        a, b = lows.get(col), highs.get(col)
        if a and b:
            said.append(f"{words_of(col)} from {_day_words(a)} to {_day_words(b)}")
        elif a:
            said.append(f"{words_of(col)} on or after {_day_words(a)}")
        else:
            said.append(f"{words_of(col)} up to {_day_words(b)}")
    for (_qual, col), kept in sets.items():
        allowed = _values_of(views, col) or []
        order = [v for v in allowed if v in kept]
        left = [v for v in allowed if v not in kept]
        if not order:
            # conditions that no value meets together (status = open AND status = closed): said
            # as written, each, never merged into nothing
            rest.extend(condition_words(t) for t in raws.get((_qual, col), ()))
            continue
        if not left:
            continue                      # every value the column has: no condition at all
        if len(left) < len(order):
            rest.append(f"{words_of(col)} not {_values_said(left, 'or')}")
        else:
            rest.append(f"{words_of(col)} is {_values_said(order, 'or')}")
    return _one_window(list(dict.fromkeys(said + rest)))   # a repeated condition, said once


# the windows ``worded`` says a date column is in: the same window on several columns is said once
_WINDOW = re.compile(r"^(?P<col>.+?) (?P<w>in the last .+|from \d{1,2} \w{3} \d{4} to \d{1,2} \w{3} \d{4}"
                     r"|on or after \d{1,2} \w{3} \d{4}|up to \d{1,2} \w{3} \d{4})$")


def _one_window(said: list[str]) -> list[str]:
    """"order date in the last 365 days", "ship date in the last 365 days" -> "order date
    or ship date in the last 365 days" (a read over several kinds of records, each by its own
    date, all in one window), in the place of the first."""
    by: dict[str, list[str]] = {}
    for c in said:
        got = _WINDOW.match(c)
        if got:
            by.setdefault(got.group("w"), []).append(got.group("col"))
    out: list[str] = []
    done: set[str] = set()
    for c in said:
        got = _WINDOW.match(c)
        if not got or len(by[got.group("w")]) < 2:
            out.append(c)
            continue
        w = got.group("w")
        if w in done:
            continue
        done.add(w)
        cols = list(dict.fromkeys(by[w]))
        out.append((", ".join(cols[:-1]) + " or " + cols[-1] if len(cols) > 1 else cols[0]) + " " + w)
    return out


def systems_words(systems: Optional[Sequence[str]]) -> str:
    return " + ".join(SYSTEM_WORDS.get(x, x) for x in systems or ())


def describe(sql: str, columns: Sequence[str], systems: Optional[Sequence[str]]) -> str:
    """A statement's working in one plain sentence (``worded``), led by the systems its
    records are held in: 'Sage 300 sales invoice lines, invoice date from 1 Oct 2026 to 31
    Oct 2026, Business Central records left out (pilot), totalled by revenue currency.'"""
    reads, said, grouped = worded(sql, columns)
    held = systems_words(systems)
    line = (held + " " if held else "") + ", ".join(reads)
    # a condition the words cannot carry is counted in the one sentence (each is listed on the
    # figure's own page, and the statement is there for an Advanced reader)
    plain = [c for c in said if not c.startswith(FURTHER)]
    more = len(said) - len(plain)
    if more:
        plain.append("one more condition" if more == 1 else f"{more} more conditions")
    if plain:
        line += ", " + ", ".join(plain)
    if grouped:
        line += ", totalled by " + ", ".join(grouped)
    return line[:1].upper() + line[1:] + "."


def _grouped(term: str, columns: Sequence[str]) -> str:
    """A GROUP BY term as the result names it: a position (``GROUP BY 1``) is that column."""
    if term.isdigit() and 1 <= int(term) <= len(columns):
        return str(columns[int(term) - 1])
    return term


def summary(q: "m.SourceQuery") -> str:
    """The page in a few sentences, for any reader of the source as text."""
    parts = [f"Read {', '.join(q.reads)}"]
    if q.conditions:
        parts.append("kept where " + "; ".join(q.conditions))
    if q.grouped_by:
        parts.append("grouped by " + ", ".join(q.grouped_by))
    line = ", ".join(parts) + "."
    if q.measure:
        line += f" Measure: {q.measure}."
    if q.records_total is not None:
        line += f" {q.records_total:,} records behind it."
    return line
