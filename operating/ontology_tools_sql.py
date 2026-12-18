"""``plx.sql``: one read-only SQL ``SELECT`` per call over the reader-scoped business views
(``<biz schema>_sql.<view>``, ``operating.pg.sql_views``), every row of its result kept (``operating.result_rows``: in
memory up to ``HELD_ROWS``, past that on disk) and shown a page at a time, so an agent can look at the data, refine and check its own totals the way
an analyst at a SQL prompt does. ``{"describe": true}`` lists the views and their columns in
plain words; ``{"describe": "<view>"}`` adds a few rows and the commonest values of its text
columns, read as the reader.

Permissions are decided inside Postgres, never by this module: the statement runs in a
READ ONLY transaction as the NOLOGIN role ``plx_sql_reader`` (``SET LOCAL ROLE``), which may
read only the guarded views (DOOR v2, ``operating.pg.door``, the canonical classes
contract): each view keeps a row only when the reader holds its access class (every
audience key and marking set the row was read from; a row read from a document: none of
its own or read records is one the reader may not open) and no text of it names Freightcom
(the owner's no-AI rule); a cell whose marking or ``needs`` the reader lacks reads NULL, is
named in the row's ``withheld`` and counted (the answer is partial). The reader's scope
(``door.reader_scope``: its held classes as ranges, hidden handles and per-column
allow-lists, once per grant and door stamp) is decided in the call's own REPEATABLE READ
transaction (the door's stamp and the people exclusion read as its first statement) and set
as transaction-local settings with the role in one statement; a schema without the door, or
whose door is behind the people exclusion, is refused (``not_ready``); a refusal that only
lasts while a writer swaps or re-decides the tables (``Busy``) is asked again inside the
call until it ends (a psql session would wait on the lock); after the read the
tool checks the role and every setting are still its own and refuses the result otherwise.

The text is checked before it is sent (fail closed): one statement starting SELECT or WITH;
no ``;`` (one trailing is dropped), comment, dollar or escape string, parameter, or
statement keyword (DDL, DML, COPY, SET, transaction control, locking ``FOR UPDATE``);
no ``pg_*`` or ``information_schema`` name and no schema but the views'; every function
called is one of ``FUNCTIONS`` (plain SQL arithmetic, text, date, aggregate, window and
full-text functions: no ``set_config``, ``current_setting``, ``query_to_xml``, ``dblink``,
file or large-object function). No statement is refused or cut for its size or speed
(owner 12-08): a plan costlier than ``MAX_COST`` only waits for one of the box's few slots
for such reads (Postgres protection, never a refusal); the one ceiling is
``operating.runaway`` (a runaway statement); every row is kept and one answer shows a page
of ``MAX_BYTES`` (the rest is read with ``page``, or queried further with ``over``).

The answer names each row ``sql://<result id>#row=<n>`` and the result ``sql://<result
id>``: the query, the reader and the views it read are kept (``RESULTS``) so the answer
gate can bind a stated figure to the cell that holds it."""
from __future__ import annotations

import concurrent.futures as cf
import contextvars
import datetime as dt
import hashlib
import json
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import AbstractSet, Any, Mapping, Optional, Sequence

from operating.ontology_tools_identity import ToolError
from operating import read_ceiling
from operating.taint import LINEAGE_KEY
from operating.pg import read_lineage
from operating import result_profile
from operating.ontology_tools_sql_rows import (  # noqa: F401  (re-exported)
    MAX_BYTES, SHOWN_ROWS, CELL_PAGE, cell_text, _piece, RESULTS_KEPT, RESULTS_BYTES, CELL_PATTERN,
    _CODE, _cell, _Results, RESULTS, _actor_key, _shown, _narrowed, _profiled, fit_sql_rows)
from operating.pg import business_views as bv
from operating import ontology_tools_sql_served as sql_served
from operating.ontology_tools_sql_served import bulk_email_handles as _bulk_email_handles  # noqa: F401,E501
from operating.pg.comms_identity import COPIES, copies_rel
from operating.pg import rls
from operating.pg import row_reads
from operating.pg import sql_views
from operating.pg import raw_sources
from operating import ontology_tools_sql_narrow as narrowing
from operating.ontology_tools_sql_check import (  # noqa: F401  (re-exported)
    FUNCTIONS, STATEMENT_WORDS, SYNTAX, _LOCKING, _WORD, _bad, _column_list,
    _tokens, check, qualified_schemas)
from operating import ontology_tools_sql_limits as sql_limits
from operating import runaway
from operating.runaway import RUNAWAY_MS
from operating.ontology_tools_sql_limits import (  # noqa: F401  (re-exported)
    ATTACH_WAIT_FULL_SECONDS, ATTACH_WAIT_FEW_SECONDS, ATTACH_FIRST_MS, ATTACH_PAGE_SECONDS,
    WIDEN_MS, SP_NAMES_MS, MEANING_WAIT_SECONDS, MEANING_WAIT_FLOOR, LEG_RESERVE_SECONDS,
    ANY_WORD_RESERVE_SECONDS, COUNT_RESERVE_SECONDS, RECORDS_MS, RECORDS_SUBLEG_MS, COUNT_SECONDS, SP_TEXT_MAX_MS,
    SP_ANY_TEXT_MAX_MS, SP_MIN_MS, SP_ANY_FILES, SQL_READ_TIMEOUT_ENV,
    SQL_READ_TIMEOUT_MS_DEFAULT, COMMS_MAIL_TIMEOUT_MS_DEFAULT, COMMS_SOURCE_TIMEOUT_MS_DEFAULT,
    _parse_timeout_ms, _sql_read_timeout_ms, _comms_pg_timeout_ms, _leg_wait, _step_ms,
    _limit_records, _limit)

_LOG = logging.getLogger("operating.ontology_tools_sql")
TOOL_NAME = "plx.sql"
# The Ask's own calls (owner 12-10: Ask reads the systems' own rows, never
# a cleaned layer): set by the MCP server for the Ask agent's calls, its workspace's included
# (``mcp_server_calls._call``). Under it a statement the model wrote reads the source systems'
# copies (``raw_sources``: portal, filemaker, sage), the mail, Teams, meeting, file, SharePoint
# list and Mission Control captures and the record links (the map), never a cleaned business
# view or the records layer; describe lists those only. Pages, Insights and Genie read as before.
SOURCES_ONLY: "contextvars.ContextVar[bool]" = contextvars.ContextVar("plx_sql_sources_only",
                                                                    default=False)
# the captures and the map a model statement may still name bare under ``SOURCES_ONLY``:
# each system's capture as rows (mail, Teams, meetings, files, SharePoint lists, Mission
# Control), never a view that joins, renames or reads meaning into the records; and the
# company picture (owner Option C 12-17: the Ask reads it as ordinary guarded views, listed by
# the generated catalogue only; ``operating.pg.picture_views``)
CAPTURE_VIEWS = frozenset({"emails", "email_copies", "attachments", "teams_messages",
                           "teams_message_files", "meetings", "meeting_copies",
                           "meeting_transcripts", "mail_coverage", "sharepoint_files",
                           "sharepoint_list_items", "mission_control_items", "record_links",
                           "other_record_links"}) \
    | frozenset({"picture_claims", "picture_topics", "picture_links"})
NOT_OFFERED = ("{names}: not offered to the Ask: the cleaned business views and the records "
               "layer are one reading of the systems; read the systems' own rows "
               "(portal.*, filemaker.*, sage.*: {{\"describe\": \"sage\"}} lists a system)")
# the raw sources catalog, re-read at most this often (a sync adds or changes relations)
RAW_CATALOG_SECONDS = 60.0
_RAW_CATALOG: list[Any] = [None, 0.0]
_RAW_CATALOG_LOCK = threading.Lock()
TOOL_NAMES = (TOOL_NAME,)
# internal (never in the MCP catalog): plx.search / plx.open's mail and Teams path
COMMS_SEARCH = "plx.sql_comms_search"
COMMS_OPEN = "plx.sql_comms_open"
RECORDS_SEARCH = "plx.sql_records_search"   # plx.search's records leg (ontology_tools_search)
from operating.result_rows import HELD_ROWS, DiskRefused, RowStore  # noqa: E402  (every row is kept: no cap)
# the rows' text, measured as plx.sql writes it: the result as the client shows it stays
# within ``mcp_server_evidence.CLIENT_SHOWN_CHARS`` with its columns and notes; the
# rows past it are cut (``truncated``) and read with another statement (OFFSET, narrower)
# a comms search whose every-word match finds fewer rows than this (and than its limit)
# fills its page with rows holding some of the words and rows close in meaning
# (``_comms_widened``)
WIDEN_BELOW = 3

# Bulk and automated mail is never left out of a widened search (owner 12-08: 573,596 of
# 3,303,202 mails, supplier notices, carrier updates and system alerts among them, were
# dropped): each such row is kept and says it is bulk (the stored ``is_bulk`` fact,
# ``ontology_tools_sql_served.bulk_email_handles``), and the model decides.
BULK_MATCH = "bulk mail"


# any other first page with query words also shows up to this many rows close in meaning
# that the word match did not list ("mouth rinse": 30 label files hold both words, the
# "Oral Rinse" mail is close in meaning)
MEANING_EXTRA = 5
# a full reader's first page with query words also shows up to this many mails whose
# attachment's own text holds every word that the word match did not list
# (``_comms_attached``: "QuikPAK orders appearing" was only in a PDF's text)
ATTACH_EXTRA = 5
# the passes beside a word search (stems, attachments, meaning rows: ``_comms_search``); a
# meaning-rows pass holds its thread while its ranking runs, so 4 parallel searches' kept
# the others' stems waiting. Their statements still wait for plx.sql's pool (``pool.wait``)
_ATTACH_POOL = cf.ThreadPoolExecutor(max_workers=16, thread_name_prefix="plx-attach")
# (no count of the meaning ranking's objects is cut here: every object the ranking names
# is read and streamed by cursor; the ranking's own pool is ``plug.POOL_K``, said in the
# result)
# a plx.search hit list's most (its contract's maxItems)
HITS_MAX = 50
# Ask's reads have no time limit (no cut-offs): a statement,
# a search leg or a pass beside it runs to its end (statement_timeout 0). What stays is
# Postgres's own lock protection (``lock_ms``), the connection's own connect timeout, and
# the pool's queue for a free connection (a call waits its turn): none ends a read that is
# running. Where a heavy read runs (the standby, a Spark replica) is how the live app is
# protected, never a limit.
# A third waits for a slot (holding no connection), however long, and then runs
FULL_COSTLY_SLOTS = 6
FULL_COSTLY_LOCK = 0x706C7873
FULL_COSTLY_POLL_SECONDS = 0.5
MAX_COST = 5e7
SAMPLE_VALUES = 6
# a ``Busy`` refusal (a view swapped or re-created, the door re-decided after the people
# exclusion moved: Postgres's own lock protection, kept) is asked again every
# BUSY_POLL_SECONDS for up to this long in one call, as a psql session waits on a lock
BUSY_WAIT_SECONDS = 20.0
BUSY_POLL_SECONDS = 2.0
MEETINGS_COVERAGE_VIEWS = frozenset({"meetings", "meeting_copies", "meeting_transcripts"})
MEETINGS_COVERAGE_NOTE = (
    "meetings and meeting_transcripts cover captured calendars only (mail_coverage says "
    "whose calendar is captured) and recorded meetings only: absence of rows does not "
    "prove no meetings or promises occurred."
)
SHAREPOINT_SQL_GATED_NOTE = (
    "sharepoint_files is not directly queryable via plx.sql for non-full-access staff "
    "(per-file SharePoint permissions are checked only via plx.search / plx.open). "
    "Zero rows here does NOT mean the reader lacks SharePoint access or that no files "
    "exist — call plx.search(query=..., sources=['sharepoint']) instead."
)

_CONTRACT = json.loads((Path(__file__).with_name("ontology_tool_contracts.json"))
                       .read_text(encoding="utf-8"))["tools"][TOOL_NAME]
DESCRIPTION: str = _CONTRACT["description"]
INPUT_SCHEMA: dict[str, Any] = _CONTRACT["input"]
TOOL: dict[str, Any] = {"name": TOOL_NAME, "description": DESCRIPTION,
                        "inputSchema": INPUT_SCHEMA, "annotations": {"readOnlyHint": True}}

def _ceiling() -> "dt.datetime | None":
    """The replay's read ceiling (``read_ceiling``); unreadable: every read refused."""
    try:
        return read_ceiling.ceiling()
    except read_ceiling.CeilingInvalid as exc:
        raise ToolError("not_ready", str(exc)) from None


class Busy(ToolError):
    """``not_ready`` that ends by itself within seconds (the tables are being swapped or
    their door re-decided): ``SqlTool._scoped`` asks again before answering it."""

    def __init__(self, message: str) -> None:
        super().__init__("not_ready", message, "the tables were being swapped; send the "
                         "query again once, then answer from what you have")


# plx.sql's own connections, one per call running at once (``POOL_SIZE`` per database):
# the session's parallel calls never share one, and a call stopped at its time limit
# holds only its own until the statement timeout ends it (on the host's shared
# connection the next statement failed "another command is already in progress").
# Configurable via PLX_SQL_POOL_SIZE (default 12, clamped to [4, 32]; standby PG
# max_connections=200) so parallel search/attachment/meaning legs never starve.
def _parse_pool_size(raw: Any, default: int = 12) -> int:
    try:
        val = int(raw) if raw not in (None, "") else default
    except (TypeError, ValueError):
        val = default
    return max(4, min(32, val))


POOL_SIZE = _parse_pool_size(os.environ.get("PLX_SQL_POOL_SIZE"))
_POOLS: dict[str, Any] = {}
_POOLS_LOCK = threading.Lock()


def _pool(dsn: str) -> Any:
    from operating.pg.pool import Pool

    def configure(pg: Any) -> None:
        pg.autocommit = True

    with _POOLS_LOCK:
        pool = _POOLS.get(dsn)
        if pool is None:
            pool = _POOLS[dsn] = Pool(dsn, max_size=POOL_SIZE, timeout=None,
                                      configure=configure, connect_timeout=5,
                                      statement_timeout_ms=0)
        return pool


_ROUTE = threading.local()   # how this thread's last pooled read was routed (``_lent``)


def last_route() -> tuple[str, str | None]:
    """("standby" | "primary", why the primary) of this thread's last read of the Ask's pool."""
    return getattr(_ROUTE, "last", ("primary", None))


class _lent:
    """A connection of plx.sql's own pool for one call: the standby's when it answers as a
    replica (``standby_route``: heavy reads are protected by where they run, never by a
    limit), else the primary's (the store's DSN), with why. A call waits for a free
    connection however long it takes. A store with no DSN: its own connection, held under its
    lock for the call."""

    def __init__(self, conn: Any) -> None:
        self.conn, self._cm = conn, None

    def __enter__(self) -> Any:
        dsn = getattr(self.conn, "dsn", None)
        if isinstance(dsn, str) and dsn:
            from operating import standby_route
            target, why = standby_route.route(dsn)
            if why is None:
                try:
                    self._cm = _pool(target).connection()
                    got = self._cm.__enter__()
                    _ROUTE.last = ("standby", None)
                    runaway.read_on("standby")
                    _ROUTE.lag = standby_route.lag_of(target)
                    return got
                except Exception as exc:  # noqa: BLE001 - the primary reads, and says so
                    self._cm = None
                    standby_route.failed(target, type(exc).__name__)
                    why = f"the standby could not be reached ({type(exc).__name__})"
            _ROUTE.last, _ROUTE.lag = ("primary", why), None
            runaway.read_on("primary", why)
            self._cm = _pool(dsn).connection()
            return self._cm.__enter__()
        _ROUTE.last = ("primary", "no database address for this store")
        runaway.read_on("primary", _ROUTE.last[1])
        self.conn._lock.acquire()
        return self.conn._pg

    def __exit__(self, *exc: Any) -> Any:
        if self._cm is not None:
            return self._cm.__exit__(*exc)
        self.conn._lock.release()
        return None


def psycopg_errors() -> type:
    import psycopg
    return psycopg.Error


def data_as_of(pg: Any) -> dict[str, Any]:
    """Where the read this connection just made came from and as of when: a standby's
    replay time (the newest primary commit it holds), the primary's now, and when the
    standby was meant but not used, why. Read on the connection that read (never another)."""
    from_, why = last_route()
    recovering, replayed, now = pg.execute(
        "SELECT pg_is_in_recovery(), pg_last_xact_replay_timestamp(), now()").fetchone()
    at = replayed if recovering and replayed is not None else now
    out: dict[str, Any] = {"read_from": "standby" if recovering else "primary",
                           "as_of": at.isoformat(timespec="seconds")}
    lag = getattr(_ROUTE, "lag", None) if recovering else None
    if lag:   # how far behind the primary the standby was at its last probe (``standby_route``)
        out["standby_lag_seconds"] = lag.get("seconds")
    if not recovering and why:
        out["note"] = f"read on the primary: {why}"
    return out


def _source_times(pg: Any, allowed: Mapping[str, str]) -> list[dict[str, Any]]:
    """Capture and sync stamps of the named, readable copies in this read's snapshot.

    The permission catalog can be cached for a minute. Read only the authorized
    identifiers again under scoped_read's lineage role, after the role check.
    The store's private identifiers never go in the result.
    """
    if not allowed or _ceiling() is not None:
        return []
    rows = pg.execute(
        f"SELECT relation, pg_schema, pg_name, source_refreshed_at, synced_at "
        f"FROM {raw_sources.STORE}.relations WHERE relation = ANY(%s) "
        "ORDER BY pg_schema, pg_name", (list(allowed),))
    return [{"relation": allowed[key], "captured_at": captured,
             "copied_at": copied.isoformat() if copied is not None else None}
            for key, schema, name, captured, copied in rows
            if allowed.get(key) == f"{schema}.{name}"]


OVER_TABLE = "result"


def over_statement(result: Any, sql: Any, actor: Any) -> str:
    """``{"sql": ..., "over": "sql://<id>"}``: the model's statement over an earlier result
    of this reader's, as the table ``result``: that result's statement (as the model wrote
    it) becomes the CTE ``result`` in front of the new one, so the whole goes through the
    same check, door and grants as any statement (nothing is read outside them, money
    stays exact) and is read again now. A result of another reader, one this host no longer
    holds, or one no single statement made (a chain or card) is refused, said."""
    rid = str(result or "").split("//", 1)[-1]
    kept = RESULTS.get(rid)
    if kept is None or kept.get("actor") != _actor_key(actor):
        raise ToolError("not_found", f"{result} is not held here", "run its statement again")
    base = kept.get("said")
    if not isinstance(base, str) or not base.strip():
        raise ToolError("invalid_request", f"{result} was not made by one statement",
                        "query the records with a statement of your own")
    if not isinstance(sql, str) or not sql.strip():
        raise ToolError("invalid_sql", "sql is one SELECT statement as text")
    return over_text(base, sql)


def over_text(base: str, sql: str) -> str:
    """``sql`` over the result ``base`` made: ``base`` as the CTE ``result`` in front of it
    (``over_statement``; a tile's statements read again, ``operator_api.tile_refresh``)."""
    base = base.strip().rstrip(";").rstrip()
    text = sql.strip()
    head = re.match(r"(?is)^with\s+(recursive\s+)?", text)
    cte = f"{OVER_TABLE} AS (\n{base}\n)"
    if head is None:
        return f"WITH {cte}\n{text}"
    return f"WITH {head.group(1) or ''}{cte},\n{text[head.end():]}"


def cut_short(seconds: float = 0.0) -> ToolError:
    """What a statement stopped by its ceiling says (owner 12-08: said plainly, never
    "nothing found"): on the live primary, that the standby was not available, so the read
    ran on the live database, where a statement is held to ``runaway.PRIMARY_SECONDS`` to
    protect it; on the standby, the safety ceiling."""
    primary, why = runaway.on_primary()
    if primary:
        return ToolError(
            "query_timeout",
            "this read was cut short: the standby copy was not available"
            + (f" ({why})" if why else "") + ", so it ran on the live database, where one "
            f"statement may run {int(runaway.PRIMARY_SECONDS // 60)} minutes to protect it; "
            "the rows it would have read are not in this answer",
            "say so in the answer; it can be read in full once the standby is back")
    label = (f"{seconds / 60:.0f} minutes" if seconds >= 60 else f"{seconds:.0f} s") \
        if seconds else f"{int(runaway.RUNAWAY_SECONDS // 60)} minutes"
    return ToolError("query_timeout", f"this read was stopped at the safety ceiling ({label}): "
                     "the rows it would have read are not in this answer",
                     "say so in the answer")


class Reach:
    """What the model's statements may qualify a name with beside the guarded schema."""

    def __init__(self, schemas: Sequence[str] = ()) -> None:
        self.schemas = tuple(str(x).lower() for x in schemas)


REACH_HOOK = "model_reach"


def reach() -> Reach:
    """``Sql_views.model_reach()`` may return ``{"schemas": [...]}``,
    further schemas a statement may qualify a name with. Not defined: the guarded schema
    only (where 0118 already serves every record, link and catalog relation). This is only
    the statement check's list: Postgres's grants on the reader role decide every read, so a
    schema named here that the role holds no grant on is still refused by Postgres."""
    hook = getattr(sql_views, REACH_HOOK, None)
    if hook is None:
        return Reach()
    return Reach((hook() or {}).get("schemas") or ())


