"""``plx.search``: the simple Ask's one text search (mail, Teams, SharePoint files and
captured originals the reader may read), beside ``plx.sql`` for the business tables.

Mail and Teams: one ranked statement over the communications tables through the reader's
guarded views (``operating.pg.comms_search``, called as the host's internal
``plx.sql_comms_search`` for the session's reader: the same door ``plx.sql`` reads, the
permission predicate inside the statement, never an item gate inside a row-limited walk).
SharePoint files and captured originals (not yet served as a table) and any host that
does not serve the mail tables: ``plx.documents`` through the host's own path, its hits cut
to what a search result needs (citation, kind, title, sender, date, snippet, direction).
``plx.open`` reads a mail or Teams item through the same views by its handle
(``plx.sql_comms_open``); any other citation through ``plx.read``.

Freightcom data is read like any other (the owner dropped that rule 11-23).
An unknown argument, or a result that is neither a hit list nor an error, fails closed."""
from __future__ import annotations

from contextvars import ContextVar
import json
import math
import os
from pathlib import Path
import re
import time
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import quote, unquote

from operating import read_ceiling

TOOL_NAME = "plx.search"
OPEN_NAME = "plx.open"
TOOL_NAMES = (TOOL_NAME, OPEN_NAME)
DOCUMENTS = "plx.documents"
READ = "plx.read"
COMMS_SEARCH = "plx.sql_comms_search"   # ontology_tools_sql.COMMS_SEARCH
COMMS_OPEN = "plx.sql_comms_open"
# the sources the comms leg may search; what it did search is its ``searched.sources``
# (SharePoint files only for a full reader: anyone else's go to plx.documents)
COMMS_SOURCES = ("graph_mail", "teams", "sharepoint")
RECORDS_SEARCH = "plx.sql_records_search"   # ontology_tools_sql.RECORDS_SEARCH
RECORDS = "records"     # the structured records of every system (``records_search``)
# the one records leg error that is the search's own (the query itself is wrong); any
# other (not served, busy, a failed or refused statement, timeout) leaves the other legs'
# hits standing and is said as a gap
RECORDS_OWN_ERRORS = frozenset({"invalid_input"})
# the tables path gives way to the old one: not served here, or the business tables are
# not built / mid-swap / behind the people exclusion (the old path keeps its own gates)
FALLBACK = frozenset({"not_served", "not_ready"})
# plx.open also reads the old way when the store refused the comms statement itself (a
# missing grant: never an out-of-scope row, which the comms path answers as no comms row)
OPEN_FALLBACK = FALLBACK | {"not_readable"}
ALL_SOURCES = ("graph_mail", "sharepoint", "original", "teams", RECORDS)
# the sources a person's Ask chose (``ask_optionality.search_sources_for``), set on their session's host:
# a search never reads a source outside them, whatever the model asks for (unset: every source)
SCOPE_ENV = "PLX_SEARCH_SCOPE"


def search_scope() -> tuple[str, ...] | None:
    raw = os.environ.get(SCOPE_ENV)
    if raw is None:
        return None
    return tuple(x for x in (p.strip() for p in raw.split(",")) if x in ALL_SOURCES)
# one item's window: within what the client shows of one result
# (``mcp_server_evidence.CLIENT_SHOWN_CHARS``) even when its text is escaped as JSON at the
# worst rate (quotes and line breaks: 1.8 characters a character; a mail measured 1.67); a
# longer text is read on from its next offset. 12-04 (owner: no limits on what the Ask can
# see; CLIENT_SHOWN_CHARS 48,000 -> 400,000): 26,000 -> 216,000
OPEN_MAX_CHARS = 216000
# plx.open with ``citations``: any number in one call (owner 11-23: no cap); each one's
# window, the call's time for opening: none. What one response holds is the client's window
# (``MANY_BYTES``): items past it come back ``not_opened`` BY THE CITATION SENT, without being
# read, and are opened again in the next call, so every citation is reached.
MANY_MAX = 40   # the batch the tests and a plain call use; not a limit (see above)
MANY_MIN_WINDOW = 1000   # a window never shrinks below this for a long list: the list is cut by items instead
MANY_CHARS = 160000
# what one several-citation call's text and envelope may come to: each window is cut so
# the windows together hold at most ``MANY_TEXT`` characters, and items past ``MANY_BYTES``
# of encoded result are sent back not opened (open them again) instead of the whole call
# failing for its size (11-22: 8 citations at 2,500 each failed whole). Measured as the
# host sends it: the result's JSON as a JSON string (a mail's line breaks and quotes are
# escaped twice), within what the client shows of one result (CLIENT_SHOWN_CHARS).
# 12-04 (CLIENT_SHOWN_CHARS 48,000 -> 400,000): MANY_CHARS 20,000 -> 160,000, MANY_TEXT
# 34,000 -> 300,000, MANY_BYTES 42,000 -> 360,000
MANY_TEXT = 300000
MANY_BYTES = 360000
_NEAR_WORD = re.compile(r"[^\W_]+", re.UNICODE)
DEFAULT_LIMIT = 20
MAX_HITS = 50   # the contract's documents maxItems (and limit maximum)
# Per-source wall-clock deadlines: safety ceilings only (``operating.runaway``, owner
# 12-08: no caps except permissions), never waits: a healthy search returns when it is done
# and a leg is stopped only when it is a runaway. Invariant: every inner statement ceiling
# (RUNAWAY) < its leg's deadline (LEG) < the outer deadline (OUTER).
from operating.runaway import LEG_SECONDS as _LEG, OUTER_SECONDS as _OUTER  # noqa: E402
SOURCE_TIMEOUT_DEFAULT_SECONDS = _LEG
MAIL_SOURCE_TIMEOUT_DEFAULT_SECONDS = _LEG
OUTER_TIMEOUT_DEFAULT_SECONDS = _OUTER
SOURCE_TIMEOUT_MIN_SECONDS = 0.05
OUTER_TIMEOUT_MIN_SECONDS = 1.0
SOURCE_TIMEOUT_MAX_SECONDS = _LEG
OUTER_TIMEOUT_MAX_SECONDS = _OUTER

