"""The ontology tools of one case runtime and actor: store, read policy, live fallback.

``case_host_tools`` builds the ``OntologyTools`` a case host (``operating/mcp_server.py``)
and the in-process case opener (``operating/case_workspace_live.py``) serve for one actor:

* the store: a built projection (``--ontology-store``), or an empty projection of the
  compiled schema when none was ever built, so the host is never blind (a filter or listing
  ``plx.find`` on it answers ``complete: false`` with a ``projection_not_built`` gap); a
  state folder whose committed generation's SQLite store is gone, read without
  ``PLX_ONTOLOGY_PG=only``, is refused (``no_projection_store``), never served empty;
* ``sources``: find-live's ``ontology.resolve.SourceResolver`` over the readers the
  runtime already holds (the source mirror, and Business Central when configured).
  ``plx.find`` falls back to it when the store has no visible match: the typed keys of
  the query are read live where the policy grants the actor, projected into a
  throw-away store by the one projector, and answered by the unchanged find logic
  (``OntologyTools._find_sources``; a live no-match is never ``absent_in_source``);
* the policy (``case_host_policy``): the same audiences the readers enforce. BC units a
  built store holds (a BC capture projected by ``ontology.project_bc.BcCaptures``) are
  decided by the live audience too, with or without a configured BC reader, so a BC
  projection is served on its own. Teams channel and chat units a built store holds
  (``ontology.project_graph.TeamsCaptures``) are granted by the live audience too, and each
  ``teams-channel://`` or ``teams-chat://`` row passes the item gate:
  ``CaseRuntime.resolve_citation`` against the host's Teams capture (the reader in the
  conversation's captured membership), the same read the claim gate makes. Brain
  knowledge units a built store holds (``brain:<namespaceKey>``,
  ``ontology.project_knowledge.KnowledgeCaptures``) are granted by the host's namespace
  authority (``integrations.knowledge_source.NamespaceAuthority``, re-read every call;
  personal namespaces never; no authority, or one unreadable or malformed: nobody).

A persistent host publishes each projection generation by renaming a new file over
the store path (``operating.host._publish``). ``CaseHostTools.request`` scopes one
request: entering it reopens the store when the path names another file than the one
open, so every request runs wholly on one generation and the next one on the newest
(its digest, freshness and stale labels are that generation's).

``plx.identity``, ``plx.documents`` and ``plx.read`` (``operating.ontology_tools_evidence``)
are reachable through ``CaseHostTools.call`` and ``CaseHostTools.register`` under the same
per-call policy; ``plx.read`` and the operator originals of ``plx.documents`` read through
the runtime's own audience-checked readers (``RuntimeCitations``).

``plx.object`` and ``plx.around``/``plx.timeline`` read the projection store only. An
object id that ``plx.find`` found live is not in it (its throw-away store is discarded
after the answer), so they answer ``object_not_found`` / nothing reached for it; the
candidate's ``matched.raw.origin.citation`` is the cited source row, readable with
``plx.source_citation`` and citable on a case.

``plx.object`` answers one ``object_not_found`` for an absent, withheld or broken object,
so the answer is no existence oracle. ``CaseHostTools.not_found_reason`` types that answer
for an operator's check (``scripts/object_workspace_probe.py``), never for a reader:
``withheld`` (the reader's grant, markings or item gate), ``no_current_version``,
``gate_error`` or ``absent`` (``NOT_FOUND_REASONS``).
"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
import dataclasses
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import time
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

from ontology import private_tmp
from . import audience_names as _audience_names
from .kept_policy import KeptPolicies
from .ontology_tools import OntologyTools, StoreReader, shared_schema
from .ontology_tools_identity import _error
from .ontology_tools_policy import (_ITEM_ACL_SCHEMES, TOOL_NAMES, ReadPolicy, _envelope_bytes,
                                    load_contracts)
from .ontology_tools_results import item_gate_from_case_runtime
from .ontology_host_bc import _BC_HANDLE_RANGES, ListingAsked, store_bc_units  # noqa: F401

# Why plx.object answers object_not_found (``CaseHostTools.not_found_reason``).
NOT_FOUND_REASONS = ("withheld", "no_current_version", "gate_error", "absent")


class NoProjectionStore(RuntimeError):
    """The host has no store to serve (``no_projection_store``): never an empty one in
    its place, which answers every record "not in the projection" as if it were read."""
    code = "no_projection_store"


def missing_projection_store(store_path: str | Path | None, runtime: Any) -> str | None:
    """Why a host that does not read Postgres alone (``PLX_ONTOLOGY_PG`` other than
    ``only``) has no projection store to serve, else None. A store path that is no file;
    or no store path while the runtime's state folder names a committed generation
    (``projection/CURRENT``) whose SQLite store (``projection/ontology.sqlite``) is gone:
    the SQLite generations are retired and that host serves Postgres only. A state
    folder with no committed generation (a fixture, a host before its first build) keeps
    the empty placeholder store."""
    if store_path is not None:
        return None if Path(store_path).is_file() else \
            "the ontology store path is not a file"
    state = getattr(runtime, "state_dir", None)
    if not isinstance(state, (str, Path)):
        return None
    projection = Path(state) / "projection"
    if (projection / "CURRENT").is_file() and not (projection / "ontology.sqlite").is_file():
        return ("the state folder names a projection generation whose SQLite store is "
                "gone, and Postgres is not configured as the store (PLX_ONTOLOGY_PG=only)")
    return None


def _review_store_gap(result: Any, error: Any, contract: Mapping[str, Any] | None,
                      max_bytes: int) -> Any:
    """``result`` of a call that read the review store as no reviews because it could not
    be read (``error``: ``build_steps.ReviewStoreUnreadable``): its ``gaps`` lead with a
    ``review_store_unreadable`` gap (within the tool's ``maxItems`` and ``max_bytes``, the
    last gaps giving way) and a complete answer is incomplete for that reason, so neither
    reads as "nobody reviewed this". An error result, or an answer with neither field, is
    returned as it is."""
    if not isinstance(result, dict) or "error" in result:
        return result
    out = dict(result)
    completeness = out.get("completeness")
    if isinstance(completeness, dict) and completeness.get("complete") is True:
        out["completeness"] = dict(completeness, complete=False, reason=error.code)
    if isinstance(out.get("gaps"), list):
        caps = [shape.get("properties", {}).get("gaps", {}).get("maxItems")
                for shape in (contract or {}).get("output", {}).get("oneOf", ())]
        cap = min((c for c in caps if isinstance(c, int)), default=None)
        gap = {"state": "inaccessible", "reason": error.code, "subject": error.path.name,
               "detail": "the review store is there but could not be read: this answer "
                         "holds none of its reviews (accepted or rejected links, reviewed "
                         "aliases, value reviews)"}
        out["gaps"] = [gap, *out["gaps"]][:cap]
        while len(out["gaps"]) > 1 and _envelope_bytes(out) > max_bytes:
            out["gaps"] = out["gaps"][:-1]
    return out


def table_tool_names() -> frozenset[str]:
    """The tools ``tool_table`` serves (``CaseHostTools.table``): none may be registered
    over them (``CaseHostTools.register_tool``)."""
    from . import (meeting_agenda, ontology_query, ontology_tools_changes, page_reads,
                   ontology_tools_business, ontology_tools_investigate,
                   ontology_tools_process, ontology_tools_sql, ontology_tools_table, ontology_tools_traverse,
                   source_live, source_rows)
    return (frozenset(TOOL_NAMES) | frozenset(ontology_tools_traverse.TOOL_NAMES)
            | frozenset(ontology_tools_process.TOOL_NAMES) | frozenset(ontology_tools_investigate.TOOL_NAMES)
            | frozenset(meeting_agenda.TOOL_NAMES) | frozenset(ontology_tools_changes.TOOL_NAMES)
            | frozenset(ontology_query.TOOL_NAMES) | frozenset(ontology_tools_table.TOOL_NAMES)
            | frozenset(ontology_tools_business.TOOL_NAMES) | frozenset(ontology_tools_sql.TOOL_NAMES)
            | frozenset({
                page_reads.TOOL_NAME, ontology_tools_sql.COMMS_SEARCH,
                ontology_tools_sql.COMMS_OPEN, ontology_tools_sql.RECORDS_SEARCH,
                source_rows.TOOL_NAME, source_live.TOOL_NAME}))


class _LazyProcess:
    """``plx.process`` for a tool table, its graphs loaded on the first call: a broken
    graph is that call's error, never a failure of the table's other tools."""

    def __init__(self, tools: OntologyTools) -> None:
        self.base, self.contracts = tools, tools.contracts
        self._process: Any = None

    def call(self, name: str, arguments: Any, actor: Any) -> dict[str, Any]:
        if self._process is None:
            from .ontology_tools_process import ProcessTools
            self._process = ProcessTools(self.base)
        return self._process.call(name, arguments, actor)


def tool_table(tools: OntologyTools, runtime: Any, *,
               schema: Any = None, follow_ups: Any = None,
               label_reserve: int = 0, documents: Any = None) -> dict[str, dict[str, Any]]:
    """The generic tools over ``tools`` as one host tool table (name -> spec with
    ``handler(arguments, actor)``): plx.schema/find/object, plx.around/timeline,
    plx.process and plx.investigate, which dispatches its plans through this same table
    (so a three_way_match plan gets plx.process's verdicts) and checks its claims
    against the runtime's per-reader citation reads (``CaseRuntime.resolve_citation``) and
    proves a linked set whole only within the reader's policy (``read_scope``).
    ``follow_ups``: plx.investigate's follow-up recorder
    (``ontology_tools_investigate.follow_up_recorder``; none: the option is refused).
    ``label_reserve``: the bytes the host's labels add to a result after plx.investigate
    answers (``InvestigateTools``), kept free by its pages. ``documents``: the host's
    ``plx.read`` ``(handle, actor) -> result`` its engines read message text through (none:
    they read none). Every handler reads under ``tools.policy`` as the caller set it for
    this call."""
    from . import (ontology_tools, ontology_tools_evidence, ontology_tools_investigate,
                   ontology_tools_process, ontology_tools_traverse)
    from . import ontology_tools_investigate_host
    from . import ontology_tools_results
    table: dict[str, dict[str, Any]] = {}
    ontology_tools_results.register(table, tools)
    traverse = ontology_tools_traverse.TraverseTools(tools)
    # The store facts every reader's plx.around / plx.timeline needs: loaded from beside
    # the store file (``facts_path``: a build keeps them before it serves a generation);
    # when they are not there, read in the background by worker processes while the
    # table serves, never on the request path (``TraverseTools.prime_lazily``).
    traverse.prime_lazily(cell_families=ontology_tools_evidence.STORE_DOCUMENT_FAMILIES)
    ontology_tools_traverse.register(table, traverse)
    ontology_tools_process.register(table, _LazyProcess(tools))
    ontology_tools_investigate.register(table, ontology_tools_investigate.InvestigateTools(
        table, contracts=tools.contracts, schema=schema if schema is not None else tools.schema,
        rows=ontology_tools_investigate.citation_rows(
            runtime, held_markings=lambda actor: tools.policy.held_markings(actor)),
        scope=ontology_tools_investigate_host.read_scope(tools),
        captured=ontology_tools_investigate_host.capture_claims(tools),
        complete=ontology_tools_investigate_host.relation_complete(tools), follow_ups=follow_ups,
        reviews=traverse.review,
        held_markings=lambda actor: tools.policy.held_markings(actor),
        landed_actuals=landed_actuals_of(runtime),
        line_prices=ontology_tools_investigate_host.line_prices(tools),
        people=people_directory_of(runtime),
        documents=documents,
        label_reserve=label_reserve))
    # plx.around modes what_if / why over this same table (operating/ontology_tools_impact.py)
    from . import ontology_tools_impact
    ontology_tools_impact.register(table, traverse, contracts=tools.contracts,
                                   schema=schema if schema is not None else tools.schema)
    # plx.agenda: a meeting's agenda read through this same table (operating/meeting_agenda.py).
    from . import meeting_agenda
    meeting_agenda.register(table, schema if schema is not None else tools.schema,
                            held_markings=lambda actor: tools.policy.held_markings(actor),
                            follow_ups=getattr(runtime, "state_dir", None)
                            if isinstance(getattr(runtime, "state_dir", None), (str, Path))
                            else None)
    # plx.changes: what changed since a time, over this table's store and read policy.
    from . import ontology_tools_changes
    ontology_tools_changes.register(table, tools, prime=True)
    # plx.query: one composable read (resolve, traverse, filter, aggregate) over this table.
    from . import ontology_query
    ontology_query.register(table, tools)
    # plx.table: one computed read (filter, group, count, sum, rank, list) in Postgres.
    from . import ontology_tools_table
    ontology_tools_table.register(table, tools)
    # plx.business: one read over a curated business view (biz.<view>), each thing once.
    from . import ontology_tools_business
    ontology_tools_business.register(table, tools)
    # plx.sql: read-only SELECT over reader-scoped business views.
    from . import ontology_tools_sql
    sql_tool = ontology_tools_sql.register(table, tools, runtime)
    from . import page_reads   # plx.page: a page's named reads through plx.sql's door (API only)
    page_reads.register(table, tools, sql_tool)
    # plx.source: the captured source rows themselves, through the person's door (internal:
    # the Ask workspace's broker calls it, ``operating.ask_shell``)
    from . import source_live, source_rows
    source_rows.register(table, tools, runtime)
    # plx.live: a source read now, GET-only, through the same doors (the broker only)
    source_live.register(table, tools, runtime)
    return table


def aggregate_modes(table: Mapping[str, dict[str, Any]], tools: OntologyTools, *,
                    prime: bool = True, store_path: Any = None) -> dict[str, dict[str, Any]]:
    """The modes of ``plx.aggregate`` (a call naming ``mode``), apart from the table:
    plx.aggregate itself is served by ``CaseHostTools`` (``AggregateTools``), never by the
    table, so a mode registered on the table would never be reached. ``cash_forecast``:
    13 weeks of expected cash, its book read in the background from now (``prime``);
    ``quote_conversion`` and ``cross_sell``: the sales book (``operating.proactive_sales``),
    read in the background from now too; ``margin_variance``: a margin change split into
    price, material cost, returns/credits and mix from the checked order margins, read
    through ``table`` as the caller; ``who_knows``: per person, what they correspond about
    and what waits on them, counts only, people exclusion first; ``demand_forecast``:
    invoiced quantities forecast per item, its history read on the first question of a
    day; ``business_documents``: what customers and suppliers send in sheets and documents
    (``operating.business_documents``), people exclusion first; ``qc_compliance``: the
    quality checks, production schedule slots and held batches for a quality_controlled
    reader (``operating.qc_compliance``), its book read on the first question of a day.
    Each wraps the one before:
    a call naming its mode is its own, any other goes on, and one naming no known mode is
    refused. ``store_path``: the projection path the host serves (``served_path``: the
    books' store and people exclusion on Postgres, which lists no database file)."""
    from . import (business_documents, cash_forecast, demand_forecast, margin_variance,
                   proactive_sales, qc_compliance, who_knows)
    if store_path is not None and getattr(tools, "served_path", None) is None:
        tools.served_path = store_path   # type: ignore[attr-defined]

    def unknown(arguments: Any, actor: Any) -> dict[str, Any]:
        return _error("invalid_input", "mode must be cash_forecast, demand_forecast, "
                      "margin_variance, quote_conversion, cross_sell, who_knows, "
                      "business_documents or qc_compliance")
    modes: dict[str, dict[str, Any]] = {"plx.aggregate": {"name": "plx.aggregate",
                                                          "handler": unknown}}
    cash_forecast.register(modes, tools, prime=prime, other_modes=True)
    proactive_sales.register(modes, tools, prime=prime)
    margin_variance.register(modes, tools, calls=table)
    who_knows.register(modes, tools)
    # demand_forecast: invoiced quantities per item (or customer and item) forecast 3 months
    # or 13 weeks ahead (operating/demand_forecast.py); its history is read on the first
    # question of a day, never at start.
    demand_forecast.register(modes, tools)
    business_documents.register(modes, tools)
    qc_compliance.register(modes, tools)
    return modes


# How long ``prime_unbound`` waits for store facts read in the background before it
# leaves them to the first call that needs them (which then waits for that same read).
UNBOUND_FACTS_WAIT_SECONDS = 1800.0


def prime_unbound(store_path: str | Path, *, tenant: str = "unbound",
                  wait: float = UNBOUND_FACTS_WAIT_SECONDS) -> dict[str, Any]:
    """Every reader-independent preparation a host's first call otherwise makes, done
    before the host knows its reader (a warm host, ``mcp_server._bind_warm_ticket``): the
    compiled schema; the served store's facts (``TraverseTools.prime``: its audiences,
    gated handles, event types and document cell spans) and audience keys; the row-delta
    overlay's layers (their owned ids, audience keys and which layer serves each id) and
    each layer's store facts. Facts kept beside a store file are loaded; a store file
    whose facts are not kept yet has them read now by worker processes and kept for
    every later process (one read per file across processes), and this waits for that
    read at most ``wait`` seconds. Everything is kept per process by file identity, so the
    session the host serves next finds it; nothing here names, grants or reads for a
    reader (the policy grants nothing; no live source is asked). Never raises: what
    failed is read by the call that needs it, as before. Returns what was primed
    (counts and states only)."""
    from . import delta_overlay
    from .ontology_tools_evidence import STORE_DOCUMENT_FAMILIES
    from .ontology_tools_traverse import TraverseTools, kept_audience_keys
    from .pg import ontology_reader

    out: dict[str, Any] = {"store": "absent", "layers": 0, "layers_kept": 0}
    if store_path is None or not Path(store_path).is_file():
        return out
    families = STORE_DOCUMENT_FAMILIES
    reader = overlay = None
    try:
        schema = shared_schema()
        if ontology_reader.serves(store_path):
            out["store"] = "postgres"   # its reader holds its facts itself: per process
            return out
        reader = StoreReader.open(store_path)
        tools = OntologyTools(reader, ReadPolicy(tenant, {}), schema=schema)
        kept_audience_keys(reader)
        traversals = [TraverseTools(tools)]
        traversals[0].prime_lazily(cell_families=families)
        pointer = delta_overlay.pointer_path(store_path)
        stamp = delta_overlay.pointer_stamp(pointer)
        overlay = None if stamp is None else delta_overlay.open_overlay(pointer, stamp, tools)
        for layer in overlay.layers if overlay is not None else ():
            traversals.append(layer.traverse)   # primes it (kept, or read in the background)
        out["layers"] = len(traversals) - 1
        end = time.monotonic() + wait
        loaded = []
        for traverse in traversals:
            pending = getattr(traverse, "_pending", None)
            if pending is not None:
                pending[2].wait(max(0.0, end - time.monotonic()))
            # the facts into this process's kept facts (``_load_facts``): True once kept
            loaded.append(traverse.prime_lazily(cell_families=families))
        out["store"] = "kept" if loaded[0] else "unprimed"
        out["layers_kept"] = sum(loaded[1:])
    except Exception as error:  # noqa: BLE001 - a warm-up never fails a host
        out["error"] = type(error).__name__
    finally:
        if overlay is not None:
            overlay.close()
        if reader is not None:
            try:
                reader.conn.close()
            except Exception:  # noqa: BLE001
                pass
    return out


def people_directory_of(runtime: Any) -> Any:
    """The people directory provider of a runtime (``operating.people_graph.directory_of``:
    its people guard and mail capture, read anew per call), or None for a runtime with no
    state directory: the people engines then name nobody (fail closed)."""
    if not isinstance(getattr(runtime, "state_dir", None), (str, Path)):
        return None
    from .people_graph import directory_of
    return directory_of(runtime)


def landed_actuals_of(runtime: Any) -> Any:
    """The recorded duty and freight charges captured on this host
    (``<state_dir>/landed-actuals``, ``duty_actual.ActualsFile``), or None for a runtime with no
    state directory. A host without the capture answers LANDED_ACTUALS_NOT_CAPTURED, a named
    gap, never 'no charge'."""
    state_dir = getattr(runtime, "state_dir", None)
    if not isinstance(state_dir, (str, Path)):
        return None
    from .duty_actual import ActualsFile
    return ActualsFile.under(state_dir)


def live_lookups(runtime: Any, *, bc: bool = True,
                 bc_books: Mapping[str, str] | None = None,
                 max_staleness: float | None = None,
                 captured_bound: float | None = None,
                 freshness_clock: Callable[[], Any] | None = None) -> dict[str, Any]:
    """``SourceLookup`` per source family over the runtime's own readers (GET only);
    ``max_staleness`` bounds the age of the mirror pages the Portal lookup answers from;
    ``captured_bound``: the mirror is the host's ingest capture, never refreshed here,
    stale past that age (``MirrorLookup``)."""
    from ontology.resolve import BcLookup, MirrorLookup
    lookups: dict[str, Any] = {"portal_api": MirrorLookup(
        runtime.mirror, max_staleness=max_staleness, captured_bound=captured_bound,
        freshness_clock=freshness_clock)}
    live = getattr(runtime, "live", None)
    if bc and live is not None and live.bc is not None:
        lookups["bc"] = BcLookup(live.bc, actor_for=runtime.employee_gate, books=bc_books)
    return lookups


_BC_UNITS: dict[Any, dict[str, str]] = {}
_BC_UNITS_LOCK = threading.Lock()


def served_bc_units(reader: StoreReader, identity: Any) -> dict[str, str]:
    """``store_bc_units`` of a served generation, read once per process per generation
    (``identity``: its file's ``_file_stamp``, device, inode, modification time and size
    with its write-ahead log's, or a Postgres store's state stamp; never the inode alone:
    a removed file frees its inode for the next file, which may be another generation's,
    whose BC records the old units then deny); None: read every time."""
    if identity is None:
        return store_bc_units(reader)
    with _BC_UNITS_LOCK:
        held = _BC_UNITS.get(identity)
    if held is None:
        held = store_bc_units(reader)
        with _BC_UNITS_LOCK:
            _BC_UNITS.clear()   # one served generation at a time
            _BC_UNITS[identity] = held
    return dict(held)


def case_host_policy(runtime: Any, actor: Any, schema: Any, *,
                     audience_keys: Iterable[str] = (),
                     bc_lookup: Any = None,
                     bc_units: Mapping[str, str] | None = None,
                     knowledge_namespaces: str | Path | None = None,
                     marking_grants: Mapping[str, frozenset[str]] | None = None,
                     staff_units: Mapping[str, Any] | None = None
                     ) -> ReadPolicy:
    """The actor's ``ReadPolicy`` from the audiences the readers enforce, decided now
    and default deny: ``api:<relation>`` for every mirror relation the schema binds or
    the store holds (granted when the source-mirror audience lets the actor read it,
    principals and clearance), every BC company/entity-set unit of a schema
    binding (granted when the live audience allows the employee-gated actor; one BC
    companies read), and every BC unit the store holds (``bc_units``: unit ->
    environment, ``store_bc_units``; granted when the live audience allows the
    employee-gated actor every resource of the unit, a line set's header set too, as the
    capture store decides), and every Mission Control audience key the store holds
    (``mc:<scope>/<collection>[/<project>]``, granted when the live audience allows the
    employee-gated actor every resource of it, ``integrations.mc_sources.
    audience_resources``: ``mc:<scope>:<collection>`` and, for a collection MC scopes per
    project, ``mc:<scope>:project:<project>``), and every Teams channel or chat unit the
    store holds (``teams:channel:<team>/<channel>``, ``teams:chat:<chat>``, granted when the
    live audience allows the employee-gated actor the conversation,
    ``teams:channel:<team>:<channel>`` / ``teams:chat:<chat>``; membership is the item
    gate's, per row), and every SharePoint list unit the store holds
    (``sharepoint-list:<site>/<list>``, granted when the live audience allows the
    employee-gated actor the list, ``sharepoint:list:<site>:<list>``; item permissions are
    the item gate's, per row), and every brain knowledge unit the store holds
    (``brain:<namespaceKey>``, granted when the ``plx-knowledge-namespaces/v1`` document at
    ``knowledge_namespaces``, read now, lets the employee-gated actor read the namespace:
    a personal or unknown namespace never, nor any when the document is absent, unreadable
    or malformed). Exact keys only; the BC units are also listed (``ReadPolicy.units``), so
    a reader granted every BC unit the store holds covers BC. A marking is
    held only by the principals the host config grants it (``marking_grants``, checked by
    ``check_marking_grants``); none granted: held by nobody.

    Audience tokens (``PLX_AUDIENCE_TOKENS``, ``operating.crypto.audience``): the store's
    keys are decided as written and the policy is keyed as stored."""
    if _audience_names.ACTIVE:
        from operating.crypto import audience as _audience
        audience_keys = _audience.written_keys(audience_keys)
        bc_units = _audience.written_mapping(bc_units)
        staff_units = _audience.written_mapping(staff_units)
    principals = frozenset(actor.principals)
    full = _full_reader_policy(runtime, actor, principals, audience_keys, bc_units,
                               marking_grants)
    if full is not None:
        return full
    if staff_units is not None:
        staff = _staff_policy(runtime, actor, principals, audience_keys, bc_units,
                              knowledge_namespaces, marking_grants, staff_units)
        if staff is not None:
            return staff
    audience = runtime.mirror._audience()
    grants: dict[str, frozenset[str]] = {}
    relations = set()
    if schema is not None:
        relations = {(b["source"], b["relation"]) for spec in schema.object_types.values()
                     for b in spec.get("bindings", ())}
    mirrored = {relation for source, relation in relations if source == "portal_api"}
    mirrored |= {str(key).partition(":")[2] for key in audience_keys
                 if str(key).startswith("api:")}
    for relation in sorted(mirrored - {""}):
        grants[f"api:{relation}"] = (principals if audience.allows(actor, relation)
                                     else frozenset())
    if bc_lookup is not None:
        from integrations.capture_store import bc_unit
        state, companies, _ = bc_lookup.companies(actor)
        gated = runtime.employee_gate(actor)
        live_audience = runtime.live.audience
        for company in companies if state == "read" else ():
            for source, relation in sorted(relations):
                if source != "bc":
                    continue
                try:
                    resource = bc_lookup.reader.resource(company, relation)
                except ValueError:
                    continue  # an entity set outside the reader's allowlist
                grants[bc_unit(company, relation)] = (
                    principals if live_audience.allows(gated, resource) else frozenset())
    live = getattr(runtime, "live", None)
    if bc_units and live is not None:
        from integrations.capture_store import BC_KIND
        gated = runtime.employee_gate(actor)
        for unit, environment in sorted(bc_units.items()):
            if unit in grants:
                continue
            company, _, entity_set = unit.partition(":")[2].partition("/")
            try:
                path = BC_KIND.canonical_path((environment, company, entity_set, company))
            except ValueError:
                continue  # not a capture unit: never granted
            grants[unit] = (principals if all(live.audience.allows(gated, resource)
                                              for resource in BC_KIND.resources(path))
                            else frozenset())
    mc_units = sorted(str(k) for k in audience_keys if str(k).startswith("mc:"))
    if mc_units and live is not None:
        from integrations.mc_sources import audience_resources
        gated = runtime.employee_gate(actor)
        for unit in mc_units:
            try:
                resources = audience_resources(unit)
            except ValueError:
                continue  # not an MC audience key (or one without its project): never granted
            grants[unit] = (principals if all(live.audience.allows(gated, resource)
                                              for resource in resources) else frozenset())
    teams_units = sorted(str(k) for k in audience_keys if str(k).startswith(_TEAMS_UNITS))
    if teams_units and live is not None:
        from integrations.capture_teams import CHANNEL_KIND, CHAT_KIND
        gated = runtime.employee_gate(actor)
        for unit in teams_units:
            kind = CHANNEL_KIND if unit.startswith(_TEAMS_UNITS[0]) else CHAT_KIND
            # The conversation's parts and a placeholder message id; a unit that does not
            # name exactly one conversation of its kind is never granted.
            parts = unit.partition(":")[2].partition(":")[2].split("/")
            try:
                path = kind.canonical_path((*parts, "0"))
            except ValueError:
                continue
            allowed = kind.unit(path) == unit and all(
                live.audience.allows(gated, resource) for resource in kind.resources(path))
            grants[unit] = principals if allowed else frozenset()
    list_units = sorted(str(k) for k in audience_keys if str(k).startswith(_SHAREPOINT_LIST))
    if list_units and live is not None:
        from integrations.capture_sharepoint_lists import LIST_KIND
        gated = runtime.employee_gate(actor)
        for unit in list_units:
            site, sep, list_id = unit[len(_SHAREPOINT_LIST):].partition("/")
            try:
                path = LIST_KIND.canonical_path((site, list_id, "1"))
            except ValueError:
                continue  # not a list unit: never granted
            allowed = sep and LIST_KIND.unit(path) == unit and all(
                live.audience.allows(gated, resource) for resource in LIST_KIND.resources(path))
            grants[unit] = principals if allowed else frozenset()
    grants.update(_brain_grants(runtime, actor, principals, audience_keys,
                                knowledge_namespaces))
    # A declared full-read grant with its ``finance`` scope holds the finance and price
    # markings (``employee_permissions.full_read_marking_grants``); anyone else: the host's.
    from .employee_permissions import full_read_marking_grants
    gate = getattr(runtime, "employee_gate", None)
    try:
        entitlement = gate.entitlement(actor) if gate is not None else None
    except Exception:  # noqa: BLE001 - a refused or unresolved employee holds no more
        entitlement = None
    # Calendar events, meetings, Planner tasks and transcripts (``integrations.
    # capture_meetings``): every ``meetings:`` unit the store holds is decided here, never
    # left to default deny. A unit is granted when the live audience allows the
    # employee-gated actor every resource of it (a calendar or an organizer's transcripts:
    # ``mail:<oid>``, a plan: ``teams:planner:<plan>``); a calendar or an organizer's unit
    # (a person's mailbox) also needs an owner the people exclusion clears (fail closed: a
    # missing or unavailable guard clears nobody) and to be the reader's own mailbox (its
    # object id the employee's) or a full-read grant over every mailbox (``mail`` scope,
    # ``mail_scope`` ``all``). The item gate still decides each record by its captured ACL
    # (mailbox owner, plan people, participants), on every route (the tools and search:
    # ``ontology_tools._ITEM_ACL_SCHEMES``). A unit whose id is not of its kind's grammar
    # (an object id, a Planner id) is never granted: a key such as ``meetings:plan:*``
    # never acts as a pattern. "Own" is the employee's principal object id only, the key a
    # calendar is captured under; a calendar captured under another id of theirs is not.
    meetings_units = sorted(str(k) for k in audience_keys if str(k).startswith(_MEETINGS))
    if meetings_units and live is not None:
        from integrations.capture_meetings import EVENT_KIND, TASK_KIND, TRANSCRIPT_KIND
        from integrations.people_exclusion import is_object_id
        from .ontology_tools_evidence import people_excluded
        kinds = {"calendar": EVENT_KIND, "plan": TASK_KIND, "organizer": TRANSCRIPT_KIND}
        gated = runtime.employee_gate(actor)
        guard = getattr(runtime, "people_exclusion", None)
        own: set[str] = set()
        every_mailbox = False
        if entitlement is not None and entitlement.actor is not None:
            own = {str(entitlement.principal.object_id).strip().lower()}
            try:
                every_mailbox = entitlement.full_read_covers("mail") \
                    and entitlement.full_read.grant.mail_scope == "all"
            except Exception:  # noqa: BLE001 - an undecidable grant opens no mailbox
                every_mailbox = False
        for unit in meetings_units:
            part, _, owner = unit[len(_MEETINGS):].partition(":")
            kind = kinds.get(part)
            if kind is None or not owner or kind.unit((owner,)) != unit:
                continue  # not a meetings unit: never granted
            try:
                # the unit's id in its kind's grammar (a placeholder record id beside it)
                kind.canonical_path((owner, owner) if kind is TASK_KIND
                                    else (owner, "0", "0")[:kind.path_parts])
            except (ValueError, TypeError):
                continue  # an id outside the grammar (``*``, spaces): never granted
            try:
                allowed = all(live.audience.allows(gated, resource)
                              for resource in kind.resources((owner,)))
            except Exception:  # noqa: BLE001 - an undecidable audience grants nothing
                allowed = False
            if allowed and kind is not TASK_KIND:
                # an excluded person's calendar is theirs (owner-only); the transcripts of a
                # meeting they organised are not (owner 2026-12-13)
                # (an unusable guard still grants neither: fail closed)
                usable = guard is not None and not getattr(guard, "unavailable", True)
                allowed = (is_object_id(owner) and usable
                           and (kind is TRANSCRIPT_KIND or not people_excluded(guard, [owner]))
                           and (owner.lower() in own or every_mailbox))
            grants[unit] = principals if allowed else frozenset()
    # BC is decided unit by unit as mail and SharePoint are: every BC unit the store holds
    # (and every one decided above) is listed, so a reader granted all of them reads the
    # whole family (``covers_family``: a BC record reached through a Portal twin is then
    # proven visible) and one lacking any, a held unit left undecided included, does not.
    units: dict[str, tuple[str, ...]] = {}
    if bc_units:
        units["bc"] = tuple(sorted(set(bc_units) | {k for k in grants if k.startswith("bc:")}))
    if _audience_names.ACTIVE:   # keyed as stored (``case_host_policy``)
        from operating.crypto import audience as _audience
        grants, units = _audience.stored_grants(grants, units)
    return _made(ReadPolicy(actor.tenant, grants,
                            full_read_marking_grants(marking_grants, entitlement), units,
                            unrestricted=entitlement is not None
                            and entitlement.unrestricted()))


def _full_reader_policy(runtime: Any, actor: Any, principals: frozenset[str],
                        audience_keys: Iterable[str], bc_units: Mapping[str, str] | None,
                        marking_grants: Mapping[str, frozenset[str]] | None
                        ) -> ReadPolicy | None:
    """The full reader's policy (the owner and the configured full readers,
    ``EmployeeEntitlement.unrestricted``; business rule 2026-11-02, 2026-11-17): every source
    family granted and every marking held, with no audience read per unit (no mirror, BC
    company, MC, Teams, list or namespace check, and no live GET). Only the people exclusion
    stays: a mailbox, calendar or organizer unit of a person it names (or whose owner is not
    an object id it can decide) is denied by an exact entry, and the item gates still decide
    every record by it. None for anyone else (decided as before) and whenever the
    entitlement or the exclusion cannot be decided now."""
    from .employee_permissions import full_read_marking_grants
    from .ontology_tools_evidence import people_excluded
    from integrations.people_exclusion import is_object_id
    gate = getattr(runtime, "employee_gate", None)
    try:
        entitlement = gate.entitlement(actor) if gate is not None else None
        if entitlement is None or entitlement.unrestricted() is not True:
            return None
        is_owner = entitlement.owner() is True   # the excluded people's units: its alone
        # Mail: every mailbox for a full-mail reader; another full reader's own, their
        # reports' and the staff shared ones (their record
        # access is unchanged). None: no mailbox (the exclusion cannot decide).
        from .employee_mail_audience import ALL, mail_reach
        reach = mail_reach(runtime, entitlement)
    except Exception:  # noqa: BLE001 - undecidable: decided as for anyone
        return None
    guard = getattr(runtime, "people_exclusion", None)
    keys = sorted({str(k) for k in audience_keys})
    # Meetings units are granted one by one (a unit outside its kind's grammar, such as
    # ``meetings:plan:*``, is never a pattern); every other family by its wildcard.
    families = ({k.partition(":")[0] for k in keys if ":" in k} | set(_FULL_READ_FAMILIES)) \
        - {_MEETINGS[:-1]}
    if reach != ALL:
        # a scoped full reader: mailbox by mailbox below; a record seen through several
        # mailboxes (``mail-any:``) is granted to none of them (fail closed)
        families -= {"mail", "mail-any"}
    grants: dict[str, frozenset[str]] = {f"{f}:*": principals for f in sorted(families) if f}
    from integrations.capture_meetings import EVENT_KIND, TASK_KIND, TRANSCRIPT_KIND
    kinds = {"calendar": EVENT_KIND, "plan": TASK_KIND, "organizer": TRANSCRIPT_KIND}
    for key in keys:
        if key.startswith("mail:"):
            owner = key[len("mail:"):]
            if reach != ALL and not (isinstance(reach, frozenset)
                                     and owner.strip().lower() in reach):
                grants[key] = frozenset()
                continue
        elif key.startswith(_MEETINGS):
            part, _, owner = key[len(_MEETINGS):].partition(":")
            kind = kinds.get(part)
            try:
                valid = kind is not None and bool(owner) and kind.unit((owner,)) == key
                if valid:
                    kind.canonical_path((owner, owner) if kind is TASK_KIND
                                        else (owner, "0", "0")[:kind.path_parts])
            except (ValueError, TypeError):
                valid = False
            if not valid:
                continue   # not a meetings unit: never granted
            if kind is TASK_KIND:
                grants[key] = principals   # a plan: its item gate decides each task
                continue
            if reach != ALL and not (isinstance(reach, frozenset)
                                     and owner.strip().lower() in reach):
                # a calendar or an organizer's transcripts are their mailbox's: within a
                # scoped full reader's mail reach only
                grants[key] = frozenset()
                continue
        else:
            continue
        # a person's mailbox or calendar: an excluded person's, the owner's alone; the
        # transcripts of a meeting they organised are read like any (owner 2026-12-13)
        # (an unusable guard grants an organizer unit to nobody but the owner: fail closed)
        theirs = not (key.startswith(_MEETINGS) and part == "organizer")
        unusable = guard is None or getattr(guard, "unavailable", True)
        grants[key] = frozenset() if not is_object_id(owner.strip().lower()) \
            or ((people_excluded(guard, [owner]) if theirs else unusable) and not is_owner) \
            else principals
    units: dict[str, tuple[str, ...]] = {}
    if bc_units:
        units["bc"] = tuple(sorted(bc_units))
    if _audience_names.ACTIVE:   # keyed as stored (``case_host_policy``)
        from operating.crypto import audience as _audience
        grants, units = _audience.stored_grants(grants, units)
    return _made(ReadPolicy(actor.tenant, grants, full_read_marking_grants(
        marking_grants, entitlement), units, unrestricted=True, owner=is_owner))


def _brain_grants(runtime: Any, actor: Any, principals: frozenset[str],
                  audience_keys: Iterable[str], knowledge_namespaces: Any
                  ) -> dict[str, frozenset[str]]:
    """Every brain knowledge unit the store holds, granted when the namespace document
    (read now) lets the employee-gated actor read it; none without a readable document."""
    grants: dict[str, frozenset[str]] = {}
    brain_units = sorted(str(k) for k in audience_keys if str(k).startswith(_BRAIN))
    if brain_units and knowledge_namespaces is not None:
        from integrations.knowledge_source import NamespaceAuthority
        try:
            authority = NamespaceAuthority.from_file(knowledge_namespaces)
        except (OSError, ValueError):
            authority = None  # unreadable or malformed: no namespace is granted
        if authority is not None:
            gated = runtime.employee_gate(actor)
            for unit in brain_units:
                grants[unit] = principals if authority.allows(gated, unit) else frozenset()
    return grants


def _made(policy: ReadPolicy) -> ReadPolicy:
    """With audience tokens on, a policy built in stored form is registered as one
    (``audience.made``: never converted again); off: ``policy`` itself."""
    if not _audience_names.ACTIVE:
        return policy
    from operating.crypto import audience as _audience
    return _audience.made(policy)


def _staff_policy(runtime: Any, actor: Any, principals: frozenset[str],
                  audience_keys: Iterable[str], bc_units: Mapping[str, str] | None,
                  knowledge_namespaces: Any,
                  marking_grants: Mapping[str, frozenset[str]] | None,
                  units: Mapping[str, Any]) -> ReadPolicy | None:
    """A staff reader's policy (``operating.staff_scope``; decision 2026-11-17): a resolved
    employee who is not a full reader reads every business family whole and their own
    mail, chats, OneDrive and calendar, decided once from ``units`` (the precomputed
    ``search.audience_units``) with no live audience call per unit. The people exclusion
    denies every unit naming an excluded person (not usable: business families only).
    Markings stay the host's (``marking_grants``), plus ``STAFF_MARKINGS`` every staff
    reader holds (quality_controlled and the supply-cost purchasing_prices); brain namespaces their document's. None
    for anyone else (a full reader is decided before; a non-employee or an unresolved
    employee is decided as before)."""
    from .employee_permissions import full_read_marking_grants
    from .ontology_tools_evidence import people_excluded
    from .staff_scope import staff_grants
    gate = getattr(runtime, "employee_gate", None)
    try:
        entitlement = gate.entitlement(actor) if gate is not None else None
        if entitlement is None or entitlement.actor is None or entitlement.unrestricted():
            return None
        own = str(entitlement.principal.object_id).strip().lower()
    except Exception:  # noqa: BLE001 - undecidable: decided as before
        return None
    guard = getattr(runtime, "people_exclusion", None)
    usable = guard is not None and not getattr(guard, "unavailable", True)
    keys = [str(k) for k in audience_keys]
    try:
        shared = runtime.staff_shared_mailboxes() if usable else frozenset()
    except Exception:  # noqa: BLE001 - an unreadable capture opens no shared mailbox
        shared = frozenset()
    decided = staff_grants(keys, units, own=own, mailboxes=shared, excluded=(
        (lambda people: people_excluded(guard, sorted(people))) if usable else None))
    grants: dict[str, frozenset[str]] = {
        key: principals if allowed else frozenset() for key, allowed in decided.items()}
    grants.update(_brain_grants(runtime, actor, principals, keys, knowledge_namespaces))
    held: dict[str, tuple[str, ...]] = {}
    if bc_units:
        held["bc"] = tuple(sorted(bc_units))
    for family in ("mail", "sharepoint"):
        listed = [k for k in keys if k.startswith(family + ":")]
        if listed:
            held[family] = tuple(listed)
    markings = full_read_marking_grants(marking_grants, entitlement)
    for marking in STAFF_MARKINGS:   # held by every staff reader (decision 2026-11-17)
        markings[marking] = markings.get(marking, frozenset()) | {
            entitlement.principal.principal}
    if _audience_names.ACTIVE:   # keyed as stored (``case_host_policy``)
        from operating.crypto import audience as _audience
        grants, held = _audience.stored_grants(grants, held)
    return _made(ReadPolicy(actor.tenant, grants, markings, held, staff=True))


# The markings every staff reader holds, one definition for every route (Ask tools,
# plx.sql, pages, exports, Assist workflows): quality_controlled (2026-11-17: no QC
# restriction) and the supply-cost purchasing_prices (2026-12-04: purchase prices and
# costs, price lists, freight/landed and BOM/standard costs; markings.json scoped_markings).
# finance, pii and l5 (pay, bank, GL/cash, AR, sales prices and margins) stay with grants.
STAFF_MARKINGS = ("quality_controlled", "purchasing_prices")


# Every audience family a store serves (``ontology_tools_policy._AUDIENCE_SOURCE``).
_FULL_READ_FAMILIES = ("api", "bc", "mail", "mail-any", "sharepoint", "sharepoint-list",
                       "original", "workbench", "mc", "brain", "teams", "meetings",
                       "org")


# A granted principal: ``<kind>:<name>``, both parts non-empty, no whitespace.
_PRINCIPAL = re.compile(r"[A-Za-z0-9_.-]+:\S+")


def check_marking_grants(value: Any) -> dict[str, frozenset[str]]:
    """The host config's ``marking_grants`` (marking -> the principals who hold it), or
    ValueError: a marking the store does not know, a principal that is not a
    ``<kind>:<name>`` string with both parts non-empty and no whitespace, a wildcard, or
    anything not shaped so. Absent (None):
    nobody holds any marking."""
    from ontology.store_ddl import MARKINGS
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError("marking_grants_invalid")
    out: dict[str, frozenset[str]] = {}
    for marking, principals in value.items():
        if marking not in MARKINGS or not isinstance(principals, list) or any(
                not isinstance(p, str) or "*" in p or not _PRINCIPAL.fullmatch(p)
                for p in principals):
            raise ValueError("marking_grants_invalid")
        out[marking] = frozenset(principals)
    return out


# integrations.capture_teams.CHANNEL_KIND and CHAT_KIND units
_TEAMS_UNITS = ("teams:channel:", "teams:chat:")
_SHAREPOINT_LIST = "sharepoint-list:"  # integrations.capture_sharepoint_lists.LIST_KIND units
_BRAIN = "brain:"  # integrations.knowledge_source.BRAIN_KIND units
_MEETINGS = "meetings:"  # integrations.capture_meetings units (calendar, plan, organizer)


def _file_identity(path: Path) -> tuple[int, int] | None:
    """The file ``path`` names now, or None. A generation is published by renaming a
    new file over the path and never written again, so the inode tells them apart."""
    try:
        found = os.stat(path)
    except OSError:
        return None
    return (found.st_dev, found.st_ino)


def _file_stamp(path: Any) -> tuple | None:
    """A file's state now (device, inode, change time, size) with its write-ahead log's,
    or None for no path; a missing file is ``-1``. Any commit or rename changes it."""
    if path is None:
        return None
    out: list[Any] = []
    for name in (Path(path), Path(f"{path}-wal")):
        try:
            found = os.stat(name)
            out.append((found.st_dev, found.st_ino, found.st_mtime_ns, found.st_size))
        except OSError:
            out.append(-1)
    return tuple(out)


# The longest one answer's reads keep the policy decided at its start (``policy_pinned``).
POLICY_PIN_SECONDS = 120.0
# How often a host asks whether Postgres holds the served generation (``_store_moved``).
PG_CHECK_SECONDS = 30.0


# The delta overlay's layers are read side by side (``_each_layer``): a find reads every
# layer, up to ``delta.MAX_LAYERS``, and one after another they cost seconds per find.
LAYER_WORKERS = max(2, min(16, os.cpu_count() or 2))
_LAYER_POOL: Any = None
_LAYER_POOL_LOCK = threading.Lock()


def _layer_pool() -> Any:
    global _LAYER_POOL
    with _LAYER_POOL_LOCK:
        if _LAYER_POOL is None:
            from concurrent.futures import ThreadPoolExecutor
            _LAYER_POOL = ThreadPoolExecutor(LAYER_WORKERS, thread_name_prefix="plx-layer")
        return _LAYER_POOL


# Seconds of a plx.find's limit left below which its delta layers are not asked: the
# served answer returns with the overlay-unmerged gap instead of a timeout with nothing.
OVERLAY_MARGIN_SECONDS = 6.0
# A layer that failed to open is tried again on a request at least this long after the
# failure (HOST-001), the pointer unchanged; a new pointer is tried at once.
OVERLAY_RETRY_SECONDS = 30.0
_OWNED_TYPES: dict[int, tuple[frozenset[str], frozenset[str]]] = {}
_OWNED_TYPES_LOCK = threading.Lock()


def _owned_types(owned: frozenset[str]) -> frozenset[str]:
    """The object types of a layer's owned ids (kept per owned set: a layer's ownership is
    fixed while it is open)."""
    with _OWNED_TYPES_LOCK:
        kept = _OWNED_TYPES.get(id(owned))
        if kept is not None and kept[0] is owned:
            return kept[1]
    types = frozenset(str(oid).split(":", 1)[0] for oid in owned)
    with _OWNED_TYPES_LOCK:
        if len(_OWNED_TYPES) > 4096:
            _OWNED_TYPES.clear()
        _OWNED_TYPES[id(owned)] = (owned, types)
    return types


def _layers_for(layers: Sequence[Any], arguments: Mapping[str, Any]) -> list[Any]:
    """The layers a ``plx.find`` must ask. A filter listing of one object type (no query
    text: its candidates are records of that type only) cannot be changed by a layer that
    owns no record of the type: the merge drops only owned ids and adds only served ones
    (``delta_overlay.merge_find``), so such a layer is not asked (measured 11-07: a
    Shipment date-filter find re-ran its scan in every one of 50+ layers). Any other
    find asks every layer."""
    object_type = arguments.get("object_type")
    if not isinstance(object_type, str) or not object_type or arguments.get("query") \
            or not arguments.get("filters"):
        return list(layers)
    return [layer for layer in layers if object_type in _owned_types(layer.owned)]


def _each_layer(layers: Sequence[Any], read: Callable[[Any], Any]) -> list[Any]:
    """``read(layer)`` of every layer, in the layers' order, read side by side: the
    calling thread reads too, taking the next unread layer, so a busy (or nested) pool
    never holds it back; each read runs in a copy of the caller's context (its deadline,
    its run's reader decisions). Any read's exception is raised once every read ended."""
    import contextvars
    count = len(layers)
    if count < 2:
        return [read(layer) for layer in layers]
    out: list[Any] = [None] * count
    failed: list[BaseException] = []
    taken = iter(range(count))
    taking = threading.Lock()
    context = contextvars.copy_context()

    def drain() -> None:
        while True:
            with taking:
                index = next(taken, None)
            if index is None:
                return
            try:
                out[index] = context.copy().run(read, layers[index])
            except BaseException as error:  # noqa: BLE001 - raised to the caller below
                failed.append(error)

    pool = _layer_pool()
    helpers = [pool.submit(drain) for _ in range(min(count, LAYER_WORKERS) - 1)]
    drain()
    for helper in helpers:
        if not helper.cancel():   # one never started has nothing left to read
            helper.result()
    if failed:
        raise failed[0]
    return out


_SCHEMA_LOCK = threading.Lock()   # ``CaseHostTools.schema``: one compile at a time


def _schema_lock_after_fork() -> None:
    # a child forked while another thread compiled would otherwise inherit it held
    global _SCHEMA_LOCK
    _SCHEMA_LOCK = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_schema_lock_after_fork)


class CaseHostTools:
    """``OntologyTools`` for one runtime with the live fallback, plus the temporary
    directory holding the empty store and the resolver's throw-away stores. ``tools`` is
    built on first use; ``call`` decides the read policy again for every call (the
    audiences are re-read; a successful BC company listing is reused, a failed one is
    read again next call), so a revocation applies at once."""

    def __init__(self, runtime: Any, actor: Any, *, store_path: str | Path | None = None,
                 schema: Any = None, grammar: Any = None, bc: bool = True,
                 bc_books: Mapping[str, str] | None = None,
                 exclude_source: str | None = None, reserve_bytes: int = 0,
                 mail_capture_dir: str | Path | None = None,
                 max_staleness: float | None = None, reviews: Any = None,
                 portal_captured: bool = False, follow_ups: Any = None,
                 knowledge_namespaces: str | Path | None = None,
                 marking_grants: Mapping[str, Iterable[str]] | None = None,
                 freshness_bounds: Mapping[str, float] | None = None,
                 freshness_clock: Callable[[], Any] | None = None) -> None:
        self.runtime, self.actor = runtime, actor
        # The "now" a capture's age is judged at against ``freshness_bounds`` (None: the
        # wall clock); never the tools' own clock (``as_known_at``, record times).
        self.freshness_clock = freshness_clock
        # Source family -> seconds: how old this host's own capture of it may be before
        # it is stale (``operating.host.freshness_bounds``, from the configured ingest
        # cadence); none: the projection states no capture stale by its age.
        self.freshness_bounds = dict(freshness_bounds or {})
        # The host config's marking grants (``case_host_policy``); none: no marking is held.
        self.marking_grants = check_marking_grants(None if marking_grants is None else {
            marking: list(principals) for marking, principals in marking_grants.items()})
        # The host's brain namespace authority file (``case_host_policy``); none: no
        # brain unit is granted.
        self.knowledge_namespaces = knowledge_namespaces
        # plx.investigate's follow-up recorder (``tool_table``); none: the option is refused.
        self.follow_ups = follow_ups
        # The host serving this state directory captures the Portal into its mirror
        # (``operating.host``): configured, though this process reads no Portal itself.
        self.portal_captured = portal_captured
        # ontology.reviews.ReviewStore: plx.find reads its reviewed aliases and
        # plx.review (operating.ontology_tools_review.register) writes it.
        self.reviews = reviews
        self.max_staleness = max_staleness  # of the mirror pages a live find reads
        self.store_path = None if store_path is None else Path(store_path)
        self._schema, self._grammar = schema, grammar
        self.bc, self.bc_books, self.exclude_source = bc, bc_books, exclude_source
        # Room a host keeps beside each result (its _meta): results are bounded to
        # limits.max_result_bytes minus this.
        self.reserve_bytes = reserve_bytes
        # Room this host's labels take beside a plx.investigate page (``tool_table``).
        self.label_reserve = 0
        self._temp: tempfile.TemporaryDirectory | None = None
        self._tools: OntologyTools | None = None
        self._reader_keys: list[str] = []
        # The served store's own audience keys (``_reader_keys`` adds the overlay's).
        self._base_reader_keys: list[str] = []
        # The row-delta overlay over the served generation (``operating/delta_overlay``):
        # the opened one, the pointer state it was decided at (opened, absent or refused),
        # and whether this request checked the pointer.
        self._overlay: Any = None
        self._overlay_stamp: Any = None
        self._overlay_checked = False
        # (pointer stamp, monotonic time) of the last failed open: answers say so and the
        # open is retried (HOST-001); None when the last open did not fail
        self._overlay_failed: tuple[Any, float] | None = None
        self._bc_units: dict[str, str] = {}
        self._bc_lookup: Any = None
        self._reader: StoreReader | None = None
        self._store_identity: tuple[int, int] | None = None  # the file the reader opened
        self._depth = 0  # requests in progress (``request``); moved under the lock (a
        self._depth_lock = threading.Lock()   # plx.search's legs nest theirs on threads)
        # the search write generation read with the request's Postgres check (None: none)
        self._search_generation: int | None = None
        self._pg_checked = 0.0   # when ``_store_moved`` last asked Postgres
        # One answer's policy (``policy_pinned``): (actor, policy, until), else None.
        self._pin: tuple[Any, ReadPolicy, float] | None = None
        # A session host (the MCP server's): every call's policy kept while its inputs
        # are unchanged (``operating.kept_policy``)
        self.keep_policy = False
        self.kept_policies = KeptPolicies()
        self._answers: Any = None  # plx.aggregate / plx.compare, built on first use
        # The versioned mail capture plx.read reads first (else the live reader): the
        # runtime's (``CaseRuntime.mail_capture_dir``), the one the claim gate and a case's
        # digest read, so every reader of a graph-mail:// version reads the same row. A
        # host naming another one is refused rather than served two views of one handle.
        held = getattr(runtime, "mail_capture_dir", None)
        if not isinstance(held, (str, Path)):
            held = None
        if (mail_capture_dir is not None and held is not None
                and Path(mail_capture_dir).resolve() != Path(held).resolve()):
            raise ValueError("mail_capture_dir_not_the_runtime_capture")
        self.mail_capture_dir = held if mail_capture_dir is None else mail_capture_dir
        self._evidence: Any = None
        # Tools served through ``call`` besides the ontology tools (``register_tool``).
        self._registered: dict[str, Any] = {}
        self._table: dict[str, dict[str, Any]] | None = None
        # plx.aggregate's modes over that table (``aggregate_modes``), built on first use
        self._modes: tuple[Any, dict[str, dict[str, Any]]] | None = None

    def close(self) -> None:
        """Release the store connection and remove the working directory (the empty
        store and the resolver's throw-away stores). Called when the session ends and
        when a request finds a newer projection generation; the next call builds them
        again."""
        from . import ontology_tools_changes
        ontology_tools_changes.close_tools(self._table)   # its kept index's read connection
        if self._reader is not None:
            closer = getattr(self._reader, "close", None)
            closer() if closer is not None else self._reader.conn.close()
        self._drop_overlay()
        if self._temp is not None:
            self._temp.cleanup()
        (self._temp, self._tools, self._reader, self._answers, self._evidence,
         self._table) = (None, None, None, None, None, None)

    @contextmanager
    def request(self) -> Iterator["CaseHostTools"]:
        """One request (a tool call, or a console answer of several calls). Entering the
        outermost one drops what was built over an older projection generation, so the
        request reads the newest one; nested ones and the rest of the request keep it.
        The newer generation is opened here, before the call runs (``open_generation``),
        so the call does not pay the store-wide reads. A missing store file keeps the
        generation open. Requests are not concurrent (one connection, one serving
        thread; a plx.search's legs nest theirs in its own). The mail reader's directory lookups (a mailbox's identity set, never
        mail content) are shared for the request (``GraphMailReader.directory_cache``):
        an item gate that re-reads many messages of one mailbox asks the directory once,
        not once per message; every audience, owner ACL and message decision is still
        made per item."""
        swapped = False
        if self._depth == 0:
            self._search_generation = None
        if self._depth == 0 and getattr(self._reader, "only", False):
            self._check_postgres()
        elif self._depth == 0 and self._reader is not None and self.store_path is not None:
            now = _file_identity(self.store_path)
            if now is not None and (now != self._store_identity or self._store_moved()):
                self.close()
                # The case runtime's capture gates read the projection too: free the
                # older generation's file now, not at their next resolve.
                close_captures = getattr(getattr(self.runtime, "captures", None), "close",
                                         None)
                if callable(close_captures):
                    close_captures()
                swapped = True
        mail = getattr(getattr(self.runtime, "live", None), "mail", None)
        block = getattr(mail, "directory_cache", None)
        if self._depth == 0:
            self._overlay_checked = False   # the pointer is read again by this request
        with self._depth_lock:
            self._depth += 1
        try:
            with block() if callable(block) else nullcontext():
                if swapped:
                    self._open_table()
                yield self
        finally:
            with self._depth_lock:
                self._depth -= 1
                if self._depth == 0:
                    self._search_generation = None

    def _check_postgres(self) -> None:
        """At each request when Postgres is the only store (``PLX_ONTOLOGY_PG=only``):
        refuse it unless Postgres holds the ontology whole (``PostgresNotWhole``: the
        call fails, never an answer over a store being loaded), and when the ontology
        changed since the last request (a delta layer, a migration) take its audience
        keys again, so the policy is decided over every unit it holds (one decided over
        fewer keys only denies more)."""
        reader = self._reader
        from operating.pg.ontology_reader import PostgresNotWhole
        try:
            both = getattr(reader, "whole_stamp", None)
            if callable(both):
                stamp = both()   # one round trip per request, not two
                held = getattr(reader, "search_generation", None)
                self._search_generation = held if isinstance(held, int) else None
            else:
                reader.check_whole()
                stamp = reader.state_stamp()
        except (PostgresNotWhole, sqlite3.Error):
            self.close()
            raise
        if stamp != self._store_identity:
            self._store_identity = stamp
            from .ontology_tools_traverse import kept_audience_keys
            kept_audience_keys(reader)   # the version's kept facts: no object scan
            with reader.lock:
                keys = reader.audience_keys()
            self._base_reader_keys = list(keys)
            self._reader_keys = list(keys)

    def _store_moved(self) -> bool:
        """Whether the store this host reads should change between SQLite and Postgres
        (``PLX_ONTOLOGY_PG``: Postgres took the served generation in, by a load or a swap,
        or no longer holds it): checked at most every ``PG_CHECK_SECONDS``."""
        from operating.pg import ontology_reader
        if ontology_reader.pg_only() or getattr(self._reader, "only", False):
            return False   # Postgres alone: no generation to move to (``_check_postgres``)
        if not ontology_reader.enabled() and not hasattr(self._reader, "text_reader"):
            return False
        now = time.monotonic()
        if now - self._pg_checked < PG_CHECK_SECONDS:
            return False
        self._pg_checked = now
        on_pg = hasattr(self._reader, "text_reader")
        return ontology_reader.serves(self.store_path) != on_pg

    def check_overlay(self) -> None:
        """Open the row-delta overlay this request reads (its pointer read again), before
        anything is decided for the request: the reader's policy for the whole request is
        then decided over the overlay's audience keys too, as each tool call's is."""
        self.tools  # noqa: B018 - built on first use
        self._check_overlay()

    def overlay_stamp(self) -> Any:
        """The row-delta pointer's state this host last read its overlay at (each delta
        cycle a new one; None: no overlay). Reading Postgres (``PLX_ONTOLOGY_PG``), which
        takes every layer in place: its data version, new with each applied layer."""
        reader = self._reader
        if reader is not None and hasattr(reader, "text_reader"):
            try:
                with reader.lock:
                    return ("postgres",
                            reader.conn.execute("PRAGMA data_version").fetchone()[0])
            except sqlite3.Error:
                return None
        return self._overlay_stamp

    def delta_layer_stamp(self) -> Any:
        """The delta layers the pointer names now, as plain values (their store paths,
        newest first; the same in every process): a page kept under it is new with each
        delta cycle. None: no pointer (or no store). Read from the pointer file itself,
        not this host's last overlay read, so a page never outlives a layer."""
        if self.store_path is None:
            return None
        try:
            from . import delta_overlay
            pointer = delta_overlay.read_pointer(delta_overlay.pointer_path(self.store_path))
        except Exception:  # noqa: BLE001 - an unreadable pointer keys nothing kept
            return ("unreadable",)
        return None if pointer is None else tuple(pointer["layers"])

    def store_meta(self) -> dict[str, str]:
        """``store_meta`` of the generation this host reads (its digest, freshness)."""
        reader = self.tools.store
        with reader.lock:
            return reader.meta()

    @property
    def schema(self) -> Any:
        if self._schema is None:
            # the process's one schema (``shared_schema``), never a copy per host: every
            # reader's workspace on every worker built its own, ~24 MB each (live API 12-15:
            # ~85 copies, ~2 GB of its main process). Under the lock, the workers' first
            # hosts asking at once wait for one compile instead of each keeping its own.
            with _SCHEMA_LOCK:
                self._schema = shared_schema()
        return self._schema

    @property
    def tools(self) -> OntologyTools:
        if self._tools is None:
            from ontology import identifiers
            from ontology.project import build_store
            from ontology.resolve import ReviewedAliases, SourceResolver
            from operating.pg import ontology_reader
            only = ontology_reader.pg_only()
            missing = None if only else missing_projection_store(self.store_path,
                                                                  self.runtime)
            if missing is not None:   # fail closed: never an empty store in its place
                raise NoProjectionStore(missing)
            # named with this process's id; a killed host's leftovers are swept (an API
            # lives for days: an unnamed one goes only after a week)
            self._temp = private_tmp.TemporaryDirectory("plx-case-find-",
                                                        unnamed_age=7 * 86400)
            work = Path(self._temp.name)
            store = self.store_path
            if only:
                pass   # Postgres is the only store: no SQLite file is read
            elif store is None:
                store = work / "projection.sqlite"
                build_store(store, self.schema, {}, normalizer=identifiers.normalize)
            else:   # before opening: a swap in between is seen by the next request
                self._store_identity = _file_identity(store)
            if only:
                # PLX_ONTOLOGY_PG=only: Postgres is the source of truth (values, links,
                # documents and the word index); not whole: PostgresNotWhole, no tools
                try:
                    reader = self._reader = ontology_reader.PgStoreReader.open(only=True)
                except BaseException:
                    self._temp.cleanup()
                    self._temp = None
                    raise
                self._store_identity = reader.state_stamp()
            elif self.store_path is not None and ontology_reader.serves(store):
                # PLX_ONTOLOGY_PG: the Postgres ontology, current to the last delta
                # layer (no overlay); the served generation keeps the word index
                reader = self._reader = ontology_reader.PgStoreReader.open(text_store=store)
            else:
                reader = self._reader = StoreReader.open(store)
            # a call's time limit interrupts a store statement still running at it
            from .call_limits import interruptible
            interruptible(reader.conn)
            # A host whose Portal its own ingest captures and that holds no Portal client
            # serves the mirror as that capture, judged by the capture's bound, never
            # refreshed by this reader (``MirrorLookup(captured_bound=)``).
            captured = (self.freshness_bounds.get("portal_api") if self.portal_captured
                        and not getattr(self.runtime, "client_configured", True) else None)
            lookups = {source: lookup for source, lookup in
                       live_lookups(self.runtime, bc=self.bc, bc_books=self.bc_books,
                                    max_staleness=self.max_staleness,
                                    captured_bound=captured,
                                    freshness_clock=self.freshness_clock).items()
                       if source != self.exclude_source}
            from .ontology_tools_traverse import kept_audience_keys
            kept_audience_keys(reader)   # the generation's kept facts: no object scan
            self._reader_keys = reader.audience_keys()
            self._base_reader_keys = list(self._reader_keys)
            # a SQLite generation by its file's whole stamp (its inode alone may be a
            # removed generation's); Postgres by the state stamp read above
            self._bc_units = served_bc_units(reader, self._store_identity if only or
                                             store is None else _file_stamp(store))
            self._bc_lookup = lookups.get("bc")
            policy = ReadPolicy(self.actor.tenant, {})  # decided again on every call
            resolver = SourceResolver(self.schema, lookups, normalizer=identifiers.normalize,
                                      workdir=work / "live")
            contracts = load_contracts()
            contracts["limits"] = dict(contracts["limits"], max_result_bytes=(
                contracts["limits"]["max_result_bytes"] - self.reserve_bytes))
            self._tools = OntologyTools(
                reader, policy, schema=self.schema, contracts=contracts,
                grammar=self._grammar if self._grammar is not None else identifiers,
                sources=resolver, item_gate=item_gate_from_case_runtime(self.runtime),
                aliases=None if self.reviews is None else ReviewedAliases(self.reviews),
                reviews=self.reviews,
                # No Workbench API client and no host capture of the Portal: the Portal
                # is not configured on this host.
                unconfigured=() if self.portal_captured
                or getattr(self.runtime, "client_configured", True) else ("portal_api",),
                freshness_bounds=self.freshness_bounds,
                freshness_clock=self.freshness_clock)
            # The empty placeholder store is not a projection: filter/listing finds
            # on it report projection_not_built and complete=false.
            self._tools.projection_built = self.store_path is not None or only
        return self._tools

    def policy_now(self, actor: Any) -> ReadPolicy:
        """The policy for ``actor`` (already through the employee gate) decided now from
        the readers' audiences: a revoked grant applies to the next call."""
        return self._decide_policy(actor, self._bc_lookup)

    def stored_policy(self, actor: Any) -> ReadPolicy:
        """``policy_now``'s grants of the record systems decided over the units the store
        holds, with no live BC company listing requested: a scheduled run's reader check
        (``proactive_engine.refresh``), which must not spend a BC GET of its own."""
        return self._decide_policy(actor, None)

    def _decide_policy(self, actor: Any, bc_lookup: Any) -> ReadPolicy:
        self.tools  # noqa: B018 - built on first use
        decided = self.__dict__.setdefault("_policy_decided", threading.local())
        decided.last = None   # one that raises leaves nothing settled
        asked = None if bc_lookup is None else ListingAsked(bc_lookup)
        policy = case_host_policy(self.runtime, actor, self.schema,
                                  audience_keys=self._reader_keys, bc_lookup=asked,
                                  bc_units=self._bc_units, knowledge_namespaces=self.knowledge_namespaces,
                                  marking_grants=self.marking_grants,
                                  staff_units=self._staff_units())
        # per thread: did it use the BC listing (``policy_settled``; full/staff never do)
        decided.last = (actor, asked is not None and asked.asked)
        return policy

    def _staff_units(self) -> Mapping[str, Any] | None:
        """The precomputed audience units the staff scope is decided from
        (``staff_scope.load_units``: Postgres, one read per write generation); None on a
        SQLite store or when they cannot be read (every reader decided as before).
        ``PLX_STAFF_SCOPE=off`` turns the staff scope off."""
        if os.environ.get("PLX_STAFF_SCOPE", "").strip().lower() == "off":
            return None
        from .staff_scope import load_units
        # inside a request: the generation its Postgres check read (one round trip for
        # the check and the staff scope, not one more per policy question)
        held = self._search_generation if self._depth > 0 else None
        return load_units(self._reader, generation=held)

    def _staff_shared(self) -> tuple[str, ...] | None:
        """The shared mailboxes the staff scope opens now (sorted); None when the staff
        scope is off or the runtime keeps none."""
        held = getattr(self.runtime, "staff_shared_mailboxes", None)
        if held is None or os.environ.get("PLX_STAFF_SCOPE", "").strip().lower() == "off":
            return None
        try:
            return tuple(sorted(held()))
        except Exception:  # noqa: BLE001 - unreadable: none open
            return ()

    def policy_inputs(self, actor: Any) -> tuple[tuple, tuple] | None:
        """What ``policy_now(actor)`` is decided from now, for a caller that keeps the
        decided policy (``object_workspace.HostAccess``): (values compared by equality,
        objects compared by identity, held so their identity is never reused). Any grant,
        policy, exclusion, audience or projection-generation change changes it: the gated
        actor and its entitlement's fingerprint (the employee policy's digest, identities,
        clearances, a full-read grant), the generation served, the mirror audience
        (reloaded when its file changes), the live audience, both people exclusions, the
        case mail scope and the knowledge namespace document's file state. None: not
        keyable now (the policy is decided again)."""
        self.tools  # noqa: B018 - built on first use (the generation served)
        try:
            gate = getattr(self.runtime, "employee_gate", None)
            entitlement = gate.entitlement(actor) if gate is not None else None
            mirror = self.runtime.mirror._audience()
        except Exception:  # noqa: BLE001 - undecidable: never kept
            return None
        from .pg.permissions import load_exclusion
        values = (actor.tenant, tuple(sorted(actor.principals)), actor.clearance,
                  None if entitlement is None else (entitlement.fingerprint or None),
                  entitlement is None, self._store_identity,
                  None if self._overlay is None else self._overlay.stamp,
                  _file_stamp(self.knowledge_namespaces),
                  # the shared mailboxes the staff scope opens (re-read once a minute)
                  self._staff_shared())
        if entitlement is not None and not entitlement.fingerprint:
            return None   # an entitlement that names no fingerprint: never kept
        objects = (self._reader, mirror,
                   getattr(getattr(self.runtime, "live", None), "audience", None),
                   getattr(self.runtime, "people_exclusion", None),
                   getattr(self.runtime, "mail_scope", None), load_exclusion(),
                   # the staff scope's units (a new object per write generation)
                   self._staff_units())
        return values, objects

    @contextmanager
    def policy_pinned(self, actor: Any) -> Iterator[None]:
        """One answer's reads (code's own, ``record_reads.Reads``: the Assist's
        party addresses) under one policy, as the console pins one per request
        (``object_workspace.HostAccess``): ``policy_now(actor)`` decided once here is every
        call's of this context for that same actor (``policy_for``), at most
        ``POLICY_PIN_SECONDS``. As the console's, a transient answer in it (a BC company
        listing refused: ``policy_settled`` False) holds for this one answer too, never
        past it: it only ever grants less. A grant revoked during the answer applies from
        the next answer. Nested: the outer pin holds. Another actor's call never reads
        it."""
        if self._pin is not None:
            yield
            return
        policy = self.policy_now(actor)
        self._pin = (actor, policy, time.monotonic() + POLICY_PIN_SECONDS)
        try:
            yield
        finally:
            self._pin = None

    def policy_for(self, actor: Any) -> ReadPolicy:
        """The policy for ``actor`` this call reads under: the answer's pinned one
        (``policy_pinned``) while it holds for this actor, else on a session host
        (``keep_policy``) the one kept while its inputs are unchanged
        (``operating.kept_policy``), else ``policy_now``."""
        pin = self._pin
        if pin is not None and pin[0] == actor:
            if time.monotonic() < pin[2]:
                return pin[1]
        if self.keep_policy:
            return self.kept_policies.policy(self, actor)
        return self.policy_now(actor)

    def policy_settled(self, actor: Any) -> bool:
        """Whether the policy just decided for ``actor`` holds no transient answer: a BC
        company listing that was refused or unreadable is read again on the next call
        (``BcLookup.companies``), so such a policy is never kept."""
        lookup = self._bc_lookup
        # decided on this thread for this actor without the BC listing: nothing transient
        last = getattr(self.__dict__.get("_policy_decided"), "last", None)
        if lookup is None or last is not None and last[0] is actor and last[1] is False:
            return True
        kept = getattr(lookup, "listed", None)
        return callable(kept) and kept(actor) is True

    @property
    def evidence(self) -> Any:
        """``plx.identity``/``plx.documents``/``plx.read`` over the same store and policy,
        reading citations through the runtime (built on first use)."""
        if self._evidence is None:
            from .ontology_tools_evidence import EvidenceTools, RuntimeCitations
            tools = self.tools

            def store_lineage(handle: str) -> str | None:
                layered = self._layer_lineage(handle)
                if layered is not None:
                    return layered
                with tools.store.lock:
                    row = tools.store.conn.execute(
                        "SELECT lineage FROM object_versions WHERE l1_handle = ? LIMIT 1",
                        (handle,)).fetchone()
                return row[0] if row else None

            self._evidence = EvidenceTools(tools, reader=RuntimeCitations(
                self.runtime, mail_capture_dir=self.mail_capture_dir,
                store_lineage=store_lineage, bc_books=self.bc_books))
        return self._evidence

    def register_tool(self, name: str, handler: Any) -> None:
        """Serve one more tool through ``call`` (e.g. ``plx.act``,
        ``operating.action_tools.register``, via ``register_tool``): ``handler(arguments, session_actor)``. It
        receives this host's session actor, which every runtime store gates itself
        (``gate_actor_methods``), never the employee-gated one. Every name ``call``
        already serves (the ontology, answer and evidence tools and every ``table``
        tool: plx.around, plx.timeline, plx.process, plx.investigate, ...) and an
        already registered one is refused, so nothing shadows a host tool. Listing it on
        a host is the host's choice."""
        from .ontology_tools_aggregate import TOOL_NAMES as ANSWER_TOOLS
        from .ontology_tools_evidence import TOOL_NAMES as EVIDENCE_TOOLS
        if (not isinstance(name, str) or not callable(handler) or name in self._registered
                or name in table_tool_names() or name in ANSWER_TOOLS
                or name in EVIDENCE_TOOLS):
            raise ValueError(f"tool_not_registrable:{name}")
        self._registered[name] = handler

    @property
    def registered(self) -> frozenset[str]:
        return frozenset(self._registered)

    def call(self, name: str, arguments: Any, actor: Any) -> dict[str, Any]:
        """One ontology tool call (``plx.schema``/``plx.find``/``plx.object``,
        ``plx.aggregate``/``plx.compare`` (operating/ontology_tools_aggregate.py), or
        ``plx.identity``/``plx.documents``/``plx.read``, or ``table``'s
        ``plx.around``/``plx.timeline``/``plx.process``/``plx.investigate``) under the policy decided for
        this call (``actor``: the employee-gated session actor). An answer read while the
        review store could not be read (``build_steps.ReviewsIfPresent``: read as no
        reviews) says so: ``review_store_unreadable`` as its first gap and its reason of
        being incomplete (``_review_store_gap``). A projection of another store format (an
        older build) answers the typed error ``rebuild_required`` until it is rebuilt."""
        unreadable = getattr(self.reviews, "unreadable_reads", None)
        before = unreadable()[0] if unreadable is not None else 0
        with self.request():
            result = self._call(name, arguments, actor)
            if unreadable is not None and unreadable()[0] > before:
                contracts = self.tools.contracts
                result = _review_store_gap(result, unreadable()[1],
                                           contracts["tools"].get(name),
                                           contracts["limits"]["max_result_bytes"])
            return result

    def _call(self, name: str, arguments: Any, actor: Any) -> dict[str, Any]:
        try:
            tools = self.tools
        except NoProjectionStore as error:
            return _error(NoProjectionStore.code, str(error), "serve the Postgres ontology "
                          "(PLX_ONTOLOGY_PG=only and PLX_PG_FACTS_DIR, as the API runs)")
        stale = tools.store.format_problem()
        if stale is not None:   # an older projection: never read under this code's queries
            return _error("rebuild_required", stale, "rebuild the ontology projection (a "
                          "host rebuilds it on its next capture cycle)")
        if name in self._registered:
            return self._registered[name](arguments, self.actor)
        self._check_overlay()
        tools.policy = self.policy_for(actor)
        result = self._dispatch(name, arguments, actor)
        overlay = self._overlay
        if self._overlay_failed is not None:
            # HOST-001: the layer could not be opened: the answer reads the older
            # generation and says so (``delta_overlay.UNAVAILABLE``)
            from . import delta_overlay
            marked = delta_overlay.with_unavailable_gap(result, name)
            if marked is not result and (name not in tools.contracts["tools"]
                                         or tools._checked(name, marked) is marked):
                return marked
        elif overlay is not None and getattr(overlay, "partial", False):
            # the overlay lists only the newest layers (a Postgres base dropped the rest):
            # every answer over it says it may be older (``delta_overlay.PARTIAL``)
            from . import delta_overlay
            marked = delta_overlay.with_partial_gap(result, name)
            if marked is not result and (name not in tools.contracts["tools"]
                                         or tools._checked(name, marked) is marked):
                return marked
        return result

    def _dispatch(self, name: str, arguments: Any, actor: Any) -> dict[str, Any]:
        from .ontology_tools_aggregate import TOOL_NAMES as ANSWER_TOOLS, AggregateTools
        from .ontology_tools_evidence import TOOL_NAMES as EVIDENCE_TOOLS
        tools = self.tools
        if name == "plx.aggregate" and isinstance(arguments, dict) and "mode" in arguments:
            table = self.table
            if self._modes is None or self._modes[0] is not table:
                self._modes = (table, aggregate_modes(table, tools,
                                                      store_path=self.store_path))
            return self._modes[1]["plx.aggregate"]["handler"](arguments, actor)
        if name in ANSWER_TOOLS:
            if self._answers is None or self._answers.base is not tools:
                self._answers = AggregateTools(tools)
            return self._answer_call(name, arguments, actor)
        if name in EVIDENCE_TOOLS:
            return self._evidence_call(name, arguments, actor)
        if name in self.table:  # plx.around/timeline/process/investigate (and the base)
            return self.table[name]["handler"](arguments, actor)
        return tools.call(name, arguments, actor)

    # ------------------------------------------------------------ row-delta overlay

    def _drop_overlay(self) -> None:
        if self._overlay is not None:
            self._overlay.close()
        self._overlay, self._overlay_stamp = None, None
        self._reader_keys = list(self._base_reader_keys)

    def _check_overlay(self) -> None:
        """Once per request: (re)open the row-delta overlay when its pointer file changed
        (``delta_overlay.open_overlay``), else keep the one decided. The policy is decided
        over the served store's audience keys and the overlay's (a unit only the delta
        holds is decided the same way: denied unless granted). Never raises: an overlay
        that cannot be opened is not applied."""
        if self._overlay_checked or self.store_path is None or self._tools is None:
            return
        if getattr(self._reader, "text_reader", False) is not False:
            return   # the Postgres ontology holds every delta layer itself
        self._overlay_checked = True
        from . import delta_overlay
        stamp = None
        try:
            pointer = delta_overlay.pointer_path(self.store_path)
            stamp = delta_overlay.pointer_stamp(pointer)
            failed = self._overlay_failed
            if failed is None and stamp == self._overlay_stamp:
                return
            if failed is not None and stamp == failed[0] \
                    and time.monotonic() - failed[1] < OVERLAY_RETRY_SECONDS:
                return   # still failed: answers say so (``_call``) until the retry
            self._drop_overlay()
            self._overlay_failed = None
            self._overlay_stamp = stamp
            if stamp is None:
                return
            overlay = delta_overlay.open_overlay(pointer, stamp, self._tools)
            if overlay is None:
                return   # a refused pointer (another generation or format): not applied
            keys = sorted(set(self._base_reader_keys) | set(overlay.audience_keys()))
            self._overlay = overlay
            self._reader_keys = keys
        except Exception:  # noqa: BLE001 - the served generation answers, saying so
            # HOST-001: a failed open is no decided pointer: every answer says it reads
            # the older generation, and the open is tried again (OVERLAY_RETRY_SECONDS)
            self._drop_overlay()
            self._overlay_failed = (stamp, time.monotonic())

    def _overlaid(self, name: str, arguments: Any, actor: Any, served: Any) -> dict[str, Any]:
        """``plx.object``/``plx.find`` (``served``: the table's handler over the served
        store) with the row-delta overlay applied: an owned object is read from the
        overlay, a find's owned candidates come from it (``delta_overlay.merge_find``).
        The overlay's tools read under this call's policy object. Any overlay failure
        serves the served store's answer."""
        overlay = self._overlay
        if overlay is None or self._tools is None:
            return served(arguments, actor)
        base_tools = self._tools
        from . import delta_overlay
        try:
            for layer in overlay.layers:
                layer.tools.policy = base_tools.policy
                layer.tools.clock = base_tools.clock
                layer.tools.resolves_entities = False
            if name == "plx.object":
                layer = overlay.owner(arguments.get("object_id")
                                      if isinstance(arguments, dict) else None)
                if layer is not None:
                    result = layer.tools.call(name, arguments, actor)
                    error = result.get("error")
                    code = error.get("code") if isinstance(error, dict) else error
                    if code not in ("store_unavailable", "contract_violation"):
                        return result
                return served(arguments, actor)
            if name in ("plx.around", "plx.timeline"):
                layered = self._layer_traverse(overlay, name, arguments, actor)
                return layered if layered is not None else served(arguments, actor)
        except Exception:  # noqa: BLE001 - the served generation answers alone
            return served(arguments, actor)
        result = served(arguments, actor)
        if name != "plx.find" or not isinstance(arguments, dict) \
                or arguments.get("mode") == "entities" or "text" in arguments \
                or not delta_overlay.mergeable(result):
            # an answer no layer can change (an entity resolution, an error, a home
            # card): the layers are not asked (measured 2026-11-06: one find of a
            # question's names resolved them once per layer, 5 times over)
            return result
        from . import call_limits
        left = call_limits.seconds_left()
        if left is not None and left < OVERLAY_MARGIN_SECONDS:
            # Too little of the call's time is left to ask the layers: the served answer
            # is returned saying it reads the served generation only, never nothing at the
            # limit (a filter listing's scan already used the call's time to its margin).
            partial = delta_overlay.with_unmerged_gap(result)
            if partial is not None and base_tools._checked(name, partial) is partial:
                return partial
            return result
        layers = _layers_for(overlay.layers, arguments)
        try:
            answers = list(zip(_each_layer(layers, lambda layer: layer.tools.call(
                name, arguments, actor)), (layer.serves for layer in layers)))
            merged = delta_overlay.merge_find(result, answers, overlay.owned, arguments)
        except Exception:  # noqa: BLE001 - the served answer stands
            merged = None
        if merged is None:
            return result
        for candidate in (merged, delta_overlay.with_unmerged_gap(result)):
            if candidate is not None and base_tools._checked(name, candidate) is candidate:
                return candidate
        return result

    def _layer_traverse(self, overlay: Any, name: str, arguments: Any, actor: Any
                        ) -> dict[str, Any] | None:
        """``plx.around``/``plx.timeline`` from an object a delta layer serves, answered
        by that layer (its own links are whole there: the delta projects an owned object
        with every link partner) under this call's policy and item gate. A path of more
        than one hop is answered for its first hop only, with a
        ``delta_overlay_hops_deferred`` gap: the hops past it may need links the layer
        holds only in part, read at the next generation. None: the root is no layer's (or
        the layer could not answer): the served store answers."""
        from . import delta_overlay
        root = arguments.get("from") if isinstance(arguments, dict) else None
        layer = overlay.owner(root)
        if layer is None:
            return None
        path = arguments.get("path")
        deferred = name == "plx.around" and isinstance(path, list) and len(path) > 1
        asked = dict(arguments, path=path[:1]) if deferred else arguments
        result = layer.traverse.call(name, asked, actor)
        error = result.get("error")
        code = error.get("code") if isinstance(error, dict) else error
        if code in ("store_unavailable", "contract_violation"):
            return None
        if deferred and "error" not in result:
            marked = delta_overlay.with_gap(result, {
                "state": "stale", "reason": delta_overlay.HOPS_DEFERRED,
                "subject": f"plx.around:{root}"[:700],
                "detail": f"this record changed since the served projection generation: "
                          f"its first hop is read as it is now; the {len(path) - 1} further "
                          f"hop(s) of the path are read at the next generation"})
            if marked is None or layer.traverse._checked(name, marked) is not marked:
                return None
            result = marked
        return result

    def _owned_readable(self, name: str, arguments: Any, actor: Any) -> int | None:
        """How many objects a delta layer serves, that ``actor`` may read, are among
        those a ``plx.aggregate``/``plx.compare`` call reads: its set's or its two sides'
        objects, or (a filter or type aggregate) a layer's matches of its filters (up to
        one page each). Only a count, never their content. None: not decidable."""
        overlay = self._overlay
        if overlay is None or not isinstance(arguments, dict):
            return 0
        tools = self._tools
        for layer in overlay.layers:
            layer.tools.policy, layer.tools.clock = tools.policy, tools.clock
        if name == "plx.compare":
            ids = [side for side in (arguments.get("left"), arguments.get("right"))
                   if isinstance(side, str)]
        elif isinstance(arguments.get("set"), str):
            ids = list(tools.sets.resolve(arguments["set"], actor) or ())
        else:
            if not arguments.get("object_type") and not arguments.get("filters"):
                return 0
            if arguments.get("filters"):
                # HOST-002: a changed record may have left the filter (matched in the
                # served generation, not in its layer), so the layers' matches cannot
                # count it: any changed record of the type this reader may read (in the
                # served generation or its layer) makes the totals undecidable
                return self._changed_of_type(arguments.get("object_type"), actor)
            asked = {key: arguments[key] for key in ("object_type", "filters")
                     if key in arguments}
            count = 0
            for layer in overlay.layers:
                found = layer.tools.call("plx.find", dict(asked, limit=50), actor)
                if "error" in found:
                    return None
                count += sum(1 for c in found.get("candidates", ())
                             if c["object"]["object_id"] in layer.serves)
            return count
        return sum(len(layer.readable(actor, ids)) for layer in overlay.layers)

    def _changed_of_type(self, object_type: Any, actor: Any) -> int | None:
        """0 when no layer serves a record of ``object_type`` (any type when None) that
        ``actor`` may read, in the served generation or in that layer; else None (the
        totals may hold or miss it: undecidable, said as such, never a count)."""
        overlay, tools = self._overlay, self._tools
        if not isinstance(object_type, (str, type(None))):
            return None
        for layer in overlay.layers:
            ids = sorted(layer.serves)
            if isinstance(object_type, str) and ids:
                # of the type in its layer or in the served generation (a record the
                # layer no longer holds is still the served one's)
                typed: set[str] = set()
                for store in (layer.tools.store, tools.store):
                    with store.lock:
                        typed.update(row[0] for row in store.conn.execute(
                            "SELECT object_id FROM objects WHERE object_type = ? AND "
                            "object_id IN (SELECT value FROM json_each(?))",
                            (object_type, json.dumps(ids))))
                ids = sorted(typed)
            if not ids:
                continue
            if layer.readable(actor, ids):
                return None
            with tools.store.lock:
                scope = tools._scope(actor, tools._as_known_at({}))
                versions = tools.store.visible_versions(scope, ids)
            if any(tools._item_allowed(actor, row["l1_handle"]) for row in versions):
                return None
        return 0

    def _answer_call(self, name: str, arguments: Any, actor: Any) -> dict[str, Any]:
        """``plx.aggregate``/``plx.compare`` over the served store, saying when objects
        changed since (read from a delta layer elsewhere) are among those it read
        (``delta_overlay_not_aggregated``, with their count among those this reader
        may read): the totals are the served generation's."""
        result = self._answers.call(name, arguments, actor)
        if self._overlay is None or "error" in result:
            return result
        from . import delta_overlay
        try:
            count = self._owned_readable(name, arguments, actor)
        except Exception:  # noqa: BLE001 - undecidable: said as such
            count = None
        if count == 0:
            return result
        detail = ("the totals read the served projection generation; "
                  + (f"{count} record(s) changed since are not in them" if count is not None
                     else "records changed since may not be in them"))
        marked = delta_overlay.with_gap(result, {
            "state": "stale", "reason": delta_overlay.NOT_AGGREGATED, "subject": name,
            "detail": detail})
        if marked is not None and self._answers._checked(name, marked) is marked:
            return marked
        return result

    def _layer_lineage(self, handle: str) -> str | None:
        """The lineage the newest delta layer serving ``handle``'s object records for it,
        else None (the served store's is read)."""
        overlay = self._overlay
        if overlay is None:
            return None
        try:
            for layer in overlay.layers:
                with layer.reader.lock:
                    rows = layer.reader.conn.execute(
                        "SELECT object_id, lineage FROM object_versions WHERE l1_handle = ?",
                        (handle,)).fetchall()
                for object_id, lineage in rows:
                    if object_id in layer.serves:
                        return lineage
        except Exception:  # noqa: BLE001 - the served store's lineage answers
            return None
        return None

    def _evidence_call(self, name: str, arguments: Any, actor: Any) -> dict[str, Any]:
        """``plx.identity``/``plx.documents``/``plx.read`` with the row-delta overlay:
        ``plx.identity`` of objects one layer serves and ``plx.documents`` of an object a
        layer serves are answered by that layer's evidence tools (under this call's policy,
        item gate and citation reader); ``plx.identity`` mixing served and layered objects
        answers from the served store with a ``delta_overlay_unmerged`` gap. ``plx.read``
        reads its citation from the source (a layer's lineage first: ``_layer_lineage``).
        Any overlay failure serves the served store's answer."""
        served = self.evidence
        overlay = self._overlay
        if overlay is None or name == "plx.read" or not isinstance(arguments, dict):
            return served.call(name, arguments, actor)
        from . import delta_overlay
        if name == "plx.identity":
            ids = arguments.get("object_ids")
            owners = ([overlay.owner(i) for i in ids] if isinstance(ids, list) else [None])
        else:
            owners = [overlay.owner(arguments.get("object_id"))]
        if all(owner is None for owner in owners):
            return served.call(name, arguments, actor)
        layer = owners[0]
        if layer is not None and all(owner is layer for owner in owners):
            try:
                layer.tools.policy = self._tools.policy
                layer.tools.clock = self._tools.clock
                if getattr(layer, "evidence", None) is None:
                    from .ontology_tools_evidence import EvidenceTools
                    layer.evidence = EvidenceTools(layer.tools, reader=served.reader)
                layer.evidence.reader = served.reader
                result = layer.evidence.call(name, arguments, actor)
                error = result.get("error")
                code = error.get("code") if isinstance(error, dict) else error
                if code not in ("store_unavailable", "contract_violation"):
                    return result
            except Exception:  # noqa: BLE001 - the served generation answers alone
                pass
        result = served.call(name, arguments, actor)
        marked = delta_overlay.with_unmerged_gap(result, subject=name)
        if marked is not None and served._checked(name, marked) is marked:
            return marked
        return result

    @contextmanager
    def per_call(self) -> Iterator[None]:
        """One tool call's per-call state: none here (``CaptureCaseHostTools`` keeps its
        capture gates' and live re-reads')."""
        yield None

    def not_found_reason(self, object_id: str, actor: Any) -> str | None:
        """Why ``plx.object`` answers ``object_not_found`` for ``object_id`` and ``actor``
        (employee-gated) now, decided by the same reads under the policy decided for this
        call: the object's audience unit, its version current now and the markings of that
        and of its latest version (``StoreReader.visible_versions``), then the item gate
        through the version's L1 handle. ``absent``: the store holds no such object;
        ``no_current_version``: no version is current now even with every grant and
        marking (all superseded, recorded later, or a time that does not parse);
        ``withheld``: one is, and the reader's grant, a marking it lacks or its item gate
        refusing it hides it; ``gate_error``: the item gate raised. None: the reader may
        read it. An operator's diagnosis only: never put in a reader's answer, where it
        would tell a withheld object from an absent one."""
        with self.request(), self.per_call():
            tools = self.tools
            tools.policy = self.policy_now(actor)
            with tools.store.lock:
                scope = tools._scope(actor, tools._as_known_at({}))
                found = tools.store.objects([object_id]).get(object_id)
                if found is None:
                    return "absent"
                from ontology.store_ddl import MARKING_SETS
                every = dataclasses.replace(scope, audience_keys=(found["audience_key"],),
                                            marking_sets=MARKING_SETS)
                if not tools.store.visible_versions(every, [object_id]):
                    return "no_current_version"
                versions = tools.store.visible_versions(scope, [object_id])
            if not versions:
                return "withheld"
            for version in versions:
                handle = version["l1_handle"]
                if handle.split("://", 1)[0] not in _ITEM_ACL_SCHEMES:
                    continue
                try:
                    admitted = tools.item_gate is not None and tools.item_gate(actor, handle)
                except Exception:  # noqa: BLE001 - plx.object reads a raising gate as a refusal
                    return "gate_error"
                if admitted is not True:
                    return "withheld"
            return None

    def visible_objects(self, actor: Any, policy: Any, object_ids: Any) -> frozenset[str]:
        """Those of ``object_ids`` ``actor`` (employee-gated) may read now under ``policy``,
        decided as ``plx.object`` decides a record: by the delta layer that serves it,
        else the served store (``OntologyTools._visible_versions``: the audiences the
        policy grants, the people exclusion's included, the markings it holds, a version
        current now, then each item permission), batched: one read per 500 ids of each
        store. A projection of another format reads none; any failure raises (the caller
        serves nothing on it)."""
        ids = sorted({oid for oid in object_ids if isinstance(oid, str) and oid})
        if not ids:
            return frozenset()
        tools = self.tools
        if tools.store.format_problem() is not None:
            return frozenset()
        overlay = self._overlay
        groups: dict[int, tuple[Any, list[str]]] = {}
        for oid in ids:
            layer = overlay.owner(oid) if overlay is not None else None
            reader = tools if layer is None else layer.tools
            groups.setdefault(id(reader), (reader, []))[1].append(oid)
        found: set[str] = set()
        for reader, wanted in groups.values():
            reader.policy = policy
            if reader is not tools:
                reader.clock = tools.clock
            with reader.store.lock:
                scope = reader._scope(actor, reader._as_known_at({}))
                found.update(reader._visible_versions(scope, wanted))
        return frozenset(found) & frozenset(ids)

    def object_words(self, actor: Any, policy: Any, object_ids: Any,
                     properties: Any = ()) -> dict[str, dict[str, Any]]:
        """Of ``object_ids`` only those ``actor`` may read now under ``policy`` (decided as
        ``visible_objects`` decides them, by the delta layer that serves each), each
        one's display as ``plx.object`` shows it (``OntologyTools._displays``) and, of
        ``properties``, the values current now whose markings the reader holds plus the
        names of those it holds a value of it may not read (``withheld``: the caller must
        then read the record whole, as ``plx.object`` withholds the property): batched,
        one read per store. A record not visible is absent; any failure raises."""
        ids = sorted({oid for oid in object_ids if isinstance(oid, str) and oid})
        wanted = sorted({str(p) for p in properties or ()})
        if not ids:
            return {}
        tools = self.tools
        if tools.store.format_problem() is not None:
            return {}
        overlay = self._overlay
        groups: dict[int, tuple[Any, list[str]]] = {}
        for oid in ids:
            layer = overlay.owner(oid) if overlay is not None else None
            reader = tools if layer is None else layer.tools
            groups.setdefault(id(reader), (reader, []))[1].append(oid)
        out: dict[str, dict[str, Any]] = {}
        for reader, group in groups.values():
            reader.policy = policy
            if reader is not tools:
                reader.clock = tools.clock
            with reader.store.lock:
                scope = reader._scope(actor, reader._as_known_at({}))
                seen = sorted(set(reader._visible_versions(scope, group)) & set(group))
                if not seen:
                    continue
                displays = reader._displays(scope, seen)
                for oid in seen:
                    out[oid] = {"display": displays.get(oid), "values": {}, "withheld": set()}
                if wanted:
                    from .ontology_tools import _value_out
                    limit = reader.limits["max_untrusted_text_chars"]
                    for row in reader.store.readable_values(scope, seen, wanted):
                        # as plx.object shows it: an uncitable or ill-typed value is none
                        value, _gap = _value_out(row, row["object_id"].split(":", 1)[0],
                                                 limit)
                        if value is not None:
                            out[row["object_id"]]["values"].setdefault(
                                row["property"], []).append(value.get("value"))
                    for row in reader.store.withheld_values(scope, seen, wanted):
                        out[row["object_id"]]["withheld"].add(row["property"])
        return out

    def register(self, tool_table: dict[str, Any]) -> None:
        """Add ``plx.identity``/``plx.documents``/``plx.read`` to an in-process tool
        table (name -> spec with ``handler(arguments, actor)``), each call through
        ``call`` so the policy is decided again per call. A name already present is
        refused."""
        from .ontology_tools_evidence import tool_specs
        for spec in tool_specs(self.tools.contracts):
            name = spec["name"]
            if name in tool_table:
                raise ValueError(f"tool already registered: {name}")
            tool_table[name] = dict(spec, handler=(
                lambda arguments, actor, _n=name: self.call(_n, arguments, actor)))

    def open_generation(self) -> None:
        """Open the projection generation this host reads now: build its tool table and,
        with it, read the store facts the traversal tools share between readers
        (``TraverseTools.prime``). A host calls this when it starts serving; a request
        that finds a newer generation does it again before its call (``request``
        dropped the table). Never raises for an unreadable store."""
        from operating.pg import ontology_reader
        if self.store_path is None and not ontology_reader.pg_only():
            return
        with self.request():
            self._open_table()

    def _open_table(self) -> None:
        try:
            self.table  # noqa: B018 - built on first use
        except Exception:  # noqa: BLE001 - the call reports it, as without this
            self.close()   # what a failed open built: the call builds it again

    def _document_read(self, handle: str, actor: Any) -> dict[str, Any]:
        """``plx.read`` of one citation for ``actor`` (the employee-gated actor of the call
        that runs the engine, under the policy decided for that call): the text a
        ``plx.investigate`` engine reads (``operating.vendor_terms``), never more than
        one window of it."""
        return self.evidence.call("plx.read", {"citation": handle, "max_chars": 20000}, actor)

    @property
    def table(self) -> dict[str, dict[str, Any]]:
        """``tool_table`` over ``tools`` and this runtime: plx.schema/find/object,
        plx.around/timeline, plx.process and plx.investigate (its plans dispatch through
        this same table). Built on first use."""
        if self._table is None:
            table = tool_table(self.tools, self.runtime, schema=self.schema,
                               follow_ups=self.follow_ups, label_reserve=self.label_reserve,
                               documents=self._document_read)
            # plx.find/plx.object read the row-delta overlay too, whether called by a
            # reader or dispatched by a plan of plx.investigate through this table.
            for name in ("plx.find", "plx.object", "plx.around", "plx.timeline"):
                spec = table.get(name)
                if spec is not None:
                    spec["handler"] = (lambda arguments, actor, _n=name, _h=spec["handler"]:
                                       self._overlaid(_n, arguments, actor, _h))
            self._table = table
        return self._table


__all__ = ["NOT_FOUND_REASONS", "CaseHostTools", "NoProjectionStore", "case_host_policy",
           "check_marking_grants", "live_lookups", "missing_projection_store", "store_bc_units", "table_tool_names", "tool_table"]