class SqlTool:
    def __init__(self, base: Any, raw_state_dir: Any = None,
                 raw_state_dirs: Sequence[str] = ()) -> None:
        self.base = base
        # the state the source systems' copies are marked under (``raw_sources``): the case
        # runtime's, as plx.source reads it (``register``)
        self.raw_state_dir = raw_state_dir
        self.raw_state_dirs = tuple(raw_state_dirs)
        self._schemas: frozenset[str] | None = None
        self._served_all = False   # every comms identity view served (``_as_served``)

    def call(self, name: str, arguments: Mapping[str, Any], actor: Any) -> dict[str, Any]:
        if name != TOOL_NAME:
            return {"error": {"code": "unknown_tool", "message": f"{name} is not plx.sql"}}
        try:
            return self._call(dict(arguments or {}), actor)
        except raw_sources.SyncError as exc:
            return {"error": {"code": "not_ready", "message": str(exc)[:600]}}
        except ToolError as exc:
            error = {"code": exc.code, "message": exc.message[:600]}
            if exc.hint:
                error["hint"] = exc.hint[:600]
            if exc.gap is not None:
                # nothing covers what was asked: said, and kept on the gap list (the read is
                # answered, never refused for it)
                from operating import gap_list
                error["gap"] = gap_list.said(*exc.gap, gap_list.record(*exc.gap))
            said = getattr(exc, "read_lineage", None)
            return {"error": error, **({LINEAGE_KEY: said} if said else {})}

    def _call(self, args: dict[str, Any], actor: Any, internal: bool = False) -> dict[str, Any]:
        """One call; ``internal``: a statement this module made itself (``names``), never
        one the model wrote (``SOURCES_ONLY`` does not narrow it)."""
        unknown = sorted(set(args) - set(INPUT_SCHEMA["properties"]))
        if "names" in args:
            if len(args) != 1:
                raise ToolError("invalid_request", "names goes alone: {\"names\": \"<words>\"}")
            # what a name names (``name_finder``): one statement over the reader's own views,
            # run as any other (same door, result id, profile and scope line)
            from operating import name_finder
            from operating.call_phases import phase
            try:
                # each kind's matches found in its own table first (``_store_handles``),
                # then read through the door among them: the same rows without a scan of
                # every row behind the door (12-02: 17-18 s, 0.2 s by the tables)
                name_finder.words(args["names"])   # refused before anything is read
                conn = self._reader(actor)[0]

                def _run_names(entities: Sequence[tuple]) -> dict[str, Any]:
                    among: Optional[dict[str, list[str]]] = {}
                    with phase("names.candidates"):
                        dedup_views = getattr(name_finder, "DEDUP_VIEWS", frozenset())
                        for entity in entities:
                            if entity[1] in dedup_views:
                                continue
                            got = self._store_handles(conn, name_finder.candidates_sql(
                                args["names"], entity[1], bv.SCHEMA, entities=entities), {})
                            if got is None:
                                among = None
                                break
                            among[entity[1]] = got
                    return self._call(
                        {"sql": name_finder.statement(args["names"], entities=entities, among=among)},
                        actor, internal=True,
                    )

                optional_views = getattr(name_finder, "OPTIONAL_VIEWS", frozenset())
                try:
                    served_now = served_views(tuple(e[1] for e in name_finder.ENTITIES))
                except Exception:  # noqa: BLE001 - fall back cleanly to retry loop
                    served_now = None

                def _filter_optional(entities: Sequence[tuple]) -> tuple[tuple, ...]:
                    if served_now is None or not optional_views:
                        return tuple(entities)
                    return tuple(
                        e for e in entities
                        if e[1] not in optional_views or e[1] in served_now
                    )

                entities_used = _filter_optional(name_finder.ENTITIES)
                for _ in range(3):
                    try:
                        found = _run_names(entities_used)
                        break
                    except Exception as exc:
                        msg = f"{exc} {getattr(exc, 'message', '')}"
                        missing_opt = [v for v in optional_views if v in msg]
                        if missing_opt and any(e[1] in missing_opt for e in entities_used):
                            entities_used = tuple(
                                e for e in entities_used if e[1] not in missing_opt
                            )
                            continue
                        if _is_missing_portal_po_error(exc) and any(
                            "portal_po_number" in e[2] for e in entities_used
                        ):
                            entities_used = tuple(
                                (k, v, tuple(c for c in labels if c != "portal_po_number"), st, bl, ac)
                                if v == "purchase_orders" else (k, v, labels, st, bl, ac)
                                for k, v, labels, st, bl, ac in entities_used
                            )
                            continue
                        raise
            except name_finder.NamesInputError as exc:
                raise ToolError("invalid_request", str(exc)) from None
            if "scope" in found:   # one statement per kind joined: the generic line would read as one filter
                found["scope"] = name_finder.scope(args["names"], found.get("scope"), entities=entities_used)
            # Also surface matching SharePoint lists (100% ACL-filtered through the reader's
            # own guarded `records` view) so SharePoint trackers/logs/schedules are first-class
            # discoverable by keyword alongside customers, suppliers, products, and orders.
            sp_lists = self._sharepoint_lists_for_actor(
                actor, query_words=name_finder.words(args["names"]), limit=20)
            if sp_lists:
                found["sharepoint_lists"] = sp_lists
                found = _fit_sharepoint_lists(found)
            return found
        modes = [k for k in ("sql", "describe", "page", "chain", "record") if k in args]
        chained = [k for k in ("hops", "party", "type") if k in args]
        if unknown or len(modes) != 1 \
                or ("over" in args and modes != ["sql"]) \
                or ("about" in args and (modes != ["sql"] or not isinstance(args["about"], str)
                                         or not args["about"].strip())) \
                or (chained and modes not in (["chain"], ["record"])) \
                or ("hops" in args and modes != ["chain"]) \
                or (("offset" in args or "column" in args or "from" in args)
                    and modes != ["page"]) or ("from" in args and "column" not in args):
            raise ToolError("invalid_request", "send {\"sql\": \"SELECT ...\"} (with "
                            "\"over\": \"sql://<result>\" to query an earlier result as the "
                            "table result, and \"about\": \"<how it gets its figures, in plain "
                            "words>\"), "
                            "{\"describe\": true | \"<view>\"}, {\"names\": \"<words>\"} "
                            "or {\"page\": \"sql://<result>\", \"offset\": N} "
                            "(with \"column\": C, \"from\": K for the rest of one long cell) or "
                            "{\"chain\": \"<record handle or number>\", \"hops\": N} or "
                            "{\"record\": \"<record handle or number>\"} (hops, party and "
                            "type go with chain only; offset with page only)")
        if "page" in args:
            return self._page(str(args["page"]), args.get("offset", 0), actor,
                              args.get("column"), args.get("from", 0))
        if "record" in args:
            if _ceiling() is not None:
                raise ToolError("not_ready", "a record's card is not read as of a past moment: "
                                "read it with a statement")
            from operating import ontology_tools_card
            conn, scope = self._reader(actor)
            return ontology_tools_card.card(self, conn, scope, actor, args)
        if "chain" in args:
            if _ceiling() is not None:
                raise ToolError("not_ready", "a chain is not read as of a past moment: "
                                "read the links with a statement")
            from operating import ontology_tools_chain
            conn, scope = self._reader(actor)
            return ontology_tools_chain.walk(self, conn, scope, actor, args)
        if "describe" in args:
            if _ceiling() is not None:
                return self._described_only(args["describe"])
            return self._describe(args["describe"], actor)
        conn, scope = self._reader(actor)
        said = args["sql"] if "over" not in args else over_statement(args["over"], args["sql"],
                                                                     actor)
        if SOURCES_ONLY.get() and not internal:
            self._offered(said)
        # the main read states its lineage (``read_lineage``); an over read, or one this
        # module made (``names``), does not yet: it taints as before
        measured = not internal and "over" not in args
        main: dict[str, bool] = {"began": False}
        held = _MAIN_READ.set(main if measured else None)
        try:
            out = self._query(conn, scope, self._statement(conn, said, wide=self._owner(actor)),
                              actor, said=said, lineage=measured)
        except ToolError as exc:
            if measured and not main["began"]:
                # refused before the statement read a row: its message is the statement's
                # and the host's own words (``call`` adds it to the error result)
                exc.read_lineage = dict(read_lineage.NOTHING_READ)
            raise
        finally:
            _MAIN_READ.reset(held)
        if "over" in args:
            # ``statement``: the whole statement read (the earlier one as the CTE ``result``),
            # so the answer keeps a statement that reads alone: its source opens and a kept
            # turn is re-checked with it (12-09: the follow-up kept only "... FROM result",
            # which no reader can read again, and every such turn was withheld on reopen)
            out["over"] = {"result": args["over"], "read_again": True, "statement": said,
                           "note": "`result` is that earlier statement, read again now"}
        return out

    def _statement(self, conn: Any, sql: Any, wide: bool = False) -> str:
        """``sql`` as it will run: checked (fail closed) and, under a replay's ceiling,
        bounded to that moment; the one gate of every statement this tool reads. ``wide``:
        THE owner's statement, which may also name every business schema
        (``sql_views.FULL_SCHEMAS``, read as ``FULL_ROLE``: ``_read``); any other reader
        naming one is told why it is not theirs."""
        moment = _ceiling()
        guarded = sql_views.guarded_schema()
        try:
            sql = check(sql, schemas=self._schema_names(conn),
                        allowed_schema="" if moment is not None else (
                            guarded, *reach().schemas, *raw_sources.VIEW_SCHEMAS,
                            *(sql_views.FULL_SCHEMAS if wide else ())))
        except ToolError as exc:
            named = qualified_schemas(sql, sql_views.FULL_SCHEMAS) \
                if exc.code == "invalid_sql" and not wide and isinstance(sql, str) else ()
            if not named:
                raise
            # the check refused a business schema: said why it is not this reader's
            raise _bad(f"{', '.join(sorted(named))}: the business schemas themselves are "
                       "read by the owner only (they hold the partners' items, which the "
                       "people rule keeps the owner's); this reader's door reads every "
                       "record and link it may read through records, record_links and the "
                       "views", "read records / record_links or a view by its bare name"
                       ) from None
        if moment is not None and narrowing.calls_mentions(sql):
            # the whole-text match reads today's text: never inside an answer as of then
            raise ToolError("not_ready", "mentions is not read as of a past moment",
                            "filter on the view's own columns")
        return self._as_served(conn, sql, moment, guarded)

    @staticmethod
    def _offered(sql: Any) -> None:
        """Under ``SOURCES_ONLY``: refuse a statement naming a cleaned business view or the
        records layer (bare or in the guarded schema), said with where the rows are."""
        known = set(bv.VIEWS) | set(GENERIC) | set(COMMS_DERIVED) | set(_SNAPSHOT_VIEWS) \
            | set(sql_views.RAW)
        named = [v for v in _referenced_views(sql, known) if v not in CAPTURE_VIEWS] \
            if isinstance(sql, str) else []
        if named:
            raise ToolError("not_offered", NOT_OFFERED.format(names=", ".join(named)),
                            "plx.sql {\"describe\": true} lists what is offered")

    def _raw_catalog(self, conn: Any, fresh: bool = False) -> dict[str, dict[str, Any]]:
        """The source systems' copies (``raw_sources.catalog``), kept for
        ``RAW_CATALOG_SECONDS``; read as the store's own role (no reader holds the catalog).
        Unreadable: ``raw_sources.SyncError`` (said as not_ready, never an empty catalog)."""
        now = time.monotonic()
        with _RAW_CATALOG_LOCK:
            if not fresh and _RAW_CATALOG[0] is not None \
                    and now - _RAW_CATALOG[1] < RAW_CATALOG_SECONDS:
                return _RAW_CATALOG[0]
        with _lent(conn) as pg:
            try:
                got = raw_sources.catalog(pg)
            finally:
                if not pg.closed and pg.info.transaction_status != 0:
                    pg.rollback()
        with _RAW_CATALOG_LOCK:
            _RAW_CATALOG[:] = [got, now]
        return got

    def _raw_door(self, actor: Any, catalog: Mapping[str, Mapping[str, Any]]) -> Any:
        """``actor``'s door over the source systems' rows: ``source_rows.door_for`` (the one
        definition plx.source reads by), the Portal family decided over the copies' relations.
        The people rule is the views' own (``raw_sources.view_ddl``), so the door here only
        decides relations and markings."""
        from operating import source_rows
        from operating.ontology_tools_sql_rows import _actor_key
        policy = getattr(self.base, "policy", None)
        if policy is None:
            raise ToolError("not_ready", "this host holds no read policy for the source systems")
        # decided once per catalog read and reader (a chain reads several source tables per
        # walk; deciding the door walks every relation, ~3.5 ms each time): the entry holds
        # the catalog and policy themselves, so a new catalog (``RAW_CATALOG_SECONDS``) or a
        # new policy decides again
        cache = self.__dict__.setdefault("_raw_doors", {})
        key = _actor_key(actor)
        got = cache.get(key)
        if got is not None and got[0] is catalog and got[1] is policy:
            return got[2]
        door = source_rows.door_for(policy, actor, self.raw_state_dir or "",
                                    self.raw_state_dirs, excluded=lambda: frozenset(),
                                    relations=[e["relation"] for e in catalog.values()])
        cache[key] = (catalog, policy, door)
        return door

    def _raw_settings(self, conn: Any, sql: str, actor: Any
                      ) -> tuple[dict[str, str], dict[str, list[str]], dict[str, str]]:
        """The reader settings, columns withheld on some rows, and permitted
        source identifiers mapped to their SQL names. A relation this reader may
        not read is refused by name, with why (never an empty result)."""
        catalog = self._raw_catalog(conn)
        unknown: list[str] = []
        named = raw_sources.named(sql, catalog, unknown)
        if unknown:
            # a copy made since the catalog was read would read no row without its setting:
            # read the catalog again rather than answer from a stale one
            catalog = self._raw_catalog(conn, fresh=True)
            named = raw_sources.named(sql, catalog)
        if not named:
            return {}, {}, {}
        wanted = {n: catalog[n] for n in named}
        door = self._raw_door(actor, catalog)
        settings, refused = raw_sources.reader_settings(door, wanted, self.raw_state_dirs)
        if refused:
            raise ToolError("not_readable", "; ".join(f"{n}: {why}" for n, why in
                                                       sorted(refused.items())),
                            "read the systems' other relations, or say what is not readable")
        masked = {} if (door.owner or door.full) else {
            n: list(e["masked"]) for n, e in wanted.items() if e["masked"]}
        return settings, masked, {e["relation"]: n for n, e in wanted.items()}

    def _as_served(self, conn: Any, sql: str, moment: Any, guarded: str) -> str:
        """``ontology_tools_sql_served.as_served`` (the schema's comms layout; a ceiling)."""
        return sql_served.as_served(self, conn, sql, moment, guarded, _lent)

    def _page(self, result: str, offset: Any, actor: Any, column: Any = None,
              start: Any = 0) -> dict[str, Any]:
        """``{"page": "sql://<id>", "offset": n}``: the held rows of an earlier result of
        this reader's from row ``n`` (the same cites, the same profile). A result this host
        no longer holds (or another reader's) is refused: run the query again."""
        rid = result.split("//", 1)[-1]
        kept = RESULTS.get(rid)
        if kept is None or kept.get("actor") != _actor_key(actor):
            raise ToolError("not_found", f"{result} is not held here (results are kept for "
                            f"the last {RESULTS_KEPT} reads of this session)",
                            "run the query again")
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise ToolError("invalid_request", "offset is a row number (0 or more)")
        rows = kept["rows"]
        if offset >= len(rows):
            raise ToolError("invalid_request", f"{result} holds rows 0 to {len(rows) - 1}")
        if column is not None:
            return self._cell_page(result, kept, offset, column, start)
        shown, _cut, cut_cells = _shown(result, kept["columns"], rows, offset,
                                        kept.get("profile"))
        profile = {**kept.get("profile", {}), "shown": len(shown)}
        nxt = offset + len(shown)
        if nxt < len(rows):
            profile["page"] = (f"rows {nxt} to {len(rows) - 1} are held: read them with "
                               f'{{"page": "{result}", "offset": {nxt}}}')
        scope_head = kept.get("scope_head")
        scope_text = (f"{scope_head}; {len(shown)} of {len(rows)} rows shown"
                      + (f" (from row {offset})" if offset else "")) if scope_head else \
            result_profile.scope_line(kept.get("sql") or "", kept.get("views") or [],
                                      profile, len(shown))
        is_truncated = nxt < len(rows) or not kept.get("complete", True)
        total_rows = (
            profile.get("rows")
            if not kept.get("complete", True) and profile.get("rows") is not None
            else len(rows)
        )
        out: dict[str, Any] = {"result": result,
                               "scope": scope_text,
                               **({"continue": {"shown": len(shown), "from": offset,
                                                "rows_found": len(rows),
                                                "next": {"page": result, "offset": nxt}}}
                                  if nxt < len(rows) else {}),
                               "columns": kept["columns"], "rows": shown,
                               "row_count": len(shown), "profile": profile,
                               "truncated": is_truncated,
                               **({"partial": True, "withheld": kept["withheld"]}
                                  if kept.get("withheld") else {}),
                               **({"total_rows": total_rows, "shown_rows": len(shown)}
                                  if is_truncated else {}),
                               "views": kept.get("views", []),
                               # a page holds rows of the read it pages: its lineage
                               **({LINEAGE_KEY: kept[LINEAGE_KEY]} if LINEAGE_KEY in kept
                                  else {})}
        if cut_cells:
            out["cells_cut"] = cut_cells
        fitted = fit_sql_rows(out, _fits_response)
        return fitted if fitted is not None else out

    def _cell_page(self, result: str, kept: Mapping[str, Any], row: int, column: Any,
                   start: Any) -> dict[str, Any]:
        """``{"page": id, "offset": row, "column": c, "from": k}``: ``CELL_PAGE`` characters of
        one held cell from character ``k`` (an array: its JSON text), so a long cell is read
        whole in pieces; ``next`` is the character to continue from (null: the end)."""
        cols = kept["columns"]
        if isinstance(column, str) and column in cols:
            column = cols.index(column)
        if not isinstance(column, int) or isinstance(column, bool) or not 0 <= column < len(cols):
            raise ToolError("invalid_request", f"column is a column number 0 to {len(cols) - 1} "
                            f"or one of {cols}")
        if not isinstance(start, int) or isinstance(start, bool) or start < 0:
            raise ToolError("invalid_request", "from is a character number (0 or more)")
        value = kept["rows"][row][column]
        if value is None:
            return {"result": result, "cite": f"{result}#row={row}", "column": cols[column],
                    "cell": None, "chars": 0, "from": 0, "next": None,
                    **({"partial": True, "withheld": kept["withheld"]}
                       if kept.get("withheld") else {}),
                    **({LINEAGE_KEY: kept[LINEAGE_KEY]} if LINEAGE_KEY in kept else {})}
        text = cell_text(value)
        if start > len(text):
            raise ToolError("invalid_request", f"the cell holds {len(text)} characters")
        env, _ = _piece(text, start)
        end = start + len(env["untrusted_text"])
        return {"result": result, "cite": f"{result}#row={row}", "column": cols[column],
                "cell": env, "chars": len(text), "from": start,
                "next": end if end < len(text) else None,
                **({LINEAGE_KEY: kept[LINEAGE_KEY]} if LINEAGE_KEY in kept else {})}

    # ------------------------------------------------------------------ reader

    def _reader(self, actor: Any) -> tuple[Any, Any]:
        """(the store's connection, the reader's scope now: ``base._scope``, the grant its
        door is decided from in each call's own transaction, ``reader_grant``)."""
        conn = getattr(getattr(self.base, "store", None), "conn", None)
        if conn is None or not getattr(conn, "postgres", False):
            raise ToolError("not_served", "plx.sql reads the Postgres store only",
                            "use plx.search")
        return conn, self.base._scope(actor, self.base.clock())

    def _comms_reader(self, actor: Any) -> tuple[Any, dict[str, str]]:
        """``comms_search`` / ``comms_open``: the communications views' settings only. Their
        rule reads no door class (``business_comms.view_ddl``) and the settings are decided
        from the reader's scope on every call (never cached), so no door stamp binds them;
        an unset setting still shows nothing."""
        conn, scope = self._reader(actor)
        return conn, self._comms_settings(scope, actor)

    def _comms_settings(self, scope: Any, actor: Any) -> dict[str, str]:
        """The communications views' reader settings (``business_comms.view_ddl``): only
        for a statement naming one of them (``_query``), the comms search and open; never
        for one over the business tables (the reader's whole grant as JSON, megabytes for
        staff, was sent with every call and read back by its check)."""
        from operating.search import document_marks
        from operating.pg import business_comms as bc
        docs = {k: list(json.loads(v)) for k, v in document_marks.params(scope.held).items()
                if k in ("dm_ids", "dm_own")}
        settings = {   # the keys of ``COMMS_SETTINGS``
            "plx.reader_audience": json.dumps(sorted(scope.audience_keys)),
            "plx.reader_marks": json.dumps(sorted(scope.marking_sets)),
            # the reader's own withheld documents; PLX's own sales documents (``dm_own``, 38,478
            # ids, 10.4 MB a statement) only until every comms view reads them from their table
            # (``business_comms.own_issued_in_views``: before the views are installed the
            # setting is all they read)
            "plx.reader_hidden": json.dumps(sorted(
                set(docs.get("dm_ids") or ())
                | (set() if bc.own_issued_in_views() else set(docs.get("dm_own") or ())))),
            # the people exclusion list this process holds (its one-way tag), for the
            # communications views; '' when it cannot be decided (they then show nothing)
            "plx.reader_people": _people_tag(),
            # the Teams chats the reader may read and from which message creation on
            "plx.reader_teams": json.dumps(_teams_windows(self.base, actor)),
            # the transcript item rule: full reader or own identities (participants)
            "plx.reader_self": json.dumps(_transcript_reader(self.base, actor))}
        return settings

    def _schema_names(self, conn: Any) -> frozenset[str]:
        if self._schemas is None:
            with _lent(conn) as pg:
                rows = pg.execute("SELECT nspname FROM pg_namespace").fetchall()
            self._schemas = frozenset(r[0].lower() for r in rows) | {"pg_catalog", "public"}
        return self._schemas

    def _seconds(self, full: "bool | int" = False) -> float:
        """A statement's time limit in seconds: 0, none (``statement_timeout`` 0). ``full``
        is kept for the callers that still pass it; no read of the Ask is cut."""
        return 0.0

    def _scoped(self, conn: Any, door: "Door | None", work: Any, *, role: bool = True,
                extra: Mapping[str, str] | None = None, after: Any = None,
                full: "bool | int" = False, seconds: Optional[float] = None,
                raw: bool = False, wide: bool = False) -> Any:
        """``scoped_read`` on ONE connection of plx.sql's own pool for the whole call (the
        door decided, the query, its lineage). ``role`` False: this module's own fixed
        statements (``comms_search``), which read the text index beside the guarded views
        as the store's own role; the rows still come only through the guarded views and
        their settings. ``door`` None: no door (comms reads no door class:
        ``_comms_reader``)."""
        waited_until = time.monotonic() + BUSY_WAIT_SECONDS
        while True:
            limit_s = self._seconds(full) if seconds is None else float(seconds)
            try:
                with _lent(conn) as pg:
                    # on the live primary every statement is held to runaway.PRIMARY_SECONDS
                    if runaway.on_primary()[0]:
                        limit_s = runaway.cap_ms(limit_s * 1000) / 1000
                    return scoped_read(pg, door, work, limit_s, as_role=role, extra=extra,
                                       after=after, raw=raw, wide=wide)
            except Busy:
                # a view swap or a door re-decide ends within seconds: ask again, as a lock
                # wait would
                if time.monotonic() + BUSY_POLL_SECONDS > waited_until:
                    raise
                time.sleep(BUSY_POLL_SECONDS)

    # ------------------------------------------------------------------ comms search

    def guarded(self, fn: Any, arguments: Any, actor: Any) -> dict[str, Any]:
        try:
            return fn(dict(arguments or {}), actor)
        except ToolError as exc:
            return {"error": {"code": exc.code, "message": exc.message[:600]}}

    # The AI's path (the internal plx.sql_comms_* tools, under the model) reads the guarded
    # views of ``<biz>_sql``: no Freightcom row (``ai_ok``). A person's own pages and search
    # read ``<biz>_person`` (``person_search`` / ``person_open``, never a registered tool):
    # the same permission rule without ``ai_ok``; the AI's role holds no grant on it.

    def comms_search(self, args: dict[str, Any], actor: Any) -> dict[str, Any]:
        """The AI's search: ``_comms_search`` over the guarded views."""
        return _live_snippets(self._comms_search(args, actor, sql_views.guarded_schema()),
                              args)

    def person_search(self, args: dict[str, Any], actor: Any) -> dict[str, Any]:
        """A person's own search (the app's pages, never the model): Freightcom mail and
        messages the reader may read are shown."""
        return _live_snippets(self._comms_search(args, actor, sql_views.person_schema()),
                              args)

    def comms_open(self, args: dict[str, Any], actor: Any) -> dict[str, Any]:
        """The AI's open: ``_comms_open`` over the guarded views."""
        return self._comms_open(args, actor, sql_views.guarded_schema())

    def person_open(self, args: dict[str, Any], actor: Any) -> dict[str, Any]:
        """A person's own open (never the model)."""
        return self._comms_open(args, actor, sql_views.person_schema())

    @staticmethod
    def _resolve_party(pg: Any, participant: str, biz: str) -> Any:
        """Resolve ``participant`` via ``comms_search.party`` and, when it identifies a
        customer or supplier record, expand its handle list to every sibling copy handle in
        ``party_handles`` so mail tagged to another ERP/Portal copy of the same party is
        never missed (e.g., ATLA02 vs V08880)."""
        from operating.pg import comms_search as cs
        who = cs.party(participant, pg, biz)
        if who.kind != "record" or not who.value:
            return who
        handles = set(who.value)
        for tbl in ("suppliers", "customers"):
            try:
                has_col = pg.execute(
                    "SELECT 1 FROM information_schema.columns "
                    "WHERE table_schema = %s AND table_name = %s AND column_name = 'party_handles'",
                    (biz, tbl),
                ).fetchone()
                if not has_col:
                    continue
                rows = pg.execute(
                    f"SELECT ph FROM {biz}.{tbl} t, LATERAL unnest(t.party_handles) AS ph "
                    "WHERE t.handle = ANY(%(hs)s::text[]) OR t.party_handles && %(hs)s::text[]",
                    {"hs": sorted(handles)},
                ).fetchall()
                handles.update(str(r[0]) for r in rows if r[0])
            except Exception:  # noqa: BLE001 - fallback cleanly to resolved base handle(s)
                continue
        return cs.Party("record", sorted(handles))

    @staticmethod
    def _participant_views(views: list[str], teams_members: bool) -> list[str]:
        """Only the views which search_sql and meaning_sql query for a participant."""
        supported = [v for v in views if v == "emails" or (v == "teams_messages" and teams_members)]
        if views and not supported:
            raise ToolError("invalid_input", "No selected source supports a participant search here.")
        return supported

    def _comms_search(self, args: dict[str, Any], actor: Any, guarded: str
                      ) -> dict[str, Any]:
        """One ranked top-k read of mail, Teams and SharePoint files the
        reader may read (``comms_search``): ``query`` words and/or ``participant``,
        ``since``/``until``, ``sources`` (graph_mail, teams, sharepoint), ``limit``,
        ``cursor``. One statement through the views of ``guarded``; None of it is read when
        they are not served (``not_served``). ``searched.sources`` names what was searched:
        files on a host with an item gate (``_files_searcher``; none: the caller searches them
        the old way), each file row then passed through that gate before it is
        returned (``business_comms.FILES``); a refused row is left out unannounced, as the
        old search leaves it out, and the next page starts after the last row read."""
        from operating.pg import business_comms as bc
        from operating.pg import comms_search as cs
        conn, settings = self._comms_reader(actor)
        biz = bv.SCHEMA
        limit = int(args.get("limit") or 20)
        try:
            words = cs.terms(args["query"]) if args.get("query") else []
            q = cs.tsquery(args["query"]) if words else None
            since = cs.instant(args.get("since"))
            moment = _ceiling()
            until = cs.instant(args.get("until") if moment is None else
                               read_ceiling.clamp_until(args.get("until"), moment), end=True)
            by_attachment = str(args.get("cursor") or "").startswith("a1:")
            by_meaning = str(args.get("cursor") or "").startswith("m1:")
            attach_at = cs.read_attach_cursor(args["cursor"]) if by_attachment else None
            meaning_at = cs.read_meaning_cursor(args["cursor"]) if by_meaning else None
            cur = (cs.read_cursor(args["cursor"]) if args.get("cursor")
                   and not by_attachment and not by_meaning else None)
        except cs.SearchInputError as exc:
            raise ToolError("invalid_input", str(exc)) from None
        wanted = set(args.get("sources") or [s for _, _, s in cs.VIEWS.values()])
        files = "sharepoint" in wanted and self._files_searcher()
        if meaning_at is not None:
            return self._meaning_page(conn, settings, guarded, actor, args, words, since,
                                      until, limit, meaning_at, wanted, files)
        if attach_at is not None:
            return self._attachment_page(conn, settings, guarded, actor, args, words, q, since,
                                         until, limit, attach_at, wanted)
        settings = {**settings, bc.FILES_SETTING: bc.FILES_SEARCH if files else ""}
        # room for the file rows the item gate may refuse, and the refused rows the
        # cursor skips (read again past its returned row, refused again)
        skip = cur[3] if cur else 0
        k = (2 * limit + 1 if files else limit + 1) + skip
        own = limit + 1 + skip   # mail and Teams rows: never refused (``search_sql``)
        # the parts of this search not read (source, part, timed out): each a gap of the
        # result (``_unread_gaps``), so "not read" is never "nothing found"
        unread: list[tuple[str, str, bool]] = []

        def search_rows(pg: Any, q: Any, cur: Any, *, header_only: bool = False) -> Any:
            # the catalog facts and the planner's estimates in few round trips (``served``,
            # ``reads_plan``: the same statements, sent together)
            served, side, tm = cs.served(pg, guarded, words=q is not None)
            views = [v for v in served if cs.VIEWS[v][2] in wanted
                     and (files or v not in cs.SEARCH_ONLY)]
            who = self._resolve_party(pg, args["participant"], biz) if args.get("participant") else None
            tm = "teams_messages" in views and tm
            if who is not None:
                views = self._participant_views(views, tm)
            direct, walk = cs.reads_plan(pg, q, views, side, biz=biz,
                                         whole=rls.dates_views(pg, biz),
                                         words_rows=rls.words_rows(pg, biz))
            params = {
                "q": q, "party": who.value if who else None, "since": since, "until": until,
                "c_at": cur[1] if cur else None, "c_h": cur[2] if cur else None,
                "k": k, "k_own": own, "walk": walk,
                **{n: v for one in side.values() for n, v in one.items()}}
            # Two-phase SharePoint optimization (Wave 30D): run fast GIN filename/path
            # Tier-1 pass (<20ms) FIRST before heavy 28M-chunk body FTS so document
            # filename/title queries never get killed by a slow Tier-0 body scan.
            # Door-v2, ai_ok, excluded-people, and item_gate predicates stay 100% identical.
            sp_two_phase = (
                views == ["sharepoint_files"] and q is not None and not header_only
                and (cur is None or cur[0] == 1)
            )
            if sp_two_phase:
                h_sql = cs.search_sql(views, guarded=guarded, biz=biz, query=True,
                                      party_kind=who.kind if who else None,
                                      since=since is not None, until=until is not None,
                                      cursor=cur is not None and cur[2] is not None,
                                      cursor_tier=cur[0] if cur and cur[0] is not None else 0,
                                      side=frozenset(side), direct=direct,
                                      floor_from=rls.dates_views(pg, biz),
                                      teams_members=tm, header_only=True,
                                      own_rows=cs.unit_views(pg, views, biz=biz))
                h_rows = pg.execute(h_sql, params).fetchall() if h_sql else []
                if len(h_rows) >= k:
                    return views, who, h_rows
                b_sql = cs.search_sql(views, guarded=guarded, biz=biz, query=True,
                                      party_kind=who.kind if who else None,
                                      since=since is not None, until=until is not None,
                                      cursor=False, cursor_tier=0,
                                      side=frozenset(side), direct=direct,
                                      floor_from=rls.dates_views(pg, biz),
                                      teams_members=tm, body_only=True,
                                      own_rows=cs.unit_views(pg, views, biz=biz))
                if not b_sql:
                    return views, who, h_rows
                b_rows: list[Any] = []
                outer_timeout_ms = _comms_pg_timeout_ms("graph_mail" in wanted)
                restore_sql = (
                    f"SET LOCAL statement_timeout = '{runaway.cap_ms(outer_timeout_ms)}ms'"
                    if outer_timeout_ms > 0
                    else "RESET statement_timeout"
                )
                try:
                    if hasattr(pg, "transaction"):
                        with pg.transaction():
                            _limit(pg, SP_TEXT_MAX_MS)
                            b_rows = pg.execute(b_sql, params).fetchall()
                    else:
                        _limit(pg, SP_TEXT_MAX_MS)
                        b_rows = pg.execute(b_sql, params).fetchall()
                except Exception as exc:  # noqa: BLE001 - keep fast filename hits on body timeout
                    timed_out = type(exc).__name__ == "QueryCanceled" or (
                        isinstance(exc, ToolError) and exc.code == "timeout")
                    if not timed_out and type(exc).__name__ != "OperationalError":
                        raise
                    b_rows = []
                    # the names' hits stand; the files' text was not read, and is said
                    unread.append(("sharepoint", "file text", timed_out))
                finally:
                    # Restore outer statement_timeout symmetrically on both Pass-2 success
                    # and savepoint rollback so subsequent reads in the transaction match.
                    pg.execute(restore_sql)
                seen_h = {r[1] for r in h_rows}
                merged = list(h_rows)
                for r in b_rows:
                    if r[1] not in seen_h:
                        seen_h.add(r[1])
                        merged.append(r)
                        if len(merged) >= k:
                            break
                return views, who, merged
            sql = cs.search_sql(views, guarded=guarded, biz=biz, query=q is not None,
                                party_kind=who.kind if who else None, since=since is not None,
                                until=until is not None,
                                cursor=cur is not None and cur[2] is not None,
                                cursor_tier=cur[0] if cur and cur[0] is not None else 0,
                                side=frozenset(side), direct=direct,
                                floor_from=rls.dates_views(pg, biz),
                                teams_members=tm, header_only=header_only,
                                own_rows=cs.unit_views(pg, views, biz=biz))
            if not sql:
                return views, who, []
            return views, who, pg.execute(sql, params).fetchall()

        read_at: dict[str, Any] = {}

        def work(pg: Any, *_: Any) -> Any:
            # Per-source PG statement timeout for comms search (``_comms_pg_timeout_ms``),
            # below the leg's own deadline (mail, or SharePoint/Teams-only)
            pg_timeout_ms = _comms_pg_timeout_ms("graph_mail" in wanted)
            if pg_timeout_ms > 0:
                pg.execute(f"SET LOCAL statement_timeout = '{runaway.cap_ms(pg_timeout_ms)}ms'")
            got = search_rows(pg, q, cur)
            # where this very read ran and as of when: asked on the same connection, in the
            # same snapshot and route as the rows (never by a statement of its own after)
            read_at["data_as_of"] = data_as_of(pg)
            return got
        # a first page's meaning ranking runs beside the word search (``_comms_widened``)
        ranking = (self._meaning_started(args["query"], actor, wanted)
                   if words and cur is None else None)
        # and, once that ranking is in, its rows read beside the word passes on their own
        # pooled connection (``_meaning_rows``): the widening only merges them (they ran
        # one after the other: words, stems, then the wait and its statement, 5-15 s a call
        # on 11-21). A participant's search binds the party first: read after, as before.
        meaning = (_ATTACH_POOL.submit(
            contextvars.copy_context().run, self._meaning_rows, conn, settings, guarded,
            actor, wanted, files, args["query"], since, until, ranking)
            if ranking is not None and not args.get("participant") else None)
        attach_depth: dict[str, Any] = {}
        # and a first page's attachment pass (``_comms_attached``): its own statements on
        # its own pooled connection with the same settings (strictly gated through
        # ``guarded.emails``, ``fd.markings = '[]'``, and ``attachment_blocked_sql`` so every
        # staff reader searches ONLY attachments of emails inside their own Door scope);
        # its rows are kept only after the word rows are known (none of theirs again)
        attaching = (_ATTACH_POOL.submit(
            contextvars.copy_context().run, self._comms_attached, conn, settings, guarded,
            actor, q, None, since, until, ATTACH_EXTRA,
            set(), limit + MEANING_EXTRA + 1, attach_depth)
            if words and cur is None and "graph_mail" in wanted and not args.get("participant")
            else None)
        from operating.call_phases import phase
        meaning_rest: dict[str, Any] = {}
        meaning_next = None   # the cursor of the rows close in meaning past this page's

        def stemmed(pg: Any, *_: Any) -> Any:
            # the rows holding every word by its stem ("renovating" for "Renovation"),
            # through the same views (``search_rows``); none when the stems are the words.
            # Launched lazily ONLY when comms.words returns < WIDEN_BELOW rows so >90% of
            # queries never burn a pooled connection or standby CPU on prefix-stem GIN scans.
            # No statement limit of its own: the search's outer deadline
            # bounds it. Files alone are searched by name and folder only.
            sp_only = wanted == {"sharepoint"}
            (stems,) = pg.execute("SELECT plainto_tsquery('english'::regconfig, %s)"
                                  "::text", (args["query"],)).fetchone()
            sq = cs.stem_tsquery(stems)
            return (None, None, []) if not sq or sq == q else search_rows(
                pg, sq, None, header_only=sp_only)
        try:
            with phase("comms.words"):
                views, who, rows = self._comms_scoped(conn, settings, work, actor)
        except cs.SearchInputError as exc:
            raise ToolError("invalid_input", str(exc)) from None
        if not views:
            raise ToolError("not_served", "mail and Teams are not served as tables here")
        rows, nxt = self._gated_files(rows, actor, limit, k, cur)
        more = nxt is not None
        documents = cs.hits(rows, words=words, party_=who)
        searched = cs.searched(views, args, words)
        searched["data_as_of"] = read_at["data_as_of"]   # the word pass's own read
        few = not more and len(rows) < min(limit, WIDEN_BELOW)
        if few and words and cur is None:
            # few rows hold every word as typed: run the stem pass lazily through the same
            # views and item gate (bounded so prefix-stem GIN scans never stall a search)
            try:
                with phase("comms.stems"):
                    _, _, srows = self._comms_scoped(conn, settings, stemmed, actor)
                srows, _ = self._gated_files(srows, actor, limit - len(rows), k, None)
            except cs.SearchInputError:
                srows = []   # no stem to search: nothing unread
            except ToolError as exc:
                srows = []
                unread += [(cs.VIEWS[v][2], "words by their stem", exc.code == "timeout")
                           for v in views]
            held = {r[1] for r in rows}
            srows = [r for r in srows if r[1] not in held][:limit - len(rows)]
            for hit in cs.hits(srows, words=words, party_=who):
                hit["match"] = "every word, by its stem"
                documents.append(hit)
            if srows:
                searched["widened"] = "fewer items held every word as typed: also items " \
                    "holding every word by its stem"
            rows = rows + srows
            few = len(rows) < min(limit, WIDEN_BELOW)
        # what the leg still reads after the widening: the count of a full page
        counted = more and cur is None and (bool(words) or who is not None)
        after_widening = COUNT_RESERVE_SECONDS if counted else 0.0
        room = max(0, min(max(limit - len(rows) if few else 0,
                              MEANING_EXTRA if ranking is not None else 0),
                          HITS_MAX - len(rows)))
        # a page with no room left (a full page of the most hits one result holds) still asks
        # the ranking: its rows then continue by their cursor, never dropped unsaid
        if words and cur is None and (room > 0 or ranking is not None):
            # few rows hold every word: the rows holding some of them; and, on any first
            # page, the rows close in meaning; all through the same views
            # (``_comms_widened``)
            with phase("comms.widened"):
                try:
                    extra, how = self._comms_widened(
                        conn, settings, guarded, actor, views, args["query"], words, who,
                        since, until, room, {r[1] for r in rows}, ranking, few, meaning,
                        rest=meaning_rest, unread=unread, after=after_widening)
                except ToolError as exc:
                    if exc.code != "timeout":
                        raise
                    # an optional widening past its time never takes the word hits with it
                    extra, how = [], None
                    unread += [(cs.VIEWS[v][2], "items holding some words or close in "
                                "meaning", True) for v in views]
            if "pos" in meaning_rest:
                # rows close in meaning past the ones shown: their own stream, by cursor
                meaning_next = cs.meaning_cursor(few, meaning_rest["pos"],
                                                 meaning_rest.get("words_only", False))
            documents += cs.hits(extra, words=words, party_=who)
            for hit, (held, near) in zip(documents[len(rows):], how or []):
                hit["match"] = held
                if near is not None:
                    # the meaning ranking's place: kept here only (``plx.search`` shows
                    # ``match``)
                    hit["meaning_rank"] = near
            if how:
                says = (f"fewer than {WIDEN_BELOW} items held every word: also items holding "
                        "some of the words or close in meaning, each with its match" if few else
                        f"also up to {MEANING_EXTRA} items close in meaning that the word "
                        "match did not list, each with its match")
                if few and list(views) == ["sharepoint_files"] and len(set(
                        w.casefold() for w in words)) > 1:
                    says += (f" (files holding some words: the newest {SP_ANY_FILES} holding "
                             "any of them, most words first)")
                if meaning_next:
                    says += "; the rest of those continue by the cursor in completeness.continue"
                if ranking is not None:
                    from operating.search import plug as _plug
                    says += (f" (the meaning ranking names its {_plug.POOL_K} to "
                             f"{_plug.SHARED_K} nearest objects across the sources searched: "
                             "those are all it holds)")
                searched["widened"] = "; ".join(filter(None, (searched.get("widened"), says)))
        # a participant's search: the pass needs the party ``search_rows`` resolved, so it
        # runs after the word search (as before the parallel pass), bound to that party
        attach_next = None   # the cursor of the attachment-only mail past this page's
        after = (attaching is None and who is not None and words and cur is None
                 and "graph_mail" in wanted)
        if (attaching is not None or after) and "emails" in views:
            if attaching is None:
                with phase("comms.attachments"):
                    attached = self._comms_attached(
                        conn, settings, guarded, actor, q, who, since, until, ATTACH_EXTRA,
                        set(), limit + MEANING_EXTRA + 1, attach_depth)
            else:
                try:
                    attach_timeout = min(
                        ATTACH_WAIT_FEW_SECONDS if few else ATTACH_WAIT_FULL_SECONDS,
                        _leg_wait(LEG_RESERVE_SECONDS + after_widening))
                    with phase("comms.attachments_wait"):
                        attached = attaching.result(timeout=attach_timeout)
                except Exception as exc:  # noqa: BLE001 - keep the word page
                    attaching.cancel()
                    attached = []
                    # A running worker still owns its depth dict. Discard its late writes.
                    attach_depth = {"unread": True, "timed_out": isinstance(exc, cf.TimeoutError)}
            seen = {h["citation"] for h in documents}
            fresh = [r for r in attached if r[1] not in seen]
            attached = fresh[:max(0, min(ATTACH_EXTRA, HITS_MAX - len(documents)))]
            # more follows what is shown (the pass held more, or this page had no room for
            # all it found): its own cursor continues after the last one shown
            # Only timeouts get a retry. An explicit attachment page fails closed if
            # it too cannot finish, so it never hands back the same starting cursor.
            if (attach_depth.get("timed_out") or (not attach_depth.get("unread")
                    and (attach_depth.get("more") or len(fresh) > len(attached)))):
                attach_next = cs.attach_cursor(attached[-1] if attached else None)
            documents.extend(cs.attachment_hits(attached, words=words, party_=who,
                                                depth=attach_depth))
            if attached:
                searched["widened"] = "; ".join(filter(None, (
                    searched.get("widened"), f"also the newest {len(attached)} emails where "
                    "every word matched indexed attachment text"
                    + ("; the rest of those mails continue by the cursor in "
                       "completeness.continue (sources graph_mail)" if attach_next else ""))))
        else:
            attach_depth = {}  # ignore a speculative pass outside the served views
        depth = cs.depth_said(args.get("query") if words else None, attach_depth,
                              later=cur is not None,
                              attachments="graph_mail" in wanted and "emails" in views,
                              more=more,
                              exact_complete=bool(not more and not attach_depth.get("unread")
                                                  and (attach_next or meaning_next)),
                              exact_returned=len(rows))
        if depth:
            searched["depth"] = depth
        out = {"documents": documents,
               "searched": searched, "gaps": [],
               "completeness": {"complete": not more, "truncated": more, "returned": len(rows),
                                "next_cursor": nxt if more and nxt else None}}
        if attach_next or meaning_next:
            # mail holding the words only in an attachment's text, and rows close in meaning,
            # past the ones shown: each its own stream, read on by its cursor (the word list's,
            # when it has one, continues the word matches)
            done = out["completeness"]
            done["continue"] = ([{"sources": list(searched.get("sources") or ()),
                                  "cursor": nxt}] if more and nxt else []) + (
                [{"sources": ["graph_mail"], "cursor": attach_next}] if attach_next else []) + (
                [{"sources": list(searched.get("sources") or ()), "cursor": meaning_next}]
                if meaning_next else [])
            done.update({"complete": False, "truncated": True,
                         "reason": "page_cap" if more else (
                             "attachments_continue" if attach_next else "meaning_continue")})
            done["next_cursor"] = done["next_cursor"] or attach_next or meaning_next
        if more:
            # a run of refused files longer than a cursor skips: stopped, said, no cursor
            out["completeness"]["reason"] = "page_cap" if nxt else "withheld_run"
            if counted and not attach_depth.get("unread"):
                # how many matched in all (A1a), when one statement can count them
                total = self._comms_count(conn, settings, guarded, actor, views, q, since,
                                          until, who=who)
                if total is not None:
                    out["completeness"]["total"] = total
        if attach_depth.get("unread"):
            late = attach_depth.get("timed_out")
            reason = "attachment_timeout" if late else "attachment_unread"
            out["gaps"].append({"state": "unknown", "reason": reason, "subject": "graph_mail",
                                "detail": "Attachment text search timed out." if late else
                                          "Attachment text search was incomplete."})
            done = out["completeness"]
            done["complete"] = False
            done.setdefault("reason", reason)
        return self._unread_gaps(out, unread)

    # what a search did not read, said as gaps (``ontology_tools_sql_limits``)
    OPTIONAL_PARTS = sql_limits.OPTIONAL_PARTS
    _unread_gaps = staticmethod(sql_limits.unread_gaps)
    _classify_subleg_error = staticmethod(sql_limits.classify_subleg_error)
    _apply_subleg_gaps = staticmethod(sql_limits.apply_subleg_gaps)

    def _attachment_page(self, conn: Any, settings: Any, guarded: str, actor: Any,
                         args: dict[str, Any], words: Sequence[str], q: Any, since: Any,
                         until: Any, limit: int, after: Any, wanted: set) -> dict[str, Any]:
        """A search continued by an ``a1:`` cursor (``comms_search.attach_cursor``): the next
        ``limit`` mails, older than the cursor's, whose attachment's text holds every query
        word and that no word page lists, with their own cursor while more follow. The
        stream the first page opened with its newest few (every one is reached); the
        reader, the dates and the party are the first page's, sent again."""
        from operating.pg import comms_search as cs
        if not (words and "graph_mail" in wanted):
            raise ToolError("invalid_input", "not a cursor of this search")
        who = None
        if args.get("participant"):
            def bind(pg: Any, *_: Any) -> Any:
                return self._resolve_party(pg, args["participant"], bv.SCHEMA)
            try:
                who = self._comms_scoped(conn, settings, bind, actor)
            except cs.SearchInputError as exc:
                raise ToolError("invalid_input", str(exc)) from None
        depth: dict[str, Any] = {}
        rows = self._comms_attached(conn, settings, guarded, actor, q, who, since, until,
                                    limit, set(), 0, depth, after=after)
        if depth.get("unread"):
            raise ToolError("not_ready", "attachments' text was not searched this time")
        documents = cs.attachment_hits(rows, words=words, party_=who, depth=depth)
        more = bool(depth.get("more")) and bool(rows)
        searched = cs.searched(["emails"], args, words)
        return {"documents": documents, "searched": searched, "gaps": [],
                "completeness": {"complete": not more, "truncated": more,
                                 "returned": len(rows),
                                 "next_cursor": cs.attach_cursor(rows[-1]) if more else None,
                                 **({"reason": "attachments_continue"} if more else {})}}

    def _meaning_page(self, conn: Any, settings: Any, guarded: str, actor: Any,
                      args: dict[str, Any], words: Sequence[str], since: Any, until: Any,
                      limit: int, after: tuple[bool, int], wanted: set,
                      files: bool) -> dict[str, Any]:
        """A search continued by an ``m1:`` cursor (``comms_search.meaning_cursor``): the next
        ``limit`` rows close in meaning that the first page did not show, in the ranking's
        own order, with their own cursor while more follow. The ranking is the first page's
        (same query, reader and sources), so a place in its order means the same row; the
        reader, the dates and the party are the first page's, sent again. A ranking that
        cannot be had now is an error (never an empty page that says the stream ended)."""
        from operating.pg import comms_search as cs
        few, pos, words_only = after
        if not words:
            raise ToolError("invalid_input", "not a cursor of this search")
        who = None
        if args.get("participant"):
            def bind(pg: Any, *_: Any) -> Any:
                return self._resolve_party(pg, args["participant"], bv.SCHEMA)
            try:
                who = self._comms_scoped(conn, settings, bind, actor)
            except cs.SearchInputError as exc:
                raise ToolError("invalid_input", str(exc)) from None
        # a stream of rows holding some of the words (``:w``, the first page had no ranking)
        # needs none; a stream by meaning needs the ranking again, said when it is not had
        ranking = None if words_only else self._meaning_started(args["query"], actor, wanted)
        if ranking is None and not words_only:
            raise ToolError("not_ready", "the meaning ranking is not available now")

        def views_of(pg: Any, *_: Any) -> list[str]:
            if who is None:
                served = cs.present(pg, guarded)
            else:
                served, _, tm = cs.served(pg, guarded, words=False)
            views = [v for v in served if cs.VIEWS[v][2] in wanted
                     and (files or v not in cs.SEARCH_ONLY)]
            return views if who is None else self._participant_views(views, tm)
        views = self._comms_scoped(conn, settings, views_of, actor)
        rest: dict[str, Any] = {}
        unread: list[tuple[str, str, bool]] = []
        extra, how = self._comms_widened(
            conn, settings, guarded, actor, views, args["query"], words, who, since, until,
            limit, set(), ranking, few, None, skip=pos, rest=rest, unread=unread)
        documents = cs.hits(extra, words=words, party_=who)
        for hit, (held, near) in zip(documents, how or []):
            hit["match"] = held
            if near is not None:
                hit["meaning_rank"] = near
        more = "pos" in rest
        out = {"documents": documents, "searched": cs.searched(views, args, words),
               "gaps": [],
               "completeness": {"complete": not more, "truncated": more,
                                "returned": len(documents),
                                "next_cursor": cs.meaning_cursor(
                                    few, rest["pos"], rest.get("words_only", False))
                                if more else None,
                                **({"reason": "meaning_continue"} if more else {})}}
        return self._unread_gaps(out, unread)

    def _attachments_blocked_by_marks(self, actor: Any, scope: Any = None) -> bool:
        """True when ``document_marks.params`` marks ``Attachment`` in ``dm_types``
        (e.g., search store unreadable so attachment markings cannot be decided: fail
        closed on every attachment search/resolution)."""
        from operating.search import document_marks
        try:
            if scope is None:
                scope_fn = getattr(self.base, "_scope", None)
                clock_fn = getattr(self.base, "clock", None)
                if not callable(scope_fn):
                    return True
                scope = scope_fn(actor, clock_fn() if callable(clock_fn) else None)
            dm = document_marks.params(getattr(scope, "held", ()) or ())
            dm_types = json.loads(dm.get("dm_types") or "[]")
            return "Attachment" in dm_types
        except Exception:  # noqa: BLE001 - undecidable document marks: fail closed
            return True

    def _comms_attached(self, conn: Any, settings: Any, guarded: str, actor: Any, q: str,
                        who: Any, since: Any, until: Any, room: int, seen: set,
                        spare: int = 0, depth: Optional[dict] = None,
                        after: Any = None) -> list[Any]:
        """Up to ``room`` rows of the reader's mail (``comms_search.attachment_sql``, the
        same guarded view as the word search) whose attachment's text holds every word of
        ``q``, newest first (older than ``after``, a (date, handle), when given): none in
        ``seen`` or that a word page lists (``listed_sql``), none whose attachment the
        reader is kept from (``attachment_blocked_sql``, ``guarded.attachments``, or
        ``document_marks`` ``dm_types`` fail-closed). ``depth["more"]`` is set when
        more such mail follows the rows returned (the caller hands out a cursor,
        ``comms_search.attach_cursor``). The read failing or late: none (the word search
        answers alone). ``depth`` (when given) is told how deep the pass looked
        (``comms_search.depth_said``)."""
        from operating.call_phases import phase
        from operating.pg import comms_search as cs
        depth = {} if depth is None else depth
        if room <= 0:
            return []
        if self._attachments_blocked_by_marks(actor):
            depth["unread"] = True
            return []

        def work(pg: Any) -> list[Any]:
            # Bound optional first-page attachment lookup (explicit a1: pagination keeps
            # its full budget)
            if after is None:
                pg.execute(f"SET LOCAL statement_timeout = '{runaway.cap_ms(ATTACH_FIRST_MS)}ms'")
            with phase("attach.probe"):
                common = cs.attach_walks(pg, q)
                dates = cs.attachment_dates(pg, guarded) if common else None
            depth["common"] = common
            want = 2 * room + len(seen) + spare
            kind = who.kind if who else None
            base = {"q": q, "party": who.value if who else None, "since": since,
                    "until": until, "walk": cs.ATTACH_BATCH}
            mails = None
            if not common:
                with phase("attach.mails"):
                    mails = [r[0] for r in pg.execute(cs.attachment_mails_sql(), {"q": q})]
                depth["mails"] = len(mails)
                if not mails:
                    return []
            has_att_table = pg.execute(
                "SELECT to_regclass(%s)", (f"{bv.SCHEMA}.attachments",)
            ).fetchone()[0] is not None
            has_att_view = (
                has_att_table
                and pg.execute(
                    "SELECT to_regclass(%s)", (f"{guarded}.attachments",)
                ).fetchone()[0] is not None
            )
            cursor = after
            shown: list[Any] = []

            def attachment_access(rows: list[Any]) -> tuple[set, set]:
                att_ids = [r[-1] for r in rows]
                with phase("attach.blocked"):
                    blocked = {r[0] for r in pg.execute(cs.attachment_blocked_sql(), {
                        "ids": att_ids})}
                # Enforce guarded.attachments parity (ver <= covered_ver, rec_marks,
                # ai_ok, excluded, unit) for every attachment present in biz.attachments
                # (fail closed if biz.attachments exists without guarded.attachments): an
                # attachment row the reader's guarded view does not show by its handle is
                # blocked. The view is asked for those handles only (12-08: a NOT EXISTS
                # over the whole guarded view read every attachment through the door,
                # 28-98 s of a 0.5 s pass)
                verified = set()
                if has_att_table:
                    with phase("attach.parity"):
                        present = pg.execute(
                            f"SELECT ba.object_ids[1], ba.handle FROM {bv.SCHEMA}.attachments "
                            "ba WHERE ba.object_ids[1] = ANY(%(ids)s::text[])",
                            {"ids": att_ids}).fetchall()
                        visible = {h for (h,) in pg.execute(
                            f"SELECT ga.handle FROM {guarded}.attachments ga "
                            "WHERE ga.handle = ANY(%(hs)s::text[])",
                            {"hs": [h for _o, h in present]})} if has_att_view and present \
                            else set()
                    blocked |= {o for o, h in present if h not in visible}
                    # The guarded view projects the handle, unique in biz.attachments.
                    # Keep object and version together, never two independent allowlists.
                    verified = {(o, h) for o, h in present if h in visible}
                return blocked, verified

            def kept(rows: list[Any]) -> list[Any]:
                """``rows`` less those already seen, listed by a word page or whose
                attachment the reader is kept from (``attachment_blocked_sql``, the guarded
                attachments view), in their order."""
                rows = [r for r in rows if r[1] not in seen]
                if not rows:
                    return []
                with phase("attach.listed"):
                    listed = {r[0] for r in pg.execute(cs.listed_sql(bv.SCHEMA), {
                        "handles": [r[1] for r in rows], "q": q})}
                rows = [r for r in rows if r[1] not in listed]
                if not rows:
                    return []
                blocked, verified = attachment_access(rows)
                remaining = room - len(shown)
                # A readable object with a different version cannot substantiate
                # the indexed text. Prefer a matching verified sibling even when
                # the first file's object itself was visible.
                visible_ids = {oid for oid, _ in verified}
                stale = {(r[-1], r[-2]) for r in rows if r[-1] in visible_ids
                         and (r[-1], r[-2]) not in verified}
                retry = []
                available = 0
                for row in rows:
                    if row[-1] in blocked or (row[-1], row[-2]) in stale:
                        retry.append(row[1])
                    # A stale match retains its parent as a navigation lead.
                    if row[-1] not in blocked:
                        available += 1
                        if available > remaining:
                            break
                replacements: dict[str, Any] = {}
                if retry and has_att_view:
                    # Both search paths initially pick one chunk per mail. A denied
                    # first file says nothing about the remaining files on that copy.
                    with phase("attach.siblings"):
                        candidates = pg.execute(cs.attachment_siblings_sql(guarded=guarded),
                                                {"q": q, "sibling_mails": retry}).fetchall()
                    if candidates:
                        denied, readable = attachment_access(candidates)
                        for candidate in candidates:
                            version, oid = candidate[-2:]
                            if (oid not in blocked and oid not in denied
                                    and (oid, version) in readable):
                                replacements.setdefault(candidate[1], candidate)
                                verified.add((oid, version))
                # Substitute in place. Only the original mail advances the cursor.
                allowed = [replacements.get(r[1], r) for r in rows
                           if r[-1] not in blocked or r[1] in replacements]
                # Keep proof only for candidates this pass can return. A missing table
                # or older indexed version grants no file citation.
                for r in allowed[:remaining]:
                    if (len(r) == 12 and isinstance(r[10], str) and isinstance(r[11], str)
                            and (r[11], r[10]) in verified):
                        depth.setdefault("verified_attachments", set()).add((r[11], r[10]))
                    elif (r[-1], r[-2]) in stale:
                        depth.setdefault("stale_attachments", set()).add((r[-1], r[-2]))
                return allowed

            if common:
                # A full SQL result can stop in the middle of a mail batch. Resume
                # from its last hit. Otherwise every mail through the floor was read.
                budget = ATTACH_FIRST_MS / 1000 if after is None else ATTACH_PAGE_SECONDS
                deadline = time.monotonic() + budget
                remaining = want
                batches = 0
                while len(shown) <= room:
                    if time.monotonic() > deadline:
                        depth.update(unread=True, timed_out=True)
                        break
                    one = {**base, "k": remaining, **(
                        {"c_at": cursor[0], "c_h": cursor[1]} if cursor else {})}
                    with phase("attach.walk"):
                        with phase("attach.floor"):
                            end = pg.execute(cs.attachment_floor_sql(
                                guarded=guarded, party_kind=kind, since=since is not None,
                                until=until is not None, after=cursor is not None,
                                dates=dates), one).fetchone()
                        if end is None:
                            break
                        with phase("attach.batch"):
                            raw = pg.execute(cs.attachment_sql(
                                guarded=guarded, party_kind=kind, since=since is not None,
                                until=until is not None, common=True, after=cursor is not None,
                                floor=True), {**one, "f_at": end[0], "f_h": end[1]}).fetchall()
                    # Only visible, unlisted mail counts toward the page and its
                    # lookahead. Check before walking older mail or scanning the index.
                    shown.extend(kept(raw))
                    if len(shown) > room:
                        break
                    remaining -= len(raw)
                    if remaining == 0:
                        cursor = (raw[-1][4], raw[-1][1])
                        remaining = want
                        batches = 0
                        deadline = time.monotonic() + budget
                        continue
                    if end[2] < cs.ATTACH_BATCH:
                        break
                    cursor = (end[0], end[1])
                    batches += 1
                    if batches >= cs.ATTACH_WALK_BATCHES:
                        with phase("attach.mails"):
                            mails = [r[0] for r in pg.execute(cs.attachment_mails_sql(), {"q": q})]
                        depth["mails"] = len(mails)
                        break

            if mails:
                # Rare words and the unvisited tail of a sparse walk share the
                # same guarded lookup. Read the index match once, newest first.
                one = {**base, "k": len(mails) + 1, "mails": mails,
                       **({"c_at": cursor[0], "c_h": cursor[1]} if cursor else {})}
                with phase("attach.rows"):
                    found = pg.execute(cs.attachment_sql(
                        guarded=guarded, party_kind=kind, since=since is not None,
                        until=until is not None, common=False, after=cursor is not None),
                        one).fetchall()
                shown.extend(kept(found))
            if len(shown) > room:
                depth["more"] = True
            return shown[:room]
        try:
            rows = self._comms_scoped(conn, settings, work, actor)
        except ToolError as exc:
            depth.update(unread=True, timed_out=exc.code in ("timeout", "query_timeout"))
            return []
        depth["read"] = True
        return rows

    @staticmethod
    def _resolve_attachment_meaning_ids(pg: Any, guarded: str, biz: str,
                                        ids: Sequence[str]) -> dict[str, str]:
        """Map semantic-search Attachment object_ids to their parent Email object_ids
        strictly through the reader's guarded ``attachments`` view (so every attachment
        audience, marking, people-exclusion, hidden-doc, and parent-email Door rule is
        enforced inside Postgres). Never leaks an unreadable attachment's parent email."""
        att_ids = [i for i in ids if isinstance(i, str) and i.startswith("Attachment:")]
        if not att_ids:
            return {}
        if pg.execute("SELECT to_regclass(%s)", (f"{guarded}.attachments",)).fetchone()[0] is None:
            return {}
        rows = pg.execute(
            f"SELECT ba.object_ids[1], be.object_ids[1] "
            f"FROM {biz}.attachments ba "
            # Keep the guarded lookup correlated to each candidate handle. OFFSET 0
            # prevents PostgreSQL flattening it into a scan of the entire guarded view.
            f"JOIN LATERAL (SELECT handle FROM {guarded}.attachments "
            f"WHERE handle = ba.handle OFFSET 0) ga ON TRUE "
            f"JOIN {biz}.emails be ON be.handle = split_part(ga.handle, '#attachment=', 1) "
            f"WHERE ba.object_ids[1] = ANY(%(ids)s::text[])",
            {"ids": att_ids},
        ).fetchall()
        return {str(a): str(e) for a, e in rows if a and e}

    @staticmethod
    def _normalize_meaning_for_gate(raw: Any) -> Any:
        """Normalize attachment chunk handles (``graph-mail://...#attachment=...&page=N``)
        to their parent email handle for ``plug._gated``'s item check; the guarded
        ``attachments`` and ``emails`` views enforce the full attachment + email Door."""
        hits = getattr(raw, "hits", None)
        if not hits:
            return raw
        changed = False
        norm_hits = []
        for h in hits:
            if isinstance(h, Mapping):
                handle = h.get("handle")
                if isinstance(handle, str) and handle.startswith("graph-mail://") and "#" in handle:
                    h = {**h, "handle": handle.split("#", 1)[0]}
                    changed = True
            norm_hits.append(h)
        if not changed:
            return raw
        from operating.search import plug
        return plug.Ranked(norm_hits, getattr(raw, "mode", "hybrid"),
                           problem=getattr(raw, "problem", None),
                           failed=tuple(getattr(raw, "failed", ()) or ()))

    def _meaning_started(self, query: str, actor: Any, wanted: set) -> Any:
        """The hybrid ranking (``operating/search``) of ``query`` over the mail (including
        email attachments), Teams and files chunks ``wanted`` names, started on a search
        thread (the database and the models, never this reader's store or gate), or the one
        this search call's other leg started (``plug.comms_rank``); None when search is
        off."""
        from operating.search import plug
        if not plug.enabled():
            return None
        kinds = plug.comms_kinds(sorted(wanted))
        # not ``plug.ranked``: that records the call's ranking mode, which binds a
        # documents cursor; this ranking is only a candidate list. One per search call: the
        # mail and file legs share it (``plug.comms_rank``)
        return plug.comms_rank(self.base.policy, actor, query, kinds)

    def _meaning_rows(self, conn: Any, settings: Any, guarded: str, actor: Any,
                      wanted: set, files: bool, query: str, since: Any, until: Any,
                      ranking: Any) -> tuple[Any, list[Any], dict[str, str]]:
        """(the meaning ranking, its objects' rows, attachment->email map): the ranking waited
        for at most the model service's own answer (no wait is cut), then every object it names
        (resolving Attachment object_ids to their parent Email strictly through the guarded
        ``attachments`` view) read through the same guarded views as the word search
        (``meaning_sql``, in the reader's own scope) on a connection of its own, so this runs
        beside the word passes; the caller gates the ranking (``plug._gated``) and keeps only
        the rows of the objects that passed. No objects: no statement. The ranking is waited
        for up to the search leg's deadline (``_leg_wait``); past it, the wait's timeout is
        raised (the caller says the ranking was not read)."""
        from operating.pg import comms_search as cs
        raw = ranking.result(timeout=_leg_wait(LEG_RESERVE_SECONDS))
        everyone = [h["object_id"] for h in getattr(raw, "hits", None) or ()
                    if isinstance(h, Mapping) and isinstance(h.get("object_id"), str)]
        everyone = list(dict.fromkeys(everyone))   # every object the ranking names
        if not everyone:
            return raw, [], {}

        def work(pg: Any) -> tuple[list[Any], dict[str, str]]:
            pg.execute(f"SET LOCAL statement_timeout = '{runaway.cap_ms(WIDEN_MS)}ms'")
            served, _, tm = cs.served(pg, guarded, words=False)
            views = [v for v in served if cs.VIEWS[v][2] in wanted
                     and (files or v not in cs.SEARCH_ONLY)]
            att_map = (self._resolve_attachment_meaning_ids(pg, guarded, bv.SCHEMA, everyone)
                       if "emails" in views and not self._attachments_blocked_by_marks(actor) else {})
            resolved = list(dict.fromkeys(att_map.get(oid, oid) for oid in everyone))
            tm = "teams_messages" in views and tm
            sql = cs.meaning_sql(views, guarded=guarded, biz=bv.SCHEMA, party_kind=None,
                                 since=since is not None, until=until is not None,
                                 teams_members=tm)
            rows = pg.execute(sql, {
                "ids": resolved, "q": cs.tsquery_any(query) or cs.tsquery(query),
                "q_all": cs.tsquery(query), "party": None, "since": since,
                "until": until}).fetchall() if sql else []
            return rows, att_map
        rows, att_map = self._comms_scoped(conn, settings, work, actor)
        return raw, rows, att_map

    def _comms_widened(self, conn: Any, settings: Any, guarded: str, actor: Any,
                       views: Sequence[str],
                       query: str, words: Sequence[str], who: Any, since: Any, until: Any,
                       room: int, seen: set, ranking: Any, few: bool,
                       meaning: Any = None, skip: int = 0,
                       rest: Optional[dict[str, Any]] = None,
                       unread: Optional[list[tuple[str, str, bool]]] = None,
                       after: float = 0.0) -> tuple[list[Any], Any]:
        """Up to ``room`` more rows: the rows ``ranking`` (``_meaning_started``) ranks
        close in meaning that the word search lists on no page, and, for a query whose every-word match found ``few``, the rows
        holding any of its words (``comms_search.tsquery_any``) when there is no such
        ranking (search off, failed or late: the hybrid ranking already weighs the words
        a row holds); most words held first, then the meaning rank. Every row is read
        through the same guarded views as the word search (``search_sql`` /
        ``meaning_sql``) in the same scoped reader, and each file row passes the item
        gate: the ranking only names candidates, never a row. Returns the rows and, per
        row, how it matched ("n of m words" and/or "close in meaning") with its meaning
        rank (None when the ranking did not name it); ``([], None)`` when neither ran.

        Every candidate is ordered whatever ``seen``; ``seen`` rows are passed over when the
        rows are taken, so a row's place in that order is the same on every page of the
        stream. ``skip``: how many places of the order are already past (a continuation,
        ``_meaning_page``); ``rest`` (when given) is set to ``{"pos": n}``, the place the
        next page starts from, when rows remain past the ``room`` taken (the extras are no
        longer cut at ``MEANING_EXTRA`` unsaid: ``comms_search.meaning_cursor``).

        The ranking is waited for at most MEANING_WAIT_SECONDS and never past the search
        leg's deadline less what follows it (``_leg_wait``; ``after``: the seconds the caller
        still reads after this, the count of a full page), not at all when less than
        MEANING_WAIT_FLOOR is left; never cancelled (another leg or a next page may use it).
        Each widening read is one step with one budget (``_step_ms``), never past the leg.
        Not had in time, or failed: on a first page the words answer alone and ``unread``
        (when given) is told (source, part, timed out), so the result says what was not
        read; a continuation page (``skip``) is an error, never an empty page that says the stream ended. A files-only search
        (``sharepoint_files`` alone) reads the any-word rows by their text too (the newest
        ``SP_ANY_FILES``, most words held first); its text read past its time: the names
        and folders are read instead and ``unread`` is told."""
        from operating.pg import comms_search as cs
        from operating.search import plug
        from operating.call_phases import phase
        ids: list[str] = []
        read_ahead = None   # the ranking's rows read beside the word passes
        att_map: dict[str, str] = {}
        sources = list(dict.fromkeys(cs.VIEWS[v][2] for v in views))
        missed: Optional[str] = None   # how the ranking was not had: "timeout" / "failed"
        if meaning is not None or ranking is not None:
            wait = _leg_wait(LEG_RESERVE_SECONDS + after
                             + (ANY_WORD_RESERVE_SECONDS if few and skip == 0 else 0.0))
            if wait < MEANING_WAIT_FLOOR:
                wait = 0.0   # no time to wait: taken only if already had
            try:
                with phase("comms.meaning_wait"):
                    if meaning is not None:
                        got_meaning = meaning.result(timeout=wait)
                        if len(got_meaning) == 3:
                            raw, read_ahead, att_map = got_meaning
                        else:
                            raw, read_ahead = got_meaning
                    else:
                        raw = ranking.result(timeout=wait)
                if getattr(raw, "problem", None) not in (None, "search_no_read_policy"):
                    missed = "failed"
                ranked = plug._gated(self._normalize_meaning_for_gate(raw),
                                     self.base.policy, actor, self.base._item_allowed)
                ids = [h["object_id"] for h in ranked.hits]
            except Exception as exc:  # noqa: BLE001 - late or failed: the words answer, said
                if meaning is not None:
                    meaning.cancel()   # its rows' read only: the ranking itself runs on
                ids, read_ahead, att_map = [], None, {}
                missed = ("timeout" if isinstance(exc, (TimeoutError, cf.TimeoutError))
                          else "failed")
            if missed is not None and skip > 0:
                raise ToolError("timeout" if missed == "timeout" else "query_failed",
                                "the meaning ranking this cursor continues was not had "
                                "within the search's time limit", "send the cursor again")
            if missed is not None and unread is not None:
                unread += [(src, "meaning ranking", missed == "timeout") for src in sources]
        if att_map and ids:
            ids = list(dict.fromkeys(att_map.get(oid, oid) for oid in ids))
        sp_only = list(views) == ["sharepoint_files"]
        any_q = cs.tsquery_any(query) if few and (not ids or sp_only) else None
        if any_q is None and not ids:
            return [], None
        n = len(set(w.casefold() for w in words))
        # files alone, any word: one fixed read by name, folder and text (``SP_ANY_FILES``)
        fixed = sp_only and any_q is not None
        by_text = [fixed]   # False once the text read ran past its time: names only
        each_word = ([cs.tsquery(w) for w in dict.fromkeys(t.casefold() for t in words)]
                     if fixed else [])
        # the end (monotonic) of the read under way: one budget for all its statements
        step: list[Optional[float]] = [None]

        def step_ms() -> int:
            """This read's per-statement cap: the files' text, their names, or any view."""
            return (SP_ANY_TEXT_MAX_MS if sp_only and by_text[0] else SP_NAMES_MS if sp_only
                    else WIDEN_MS)

        def search(pg: Any, qq: str, k: int) -> list[Any]:
            """The word search's rows for the tsquery ``qq`` through the guarded views."""
            _limit(pg, step_ms(), step[0])
            _, side, tm = cs.served(pg, guarded)
            tm = "teams_messages" in views and tm
            direct, walk = cs.reads_plan(pg, qq, views, side, biz=bv.SCHEMA,
                                         whole=rls.dates_views(pg, bv.SCHEMA),
                                         words_rows=rls.words_rows(pg, bv.SCHEMA))
            sql = cs.search_sql(views, guarded=guarded, biz=bv.SCHEMA, query=True,
                                party_kind=who.kind if who else None,
                                since=since is not None, until=until is not None,
                                cursor=False, side=frozenset(side), direct=direct,
                                teams_members=tm, floor_from=rls.dates_views(pg, bv.SCHEMA),
                                header_only=sp_only and not (by_text[0] and qq == any_q),
                                own_rows=cs.unit_views(pg, views, biz=bv.SCHEMA))
            _limit(pg, step_ms(), step[0])   # what is left of the step after its plan
            return pg.execute(sql, {
                "q": qq, "party": who.value if who else None, "since": since,
                "until": until, "c_at": None, "c_h": None, "k": k, "k_own": k,
                "walk": walk,
                **{n: v for one in side.values() for n, v in one.items()}}).fetchall() \
                if sql else []

        # file handle -> how many of the words it holds in its name, folder or text (``work``)
        held_by: dict[str, int] = {}

        def work(pg: Any, k: int) -> Any:
            some: list[Any] = []
            listed: set[str] = set()
            held_by.clear()
            if any_q is not None:
                some = search(pg, any_q, k)
                if by_text[0] and some:
                    # the rows already read through the reader's view, by handle
                    _limit(pg, step_ms(), step[0])
                    held_by.update({str(h): int(c) for h, c in pg.execute(
                        cs.file_words_sql(bv.SCHEMA),
                        {"qs": each_word, "hs": [r[1] for r in some]}).fetchall()})
                # the rows the word list holds (every word as typed), read by SQL as the first
                # page reads them: they are no row of this stream, on any page (every AND
                # match of the window is among the k newest of its own read, as it is of this
                # one). A row holding every word by its STEM is a row of the stream: page 1
                # may show it too (said, KNOWN-GAPS A18), it is never skipped.
                listed = set(seen) if sp_only else {r[1] for r in search(pg, cs.tsquery(query), k)}
            near: list[Any] = []
            if ids and read_ahead is not None:
                # read ahead for every ranked object; kept: the ones the gate passed
                held = set(ids)
                near = [r for r in read_ahead if r[-1] in held]
            elif ids:
                resolved_ids = ids
                if "emails" in views and any(
                        isinstance(i, str) and i.startswith("Attachment:") for i in ids) \
                        and not self._attachments_blocked_by_marks(actor):
                    resolved_map = self._resolve_attachment_meaning_ids(
                        pg, guarded, bv.SCHEMA, ids)
                    att_map.update(resolved_map)
                    resolved_ids = list(dict.fromkeys(att_map.get(oid, oid) for oid in ids))
                _limit(pg, WIDEN_MS, step[0])
                tm = "teams_messages" in views and cs.teams_members_ready(pg, guarded)
                sql = cs.meaning_sql(views, guarded=guarded, biz=bv.SCHEMA, party_kind=who.kind if who else None,
                                     since=since is not None, until=until is not None,
                                     teams_members=tm)
                near = pg.execute(sql, {
                    "ids": resolved_ids, "q": cs.tsquery_any(query) or cs.tsquery(query),
                    "q_all": cs.tsquery(query),
                    "party": who.value if who else None, "since": since,
                    "until": until}).fetchall() if sql else []
            bulk: set[str] = set()
            if pg is not None and "emails" in views and (some or near):
                bulk = _bulk_email_handles(pg, guarded, [*some, *near])
            return some, near, listed, bulk
        rank = {i: n for n, i in enumerate(ids, start=1)}

        def takable(row: Any) -> bool:
            if row[1] in seen:
                return False
            if row[0] in cs.SEARCH_ONLY and not self.base._item_allowed(actor, row[1]):
                with phase("comms.widen_file_refused"):   # counted: why a read widens again
                    pass
                return False
            return True

        # The any-word read (no ranking) is a stream NEWEST FIRST that grows with the place
        # asked for: rows past ``room`` are a continuation (``rest``), never dropped, and the
        # read widens (k doubles) until ``room`` rows are taken or every view is exhausted.
        # Rows holding every word as typed (``listed``, by SQL) are the word list's, not this stream's.
        # Files alone (``fixed``): one read of the newest SP_ANY_FILES, ranked by words held,
        # the same read on every page (so a place in that order means the same row).
        k = SP_ANY_FILES if fixed else skip + 3 * room + len(seen) + 1
        while True:
            if any_q is None and read_ahead is not None:
                some, near, listed, bulk = work(None, k)   # nothing left to read
            else:
                step[0] = time.monotonic() + step_ms() / 1000
                try:
                    with phase("comms.widen_sql"):
                        some, near, listed, bulk = self._comms_scoped(
                            conn, settings, lambda pg, k=k: work(pg, k), actor)
                except ToolError as exc:
                    if not (by_text[0] and exc.code == "timeout"):
                        raise
                    # the files' text past its time: their names and folders instead, said
                    by_text[0] = False
                    if unread is not None:
                        unread.append(("sharepoint", "file text (any word)", True))
                    continue
                if att_map:
                    mapped_ids = list(dict.fromkeys(att_map.get(oid, oid) for oid in ids))
                    rank = {i: pos for pos, i in enumerate(mapped_ids, start=1)}
            # the file rows' item decisions read ahead in one batch (as a page's are,
            # ``_gated_files``), not one resolve per row in ``takable``
            ahead = getattr(getattr(self.base, "item_gate", None), "prefetch", None)
            files = [r[1] for r in [*some, *near] if r[0] in cs.SEARCH_ONLY and r[1] not in seen]
            if files and callable(ahead):
                try:
                    with phase("comms.widen_file_prefetch"):
                        ahead(actor, files)
                except Exception:  # noqa: BLE001 - a read ahead decides nothing; takable asks
                    pass
            found: dict[str, dict[str, Any]] = {}
            for at, row in enumerate(some):
                if row[1] not in listed:
                    found.setdefault(row[1], {"row": row, "order": at, "held": max(
                        1, cs.words_held(row, words), min(n, held_by.get(row[1], 0)))})
            for row in near:
                # a row the word search matches is on this page or a later one: never here
                # too (a full page's extra came back on the next page)
                if row[-1] not in rank or row[-2]:
                    continue
                got = found.setdefault(row[1], {"row": row, "order": len(some),
                                                "held": cs.words_held(row, words)})
                got["meaning"] = min(got.get("meaning", 10 ** 6), rank[row[-1]])
            # ranked: the word match already lists rows holding every word, so the rows
            # that do not (a synonym, "Oral Rinse") come first, then the meaning rank; the
            # files' fixed any-word read: most words held first; any other any-word read
            # alone: newest first (a stable order the stream can resume in)
            ordered = sorted(found.values(), key=(lambda f: (
                (-(f["held"] + (1 if "meaning" in f else 0)) if few else f["held"] >= n),
                f.get("meaning", 10 ** 6), f["order"])) if ids or fixed
                else (lambda f: f["order"]))
            kept: list[Any] = []
            how: list[tuple[str, Any]] = []
            more_at = None
            for place in range(skip, len(ordered)):
                f = ordered[place]
                if len(kept) >= room:
                    # a row the page had no room for: the stream goes on from here
                    if rest is not None and takable(f["row"]):
                        more_at = place
                        break
                    continue
                if not takable(f["row"]):
                    continue
                row = f["row"]
                kept.append(row)
                how.append((", ".join(
                    ([f"{min(f['held'], n)} of {n} words"] if f["held"] else [])
                    + (["close in meaning"] if "meaning" in f else [])
                    + ([BULK_MATCH] if row[0] == "emails" and row[1] in bulk else [])),
                    f.get("meaning")))
            exhausted = any_q is None or len(some) < k or fixed
            if more_at is not None and rest is not None:
                rest["pos"] = more_at
                rest["words_only"] = not ids
            if more_at is not None or exhausted or (rest is None and len(kept) >= room):
                break
            with phase("comms.widen_again"):   # counted: each read of the stream past the first
                pass
            k *= 2   # the read was cut at k and nothing past the page is seen yet: read on
        return kept, how

    def _files_reader(self, actor: Any) -> bool:
        """Whether this search reads SharePoint files from their table: a full reader
        (``_full``) on a host whose item gate decides each file (none: the old way)."""
        return getattr(self.base, "item_gate", None) is not None and self._full(actor)

    def _files_searcher(self) -> bool:
        """Whether a search reads SharePoint files from their table, for any reader: a host
        whose item gate decides each file. The door admits only the rows of the drives the
        reader's policy grants (a staff reader: the shared drives and their own OneDrive,
        ``operating.staff_scope``) and the item gate then decides every row before it is
        returned (``_gated_files``): the two checks the old way applies. 12-04: a staff
        reader's search sent files to the old way, which found none of the QC drive's
        files the staff scope grants (a QA/QC reader's count of them read 0)."""
        return getattr(self.base, "item_gate", None) is not None

    def _gated_files(self, rows: Sequence[Any], actor: Any, limit: int, k: int,
                     cur: Optional[Sequence[Any]] = None) -> tuple[list[Any], Optional[str]]:
        """``rows`` (newest first, as read, at most ``k``) with every SharePoint file row
        the item gate refuses this reader left out, cut to ``limit``; and the next page's
        cursor (None: nothing follows; "": more follows past what a cursor may skip). The
        cursor is built from the last row RETURNED (or, none returned, the cursor this page
        started from) and the count of refused rows read after it, never from a refused
        row: its handle and date stay out, and the next page reads those rows again,
        refuses them again and goes on past them (``comms_search.cursor_of``)."""
        from operating.pg import comms_search as cs
        handles = [r[1] for r in rows if r[0] in cs.SEARCH_ONLY]
        ahead = getattr(getattr(self.base, "item_gate", None), "prefetch", None)
        if handles and callable(ahead):
            try:
                ahead(actor, handles)
            except Exception:  # noqa: BLE001 - a read ahead decides nothing
                pass
        kept: list[Any] = []
        after = 0     # rows read since the last one kept (all refused)
        for row in rows:
            if row[0] in cs.SEARCH_ONLY and not self.base._item_allowed(actor, row[1]):
                after += 1
                continue
            if len(kept) == limit:
                return kept, cs.cursor_of(kept[-1])          # one more row exists
            kept.append(row)
            after = 0
        if not rows or len(rows) < k:
            return kept, None
        # every row read was taken or refused: a full read may have more after its last
        # (this page read from its cursor's returned row on, so ``after`` already counts
        # the rows that cursor skipped)
        if after > cs.MAX_SKIP:
            return kept, ""
        if kept:
            return kept, cs.cursor_of(kept[-1], after)
        if cur is None or cur[2] is None:   # none returned: from the start, past them all
            return kept, cs.cursor_at(None, None, None, after)
        return kept, cs.cursor_at(cur[0], cur[1], cur[2], after)

    def _comms_open(self, args: dict[str, Any], actor: Any, guarded: str) -> dict[str, Any]:
        """One mail or Teams item's text by its handle through the views of ``guarded``
        (``comms_search.open_sql``). ``{"not_comms": true}``: no comms row this reader may
        read has the handle: none at all, or one outside the reader's scope (the same
        answer, so it never tells that an unreadable handle is a mail or Teams item; the
        caller reads it the old way, whose own gates refuse it). A row the reader may read
        that is kept from the AI (Freightcom, ``ai_ok``; only on the AI's views): withheld,
        the answer the old path gives for it."""
        from operating.pg import comms_search as cs
        conn, settings = self._comms_reader(actor)
        if self._files_reader(actor):   # a full reader reads files through the door alone
            from operating.pg import business_comms as bc
            settings = {**settings, bc.FILES_SETTING: bc.FILES_FULL}
        biz = bv.SCHEMA
        handle = args.get("citation")
        offset = int(args.get("text_offset") or 0)
        most = int(args.get("max_chars") or 20000)
        near = args.get("near") or ()
        if not (isinstance(near, (list, tuple)) and len(near) <= cs.MAX_TERMS
                and all(isinstance(w, str) and 0 < len(w) <= 100 for w in near)):
            raise ToolError("invalid_input", "near: up to 16 words")

        shared: list[dict[str, Any]] = []
        shared_more = [False]
        mail_atts: list[dict[str, Any]] = []
        mail_atts_more = [False]
        live_fields: list[Any] = []
        live = _live_text()

        def work(pg: Any) -> Any:
            views = cs.present(pg, guarded, opening=True)
            if not views:
                return None
            tm = "teams_messages" in views and cs.teams_members_ready(pg, guarded)
            rows = pg.execute(cs.open_sql(views, guarded=guarded, biz=biz,
                                          teams_members=tm),
                              {"h": handle}).fetchall()
            if rows and live:
                # the text fields the reader's views serve, read without their stored text
                # (``comms_live_text``): the live read is of exactly these
                live_fields.extend(pg.execute(cs.live_fields_sql(views, guarded=guarded,
                                                                 biz=biz),
                                              {"h": handle}).fetchall())
            if rows:
                if rows[0][0] == "teams_messages":
                    found_files, trunc_files = self._shared_files(pg, guarded, handle)
                    shared.extend(found_files)
                    shared_more[0] = trunc_files
                elif rows[0][0] == "emails":
                    found_atts, trunc_atts = self._mail_attachments(pg, guarded, handle)
                    mail_atts.extend(found_atts)
                    mail_atts_more[0] = trunc_atts
                return rows
            person = sql_views.person_schema()
            if guarded != person:   # the reader may read it, the AI may not
                mine = cs.present(pg, person, opening=True)
                if mine and pg.execute(cs.exists_sql(mine, biz=person), {"h": handle}
                                       ).fetchone()[0]:
                    return []
            every = cs.present(pg, biz, opening=True) if moment is not None else ()
            if every and pg.execute(cs.exists_sql(every, biz=biz,
                                                  whole=rls.dates_views(pg, biz)), {"h": handle}
                                    ).fetchone()[0]:
                return "comms"      # a mail or Teams item of any scope: below
            if isinstance(handle, str) and handle.startswith("calendar-event://"):
                rest = handle[len("calendar-event://"):]
                mbx, sep, tail = rest.partition("/")
                ev_id, _, ver = tail.partition("@")
                if sep and mbx and ev_id and not ver:
                    has_meetings = pg.execute(
                        "SELECT to_regclass(%s) IS NOT NULL", (copies_rel(pg, guarded, "meetings"),)
                    ).fetchone()
                    if has_meetings and has_meetings[0]:
                        prefix = f"calendar-event://{mbx}/{ev_id}@"
                        like_pat = (
                            prefix.replace("\\", "\\\\")
                            .replace("%", "\\%")
                            .replace("_", "\\_")
                            + "%"
                        )
                        found = pg.execute(
                            f"SELECT handle FROM {copies_rel(pg, guarded, 'meetings')} "
                            f"WHERE handle LIKE %(pfx)s ESCAPE '\\' "
                            f"ORDER BY handle DESC LIMIT 1",
                            {"pfx": like_pat},
                        ).fetchone()
                        if found and isinstance(found[0], str):
                            return ("resolved_meeting", found[0])
            return None
        moment = _ceiling()
        rows = self._comms_scoped(conn, settings, work, actor)
        if isinstance(rows, tuple) and len(rows) == 2 and rows[0] == "resolved_meeting":
            return {"not_comms": True, "resolved_citation": rows[1]}
        if rows == "comms":
            # under a replay's ceiling a mail or Teams item outside the reader's views is
            # opened by no other path (the old read of a message is not bounded)
            raise ToolError("not_found", "no such message")
        if rows is None:
            # no mail or Teams item at all (a PO, an order, a file): the old read, which
            # under a ceiling shows it only with a time before the moment
            # (``ontology_tools_search._open_single``; 11-22: every Portal PO a replayed
            # job opened answered "no such message")
            return {"not_comms": True}
        if not rows:
            raise ToolError("egress_withheld", "this item is never shown to the assistant")
        if moment is not None and read_ceiling.after(rows[0][4], moment):
            raise ToolError("not_found", "no such message")   # it had not happened yet
        text_source = None
        if live:
            from operating import comms_live_text
            rows, text_source = comms_live_text.opened_rows(
                rows, live_fields, live_fields[0][4] if live_fields else None)
        out = cs.opened(rows, offset=offset, most=most, near=tuple(near))
        if text_source is not None:
            out["text_source"] = text_source
        if shared:
            out["shared_files"] = shared
            if shared_more[0]:
                out["shared_files_truncated"] = True
        if mail_atts:
            out["attachments"] = mail_atts
            if mail_atts_more[0]:
                out["attachments_truncated"] = True
        return out

    SHARED_FILES_MAX = 20

    def _mail_attachments(self, pg: Any, guarded: str, handle: str) -> tuple[list[dict[str, Any]], bool]:
        """The captured attachments on an email this reader may read, strictly through
        ``<guarded>.attachments`` (the reader's own door: withheld or marked attachments
        are never listed). Returns ``(attachments, truncated)`` with each attachment's
        ``citation`` handle so ``plx.open`` can read PDFs, invoices, and spreadsheets directly."""
        from operating.pg import comms_search as cs
        if not isinstance(handle, str) or not handle.startswith("graph-mail://"):
            return [], False
        if pg.execute("SELECT to_regclass(%s)", (f"{guarded}.attachments",)).fetchone()[0] is None:
            return [], False
        base = handle.split("#", 1)[0]
        rows = pg.execute(
            f"SELECT handle, name, extension, content_type, size FROM {guarded}.attachments "
            "WHERE handle >= %(lo)s AND handle < %(hi)s "
            "ORDER BY name, handle",
            {
                "lo": base + "#attachment=",
                "hi": base + "#attachment>",
            },
        ).fetchall()
        # every attachment of the message, no cut (owner 11-23: nothing Ask reads is cut;
        # the 25-attachment cut went 12-02): ``truncated`` stays in the contract, False
        truncated = False
        return ([
            {
                "citation": ah,
                "name": cs._text(name, ah, 300) if name else None,
                "extension": ext,
                "content_type": ctype,
                "size": int(sz) if sz is not None else None,
            }
            for ah, name, ext, ctype, sz in rows
        ], truncated)

    def _shared_files(self, pg: Any, guarded: str, handle: str) -> tuple[list[dict[str, Any]], bool]:
        """The files a Teams message shares, linked by exact address
        (``operating.pg.teams_file_links``), each only when the reader's own guarded message
        AND file views show their rows (``<guarded>.teams_message_files``): a reader who may
        not read a file sees none. Returns ``(files, truncated)`` so any cap is explicit."""
        from operating.pg import comms_search as cs
        from operating.pg import teams_file_links as tfl
        if pg.execute("SELECT to_regclass(%s)", (f"{guarded}.{tfl.VIEW}",)).fetchone()[0] is None:
            return [], False
        rows = pg.execute(
            f"SELECT file_handle, file_name, file_path, mime_type, via FROM {guarded}.{tfl.VIEW} "
            "WHERE message_handle = %(h)s ORDER BY file_name, file_handle LIMIT %(n)s",
            {"h": handle, "n": self.SHARED_FILES_MAX + 1}).fetchall()
        truncated = len(rows) > self.SHARED_FILES_MAX
        rows = rows[:self.SHARED_FILES_MAX]
        return ([{"citation": fh, "name": cs._text(name, fh, 300) if name else None,
                  "path": cs._text(path, fh, 500) if path else None,
                  "mime_type": mime, "linked_by": via}
                 for fh, name, path, mime, via in rows], truncated)

    def _comms_count(self, conn: Any, settings: Mapping[str, str], guarded: str, actor: Any,
                     views: Sequence[str], q: Any, since: Any, until: Any,
                     who: Any = None) -> Optional[int]:
        """Every row of ``views`` the reader may read matching the query and/or party in
        the dates (``comms_search.count_sql``, one statement); None (logged) when it cannot
        count: files among the views (each is re-gated after the statement), or the
        statement failed."""
        from operating.pg import comms_search as cs
        if any(v in cs.SEARCH_ONLY for v in views):
            return None
        party_kind = who.kind if who is not None else None

        def work(pg: Any, *_: Any) -> Any:
            side = cs.sidecar(pg) if q is not None else {}
            tm = "teams_messages" in views and cs.teams_members_ready(pg, guarded)
            sql = cs.count_sql(views, guarded=guarded, biz=bv.SCHEMA, since=since is not None,
                               until=until is not None, side=frozenset(side),
                               query=q is not None, party_kind=party_kind,
                               teams_members=tm)
            if not sql:
                return None
            # the total count when more pages follow: up to the safety ceiling
            # (COUNT_SECONDS) inside the search leg (no time left or past it:
            # matched=None, said in the coverage)
            ms = _step_ms(int(COUNT_SECONDS * 1000))
            if ms is None:
                return None
            pg.execute(f"SELECT set_config('statement_timeout', '{runaway.cap_ms(ms)}', true)")
            return pg.execute(sql, {"q": q, "party": who.value if who is not None else None,
                                    "since": since, "until": until,
                                    **{n: v for one in side.values() for n, v in one.items()}}
                              ).fetchone()[0]
        try:
            got = self._comms_scoped(conn, settings, work, actor)
        except Exception as exc:  # noqa: BLE001 - not counted: said in the coverage, logged
            logging.getLogger("operating.ontology_tools_sql").warning(json.dumps(
                {"search_count_failed": type(exc).__name__}))
            return None
        return int(got) if got is not None else None

    def _comms_scoped(self, conn: Any, settings: Mapping[str, str], work: Any,
                      actor: Any) -> Any:
        """``_scoped`` for the comms statements (as the store's own role: ``_scoped``). The
        store's role refused (its grants on the comms views missing: ``sql_views``
        install not run since the role was made): not ready, so the caller reads the old
        way instead of failing every search and open."""
        try:
            return self._scoped(conn, None, work, role=False, extra=settings,
                                full=True)
        except ToolError as exc:
            if exc.code != "not_readable":
                raise
            raise ToolError("not_ready", "mail and Teams are not readable as tables here "
                            "yet") from None

    # ------------------------------------------------------------------ records search

    def records_search(self, args: dict[str, Any], actor: Any) -> dict[str, Any]:
        """``plx.search``'s records leg (``operating.pg.records_search``): label words over
        the reader's guarded ``records`` view through the same door as ``plx.sql``
        (decided in the statement's own snapshot, the generic cost guard applied), combined
        with fast lexical retrieval over non-ERP ``search.chunks`` (``mc_task``,
        ``list_item``, ``meeting``, ``record_text``, ``portal_text``, ``bc_text``,
        ``map_stage``), every candidate strictly re-gated through the reader's guarded view.
        Not built here: ``not_served``; being rebuilt: ``not_ready`` (the leg is skipped)."""
        from operating.pg import generic_views
        from operating.pg import records_search as rs
        conn, scope = self._reader(actor)
        limit = int(args.get("limit") or 20)
        raw_kinds = args.get("chunk_kinds")
        if raw_kinds is not None:
            if not isinstance(raw_kinds, (list, tuple)) or not raw_kinds or any(
                    k not in rs.CHUNK_KINDS for k in raw_kinds):
                raise ToolError("invalid_input", "unknown chunk_kinds")
            chunk_kinds = tuple(dict.fromkeys(str(k) for k in raw_kinds))
        else:
            chunk_kinds = rs.CHUNK_KINDS
        sp_lists_only = raw_kinds is not None and chunk_kinds == rs.SHAREPOINT_LIST_KINDS
        try:
            words = rs.terms(args.get("query"))
            moment = _ceiling()
            since = rs.day(args.get("since"))
            until = rs.day(args.get("until"))
            if moment is not None:
                # the day before the ceiling's (a record date says only its day)
                last = (read_ceiling.day_of(moment) - dt.timedelta(days=1)).isoformat()
                until = last if until is None or until > last else until
            off = rs.read_cursor(args["cursor"]) if args.get("cursor") else 0
        except rs.SearchInputError as exc:
            raise ToolError("invalid_input", str(exc)) from None
        dated = {"since": since is not None, "until": until is not None}
        bound = rs.params(words, str(args.get("query")), since=since, until=until,
                          k=limit + 1, off=off)
        door = Door(reader_grant(scope, full=self._full(actor)))

        def read(sql: str, bound: dict[str, Any]) -> Any:
            def work(pg: Any) -> Any:
                pg.execute("SET LOCAL statement_timeout = "
                           f"'{runaway.cap_ms(_step_ms(RECORDS_MS) or SP_MIN_MS)}ms'")
                if pg.execute("SELECT to_regclass('records')").fetchone()[0] is None:
                    raise ToolError("not_served", "records are not served as a table here")
                if "records" in door.decided["refused"]:
                    raise ToolError("not_ready", "records is being rebuilt")
                return pg.execute(sql, bound).fetchall()
            return self._scoped(conn, door, work, full=True, raw=True)

        timed_out_legs: list[str] = []
        failed_legs: list[str] = []
        if sp_lists_only:
            # SharePoint-lists leg for ``sources=['sharepoint']``: surface SharePoint List
            # items (label-matched + ``search.chunks`` kind='list_item'), strictly gated
            # through the reader's guarded ``records`` view inside Door.
            rows: list[Any] = []
            hs = self._typed_label_candidates(
                conn, words, bound, rs.SHAREPOINT_LIST_TYPES, rs.candidates(0, limit + 1), dated,
                timeouts=timed_out_legs, failures=failed_legs)
            if hs:
                rows = read(rs.search_sql(len(words), among=True, **dated),
                            {**bound, "hs": hs})[:limit]
            documents = rs.hits(rows)
            seen_sp = {h["citation"] for h in documents}
            if moment is None:
                room_sp = max(0, min(max(limit - len(documents), rs.CHUNK_EXTRA),
                                     HITS_MAX - len(documents)))
                documents += self._records_chunks(
                    conn, scope, actor, bound, words, dated, seen_sp, room_sp, read,
                    kinds=chunk_kinds, timeouts=timed_out_legs, failures=failed_legs)
            searched = rs.searched(args, words, capped=False, source="sharepoint")
            return self._apply_subleg_gaps(
                {"documents": documents, "searched": searched, "gaps": [],
                 "completeness": {"complete": True, "truncated": False,
                                  "returned": len(documents), "next_cursor": None}},
                "sharepoint", timed_out_legs, failed_legs)

        # the labels holding the words, by the label index, as handles in the hits' order
        # (``rs.candidates_sql``); the hits are read through the reader's door among them.
        # Every match was a candidate, or the page filled from the first ones (any later
        # match orders after them): the same hits as reading every label through the door;
        # else that whole read (the cost guard may refuse it: a gap, as before)
        cap = rs.candidates(off, limit + 1)
        handles = self._label_candidates(conn, words, bound, cap, dated)
        rows = None
        if handles is not None:
            rows = read(rs.search_sql(len(words), among=True, **dated),
                        {**bound, "hs": handles})
            if len(handles) >= cap and len(rows) <= limit:
                rows = None
        if rows is None:
            rows = read(rs.search_sql(len(words), **dated), bound)
        more = len(rows) > limit
        capped = more and off + limit > rs.MAX_OFFSET
        rows = rows[:limit]
        documents, searched = rs.hits(rows), rs.searched(args, words, capped=capped)
        widened_notes: list[str] = []
        if not off and not more and len(rows) < min(limit, WIDEN_BELOW):
            # few labels hold every word: the labels holding every word by its stem
            # ("calibrating" for "calibration"), then those spelled close to the query
            # ("Coop" for "Co-operatives"), read through the same door
            room = min(MEANING_EXTRA, limit - len(rows))
            stemmed = self._records_stemmed(conn, bound, dated, {r[0] for r in rows},
                                            room, read, timeouts=timed_out_legs,
                                            failures=failed_legs)
            for hit in rs.hits(stemmed):
                hit["match"] = "every word, by its stem"
                documents.append(hit)
            # a word naming a record by number ("purchase order 5626" for "PO#5626"): the
            # labels holding every such word, through the same door
            seen = {r[0] for r in rows} | {r[0] for r in stemmed}
            idents = rs.numbers(words)
            numbered = []
            if idents and len(idents) < len(words) and room > len(stemmed):
                nb = rs.params(idents, str(args.get("query")), since=since, until=until,
                               k=rs.CLOSE_CAP, off=0)
                nb.update({f"r{i}": rs.whole(w) for i, w in enumerate(idents)})
                hs = self._label_candidates(conn, idents, nb, rs.CLOSE_CAP, dated,
                                            whole=True)
                if hs:
                    numbered = rs.by_number(
                        [r for r in read(rs.search_sql(len(idents), among=True, **dated),
                                         {**nb, "hs": hs}) if r[0] not in seen],
                        idents, words)[:room - len(stemmed)]
            for hit in rs.hits(numbered):
                hit["match"] = "every number in the query"
                documents.append(hit)
            seen |= {r[0] for r in numbered}
            # words naming a record type ("assembly orders for tubes"): that type's
            # records whose label holds the other words by their stem, same door
            typed = self._records_typed(conn, bound, dated, words, seen,
                                        room - len(stemmed) - len(numbered), read,
                                        timeouts=timed_out_legs, failures=failed_legs)
            for hit in rs.hits(typed):
                hit["match"] = "every other word, in a record of the type the query names"
                documents.append(hit)
            seen |= {r[0] for r in typed}
            near = self._records_close(conn, bound, dated, seen,
                                       room - len(stemmed) - len(numbered) - len(typed),
                                       read, timeouts=timed_out_legs, failures=failed_legs)
            for hit in rs.hits(near):
                hit["match"] = "close in spelling"
                documents.append(hit)
            widened_notes += (["also records whose name holds every word by its stem"]
                              if stemmed else []) + (
                ["also records whose name holds every number in the query"]
                if numbered else []) + (
                ["also records of the type the query names whose name holds its other "
                 "words"] if typed else []) + (
                ["also records whose name is spelled close to the query"] if near else [])
        if not off and moment is None:
            # Also surface non-ERP full-text chunks (MC tasks, Planner/record text, SharePoint
            # list items, meetings, Portal/BC text, map_stage docs) from ``search.chunks``,
            # strictly re-gated through the reader's guarded Door/comms views.
            seen_all = {h["citation"] for h in documents}
            chunk_room = max(0, min(max(limit - len(documents), rs.CHUNK_EXTRA),
                                    HITS_MAX - len(documents)))
            chunk_docs = self._records_chunks(
                conn, scope, actor, bound, words, dated, seen_all, chunk_room, read,
                kinds=chunk_kinds, timeouts=timed_out_legs, failures=failed_legs)
            if chunk_docs:
                documents.extend(chunk_docs)
                widened_notes.append(
                    "also records and meetings matching in full text (descriptions, "
                    "comments, SharePoint lists, tasks, and notes)")
        elsewhere, named = None, []
        if not off and moment is None:
            # what recorded meetings settled (``operating.pg.meeting_notes``): the items this
            # reader may read first, and only a count of the meetings they may not open
            notes, elsewhere, named = self._meeting_notes(conn, scope, actor,
                                                          str(args.get("query")),
                                                   timeouts=timed_out_legs,
                                                   failures=failed_legs)
            if notes:
                documents.extend(notes)
                widened_notes.append("also what recorded meetings you may read settled")
        if widened_notes:
            searched["widened"] = "; ".join(widened_notes)
        out = {"documents": documents, "searched": searched, "gaps": [],
               "completeness": {"complete": not more, "truncated": more,
                                "returned": len(rows),
                                "next_cursor": f"r1:{off + limit}" if more and
                                not capped else None}}
        if elsewhere:
            out["meetings_elsewhere"] = elsewhere
            if named:
                out["meetings_elsewhere_organizers"] = named
        if more:
            out["completeness"]["reason"] = "depth_cap" if capped else "page_cap"
        return self._apply_subleg_gaps(out, "records", timed_out_legs, failed_legs)

    def _meeting_notes(self, conn: Any, scope: Any, actor: Any, query: str, *,
                       timeouts: list[str], failures: list[str]
                       ) -> tuple[list[dict[str, Any]], int, list[str]]:
        """Every meeting item (``meeting_notes``) matching ``query`` that this reader may
        read, through the guarded view with the reader's communications settings (the
        transcript's door: provenance decides), newest meeting first, as hits citing the
        transcript; and how many meetings the reader may NOT open hold a match
        (``meeting_notes.elsewhere_sql``: a number only, never an hr/pii-marked meeting, 0
        for a full reader), with their organizers' names only when the one switch
        ``meeting_notes.POINTER_NAMES_ENV`` is on (default off). Not served here: none and 0.
        A failure: none, said in ``failures`` (the other hits stand)."""
        from operating import meeting_audience
        from operating.pg import meeting_notes as mn
        guarded = sql_views.guarded_schema()
        settings = self._comms_settings(scope, actor)
        cols = ("kind, text, quote, owner_name, owner_basis, due, status, meeting, "
                "meeting_date, handle, at")

        def work(pg: Any) -> Any:
            if pg.execute("SELECT to_regclass(%s)", (f"{guarded}.{mn.VIEW}",)
                          ).fetchone()[0] is None:
                return [], 0, []
            near = self._meeting_query_vector(query, failures)
            rows = [(*r, "every word, in what a meeting settled") for r in pg.execute(
                f"SELECT {cols} FROM {guarded}.{mn.VIEW} WHERE words @@ "
                "websearch_to_tsquery('english', %(q)s) ORDER BY meeting_start DESC, kind",
                {"q": query}).fetchall()]
            if near is not None:
                # items the words did not find, nearest in meaning first: as many as the
                # other legs add by meaning (``MEANING_EXTRA``); the vector type and its
                # operator named by their schema (the statement's path is the views')
                rows += [(*r, "close in meaning, in what a meeting settled") for r in pg.execute(
                    f"SELECT {cols} FROM {guarded}.{mn.VIEW} WHERE NOT (words @@ "
                    "websearch_to_tsquery('english', %(q)s)) AND embed_model = %(m)s AND "
                    "embedding IS NOT NULL ORDER BY embedding OPERATOR(public.<=>) "
                    "%(v)s::public.halfvec LIMIT %(k)s",
                    {"q": query, "m": near[0], "v": near[1], "k": MEANING_EXTRA}).fetchall()]
            # every other item of each meeting found (No limit on what the model
            # reads): a meeting that matched is given whole, through the same view
            found = list(dict.fromkeys(r[9] for r in rows))
            if found:
                have = {(r[9], r[0], r[1], r[10]) for r in rows}
                rows += [(*r, "the rest of a meeting that matched") for r in pg.execute(
                    f"SELECT {cols} FROM {guarded}.{mn.VIEW} WHERE handle = ANY(%(h)s) "
                    "ORDER BY meeting_start DESC, kind", {"h": found}).fetchall()
                    if (r[9], r[0], r[1], r[10]) not in have]
            # no pointer while staff read no meeting (the one switch, off by default)
            hidden = pg.execute(mn.elsewhere_sql(guarded, bv.SCHEMA), {"q": query}
                                ).fetchone()[0] if meeting_audience.attendees_read() else 0
            who = [r[0] for r in pg.execute(mn.elsewhere_organizers_sql(guarded, bv.SCHEMA),
                                            {"q": query}).fetchall()] \
                if hidden and mn.pointer_names_on() else []
            return rows, int(hidden or 0), who
        try:
            rows, hidden, who = self._comms_scoped(conn, settings, work, actor)
        except ToolError as exc:
            (timeouts if exc.code == "timeout" else failures).append("meetings")
            return [], 0, []
        except Exception as exc:  # noqa: BLE001 - said as a failed sub-leg, logged
            logging.getLogger("operating.ontology_tools_sql").warning(json.dumps(
                {"meeting_notes_failed": type(exc).__name__}))
            failures.append("meetings")
            return [], 0, []
        # one hit per meeting, every matching item in it: each item cites the transcript's
        # own handle (plx.open reads it; a fragment is no handle) and plx.search keeps one
        # hit per citation (``ontology_tools_search._merged``), so a hit per item reached
        # the model as one item of the meeting (12-16: 1 of 17 for the owner)
        hits: list[dict[str, Any]] = []
        by_handle: dict[str, dict[str, Any]] = {}
        for kind, text, quote, owner, basis, due, status, meeting, day, handle, at, how \
                in rows:
            said = text + (f' ("{quote}")' if quote else "") + (
                f" Owner: {owner} ({basis})." if owner else
                " Owner: unassigned." if kind == "action" else "") + (
                f" Due {due}." if due else "") + (f" Status: {status}." if status else "") + (
                f" Said at {at.partition('=')[2]} in the transcript." if at else "")
            hit = by_handle.get(handle)
            if hit is None:
                hit = by_handle[handle] = {
                    "citation": handle, "kind": "record",
                    "title": {"untrusted_text": f"Meeting notes: {meeting}"},
                    "date": day.isoformat() if day else None, "lines": [], "matches": []}
                hits.append(hit)
            hit["lines"].append(f"{kind.capitalize()}: {said}")
            if how not in hit["matches"]:
                hit["matches"].append(how)
        for hit in hits:
            hit["snippet"] = {"untrusted_text": "\n".join(hit.pop("lines"))}
            hit["match"] = "; ".join(hit.pop("matches"))
        if who:   # the switch is on (``meeting_notes.POINTER_NAMES_ENV``): organizers named
            from operating import meeting_audience
            from integrations.capture_org import current_rows
            names = {oid: row.get("display_name") for oid, row in
                     current_rows(meeting_audience.org_db()).items()}
            return hits, hidden, sorted({names[o] for o in who if names.get(o)})
        return hits, hidden, []

    @staticmethod
    def _meeting_embedder() -> Any:
        """The search's own query embedder (``operating.search.models.default_embedder``),
        the one the meeting items were embedded with; None when none is available."""
        from operating.search.models import default_embedder
        return default_embedder()

    def _meeting_query_vector(self, query: str, failures: list[str]
                              ) -> tuple[str, str] | None:
        """(the embedder's model, the question's vector) for the meaning match of meeting
        items; None (said in ``failures``: the word match alone) when it cannot be had."""
        from operating.pg import meeting_notes as mn
        embedder = self._meeting_embedder()
        try:
            model = embedder.model if embedder is not None else None
            vec = embedder.embed([query])[0] if model else None
        except Exception as exc:  # noqa: BLE001 - the word match stands, said
            logging.getLogger("operating.ontology_tools_sql").warning(json.dumps(
                {"meeting_meaning_failed": type(exc).__name__}))
            vec = None
        if vec is None:
            failures.append("meetings_meaning")
            return None
        return model, mn._vector(vec)

    def _typed_label_candidates(self, conn: Any, words: Sequence[str], bound: Mapping[str, Any],
                                types: Sequence[str], cap: int, dated: Mapping[str, bool],
                                *, timeouts: list[str] | None = None,
                                failures: list[str] | None = None) -> list[str]:
        """Label-indexed candidate handles restricted to ``types`` (e.g., SharePoint Lists)."""
        import psycopg
        from operating.pg import records_search as rs
        positions = rs.indexed(words)
        if not positions or not types:
            return []
        sql = rs.typed_label_candidates_sql(positions, biz=bv.SCHEMA, **dated)
        ms = _step_ms(RECORDS_SUBLEG_MS) or SP_MIN_MS   # inside the records leg's deadline
        try:
            with _lent(conn) as pg:
                kept = (pg.isolation_level, pg.read_only)
                try:
                    pg.read_only = True
                    with pg.transaction():
                        pg.execute("SELECT set_config('statement_timeout', %s, true), "
                                   "set_config('search_path', 'pg_catalog', true)", (str(runaway.cap_ms(ms)),))
                        return [r[0] for r in pg.execute(
                            sql, {**bound, "types": list(types), "cap": cap})]
                finally:
                    if not pg.closed and pg.info.transaction_status == 0:
                        pg.isolation_level, pg.read_only = kept
        except rs.SearchInputError:
            return []
        except (psycopg.Error, ToolError) as exc:
            self._classify_subleg_error(exc, "typed_label", timeouts, failures)
            return []

    def _records_chunks(self, conn: Any, scope: Any, actor: Any, bound: Mapping[str, Any],
                        words: Sequence[str], dated: Mapping[str, bool], seen: set[str],
                        room: int, read: Any, *, kinds: Sequence[str],
                        timeouts: list[str] | None = None,
                        failures: list[str] | None = None) -> list[dict[str, Any]]:
        """Retrieve lexical candidates from ``search.chunks`` for ``kinds`` (bounded with
        ``RECORDS_SUBLEG_MS`` statement_timeout and LIMIT ``rs.CHUNK_CAP``), then strictly
        re-gate EVERY candidate back through the reader's guarded view (``records`` via Door,
        ``meetings`` / ``attachments`` / ``sharepoint_files`` via guarded comms views + item gate).
        Never returns raw ``search.chunks`` rows without passing the reader's Door."""
        import psycopg
        from operating.pg import records_search as rs
        query = str(bound.get("q") or "").strip()
        if room <= 0 or not query or not kinds:
            return []
        ms = _step_ms(RECORDS_SUBLEG_MS) or SP_MIN_MS   # inside the records leg's deadline
        try:
            with _lent(conn) as pg:
                kept = (pg.isolation_level, pg.read_only)
                try:
                    pg.read_only = True
                    with pg.transaction():
                        pg.execute("SELECT set_config('statement_timeout', %s, true), "
                                   "set_config('search_path', 'pg_catalog', true)", (str(runaway.cap_ms(ms)),))
                        if pg.execute("SELECT to_regclass('search.chunks')").fetchone()[0] is None:
                            return []
                        raw = pg.execute(
                            rs.chunk_candidates_sql(**dated),
                            {"kinds": list(kinds), "q": query, "cap": rs.CHUNK_CAP,
                             "since": bound.get("since"), "until": bound.get("until")},
                        ).fetchall()
                finally:
                    if not pg.closed and pg.info.transaction_status == 0:
                        pg.isolation_level, pg.read_only = kept
        except (psycopg.Error, ToolError) as exc:
            self._classify_subleg_error(exc, "chunks", timeouts, failures)
            return []
        if not raw:
            return []

        rec_ids: list[str] = []
        rec_meta: dict[str, dict[str, Any]] = {}
        meeting_handles: list[str] = []
        meeting_meta: dict[str, dict[str, Any]] = {}
        att_oids: list[str] = []
        att_meta: dict[str, dict[str, Any]] = {}
        sp_oids: list[str] = []
        sp_meta: dict[str, dict[str, Any]] = {}

        for oid, kind, src_handle, title, occurred_at, body in raw:
            if not isinstance(oid, str) or not oid:
                continue
            meta = {"kind": kind, "title": title, "body": body, "occurred_at": occurred_at}
            if kind == "meeting" and isinstance(src_handle, str) and src_handle.startswith(
                    "calendar-event://"):
                if src_handle not in meeting_meta:
                    meeting_meta[src_handle] = meta
                    meeting_handles.append(src_handle)
            elif kind == "map_stage" and oid.startswith("Attachment:"):
                if oid not in att_meta:
                    att_meta[oid] = meta
                    att_oids.append(oid)
            elif kind == "map_stage" and oid.startswith("SharePointFile:"):
                if oid not in sp_meta:
                    sp_meta[oid] = meta
                    sp_oids.append(oid)
            else:
                if oid not in rec_meta:
                    rec_meta[oid] = meta
                    rec_ids.append(oid)

        out: list[dict[str, Any]] = []
        taken = set(seen)

        # 1. Generic records (mc_task, list_item, record_text, portal_text, bc_text, etc.)
        #    gated strictly through biz_sql.records via the reader's Door.
        if rec_ids and len(out) < room:
            try:
                rec_rows = read(rs.among_ids_sql(**dated, with_withheld=True),
                                {**bound, "ids": rec_ids, "k": room + len(taken)})
            except ToolError as exc:
                if exc.code == "sql_error":
                    try:
                        rec_rows = read(rs.among_ids_sql(**dated, with_withheld=False),
                                        {**bound, "ids": rec_ids, "k": room + len(taken)})
                    except ToolError as fallback_exc:
                        if fallback_exc.code not in ("not_ready", "not_served"):
                            self._classify_subleg_error(
                                fallback_exc, "chunks:records", timeouts, failures)
                        rec_rows = []
                else:
                    if exc.code not in ("not_ready", "not_served"):
                        self._classify_subleg_error(exc, "chunks:records", timeouts, failures)
                    rec_rows = []
            for hit in rs.chunk_hits(rec_rows, rec_meta, words):
                if hit["citation"] not in taken:
                    taken.add(hit["citation"])
                    out.append(hit)
                    if len(out) >= room:
                        return out

        guarded = sql_views.guarded_schema()
        comms_settings: dict[str, str] | None = None

        def get_comms_settings() -> dict[str, str]:
            nonlocal comms_settings
            if comms_settings is None:
                comms_settings = self._comms_settings(scope, actor)
            return comms_settings

        # 2. Calendar meetings gated strictly through guarded.meetings (comms Door: enforces
        #    calendar audience, people exclusion, hidden docs, and ai_ok for ALL staff).
        if meeting_handles and len(out) < room:
            def read_meetings(pg: Any) -> list[Any]:
                _limit_records(pg)
                rel = copies_rel(pg, guarded, "meetings")
                if pg.execute("SELECT to_regclass(%s)", (rel,)).fetchone()[0] is None:
                    return []
                return pg.execute(
                    rs.meetings_by_handles_sql(guarded, **dated, rel=rel),
                    {**bound, "hs": meeting_handles, "k": room - len(out) + len(taken)},
                ).fetchall()
            try:
                m_rows = self._comms_scoped(conn, get_comms_settings(), read_meetings, actor)
            except ToolError as exc:
                if exc.code not in ("not_ready", "not_served"):
                    self._classify_subleg_error(exc, "chunks:meetings", timeouts, failures)
                m_rows = []
            for hit in rs.meeting_hits(m_rows, meeting_meta, words):
                if hit["citation"] not in taken:
                    taken.add(hit["citation"])
                    out.append(hit)
                    if len(out) >= room:
                        return out

        # 3. map_stage Attachments gated strictly through guarded.attachments + parent
        #    guarded.emails (biz.attachments.seen_at is NULL, so parent email's received_at
        #    and received_date drive both date filtering and hit dates) and dm_types parity.
        if att_oids and len(out) < room and not self._attachments_blocked_by_marks(actor, scope):
            def read_atts(pg: Any) -> list[Any]:
                _limit_records(pg)
                if pg.execute("SELECT to_regclass(%s)", (f"{guarded}.attachments",)).fetchone()[0] is None:
                    return []
                mail = copies_rel(pg, guarded, "emails")
                if pg.execute("SELECT to_regclass(%s)", (mail,)).fetchone()[0] is None:
                    return []
                where = ["ba.object_ids[1] = ANY(%(ids)s::text[])"]
                if dated["since"]:
                    where.append("pe.received_date >= %(since)s::date")
                if dated["until"]:
                    where.append("pe.received_date <= %(until)s::date")
                return pg.execute(
                    f"SELECT ga.handle, ga.name, COALESCE(ga.seen_at, pe.received_at), "
                    f"ba.object_ids[1] "
                    f"FROM {bv.SCHEMA}.attachments ba "
                    f"JOIN {guarded}.attachments ga ON ga.handle = ba.handle "
                    f"JOIN {mail} pe ON pe.handle = split_part(ga.handle, '#attachment=', 1) "
                    f"WHERE " + " AND ".join(where) + " LIMIT %(k)s",
                    {**bound, "ids": att_oids, "k": room - len(out) + len(taken)},
                ).fetchall()
            try:
                a_rows = self._comms_scoped(conn, get_comms_settings(), read_atts, actor)
            except ToolError as exc:
                if exc.code not in ("not_ready", "not_served"):
                    self._classify_subleg_error(exc, "chunks:attachments", timeouts, failures)
                a_rows = []
            for handle, name, seen_at, oid in a_rows:
                if handle in taken:
                    continue
                taken.add(handle)
                meta = att_meta.get(oid) or {}
                date_str = None
                if hasattr(seen_at, "isoformat"):
                    at = seen_at if seen_at.tzinfo else seen_at.replace(tzinfo=dt.timezone.utc)
                    date_str = at.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                out.append({
                    "citation": handle,
                    "kind": "attachment",
                    "title": rs._text(name or meta.get("title") or handle, handle),
                    "date": date_str,
                    "snippet": rs.chunk_snippet(meta.get("body"), words, name or "Mail attachment",
                                                citation=handle),
                    "match": rs.CHUNK_MATCH_LABEL["map_stage"],
                })
                if len(out) >= room:
                    return out

        # 4. map_stage SharePointFiles gated strictly through guarded.sharepoint_files + item_gate.
        if sp_oids and len(out) < room and self._files_reader(actor):
            from operating.pg import business_comms as bc
            sp_settings = {**get_comms_settings(), bc.FILES_SETTING: bc.FILES_SEARCH}

            def read_sp(pg: Any) -> list[Any]:
                _limit_records(pg)
                if pg.execute("SELECT to_regclass(%s)", (f"{guarded}.sharepoint_files",)).fetchone()[0] is None:
                    return []
                where = ["bf.object_ids[1] = ANY(%(ids)s::text[])", "bf.ai_ok"]
                if dated["since"]:
                    where.append("gf.modified_date >= %(since)s::date")
                if dated["until"]:
                    where.append("gf.modified_date <= %(until)s::date")
                return pg.execute(
                    f"SELECT gf.handle, coalesce(nullif(btrim(gf.path), ''), gf.name), "
                    f"gf.modified_at, bf.object_ids[1] "
                    f"FROM {bv.SCHEMA}.sharepoint_files bf "
                    f"JOIN {guarded}.sharepoint_files gf ON gf.handle = bf.handle "
                    f"WHERE " + " AND ".join(where) + " LIMIT %(k)s",
                    {**bound, "ids": sp_oids, "k": 2 * (room - len(out)) + len(taken)},
                ).fetchall()
            try:
                sf_rows = self._comms_scoped(conn, sp_settings, read_sp, actor)
            except ToolError as exc:
                if exc.code not in ("not_ready", "not_served"):
                    self._classify_subleg_error(
                        exc, "chunks:sharepoint_files", timeouts, failures)
                sf_rows = []
            for handle, title_name, mod_at, oid in sf_rows:
                if handle in taken or not self.base._item_allowed(actor, handle):
                    continue
                taken.add(handle)
                meta = sp_meta.get(oid) or {}
                date_str = None
                if hasattr(mod_at, "isoformat"):
                    at = mod_at if mod_at.tzinfo else mod_at.replace(tzinfo=dt.timezone.utc)
                    date_str = at.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                out.append({
                    "citation": handle,
                    "kind": "sharepoint_file",
                    "title": rs._text(title_name or meta.get("title") or handle, handle),
                    "date": date_str,
                    "snippet": rs.chunk_snippet(meta.get("body"), words,
                                                title_name or "SharePoint file", citation=handle),
                    "match": rs.CHUNK_MATCH_LABEL["map_stage"],
                })
                if len(out) >= room:
                    return out

        return out

    def _records_stemmed(self, conn: Any, bound: Mapping[str, Any],
                         dated: Mapping[str, bool], seen: set, room: int, read: Any, *,
                         timeouts: list[str] | None = None,
                         failures: list[str] | None = None) -> list[Any]:
        """Up to ``room`` rows of the reader's guarded ``records`` (``read``: the door's
        own statement) whose label holds every word of the query by its English stem,
        none in ``seen``: the store names the candidates (``rs.stem_candidates_sql``, a
        read-only transaction of its own, ), the door reads the
        rows. None when no stem is long enough for the label index or the candidate read
        failed or ran out of time."""
        import psycopg
        from operating.pg import records_search as rs
        query = str(bound.get("q") or "")
        if room <= 0 or not query:
            return []
        ms = _step_ms(RECORDS_SUBLEG_MS) or SP_MIN_MS   # inside the records leg's deadline
        try:
            with _lent(conn) as pg:
                kept = (pg.isolation_level, pg.read_only)
                try:
                    pg.read_only = True
                    with pg.transaction():
                        pg.execute("SELECT set_config('statement_timeout', %s, true), "
                                   "set_config('search_path', 'pg_catalog', true)", (str(runaway.cap_ms(ms)),))
                        stq = pg.execute("SELECT plainto_tsquery('english'::regconfig, %s)"
                                         "::text", (query,)).fetchone()[0]
                        pats = rs.stems(stq)
                        handles = [r[0] for r in pg.execute(rs.stem_candidates_sql(
                            len(pats), biz=bv.SCHEMA, **dated), {
                                **bound, "stq": stq, "cap": rs.CLOSE_CAP,
                                **{f"s{i}": x for i, x in enumerate(pats)}})] if pats else []
                finally:
                    if not pg.closed and pg.info.transaction_status == 0:
                        pg.isolation_level, pg.read_only = kept
        except rs.SearchInputError:
            return []
        except (psycopg.Error, ToolError) as exc:
            self._classify_subleg_error(exc, "stem", timeouts, failures)
            return []
        handles = [h for h in handles if h not in seen]
        if not handles:
            return []
        rows = read(rs.among_sql(**dated), {**bound, "hs": handles, "k": room})
        return [r for r in rows if r[0] not in seen][:room]

    def _records_typed(self, conn: Any, bound: Mapping[str, Any], dated: Mapping[str, bool],
                       words: Sequence[str], seen: set, room: int, read: Any, *,
                       timeouts: list[str] | None = None,
                       failures: list[str] | None = None) -> list[Any]:
        """Up to ``room`` rows of the reader's guarded ``records`` (``read``: the door's
        own statement) of a type the query names by its plain name's stems
        (``record_types.name``, ``rs.named_types``) whose label holds the query's other
        words by their stem, none in ``seen``: the store names the candidates (a read-only
        transaction of its own, ), the door reads the rows."""
        import psycopg
        from operating.pg import records_search as rs
        if room <= 0 or not words:
            return []
        ms = _step_ms(RECORDS_SUBLEG_MS) or SP_MIN_MS   # inside the records leg's deadline
        handles: list[str] = []
        try:
            with _lent(conn) as pg:
                kept = (pg.isolation_level, pg.read_only)
                try:
                    pg.read_only = True
                    with pg.transaction():
                        pg.execute("SELECT set_config('statement_timeout', %s, true), "
                                   "set_config('search_path', 'pg_catalog', true)", (str(runaway.cap_ms(ms)),))
                        word_stems = {w: rs.lexemes(t) for w, t in pg.execute(
                            "SELECT w, plainto_tsquery('english'::regconfig, w)::text "
                            "FROM unnest(%s::text[]) w", (list(dict.fromkeys(words)),))}
                        type_stems = [(t, rs.lexemes(n)) for t, n in pg.execute(
                            "SELECT type, plainto_tsquery('english'::regconfig, "
                            f"coalesce(name, ''))::text FROM {bv.SCHEMA}.record_types")]
                        for types, rest in rs.named_types(type_stems, word_stems):
                            stq = pg.execute("SELECT plainto_tsquery('english'::regconfig, "
                                             "%s)::text", (" ".join(rest),)).fetchone()[0]
                            pats = rs.stems(stq)
                            if not pats:
                                continue
                            handles += [r[0] for r in pg.execute(rs.stem_candidates_sql(
                                len(pats), biz=bv.SCHEMA, typed=True, **dated), {
                                    **bound, "stq": stq, "cap": rs.CLOSE_CAP,
                                    "types": types,
                                    **{f"s{i}": x for i, x in enumerate(pats)}})]
                finally:
                    if not pg.closed and pg.info.transaction_status == 0:
                        pg.isolation_level, pg.read_only = kept
        except rs.SearchInputError:
            return []
        except (psycopg.Error, ToolError) as exc:
            self._classify_subleg_error(exc, "typed", timeouts, failures)
            return []
        handles = [h for h in dict.fromkeys(handles) if h not in seen]
        if not handles:
            return []
        rows = read(rs.among_sql(**dated), {**bound, "hs": handles, "k": room})
        return [r for r in rows if r[0] not in seen][:room]

    def _records_close(self, conn: Any, bound: Mapping[str, Any], dated: Mapping[str, bool],
                       seen: set, room: int, read: Any, *,
                       timeouts: list[str] | None = None,
                       failures: list[str] | None = None) -> list[Any]:
        """Up to ``room`` rows of the reader's guarded ``records`` (``read``: the door's
        own statement) whose label is spelled close to the query, closest first, none in
        ``seen``: the store names the candidates by the label's trigram index
        (``rs.close_candidates_sql``, a read-only transaction of its own, at most
        the label index), the door reads the rows. None when the query is too short or the
        candidate read failed or ran out of time, or pg_trgm is not installed."""
        import psycopg
        from operating.pg import records_search as rs
        query = str(bound.get("q") or "")
        if room <= 0 or sum(ch.isalnum() for ch in query) < rs.CLOSE_MIN_LETTERS:
            return []
        ms = _step_ms(RECORDS_SUBLEG_MS) or SP_MIN_MS   # inside the records leg's deadline
        try:
            with _lent(conn) as pg:
                kept = (pg.isolation_level, pg.read_only)
                try:
                    pg.read_only = True
                    with pg.transaction():
                        pg.execute("SELECT set_config('statement_timeout', %s, true), "
                                   "set_config('search_path', 'pg_catalog', true), "
                                   "set_config('pg_trgm.similarity_threshold', %s, true)",
                                   (str(ms), str(rs.CLOSE_SIMILARITY)))
                        trgm = pg.execute("SELECT extnamespace::regnamespace::text FROM "
                                          "pg_extension WHERE extname = 'pg_trgm'").fetchone()
                        handles = [r[0] for r in pg.execute(rs.close_candidates_sql(
                            biz=bv.SCHEMA, trgm=trgm[0], **dated),
                            {**bound, "cap": rs.CLOSE_CAP})] if trgm else []
                finally:
                    if not pg.closed and pg.info.transaction_status == 0:
                        pg.isolation_level, pg.read_only = kept
        except (psycopg.Error, ToolError) as exc:
            self._classify_subleg_error(exc, "close", timeouts, failures)
            return []
        handles = [h for h in handles if h not in seen]
        if not handles:
            return []
        rows = read(rs.among_sql(**dated), {**bound, "hs": handles, "k": room})
        return [r for r in rows if r[0] not in seen][:room]

    def _label_candidates(self, conn: Any, words: Sequence[str], bound: Mapping[str, Any],
                          cap: int, dated: Mapping[str, bool], whole: bool = False
                          ) -> "list[str] | None":
        """``records_search``'s candidates (``rs.candidates_sql``): the store's own read of
        its records table (as the comms search reads its text index), in a read-only
        transaction of its own, ; never returned to the caller.
        None: no word the label index finds, or the read failed or ran out of time (the
        search then reads every label through the door, as before)."""
        import psycopg
        from operating.pg import records_search as rs
        positions = rs.indexed(words)
        if not positions:
            return None
        sql = rs.candidates_sql(positions, biz=bv.SCHEMA, whole=whole, **dated)
        ms = _step_ms(RECORDS_SUBLEG_MS) or SP_MIN_MS   # inside the records leg's deadline
        try:
            with _lent(conn) as pg:
                kept = (pg.isolation_level, pg.read_only)
                try:
                    pg.read_only = True
                    with pg.transaction():
                        pg.execute("SELECT set_config('statement_timeout', %s, true), "
                                   "set_config('search_path', 'pg_catalog', true)", (str(runaway.cap_ms(ms)),))
                        return [r[0] for r in pg.execute(sql, {**bound, "cap": cap})]
                finally:
                    if not pg.closed and pg.info.transaction_status == 0:
                        pg.isolation_level, pg.read_only = kept
        except (psycopg.Error, ToolError) as e:
            import logging
            logging.getLogger(__name__).warning(
                "label candidates unavailable, reading every label: %s", (str(e).splitlines() or [""])[0])
            return None

    def _label_handles(self, conn: Any, pattern: str, type_: Optional[str] = None
                       ) -> "list[str] | None":
        """The handles of every record whose label matches the ILIKE ``pattern`` (and of
        ``type_``), read from the store's own records table by its label index
        (``_store_handles``): the chain read then reads those records through the reader's
        door by handle (12-02: a record card's start read 30-41 s of its 34-44 s scanning
        every record through the door; 0.2 s by the index)."""
        sql = (f"SELECT DISTINCT r.handle FROM {bv.SCHEMA}.records r WHERE r.label ILIKE %(p)s "
               + ("AND r.type = %(t)s " if type_ else "") + "AND r.handle IS NOT NULL")
        return self._store_handles(conn, sql, {"p": pattern, "t": type_})

    def _store_handles(self, conn: Any, sql: str, params: Mapping[str, Any]
                       ) -> "list[str] | None":
        """The first column of ``sql`` read from the store's own tables (as the comms and
        records searches read their indexes), in a read-only transaction of its own, never
        returned to the caller: candidates a statement then reads THROUGH the reader's door
        by handle. Why: a guarded view is a security barrier and ILIKE is not leakproof, so
        a text match through it is never pushed to an index and scans every row. Every match
        is read (no cap). None: the read failed (logged; the caller then reads through the
        door alone, as before)."""
        import psycopg
        try:
            with _lent(conn) as pg:
                kept = (pg.isolation_level, pg.read_only)
                try:
                    pg.read_only = True
                    with pg.transaction():
                        pg.execute(f"SELECT set_config('statement_timeout', "
                                   f"'{runaway.cap_ms(0)}', true), "
                                   "set_config('search_path', 'pg_catalog', true)")
                        # no parameters: the statement is sent as written (psycopg reads
                        # every % of a statement given parameters as a placeholder, so a
                        # match's own '%word%' failed and every names call read through the
                        # door alone, 12-02)
                        return [r[0] for r in pg.execute(sql, params or None)]
                finally:
                    if not pg.closed and pg.info.transaction_status == 0:
                        pg.isolation_level, pg.read_only = kept
        except (psycopg.Error, ToolError) as e:
            import logging
            logging.getLogger(__name__).warning(
                "store candidates unavailable, reading through the door alone: %s",
                (str(e).splitlines() or [""])[0])
            return None

    # ------------------------------------------------------------------ query

    def _read(self, conn: Any, scope: Any, sql: str, actor: Any, raw: bool = False,
              lineage: bool = False) -> dict[str, Any]:
        """One checked statement read as ``actor`` through the door (the one read of
        ``plx.sql``: ``_query`` shows it, ``chain`` walks with it): its columns, every row,
        the profile, the sources and what the reader's door withheld. ``lineage``: also what
        the read really read (``read_lineage``: the relations its transaction opened, and
        whether all are the company's own records), under ``read_lineage`` (the main read
        only)."""
        known = set(bv.VIEWS) | set(GENERIC) | set(COMMS_DERIVED) | set(_SNAPSHOT_VIEWS) \
            | set(sql_views.RAW)
        referenced = _referenced_views(sql, known)
        # the raw relations (records, links, the type catalog, the build stamps) are read
        # like any view (migration 0118: the reader's grant and the door decide, owner 12-08)
        base_views = [v for v in referenced if v in bv.VIEWS]
        derived = [v for v in referenced if v in COMMS_DERIVED]
        # the communications views read their own settings beside the door's: only when
        # the statement names one or a view over them (unset, they show nothing: fail
        # closed)
        extra = self._comms_settings(scope, actor) \
            if derived or any(bv.VIEWS[v].fill for v in base_views) else None
        sp_touched = "sharepoint_files" in base_views or "teams_message_files" in derived
        sp_full = self._files_reader(actor) if sp_touched else False
        if extra is not None and sp_touched and sp_full:
            from operating.pg import business_comms as bc
            extra = {**extra, bc.FILES_SETTING: bc.FILES_FULL}   # a full reader: the door alone
        sp_sql_gated = bool(sp_touched and not sp_full)
        # the source systems' copies the statement names: their door settings beside the
        # views' (``raw_sources``); a relation this reader may not read is refused by name
        raw_set, raw_masked, allowed_sources = self._raw_settings(conn, sql, actor) \
            if raw_sources.named_any(sql) else ({}, {}, {})
        if raw_set:
            extra = {**(extra or {}), **raw_set}
        # the Ask's read of one source table's rows with their _key: the files linked to the
        # rows it returns are counted through the reader's door (``_linked_rows``), so the
        # comms views' settings are set for it too (only then: megabytes for staff)
        docs_rel = None
        # the Ask's statements only: an internal read of the repository's own (``raw``: the
        # chain's hop reads name _key) counts no files
        if linked_documents_on() and not raw and len(set(allowed_sources.values())) == 1 \
                and "_key" in sql.lower():
            only = next(iter(allowed_sources.values()))
            docs_rel = only if only in raw_sources.linked_tables() else None
        docs_sp = False
        if docs_rel is not None:
            extra = {**self._comms_settings(scope, actor), **(extra or {})}
            docs_sp = self._files_reader(actor)
            if docs_sp:
                from operating.pg import business_comms as bc
                extra = {**extra, bc.FILES_SETTING: bc.FILES_FULL}
        # every source table it reads whose rows files name: what the map says of them (no
        # count), and for the one table a read's _key rows are of, the count of those rows
        docs_said = {n: line for n in sorted(set(allowed_sources.values()))
                     if linked_documents_on()
                     and (line := raw_sources.linked_documents_line(n, keyed=False))}
        found_docs: dict[str, Any] = {}
        # Every referenced view (curated, comms, generic, comms-derived, and snapshots) is
        # recorded in ``views`` so answer cache watermarks, scope lines, and column meanings
        # cover all of them accurately.
        views = sorted(referenced)
        full = self._full(actor)
        door = Door(reader_grant(scope, full=full))
        # THE owner's statement naming a business schema itself reads as the full reader's
        # role (migration 0121); every other statement as the AI's reader, unchanged
        wide = self._owner(actor) and bool(qualified_schemas(sql, sql_views.FULL_SCHEMAS))

        def work(pg: Any) -> Any:
            main = _MAIN_READ.get()
            if main is not None:
                main["began"] = True   # from here a refusal may quote what was read
            if lineage:
                # what the transaction opened before the statement (its door's decision):
                # judged with the read, never listed as the statement's (``read_lineage``)
                with phase("sql.read_lineage"):
                    counted["before"] = read_lineage.read_so_far(pg)
            refused = [v for v in views if v in door.decided["refused"]]
            if refused:
                # a view whose rows carry a mark it does not mask: no wait ends that
                raise ToolError("not_ready", f"{', '.join(refused)} cannot be read here "
                                "yet", "use plx.search")
            # the statement as sent: its index lookups added beside the model's own
            # conditions (``ontology_tools_sql_narrow``: the same rows); never under a replay
            run = sql
            if _ceiling() is None:
                with phase("sql.narrow"):
                    run = narrowing.prepare(sql, pg, bv.SCHEMA, sql_views.guarded_schema())
            # a whole-row read (``to_jsonb(<alias>) ->> 'col'``: every measure's pilot and test
            # condition) resolved to its column from this transaction's own catalog: over a
            # guarded view it serialises every row, masks included, before anything can filter
            run = row_reads.resolve_on(pg, run, sql_views.guarded_schema())
            with phase("sql.plan"):
                (plan,) = pg.execute("EXPLAIN (FORMAT JSON) SELECT * FROM (\n" + run + "\n) AS plx_q").fetchone()
                plan = narrowing.avoid_nested_seq_scan(pg, run, plan if isinstance(plan, list) else json.loads(plan))
            cost = float(plan[0]["Plan"]["Total Cost"])
            # every reader reads as an analyst at a psql prompt does (owner 11-22: the same
            # database reach for all, the permission door unchanged): the statement's own
            # time limit: none; a costly one waits for one of the
            # box's few slots for those (``_costly_slot``)
            if cost > MAX_COST:
                _costly_slot(pg)
            uncounted = read_lineage.unmeasured(plan) if lineage else None
            with phase("sql.fetch"):
                cols, rows, stopped, profile = _fetch(pg, run, said=sql)
            with phase("sql.visible"):
                seen = _visible(pg, views, cols, rows)
            if docs_rel is not None:
                with phase("sql.linked_documents"):
                    found_docs["rows"] = _linked_rows(pg, docs_rel, cols, rows, docs_sp)
            if lineage:
                # what the statement opened since, by the locks the transaction holds
                # (``read_lineage``): its narrowing lookups, its fetch, the handles' check and
                # the files counted beside its rows
                with phase("sql.read_lineage"):
                    held = read_lineage.read_so_far(pg)
                counted["read"] = sorted(set(held) - set(counted["before"]))
                if uncounted is None and profile.get("text_source"):
                    # mail and Teams text read live from Microsoft 365 (``comms_live_text``)
                    uncounted = "cells were read live from mail or Teams"
                counted["why_not"] = uncounted
            return (cols, rows, stopped, None, seen, profile, data_as_of(pg))

        def after(pg: Any, got: Any) -> Any:
            # the build stamps are no view the statement's role reads (``sql_views.RAW``)
            with phase("sql.lineage"):
                if allowed_sources:
                    stamps = _source_times(pg, allowed_sources)
                    if stamps:
                        got[6]["source_times"] = stamps
                if lineage and "read" in counted:
                    with phase("sql.read_lineage"):
                        counted["verdict"] = _read_verdict(pg, counted["read"],
                                                           counted.get("why_not"),
                                                           counted.get("before", ()))
                return _sources(pg, got[4]), _built(pg, views)

        from operating.call_phases import phase
        counted: dict[str, Any] = {}   # the fetch's scan counts and lineage (``lineage``)
        read_timeout_ms = _sql_read_timeout_ms()
        read_timeout_s = (read_timeout_ms / 1000.0) if read_timeout_ms > 0 else 0.0
        while True:
            try:
                (cols, rows, stopped, _b, _seen, profile, read_at), (sources, built) = \
                    self._scoped(conn, door, work, extra=extra, after=after, full=True,
                                 seconds=read_timeout_s, raw=raw, wide=wide)
                break
            except _NoSlot:
                # the slot wait holds no pooled connection: the try's transaction ended
                with phase("sql.slot_wait"):
                    time.sleep(FULL_COSTLY_POLL_SECONDS)   # queued behind the box's slots, never refused
        # per view read, per column, how many rows the reader may read hold a value it
        # may not (they read NULL there), from ``class_counts`` when its door was decided
        withheld = {v: dict(door.decided["withheld"][v]) for v in views
                    if door.decided["withheld"].get(v)}
        return {"cols": cols, "rows": rows, "stopped": stopped, "built": built,
                "profile": profile, "sources": sources, "read_at": read_at, "views": views,
                "withheld": withheld, "sp_sql_gated": sp_sql_gated, "raw_masked": raw_masked,
                "linked_documents": ({**docs_said, docs_rel: found_docs["rows"]}
                                     if found_docs.get("rows") else docs_said) or None,
                **({"read_lineage": counted.get("verdict") or read_lineage.unknown(
                    "the read's lineage was not taken")} if lineage else {})}

    def _query(self, conn: Any, scope: Any, sql: str, actor: Any,
               said: Optional[str] = None, lineage: bool = False) -> dict[str, Any]:
        started = time.monotonic()
        return self._present(sql, self._read(conn, scope, sql, actor, lineage=lineage),
                             actor, started, said=said)

    def _present(self, sql: str, got: dict[str, Any], actor: Any, started: float,
                 said: Optional[str] = None) -> dict[str, Any]:
        """A read (``_read``) as the answer: every row held under a new result id, the
        first page shown, the profile, what was withheld and the note on a cut."""
        cols, rows, stopped, built, profile, sources, read_at = (
            got["cols"], got["rows"], got["stopped"], got["built"], got["profile"],
            got["sources"], got["read_at"])
        views, withheld = got["views"], got["withheld"]
        truncated = False   # every row is kept: what one answer shows is paged (``_shown``)
        # the rows found: the profile's exact count
        found = profile["rows"] if profile.get("exact") else len(rows)
        rid = hashlib.sha256(json.dumps([_actor_key(actor), sql, built, time.time()],
                                        default=str).encode()).hexdigest()[:20]
        result = f"sql://{rid}"
        moment = _ceiling()
        shown, cut, cut_cells = _shown(result, cols, rows, 0, profile)
        truncated = truncated or cut
        # the host holds every row of the result under its id: the
        # rest of a result is read by paging it ({"page": result, "offset": n}), and the
        # answer's references resolve against it
        raw_masked = got.get("raw_masked") or {}
        if withheld or raw_masked:
            # a cell the reader may not read is NULL in every row: its nulls count it too
            # (held with the result, so every page of it says so)
            profile = {**profile, "nulls_include_withheld": True}
        RESULTS.put(rid, {"actor": _actor_key(actor), "sql": sql, "said": said, "columns": cols,
                          "rows": rows, "withheld": withheld,
                          "complete": not truncated and not withheld, "views": views,
                          "built": built, "sources": sources, "profile": profile,
                          **({LINEAGE_KEY: got[LINEAGE_KEY]} if LINEAGE_KEY in got else {})})
        profile = {**profile, "shown": len(shown)}
        if len(shown) < len(rows):
            profile["page"] = (f"rows {len(shown)} to {len(rows) - 1} are held: read them "
                               f'with {{"page": "{result}", "offset": {len(shown)}}}')
        out: dict[str, Any] = {
            "result": result,
            # what this result covers and where it goes on, at its top (the host writes
            # both: the model reads them before the rows)
            "scope": result_profile.scope_line(sql, views, profile, len(shown)),
            **({"continue": {"shown": len(shown), "rows_found": found,
                             "next": {"page": result, "offset": len(shown)}}}
               if len(shown) < len(rows) else {}),
            "columns": cols, "rows": shown, "row_count": len(shown),
            "profile": profile,
            "truncated": truncated, "views": views,
            # under a replay's ceiling the data are as of the replayed moment, never the
            # tables' build time (it would tell the model the real date)
            "as_of": (moment.isoformat() if moment is not None else
                      _cell(built)[0] if built is not None else None),
            "seconds": round(time.monotonic() - started, 2),
            "partial": bool(withheld or raw_masked), "withheld": withheld,
            # the source systems' columns some of whose cells this reader may not read
            # (they read NULL on those rows: decided per row by the reader's markings)
            **({"source_withheld": raw_masked} if raw_masked else {}),
            # A historical replay must not reveal the live server or copy clocks.
            **({"data_as_of": read_at} if moment is None else {}),
            # what the read really read and whether it is all the company's own records
            # (``read_lineage``; the taint reads it: ``taint.outside_origin``)
            **({LINEAGE_KEY: got[LINEAGE_KEY]} if LINEAGE_KEY in got else {})}
        told = self._meanings(views, cols, actor)
        if told:
            out["meanings"] = told
        if MEETINGS_COVERAGE_VIEWS.intersection(views):
            out["coverage_note"] = MEETINGS_COVERAGE_NOTE
        from operating.pg import business_views_twins as _twins
        overlaps = _twins.overlap_between(views)
        if overlaps:
            out["twin_views"] = overlaps
        if got.get("sp_sql_gated") and (
            found == 0 or (len(rows) == 1 and rows[0] and all(v in (0, None, "0") for v in rows[0]))
        ):
            out["note"] = SHAREPOINT_SQL_GATED_NOTE
        if sources:
            out["sources"] = len(sources)
        # the files linked to the rows this read returned, counted through the reader's door
        # (``_linked_rows``; the Ask's sessions only): live 12-13 the late-orders Ask counted
        # rows with no requested date and stopped, the dates being printed on the orders'
        # PDFs linked to those rows
        if got.get("linked_documents"):
            out["linked_documents"] = got["linked_documents"]
        if truncated:
            # how much was not seen: the model reads on before resting on the unseen rows
            # (a newest-first mail read cut at its 28th of 176 rows hid the later reply,
            # and a 200-row truncated ranking hid the #3 CAD drop)
            out["rows_found"] = found
            out["total_rows"] = found
            out["shown_rows"] = len(shown)
            omitted = (found - len(shown)) if isinstance(found, int) else None
            omitted_str = f" ({omitted} rows omitted)" if isinstance(omitted, int) and omitted > 0 else ""
            out["note"] = (
                f"WARNING: TRUNCATED RESULT — only the first {len(shown)} of {found} rows "
                f"are shown{omitted_str}. Do NOT present this list or ranking as complete "
                f"without paging (profile.page) or narrowing your WHERE / ORDER BY / LIMIT; "
                f"the profile's counts and sums cover the whole result."
            )
        if cut_cells:
            out["cells_cut"] = cut_cells
        fitted = fit_sql_rows(out, _fits_response)
        return fitted if fitted is not None else out

    # a column's meaning is told once to a reader in this window, then left out
    MEANING_WINDOW = 30 * 60
    _told: dict[tuple[str, str, str], float] = {}
    _told_lock = threading.Lock()

    def _meanings(self, views: Sequence[str], cols: Sequence[str], actor: Any) -> dict[str, str]:
        """What the result's columns mean, from the views' own documentation (the same text
        ``describe`` gives), for each column the reader was not told lately: a column read
        from one of ``views`` by its name. Nothing here reads data: a view or column the
        documentation does not hold has no meaning shown (never a guessed one)."""
        try:
            doc = _dictionary()
        except Exception:  # noqa: BLE001 - documentation unreadable: said, the result stands
            logging.getLogger(__name__).warning("column meanings unavailable", exc_info=True)
            return {}
        who, now, out = _actor_key(actor), time.monotonic(), {}
        with self._told_lock:
            for col in cols:
                for view in views:
                    text = (doc.get(view) or {}).get("columns", {}).get(col)
                    if text is None:
                        continue
                    key = (who, view, col)
                    if len(self._told) > 50_000:   # expired entries go (a session window)
                        for old in [k for k, t in self._told.items()
                                    if now - t > self.MEANING_WINDOW]:
                            del self._told[old]
                    if now - self._told.get(key, -1e9) > self.MEANING_WINDOW:
                        out.setdefault(col, text)
                        self._told[key] = now
                    break
        return out

    # ------------------------------------------------------------------ describe

    def _full(self, actor: Any) -> bool:
        """Whether ``actor`` is a full reader (``people_excluded.full_reader``): its door
        also holds the classes only a full reader holds (``access_classes.FULL_KEY``)."""
        return full_record_reader(self.base, actor)

    def _owner(self, actor: Any) -> bool:
        """Whether this host's reader is THE owner (``ReadPolicy.owner``: the one policy
        holding ``access_classes.OWNER_KEY``, the reader the people rule withholds nothing
        from), whose statements may name the business schemas themselves
        (``sql_views.FULL_SCHEMAS``). Anything undecidable: False (fail closed)."""
        return getattr(getattr(self.base, "policy", None), "owner", False) is True

    def _describe_schema(self, what: str, actor: Any) -> dict[str, Any]:
        """``{"describe": "<schema>"}`` or ``"<schema>.<relation>"`` for THE owner: every
        relation of that business schema (``sql_views.FULL_SCHEMAS``) with its columns and
        their types and the planner's row estimate, as Postgres's catalog holds them now.
        Any other reader is told why it is not theirs."""
        if not self._owner(actor):
            raise ToolError("not_readable", f"{what[:64]}: the business schemas themselves "
                            "are read by the owner only", "plx.sql {\"describe\": true} "
                            "lists this reader's views")
        schema, _, relation = what.lower().partition(".")
        conn, _scope = self._reader(actor)
        with _lent(conn) as pg:
            rows = pg.execute(
                "SELECT c.relname, c.relkind, c.reltuples::bigint, a.attname, "
                "format_type(a.atttypid, a.atttypmod) FROM pg_class c JOIN pg_namespace n ON "
                "n.oid = c.relnamespace JOIN pg_attribute a ON a.attrelid = c.oid AND "
                "a.attnum > 0 AND NOT a.attisdropped WHERE n.nspname = %s AND c.relkind IN "
                "('r', 'p', 'v', 'm', 'f') AND NOT c.relispartition AND (%s = '' OR "
                "c.relname = %s) ORDER BY c.relname, a.attnum",
                (schema, relation, relation)).fetchall()
        out: dict[str, dict[str, Any]] = {}
        kinds = {"r": "table", "p": "table", "v": "view", "m": "materialized view",
                 "f": "foreign table"}
        for name, kind, estimate, column, typ in rows:
            entry = out.setdefault(f"{schema}.{name}", {
                "kind": kinds.get(kind, kind), "rows_estimate": max(int(estimate), 0)
                if kind in ("r", "p", "m") else None, "columns": {}})
            entry["columns"][column] = typ
        if not out:
            raise ToolError("unknown_view", f"no relation {what[:64]!r}",
                            f"plx.sql {{\"describe\": \"{schema}\"}} lists that schema")
        return {"relations": out, "count": len(out),
                "note": "read with a schema-qualified name (schema.relation); the guarded "
                        "views keep their bare names"}

    def _described_only(self, what: Any) -> dict[str, Any]:
        """``describe`` under a read ceiling: the views' meanings, never a sample row or
        commonest value (they are today's)."""
        doc = {"rules": RULES, "views": _dictionary()}
        if what is True:
            return {"rules": RULES, "views": {
                name: f"{entry['about']} Columns: {', '.join(entry['columns'])}"
                for name, entry in doc["views"].items()}}
        if isinstance(what, str) and what in doc["views"]:
            return {**doc, "views": {what: doc["views"][what]}}
        raise ToolError("unknown_view", f"no view {str(what)[:64]!r}",
                        "plx.sql {\"describe\": true} lists the views").uncovered("view", str(what))

    def _describe_sources(self, what: Any, actor: Any) -> dict[str, Any]:
        """``describe`` for the Ask (``SOURCES_ONLY``): ``true``: each source system (what it
        is, its relations and rows) and the captures beside them; ``"<schema>"``: a system's
        relations with their columns; ``"<schema>.<relation>"``: one relation's columns,
        rows, capture time and what this reader may read of it, with three of its rows read
        as the reader; a capture view as before. A cleaned view or the records layer is not
        offered (said)."""
        conn, _scope = self._reader(actor)
        catalog = self._raw_catalog(conn)
        if what is True:
            systems: dict[str, Any] = {}
            for entry in catalog.values():
                got = systems.setdefault(entry["schema"], {
                    "about": raw_sources.ABOUT.get(entry["schema"], ""), "relations": 0,
                    "rows": 0})
                got["relations"] += 1
                got["rows"] += entry["rows"]
            doc = _dictionary()
            for name in systems:
                systems[name]["main_tables"] = raw_sources.map_lines(name, documents=True)
            return {"systems": systems, "rows_note": raw_sources.ROWS_NOTE,
                    "captures": {name: f"{doc[name]['about']} Columns: "
                                       f"{', '.join(doc[name]['columns'])}"
                                 for name in sorted(CAPTURE_VIEWS) if name in doc},
                    "more": "plx.sql {\"describe\": \"<system>\"}: its relations and "
                            "columns; {\"describe\": \"<system>.<relation>\"}: one relation "
                            "with three of its rows"}
        if isinstance(what, str) and what.lower() in raw_sources.VIEW_SCHEMAS:
            # every relation with its rows and column count (all columns of a system at once
            # are ~250 KB for Sage: its relations' columns are read by name or prefix)
            schema = what.lower()
            return {"system": schema, "about": raw_sources.ABOUT.get(schema, ""),
                    "rows_note": raw_sources.ROWS_NOTE,
                    "main_tables": raw_sources.map_lines(schema, documents=True),
                    "relations": {name: f"{e['rows']} rows, {len(e['columns'])} columns"
                                  for name, e in sorted(catalog.items())
                                  if e["schema"] == schema},
                    "more": f"plx.sql {{\"describe\": \"{schema}.<relation>\"}}: its columns "
                            f"and three rows; {{\"describe\": \"{schema}.<prefix>\"}}: the "
                            "columns of every relation whose name starts so"}
        # Capture groups can have mixed-case identifiers. Prefer the catalog spelling
        # and build the sample statement only from catalog identifiers.
        name = what if isinstance(what, str) and what in catalog else (
            what.lower() if isinstance(what, str) else None)
        if name in catalog:
            entry = catalog[name]
            table = f"{entry['schema']}.{raw_sources.q(entry['name'])}"
            sample = self._call({"sql": f"SELECT * FROM {table} LIMIT 3"}, actor)
            guide = [] if "error" in sample else raw_sources.map_lines(
                entry["schema"], names={name}, documents=True)
            # never ``rows`` / ``columns`` at the top: those name a statement's result
            # (the answer's tables are read from every result holding them)
            return {"relation": name, "about": raw_sources.ABOUT.get(entry["schema"], ""),
                    **({"main_tables": guide} if guide else {}),
                    "source": entry["relation"], "relation_rows": entry["rows"],
                    "captured_at": entry["captured_at"], "relation_columns": entry["columns"],
                    "rows_note": raw_sources.ROWS_NOTE,
                    "sample_rows": sample.get("rows") if "error" not in sample else None,
                    **({"sample_columns": sample.get("columns")} if "error" not in sample
                       else {}),
                    **({"sample_error": sample["error"]} if "error" in sample else {}),
                    **({"source_withheld": sample["source_withheld"]}
                       if sample.get("source_withheld") else {})}
        if isinstance(what, str) and "." in what and \
                what.split(".", 1)[0].lower() in raw_sources.VIEW_SCHEMAS:
            prefix = what.lower()
            found = {name: {"rows": e["rows"], "captured_at": e["captured_at"],
                            "columns": e["columns"]}
                     for name, e in sorted(catalog.items()) if name.lower().startswith(prefix)}
            if not found:
                raise ToolError("unknown_view", f"no relation of {what.split('.', 1)[0]} is "
                                f"named {what[:64]!r} or starts so",
                                f"plx.sql {{\"describe\": \"{what.split('.', 1)[0]}\"}} "
                                "lists that system")
            # A prefix does not sample rows. Check the same reader permissions before
            # including a guide, without changing the existing catalog listing.
            schema = prefix.partition(".")[0]
            mapped = {n: catalog[n] for n, _, _ in raw_sources.table_map().get(schema, [])
                      if n in found}
            guide = []
            if mapped:
                _, refused = raw_sources.reader_settings(
                    self._raw_door(actor, catalog), mapped, self.raw_state_dirs)
                guide = raw_sources.map_lines(schema, names=mapped.keys() - refused.keys(),
                                               documents=True)
            return {"relations": found, "rows_note": raw_sources.ROWS_NOTE,
                    **({"main_tables": guide} if guide else {})}
        if isinstance(what, str) and what in CAPTURE_VIEWS:
            # the capture as before, without the views' rules (their recipes are no part
            # of what the Ask is told)
            got = self._describe(what, actor, sources_only=False)
            got.pop("rules", None)
            return got
        raise ToolError("not_offered", NOT_OFFERED.format(names=str(what)[:64]),
                        "plx.sql {\"describe\": true} lists what is offered")

    def _describe(self, what: Any, actor: Any, sources_only: Optional[bool] = None
                  ) -> dict[str, Any]:
        if SOURCES_ONLY.get() if sources_only is None else sources_only:
            return self._describe_sources(what, actor)
        if isinstance(what, str) and (what.lower() in raw_sources.VIEW_SCHEMAS
                                      or what.split(".", 1)[0].lower()
                                      in raw_sources.VIEW_SCHEMAS):
            return self._describe_sources(what, actor)
        doc = {"rules": RULES, "views": _dictionary()}
        if what is True:
            # the list fits one result (each string is sent wrapped as untrusted text):
            # each view's purpose and column names in one line; a view's column meanings
            # and sample values are its own describe
            return {"rules": RULES, "views": {
                name: f"{entry['about']} Columns: {', '.join(entry['columns'])}"
                for name, entry in doc["views"].items()},
                "more": "plx.sql {\"describe\": \"<view>\"}: a view's column meanings, "
                        "sample rows and commonest values; {\"describe\": \"dictionary\"}: "
                        "every record type's date, amount, party keys and links with counts"}
        if what == "dictionary":
            conn, scope = self._reader(actor)
            from operating import ontology_tools_dict
            return ontology_tools_dict.all_types(self, conn, scope, actor)
        if isinstance(what, str) and what.split(".", 1)[0].lower() in sql_views.FULL_SCHEMAS:
            return self._describe_schema(what, actor)
        if isinstance(what, str) and (what in COMMS_DERIVED or what in SNAPSHOT_TABLES
                                      or (what in GENERIC and what not in sql_views.RAW)):
            # a contracted view over the generic tables (other_records) is described too
            return {**doc, "views": {what: doc["views"][what]}}
        # a raw relation or record type is no view the model may read (contract census C9)
        if not isinstance(what, str) or what not in bv.listed():
            raise ToolError("unknown_view", f"no view {str(what)[:64]!r}",
                            "views: " + ", ".join(sorted(bv.listed()))).uncovered("view", str(what))
        conn, scope = self._reader(actor)
        v = bv.VIEWS[what]
        extra = self._comms_settings(scope, actor) if v.fill else None
        # what describe could not read is said, never left out silently (guardrail 3)
        unread: list[dict[str, str]] = []

        def work(pg: Any) -> Any:
            pg.execute(f"SELECT set_config('statement_timeout', '{runaway.cap_ms(RUNAWAY_MS)}', true)")
            try:
                rows: list[dict[str, Any]] = []
                try:
                    with pg.transaction():
                        # a peek at three rows: the model reads every row with a statement
                        sample = pg.execute(f"SELECT * FROM {what} LIMIT 3")
                        cols = [d.name for d in sample.description]
                        rows = [dict(zip(cols, (_cell(x)[0] for x in r)))
                                for r in sample.fetchall()]
                except Exception as exc:  # noqa: BLE001 - said in the answer (unread)
                    _LOG.warning("describe %s: sample rows not read (%s)", what, type(exc).__name__)
                    unread.append({"part": "sample rows", "why": type(exc).__name__})
                    rows = []
                health = self._health(pg, what)
                if what in COPIES and health.get("columns"):
                    # the health measured is the stored table's, one row per copy: the Ask's
                    # identity view (one row per message / meeting) has no copy-level column
                    shown = set(doc["views"][what]["columns"])
                    health = {**health, "columns": [c for c in health["columns"]
                                                    if c.get("column") in shown]}
                if v.fill:
                    # a mail / Teams / files view holds millions of rows: its commonest values and
                    # count are never sampled live (``describe emails`` timed out at 10 s), they
                    # are read from what the refresh measured (``biz.column_health``)
                    return rows, None, None, health
                distinct_by_col = {
                    c["column"]: c.get("distinct")
                    for c in health.get("columns") or ()
                    if isinstance(c, Mapping) and c.get("column")
                }
                common: dict[str, Any] = {}
                for c in v.cols:
                    if c.kind not in ("text", "currency", "boolean"):
                        continue
                    if _describe_skip_col(c.name, distinct_by_col.get(c.name)):
                        continue
                    try:
                        with pg.transaction():
                            got = pg.execute(
                                f'SELECT "{c.name}", count(*) FROM {what} WHERE "{c.name}" IS NOT NULL '
                                f"GROUP BY 1 ORDER BY 2 DESC LIMIT {SAMPLE_VALUES}").fetchall()
                        common[c.name] = [[_cell(val)[0], n] for val, n in got]
                    except Exception as exc:  # noqa: BLE001 - said in the answer (unread)
                        _LOG.warning("describe %s.%s: common values not read (%s)", what,
                                     c.name, type(exc).__name__)
                        unread.append({"part": f"commonest values of {c.name}",
                                       "why": type(exc).__name__})
                total: Optional[int] = None
                try:
                    with pg.transaction():
                        (total,) = pg.execute(f"SELECT count(*) FROM {what}").fetchone()
                except Exception as exc:  # noqa: BLE001 - said in the answer (unread)
                    _LOG.warning("describe %s: row count not read (%s)", what, type(exc).__name__)
                    unread.append({"part": "row count", "why": type(exc).__name__})
                    total = None
            finally:
                pg.execute(f"SELECT set_config('statement_timeout', '{runaway.cap_ms(0)}', true)")
            return rows, common, total, health

        rows, common, total, health = self._scoped(conn, Door(reader_grant(
            scope, full=self._full(actor))), work,
                                                   extra=extra)
        if common is None:
            return {**doc, "views": {what: doc["views"][what]},
                    "sample": {"rows": rows, "column_health": health["columns"],
                               "column_health_note": health["note"],
                               **({"unread": unread} if unread else {})}}
        sample_out: dict[str, Any] = {"rows": rows, "commonest_values": common,
                                      **({"unread": unread} if unread else {})}
        if total is not None:
            sample_out["rows_you_can_read"] = total
        if health.get("columns"):
            sample_out["column_health"] = health["columns"]
            sample_out["column_health_note"] = health["note"]
            for key in ("links", "units"):
                if health.get(key):
                    sample_out[key] = health[key]
            sparse = {c["column"]: c["fill"] for c in health["columns"]
                      if c.get("fill") is not None and c["fill"] < 0.5}
            if sparse:
                sample_out["sparse_columns"] = sparse
        out_view: dict[str, Any] = {**doc, "views": {what: doc["views"][what]}, "sample": sample_out}
        if what == "sharepoint_list_items":
            sp_lists = self._sharepoint_lists_for_actor(actor, limit=40)
            if sp_lists:
                out_view["sharepoint_lists"] = sp_lists
                out_view["sharepoint_lists_note"] = (
                    "Each entry is a SharePoint list you may read; query sharepoint_list_items "
                    "WHERE list_id = '<list_id>' or list_name ILIKE '%<name>%' and read custom "
                    "columns directly from fields->>'<Column>'."
                )
                out_view = _fit_sharepoint_lists(out_view)
        elif what == "mission_control_items":
            mc_summary = self._mission_control_summary_for_actor(actor, limit=25)
            if mc_summary:
                out_view["mission_control_summary"] = mc_summary
                out_view["mission_control_summary_note"] = (
                    "Reader-scoped summary of mission_control_items visible to you "
                    "(by item_kind, source_system, and top projects). Query mission_control_items "
                    "filtered by item_kind, source_system, project, or status."
                )
                out_view = _fit_mission_control_summary(out_view)
        return out_view

    @staticmethod
    def _health(pg: Any, view: str) -> dict[str, Any]:
        """What the last refresh measured of ``view``'s columns (``biz.column_health``: fill,
        distinct count, cut share), or the reason it is not there: not built yet, or this
        reader's role may not read it. Never a live scan."""
        try:
            with pg.transaction():
                # the counts view (no business values: 0069, 0079) is what this role may read
                got = pg.execute(
                    'SELECT "column", fill, distinct_n, cut_share, measured_at, kind, '
                    f"top_share, range_min, range_max FROM {bv.SCHEMA}.column_health_counts "
                    "WHERE view = %s ORDER BY 1", (view,)).fetchall()
        except Exception as exc:  # noqa: BLE001 - said in the result, never a live scan
            logging.getLogger("operating.ontology_tools_sql").info(json.dumps(
                {"describe_health_unavailable": type(exc).__name__}))
            return {"columns": [], "note": "how full each column is has not been measured "
                    "for this view yet (read a few rows with LIMIT, filter on a date)"}
        if not got:
            return {"columns": [], "note": "how full each column is has not been measured "
                    "for this view yet"}

        def fact(c: str, f: Any, d: Any, k: Any, at: Any, kind: Any, share: Any, lo: Any,
                 hi: Any) -> dict[str, Any]:
            if kind == "grain":   # the view's declared grain (contract C1): does it hold
                return {"grain": c.removeprefix("(grain) ").split(", "), "keys": d,
                        "rows_missing_a_key_part": None if k is None else round(float(k), 4),
                        "rows_sharing_a_key": None if share is None else round(float(share), 4),
                        "holds": not k and not share, "measured": str(at)[:10]}
            out = {"column": c, "fill": None if f is None else round(float(f), 4),
                   "distinct": d, "cut_share": None if k is None else round(float(k), 4),
                   "measured": str(at)[:10]}
            if kind:
                out["kind"] = kind
            if share is not None:
                # the share of filled rows holding the commonest value: near 1 = one value
                # (a stamp, a default) fills the column
                out["commonest_share"] = round(float(share), 4)
            if lo is not None or hi is not None:
                out["range"] = [lo, hi]   # a date column's earliest and latest
            return out
        def share(x: Any) -> float | None:
            return None if x is None else round(float(x), 4)
        # a link's and a unit's reading (contract C6, C4) are no column: listed apart, each with
        # its own meaning (a link's top_share is the share that resolves, never a commonest value)
        links = [{"link": r[0].removeprefix("(link) "), "filled": share(r[1]),
                  "resolves": share(r[6])} for r in got if r[5] == "link"]
        units = [{"quantity": r[0].removeprefix("(unit) "), "unit_stated": share(r[1])}
                 for r in got if r[5] == "unit" and r[1] is not None]
        from operating.pg.business_views_zeros import ZERO_KIND, decision
        zeros = [{"column": (c := r[0].removeprefix("(zero) ")), "zero_share": share(r[1]),
                  "zero_means": getattr(decision(view, c), "decision", None)}
                 for r in got if r[5] == ZERO_KIND and r[1]]
        return {"columns": [fact(*row) for row in got if row[5] not in ("link", "unit",
                                                                         ZERO_KIND)],
                "links": links, "units": units, "zeros": zeros,
                "note": "measured by the last refresh on a 2% sample of the rows"}

    def _sharepoint_lists_for_actor(
        self, actor: Any, *, query_words: Optional[Sequence[str]] = None, limit: int = 40
    ) -> list[dict[str, Any]]:
        """Discover visible SharePoint lists in ``records`` (type='SharePointListItem')
        strictly through this reader's own guarded ``records`` door (zero ACL leaks).
        Returns [] cleanly if PG/records is unavailable or times out."""
        if self.base is None:
            return []
        try:
            conn, scope = self._reader(actor)
        except Exception:  # noqa: BLE001 - no PG door configured: skip cleanly
            return []

        def work(pg: Any) -> list[dict[str, Any]]:
            pg.execute(f"SELECT set_config('statement_timeout', '{runaway.cap_ms(RUNAWAY_MS)}', true)")
            try:
                return _sharepoint_lists_in(pg, query_words=query_words, limit=limit)
            finally:
                pg.execute(f"SELECT set_config('statement_timeout', '{runaway.cap_ms(0)}', true)")

        try:   # a fixed statement over the raw records (the internal role, ``raw``)
            return self._scoped(conn, Door(reader_grant(scope, full=self._full(actor))), work,
                                raw=True)
        except Exception as exc:  # noqa: BLE001 - an extra beside describe/names: logged
            _LOG.warning("sharepoint lists beside describe/names not read (%s)",
                         type(exc).__name__)
            return []

    def _mission_control_summary_for_actor(
        self, actor: Any, *, limit: int = 25
    ) -> Optional[dict[str, Any]]:
        """Summarize ``mission_control_items`` strictly through this reader's own guarded door
        (distinct ``item_kind``, ``source_system``, and top ``project`` counts; zero ACL leaks).
        Returns None cleanly if PG/view is unavailable, empty, or times out."""
        if self.base is None:
            return None
        try:
            conn, scope = self._reader(actor)
        except Exception:  # noqa: BLE001 - no PG door configured: skip cleanly
            return None

        def work(pg: Any) -> Optional[dict[str, Any]]:
            pg.execute(f"SELECT set_config('statement_timeout', '{runaway.cap_ms(RUNAWAY_MS)}', true)")
            try:
                return _mission_control_summary_in(pg, limit=limit)
            finally:
                pg.execute(f"SELECT set_config('statement_timeout', '{runaway.cap_ms(0)}', true)")

        try:
            extra = self._comms_settings(scope, actor)
            return self._scoped(
                conn, Door(reader_grant(scope, full=self._full(actor))), work, extra=extra
            )
        except Exception as exc:  # noqa: BLE001 - an extra beside describe: logged
            _LOG.warning("mission control summary beside describe not read (%s)",
                         type(exc).__name__)
            return None