def _parse_timeout_seconds(
    raw: Any,
    default: float,
    *,
    min_s: float = SOURCE_TIMEOUT_MIN_SECONDS,
    max_s: float = SOURCE_TIMEOUT_MAX_SECONDS,
) -> float:
    """Parse a positive finite float timeout from env, falling back to ``default`` on
    invalid/non-positive/NaN/inf values and clamping to ``[min_s, max_s]``."""
    if raw is None or str(raw).strip() == "":
        return default
    try:
        val = float(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if not math.isfinite(val) or val <= 0:
        return default
    return max(min_s, min(max_s, val))


def parse_outer_timeout_seconds(raw: Any) -> float:
    """Parse ``PLX_SEARCH_OUTER_TIMEOUT_SECONDS`` (default ``OUTER_TIMEOUT_DEFAULT_SECONDS``,
    finite positive clamped to ``[OUTER_TIMEOUT_MIN_SECONDS, OUTER_TIMEOUT_MAX_SECONDS]``)."""
    return _parse_timeout_seconds(
        raw,
        OUTER_TIMEOUT_DEFAULT_SECONDS,
        min_s=OUTER_TIMEOUT_MIN_SECONDS,
        max_s=OUTER_TIMEOUT_MAX_SECONDS,
    )


SOURCE_TIMEOUT_SECONDS = _parse_timeout_seconds(
    os.environ.get("PLX_SEARCH_SOURCE_TIMEOUT_SECONDS"),
    SOURCE_TIMEOUT_DEFAULT_SECONDS,
)
MAIL_SOURCE_TIMEOUT_SECONDS = _parse_timeout_seconds(
    os.environ.get("PLX_SEARCH_MAIL_TIMEOUT_SECONDS"),
    MAIL_SOURCE_TIMEOUT_DEFAULT_SECONDS,
)
OUTER_TIMEOUT_SECONDS = parse_outer_timeout_seconds(
    os.environ.get("PLX_SEARCH_OUTER_TIMEOUT_SECONDS")
)


def _leg_timeout_seconds(sources: Sequence[str], *, allow_mail: bool = True) -> float:
    """Per-source deadline: ``MAIL_SOURCE_TIMEOUT_SECONDS`` for mail legs (``graph_mail``),
    ``SOURCE_TIMEOUT_SECONDS`` for SharePoint, original, Teams-only, and records legs."""
    if allow_mail and "graph_mail" in sources:
        return MAIL_SOURCE_TIMEOUT_SECONDS
    return SOURCE_TIMEOUT_SECONDS

_TOOLS = json.loads((Path(__file__).with_name("ontology_tool_contracts.json"))
                    .read_text(encoding="utf-8"))["tools"]
_CONTRACT = _TOOLS[TOOL_NAME]
# One plx.read window at most (its contract's own bound): a longer read pages by
# text_offset. Asked for more in one read, plx.read refuses the call
# (invalid_input), and every hit was left out unchecked (live 11-18: no document at all).
CHECK_PAGE_CHARS: int = _TOOLS[READ]["input"]["properties"]["max_chars"]["maximum"]
DESCRIPTION: str = _CONTRACT["description"]
INPUT_SCHEMA: dict[str, Any] = _CONTRACT["input"]
_OK = _CONTRACT["output"]["oneOf"][0]
MAX_GAPS = _OK["properties"]["gaps"]["maxItems"]
READ_ALL, READ_FAILED = _OK["properties"]["rollup"]["properties"]["read"]["enum"]
_KEPT = frozenset(_OK["properties"]) - {"documents", "egress_withheld"}
_HIT = frozenset(_OK["properties"]["documents"]["items"]["properties"])
TOOL: dict[str, Any] = {"name": TOOL_NAME, "description": DESCRIPTION,
                        "inputSchema": INPUT_SCHEMA, "annotations": {"readOnlyHint": True}}
_OPEN = _TOOLS[OPEN_NAME]
OPEN_TOOL: dict[str, Any] = {"name": OPEN_NAME, "description": _OPEN["description"],
                             "inputSchema": _OPEN["input"],
                             "annotations": {"readOnlyHint": True}}


# the times a read item carries (its own fields): any of them at or after a replay's
# ceiling, or none at all, and the item is not shown under it
_TIMES = ("received_date_time", "sent_date_time", "created_date_time",
          "last_modified_date_time", "received_at", "sent_at", "created_at", "modified_at",
          "last_modified", "created", "date")


def _known_before(got: Mapping[str, Any], moment: Any) -> bool:
    fields = got.get("fields") if isinstance(got.get("fields"), Mapping) else {}
    times = [fields[k] for k in _TIMES if isinstance(fields.get(k), str) and fields[k]]
    return bool(times) and not any(read_ceiling.after(t, moment) for t in times)


def _error(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


def arguments_for_documents(arguments: Any) -> dict[str, Any]:
    """``plx.search``'s arguments as the ``plx.documents`` call they are, or ValueError."""
    if not isinstance(arguments, Mapping):
        raise ValueError("arguments must be an object")
    unknown = sorted(set(arguments) - set(INPUT_SCHEMA["properties"]))
    if unknown:
        raise ValueError("unknown arguments: " + ", ".join(unknown)[:200])
    if not (arguments.get("query") or arguments.get("participant")):
        raise ValueError("send query (words) or participant (an address or @domain)")
    out = dict(arguments)
    out.setdefault("limit", DEFAULT_LIMIT)
    return out


def compact(result: Any) -> dict[str, Any]:
    """``plx.documents``' result as ``plx.search`` answers it (module doc)."""
    if not isinstance(result, Mapping):
        return _error("search_failed", "the search gave no result")
    if "error" in result:
        return {"error": result["error"]}
    documents = result.get("documents")
    if not isinstance(documents, list):
        return _error("search_failed", "the search gave no hit list")
    hits = []
    for document in documents:
        if not isinstance(document, Mapping):
            continue
        hit = {k: v for k, v in document.items() if k in _HIT}
        hits.append(hit)
    out = {k: v for k, v in result.items() if k in _KEPT}
    out["documents"] = hits
    return out


class _Leg:
    """One leg of a search on its own thread (the caller's contextvars carried over: the
    reader's ceiling and the call's phases), so mail/Teams text, documents and records
    read together. ``result(timeout=...)`` enforces a hard wall-clock deadline so a
    stalled SharePoint/original/PG leg never hangs ``plx.search`` for minutes."""

    def __init__(self, fn: Callable[[], Any], *, deadline: float | None = None) -> None:
        import contextvars
        import threading
        from operating.search import plug
        self._done = threading.Event()
        self._value: Any = None
        self._error: BaseException | None = None
        self._started = time.monotonic()
        self.timed_out = False
        ctx = contextvars.copy_context()

        def bounded() -> Any:
            # the leg's own deadline, for the waits inside it (``plug.leg_remaining``: the
            # meaning ranking is waited for up to it, not a fixed fraction of a second)
            with plug.leg_deadline(deadline):
                return fn()

        def work() -> None:
            try:
                self._value = ctx.run(bounded)
            except BaseException as exc:  # noqa: BLE001 - re-raised by result()
                self._error = exc
            finally:
                self._done.set()
        threading.Thread(target=work, name="plx-search-leg", daemon=True).start()

    def wait(self, timeout: float | None = None, *, deadline: float | None = None) -> bool:
        """Wait up to ``timeout`` seconds and never past ``deadline`` (monotonic)."""
        waits: list[float] = []
        if timeout is not None:
            waits.append(max(0.0, timeout))
        if deadline is not None:
            waits.append(max(0.0, deadline - time.monotonic()))
        if not waits:
            return self._done.wait()
        return self._done.wait(min(waits))

    def result(self, timeout: float | None = None, *, deadline: float | None = None) -> Any:
        waits: list[float] = []
        if timeout is not None:
            waits.append(max(0.0, timeout - (time.monotonic() - self._started)))
        if deadline is not None:
            waits.append(max(0.0, deadline - time.monotonic()))
        if waits:
            if not self._done.wait(min(waits)):
                self.timed_out = True
                raise TimeoutError("source_timeout")
        else:
            self._done.wait()
        if self._error is not None:
            raise self._error
        return self._value


def _timeout_result(sources: Sequence[str], seconds: float) -> dict[str, Any]:
    """Clean partial-result payload for a source leg that exceeded its hard deadline."""
    names = list(dict.fromkeys(str(s) for s in sources if s))
    label = ", ".join(names) or "search"
    return {
        "documents": [],
        "searched": {"sources": names},
        "timed_out_sources": names,
        "gaps": [{
            "state": "inaccessible",
            "reason": "timeout",
            "subject": label,
            "detail": (
                f"search of {label} exceeded the {seconds:.1f}s per-source deadline and "
                "was stopped cleanly; partial results from other sources are returned"
            ),
        }],
        "completeness": {
            "complete": False,
            "truncated": False,
            "returned": 0,
            "reason": "timeout",
        },
    }


# Shared outer deadline propagated from ``paged()`` to every ``run()`` inside it so
# retries can never stack fresh outer budgets (Wave 26B).
_PAGED_DEADLINE: ContextVar[float | None] = ContextVar("plx_search_paged_deadline", default=None)


def run(call_documents: Callable[[dict[str, Any]], Any], arguments: Any,
        call_read: Callable[[dict[str, Any]], Any] | None = None,
        call_comms: Callable[[dict[str, Any]], Any] | None = None,
        call_records: Callable[[dict[str, Any]], Any] | None = None,
        comms_files: bool | None = None,
        files_seen: Callable[[bool], None] | None = None,
        *,
        outer_deadline: float | None = None) -> dict[str, Any]:
    """One ``plx.search``: mail and Teams through ``call_comms`` (the host's internal
    ``plx.sql_comms_search`` for the session's reader: the guarded views), files and originals through
    ``call_documents`` (its ``plx.documents``). A participant searches mail only; a
    cursor continues the list it came from. Without ``call_comms``, or where the host does
    not serve the mail tables (``not_served``), everything goes to ``plx.documents``.
    Records (``call_records``, the host's internal ``plx.sql_records_search``: the
    structured records of every system through ``plx.sql``'s door, found by their label
    words): searched with query words, never for a participant; where they are not served
    or the search would read too much, the other hits stand and a gap says so.

    The documents leg reads beside the others when its sources are known before the mail and
    Teams leg answers: ``comms_files`` says whether that leg searches the files for this
    reader (what ``files_seen`` was told by the session's last search; None: not known yet,
    and the documents wait for it, as before). A guess the answer proves wrong is set aside
    and the documents are searched again with the sources as decided, so the hits are always
    those of reading the legs one after the other."""
    try:
        wanted = arguments_for_documents(arguments)
    except ValueError as exc:
        return _error("invalid_input", str(exc))
    # each leg's time on the call's record (``call_phases``: the result's _meta only)
    call_comms_sp = _timed("comms_files", call_comms)
    call_documents, call_read, call_comms, call_records = (
        _timed("documents", call_documents), _timed("read", call_read),
        _timed("comms", call_comms), _timed("records", call_records))
    try:
        moment = read_ceiling.ceiling()
    except read_ceiling.CeilingInvalid as exc:
        return _error("not_ready", str(exc))
    if moment is not None:
        # a replay of a past moment (``read_ceiling``): every leg searches before it
        wanted["until"] = read_ceiling.clamp_until(wanted.get("until"), moment)
    scope = search_scope()
    if scope is not None:
        kept = [x for x in (wanted.get("sources") or ALL_SOURCES) if x in scope]
        if not kept:
            return _error("excluded_by_scope", "the sources chosen for this question leave out every "
                          "source this search names; it read nothing")
        wanted["sources"] = kept
    sources = list(wanted.get("sources") or ALL_SOURCES)
    cursor = wanted.get("cursor")
    records = (call_records is not None and RECORDS in sources and bool(wanted.get("query"))
               and not wanted.get("participant"))
    sources = [x for x in sources if x != RECORDS]
    comms = [x for x in sources if x in COMMS_SOURCES] if call_comms is not None else []
    docs = [] if wanted.get("participant") and comms else [
        x for x in sources if x not in comms]
    if isinstance(cursor, str):
        if cursor.startswith("a1:") and "graph_mail" not in comms:
            return _error("invalid_input", "not a cursor of this search")
        comms, docs, records = ((comms, [], False) if cursor.startswith(("c1:", "a1:", "m1:")) else
                                ([], [], records) if cursor.startswith("r1:") else
                                ([], docs, False))
    if not (comms or docs or records):
        if wanted.get("sources") and not sources:   # only records asked, none searchable
            return _error("invalid_input", "records are searched by query words only")
        docs = sources
    # Isolate SharePoint into its own parallel leg (``SOURCE_TIMEOUT_SECONDS``) whenever both
    # graph_mail and sharepoint are in comms (non-cursor, non-participant) so SharePoint
    # strictly obeys the leg's own deadline and can never stall a slower graph_mail query.
    split_sp = (
        "graph_mail" in comms and "sharepoint" in comms
        and not isinstance(cursor, str) and not wanted.get("participant")
    )
    comms_sp = ["sharepoint"] if split_sp else []
    if split_sp:
        comms = [x for x in comms if x != "sharepoint"]
    all_comms = [*comms, *comms_sp]
    own_deadline = time.monotonic() + OUTER_TIMEOUT_SECONDS
    shared_deadline = _PAGED_DEADLINE.get()
    deadlines = [d for d in (own_deadline, shared_deadline, outer_deadline) if d is not None]
    outer_deadline = min(deadlines)
    if outer_deadline <= time.monotonic():
        timed = list(dict.fromkeys([*all_comms, *docs, *([RECORDS] if records else [])])) or list(sources)
        return _timeout_result(timed, OUTER_TIMEOUT_SECONDS)
    got = []
    from operating.search import plug
    # mail/Teams text, SharePoint files, documents and records read together in parallel; the
    # mail and file legs share one meaning ranking (``plug.shared_rankings``), each waiting
    # for it up to its own deadline
    with plug.shared_rankings(all_comms):
        comms_leg = _Leg(lambda: call_comms({**{k: v for k, v in wanted.items() if k != "sources"},
                                             "sources": comms}),
                         deadline=min(time.monotonic() + _leg_timeout_seconds(comms),
                                      outer_deadline)) if comms else None
        comms_sp_leg = _Leg(lambda: call_comms_sp({**{k: v for k, v in wanted.items() if k != "sources"},
                                                   "sources": comms_sp}),
                            deadline=min(time.monotonic() + SOURCE_TIMEOUT_SECONDS,
                                         outer_deadline)) if comms_sp else None
    records_leg = _Leg(lambda: _records(call_records, wanted),
                       deadline=min(time.monotonic() + SOURCE_TIMEOUT_SECONDS, outer_deadline)
                       ) if records else None
    # When searching ``sources=["sharepoint"]`` (without ``records``), also surface
    # SharePoint List items (``list_item`` in ``search.chunks`` / ``SharePointListItem``
    # in guarded ``records``) alongside SharePoint drive files.
    sp_lists = (not records and call_records is not None and "sharepoint" in sources
                and bool(wanted.get("query")) and not wanted.get("participant")
                and not isinstance(cursor, str))
    sp_lists_leg = (_Leg(lambda: _sp_list_records(call_records, wanted),
                         deadline=min(time.monotonic() + SOURCE_TIMEOUT_SECONDS, outer_deadline))
                    if sp_lists else None)
    spill = _spill(all_comms, wanted, cursor)
    # When ``split_sp`` already isolates SharePoint into ``comms_sp_leg``, start ``docs_leg``
    # (``original``) in parallel immediately even on a cold helper (``comms_files is None``)
    # so ``original`` never blocks sequentially behind ``comms_sp`` + ``comms`` (h08). If
    # ``comms_sp`` proves the reader is not a full files reader, ``_joined`` still falls back
    # to ``_with_files(sources, docs)`` so ACL and ``comms_files`` dedup stay 100% intact.
    early = (list(docs) if not spill else
             _with_files(sources, docs) if comms_files is False else
             list(docs) if (comms_files is True or split_sp) else None)
    docs_leg = _Leg(lambda: _documents(call_documents, _docs_args(wanted, early), call_read)
                    ) if early and all_comms else None
    extra_legs: list[tuple[_Leg, float]] = []
    comms_budget = _leg_timeout_seconds(comms)
    docs_early_budget = _leg_timeout_seconds(early or (), allow_mail=(early == ["graph_mail"]))
    try:
        return _joined(got, wanted, sources, cursor, comms, docs, records, early, comms_leg,
                       records_leg, docs_leg, call_documents, call_read, files_seen,
                       extra_legs=extra_legs, sp_lists_leg=sp_lists_leg,
                       comms_sp=comms_sp, comms_sp_leg=comms_sp_leg,
                       outer_deadline=outer_deadline)
    finally:
        # Every leg that did not time out ends inside this call, bounded by both its own
        # per-source deadline AND the hard outer wall-clock deadline so finally: can NEVER
        # stack past OUTER_TIMEOUT_SECONDS (still-running daemon legs detach cleanly).
        leg_budgets: list[tuple[Any, float]] = [
            (comms_leg, comms_budget),
            (comms_sp_leg, SOURCE_TIMEOUT_SECONDS),
            (records_leg, SOURCE_TIMEOUT_SECONDS),
            (sp_lists_leg, SOURCE_TIMEOUT_SECONDS),
            (docs_leg, docs_early_budget),
            *extra_legs,
        ]
        for leg, leg_budget in leg_budgets:
            if leg is not None and not leg.timed_out:
                outer_rem = max(0.0, outer_deadline - time.monotonic())
                if outer_rem <= 0.0:
                    if not leg._done.is_set():
                        leg.timed_out = True
                    continue
                leg_rem = max(0.0, leg_budget - (time.monotonic() - leg._started))
                if not leg.wait(min(leg_rem, outer_rem)):
                    leg.timed_out = True


def _joined(got: list[dict[str, Any]], wanted: dict[str, Any], sources: list[str],
            cursor: Any, comms: list[str], docs: list[str], records: bool,
            early: list[str], comms_leg: Any, records_leg: Any, docs_leg: Any,
            call_documents: Callable[[dict[str, Any]], Any],
            call_read: Callable[[dict[str, Any]], Any] | None,
            files_seen: Callable[[bool], None] | None = None,
            *, extra_legs: list[tuple[_Leg, float]] | None = None,
            sp_lists_leg: Any = None,
            comms_sp: Sequence[str] = (),
            comms_sp_leg: Any = None,
            outer_deadline: float | None = None) -> dict[str, Any]:
    """``run``'s answer from its started legs (``run``), enforcing per-source deadlines
    (``MAIL_SOURCE_TIMEOUT_SECONDS`` for mail legs, ``SOURCE_TIMEOUT_SECONDS`` for SharePoint/
    original/records) AND one hard outer wall-clock deadline (``OUTER_TIMEOUT_SECONDS``) across
    all legs and sequential fallbacks so no ``plx.search`` call can ever stack past the cap."""
    default_budget = SOURCE_TIMEOUT_SECONDS
    sp_fallback = False
    sp_served_in_comms = False
    sp_append: dict[str, Any] | None = None
    sp_ok = False
    if comms_sp_leg is not None:
        sp_timed_out = False
        try:
            sp_one = comms_sp_leg.result(timeout=default_budget, deadline=outer_deadline)
        except TimeoutError:
            sp_timed_out = True
            sp_one = _timeout_result(comms_sp, default_budget)
        except Exception as exc:  # noqa: BLE001 - SharePoint spills to docs cleanly
            sp_one = {"error": {"code": "query_failed", "message": type(exc).__name__}}
        if sp_timed_out:
            sp_append = sp_one
        elif isinstance(sp_one, Mapping) and (sp_one.get("error") or {}).get("code") in FALLBACK:
            sp_fallback = True
            docs = _with_files(sources, docs)
        else:
            sp_one = compact(sp_one)
            if "error" in sp_one:
                code = sp_one["error"].get("code")
                if code in COMMS_OWN_ERRORS:
                    return sp_one
                docs = _with_files(sources, docs)
            else:
                sp_ok = True
                served_sp = ((sp_one or {}).get("searched") or {}).get("sources") or []
                sp_served_in_comms = "sharepoint" in served_sp
                if files_seen is not None:
                    files_seen(sp_served_in_comms)
                if sp_served_in_comms:
                    sp_append = sp_one
                else:
                    docs = _with_files(sources, docs)
        # When comms_sp succeeded cleanly (so comms IS served) and docs now differs from
        # early (e.g. first call with comms_files=None or wrong guess), start active_docs
        # immediately in parallel with comms_leg instead of stacking sequentially after it.
        if sp_ok and docs and (docs_leg is None or docs != early):
            outer_rem = (outer_deadline - time.monotonic()) if outer_deadline is not None else default_budget
            if outer_deadline is None or outer_rem > 0.05:
                docs_now = list(docs)
                docs_b = min(
                    _leg_timeout_seconds(docs_now, allow_mail=(docs_now == ["graph_mail"])),
                    max(0.2, outer_rem),
                )
                docs_leg = _Leg(lambda d=docs_now: _documents(call_documents, _docs_args(wanted, d), call_read))
                early = docs_now
                if extra_legs is not None:
                    extra_legs.append((docs_leg, docs_b))
    if comms:
        comms_budget = _leg_timeout_seconds(comms)
        comms_timed_out = False
        try:
            one = comms_leg.result(timeout=comms_budget, deadline=outer_deadline)
        except TimeoutError:
            comms_timed_out = True
            one = _timeout_result(comms, comms_budget)
        except Exception as exc:  # noqa: BLE001 - one leg failing: a gap when others ran
            if not (docs or records or comms_sp_leg is not None):
                raise
            one = {"error": {"code": "query_failed", "message": type(exc).__name__}}
        if comms_timed_out:
            got.append(one)
        elif isinstance(one, Mapping) and (one.get("error") or {}).get("code") in FALLBACK:
            if isinstance(cursor, str) and cursor.startswith("a1:"):
                # Only the guarded mail reader can resume an attachment search.
                return _error("not_ready", "Attachment text search was incomplete.")
            if sp_served_in_comms:
                comms, docs = [], [x for x in sources if x != "sharepoint"]
            else:
                comms, docs = [], [x for x in sources]
        else:
            one = compact(one)
            # files the comms leg did not search (a reader who is not a full reader, or the
            # statement failed) are searched the old way, as before files were a table
            spill = _spill(comms, wanted, cursor)
            answered = "error" not in one
            if "error" in one:
                code = one["error"].get("code")
                if code in COMMS_OWN_ERRORS or not (docs or records or spill or sp_served_in_comms or sp_fallback):
                    return one
                # mail and Teams could not be read this time (timeout, busy, a failed
                # statement): the other legs' hits stand and a gap says so
                rest = [x for x in comms if x != "sharepoint"]
                one = _gap(rest, code, one["error"].get("message")) if rest else None
                if one is not None and code == "timeout":
                    one["timed_out_sources"] = list(rest)
            served = ((one or {}).get("searched") or {}).get("sources") or []
            if spill and answered and files_seen is not None:
                files_seen("sharepoint" in served)   # the next search's documents start at once
            if spill and "sharepoint" not in served:
                docs = _with_files(sources, docs)
            if one is not None:
                got.append(one)
    if sp_append is not None:
        got.append(sp_append)
    if docs:
        docs_budget = _leg_timeout_seconds(docs, allow_mail=(docs == ["graph_mail"]))
        if docs_leg is not None and docs == early:
            active_docs = docs_leg
            try:
                one = active_docs.result(timeout=docs_budget, deadline=outer_deadline)
            except TimeoutError:
                one = _timeout_result(docs, docs_budget)
        else:
            outer_rem = (outer_deadline - time.monotonic()) if outer_deadline is not None else docs_budget
            if outer_deadline is not None and outer_rem <= 0.0:
                one = _timeout_result(docs, OUTER_TIMEOUT_SECONDS)
            else:
                fb_budget = min(docs_budget, max(0.2, outer_rem))
                active_docs = _Leg(lambda: _documents(call_documents, _docs_args(wanted, docs), call_read))
                if extra_legs is not None:
                    extra_legs.append((active_docs, fb_budget))
                try:
                    one = active_docs.result(
                        timeout=fb_budget,
                        deadline=(outer_deadline if outer_deadline is not None and outer_rem >= 0.2 else None),
                    )
                except TimeoutError:
                    one = _timeout_result(docs, fb_budget)
        if "error" in one:
            code = one["error"].get("code")
            if code == "timeout":
                one = _timeout_result(docs, docs_budget)
            elif got and code not in COMMS_OWN_ERRORS:
                one = _docs_gap(docs, code, one["error"].get("message"))
            else:
                return one
        got.append(one)
    if records:
        try:
            one = records_leg.result(timeout=default_budget, deadline=outer_deadline)
        except TimeoutError:
            one = _timeout_result([RECORDS], default_budget)
        if "error" in one:
            if one["error"].get("code") == "timeout":
                one = _timeout_result([RECORDS], default_budget)
            else:
                return one
        got.append(one)
    if sp_lists_leg is not None:
        try:
            sp_one = sp_lists_leg.result(timeout=default_budget, deadline=outer_deadline)
        except Exception:  # noqa: BLE001 - optional SP lists leg never fails files search
            sp_one = None
        if isinstance(sp_one, Mapping) and "error" not in sp_one and sp_one.get("documents"):
            got.append(dict(sp_one))
    return _merged(got)


def _spill(comms: Sequence[str], wanted: Mapping[str, Any], cursor: Any) -> bool:
    """Whether the files go to the documents leg when the comms leg does not search them."""
    return "sharepoint" in comms and not wanted.get("participant") and not isinstance(cursor, str)


def _with_files(sources: Sequence[str], docs: Sequence[str]) -> list[str]:
    """The documents leg's sources once the files are added to them (in ``sources``' order)."""
    return [x for x in sources if x == "sharepoint" or x in docs]


def _docs_args(wanted: Mapping[str, Any], docs: Sequence[str]) -> dict[str, Any]:
    """The documents leg's arguments for ``docs``: every non-record source and none named is
    the documents search's own default (no sources sent)."""
    whole = not wanted.get("sources") and set(docs) == set(ALL_SOURCES) - {RECORDS}
    return ({k: v for k, v in wanted.items() if k != "sources"} if whole
            else {**wanted, "sources": list(docs)})


def _timed(name: str, call: Any) -> Any:
    if call is None:
        return None
    from operating.call_phases import phase

    def timed(arguments: dict[str, Any]) -> Any:
        with phase(name):
            return call(arguments)
    return timed


# the comms leg errors that are the search's own (the query itself is wrong): the whole
# search answers them; any other (busy, timeout, a failed statement) is a gap when another
# leg is searched
COMMS_OWN_ERRORS = frozenset({"invalid_input"})


def _gap(sources: Sequence[str], code: Any, message: Any) -> dict[str, Any]:
    return {"documents": [], "searched": {"sources": list(sources)},
            "gaps": [{"state": "inaccessible", "reason": str(code or "query_failed"),
                      "subject": "mail and Teams",
                      "detail": "mail and Teams were not searched: "
                      + str(message or code or "query_failed")[:300]}],
            "completeness": {"complete": False, "truncated": False, "returned": 0,
                             "reason": str(code or "query_failed")}}


def _docs_gap(sources: Sequence[str], code: Any, message: Any) -> dict[str, Any]:
    names = ", ".join(sources) or "documents"
    return {"documents": [], "searched": {"sources": list(sources)},
            "gaps": [{"state": "inaccessible", "reason": str(code or "query_failed"),
                      "subject": names,
                      "detail": f"{names} were not searched: "
                      + str(message or code or "query_failed")[:300]}],
            "completeness": {"complete": False, "truncated": False, "returned": 0,
                             "reason": str(code or "query_failed")}}


def _records(call_records: Callable[[dict[str, Any]], Any], wanted: dict[str, Any]
             ) -> dict[str, Any]:
    """The records leg (``run``): its hits, or, where it could not run, none and a gap
    saying why; only ``RECORDS_OWN_ERRORS`` are the search's. An answer that is no mapping
    or a raised error is a gap too: the records leg never takes the other legs' hits."""
    try:
        one = call_records({k: v for k, v in wanted.items()
                            if k in ("query", "since", "until", "limit", "cursor")})
    except Exception as exc:  # noqa: BLE001 - one leg failing: a gap, never the search
        one = {"error": {"code": "query_failed", "message": type(exc).__name__}}
    if not isinstance(one, Mapping):
        one = {"error": {"code": "query_failed", "message": "no answer"}}
    error = one.get("error")
    code = ((error.get("code") if isinstance(error, Mapping) else "query_failed")
            if error is not None else None)
    if code is not None and code not in RECORDS_OWN_ERRORS:
        return {"documents": [], "searched": {"sources": [RECORDS]},
                "gaps": [{"state": "inaccessible" if code != "not_served" else
                          "not_ingested", "reason": code, "subject": "records",
                          "detail": "the structured records were not searched: "
                          + str((error if isinstance(error, Mapping) else {}).get(
                              "message") or code)[:300]}],
                "completeness": {"complete": False, "truncated": False, "returned": 0,
                                 "reason": code}}
    return compact(one)


def _sp_list_records(call_records: Callable[[dict[str, Any]], Any], wanted: dict[str, Any]
                     ) -> dict[str, Any] | None:
    """Optional SharePoint-lists leg when searching ``sources=['sharepoint']`` without
    ``records``: surfaces SharePoint List items via ``records_search(chunk_kinds=['list_item'])``
    strictly through the reader's Door. Any error or unsupported host returns None cleanly."""
    try:
        one = call_records({
            **{k: v for k, v in wanted.items() if k in ("query", "since", "until", "limit")},
            "chunk_kinds": ["list_item"],
        })
    except Exception:  # noqa: BLE001 - optional leg: SharePoint files search stands
        return None
    if not isinstance(one, Mapping) or "error" in one:
        return None
    comp = compact(one)
    if "error" in comp or (
        not comp.get("documents")
        and not comp.get("timed_out_sources")
        and not comp.get("gaps")
    ):
        return None
    searched = dict(comp.get("searched") or {})
    searched["sources"] = ["sharepoint"]
    comp["searched"] = searched
    return comp


def _documents(call_documents: Callable[[dict[str, Any]], Any], wanted: dict[str, Any],
               call_read: Callable[[dict[str, Any]], Any] | None) -> dict[str, Any]:
    return compact(call_documents(wanted))


def unread_gap(gap: Mapping[str, Any]) -> bool:
    """A search that failed to read a source, not an optional ranking or display note."""
    reason = gap.get("reason")
    return reason not in ("search_partial", "search_fallback", "snippets_shortened") and (
        gap.get("state") in ("inaccessible", "not_ingested")
        or reason in ("attachment_timeout", "attachment_unread", "query_timeout",
                      "query_failed", "timeout", "cursor_repeated"))


def unread_source(result: Mapping[str, Any]) -> str | None:
    """A mandatory read can fail alongside a successful, paginated sibling."""
    for gap in result.get("gaps") or ():
        if isinstance(gap, Mapping) and unread_gap(gap):
            return gap.get("reason") or "query_failed"
    if result.get("timed_out_sources"):
        return "timeout"
    reason = (result.get("completeness") or {}).get("reason")
    return reason if reason in ("timeout", "query_timeout", "query_failed", "page_failed",
                                "scan_cap", "partial_scope", "withheld_run") else None


def _incomplete(result: dict[str, Any], reason: str) -> dict[str, Any]:
    # Neither coverage basis (every match read, known additional matches) holds.
    done = dict(result.get("completeness") or {})
    done["complete"] = False
    done.setdefault("reason", reason)
    done.pop("total", None)
    out = {**result, "completeness": done}
    out.pop("coverage", None)
    return out


def _merged(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Several lists as one, newest first; truncated when any is (the first truncated
    list's cursor continues it)."""
    if len(results) == 1:
        reason = unread_source(results[0])
        return _incomplete(results[0], reason) if reason else results[0]
    raw_docs = sorted((d for r in results for d in r["documents"]),
                      key=lambda d: d.get("date") or "", reverse=True)
    documents = []
    seen_cites: set[str] = set()
    for d in raw_docs:
        cite = d.get("citation") if isinstance(d, Mapping) else None
        if isinstance(cite, str) and cite:
            if cite in seen_cites:
                continue
            seen_cites.add(cite)
        documents.append(d)
    sources: list[str] = []
    for r in results:
        sources += [x for x in (r.get("searched") or {}).get("sources") or ()
                    if x not in sources]
    base_searched = next(
        (r.get("searched") for r in results
         if not r.get("timed_out_sources") and isinstance(r.get("searched"), Mapping)),
        results[0].get("searched"),
    )
    searched = dict(base_searched or {})
    searched["sources"] = sources or ["graph_mail"]
    widened = [w for r in results for w in [(r.get("searched") or {}).get("widened")] if w]
    if widened:
        searched["widened"] = "; ".join(dict.fromkeys(widened))[:300]
    depth = [w for r in results for w in [(r.get("searched") or {}).get("depth")] if w]
    searched.pop("depth", None)
    if depth:
        searched["depth"] = "; ".join(dict.fromkeys(depth))[:600]
    cut = [r["completeness"] for r in results
           if (r.get("completeness") or {}).get("truncated")]
    # how many matched in all: each leg's own count, or its hits when it read every match
    each = [(r.get("completeness") or {}).get("total") if isinstance(
        (r.get("completeness") or {}).get("total"), int) else
        len(r["documents"]) if not (r.get("completeness") or {}).get("truncated") else None
        for r in results]
    gaps = [g for r in results for g in r.get("gaps") or ()]
    if len(gaps) > MAX_GAPS:
        # A page full of notices must not hide a failed sibling.
        gaps.sort(key=lambda g: not unread_gap(g))
    out: dict[str, Any] = {
        "documents": documents, "searched": searched,
        "gaps": gaps[:MAX_GAPS],
        "completeness": {"complete": not cut and all(
            (r.get("completeness") or {}).get("complete", True) for r in results),
            "truncated": bool(cut), "returned": len(documents),
            "next_cursor": cut[0].get("next_cursor") if cut else None}}
    # every cut list's own cursor, with the sources it continues: a search whose legs are
    # each cut is read to the end leg by leg (the single ``next_cursor`` is the first's)
    # (a leg that already lists several continuations, as the comms leg does for its
    # attachment-only mail, hands them on as they are)
    more = [c for r in results if (r.get("completeness") or {}).get("truncated")
            for c in ((r.get("completeness") or {}).get("continue") or [
                {"sources": list((r.get("searched") or {}).get("sources") or ()),
                 "cursor": (r.get("completeness") or {}).get("next_cursor")}])
            if c.get("cursor")]
    if more and not out["completeness"]["next_cursor"]:
        out["completeness"]["next_cursor"] = more[0]["cursor"]
    if len(more) > 1:
        out["completeness"]["continue"] = more
    if cut and None not in each:
        out["completeness"]["total"] = sum(each)
    if not out["completeness"]["complete"]:
        out["completeness"]["reason"] = (cut[0].get("reason") if cut else None) or next(
            ((r.get("completeness") or {}).get("reason") for r in results
             if (r.get("completeness") or {}).get("reason")), "page_cap")
    for key in ("egress_withheld", "unchecked", "meetings_elsewhere"):
        left = sum(r.get(key, 0) for r in results)
        if left:
            out[key] = left
    named = sorted({n for r in results for n in r.get("meetings_elsewhere_organizers") or ()})
    if named:
        out["meetings_elsewhere_organizers"] = named
    timed_out = list(dict.fromkeys(
        src for r in results for src in (r.get("timed_out_sources") or ()) if src
    ))
    if timed_out:
        out["timed_out_sources"] = timed_out
    reason = unread_source(out)
    if not reason:
        # A leg may say why it stopped only in completeness. A sibling cursor
        # must still be followed, but page_cap alone would lose the failure.
        reason = next((why for r in results if (why := unread_source(r))), None)
        if reason:
            out["completeness"]["reason"] = reason
    return _incomplete(out, reason) if reason else out


# the continuations a reader of a list need not follow: the widened streams (hits holding
# some of the words or close in meaning, attachment-only mail) the exact list is complete
# without
WIDENED_REASONS = ("meaning_continue", "attachments_continue")
WIDENED_PREFIXES = ("m1:", "a1:")


def continuations(completeness: Any) -> list[str]:
    """The cursors of a search result's ``completeness`` that continue its own lists (one
    definition: the answer repair demands them, ``ask_legs.unfollowed``, and a period search
    follows them on the host, ``search_whole``): each leg's cursor in ``continue``, else
    ``next_cursor``; never a widened stream's (``WIDENED_REASONS`` / ``WIDENED_PREFIXES``)."""
    comp = completeness if isinstance(completeness, Mapping) else {}
    cont = [c for c in comp.get("continue") or () if isinstance(c, Mapping) and c.get("cursor")]
    if cont:
        return [str(c["cursor"]) for c in cont
                if str(c.get("reason") or "") not in WIDENED_REASONS
                and not str(c["cursor"]).startswith(WIDENED_PREFIXES)]
    nc = comp.get("next_cursor")
    reason = str(comp.get("reason") or "")
    return ([str(nc)] if nc and reason not in WIDENED_REASONS
            and not str(nc).startswith(WIDENED_PREFIXES) else [])


def with_coverage(result: Any, arguments: Any) -> Any:
    """``result`` (``fitted``'s) with its ``coverage`` (Ask plan A1a): how many items the
    search found (``matched``), how many are shown, the sources and dates it covered and
    how deep it read (``searched.depth``). ``matched`` is exact when the search read every
    match (its hits, those that did not fit one response, those kept from the model); when
    a next page continues the list it is not counted (null, ``matched_basis`` says so and
    the cursor reaches the rest)."""
    if not isinstance(result, dict) or "error" in result:
        return result
    reason = unread_source(result)
    if reason:
        return _incomplete(result, reason)
    # A table continuation temporarily replaces the failed source's reason.
    # Its cursor pages the table, not the matches the source could not read.
    rollup = result.get("rollup")
    if isinstance(rollup, Mapping) and rollup.get("read") == READ_FAILED:
        return _incomplete(result, "page_failed")
    searched = result.get("searched") or {}
    done = result.get("completeness") or {}
    shown = len(result.get("documents") or ())
    asked = arguments if isinstance(arguments, Mapping) else {}
    cover: dict[str, Any] = {
        "shown": shown, "sources": list(searched.get("sources") or ()),
        "since": searched.get("since") or asked.get("since"),
        "until": searched.get("until") or asked.get("until"),
        "depth": searched.get("depth")}
    total = done.get("total") if isinstance(done.get("total"), int) else None
    if total is None and (done.get("next_cursor") or done.get("truncated")):
        cover.update(matched=None, matched_basis="not counted: more items match than this "
                     "page lists; its cursor continues them")
    else:
        cover.update(matched=(shown if total is None else total)
                     + int(result.get("egress_withheld") or 0)
                     + int(result.get("unchecked") or 0), matched_basis="every match read")
    return {**result, "coverage": cover}


SNIPPETS_CUT = ("snippets were shortened to fit one response; plx.open on a hit's citation "
                "(or its ref) gives the whole text")


def with_cut_note(result: dict[str, Any]) -> dict[str, Any]:
    """``result`` saying, once, at its top level (a gap, the contract's place for it) that
    its snippets were shortened and ``plx.open`` gives the whole text; where the gap list
    already holds its 20, the same words join ``searched.depth``. Said once, never twice."""
    if not any(isinstance(d, dict) and any(
            isinstance(d.get(f), dict) and d[f].get("truncated") for f in ("snippet", "title"))
            for d in result.get("documents") or ()):
        return result
    gaps = list(result.get("gaps") or [])
    if any(g.get("reason") == "snippets_shortened" for g in gaps) \
            or SNIPPETS_CUT in str((result.get("searched") or {}).get("depth") or ""):
        return result
    if len(gaps) < MAX_GAPS:
        return {**result, "gaps": gaps + [{
            "state": "unknown", "reason": "snippets_shortened", "subject": "snippets",
            "detail": SNIPPETS_CUT}]}
    searched = dict(result.get("searched") or {})
    searched["depth"] = ((searched.get("depth") + "; ") if searched.get("depth") else "") \
        + SNIPPETS_CUT
    return {**result, "searched": searched}


def fitted(result: Any, fits: Callable[[dict[str, Any]], bool]) -> Any:
    """``result`` (``run``'s) as it is: a result that does not fit one response is read
    again as a smaller page by ``paged`` (its legs' own cursors continue the rest), never
    cut shorter (the 400 / 200 character snippet stages are gone: a snippet is shown whole
    until one hit alone does not fit, ``_last_resort``)."""
    return result


def over(result: Any, fits: Callable[[dict[str, Any]], bool]) -> bool:
    """Whether a search answer is too large for one response: more hits than the
    contract's ``MAX_HITS``, or not ``fits``."""
    if not isinstance(result, dict) or "error" in result:
        return False
    return len(result.get("documents") or ()) > MAX_HITS or not fits(result)


# a merged list cut to fit keeps up to this many hits of every source that has any before
# the rest is filled newest first (``fair_cut``): 40 newer mails never push out 3 older files
FAIR_PER_SOURCE = 3


def fair_cut(docs: Sequence[Any], k: int) -> list[Any]:
    """``k`` of ``docs`` (a merged list, newest first): each source's (``kind``'s) first
    ``FAIR_PER_SOURCE`` hits, taken a round at a time across the sources while room is left
    (so no source loses its only hits to another's), then the rest in list order; returned in
    list order, so the order within a source is unchanged."""
    if k >= len(docs):
        return list(docs)
    if k <= 0:
        return []
    by_source: dict[Any, list[int]] = {}
    for at, d in enumerate(docs):
        by_source.setdefault(d.get("kind") if isinstance(d, Mapping) else None, []).append(at)
    taken: set[int] = set()
    for turn in range(FAIR_PER_SOURCE):
        for places in by_source.values():
            if len(taken) >= k:
                break
            if turn < len(places):
                taken.add(places[turn])
    for at in range(len(docs)):
        if len(taken) >= k:
            break
        taken.add(at)
    return [docs[at] for at in sorted(taken)]


def _trim_documents_in_memory(
    result: dict[str, Any],
    fits: Callable[[dict[str, Any]], bool],
) -> dict[str, Any]:
    """Trim ``result['documents']`` in memory via binary search so ``result`` fits
    ``MAX_HITS`` and ``fits`` without re-running slow Postgres queries, every source keeping
    its first hits (``fair_cut``). Preserves honest completeness/coverage metadata and clears
    stale leg cursors that no longer align with the trimmed list."""
    docs = list(result.get("documents") or ())
    if len(docs) <= 1:
        return result

    def _build(k: int) -> dict[str, Any]:
        kept = fair_cut(docs, k)
        comp = dict(result.get("completeness") or {})
        comp["complete"] = False
        comp["truncated"] = True
        comp["returned"] = len(kept)
        comp["next_cursor"] = None
        comp.pop("continue", None)
        comp["reason"] = "result_trimmed"
        out: dict[str, Any] = {**result, "documents": kept, "completeness": comp}
        if isinstance(result.get("coverage"), Mapping):
            cov = dict(result["coverage"])
            cov["shown"] = len(kept)
            out["coverage"] = cov
        return out

    hi = min(len(docs), MAX_HITS)
    lo = 1
    best = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        trial = _build(mid)
        if fits(trial):
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    if best >= 1:
        return _build(best)
    return _build(1)


# a smaller page is searched again (``paged``) only while the outer deadline leaves this many
# times the last search's time, and at least this many seconds
RETRY_HEADROOM_FACTOR = 1.5
RETRY_HEADROOM_MIN_SECONDS = 4.0


def paged(search: Callable[[dict[str, Any]], Any], arguments: Any,
          fits: Callable[[dict[str, Any]], bool], *,
          outer_deadline: float | None = None) -> Any:
    """``search(arguments)`` (``run`` then ``fitted``) as one page that fits one response,
    bounded by ONE shared ``OUTER_TIMEOUT_SECONDS`` deadline across the entire call.

    When the first search already timed out a leg, spent most of the shared outer deadline,
    or has no continuation cursors (all hits already fetched), ``documents`` are trimmed in
    memory via binary search instead of re-running slow Postgres queries in a retry loop.
    Fast cursor-paginated queries with ample remaining deadline still scale ``limit``
    proportionally so leg cursors stay exact."""
    asked = dict(arguments) if isinstance(arguments, Mapping) else arguments
    own_deadline = time.monotonic() + OUTER_TIMEOUT_SECONDS
    parent_deadline = _PAGED_DEADLINE.get()
    deadlines = [d for d in (own_deadline, parent_deadline, outer_deadline) if d is not None]
    deadline = min(deadlines)
    token = _PAGED_DEADLINE.set(deadline)
    try:
        t0 = time.monotonic()
        result = search(asked)
        first_elapsed = time.monotonic() - t0
        if not isinstance(asked, dict) or not over(result, fits):
            return result
        limit = asked.get("limit") if isinstance(asked.get("limit"), int) else DEFAULT_LIMIT
        # Re-query as a smaller page (its legs' cursors continue the rest: lossless) while
        # the shared outer deadline leaves room for another search as long as the last one
        # took (RETRY_HEADROOM_FACTOR times it, at least RETRY_HEADROOM_MIN_SECONDS); only
        # past that, or with a timed-out leg (which would time out again), is ``documents``
        # trimmed in memory (``result_trimmed``: its cursors cannot continue a trimmed page).
        last_elapsed = first_elapsed
        retries = 0
        max_retries = 8
        prev_shown: int | None = None
        while (
            limit > 1
            and retries < max_retries
            and over(result, fits)
            and not (result.get("timed_out_sources") or ())
            and (deadline - time.monotonic()) >= max(RETRY_HEADROOM_MIN_SECONDS,
                                                     RETRY_HEADROOM_FACTOR * last_elapsed)
        ):
            shown = max(1, len(result.get("documents") or ()))
            base = min(limit, shown)
            if prev_shown is not None and shown >= prev_shown:
                scaled = base // 2
            elif shown > MAX_HITS:
                scaled = int(base * min(MAX_HITS, shown) / shown * 0.9)
            else:
                raw_bytes = _encoded(result)
                if raw_bytes > MANY_BYTES:
                    scaled = int(base * (MANY_BYTES / raw_bytes) * 0.9)
                else:
                    scaled = base // 2
                if scaled >= base:
                    scaled = base // 2
            prev_shown = shown
            limit = max(1, min(base - 1, scaled))
            retries += 1
            rt0 = time.monotonic()
            result = search({**asked, "limit": limit})
            last_elapsed = time.monotonic() - rt0
        if isinstance(result, dict) and over(result, fits):
            result = _trim_documents_in_memory(result, fits)
        return _last_resort(result, fits)
    finally:
        _PAGED_DEADLINE.reset(token)


# what a hit's snippet and title are cut to, longest first, when a page of one hit (or one
# per leg) still does not fit: the rest of its text is read with plx.open (text_offset), so
# the hit is shown in parts, never refused
LAST_RESORT = (100, 50, 20, 0)


def _last_resort(result: Any, fits: Callable[[dict[str, Any]], bool]) -> Any:
    if not over(result, fits) or not isinstance(result, dict):
        return result
    documents = list(result.get("documents") or [])
    for most in LAST_RESORT:
        cut = [_short_snippet(_short_title(d, most), most) for d in documents]
        trial = with_cut_note({**result, "documents": cut})
        if fits(trial):
            return trial
    return result


def _short_title(hit: Any, most: int) -> Any:
    """``hit`` with its title's text cut to ``most`` characters (said ``truncated``)."""
    title = hit.get("title") if isinstance(hit, dict) else None
    if not (isinstance(title, dict) and isinstance(title.get("untrusted_text"), str)
            and len(title["untrusted_text"]) > most):
        return hit
    return {**hit, "title": {**title, "untrusted_text": title["untrusted_text"][:most],
                             "truncated": True}}


def _short_snippet(hit: Any, most: int) -> Any:
    """``hit`` with its snippet's text cut to ``most`` characters (said ``truncated``)."""
    snip = hit.get("snippet") if isinstance(hit, dict) else None
    if not (isinstance(snip, dict) and isinstance(snip.get("untrusted_text"), str)
            and len(snip["untrusted_text"]) > most):
        return hit
    return {**hit, "snippet": {**snip, "untrusted_text": snip["untrusted_text"][:most],
                               "truncated": True}}


def _near_words(value: Any) -> list[str] | None:
    """``near``'s words (as plx.search splits a query), at most ``comms_search``'s
    MAX_TERMS; None: not a usable value."""
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        return None
    words = list(dict.fromkeys(w.casefold() for w in _NEAR_WORD.findall(value)))
    return words[:16] or None


def open_one(call_read: Callable[[dict[str, Any]], Any], arguments: Any,
             call_comms: Callable[[dict[str, Any]], Any] | None = None, *,
             resolve: Callable[[str], Any] = lambda citation: citation,
             clock: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    """One ``plx.open``: a mail or Teams item through ``call_comms`` (the host's internal
    ``plx.sql_comms_open``: the same guarded views as the search); any other citation, or
    a host not serving the mail tables, through ``call_read`` (the host's own ``plx.read``
    for the session's reader: its gates decide). Unknown arguments fail closed.

    ``citations`` (several, ``MANY_MAX``): each is opened exactly as one ``citation`` is
    (``resolve`` turns a session ref into its handle; None: not shown this session, that
    item is not found), in a ``MANY_CHARS`` window, the results in the order sent under
    ``opened``; one item's refusal or error is that item's, never the others'. Past
    ``near`` words: a mail or
    Teams window starts just before the first of them its text holds (11-21: Ask listed
    35 of a supplier's mails and concluded without opening one; one call now reads the
    part of each that holds the date or amount asked about)."""
    if not isinstance(arguments, Mapping):
        return _error("invalid_input", "arguments must be an object")
    unknown = sorted(set(arguments) - set(_OPEN["input"]["properties"]))
    if unknown:
        return _error("invalid_input", "unknown arguments: " + ", ".join(unknown)[:200])
    near = None
    if "near" in arguments:
        near = _near_words(arguments["near"])
        if near is None:
            return _error("invalid_input", "near: the words to start each window at")
    if "citations" in arguments:
        many = arguments["citations"]
        if "citation" in arguments or "text_offset" in arguments:
            return _error("invalid_input", "send citation (one, text_offset to read on) or "
                                           "citations (several), not both")
        if not isinstance(many, list) or not many or not all(
                isinstance(c, str) and c.strip() for c in many) or len(set(many)) != len(many):
            return _error("invalid_input", "citations: different citations, at least one")
        out: list[dict[str, Any]] = []
        window = min(MANY_CHARS, max(MANY_MIN_WINDOW, MANY_TEXT // len(many)))
        used, rest = 0, []
        for at, asked in enumerate(many):
            # one response holds ``MANY_BYTES``: the citations that do not fit yet are not read
            # now, they come back whole in ``next_citations`` to send again (every citation is
            # read, a page of them per call; the first of a page always is)
            if out and used + int(window * 1.7) + 2000 > MANY_BYTES:
                rest = list(many[at:])
                break
            full = resolve(asked)
            if not isinstance(full, str):
                out.append({"citation": asked, "error": {
                    "code": "not_found", "message": "no result of this session showed it"}})
                continue
            got = _open_single(call_read, call_comms, full, None, near, window)
            # each says which it is: an error by the citation as sent, a result by its own
            # (else the handle opened)
            out.append({"citation": asked, **got} if "error" in got
                       else got if "citation" in got else {"citation": full, **got})
            used += _encoded(out[-1])
        result: dict[str, Any] = {"opened": out, "window_chars": window}
        if rest:
            result["next_citations"] = rest
            result["note"] = (f"{len(out)} of {len(many)} opened; the other {len(rest)} are in "
                              "next_citations: send them as citations to open them")
        return result
    citation = arguments.get("citation")
    if not isinstance(citation, str) or not citation.strip():
        return _error("invalid_input", "send citation: a plx.search hit's citation")
    offset = arguments.get("text_offset")
    if offset is not None:
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            return _error("invalid_input", "text_offset must be a whole number >= 0")
    full = resolve(citation)
    if not isinstance(full, str):
        return {"error": {"code": "not_found", "message": (
            "no plx.search hit or plx.sql row of this session showed that ref: "
            "send the ref or citation a result showed")}}
    return _open_single(call_read, call_comms, full, offset, near, OPEN_MAX_CHARS)


def _encoded(value: Any) -> int:
    """Bytes ``value`` takes in the host's response: its JSON text, sent as a JSON string."""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    return len(json.dumps(text, ensure_ascii=False).encode("utf-8"))


def _open_single(call_read: Callable[[dict[str, Any]], Any],
                 call_comms: Callable[[dict[str, Any]], Any] | None, citation: str,
                 offset: int | None, near: list[str] | None, most: int) -> dict[str, Any]:
    """One item's open (``_opened_one``) with the host's ``coverage`` line (plan A1a): the
    item's whole text length and the characters shown, ``{"chars": total, "shown":
    [start, end]}``, taken from the result's own window fields (a mail's ``text_offset`` /
    ``text_chars`` / ``next_offset``, a read's ``text_window``). A result with no text
    window (a record, an error) gets none: nothing is said that the result does not hold."""
    got = _opened_one(call_read, call_comms, citation, offset, near, most)
    if not isinstance(got, dict) or "error" in got or "coverage" in got:
        return got
    covered = open_coverage(got)
    return {**got, "coverage": covered} if covered else got


def open_coverage(got: Mapping[str, Any]) -> dict[str, Any] | None:
    """``{"chars": total, "shown": [start, end]}`` of one opened text, or None."""
    def whole(v: Any) -> bool:
        return isinstance(v, int) and not isinstance(v, bool) and v >= 0
    window = got.get("text_window")
    if isinstance(window, Mapping) and whole(window.get("total_chars")) \
            and whole(window.get("offset")):
        total, start = window["total_chars"], window["offset"]
        end = window.get("next_offset")
        return {"chars": total, "shown": [start, end if whole(end) else total]}
    if whole(got.get("text_chars")) and whole(got.get("text_offset")):
        total, start, end = got["text_chars"], got["text_offset"], got.get("next_offset")
        return {"chars": total, "shown": [start, end if whole(end) else total]}
    return None


def _normalize_meeting_citation(citation: str) -> str:
    """Normalize a meeting handle or JSON-keyed ``CalendarEvent:meetings.calendar_events:{...}``
    object_id (including double-prefixed ported-context forms) into a URL-encoded
    ``calendar-event://`` handle (with or without ``@version``).
    Never bypasses ACLs: the normalized handle still goes strictly through the reader's door."""
    if not isinstance(citation, str):
        return citation
    raw = citation.strip().strip("`\"'()")
    while raw.startswith("CalendarEvent: CalendarEvent:"):
        raw = raw[len("CalendarEvent: "):].strip()
    if raw.startswith("calendar-event://"):
        rest = raw[len("calendar-event://"):]
        mbx, sep, tail = rest.partition("/")
        if not sep or not mbx or not tail:
            return citation.strip()
        ev_id, at_sep, ver = tail.partition("@")
        if not ev_id:
            return citation.strip()
        encoded = quote(unquote(ev_id), safe="")
        return f"calendar-event://{mbx}/{encoded}{at_sep}{ver}"
    if raw.startswith("CalendarEvent:"):
        brace = raw.find("{")
        end_brace = raw.rfind("}")
        if brace != -1 and end_brace > brace:
            raw_key = raw[brace:end_brace + 1].strip()
            try:
                parsed = json.loads(raw_key)
            except ValueError:
                try:
                    parsed = json.loads(raw_key.replace('\\"', '"'))
                except ValueError:
                    return citation.strip()
            if isinstance(parsed, Mapping):
                mbx = parsed.get("mailbox")
                ev_id = parsed.get("id")
                if (
                    isinstance(mbx, str)
                    and mbx.strip()
                    and isinstance(ev_id, str)
                    and ev_id.strip()
                ):
                    return (
                        f"calendar-event://{mbx.strip()}/"
                        f"{quote(unquote(ev_id.strip()), safe='')}"
                    )
    return citation.strip()


_SHEET_HEADING = re.compile(r"^\[Sheet:\s*([^\]]+?)\]\s*$", re.MULTILINE)
_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".tif", ".tiff", ".bmp")
_MAX_INDEXED_SHEETS = 40


def _sheets_from_text(text: str, base_offset: int = 0) -> list[dict[str, Any]]:
    """Extract ``[Sheet: <name>]`` headings with their character offsets."""
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for match in _SHEET_HEADING.finditer(text):
        name = match.group(1).strip()
        pos = base_offset + match.start()
        if not name or (name, pos) in seen:
            continue
        seen.add((name, pos))
        out.append({"name": name, "offset": pos})
        if len(out) >= _MAX_INDEXED_SHEETS:
            break
    return out


def _is_document_citation(citation: str) -> bool:
    return isinstance(citation, str) and (
        citation.startswith("sharepoint://")
        or (citation.startswith("graph-mail://") and "#attachment=" in citation)
    )


def _looks_like_image(got: Mapping[str, Any]) -> bool:
    """True when an opened file/attachment carries raster image metadata."""
    candidates: list[str] = []
    for key in ("name", "title", "content_type", "mime_type", "extension"):
        val = got.get(key)
        if isinstance(val, str) and val.strip():
            candidates.append(val.strip().lower())
    fields = got.get("fields")
    if isinstance(fields, Mapping):
        for key in ("name", "file_name", "content_type", "mime_type", "extension"):
            val = fields.get(key)
            if isinstance(val, str) and val.strip():
                candidates.append(val.strip().lower())
            elif isinstance(val, Mapping) and isinstance(val.get("untrusted_text"), str):
                candidates.append(val["untrusted_text"].strip().lower())
    for item in candidates:
        if item.startswith("image/") or item.endswith(_IMAGE_EXTS) or f".{item}" in _IMAGE_EXTS:
            return True
    return False


def _near_offset_via_read(
    call_read: Callable[[dict[str, Any]], Any],
    citation: str,
    near: list[str],
) -> int | None:
    """Resolve ``near`` words inside a SharePoint file or mail attachment via ``plx.read``
    ``find`` (same reader gate) instead of silently ignoring ``near``."""
    queries = [" ".join(near)]
    if len(near) > 1:
        longest = max(near, key=len)
        if longest and longest not in queries:
            queries.append(longest)
    for phrase in queries:
        try:
            found = call_read({"citation": citation, "find": phrase})
        except Exception:  # noqa: BLE001 - best-effort jump; fall back to offset 0
            return None
        if not isinstance(found, Mapping) or "error" in found:
            continue
        matches = found.get("matches")
        hits = matches.get("hits") if isinstance(matches, Mapping) else None
        if isinstance(hits, list) and hits:
            first = hits[0]
            if isinstance(first, Mapping) and isinstance(first.get("offset"), int) \
                    and not isinstance(first.get("offset"), bool):
                return max(0, first["offset"] - 200)
    return None


def _sheet_index_via_read(
    call_read: Callable[[dict[str, Any]], Any],
    citation: str,
    got: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Build a workbook ``sheets`` index (name + character offset) across all tabs,
    even tabs beyond the 20k-char ``plx.open`` window."""
    content = got.get("content")
    text = content.get("untrusted_text") if isinstance(content, Mapping) else None
    if not isinstance(text, str) or "[Sheet:" not in text:
        return []
    window = got.get("text_window")
    base_offset = window.get("offset", 0) if isinstance(window, Mapping) and isinstance(window.get("offset"), int) else 0
    if _content_cut(got):
        try:
            found = call_read({"citation": citation, "find": "[Sheet:"})
        except Exception:  # noqa: BLE001
            found = None
        matches = found.get("matches") if isinstance(found, Mapping) and "error" not in found else None
        hits = matches.get("hits") if isinstance(matches, Mapping) else None
        if isinstance(hits, list) and hits:
            sheets: list[dict[str, Any]] = []
            seen: set[tuple[str, int]] = set()
            for hit in hits:
                if not isinstance(hit, Mapping):
                    continue
                snippet = hit.get("text")
                raw = snippet.get("untrusted_text") if isinstance(snippet, Mapping) else None
                off = hit.get("offset")
                if not isinstance(raw, str) or not isinstance(off, int):
                    continue
                m = _SHEET_HEADING.search(raw)
                if not m:
                    continue
                name = m.group(1).strip()
                pos = off + m.start()
                if name and (name, pos) not in seen:
                    seen.add((name, pos))
                    sheets.append({"name": name, "offset": pos})
                    if len(sheets) >= _MAX_INDEXED_SHEETS:
                        break
            if sheets:
                return sheets
    inline = _sheets_from_text(text, base_offset=base_offset)
    return inline if (_content_cut(got) or len(inline) >= 2) else []


def _enrich_opened(
    call_read: Callable[[dict[str, Any]], Any],
    citation: str,
    got: dict[str, Any],
) -> dict[str, Any]:
    """Attach workbook sheet TOC and ``plx.read_document`` / OCR guidance when applicable."""
    if not isinstance(got, dict) or "error" in got:
        return got
    sheets = _sheet_index_via_read(call_read, citation, got)
    if sheets and "sheets" not in got:
        got = {**got, "sheets": sheets}
    if _is_document_citation(citation):
        content = got.get("content")
        body = content.get("untrusted_text") if isinstance(content, Mapping) else ""
        if not isinstance(body, str):
            body = ""
        if not body.strip() and _looks_like_image(got):
            got = {
                **got,
                "image_ocr_hint": (
                    "Captured image has no stored search text. Call plx.read_document "
                    "with this citation or ref to run on-demand local OCR on the original image."
                ),
            }
        elif (sheets or _content_cut(got)) and "read_document_hint" not in got:
            got = {
                **got,
                "read_document_hint": (
                    "Call plx.read_document with this citation or ref to list every sheet/page, "
                    "query or sum full tables (table: true), or search the full original file."
                ),
            }
    return got


def _opened_one(call_read: Callable[[dict[str, Any]], Any],
                 call_comms: Callable[[dict[str, Any]], Any] | None, citation: str,
                 offset: int | None, near: list[str] | None, most: int) -> dict[str, Any]:
    """One item's open (``open_one``), its gates whole."""
    # one plx.read holds at most CHECK_PAGE_CHARS (its contract's bound): a longer window
    # is read in pages once the whole text has passed the gates (``_widened``)
    normalized = _normalize_meeting_citation(citation)
    wanted: dict[str, Any] = {"citation": normalized, "max_chars": most}
    if offset is not None:
        wanted["text_offset"] = offset
    try:
        moment = read_ceiling.ceiling()
    except read_ceiling.CeilingInvalid as exc:
        return _error("not_ready", str(exc))
    got = call_comms({**wanted, **({"near": near} if near else {})}) \
        if call_comms is not None else None
    via_comms = isinstance(got, Mapping) and not got.get("not_comms") and (
        got.get("error") or {}).get("code") not in OPEN_FALLBACK
    read_citation = normalized
    near_found: bool | None = None
    if not via_comms:
        resolved_from_door = got.get("resolved_citation") if isinstance(got, Mapping) else None
        if isinstance(resolved_from_door, str) and resolved_from_door.startswith("calendar-event://"):
            read_citation = resolved_from_door
        read_wanted = {**wanted, "citation": read_citation, "max_chars": min(most, CHECK_PAGE_CHARS)}
        if near and offset is None:
            jumped = _near_offset_via_read(call_read, read_citation, near)
            near_found = jumped is not None
            if jumped is not None:
                read_wanted["text_offset"] = jumped
        got = call_read(read_wanted)
        if (
            read_citation != citation
            and (
                not isinstance(got, Mapping)
                or "error" in got
                or got.get("status") == "unresolvable"
            )
        ):
            fallback = call_read({**read_wanted, "citation": citation})
            if isinstance(fallback, Mapping) and "error" not in fallback and fallback.get("status") != "unresolvable":
                got = fallback
                read_citation = citation
        if moment is not None and isinstance(got, Mapping) and "error" not in got \
                and not _known_before(got, moment):
            # under a replay's ceiling the host's own read shows only what carries a
            # time before it (``read_ceiling``): no time, or a later one, is not found
            return _error("not_found", "nothing to open before the replayed moment")
    if not isinstance(got, Mapping):
        return _error("open_failed", "the read gave no result")
    if via_comms:
        # a mail or Teams row of the guarded views: a long mail's window (its ``text``
        # cut, ``next_offset``) is shown as is
        return dict(got)
    result = _widened(call_read, read_citation, dict(got), most) if (offset or near_found or _content_cut(got)) else dict(got)
    if near_found is not None and "error" not in result:
        result["near_found"] = near_found
    return _enrich_opened(call_read, read_citation, result)


def _widened(call_read: Callable[[dict[str, Any]], Any], citation: str,
             got: dict[str, Any], most: int) -> dict[str, Any]:
    """``got`` (one plx.read window of a text its gates passed whole) with the windows that
    follow it read on, up to ``most`` characters in all: one window as the model sees it,
    its ``text_window.next_offset`` where the text still goes on (a read that fails or
    shows no more ends it there, said as before)."""
    content, window = got.get("content"), got.get("text_window")
    if not (isinstance(content, Mapping) and isinstance(content.get("untrusted_text"), str)
            and isinstance(window, Mapping)):
        return got
    text, following = content["untrusted_text"], window.get("next_offset")
    while isinstance(following, int) and not isinstance(following, bool) \
            and len(text) < most:
        more = call_read({"citation": citation, "text_offset": following,
                          "max_chars": min(most - len(text), CHECK_PAGE_CHARS)})
        page = more.get("content") if isinstance(more, Mapping) else None
        if not (isinstance(page, Mapping) and isinstance(page.get("untrusted_text"), str)
                and page["untrusted_text"]) or "error" in more:
            break
        text += page["untrusted_text"]
        step = more.get("text_window") if isinstance(more.get("text_window"), Mapping) else {}
        following = step.get("next_offset")
    shown = {k: v for k, v in content.items() if k != "truncated"}
    shown["untrusted_text"] = text
    if isinstance(following, int) and not isinstance(following, bool):
        shown["truncated"] = True
    edge = {k: v for k, v in window.items() if k not in ("next_offset", "sha256")}
    if isinstance(following, int) and not isinstance(following, bool):
        edge["next_offset"] = following
    return {**got, "content": shown, "text_window": edge}


def _content_cut(got: Mapping[str, Any]) -> bool:
    """Whether ``got``'s text goes on past the window shown."""
    window = got.get("text_window")
    following = window.get("next_offset") if isinstance(window, Mapping) else None
    content = got.get("content")
    return (isinstance(following, int) and not isinstance(following, bool)) or (
        isinstance(content, Mapping) and bool(content.get("truncated")))


_OPEN_TRIM_CAPS = (4000, 2500, 1500, 1000, 600, 300, 150)
_SINGLE_OPEN_TRIM_CAPS = (12000, 6000, 3000, 1500, 600, 200, 0)
_OPEN_TEXT_KEYS = ("text", "body", "content")
_OPEN_FIELD_TEXT_KEYS = ("text", "body", "content", "body_text", "body_preview")


def _trim_text_value(val: Any, keep: int) -> tuple[Any, bool]:
    """Trim a raw string or ``{"untrusted_text": ...}`` envelope to ``keep`` chars."""
    if isinstance(val, str) and len(val) > keep:
        return val[:keep], True
    if isinstance(val, Mapping) and isinstance(val.get("untrusted_text"), str) \
            and len(val["untrusted_text"]) > keep:
        out = dict(val)
        out["untrusted_text"] = val["untrusted_text"][:keep]
        out["truncated"] = True
        return out, True
    return val, False


def _trim_open_item(item: Any, keep: int) -> tuple[Any, bool]:
    """Trim body/text fields of one ``plx.open`` item to ``keep`` chars while preserving
    metadata/headers/dates/citation and keeping ``coverage``/``fields_served``/``text_window``
    consistent with the trimmed prefix."""
    if not isinstance(item, Mapping):
        return item, False
    out = dict(item)
    changed = False

    for key in _OPEN_TEXT_KEYS:
        if key not in out:
            continue
        trimmed, did = _trim_text_value(out[key], keep)
        if not did:
            continue
        out[key] = trimmed
        changed = True
        if key == "text":
            start = out.get("text_offset")
            start_i = start if isinstance(start, int) and not isinstance(start, bool) else 0
            total = out.get("text_chars")
            total_i = total if isinstance(total, int) and not isinstance(total, bool) else None
            out["next_offset"] = start_i + keep
            if total_i is not None:
                out["coverage"] = {"chars": total_i, "shown": [start_i, min(total_i, start_i + keep)]}
            elif isinstance(out.get("coverage"), Mapping):
                cov = dict(out["coverage"])
                cov_total = cov.get("chars")
                if isinstance(cov_total, int) and not isinstance(cov_total, bool):
                    cov["shown"] = [start_i, min(cov_total, start_i + keep)]
                    out["coverage"] = cov
            if isinstance(out.get("fields_served"), list):
                kept_fs = []
                for entry in out["fields_served"]:
                    if not isinstance(entry, Mapping):
                        continue
                    at = entry.get("at")
                    ch = entry.get("chars")
                    if not (isinstance(at, int) and not isinstance(at, bool)
                            and isinstance(ch, int) and not isinstance(ch, bool)):
                        continue
                    if at >= keep:
                        continue
                    new_ch = min(ch, keep - at)
                    if new_ch > 0:
                        kept_fs.append({**entry, "chars": new_ch})
                out["fields_served"] = kept_fs
        elif key == "content" and isinstance(out.get("text_window"), Mapping):
            win = dict(out["text_window"])
            off = win.get("offset")
            off_i = off if isinstance(off, int) and not isinstance(off, bool) else 0
            win["chars"] = keep
            win["next_offset"] = off_i + keep
            win.pop("sha256", None)
            out["text_window"] = win
            total = win.get("total_chars")
            if isinstance(total, int) and not isinstance(total, bool):
                out["coverage"] = {"chars": total, "shown": [off_i, min(total, off_i + keep)]}

    fields = out.get("fields")
    if isinstance(fields, Mapping):
        new_fields = dict(fields)
        f_changed = False
        for key in _OPEN_FIELD_TEXT_KEYS:
            if key in new_fields:
                trimmed, did = _trim_text_value(new_fields[key], keep)
                if did:
                    new_fields[key] = trimmed
                    f_changed = True
        if f_changed:
            out["fields"] = new_fields
            changed = True

    if changed:
        out["trimmed"] = True
    return out, changed


def _shrink_item_metadata(item: Any, cap: int) -> Any:
    """Last-resort metadata string trim (never alters ``citation``, ``ref``, or ``error``)."""
    if not isinstance(item, Mapping):
        return item
    out: dict[str, Any] = {}
    for k, v in item.items():
        if k in ("citation", "ref", "error"):
            out[k] = v
        elif isinstance(v, str) and len(v) > cap:
            out[k] = v[:cap]
        elif isinstance(v, Mapping):
            out[k] = _shrink_item_metadata(v, cap)
        elif isinstance(v, list):
            # Last-resort metadata trim on an explicitly trimmed=True response (the note states it).
            out[k] = [_shrink_item_metadata(x, cap) if isinstance(x, Mapping)
                      else (x[:cap] if isinstance(x, str) and len(x) > cap else x)
                      for x in v[:20]]  # guard-ok: last-resort trim on trimmed=True payload with explicit note
        else:
            out[k] = v
    return out


def _item_citation(item: Any) -> str:
    if isinstance(item, Mapping):
        for key in ("citation", "ref"):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def fit_open_result(
    out: Mapping[str, Any],
    fits: Callable[[Mapping[str, Any]], bool],
) -> dict[str, Any] | None:
    """Post-firewall size-trimming safety net for ``plx.open`` (batch and single).

    Never lets an oversized ``plx.open`` response fail the whole call with
    ``result_too_large``:
    1. For batch ``opened`` lists, progressively trims per-item ``text``/``body``/``content``
       (keeping metadata, headers, dates, and the first N chars of every item intact).
    2. If metadata across all items still exceeds the ceiling, returns the maximal fitting
       prefix of ``opened`` plus ``omitted_citations`` (also prepended to ``next_citations``)
       with ``trimmed: True`` and a clear ``note``.
    3. For single-item ``plx.open``, progressively trims ``text``/``body``/``content``.
    """
    if fits(out):
        return dict(out)

    opened = out.get("opened")
    if isinstance(opened, list) and opened:
        existing_next = [c for c in (out.get("next_citations") or ()) if isinstance(c, str) and c]
        orig_win = out.get("window_chars")

        def _batch_cand(items: list[Any], omitted_items: list[Any], keep: int | None) -> dict[str, Any]:
            cand = dict(out)
            cand["opened"] = items
            cand["trimmed"] = True
            if keep is not None and isinstance(orig_win, int):
                cand["window_chars"] = min(orig_win, keep)
            omitted = [c for c in (_item_citation(it) for it in omitted_items) if c]
            if omitted:
                cand["omitted_citations"] = omitted
                merged_next = list(dict.fromkeys([*omitted, *existing_next]))
                cand["next_citations"] = merged_next
                cand["note"] = (
                    f"Trimmed to fit response size ceiling: {len(items)} of {len(opened)} "
                    f"items returned; re-open the remaining {len(omitted)} citation(s) from "
                    "omitted_citations / next_citations."
                )
            else:
                cand["note"] = (
                    f"Per-item text trimmed to <= {keep} chars to fit response size ceiling; "
                    "call plx.open(citation=..., text_offset=...) to read further into any item."
                )
            return cand

        # Phase 1: keep all items, progressively trim per-item text/body/content.
        for cap in _OPEN_TRIM_CAPS:
            trimmed_items = [_trim_open_item(it, cap)[0] for it in opened]
            cand = _batch_cand(trimmed_items, [], cap)
            if fits(cand):
                return cand

        # Phase 2: maximal fitting prefix of opened items + omitted_citations.
        for cap in (None, 1500, 600, 200, 0):
            prepared = opened if cap is None else [_trim_open_item(it, cap)[0] for it in opened]
            lo, hi, best_k = 1, len(prepared) - 1, 0
            while lo <= hi:
                mid = (lo + hi) // 2
                cand = _batch_cand(prepared[:mid], opened[mid:], cap)
                if fits(cand):
                    best_k = mid
                    lo = mid + 1
                else:
                    hi = mid - 1
            if best_k > 0:
                return _batch_cand(prepared[:best_k], opened[best_k:], cap)

        # Phase 3: single item with oversized metadata — shrink metadata strings so it fits.
        for meta_cap in (200, 80, 20):
            one = _shrink_item_metadata(_trim_open_item(opened[0], 0)[0], meta_cap)
            cand = _batch_cand([one], opened[1:], 0)
            if fits(cand):
                return cand
        return None

    # Single-item plx.open trimming
    for cap in _SINGLE_OPEN_TRIM_CAPS:
        trimmed, did = _trim_open_item(out, cap)
        if not did and cap > 0:
            continue
        cand = dict(trimmed)
        cand["trimmed"] = True
        cand["note"] = (
            f"Text trimmed to <= {cap} chars to fit response size ceiling; "
            "call plx.open(citation=..., text_offset=...) to read further."
        )
        if fits(cand):
            return cand
    return None


__all__ = ["OPEN_NAME", "OPEN_TOOL", "open_one", "fit_open_result", "TOOL", "TOOL_NAME", "TOOL_NAMES", "arguments_for_documents", "compact", "run"]