def _fits_response(out: Mapping[str, Any]) -> bool:
    """Whether ``out`` fits one response as the host sends it (wrapped for a client,
    written twice: ``mcp_server._envelope_bytes``) and is shown whole by the client
    (``mcp_server.value_shown_fits``)."""
    from operating import mcp_server
    return mcp_server._envelope_bytes(dict(out)) <= mcp_server.ASK_RESULT_BYTES \
        and mcp_server.value_shown_fits(dict(out), TOOL_NAME)


_DESCRIBE_SKIP_EXACT = frozenset({
    "handle", "record_id", "description", "label", "subject", "said", "notes",
    "reason", "message_id", "thread", "customer_po", "tracking_number",
    "lot_number", "batch_code", "email", "address", "item_name", "name",
    "receipt_note", "copy_statuses",
})
_DESCRIBE_SKIP_SUFFIX = ("_handle", "_number", "_url", "_id")
_DESCRIBE_MAX_DISTINCT = 200


def _describe_skip_col(name: str, distinct: Any = None) -> bool:
    """Whether ``_describe`` should skip live ``GROUP BY`` value sampling for ``name``:
    measured high-cardinality columns (``distinct > 200``) and obvious ID/handle/free-text
    columns rarely carry useful top-N enum values and waste seconds scanning large views."""
    if isinstance(distinct, (int, float)) and distinct > _DESCRIBE_MAX_DISTINCT:
        return True
    if name in _DESCRIBE_SKIP_EXACT or name.endswith(_DESCRIBE_SKIP_SUFFIX):
        return True
    return False


_SP_INTERNAL_COLS = frozenset({
    "ContentType", "Edit", "LinkTitleNoMenu", "LinkTitle", "ItemChildCount",
    "FolderChildCount", "Attachments", "ComplianceAssetId", "id",
})
_SP_ENVELOPE_KEYS = frozenset({
    "id", "e_tag", "web_url", "created_by", "last_modified_by", "created_date_time",
    "last_modified_date_time", "content_type", "sharepoint_ids_list_id",
    "parent_reference_site_id", "list_title", "list_name", "site_name", "fields",
})


def _sp_sample_columns(fields: Any) -> list[str]:
    """Extract readable SharePoint list column keys from one visible item's ``fields``."""
    if not isinstance(fields, Mapping):
        return []
    inner = fields.get("fields")
    if isinstance(inner, str) and inner.strip().startswith("{"):
        try:
            inner = json.loads(inner)
        except ValueError:
            inner = None
    if isinstance(inner, Mapping):
        return sorted(
            str(k)[:64] for k in inner.keys()
            if isinstance(k, str) and k and not k.startswith(("_", "@"))
            and k not in _SP_INTERNAL_COLS
        )[:16]
    return sorted(
        str(k)[:64] for k in fields.keys()
        if isinstance(k, str) and k and not k.startswith(("_", "@"))
        and k not in _SP_ENVELOPE_KEYS
    )[:16]


def _sharepoint_lists_in(
    pg: Any, *, query_words: Optional[Sequence[str]] = None, limit: int = 40
) -> list[dict[str, Any]]:
    """Aggregate distinct SharePoint lists visible through the active ``records`` view
    (100% ACL-filtered by the reader's Door — never queries ``biz.records`` directly)."""
    from urllib.parse import unquote
    try:
        with pg.transaction():
            if pg.execute("SELECT to_regclass('records')").fetchone()[0] is None:
                return []
            fetch_limit = max(limit, 100) if query_words else limit
            grouped = pg.execute(
                "SELECT "
                "  fields->>'sharepoint_ids_list_id' AS list_id, "
                "  COALESCE("
                "    NULLIF(fields->>'list_title', ''), "
                "    NULLIF(fields->>'list_name', ''), "
                "    substring(fields->>'web_url' FROM '/Lists/([^/]+)')"
                "  ) AS raw_title, "
                "  COALESCE("
                "    NULLIF(fields->>'site_name', ''), "
                "    substring(fields->>'web_url' FROM '/sites/([^/]+)')"
                "  ) AS raw_site, "
                "  count(*) AS n, "
                "  min(handle) AS sample_handle "
                "FROM records "
                "WHERE type = 'SharePointListItem' "
                "GROUP BY 1, 2, 3 "
                "ORDER BY ("
                "  COALESCE("
                "    NULLIF(fields->>'list_title', ''), "
                "    NULLIF(fields->>'list_name', ''), "
                "    substring(fields->>'web_url' FROM '/Lists/([^/]+)')"
                "  ) IS NOT NULL"
                ") DESC, 4 DESC "
                "LIMIT %s",
                (fetch_limit,),
            ).fetchall()
    except Exception:  # noqa: BLE001 - timeout or absent view: skip cleanly
        return []
    if not grouped:
        return []
    sample_handles = [r[4] for r in grouped if isinstance(r[4], str) and r[4]]
    samples: dict[str, Any] = {}
    if sample_handles:
        try:
            with pg.transaction():
                for h, f in pg.execute(
                    "SELECT handle, fields FROM records "
                    "WHERE type = 'SharePointListItem' AND handle = ANY(%s)",
                    (sample_handles,),
                ).fetchall():
                    samples[h] = f
        except Exception:  # noqa: BLE001 - still return list names & counts without sample cols
            samples = {}
    words = [str(w).casefold() for w in (query_words or ()) if str(w).strip()]
    out: list[dict[str, Any]] = []
    for list_id, raw_title, raw_site, count, sample_handle in grouped:
        title = unquote(raw_title).strip()[:160] if isinstance(raw_title, str) and raw_title else None
        site = unquote(raw_site).strip()[:80] if isinstance(raw_site, str) and raw_site else None
        list_id_str = str(list_id).strip()[:128] if isinstance(list_id, str) and list_id.strip() else None
        if not title and not list_id_str:
            continue
        cols = _sp_sample_columns(samples.get(sample_handle))
        if words:
            haystack = " ".join(
                part for part in (title or "", site or "", list_id_str or "", " ".join(cols))
                if part
            ).casefold()
            if not all(w in haystack for w in words):
                continue
        entry: dict[str, Any] = {
            "list_title": title,
            "site_name": site,
            "list_id": list_id_str,
            "rows": int(count),
            "sample_columns": cols,
        }
        if list_id_str:
            escaped_id = list_id_str.replace("'", "''")
            entry["filter_hint"] = (
                f"WHERE type = 'SharePointListItem' AND fields->>'sharepoint_ids_list_id' = '{escaped_id}'"
            )[:240]
        elif title:
            escaped = title.replace("'", "''")
            entry["filter_hint"] = (
                f"WHERE type = 'SharePointListItem' AND fields->>'list_title' = '{escaped}'"
            )[:240]
        out.append(entry)
        if len(out) >= limit:
            break
    return out


def _fit_sharepoint_lists(out: dict[str, Any]) -> dict[str, Any]:
    """Trim ``out['sharepoint_lists']`` so ``out`` fits ``_fits_response`` (``ASK_RESULT_BYTES``
    and ``CLIENT_SHOWN_CHARS``). Binary-searches the longest prefix that fits; drops the key
    cleanly if not even one list fits."""
    lists = out.get("sharepoint_lists")
    if not isinstance(lists, list) or not lists or _fits_response(out):
        return out
    lo, hi = 0, len(lists)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        candidate = {**out, "sharepoint_lists": lists[:mid]}
        if _fits_response(candidate):
            lo = mid
        else:
            hi = mid - 1
    fitted = dict(out)
    if lo == 0:
        fitted.pop("sharepoint_lists", None)
        fitted.pop("sharepoint_lists_note", None)
    else:
        fitted["sharepoint_lists"] = lists[:lo]
        with_flag = {**fitted, "sharepoint_lists_truncated": True}
        if _fits_response(with_flag):
            fitted = with_flag
    return fitted


def _mission_control_summary_in(pg: Any, *, limit: int = 25) -> Optional[dict[str, Any]]:
    """Query the caller's guarded ``mission_control_items`` view (already inside ``_scoped``)
    for distinct ``item_kind``, ``source_system``, and top ``project`` counts."""
    try:
        with pg.transaction():
            exists = pg.execute("SELECT to_regclass('mission_control_items') IS NOT NULL").fetchone()
        if not exists or not exists[0]:
            return None
        with pg.transaction():
            kinds = pg.execute(
                "SELECT item_kind, count(*) FROM mission_control_items "
                "WHERE item_kind IS NOT NULL GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 20"
            ).fetchall()
        with pg.transaction():
            systems = pg.execute(
                "SELECT source_system, count(*) FROM mission_control_items "
                "WHERE source_system IS NOT NULL GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 20"
            ).fetchall()
        with pg.transaction():
            projects = pg.execute(
                "SELECT project, source_system, count(*) FROM mission_control_items "
                "WHERE project IS NOT NULL AND btrim(project) <> '' "
                "GROUP BY 1, 2 ORDER BY 3 DESC, 1, 2 LIMIT %s",
                (max(1, int(limit)),),
            ).fetchall()
    except Exception:  # noqa: BLE001 - timeout or absent view: skip cleanly
        return None
    by_kind = [{"item_kind": str(k).strip()[:64], "count": int(n)} for k, n in kinds if k and str(k).strip()]
    by_system = [
        {"source_system": str(s).strip()[:64], "count": int(n)}
        for s, n in systems if s and str(s).strip()
    ]
    top_projects = [
        {
            "project": str(p).strip()[:160],
            "source_system": str(s).strip()[:64] if s is not None and str(s).strip() else None,
            "count": int(n),
        }
        for p, s, n in projects if p and str(p).strip()
    ]
    if not (by_kind or by_system or top_projects):
        return None
    return {
        "by_item_kind": by_kind,
        "by_source_system": by_system,
        "top_projects": top_projects,
    }


def _is_missing_portal_po_error(exc: BaseException) -> bool:
    """True only when PostgreSQL/ToolError reports missing ``portal_po_number`` (SQLSTATE 42703)
    on a pre-Wave-27C ``purchase_orders`` table/view."""
    if getattr(exc, "sqlstate", None) == "42703":
        return "portal_po_number" in str(exc).lower()
    if isinstance(exc, ToolError) and exc.code == "sql_error":
        low = str(exc.message or "").lower()
        return "portal_po_number" in low and ("does not exist" in low or "undefined" in low)
    return False


def _fit_mission_control_summary(out: dict[str, Any]) -> dict[str, Any]:
    """Trim ``out['mission_control_summary']['top_projects']`` so ``out`` fits ``_fits_response``;
    drops ``mission_control_summary`` cleanly if even the compact summary does not fit."""
    summary = out.get("mission_control_summary")
    if not isinstance(summary, dict) or _fits_response(out):
        return out
    projects = summary.get("top_projects")
    if isinstance(projects, list) and projects:
        lo, hi = 0, len(projects)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            cand_summary = {**summary, "top_projects": projects[:mid]}
            if _fits_response({**out, "mission_control_summary": cand_summary}):
                lo = mid
            else:
                hi = mid - 1
        fitted = dict(out)
        base_summary = {**summary, "top_projects": projects[:lo]}
        if lo < len(projects):
            with_flag = {
                **fitted,
                "mission_control_summary": {**base_summary, "top_projects_truncated": True},
            }
            if _fits_response(with_flag):
                return with_flag
            if lo > 0:
                smaller = {
                    **fitted,
                    "mission_control_summary": {
                        **summary,
                        "top_projects": projects[: lo - 1],
                        "top_projects_truncated": True,
                    },
                }
                if _fits_response(smaller):
                    return smaller
        fitted["mission_control_summary"] = base_summary
        if _fits_response(fitted):
            return fitted
    dropped = dict(out)
    dropped.pop("mission_control_summary", None)
    dropped.pop("mission_control_summary_note", None)
    return dropped




def _teams_windows(base: Any, actor: Any) -> dict[str, str]:
    """The reader's Teams chat windows by the host's capture (``business_comms.
    teams_windows``); none without a case-runtime item gate (no Teams message)."""
    from operating.pg import business_comms
    runtime = getattr(getattr(base, "item_gate", None), "runtime", None)
    if runtime is None:
        return {}
    try:
        return business_comms.teams_windows(runtime, actor)
    except Exception:  # noqa: BLE001 - undecidable: no Teams message (fail closed)
        return {}


def _transcript_reader(base: Any, actor: Any) -> dict[str, Any]:
    """The reader's transcript rule settings (``business_comms.transcript_reader``); none
    without a case-runtime item gate or on any failure (no transcript: fail closed)."""
    from operating.pg import business_comms
    runtime = getattr(getattr(base, "item_gate", None), "runtime", None)
    try:
        return business_comms.transcript_reader(runtime, actor) if runtime is not None \
            else {"full": False, "ids": []}
    except Exception:  # noqa: BLE001 - undecidable: no transcript (fail closed)
        return {"full": False, "ids": []}

from operating.pg.access_classes import FULL_KEY  # noqa: E402


def _people_tag() -> str:
    from operating.pg import people_excluded
    return people_excluded.current_exclusion() or ""


class Grant:
    """What a reader's door is decided from (``door.reader_scope``): its audience keys,
    marking sets and held markings, whether it holds every document marking and their
    digest (the door cache's key with the schema and the door stamp), made once per grant
    (``reader_grant``: the very objects the scope holds). The documents it may not open
    (``documents``) are read only for a door with a document-resolved class."""

    __slots__ = ("refs", "keys", "sets", "held", "every_doc", "digest")

    def __init__(self, refs: tuple, keys: tuple, sets: tuple, held: frozenset,
                 every_doc: bool, digest: str) -> None:
        self.refs, self.keys, self.sets, self.held = refs, keys, sets, held
        self.every_doc, self.digest = every_doc, digest

    def documents(self) -> tuple[tuple, bool, str]:
        """(the documents the reader may not open: marked beyond its markings and the
        PLX-issued ones held as a supplier's; whether the marked documents could be read;
        a digest of both). The marked set is read once per process and kept
        (``document_marks``: ~1 s, the first call's longest step when read for every
        reader, 2026-11-18); each list is sorted and digested once per set."""
        from operating.search import document_marks
        marked = document_marks.withheld_set(self.held)
        own = document_marks._own_issued()
        hidden, digest = _hidden((marked[0] if marked is not None else None) or _EMPTY,
                                 own or _EMPTY)
        return hidden, marked is not None, f"{digest}:{int(marked is not None)}"


class Door:
    """One call's door: ``grant``'s, decided by ``scoped_read`` in the call's own
    transaction (``decided``: ``door.reader_scope``'s answer at that snapshot's stamp)."""

    __slots__ = ("grant", "decided")

    def __init__(self, grant: Grant) -> None:
        self.grant = grant
        self.decided: dict[str, Any] = {}


_EMPTY: frozenset[str] = frozenset()
GRANTS_KEPT = 64
# reader grants by the identity of what they were made from (``reader_grant``), each
# holding those objects so no id is reused while it is kept; the hidden documents by the
# identity of their two sets (shared by every reader of one marked set)
_GRANTS: "OrderedDict[tuple[int, ...], Grant]" = OrderedDict()
_HIDDEN: "OrderedDict[tuple[int, int], tuple[tuple, tuple, str]]" = OrderedDict()
_GRANTS_LOCK = threading.Lock()


def reader_grant(scope: Any, *, full: bool = False) -> Grant:
    """``scope``'s ``Grant``, kept by the identity of the reader's grant objects
    (``reader_grants`` keeps one tuple per policy, so a session's calls hand the same
    ones): sorted and digested once, never per call (the grant and the hidden documents
    were JSON-encoded and hashed on every call, 11-16 MB for a staff reader, 2026-11-18).
    New objects (a policy decided again): made again from the values."""
    from operating.search import document_marks
    refs = (scope.audience_keys, scope.marking_sets, getattr(scope, "held", ()) or ())
    # kept by identity only when none of them can change under the entry
    kept = all(isinstance(x, (tuple, frozenset)) for x in refs)
    key = tuple(id(x) for x in refs) + (int(bool(full)),)
    with _GRANTS_LOCK:
        hit = _GRANTS.get(key) if kept else None
        if hit is not None and all(a is b for a, b in zip(hit.refs, refs)):
            _GRANTS.move_to_end(key)
            return hit
    # ``FULL_KEY`` is never a scope's own key: only a full reader's grant carries it
    keys = tuple(sorted({k for k in refs[0] if isinstance(k, str) and k != FULL_KEY}
                        | ({FULL_KEY} if full else set())))
    sets = tuple(sorted({m for m in refs[1] if isinstance(m, str)}))
    held = frozenset(h for h in refs[2] if isinstance(h, str))
    every = document_marks.holds_every(held)
    digest = hashlib.sha256(json.dumps([keys, sets, sorted(held), every]).encode()
                            ).hexdigest()
    got = Grant(refs, keys, sets, held, every, digest)
    if not kept:
        return got
    with _GRANTS_LOCK:
        _GRANTS[key] = got
        while len(_GRANTS) > GRANTS_KEPT:
            _GRANTS.popitem(last=False)
    return got


def _hidden(ids: frozenset[str], own: frozenset[str]) -> tuple[tuple, str]:
    """(the sorted hidden documents, their digest), kept by the two sets' identity."""
    key = (id(ids), id(own))
    with _GRANTS_LOCK:
        hit = _HIDDEN.get(key)
        if hit is not None and hit[0][0] is ids and hit[0][1] is own:
            return hit[1], hit[2]
    hidden = tuple(sorted(set(ids) | set(own)))
    digest = hashlib.sha256("\n".join(hidden).encode()).hexdigest()
    with _GRANTS_LOCK:
        _HIDDEN[key] = ((ids, own), hidden, digest)
        while len(_HIDDEN) > 8:
            _HIDDEN.popitem(last=False)
    return hidden, digest


def reader_door(base: Any, actor: Any) -> Door:
    """The door of what ``base`` (the host's ``OntologyTools``) grants ``actor`` under its
    policy now, decided in the reading transaction (``scoped_read``): the one place a
    reader's scope for the business views is computed (``plx.sql`` and ``plx.page``)."""
    return Door(reader_grant(base._scope(actor, base.clock()),
                             full=full_record_reader(base, actor)))


def full_record_reader(base: Any, actor: Any) -> bool:
    """Whether ``actor``'s door holds the full readers' classes (``access_classes.
    FULL_KEY``: records of systems that are not business systems, links learned from their
    evidence): a full reader whose item gate decides by the people-exclusion set
    (``people_excluded.full_reader``), or one whose policy is unrestricted but whose mail
    is scoped (Full record access, mail of their own and their
    reports'), whose gate is the runtime's. Every such class also names the record's own
    audience key, so a record read out of mail stays its mailbox's (the policy grants a
    scoped reader no other person's ``mail:`` and no ``mail-any:`` key). Undecidable:
    False (fail closed)."""
    from operating.pg import people_excluded
    try:
        if people_excluded.full_reader(base, actor):
            return True
        return getattr(getattr(base, "policy", None), "unrestricted", False) is True
    except Exception:  # noqa: BLE001 - undecidable: not a full reader (fail closed)
        return False


def _decide(pg: Any, grant: Grant) -> dict[str, Any]:
    """``grant``'s door at this transaction's snapshot: read ONE statement (the door's
    stamp and whether it is decided against the people exclusion as it is now), then the
    door kept for (grant, schema, stamp), else ``door.reader_scope`` here, in the same
    snapshot. No door (an old-shape schema) or one behind the people exclusion: refused.
    Every writer that changes what a door decides moves the stamp in its own transaction
    (``door._bump``), so a door kept for this stamp is this snapshot's; none is kept past
    ``DOOR_MAX_AGE_SECONDS`` either way."""
    import psycopg
    from operating.pg import door
    src = bv.SCHEMA
    try:
        got = door.check(pg, src)
    except (psycopg.errors.LockNotAvailable, psycopg.errors.QueryCanceled,
            psycopg.errors.UndefinedTable):
        # a swap holding the door's tables or dropping one: ends within seconds
        raise Busy("the business tables are being rebuilt") from None
    except psycopg.Error:
        # anything else does not end by itself: refused at once, never waited on
        raise ToolError("not_ready", "the business tables cannot be read right now",
                        "use plx.search") from None
    if got is None:
        raise ToolError("not_ready", "the business tables are not built for plx.sql "
                        "yet", "use plx.search")
    stamp, serves = got
    if not serves:
        # fail closed: the people exclusion changed after the tables were decided
        # (the people exclusion's update follows a grown set in the set's own transaction:
        # a door behind it is one a follow failed on, decided whole within minutes, not
        # seconds: refused at once, not waited on)
        raise ToolError("not_ready", "the business tables are catching up with a change "
                        "to who is excluded", "use plx.search")
    key = (grant.digest, src, stamp)
    now = time.monotonic()
    while True:
        with _DOOR_LOCK:
            hit = _DOOR.get(key)
            if hit is not None and now - hit[0] <= DOOR_MAX_AGE_SECONDS and (
                    hit[2] is None or grant.documents()[2] == hit[2]):
                _DOOR.move_to_end(key)
                return hit[1]
            # Single-flight coalescing: when N concurrent requests hit a fresh stamp or
            # expired door at once, compute door.reader_scope ONCE (~60 ms) instead of N
            # simultaneous 21 MB biz.access_classes scans locking up the Python GIL.
            wait_ev = _DOOR_INFLIGHT.get(key)
            if wait_ev is None:
                mine_ev = threading.Event()
                _DOOR_INFLIGHT[key] = mine_ev
                break
        wait_ev.wait(timeout=15.0)
        now = time.monotonic()
        with _DOOR_LOCK:
            hit = _DOOR.get(key)
            if hit is not None and now - hit[0] <= DOOR_MAX_AGE_SECONDS and (
                    hit[2] is None or grant.documents()[2] == hit[2]):
                _DOOR.move_to_end(key)
                return hit[1]
            if _DOOR_INFLIGHT.get(key) is wait_ev:
                # Leader timed out without finishing: compute ourselves without blocking forever
                mine_ev = None
                break

    try:
        used: list[str] = []

        def documents() -> tuple[tuple, bool]:
            # read only for a door with a document-resolved class (its hidden handles)
            hidden, known, digest = grant.documents()
            used.append(digest)
            return hidden, known
        decided = door.reader_scope(
            pg, src, audience_keys=grant.keys, marking_sets=grant.sets, held=grant.held,
            holds_every_doc=grant.every_doc, hidden_docs=documents)
        # The store's door value keys on what this reader may read, not on the schema-wide
        # stamp: a rebuild moves that stamp even when this access decision is byte-for-byte
        # the same. Compute it before _ranges_only drops one encoding of the same allow-lists.
        access = door.access_mark(decided, used[0] if used else None, grant.digest)
        if access is not None:
            decided["access_mark"] = access
        if _ranges_only(pg):
            # every guarded view reads the ranges: the int4[] lists of the views made before
            # them (``door.RANGE_SETTINGS``) are not sent (any view re-created moves the stamp)
            decided = {**decided, "settings": {
                k: v for k, v in decided["settings"].items()
                if k not in door.RANGE_SETTINGS and not k.startswith("plx.u_")}}
        with _DOOR_LOCK:
            # (when, the door, the documents' digest it was decided with: None, none read)
            _DOOR[key] = (time.monotonic(), decided, used[0] if used else None)
            while len(_DOOR) > DOORS_KEPT:
                _DOOR.popitem(last=False)
        return decided
    finally:
        if mine_ev is not None:
            with _DOOR_LOCK:
                if _DOOR_INFLIGHT.get(key) is mine_ev:
                    _DOOR_INFLIGHT.pop(key, None)
            mine_ev.set()


def _ranges_only(pg: Any) -> bool:
    """Whether every guarded business view (the AI's and the person's pages') reads the
    held classes as ranges (``door.view_ddl`` now: its rule coerces the setting to
    int4multirange), none an older int4[] list. Read from the catalog's stored rules, never
    through ``pg_views``: its ``pg_get_viewdef`` locks each view, so one view held by a
    refresh's swap (dropped and made again, then minutes of lineage in that transaction)
    made every reader's door wait for the swap (11-19 sampler: plx.sql stalled 2-4 s and
    retried). A rule that does not show the coercion counts as the older form: the int4[]
    lists are then sent too, which every view reads correctly."""
    names = [n for n, v in bv.VIEWS.items() if not v.fill]
    (old,) = pg.execute(
        "SELECT count(*) FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON "
        "n.oid = c.relnamespace JOIN pg_catalog.pg_rewrite r ON r.ev_class = c.oid WHERE "
        "c.relkind = 'v' AND n.nspname = ANY(%s) AND c.relname = ANY(%s) AND position("
        "(':resulttype ' || 'pg_catalog.int4multirange'::regtype::oid || ' ') in "
        "r.ev_action::text) = 0",
        ([sql_views.guarded_schema(), sql_views.page_schema()], names)).fetchone()
    return old == 0


class _NoSlot(Exception):
    """No costly slot was free in this try (``_costly_slot``): the call's transaction ends,
    its connection goes back, and ``_query`` tries again after FULL_COSTLY_POLL_SECONDS."""


def _costly_slot(pg: Any) -> None:
    """Hold one of FULL_COSTLY_SLOTS box-wide slots for the rest of ``pg``'s transaction
    (``pg_try_advisory_xact_lock``: released at its end, whatever happens); none free:
    ``_NoSlot`` (the wait is ``_query``'s, holding no connection)."""
    for slot in range(runaway.costly_slots(FULL_COSTLY_SLOTS)):
        if pg.execute("SELECT pg_try_advisory_xact_lock(%s, %s)",
                      (FULL_COSTLY_LOCK, slot)).fetchone()[0]:
            return
    raise _NoSlot()


def _door_audience(door: "Door | None", extra: Mapping[str, str] | None) -> tuple[str, ...]:
    """The reader's audience keys as the door holds them: its grant's, else the comms views'
    reader setting (``_comms_settings``); none: the reader holds no comms key."""
    if door is not None:
        return tuple(k for k in door.grant.keys if k != FULL_KEY)
    raw = (extra or {}).get("plx.reader_audience")
    keys = json.loads(raw) if raw else []
    if not isinstance(keys, list):
        raise ToolError("integrity", "the reader's audience setting is not a list")
    return tuple(k for k in keys if isinstance(k, str))


# the Ask's own session host (``operator_api.simple_ask.host_for`` sets it): plx.sql there
# counts the files linked to the source rows a read returns (``_linked_rows``); Assist's
# hosts never set it, so what Assist reads is unchanged
LINKED_DOCUMENTS_ENV = "PLX_SQL_LINKED_DOCUMENTS"


def linked_documents_on(environ: Mapping[str, str] | None = None) -> bool:
    return (os.environ if environ is None else environ).get(LINKED_DOCUMENTS_ENV) == "on"


def _linked_rows(pg: Any, relation: str, cols: Sequence[str], rows: Sequence[Sequence[Any]],
                 sharepoint: bool) -> dict[str, Any] | None:
    """The files linked to the rows a read of ``relation`` returned (their ``_key``), read
    in the read's own transaction as the reader (the comms views' door: only files the
    reader may read are counted; SharePoint only for a reader of every file, else said):
    how many of the rows have files and PDFs, and how a row's are read. The keys go in
    written out, so the record_keys GIN index serves them. None when no row has a key or the
    count cannot be read (a savepoint: the read itself stands; logged)."""
    import psycopg
    from psycopg import sql as pgsql
    if "_key" not in cols:
        return None
    at = list(cols).index("_key")
    keys = sorted({k for r in rows if (k := raw_sources.source_key(relation, r[at]))})
    if not keys:
        return None
    where = pgsql.SQL("record_keys(records) && {}::text[]").format(pgsql.Literal(keys))
    files = ["attachments"] + (["sharepoint_files"] if sharepoint else [])
    parts = pgsql.SQL(" UNION ALL ").join(
        pgsql.SQL("SELECT unnest(record_keys(records)) AS k, lower(name) LIKE '%.pdf' AS pdf "
                  "FROM {} WHERE {}").format(pgsql.Identifier(f), where) for f in files)
    statement = pgsql.SQL(
        "SELECT count(DISTINCT k), count(DISTINCT k) FILTER (WHERE pdf) FROM ({}) x "
        "WHERE k = ANY({}::text[])").format(parts, pgsql.Literal(keys))
    try:
        with pg.transaction():
            with_files, with_pdf = pg.execute(statement).fetchone()
    except psycopg.Error as exc:
        import logging
        logging.getLogger(__name__).warning("linked documents not counted for %s: %s",
                                            relation, type(exc).__name__)
        return None
    return {"rows_with_key": len(keys), "rows_with_files": int(with_files),
            "rows_with_pdf": int(with_pdf), "counted_in": files,
            **({} if sharepoint else {"not_counted": "sharepoint_files (read it to see)"}),
            "a_rows_files": f"record_keys(records) && ARRAY[source_key('{relation}', _key)]"}


def scoped_read(pg: Any, door: Door | None, work: Any, seconds: float, *,
                person: bool = False, as_role: bool = True,
                extra: Mapping[str, str] | None = None, after: Any = None,
                lock_ms: int = 2000, raw: bool = False, wide: bool = False) -> Any:
    """Run ``work(pg)`` on the idle connection ``pg`` (the caller holds it alone) in one
    REPEATABLE READ, READ ONLY transaction (one snapshot): ``door``'s door decided first
    (``_decide``: its stamp and the people exclusion read in this snapshot), its settings,
    ``extra``'s, the search path, ``seconds`` as the statement limit, the role and TimeZone
    (``bv.BUSINESS_TZ``: dates are the company's day, never UTC's) set in one statement, then ``work``; afterwards the role and every setting are checked to be
    still ours (else nothing it read is returned). ``after(pg, got)``: read after that
    check as the store's own role in the same snapshot (``plx.sql``'s lineage); then
    ``(got, after's)`` is returned. The one door ``plx.sql`` and ``plx.page`` both read
    through.

    ``person``: a person's page (``plx.page``, never a model tool) reads the person-only
    views (``sql_views.page_schema``, no ``ai_ok`` filter: Freightcom rows a person may
    see) as ``plx_page_reader``; the default, every model path, reads the AI's views.
    ``raw``: this repository's own fixed statement that reads a raw relation
    (``sql_views.RAW``), as the side's internal role; never a statement a model or a person
    wrote or saved (those read as the reader role, which cannot read a raw relation).
    ``wide``: THE owner's statement naming a business schema itself, as ``sql_views.
    FULL_ROLE`` (SELECT-only on those schemas, a member of the AI's reader role: the guarded
    views still read through the door); a database without the role (migration 0121 not
    applied) refuses it, said.

    ``as_role`` False (``SqlTool.comms_search``/``comms_open`` only: this module's fixed
    statements, never a caller's SQL) runs as the store's own role, which reads the text
    index beside the communications views; ``door`` None decides no door (the
    communications views read no door class: ``extra`` holds their settings). While
    row-level security is on (``operating.pg.rls``: the session's switch), such a
    transaction runs as the reader role instead, so the tables it reads themselves admit only
    the rows the reader's settings hold; a statement that set the role back is refused."""
    import psycopg

    from operating.call_phases import phase
    from operating.crypto import comms
    from operating.pg import rls
    role = sql_views.PAGE_ROLE if person else sql_views.ROLE
    role = sql_views.INTERNAL_OF[role] if raw else role
    role = sql_views.FULL_ROLE if wide and not person and not raw else role
    where = sql_views.page_schema() if person else sql_views.guarded_schema()
    # comms keys (switch not off, a column taking part): this reader's own pack on this
    # connection, opened only by this transaction's settings (``comms.attach_door``); the
    # audience keys are the door's (the comms views' own reader setting when no door)
    keyed = comms.attach_door(pg, _door_audience(door, extra)) if comms.keys_needed() else {}
    kept = (pg.isolation_level, pg.read_only)
    try:
        # BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY (a read-only one never fails to
        # serialize): the door check and the query read one snapshot
        pg.isolation_level, pg.read_only = psycopg.IsolationLevel.REPEATABLE_READ, True
        with pg.transaction():
            settings: dict[str, str] = {}
            if door is not None:
                with phase("door.decide"):   # the door's own time on the call's record
                    door.decided = _decide(pg, door.grant)
                settings.update(door.decided["settings"])
            settings.update(extra or {})
            settings.update(keyed)
            names = list(settings)
            # row-level security on: a reader's own-table read runs as the reader role (with
            # the comms tables under RLS: over the comms units it holds, unless it holds every
            # one: nothing to narrow)
            reader_on = not as_role and rls.active(pg)
            units_on = reader_on and rls.comms_enforced(bv.SCHEMA)
            reader = rls.READER_ROLE if reader_on and not units_on else None
            # cursor_tuple_fraction: a read's cursor (``_fetch``) is planned for every row it
            # reads, not a cursor's default first tenth (3 of 317 Ask reads: 3-4 s, not 35 ms)
            local = [*names, "search_path", "statement_timeout", "lock_timeout", "TimeZone",
                     "cursor_tuple_fraction", *(["role"] if as_role or reader else [])]
            # plx_ops: the text[] @> / && a guarded view's filter may run before its guard
            # (migration 0051; an absent schema is passed over, the filters then slower)
            values = [*(settings[n] for n in names), where + ", plx_ops, pg_catalog",
                      str(int(seconds * 1000)), str(int(lock_ms)), bv.BUSINESS_TZ, "1",
                      *([role] if as_role else [reader] if reader else [])]
            got = pg.execute("SELECT " + ", ".join("set_config(%s, %s, true)" for _ in local)
                             + (f", (SELECT max(unit) FROM {bv.SCHEMA}.comms_units)"
                                if units_on else ""),
                             [x for pair in zip(local, values) for x in pair]).fetchone()
            if units_on:
                units = rls.held_units(pg, bv.SCHEMA, settings.get(rls.AUDIENCE) or "[]",
                                       settings.get(rls.MARKS) or "[]", got[-1])
                if units is not None:
                    reader = rls.READER_ROLE
                    pg.execute("SELECT set_config(%s, %s, true), set_config('role', %s, true)",
                               (rls.UNITS_SETTING, units, reader))
                    settings[rls.UNITS_SETTING] = units
                    names.append(rls.UNITS_SETTING)
            with phase("door.read"):
                got = work(pg)
            row = pg.execute(
                "SELECT current_user, current_setting('transaction_read_only'), "
                + ", ".join("current_setting(%s, true)" for _ in names),
                names).fetchone()
            if (as_role and row[0] != role) or (reader and row[0] != reader) or \
                    row[1] != "on" or list(row[2:]) != [settings[n] for n in names]:
                raise ToolError("integrity", "the statement changed its own scope; "
                                "nothing it read is returned")
            if after is None:
                return got
            if as_role or reader:
                pg.execute("SET LOCAL ROLE NONE")
            return got, after(pg, got)
    except psycopg.errors.QueryCanceled:
        raise cut_short(seconds) from None
    except psycopg.errors.InsufficientPrivilege as exc:
        if role == sql_views.FULL_ROLE:
            raise ToolError("not_readable", _first_line(exc), "the full reader's role reads "
                            "the business schemas (sql_views.FULL_SCHEMAS) only") from None
        raise ToolError("not_readable", "the statement reads something outside "
                        "the business views", "plx.sql {\"describe\": true} "
                        "lists what is readable") from None
    except psycopg.errors.InvalidParameterValue as exc:
        if role == sql_views.FULL_ROLE and _NO_ROLE.search(str(exc)):
            raise ToolError("not_ready", "the business schemas are not readable on this "
                            f"database yet: {_first_line(exc)} (migration "
                            "0121_ask_full_reader is not applied here)",
                            "read the views and records meanwhile") from None
        raise ToolError("query_failed", f"the store refused the query "
                        f"({type(exc).__name__}: {_first_line(exc)})") from None
    except psycopg.errors.UndefinedTable as exc:
        leaf = (_MISSING_RELATION.findall(_first_line(exc)) or [""])[0].rsplit(".", 1)[-1]
        if leaf.lower() in COMMS_DERIVED_ABOUT:   # made by the first reading run: typed
            raise ToolError("not_ready", f"{leaf} is not built yet: the message readings it is "
                            "made from have not been read in", "ask again later") from None
        raise ToolError("unknown_view", _first_line(exc),
                        "plx.sql {\"describe\": true} lists the views").uncovered(
                            "view", leaf or _first_line(exc)) from None
    except (psycopg.errors.SyntaxError, psycopg.errors.UndefinedColumn,
            psycopg.errors.UndefinedFunction, psycopg.errors.DatatypeMismatch,
            psycopg.errors.GroupingError, psycopg.errors.AmbiguousColumn,
            psycopg.errors.InvalidTextRepresentation,
            psycopg.errors.InvalidDatetimeFormat,
            psycopg.errors.DivisionByZero) as exc:
        raise ToolError("sql_error", _first_line(exc), _sql_error_hint(
            exc, unknown_column=isinstance(exc, psycopg.errors.UndefinedColumn))) from None
    except psycopg.errors.ReadOnlySqlTransaction:
        raise _bad("plx.sql only reads") from None
    except (psycopg.errors.LockNotAvailable, psycopg.errors.InternalError_) as exc:
        # a refresh swapping the tables under the statement (its lock held past
        # lock_timeout, or the old table dropped after the plan opened it: "could not open
        # relation with OID"): ends within seconds, so ``SqlTool._scoped`` asks again
        if isinstance(exc, psycopg.errors.LockNotAvailable) or _SWAPPED.search(str(exc)):
            raise Busy("the business tables were being swapped") from None
        raise ToolError("query_failed", f"the store refused the query "
                        f"({type(exc).__name__}: {_first_line(exc)})") from None
    except psycopg.errors.SerializationFailure:
        # a read-only snapshot never fails to serialize: this is a standby replaying the
        # primary's changes under the statement ("conflict with recovery"), which ends
        # by itself, so ``SqlTool._scoped`` asks again
        raise Busy("the standby was applying the primary's changes") from None
    except psycopg.Error as exc:
        raise ToolError("query_failed", f"the store refused the query "
                        f"({type(exc).__name__}: {_first_line(exc)})") from None
    finally:
        if not pg.closed and pg.info.transaction_status == 0:   # idle: restorable
            pg.isolation_level, pg.read_only = kept


# setting a role the database does not hold (a migration not applied there)
_NO_ROLE = re.compile(r'role "[^"]+" does not exist')
# what a statement meets when a table it planned on was dropped by a swap since
_SWAPPED = re.compile(r"could not open relation with OID|cache lookup failed for relation")


_MISSING_RELATION = re.compile(r'relation "([^"]+)" does not exist')


def _first_line(exc: Exception) -> str:
    return (str(exc).strip().splitlines() or [type(exc).__name__])[0][:300]


def _sql_error_hint(exc: Exception, *, unknown_column: bool = False) -> str:
    """What a statement error tells the model to do: Postgres's own hint first when it gave
    one (``Perhaps you meant to reference the column "o.total"``, the candidate function
    signatures), so a misnamed column or a wrong cast is fixed in the next statement rather
    than after a describe of its own (live 12-12..15: 212 failed reads in 201 Asks, each a
    model turn); an undefined column also names the describe that lists a view's columns."""
    diag = getattr(exc, "diag", None)
    told = getattr(diag, "message_hint", None) if diag is not None else None
    told = " ".join(str(told).split())[:300] if told else ""
    columns = unknown_column and not told
    return ((told + "; " if told else "") + "fix the statement and send it again"
            + ("; plx.sql {\"describe\": \"<view>\"} lists a view's columns"
               if columns else ""))


DOORS_KEPT = 256
# a reader's door is decided again at least this often, whatever the stamp says
# (door.check() still verifies stamp on every query, so any rebuild/revocation invalidates at once)
DOOR_MAX_AGE_SECONDS = 300

# DOOR v2 reader doors: (grant digest, schema, stamp) -> (when decided, door.reader_scope's
# answer, the digest of the documents it read: None when it read none)
_DOOR: "OrderedDict[tuple[str, str, int], tuple[float, dict[str, Any], str | None]]" = \
    OrderedDict()
_DOOR_LOCK = threading.Lock()
_DOOR_INFLIGHT: dict[tuple[str, str, int], threading.Event] = {}


# the communications views' settings (``SqlTool._comms_settings``): beside the door's, never
# part of the door
COMMS_SETTINGS = frozenset({"plx.reader_audience", "plx.reader_marks", "plx.reader_hidden",
                            "plx.reader_people", "plx.reader_teams", "plx.reader_self"})


# Column types read as they are (bounded in size); every other column comes back as text
# text, whole (owner 11-23: no cell is cut; a long cell is paged for display, see
# ``ontology_tools_sql_rows.CELL_PAGE``), and rows stream from a server-side cursor in
# batches into the result store.
_BOUNDED_CATEGORIES = frozenset("NBDT")
FETCH_BATCH = 50


# pg_type categories of the built-in types (oids below FirstNormalObjectId: the same in
# every database, never changed); any other type is looked up per call
_BUILTIN_OID_END = 16384
_CATEGORIES: dict[int, str] = {}


def _type_categories(pg: Any, oids: set[int]) -> dict[int, str]:
    kinds = {o: _CATEGORIES[o] for o in oids if o in _CATEGORIES}
    wanted = sorted(oids - set(kinds))
    if wanted:
        for oid, kind in pg.execute("SELECT oid::int8, typcategory::text FROM "
                                    "pg_catalog.pg_type WHERE oid = ANY(%s::oid[])",
                                    (wanted,)).fetchall():
            kinds[int(oid)] = kind
            if int(oid) < _BUILTIN_OID_END:
                _CATEGORIES[int(oid)] = kind
    return kinds


def _live_text() -> bool:
    """Whether mail and Teams text is read live (``operating.comms_live_text``); a switch
    value it does not know refuses the read, said (never a guessed mode)."""
    from integrations import comms_live
    from operating import comms_live_text
    try:
        return comms_live_text.live()
    except comms_live.SwitchInvalid as exc:
        raise ToolError("not_configured", str(exc)) from None


def _live_snippets(result: Any, args: Mapping[str, Any]) -> Any:
    """A comms search result with its mail and Teams snippets read live when the switch is
    on (``comms_live_text.snippets``)."""
    if not _live_text():
        return result
    from operating import comms_live_text
    from operating.pg import comms_search as cs
    query = args.get("query") if isinstance(args, Mapping) else None
    words = cs.terms(query) if isinstance(query, str) and query.strip() else []
    return comms_live_text.snippets(result, words, snippet=cs.snippet_text)


def _read_verdict(pg: Any, read: Sequence[str], why_not: Optional[str],
                  before: Sequence[str] = ()) -> dict[str, Any]:
    """The lineage of a main read (``read_lineage.verdict``), read as the store's own role in
    the read's snapshot (``scoped_read``'s ``after``). The own list unreadable: an unknown
    lineage (never own), said in the log and in the result."""
    import psycopg
    try:
        with pg.transaction():   # a savepoint: the read itself stands
            return read_lineage.verdict(read, read_lineage.own_relations(pg), why_not, before)
    except (psycopg.Error, RuntimeError) as exc:
        logging.getLogger(__name__).warning(json.dumps({
            "read_lineage_unknown": type(exc).__name__, "why": _first_line(exc)[:200]}))
        return read_lineage.unknown(f"the own list could not be read ({type(exc).__name__})")


# the main read of this call (``SqlTool._call``): whether its statement reached the store's
# rows (``work`` began); a refusal before that read nothing (``read_lineage.NOTHING_READ``)
_MAIN_READ: contextvars.ContextVar[Optional[dict[str, bool]]] = contextvars.ContextVar(
    "plx_sql_main_read", default=None)


def _fetch(pg: Any, sql: str, said: str | None = None
           ) -> tuple[list[str], RowStore, bool, dict[str, Any]]:
    """``sql``'s columns and EVERY row of its result, run once in this snapshot and kept in a
    ``RowStore`` (memory up to ``HELD_ROWS``, then disk): nothing is cut by a row count or a
    byte count. Returns the columns, the store, False (nothing stopped the read: the name
    kept for the caller) and the host's profile of the whole result (``result_profile``:
    exact counts, NULLs, distinct values, sums per currency; from the rows when they are few,
    else one aggregate statement over the same query). ``said``: the statement as the model
    wrote it, when ``sql`` is it narrowed (``ontology_tools_sql_narrow``): the facts the
    profile states are read from it."""
    head = pg.execute(f"SELECT * FROM (\n{sql}\n) AS plx_q LIMIT 0")
    described = head.description
    cols = [d.name for d in described]
    kinds = _type_categories(pg, {int(d.type_code) for d in described})
    found = result_profile.origins(pg, head)
    names = [f"plx_c{i}" for i in range(len(cols))]
    shown = []
    for name, d in zip(names, described):
        kind = kinds.get(int(d.type_code), "X")
        if kind in _BOUNDED_CATEGORIES:
            shown.append(name)
        elif kind == "A":
            shown.append(f"CASE WHEN {name} IS NULL THEN NULL ELSE ARRAY(SELECT e::text "
                         f"FROM unnest({name}) e) END AS {name}")
        else:
            shown.append(f"{name}::text AS {name}")
    every = (f"SELECT {', '.join(shown) or '*'} FROM (\n{sql}\n) AS plx_q"
             f"{'(' + ', '.join(names) + ')' if names else ''}")
    store = RowStore()
    # mail and Teams ``said`` cells read live, batch by batch (``comms_live_text``)
    said_cols = []
    tally: dict[str, int] = {}
    if _live_text():
        from operating import comms_live_text
        said_cols = comms_live_text.said_columns(found)
    try:
        with pg.cursor(name=f"plx_sql_{threading.get_ident()}") as cur:
            cur.execute(every)
            while True:
                batch = cur.fetchmany(FETCH_BATCH)
                if not batch:
                    break
                if said_cols:
                    batch = comms_live_text.said_cells(pg, batch, said_cols, tally)
                store.extend(batch)
        cats = [{"N": result_profile.NUMBER, "D": result_profile.DATE}.get(
            kinds.get(int(d.type_code), "X"), result_profile.OTHER) for d in described]
        # the profile reads the rows when all are in memory, else one aggregate statement
        profile = _profiled(pg, sql, cols, store.held(), store.spilled(), cats, found, HELD_ROWS)
    except DiskRefused as why:
        store.close()
        raise ToolError("disk_full", str(why), "narrow the statement, or ask again later") from None
    except BaseException:
        store.close()
        raise
    live_note = comms_live_text.said_note(tally) if said_cols else None
    return cols, store, False, {**profile,
                                **result_profile.statement_facts(said or sql, profile),
                                **({"text_source": live_note} if live_note else {})}


VISIBLE_HANDLES = 5000   # handles asked of a view per statement (every handle is asked)


def _visible(pg: Any, views: list[str], cols: list[str], rows: Any
             ) -> dict[str, list[str]]:
    """Per view read, the result's handles that view shows this reader (same scoped
    transaction): a literal handle of a row the reader cannot read has no sources. EVERY row
    of the result is checked, in statements of ``VISIBLE_HANDLES`` handles."""
    if "handle" not in cols or not views:
        return {}
    at = cols.index("handle")
    handles = sorted({r[at] for r in rows if isinstance(r[at], str)})
    if not handles:
        return {}
    out: dict[str, list[str]] = {}
    for v in views:
        if v not in bv.VIEWS:
            continue
        seen: set[str] = set()
        for i in range(0, len(handles), VISIBLE_HANDLES):
            seen.update(h for (h,) in pg.execute(
                f"SELECT DISTINCT handle FROM {v} WHERE handle = ANY(%s::text[])",
                (handles[i:i + VISIBLE_HANDLES],)).fetchall())
        out[v] = sorted(seen)
    return out


def _sources(pg: Any, seen: Mapping[str, list[str]]) -> list[dict[str, Any]]:
    """DOOR v2: the records behind the handles the reader got from the views
    (``_visible``: a handle the query only wrote out as a literal gets none), read from
    ``lineage`` after the query (its own transaction, as the store's role, once the scope
    check passed), never by it: what the answer's Sources line opens."""
    pairs = [(v, h) for v, hs in seen.items() for h in hs]
    if not pairs:
        return []
    from operating.pg import door
    got = door.lineage(pg, bv.SCHEMA, pairs)
    return [{"view": v, "handle": h, **got[(v, h)]} for v, h in pairs if (v, h) in got]


def _built(pg: Any, views: list[str]) -> str | None:
    """When the oldest view read was built (the views are rebuilt every 30 minutes), read
    from the build state as the store's own role (``scoped_read``'s ``after``)."""
    if not views:
        return None
    from operating.pg.comms_identity import TABLE_OF   # a per-copy view: its table's build
    got = pg.execute(f"SELECT min(built_at) FROM {bv.SCHEMA}.state WHERE view = ANY(%s)",
                     ([TABLE_OF.get(v, v) for v in views],)).fetchone()
    return got[0] if got else None


_CLAUSE_ENDS = frozenset({
    "where", "group", "order", "having", "limit", "offset", "union", "intersect",
    "except", "window", "fetch", "for", "set", "returning", "values", "select", "with",
})


def _referenced_views(sql: str, known: AbstractSet[str]) -> list[str]:
    """Extract sorted view/table names from ``FROM`` / ``JOIN`` clauses of ``sql`` using
    the SQL tokenizer (``ontology_tools_sql_check._tokens``), never naive regexes that
    misfire on column aliases (``SELECT count(*) AS emails``), column names (``e.records``),
    string literals, or CTEs shadowing a view name (``WITH emails AS (...)``; schema-
    qualified ``biz_sql.emails`` is never shadowed)."""
    if not isinstance(sql, str) or not sql.strip() or not known:
        return []
    try:
        tokens = _tokens(sql)
    except ToolError:
        return []

    def new_frame(*, in_from: bool = False, is_call: bool = False,
                  expect_rel: bool = False, is_cte_body: bool = False) -> dict[str, Any]:
        return {
            "in_from": in_from,
            "in_on": False,
            "is_call": is_call,
            "expect_rel": expect_rel,
            "in_with": False,
            "with_recursive": False,
            "expect_cte": False,
            "after_cte_name": False,
            "saw_as": False,
            "pending_cte": None,
            "is_cte_body": is_cte_body,
            "ctes": set(),
        }

    stack: list[dict[str, Any]] = [new_frame()]
    found: set[str] = set()
    n = len(tokens)
    idx = 0
    while idx < n:
        kind, tok = tokens[idx]
        frame = stack[-1]

        # Handle CTE declarations inside WITH [RECURSIVE] cte [(cols)] AS [NOT] [MATERIALIZED] (...)
        if frame["in_with"] and not frame["is_call"]:
            if frame["expect_cte"]:
                if kind == "word" and tok.lower() == "recursive":
                    frame["with_recursive"] = True
                    idx += 1
                    continue
                if kind in ("word", "qident"):
                    cte_name = tok.lower()
                    if frame["with_recursive"]:
                        frame["ctes"].add(cte_name)
                    else:
                        frame["pending_cte"] = cte_name
                    frame["expect_cte"] = False
                    frame["after_cte_name"] = True
                    frame["saw_as"] = False
                    idx += 1
                    continue
                frame["in_with"] = False
                frame["expect_cte"] = False
            elif frame["after_cte_name"]:
                if kind == "punct" and tok == "(" and not frame["saw_as"]:
                    # Optional CTE column list: ``WITH cte(a, b) AS (...)`` — skip to matching ')'
                    depth = 1
                    idx += 1
                    while idx < n and depth > 0:
                        if tokens[idx] == ("punct", "("):
                            depth += 1
                        elif tokens[idx] == ("punct", ")"):
                            depth -= 1
                        idx += 1
                    continue
                if kind == "word" and tok.lower() == "as":
                    frame["saw_as"] = True
                    idx += 1
                    continue
                if kind == "word" and tok.lower() in ("not", "materialized") and frame["saw_as"]:
                    idx += 1
                    continue
                if kind == "punct" and tok == "(" and frame["saw_as"]:
                    frame["after_cte_name"] = False
                    frame["saw_as"] = False
                    stack.append(new_frame(is_cte_body=True))
                    idx += 1
                    continue
                frame["in_with"] = False
                frame["after_cte_name"] = False
                frame["saw_as"] = False

        if kind == "punct" and tok == "(":
            prev = tokens[idx - 1] if idx else ("", "")
            nxt = tokens[idx + 1] if idx + 1 < n else ("", "")
            nxt_low = nxt[1].lower() if nxt[0] == "word" else ""
            is_subquery = nxt_low in ("select", "with", "values")
            is_call = (
                not is_subquery
                and prev[0] in ("word", "qident")
                and not (prev[0] == "word" and prev[1].lower() in SYNTAX)
                and not (prev[0] == "word" and prev[1].lower() == "as")
            )
            if is_subquery:
                if frame["expect_rel"]:
                    frame["expect_rel"] = False
                stack.append(new_frame())
            elif frame["expect_rel"] and not is_call:
                # Parenthesized join expression: ``FROM (a JOIN b ON ...)``
                frame["expect_rel"] = False
                stack.append(new_frame(in_from=True, expect_rel=True))
            else:
                stack.append(new_frame(is_call=is_call))
            idx += 1
            continue
        if kind == "punct" and tok == ")":
            popped = stack.pop() if len(stack) > 1 else None
            idx += 1
            if popped is not None and popped["is_cte_body"] and stack[-1]["in_with"]:
                parent = stack[-1]
                if parent["pending_cte"] is not None:
                    parent["ctes"].add(parent["pending_cte"])
                    parent["pending_cte"] = None
                if idx < n and tokens[idx] == ("punct", ","):
                    parent["expect_cte"] = True
                    idx += 1
                else:
                    parent["in_with"] = False
            continue
        if frame["is_call"]:
            # Inside a function call (e.g. ``extract(day FROM received_at)``): ignore
            # everything except nested scalar subqueries handled at '(' above.
            idx += 1
            continue
        if kind == "punct" and tok == ",":
            if frame["in_from"] or frame["in_on"]:
                frame["in_from"] = True
                frame["in_on"] = False
                frame["expect_rel"] = True
            idx += 1
            continue
        if kind == "word":
            low = tok.lower()
            if low == "with" and (idx == 0 or tokens[idx - 1] == ("punct", "(")):
                frame["in_with"] = True
                frame["with_recursive"] = False
                frame["expect_cte"] = True
                frame["after_cte_name"] = False
                frame["saw_as"] = False
                frame["in_from"] = False
                frame["in_on"] = False
                frame["expect_rel"] = False
                idx += 1
                continue
            if low == "from":
                prev = tokens[idx - 1] if idx else ("", "")
                if not (prev[0] == "word" and prev[1].lower() == "distinct"):
                    frame["in_from"] = True
                    frame["in_on"] = False
                    frame["expect_rel"] = True
                idx += 1
                continue
            if low == "join":
                frame["in_from"] = True
                frame["in_on"] = False
                frame["expect_rel"] = True
                idx += 1
                continue
            if low in ("on", "using"):
                if frame["in_from"]:
                    frame["in_from"] = False
                    frame["in_on"] = True
                    frame["expect_rel"] = False
                idx += 1
                continue
            if low in _CLAUSE_ENDS:
                frame["in_from"] = False
                frame["in_on"] = False
                frame["expect_rel"] = False
                idx += 1
                continue
            if frame["expect_rel"] and low in ("only", "lateral"):
                idx += 1
                continue
        if frame["expect_rel"] and kind in ("word", "qident"):
            # Schema-qualified relation ``schema.rel`` (never CTE-shadowed) or bare ``rel``.
            nxt = tokens[idx + 1] if idx + 1 < n else ("", "")
            nxt2 = tokens[idx + 2] if idx + 2 < n else ("", "")
            if nxt == ("punct", ".") and nxt2[0] in ("word", "qident"):
                rel = nxt2[1].lower()
                after_rel = tokens[idx + 3] if idx + 3 < n else ("", "")
                # a source system's own relation (``portal.batches``) is no view of that name
                if after_rel != ("punct", "(") and rel in known \
                        and tok.lower() not in raw_sources.VIEW_SCHEMAS:
                    found.add(rel)
                frame["expect_rel"] = False
                idx += 3
                continue
            if nxt != ("punct", "("):
                rel = tok.lower()
                shadowed = any(rel in f["ctes"] for f in stack)
                if rel in known and not shadowed:
                    found.add(rel)
            frame["expect_rel"] = False
            idx += 1
            continue
        idx += 1
    return sorted(found)


from operating.ontology_tools_sql_catalog import (  # noqa: F401  (re-exported)
    RULES, RULES_GENERIC, RULES_TAIL, RULES_BASE, GENERIC_ABOUT, GENERIC, COMMS_DERIVED_ABOUT,
    COMMS_DERIVED, SNAPSHOT_TABLES, GENERIC_TABLES, _CATALOG, CATALOG_KEYS,
    catalog_keys, catalog_lines, _SERVED, SERVED_RECHECK_SECONDS, served_views, _dictionary)

_SNAPSHOT_VIEWS = tuple(dict.fromkeys((*SNAPSHOT_TABLES, "daily_changes")))


def register(table: dict[str, dict[str, Any]], base: Any, runtime: Any = None) -> SqlTool:
    """plx.sql on a host tool table; ``runtime``: the case runtime whose state the source
    systems' copies are marked under (``raw_sources``; as ``source_rows.register``)."""
    from ontology import raw_markings
    state_dir = getattr(runtime, "state_dir", None)
    tool = SqlTool(base, state_dir if isinstance(state_dir, (str, Path)) else None,
                   raw_markings.state_dirs_of(runtime))
    if TOOL_NAME in table:
        raise ValueError(f"tool already registered: {TOOL_NAME}")
    table[TOOL_NAME] = dict(TOOL, handler=lambda arguments, actor: tool.call(
        TOOL_NAME, arguments, actor))
    # the simple Ask's plx.search / plx.open over mail and Teams (``ontology_tools_search``)
    table[COMMS_SEARCH] = {"name": COMMS_SEARCH, "handler": lambda arguments, actor:
                           tool.guarded(tool.comms_search, arguments, actor)}
    table[COMMS_OPEN] = {"name": COMMS_OPEN, "handler": lambda arguments, actor:
                         tool.guarded(tool.comms_open, arguments, actor)}
    table[RECORDS_SEARCH] = {"name": RECORDS_SEARCH, "handler": lambda arguments, actor:
                             tool.guarded(tool.records_search, arguments, actor)}
    return tool


__all__ = ["COMMS_OPEN", "COMMS_SEARCH", "RECORDS_SEARCH", "TOOL", "TOOL_NAME", "TOOL_NAMES", "Door", "Grant", "SqlTool",
           "RESULTS", "check", "reader_door", "reader_grant", "register", "scoped_read"]
