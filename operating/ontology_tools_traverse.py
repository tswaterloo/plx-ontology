"""Generic ontology tools ``plx.around`` and ``plx.timeline`` (L9).

Both tools read the L2 projection store (``ontology/store_ddl.py``, built by the
L7 projector) through L8's ``StoreReader`` and ``ReadPolicy``
(``operating/ontology_tools.py``) and answer exactly the frozen contracts in
``operating/ontology_tool_contracts.json``: every output is validated with
``ontology/json_contract.py`` and bounded by ``limits.max_result_bytes`` before
it leaves. ``meta.freshness`` lists at most 8 sources; ``freshness_coverage`` says
how many fed the answer and whether all are listed, so a capped list never reads as
complete. A set member first captured after ``as_known_at`` is left out with a
``not_ingested`` ``captured_after_as_known_at`` gap that counts only members the
reader may read now; the answer as known at T stays complete. Nothing here names an object type, link type, event type or case:
paths, types, display properties and event types come from the compiled schema
and the store rows.

Permissions come first (store_ddl docstring). An object is
visible to a reader at ``as_known_at = T`` only when, *inside the SQL that
selects, caps and counts rows*:

* its ``audience_key`` is one the reader's ``ReadPolicy`` grants;
* it has a version live at T;
* every version live at T **or later** (the version at T and each one recorded
  since) carries only markings the reader holds and passes the item gate. A
  record later marked or withdrawn from the reader is therefore not readable
  through a past ``as_known_at`` either (no bypass of a revocation);
* store times parse (an unreadable ``recorded_at``/``superseded_at`` denies).

The item gate re-checks item-level ACLs of mail, SharePoint and original items
through their L1 handle (store_ddl docstring; the case host does the same in
``operating/case_runtime.py`` ``_employee_acl_denial``) with L8's gate: the
host's ``OntologyTools(item_gate=...)`` (``item_gate_from_case_runtime``);
without one, every ``graph-mail://``, ``sharepoint://`` and ``original://``
handle is denied (default deny). The gate
runs as an SQL function, so hidden items neither take a page slot nor reach a
cap nor change a count. A link is visible when it is live at T, its markings are
held, every evidence handle passes the gate and both ends are visible. An event
is visible when it is live at T, its markings are held, its handle passes the
gate and every object it relates to is visible (the L7 read convention).

``plx.around`` walks 1-3 declared link types (forward or reverse) from an object
or a set handle. Each hop is validated against the schema before any read: an
undeclared link type or a hop whose source type is not the previous hop's
target type is refused. ``tier_floor`` is the weakest tier traversed (default
``stored_by_text_join``: ``lead`` and ``contradicted`` links are shown only when
a caller asks for them). Solid by default, whatever the floor: the answer's set,
counts and listing hold only what solid links reach (every hop at or above
``stored_by_text_join``); what a lowered floor reaches beyond them is a separate
lead set named by a ``possibly_related`` gap, never merged into a count, and a set
walked from a lead set stays one (``lead_basis`` gap). A link touching a version whose lineage is
``gold_native_staging`` is capped at ``lead`` (R1: never authority, the same
rule plx.find applies), unless it is a foreign key one source stores between its
own rows: lineage decides which copy's values win, not whether that key exists.
That rule is ``operating.ontology_tools._effective_tier``, the one plx.aggregate and
plx.process serve too (plx.process is stricter about the record, never the link). Per hop, ``count`` is the number of distinct visible
objects reached at or above the floor and ``tiers`` the number of distinct
visible objects whose best link at that hop has each tier, below-floor tiers
included (why-not: what a lower floor would add). The result is a new set
handle (expiring, bound to the actor) over every reached object, a page of
objects (best tier, then id) and the edges that reach them, each edge with its
``reason``/``why_not`` features and the citations the reader may see. A hop
with more than ``HOP_SCAN_CAP`` visible links is refused (``fan_out_refused``)
instead of being answered partially.

Every edge names its ``kind`` (ER-06), one of ``LINK_KINDS``, beside its ``tier`` (the
review/evidence state), so a connected component never reads as one transaction
(``_link_kind``): ``allocation`` is a reviewed link carrying a person's allocation
(``ontology.reviews.ALLOCATED``); ``identity`` a link of a type declared between two
records of one type by a ``same_record`` binding (``ontology_tools.identity_link_type``, the rule
plx.object, plx.identity and plx.aggregate share: one record in two systems, never
merged); ``dependency`` a link of a type a process graph declares as pegging a
prerequisite (``pegged_by``, ``operating/ontology_tools_process.py``); anything else
(a foreign key, a cross-type stored key, a document mention, a text join) a
``reference``. A ``lead`` or ``contradicted`` identity is a candidate, never verified;
an undeclared link type is refused, never labelled. The process graphs are read again
whenever a graph file's content changes; when they do not load, a link that is neither
an allocation nor an identity has no ``kind`` and the answer carries a
``process_graphs_unavailable`` gap (a dependency cannot be told from a reference),
listed with the root's gaps so no cap cuts it.

A link a person's review wrote (binding ``reviewed``: a ``reviewed`` or ``contradicted``
link, an allocation, ``ontology.reviews.link_step``) carries ``review`` (``link_review``),
re-read from the host's review store (``OntologyTools.reviews``) for this reader as known
at T: the review id, decision, who (``reviewed_by``) and when (``reviewed_at``), and its
``state`` (``ontology.reviews.state_at``: a retracted or superseded review stays on the
link it projected until the next build, its state says so; a superseded one names the
review now in force on its pair in ``superseded_by``, null when that one is not this
reader's). Only under the reader's grant to the review itself, the rule ``plx.review``
lists reviews by (``ontology_tools_review._readable``: both ends and every cited record,
each cited version through its item ACL): a link the reader may see whose review cites a
record it may not read gets ``{"withheld": "not_readable"}``, never its reviewer, time
or state. ``{"withheld": "not_served"}``: no review store on this host, or one that does
not hold the review as the projection recorded it (another reviewer, time or pair). A
withheld review's edge gets an opaque ``link_id`` (``rvw-withheld-`` and a digest of the
stored id), since the stored id names the review and when its link began.

``plx.timeline`` lists the events related to an object or set: date-column
events (valid time from a declared date column, with its ``time_basis``) and
``capture_observed`` windows. Each event is an interval (a timestamp is a
point, a date its whole day, a capture window its window). Bases are ordered
only against comparable bases (``ORDER_CLASSES``, ``order_class``): occurred
times (``source_recorded``, ``source_business_date``, ``document_stated``,
``document_ocr``) first, then ``source_recorded`` times of ``gold_etl_*`` rows (when
the Portal ETL wrote the row, not a business date), then ``planned``, then
``capture_observed`` windows, each group chronological. A capture window that overlaps an occurred time of
the same object is reported as a ``time_basis_conflict`` (their order is
unknown), never ordered. ``since``/``until`` filter a date by the calendar day as recorded,
never as a UTC day: when the event or the bound is a bare date the dates as written
compare (a timestamp's own date in its recorded offset); two timestamps compare as instants.

Absence: a gap says ``absent_in_source`` only when (1) the event or link type is
read from the binding the object was projected from (an event's ``time.binding``,
a link binding's anchor-side binding; per-binding applicability comes from the
compiled schema, so a Portal order is never "missing" an event only its Sage
twin carries: that is ``not_applicable_to_source``); (2) the projector's build
report (``store_meta.build_report``) shows nothing that could hide it: a value it
could not parse for that object is ``unreadable_in_source`` (a gap, never an
absence), an unprojected binding is ``not_ingested``, and a key path the report
does not cover leaves the state ``unknown``; (3) the reader's scope covers the
whole slice (every audience unit of the target type readable, no item-gated
source, every marking on the relevant rows held; for a path, of every hop up to
the one that reached nothing, since an earlier hop the reader sees only in part
may have left out the objects the full reader goes on from), ``as_known_at`` is
now and the sources are complete and fresh. Otherwise it says ``unknown``, so a
permission limit never reads as a business fact. A filter on a property whose value
an object holds withheld from this reader decides that object only where its
readable values already do (``_filter_holds``), with a ``marking_withheld`` gap.

Completeness follows the same rule (Filter by permission before ranking;
hidden evidence is never a complete count). When this reader's grants may hide part of
what a call reads (``_slice_trimmed``: an audience unit, a marking or an item-gated
handle of the path's link and object types, or of the root's event types, that it
lacks), the answer is ``complete: false`` with ``total: null`` and reason
``withheld_by_permission`` (``marking_withheld`` when nothing readable was reached).
The test is per type, never per object, so it names no hidden object and no count. A
set made from such an answer is marked in the registry (``SetRegistry.new(withheld=)``)
and every later call on it (a further hop, ``plx.timeline``, ``plx.aggregate``) gets a
``withheld_by_permission`` root gap and is never complete either.

Sharing with L8: one ``SetRegistry`` (``OntologyTools.sets``), L8's
visibility check on roots and shown objects (``_visible_versions``) on top of the
stricter from-T SQL rule, L8's ``_trim_citations`` for edge citations, and the
store's lock around every call on the shared connection.

``register(tool_table, tools)`` wires both tools into a case host table, as
L8's ``register`` does.
"""

from __future__ import annotations

import base64
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field, replace
import datetime as dt
from functools import cached_property, lru_cache
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable, Collection, Iterable, Iterator, Mapping, MutableMapping, Sequence

from ontology import parent_watch, store_ddl
from ontology.mentions import corroboration_handles, corroboration_objects, reader_view
from ontology.json_contract import validate
from ontology.reviews import ALLOCATED, effective
from ontology.store import instant
from ontology.types import Actor
from operating.search import document_marks
# L8's reader, policy and contract helpers (operating/ontology_tools.py): one
# store reader, one policy, one envelope/gap/completeness shape for every tool.
from operating.ontology_tools_policy import collapse_mention_rows
from operating.ontology_tools import (OntologyTools, SetRegistry, StoreReader, _envelope,  # the one link-tier rule (R1); plx.aggregate imports it from here  # plx.evidence reads it from here
                                      _effective_tier)
from operating.ontology_tools_identity import (LIVE_LOOKUP_HINT, ToolError, _error, _gap,
                                               _source_of, identity_link_type)
from operating.ontology_tools_policy import (_AUDIENCE_SOURCE, _ITEM_ACL_AUDIENCES,
                                             _ITEM_ACL_SCHEMES, SET_TTL_SECONDS, current_snapshot,
                                             encoded_list, reader_grants, run_memo_for, ReadPolicy,
                                             _OBJECT_ID, _Scope as _L8Scope, _envelope_bytes,
                                             _format_time, _parse_time, _to_ms, NEVER_AUTHORITY,
                                             load_contracts)
from operating.ontology_tools_content import content_keys
from operating.ontology_tools_results import (_completeness, _filters_verdict, _filter_gaps,
                                              _withheld_filter_gap, _fingerprint, _inline_defs)
from .ontology_tools_traverse_window import _day_past, _outside, _read_cursor, _window_conflicts, _write_cursor

TOOL_NAMES = ("plx.around", "plx.timeline")
# A set member first captured after as_known_at (root gap reason): not counted at T.
CAPTURED_AFTER = "captured_after_as_known_at"
# The reason of an answer (and of a set made from it) that this reader's grants trimmed:
# never complete, never an exact total. With ``policy_changed_since_handle`` and
# ``marking_withheld`` it is a loss a set made from the answer carries on.
WITHHELD = "withheld_by_permission"
PERMISSION_LOSSES = frozenset({WITHHELD, "policy_changed_since_handle", "marking_withheld"})
TIER_ORDER = ("verified", "reviewed", "corroborated", "stored_by_text_join", "lead",
              "contradicted")
_TIER_RANK = {tier: index for index, tier in enumerate(TIER_ORDER)}
DEFAULT_TIER_FLOOR = "stored_by_text_join"
# The weakest tier a count, total or listing rests on: a record reached only through a
# weaker link (lead, contradicted) is possibly related, set apart (``possibly_related``),
# never merged into the answer, whatever ``tier_floor`` the caller walked with.
SOLID_RANK = _TIER_RANK[DEFAULT_TIER_FLOOR]
POSSIBLY_RELATED = "possibly_related"
# The lead records shown apart (possibly_related): as many as the page's limit, at most
# this many, with at most twice as many edges (dropped first), in at most half the
# result's bytes.
RELATED_OBJECTS = 50
LEAD_BASIS = "lead_basis"
# A set whose making answer did not hold every match (a capped scan, a cut at the set
# size, an unbuilt projection, a walk from such a set): what is counted or walked from
# it is a lower bound ("at least"), never an exact count or all there is.
SET_INCOMPLETE = "set_incomplete"
# What a link is (ER-06), shown beside its tier on every edge (``_link_kind``).
LINK_KINDS = ("reference", "identity", "allocation", "dependency")
# L1 handle schemes / audience prefixes whose items carry their own ACL (L8's rule).
GATED_SCHEMES = _ITEM_ACL_SCHEMES
_GATED_AUDIENCES = _ITEM_ACL_AUDIENCES
ORDER_CLASSES = {"source_recorded": 0, "source_business_date": 0, "document_stated": 0,
                 "document_ocr": 0, "planned": 2, "capture_observed": 3}
# A ``source_recorded`` time of a row the Portal ETL wrote (lineage ``gold_etl_*``) is when
# the ETL ran, not a business date (decision traverse-semantics): its own class, after the
# occurred times and before planned ones, never interleaved with either.
ETL_RECORDED_CLASS = 1
ETL_LINEAGE_PREFIX = "gold_etl_"


def order_class(time_basis: str, lineage: str | None) -> int:
    """The ordering class of one event: events are ordered by time only within a class."""
    if time_basis == "source_recorded" and isinstance(lineage, str) \
            and lineage.startswith(ETL_LINEAGE_PREFIX):
        return ETL_RECORDED_CLASS
    return ORDER_CLASSES[time_basis]

DEFAULT_LIMIT = 10
HOP_SCAN_CAP = 5000
# A hop's links are read a page of HOP_SCAN_CAP + 1 link ids at a time before any object
# or reader check (``TraverseTools._link_pages``); past this many pages holding fewer than
# HOP_SCAN_CAP + 1 links the reader may see, the hop is refused as past the cap.
HOP_RAW_PAGES = 10
# plx.around: removal gaps listed one by one for at most this many objects of a page
REMOVED_GAPS = 5
# The SQL item gate under which every item is open: only to tell whether the owner-open
# reader's gate held anything back on a hop (``TraverseTools._owner_hidden``).
OPEN_GATE = "plx_l9_open"
# How long one reader's item-gate result over a slice's handles is reused (an exclusion
# list is re-read on a comparable interval), and how many such results are kept.
SLICE_GATE_SECONDS = 300.0
SLICE_GATE_KEPT = 256
# The slice gate results shared by tools of one gate scope (``_slice_trimmed``).
_SHARED_SLICE_GATE: dict[tuple, tuple[float, bool]] = {}
_SHARED_SLICE_GATE_LOCK = threading.Lock()
# A row's end that is no time: never superseded, or a superseded time that does not parse
# (``_from_t``). Above every fixed-width store time.
_OPEN = "~"
# Per type of a kind (``_slices``): name, markings, handles (JSON list), superseded_at.
# The per-family run facts (``TraverseTools.cell_span``, ``TraverseTools.chunk_span``),
# read for each family ``prime`` is given and folded per delta layer (``_layer_spans``).
SPAN_FACTS = ("cell_span", "chunk_span")
_SLICE_ROWS = {
    "object": "SELECT o.object_type AS name, ov.markings, json_array(ov.l1_handle) AS handles, "
              "ov.superseded_at FROM object_versions ov JOIN objects o "
              "ON o.object_id = ov.object_id",
    "link": "SELECT link_type AS name, markings, evidence_handles AS handles, superseded_at "
            "FROM links",
    "event": "SELECT event_type AS name, markings, json_array(l1_handle) AS handles, "
             "superseded_at FROM events",
}
EVENT_SCAN_CAP = 5000
# An event time written as a date (or a timestamp starting with one): ``_timeline``'s
# window prefilter compares only these.
_DAY_GLOB = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]"
# The phase timings a probe reads (``phase_meter``); None while nobody meters.
_METER: dict[str, dict[str, list[float]]] | None = None
# The per-call work of plx.around a probe reads (``call_meter``); None while nobody meters.
_CALLS: list[dict[str, Any]] | None = None
STEP_GRAIN = 1000  # SQLite VM steps per progress-handler callback while ``call_meter`` is open
MAX_PLAN_STEPS = 8  # distinct plan steps a metered call names
_PLAN_STEP = re.compile(r"^(SCAN|SEARCH) ([A-Za-z_][A-Za-z0-9_]*)"
                        r"(?: USING (?:COVERING |PRIMARY KEY|INTEGER PRIMARY KEY)?"
                        r"(?:INDEX ([A-Za-z_][A-Za-z0-9_]*))?)?")
_FROM = re.compile(r"\bFROM\s+([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE)
MAX_EDGES = 200
MAX_EVENT_OBJECTS = 12
MAX_GAPS = 20
# Build-report gap codes (ontology/project.py) meaning some records of a binding
# were not projected at all: a link to one of them cannot be ruled out.
_RECORD_DROP_CODES = frozenset({"binding_key_absent", "binding_key_not_unique",
                                "capture_versions_overlap"})
# Gap-code prefixes meaning a value could not be read: a property's (``parse_``) or a
# compared link key's (``link_key_``, at ``<link>#<index>@<binding>.<path>``).
_UNREAD_CODES = ("parse_", "link_key_")

_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_LINK_TYPE = re.compile(r"^[A-Z][A-Za-z0-9]{1,63}\.[a-z][a-z0-9_]{0,63}$")
_TIME = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}(?:T[0-9]{2}:[0-9]{2}(?::[0-9]{2}"
                   r"(?:\.[0-9]{1,6})?)?(?:Z|[+-][0-9]{2}:[0-9]{2}))?$")


@contextmanager
def phase_meter() -> Iterator[dict[str, dict[str, list[float]]]]:
    """Meter every plx.around / plx.timeline call in this process while open, as
    {tool: {phase: [calls, seconds, max seconds]}}: each tool's own phases in call order
    (``TraverseTools._laps``) and, under ``store``, the reads kept per store state
    (``_store_cached`` misses: once per store generation; their time is also inside
    the phase that needed them). Counts and timings only, never a row."""
    global _METER
    previous, _METER = _METER, {}
    try:
        yield _METER
    finally:
        _METER = previous


@contextmanager
def call_meter() -> Iterator[list[dict[str, Any]]]:
    """Meter every plx.around call in this process while open, one entry per call:
    ``root_type`` (the root id's object type, ``set`` for a set), ``hops`` (link type and
    direction), ``seconds``, ``vm_steps`` (the SQLite VM steps it ran, the rows it
    examined, counted per STEP_GRAIN) and its heaviest statement: ``heaviest`` (the first
    table or view it reads FROM), ``heaviest_steps`` and ``plan`` (its query plan's SCAN /
    SEARCH steps as verb:table[:index], the first MAX_PLAN_STEPS distinct). Names and
    counts only: the statement text (the trace callback sees it with its values inlined)
    is kept until the call's plan is read, never in an entry."""
    global _CALLS
    previous, _CALLS = _CALLS, []
    try:
        yield _CALLS
    finally:
        _CALLS = previous


class _CallWork:
    """One metered call's VM steps per statement execution, on its connection."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn, self.statements, self.steps = conn, [], []
        self.tick = time.perf_counter()
        conn.set_trace_callback(self._traced)
        conn.set_progress_handler(self._progress, STEP_GRAIN)

    def _traced(self, sql: str) -> None:
        self.statements.append(sql)
        self.steps.append(0)

    def _progress(self) -> int:
        if self.steps:
            self.steps[-1] += STEP_GRAIN
        return 0

    def finish(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """The call's entry (``call_meter``); the handlers are off once it returns. Its
        plan is read while the call's gate function still exists."""
        seconds = time.perf_counter() - self.tick
        from .call_limits import interruptible
        interruptible(self.conn)   # the store's own handler again (call limits)
        self.conn.set_trace_callback(None)
        root = arguments["from"]
        entry: dict[str, Any] = {
            "root_type": "set" if root.startswith("set:") else root.split(":", 1)[0],
            "hops": [f"{h['link_type']}:{h['direction']}" for h in arguments["path"]],
            "seconds": round(seconds, 3), "vm_steps": sum(self.steps),
            "heaviest": None, "heaviest_steps": 0, "plan": []}
        if self.steps:
            index = max(range(len(self.steps)), key=self.steps.__getitem__)
            sql = self.statements[index]
            found = _FROM.search(sql)
            entry["heaviest"] = found.group(1) if found else None
            entry["heaviest_steps"] = self.steps[index]
            try:
                plan = self.conn.execute("EXPLAIN QUERY PLAN " + sql).fetchall()
            except sqlite3.Error:
                plan = []
            steps = (_PLAN_STEP.match(row[-1]) for row in plan)
            names = (":".join([step[1].lower(), *filter(None, step.groups()[1:])])
                     for step in steps if step)
            entry["plan"] = list(dict.fromkeys(names))
        self.statements.clear()
        return entry


def _metered(tool: str, phase: str, seconds: float) -> None:
    if _METER is None:
        return
    entry = _METER.setdefault(tool, {}).setdefault(phase, [0, 0.0, 0.0])
    entry[0] += 1
    entry[1] += seconds
    entry[2] = max(entry[2], seconds)


# --------------------------------------------------------------------------- time

@lru_cache(maxsize=65536)
def _store_time(text: Any) -> str | None:
    """A store time (ISO date or timestamp, any offset) as fixed-width UTC text at
    L8's millisecond resolution, so SQL compares exactly as plx.find/plx.object
    do; None when unreadable (the row is then not visible)."""
    moment = _parse_time(text) if isinstance(text, str) else None
    return None if moment is None else moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _fixed(moment: dt.datetime) -> str:
    return _to_ms(moment.astimezone(dt.timezone.utc)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _interval(row: Mapping[str, Any]) -> tuple[dt.datetime, dt.datetime] | None:
    """An event as a closed interval: a timestamp is a point, a date its whole UTC
    day, a capture window its window. None when its time cannot be read."""
    if row["time_basis"] == "capture_observed":
        start, end = _parse_time(row["window_start"]), _parse_time(row["window_end"])
        return (start, end) if start and end and end >= start else None
    start = _parse_time(row["time"])
    if start is None:
        return None
    if len(row["time"]) == 10:  # a bare date: the whole day
        return start, _parse_time(row["time"], end_of_day=True)
    return start, start


# --------------------------------------------------------------------------- scope

@dataclass(frozen=True)
class _Scope:
    actor: Actor
    at: dt.datetime
    t: str                      # ``at`` as fixed-width UTC text for SQL
    explicit_at: bool           # a caller-chosen as_known_at (absence never claimed)
    audience_keys: tuple[str, ...]
    held: frozenset[str]
    marking_sets: tuple[str, ...]
    sources: tuple[str, ...]
    gate: str                   # name of this call's SQL item-gate function
    # This call's readings of corroborated mention links: link id -> whether the reader
    # may read every record its corroborating features cite; L1 handle -> object id.
    corroboration: dict[str, Any] = field(default_factory=dict, compare=False)
    handles: dict[str, str | None] = field(default_factory=dict, compare=False)
    # A full reader's people-exclusion tag (``people_excluded.full_reader``), else "".
    people: str = ""

    @cached_property
    def _encoded(self) -> tuple[str, str]:
        # once per scope: every query of the call passes the reader's audience keys
        return encoded_list(self.audience_keys), encoded_list(self.marking_sets)

    @cached_property
    def _documents(self) -> dict[str, str]:
        # once per scope: the documents search marks beyond this reader
        # (``operating.search.document_marks``), withheld as any unreadable object
        return document_marks.params(self.held, self.people)

    def params(self, **extra: Any) -> dict[str, Any]:
        aud, marks = self._encoded
        return {"t": self.t, "aud": aud, "marks": marks, **self._documents, **extra}


def _live(alias: str) -> str:
    return (f"plx_l9_time({alias}.recorded_at) <= :t AND ({alias}.superseded_at IS NULL "
            f"OR plx_l9_time({alias}.superseded_at) > :t)")


def _from_t(alias: str) -> str:
    """Rows live at T or recorded later (an unreadable end time counts too)."""
    return (f"({alias}.superseded_at IS NULL OR plx_l9_time({alias}.superseded_at) IS NULL "
            f"OR plx_l9_time({alias}.superseded_at) > :t)")


def _item_gate_sql(gate: str, column: str) -> str:
    """SQL: the item gate ``gate`` (``TraverseTools._gate_function``: L8's
    ``OntologyTools._item_allowed``) of the handle in ``column``, called only on a handle
    of a scheme an item ACL may gate (``_ITEM_ACL_SCHEMES``): a handle of any other scheme
    passes that rule without a read, so it passes here without a call (a 75k-record
    count read every version's gate in a second statement round, 7 s, 11-10). A
    ``LIKE`` matches at least the handles the rule gates (``_`` matches any character,
    SQLite folds case), so no gated handle skips the call; a null or scheme-less text
    is still the gate's (it denies)."""
    held = " OR ".join(f"{column} LIKE '{scheme}://%'" for scheme in sorted(_ITEM_ACL_SCHEMES))
    return (f"(CASE WHEN {column} LIKE '%://%' AND NOT ({held}) THEN 1 = 1 "
            f"ELSE {gate}({column}) END)")


def _visible_object(alias: str, gate: str | None) -> str:
    """SQL: object ``alias`` is readable at T (see the module docstring). ``gate`` None:
    everything but the item gate, which the caller then applies to the handles of the
    object's versions from T on (``_hop_reach``)."""
    gated = "" if gate is None else f"OR NOT {_item_gate_sql(gate, 'v2.l1_handle')} "
    return (f"{alias}.audience_key IN (SELECT value FROM json_each(:aud)) "
            f"AND EXISTS (SELECT 1 FROM object_versions v1 WHERE v1.object_id = {alias}.object_id "
            f"AND {_live('v1')}) "
            f"AND NOT EXISTS (SELECT 1 FROM object_versions v2 WHERE v2.object_id = "
            f"{alias}.object_id AND {_from_t('v2')} AND (v2.markings NOT IN "
            f"(SELECT value FROM json_each(:marks)) {gated}"
            f"OR plx_l9_time(v2.recorded_at) IS NULL)) "
            f"AND {document_marks.sql(alias + '.object_id')}")


# ``_item_gate_sql``'s rule in Python: a handle a ``LIKE '<scheme>://%'`` of an item-ACL
# scheme matches (``_`` any character, ASCII case folded as SQLite does).
_ITEM_GATED_HANDLE = re.compile(
    "|".join("".join("." if ch == "_" else re.escape(ch) for ch in scheme) + "://"
             for scheme in sorted(_ITEM_ACL_SCHEMES)), re.IGNORECASE | re.ASCII | re.DOTALL)


def _item_gated(handle: Any) -> bool:
    """Whether ``_item_gate_sql`` calls the item gate on ``handle``: any value but a
    text with ``://`` whose scheme no item ACL gates (that one passes uncalled)."""
    return (not isinstance(handle, str) or "://" not in handle
            or _ITEM_GATED_HANDLE.match(handle) is not None)


def _all_pass(check: Callable[[Any], int], encoded: Any) -> bool:
    """Whether every handle of a JSON handle list passes the item gate ``check``, as
    ``NOT EXISTS (... json_each(list) WHERE NOT gate(value))`` decides it, the gate
    called only where ``_item_gate_sql`` calls it (``_item_gated``); a list that does
    not parse fails (closed)."""
    if encoded is None:
        return True
    try:
        value = json.loads(encoded) if isinstance(encoded, (str, bytes)) else encoded
    except ValueError:
        return False
    members = (value.values() if isinstance(value, dict)
               else value if isinstance(value, list) else (value,))
    try:
        return all(check(h) for h in members if _item_gated(h))
    except Exception:  # noqa: BLE001 - a failing check denies
        return False


def _visible_value(alias: str, gate: str | None) -> str:
    """SQL: value row ``alias`` is live at T, held, gated, and no later row of the
    same property carries a marking the reader lacks. ``gate`` None: not item-gated
    here; the caller gates each row's ``l1_handle`` (``_displays``)."""
    gated = "" if gate is None else f"AND {_item_gate_sql(gate, alias + '.l1_handle')} "
    return (f"{_live(alias)} AND {alias}.markings IN (SELECT value FROM json_each(:marks)) "
            f"{gated}AND NOT EXISTS (SELECT 1 FROM object_values w "
            f"WHERE w.object_id = {alias}.object_id AND w.property = {alias}.property "
            f"AND {_from_t('w')} AND w.markings NOT IN (SELECT value FROM json_each(:marks)))")


# --------------------------------------------------------------------------- tools

class TraverseTools:
    """``plx.around`` and ``plx.timeline`` over one projection store.

    ``base``: the host's L8 ``OntologyTools``. Its store, policy, item gate,
    schema, contracts, clock and meta/freshness rules are shared, so the four
    tools apply one permission rule. The set registry is L8's (``base.sets``), so
    a handle made by any of the four tools is a root for any other; the store's
    lock (``StoreReader.lock``) serialises every call on the shared connection.
    """

    def __init__(self, base: OntologyTools) -> None:
        self.base = base
        self.store: StoreReader = base.store
        self.contracts = base.contracts
        self.limits = self.contracts["limits"]
        self.sets: SetRegistry = base.sets
        self._source_index: dict[tuple[str, str], tuple[str, ...]] | None = None
        # (actor, store state, the slice's gated handles) -> whether one fails the item
        # gate, for ``SLICE_GATE_SECONDS``: one page's many walks over the same message
        # types re-check thousands of mail items once, not per walk.
        self._slice_gate: dict[tuple, tuple[float, bool]] = {}
        # This tools' registered item gates: SQL function name -> the same check in
        # Python (``_hop_reach`` applies it to a hop's rows read once without it).
        self._gate_checks: dict[str, Callable[[Any], int]] = {}
        with self.store.lock:
            self.store.conn.create_function("plx_l9_time", 1, _store_time,
                                            deterministic=True)
            self.store.conn.create_function("plx_l9_gated", 1, _gated_text,
                                            deterministic=True)
            # every item open: an owner hop's reach before the item gate (``_owner_hidden``)
            self.store.conn.create_function(OPEN_GATE, 1, lambda _handle: 1,
                                            deterministic=True)

    @property
    def schema(self):  # noqa: ANN201 - L8 SchemaView or None
        return self.base.schema

    @property
    def policy(self) -> ReadPolicy:
        """The base's policy as it is now (a host may decide it again per call)."""
        return self.base.policy

    # ------------------------------------------------------------------ entry

    def call(self, name: str, arguments: Any, actor: Actor) -> dict[str, Any]:
        """Run one tool for ``actor``; the result always satisfies the contract."""
        pin = getattr(self.store, "one_version", None)
        with pin() if pin is not None else nullcontext():
            return self._call(name, arguments, actor)

    def _call(self, name: str, arguments: Any, actor: Actor) -> dict[str, Any]:
        if name not in TOOL_NAMES:
            raise KeyError(name)
        contract = self.contracts["tools"][name]
        if not isinstance(arguments, dict):
            return self._checked(name, _error("invalid_input", "arguments must be an object"))
        if name == "plx.around" and "mode" in arguments:
            # what_if / why (operating/ontology_tools_impact.py): composed of this reader's
            # own plx.around and plx.object calls through the host table, outside the lock
            impact = getattr(self, "impact", None)
            if impact is None:
                return self._checked(name, _error(
                    "invalid_input", "mode is not served by this host",
                    "walk the links with path instead"))
            return impact.call(arguments, actor)
        if name == "plx.around" and "change" in arguments:
            return self._checked(name, _error("invalid_input",
                                              "change needs mode what_if"))
        problems = validate(arguments, contract["input"], root=self.contracts, limit=3)
        if problems:
            return self._checked(name, _error("invalid_input", "; ".join(problems)))
        handler = {"plx.around": self._around, "plx.timeline": self._timeline}[name]
        snap = current_snapshot()
        with self.store.lock:  # one call at a time on the shared connection
            if snap is not None:   # one gate per reader for the whole snapshot
                gate_name = self._snapshot_gate(snap, actor)
            else:
                gate_name = "plx_l9_gate_" + secrets.token_hex(8)
                check = self._gate_function(actor)
                self.store.conn.create_function(gate_name, 1, check, deterministic=True)
                self._gate_checks[gate_name] = check
            work = (_CallWork(self.store.conn)
                    if _CALLS is not None and name == "plx.around" else None)
            try:
                result = handler(arguments, actor, gate_name)
            except ToolError as exc:
                result = _error(exc.code, exc.message, exc.hint)
                try:
                    result["meta"] = self.base._meta(self.base._store_meta(),
                                                     self.base.clock(), ())
                except ToolError:
                    pass
            except sqlite3.Error as exc:
                result = _error("store_unavailable",
                                f"the projection store could not be read "
                                f"({type(exc).__name__})", "rebuild or reopen the projection store")
            finally:
                if work is not None:
                    entry = work.finish(arguments)
                    if _CALLS is not None:
                        _CALLS.append(entry)
                if snap is None:
                    self._gate_checks.pop(gate_name, None)
                    self.store.conn.create_function(gate_name, 1, None)
        return self._checked(name, result)

    def _snapshot_gate(self, snap: dict[str, Any], actor: Actor) -> str:
        """The item gate's SQL function for ``actor`` on this store for the rest of the
        snapshot (``snapshot_reads``), registered on first use and dropped when the
        snapshot ends: its per-handle decisions, which a call's own gate decides afresh
        (on Postgres each gated statement runs again for the handles it has not seen),
        are the same reader's decisions for every call of one page read, as a plan run's
        are (``run_memo``). Another reader, or another store, is another gate. Called
        under ``store.lock``."""
        gates = snap.setdefault("gates", {})
        conn, store = self.store.conn, self.store
        key = (id(conn), id(self.base), actor)
        held = gates.get(key)
        if held is not None and held[0] is conn and held[1] is self.base:
            return held[2]
        name = "plx_l9_gate_" + secrets.token_hex(8)   # a reused id is a new gate
        check = self._gate_function(actor)
        conn.create_function(name, 1, check, deterministic=True)
        self._gate_checks[name] = check
        gates[key] = (conn, self.base, name)
        checks = self._gate_checks

        def drop() -> None:
            with store.lock:
                checks.pop(name, None)
                conn.create_function(name, 1, None)
        snap.setdefault("closers", []).append(drop)
        return name

    def _checked(self, name: str, result: dict[str, Any]) -> dict[str, Any]:
        problems = validate(result, self.contracts["tools"][name]["output"],
                            root=self.contracts, limit=5)
        if problems:
            return _error("contract_violation", "output failed the contract: "
                                                 + "; ".join(problems))
        if _envelope_bytes(result) > self.limits["max_result_bytes"]:
            return _error("result_too_large", "the answer does not fit one response",
                          "narrow the request (path, filters, limit)")
        return result

    def _gate_function(self, actor: Actor) -> Callable[[Any], int]:
        """L8's item-level ACL re-check (``OntologyTools._item_allowed``) as an SQL
        function for this call, cached per handle."""
        cache: dict[str, int] = {}

        def check(handle: Any) -> int:
            if not isinstance(handle, str) or "://" not in handle:
                return 0
            if handle not in cache:
                cache[handle] = 1 if self.base._item_allowed(actor, handle) else 0
            return cache[handle]

        # A full reader's or the owner's key (``people_excluded.gate_keys``): on Postgres
        # ``sq_item_gate`` decides their covered handles by the set; else the gate is called.
        from operating.pg.people_excluded import gate_keys
        check.item_keys = gate_keys(self.base, actor)  # type: ignore[attr-defined]
        return check

    # ------------------------------------------------------------------ scope

    def _scope(self, actor: Actor, arguments: Mapping[str, Any], gate: str,
               pinned: tuple[dt.datetime, bool] | None = None) -> _Scope:
        text = arguments.get("as_known_at")
        if text is not None:
            at = _parse_time(text, end_of_day=True)
            if at is None:
                raise ToolError("invalid_input", "as_known_at is not a valid date or timestamp")
            explicit = True
        elif pinned is not None:
            at, explicit = pinned
        else:
            at, explicit = self.base.clock().astimezone(dt.timezone.utc), False
        keys, held, sets, granted = reader_grants(self, self.policy, actor,
                                                  self._audience_keys())
        from operating.pg.people_excluded import filter_tag
        return _Scope(actor, at, _fixed(at), explicit, keys, held, sets, granted, gate,
                      people=filter_tag(self.base, actor))

    def prime(self, cell_families: Sequence[str] = ()) -> None:
        """Read every reader-independent store fact now (``_store_cached``'s keys), so no
        reader's call pays for them: a host does this once when it opens a store
        generation (``ontology_host.tool_table``), before it serves. Nothing here
        depends on a reader or a policy. An unreadable store (an older format, a failed
        read) primes nothing: the call that needs a fact reads it, and fails, as before.
        ``cell_families``: audience families whose value-cell span (``cell_span``) is
        read too.

        The facts of a store file are kept beside it (``facts_path``) for every later
        process that opens the same unchanged file with the same fact code: reading
        them scans the whole store (about 10 GB and a minute on 2.5M objects), and
        every MCP session, harness and console process opens the generation anew."""
        try:
            with self.store.lock:
                if self.store.format_problem() is not None:
                    return
                kept = _store_identity(self.store.conn)
                if kept is not None and self._kept_facts(*kept, cell_families):
                    return
                self._audience_keys()
                self._audiences()
                self._event_type_maps()
                for kind in _SLICE_ROWS:
                    self._slices(kind)
                for family in cell_families:
                    self.cell_span(family)
                    self.chunk_span(family)
                # only facts read whole over one store state: a store that moved part
                # way (a Postgres layer applied meanwhile) restarted them, and keeping
                # what was left kept a file no reader could use
                if kept is not None and set(_fact_keys(cell_families)) <= set(
                        self.store.facts[1]):
                    _save_facts(*kept, self.store.facts[1])
        except sqlite3.Error:
            self.store.facts = None

    def prime_lazily(self, cell_families: Sequence[str] = ()) -> bool:
        """``prime`` off the request path: the facts kept beside the store file are loaded
        when they are there (a build keeps them before it serves a generation,
        ``prime_store_facts``); else they are read in the background, once per store file
        per process, by worker processes (``prime_store_facts``) and kept beside the file,
        and this returns at once. A call that needs a fact before they are kept waits for
        that read (``_store_cached``, at most ``BACKGROUND_WAIT_SECONDS``) instead of
        scanning the store itself. A store under ``LAZY_MIN_BYTES`` is primed at once
        (``prime``). True when the facts were loaded now."""
        self._families = tuple(cell_families)
        try:
            with self.store.lock:
                if self.store.format_problem() is not None:
                    return False
                kept = _store_identity(self.store.conn)
                if kept is None:
                    return False   # a store that keeps no facts: each read as before
                if self._kept_facts(*kept, cell_families):
                    return True
                if getattr(self.store.conn, "_pg", None) is not None \
                        and not facts_keeper_on():
                    # the keeper off for this host's sessions: each call reads what it
                    # needs itself (a slice per type), nothing read whole in the background
                    return False
                if getattr(self.store.conn, "_pg", None) is not None:
                    # Postgres: no file for worker processes to read; the facts are read
                    # by a thread on a reader of its own and kept (a whole-store scan
                    # per fact: on the request path each one held a call for minutes)
                    layers = _delta_folder(self.store)
                    self._pending = (kept, tuple(cell_families),
                                     _background_prime(kept, cell_families,
                                                       read=lambda families: (
                                                           self._pg_prime_reader(
                                                               families, layers,
                                                               apart=True))))
                    return False
            if os.path.getsize(kept[0]) < LAZY_MIN_BYTES:   # a small store: read them now
                self.prime(cell_families)
                return True
        except (sqlite3.Error, OSError):
            return False
        self._pending = (kept, tuple(cell_families), _background_prime(kept, cell_families))
        return False

    def _pg_prime_reader(self, cell_families: Sequence[str],
                         layers: Path | None = None, *, apart: bool = False) -> None:
        """The facts of the database's data version kept: by one process of the host at a
        time (a lock beside the marker file; the others then find them kept), folded from
        an earlier version's facts over the delta layers applied since
        (``catch_up_pg_facts``, seconds a layer) when it can, else read in full by
        ``prime`` on a Postgres reader of its own (this one's lock stays free for the
        calls meanwhile). ``apart``: in a process of its own (``_keep_pg_facts_apart``),
        so a serving process never holds a whole read's rows."""
        text = getattr(self.store, "text_reader", None)
        try:   # the host's word index generation, as ``prime_pg_facts`` is given it
            text_store = next((row[2] for row in text.conn.execute("PRAGMA database_list")
                               if row[1] == "main"), None) if text is not None else None
        except sqlite3.Error:
            text_store = None
        keep = _keep_pg_facts_apart if apart else keep_pg_facts
        keep(self.store.conn.dsn, cell_families, text_store=text_store or None,
             layers=layers, only=bool(getattr(self.store, "only", False)))

    def _kept_facts(self, store: str, identity: Mapping[str, Any],
                    cell_families: Sequence[str]) -> bool:
        """Fill the store's facts from the file kept beside it: only when it was read
        from this very file (``_store_identity``) by this fact code and holds every fact
        ``prime`` reads; anything else (absent, foreign, corrupt) loads nothing."""
        conn = self.store.conn
        stamp = (conn.execute("PRAGMA data_version").fetchone()[0], conn.total_changes)
        if getattr(conn, "_pg", None) is not None \
                and str(identity.get("data_version")) != str(stamp[0]):
            # Postgres moved on since ``identity`` was read (a delta layer landed while a
            # request waited on the background read): that version's facts are never
            # stamped as the current one's, or a layer's new marking or gated handle
            # could read as absent instead of hidden
            return False
        facts = _load_facts(store, identity)
        wanted = {"audience_keys", "audiences", "event_types",
                  *(("slices", kind) for kind in _SLICE_ROWS),
                  *((kind, family) for kind in SPAN_FACTS for family in cell_families)}
        if facts is None or not wanted <= set(facts):
            return False
        self.store.facts = (stamp, facts)
        self.store.remember_audience_keys(facts["audience_keys"])
        return True

    def _store_cached(self, key: Any, read: Callable[[], Any], *, wait: bool = True) -> Any:
        """``read()``, kept on the store's reader until the store changes: a commit on
        another connection (``PRAGMA data_version``) or a write on this one
        (``total_changes``), so every table over one open reader shares it. Only facts
        that hold for every reader are kept (each call applies its reader's grants to
        them), and only those whose read scans a whole table: no index leads with an
        audience key or a link type, so reading them per call grew with the store.
        ``wait`` False: a fact an index reads at once is read here, never waited for from
        a background read of the store state's facts."""
        facts = self._current_facts(key, wait=wait)
        if key not in facts:
            tick = time.perf_counter()
            facts[key] = self._cut_read(read)
            _metered("store", ".".join(key) if isinstance(key, tuple) else key,
                     time.perf_counter() - tick)
        return facts[key]

    def _cut_read(self, read: Callable[[], Any]) -> Any:
        """``read()``; on Postgres inside ``call_limits.facts_cut`` ended at the SQL
        deadline (a cancelled statement raises ``sqlite3.OperationalError("interrupted")``,
        which a call answers ``store_unavailable``, and nothing is kept)."""
        from . import call_limits
        bounded = getattr(self.store.conn, "deadline_bounded", None)
        if bounded is None or not call_limits.facts_cut_now():
            return read()
        try:
            with bounded():
                return read()
        except sqlite3.Error:
            raise
        except Exception as exc:  # noqa: BLE001 - only a cancelled statement is a cut
            if type(exc).__name__ == "QueryCanceled":
                raise sqlite3.OperationalError("interrupted") from exc
            raise

    def _current_facts(self, key: Any, *, wait: bool = True) -> dict[Any, Any]:
        """The facts kept for the store state this reader sees now (``_store_cached``),
        reading none itself: on Postgres, after a delta layer moved the data version, the
        new version's facts once one process of the host has folded them from the
        version before over the layers since or read them (``prime_lazily``,
        single-flight across processes) and this one waited for them, when ``key`` is
        not already among them. Never an earlier version's facts: they decide what a
        reader may not see and what is absent, and a layer's new marking, audience or
        gated handle would read as absent instead of hidden."""
        conn = self.store.conn
        stamp = (_data_version(self.store, conn), conn.total_changes)
        facts = self.store.facts
        if facts is None or facts[0] != stamp:
            if facts is not None and getattr(conn, "postgres", False):
                _stash_stale(self.store, facts[1])   # ``_slices_or_stale``
            # Postgres: what is loaded now, read before any fact of this state is, so the
            # facts kept under it hold at least that (``_carried``)
            mark = _pg_layer_mark(conn) if getattr(conn, "postgres", False) else None
            carried = self._carried(facts, mark) if facts is not None else {}
            facts = self.store.facts = (stamp, carried)
            if mark is not None:
                facts[1][_LAYER_MARK] = mark
            families = getattr(self, "_families", None)
            if families is not None and getattr(conn, "_pg", None) is not None:
                # Postgres moved on (a delta layer): the new version's kept facts (the
                # follower keeps them, ``fold_layer_facts``), else read in the background
                # while the slices carried over the layer serve meanwhile
                self.prime_lazily(families)
                facts = self.store.facts
        pending = getattr(self, "_pending", None)
        if key not in facts[1] and pending is not None and wait:
            # facts being read in the background (``prime_lazily``): wait for them
            (path, identity), families, done = pending
            postgres = getattr(conn, "_pg", None) is not None
            # one wait per read: a call after one that waited it out only looks
            # Event.wait: False only when it timed out
            ready = done.wait(0 if getattr(self, "_waited", None) is done
                              else _pg_request_wait(path, deadline=True, conn=conn) if postgres
                              else BACKGROUND_WAIT_SECONDS) is not False
            if postgres and not ready:
                self._waited = done
                # still being read: this call reads what it needs itself (a slice per
                # type, ``_slices_of``) and the next call loads them once kept; a call
                # never waits out a whole read (30 minutes and more cold)
                return facts[1]
            self._pending = None
            if self._kept_facts(path, identity, families):
                facts = self.store.facts
            elif getattr(conn, "_pg", None) is not None:
                # a layer landed during the wait: the current version's facts when kept
                # (the follower folds them), else read for it in the background and
                # waited on once more; this key is read directly when that misses too
                self.prime_lazily(families)
                again = getattr(self, "_pending", None)
                if again is not None:
                    (path, identity), families, done = again
                    if done.wait(0 if getattr(self, "_waited", None) is done
                                 else _pg_request_wait(path, deadline=True, conn=conn)) is False:
                        self._waited = done
                    else:
                        self._pending = None
                        self._kept_facts(path, identity, families)
                current = (conn.execute("PRAGMA data_version").fetchone()[0],
                           conn.total_changes)
                if self.store.facts is None or self.store.facts[0] != current:
                    self.store.facts = (current, {})
                facts = self.store.facts
        return facts[1]

    def _carried(self, old: tuple[Any, dict], mark: Mapping[str, Any] | None) -> dict:
        """The slice facts of the previous Postgres store state kept over the delta layers
        applied since (``_layer_change``), each patched with the rows of the objects
        those layers replaced (``ontology.applied_owned``): a layer changes only its own
        objects' versions, their links and their events, so the per-type facts of every
        other row stand. Without this, every layer made each tool process scan again the
        types its next calls touched (70 s each, ten processes at once, after every
        layer). The patch only adds (``_patched_slices``): a row the layer removed keeps
        its markings and end in the facts, which makes a slice look less covered, never
        more. Any other change (another generation, a migration or any other load
        state written, a layer whose replaced objects are not all recorded, a failed
        read) carries nothing: the facts are read again as before."""
        before = old[1].get(_LAYER_MARK)
        kept = {key: value for key, value in old[1].items()
                if isinstance(key, tuple) and key[:1] in (("slice_of",), ("slices",))}  # guard-ok: tuple-prefix shape test, not content
        # Also carried, each patched by adding the replaced objects' own rows: the
        # audience keys per object type and the links with an odd slot text (both
        # whole-table reads, half a minute each under load, 2026-11-11). Only adding
        # keeps them safe: an extra audience key makes a slice look less covered, an
        # extra odd link is read the composed way, which is right for any link.
        more = {key: old[1][key] for key in ("audiences", _LINK_ODD) if key in old[1]}
        if before is None or mark is None or not (kept or more):
            return {}
        try:
            changed = _pg_changed_since(self.store.conn, old[0][0])
            layers = _layer_change(before, mark, changed)
            if layers is None:
                return {}
            owned = _pg_owned(self.store.conn, layers, mark)
            if owned is None:
                return {}
            patch = {kind: self._read_slice_rows(kind, owned) for kind in _SLICE_ROWS
                     if owned and any(key[1] == kind for key in kept)}
            carried_more = self._patched_more(more, owned)
        except Exception:   # noqa: BLE001 - any doubt (a failed read): read them again
            return {}
        return {**carried_more, **{key: _patched_slices(value, patch.get(key[1]) or {}, key[2]
                                                        if key[0] == "slice_of" else None)
                                   for key, value in kept.items()}}

    def _patched_more(self, more: Mapping[Any, Any], owned: Sequence[str]) -> dict:
        """``_carried``'s audiences and odd links with the rows of the ``owned`` objects
        added. The odd links are carried only while they stay within the reader's cap
        and it can read them by object (else dropped: read again)."""
        out: dict[Any, Any] = {}
        if "audiences" in more:
            grown = {name: set(keys) for name, keys in more["audiences"].items()}
            if owned:
                for name, key in self.store.conn.execute(
                        "SELECT object_type, audience_key FROM objects WHERE object_id IN "
                        "(SELECT value FROM json_each(:ids)) GROUP BY 1, 2",
                        {"ids": json.dumps(list(owned))}):
                    grown.setdefault(name, set()).add(key)
            out["audiences"] = {name: tuple(sorted(keys, key=str))
                                for name, keys in grown.items()}
        odd, odd_of = more.get(_LINK_ODD), getattr(self.store, "link_odd_of", None)
        if odd is not None and odd_of is not None:
            added = odd_of(list(owned)) if owned else []
            if added is not None:
                joined = sorted(set(odd) | set(added))
                if len(joined) <= getattr(self.store, "link_odd_cap", 0):
                    out[_LINK_ODD] = joined
        return out

    def _read_slice_rows(self, kind: str, owned: Sequence[str]
                         ) -> dict[str, tuple[dict[str, str], dict[str, str] | None]]:
        """``_slices``' facts of only the rows of these objects: their versions (object),
        the links from or to them, the events relating them."""
        native = getattr(self.store, "slice_rows", None)
        if kind == "link" and native is not None:
            # Postgres: by the from and to indexes; the composed ``links`` read of
            # these few objects' links scanned all 25M (minutes, measured 2026-11-08)
            found = native(kind, sorted(GATED_SCHEMES), objects=list(owned))
            if found is not None:
                return _folded_slices(found)
        rows = _SLICE_ROWS[kind]
        ids = "(SELECT value FROM json_each(:ids))"
        if kind == "object":
            rows = f"{rows} WHERE o.object_id IN {ids}"
        elif kind == "link":
            rows = f"{rows} WHERE from_object IN {ids} UNION ALL {rows} WHERE to_object IN {ids}"
        else:
            rows = (f"{rows} WHERE event_id IN (SELECT event_id FROM event_objects "
                    f"WHERE object_id IN {ids})")
        return self._grouped_slices(rows, {"ids": json.dumps(list(owned))})

    @staticmethod
    def _laps(tool: str) -> Callable[[str], None]:
        """``lap(phase)``: the time since the previous lap (or this call) is ``phase``'s
        (``phase_meter``); a no-op while nobody meters."""
        if _METER is None:
            return lambda phase: None
        last = [time.perf_counter()]

        def lap(phase: str) -> None:
            now = time.perf_counter()
            _metered(tool, phase, now - last[0])
            last[0] = now

        return lap

    def _audience_keys(self) -> tuple[str, ...]:
        """Every audience key the store's objects carry. On Postgres an index read (0.05
        s), never a wait for a new store state's facts read in the background (64 s of
        one customer margin, 2026-11-13)."""
        conn = self.store.conn
        if getattr(conn, "postgres", False):
            def read_pg() -> tuple[str, ...]:
                stamp = (_data_version(self.store, conn), conn.total_changes)
                ttl = _PG_SLICE_TTL_S if _pg_table_has_at_least(
                    conn, "objects", _PG_FAST_MIN_EVENTS) else 0.0
                return _PG_FACTS_CACHE.get_or_compute(
                    ("audience_keys", _pg_conn_key(conn), stamp),
                    lambda: tuple(self.store.audience_keys()),
                    ttl=ttl,
                )
            return self._store_cached("audience_keys", read_pg, wait=False)
        return self._store_cached("audience_keys",
                                  lambda: tuple(self.store.audience_keys()),
                                  wait=True)

    def set_links(self, root: str, actor: Any) -> frozenset[str] | None:
        """The link types walked to reach a root's records: none for one object id, the
        set's recorded ones for a set handle, None when the set's making is not known
        (a registry recording none, a set made without them): fail closed."""
        if not root.startswith("set:"):
            return frozenset()
        links = getattr(self.sets, "links", None)
        return links(root, actor) if links is not None else None

    def _root(self, scope: _Scope, root: str) -> tuple[list[str], list[dict]]:
        """(visible object ids of an object id or set handle root, its gaps: a
        ``not_in_projection`` gap when some ids of the root are not in this store and a
        ``policy_changed_since_handle`` gap when some are no longer readable for this
        reader; both when both hold. The second never says how many: the count of
        objects a revocation hid is not the reader's to know).

        A set or object plx.find answered from a live lookup exists only in a
        discarded throw-away store: traversing it here would answer "nothing" as if
        complete, so it is refused (``not_in_projection``). Defensively, any id of a
        handle that the store does not hold at all yields the gap and the caller
        marks its answer incomplete."""
        live_hint = LIVE_LOOKUP_HINT
        if root.startswith("set:"):
            ids = self.sets.resolve(root, scope.actor)
            if ids is None:
                raise ToolError("handle_expired",
                                "the set handle is unknown, expired or belongs to another reader",
                                "repeat the plx.find or plx.around call that made it")
            if getattr(self.sets, "is_live", None) and self.sets.is_live(root, scope.actor):
                raise ToolError("not_in_projection",
                                "the set came from a live lookup, not the projection store",
                                live_hint)
        else:
            ids = (root,)
        visible = self._visible_ids(scope, ids)
        if not root.startswith("set:") and not visible:
            if getattr(self.sets, "live_id", None) and self.sets.live_id(root, scope.actor):
                raise ToolError("not_in_projection",
                                "the object came from a live lookup, not the projection store",
                                live_hint)
            raise ToolError("object_not_found", "no such object is visible to this reader",
                            "resolve the identifier with plx.find first")
        gaps: list[dict] = []
        if root.startswith("set:"):
            held = {row[0] for row in self.store.conn.execute(
                "SELECT object_id FROM objects WHERE object_id IN "
                "(SELECT value FROM json_each(?))", (json.dumps(sorted(set(ids))),))}
            missing = len(set(ids) - held)
            unseen = (set(ids) & held) - visible
            later = self._captured_after(scope, unseen)
            hidden = bool(unseen - later)
            if missing:
                gaps.append(_gap("unknown", "not_in_projection", root,
                                 f"{missing} object(s) of this set are not in the projection "
                                 "store and were not traversed"))
            if hidden:
                # The handle named objects its creator could see; this reader's grants or
                # markings now hide some of them (a revocation since the handle was made).
                # They are not traversed, the answer is never complete, and how many is
                # not said.
                gaps.append(_gap("inaccessible", "policy_changed_since_handle", root,
                                 "some objects of this set are no longer readable for this "
                                 "reader and were not traversed"))
            if getattr(self.sets, "is_withheld", None) and self.sets.is_withheld(
                    root, scope.actor):
                gaps.append(_gap("inaccessible", WITHHELD, root,
                                 "this set came from an answer this reader's grants trimmed: "
                                 "it holds only what the reader may read, not the whole set"))
            whole, matched = (self.sets.completeness(root, scope.actor)
                              if getattr(self.sets, "completeness", None) else (False, None))
            if not whole:
                gaps.append(_gap("unknown", SET_INCOMPLETE, root,
                                 "this set came from an answer that did not hold every "
                                 "match (a capped scan, a cut, an unbuilt projection or a "
                                 "walk from such a set)"
                                 + (f": {matched} matched, the set holds {len(ids)}"
                                    if matched is not None else "")
                                 + "; whatever is counted or walked from it is at least "
                                 "that many, never all there is"))
            if getattr(self.sets, "is_lead", None) and self.sets.is_lead(root, scope.actor):
                gaps.append(_gap("unknown", LEAD_BASIS, root,
                                 "this set holds records reached only through lead-tier "
                                 "links: whatever is walked, counted, totalled or listed "
                                 "from it is a likely match, never a confirmed one; say it "
                                 "as a lead (claims with lead true)"))
            if later:
                gaps.append(_gap("not_ingested", CAPTURED_AFTER, root,
                                 f"{len(later)} object(s) of this set were first captured "
                                 "after as_known_at: nothing was known of them then, so they "
                                 "are not counted; that is not evidence they did not exist"))
        return [oid for oid in ids if oid in visible], gaps

    @staticmethod
    def _l8_scope(scope: _Scope) -> _L8Scope:
        """L8's scope of this call: the grants ``OntologyTools._scope`` decides, taken
        from this scope (decided by the same rule), so no store read repeats them."""
        return _L8Scope(scope.actor, scope.audience_keys, scope.held, scope.marking_sets,
                        scope.sources, scope.at)

    def _visible_ids(self, scope: _Scope, ids: Iterable[str],
                     admitted: tuple[_L8Scope, Collection[str]] | None = None) -> set[str]:
        """Ids L8's visibility check (``OntologyTools._visible_versions``) admits
        and that also pass these from-T rule (every version from T on is
        held and passes the item gate): never wider than plx.object.

        ``admitted``: (an L8 scope, the ids L8's check already admitted under it in this
        call). When it is this call's very scope, L8's check is not read again (the same
        rule, the same reader: a 76k-record count read it twice, 10 s); any other scope
        is checked anew."""
        ids = sorted(set(ids))
        if not ids:
            return set()
        snap = current_snapshot()
        l8 = self._l8_scope(scope)
        snap_memo: dict[str, bool] | None = None
        if snap is not None and admitted is None:
            snap_key = (id(self.store), id(self.base), scope.actor, scope.t,
                        scope.explicit_at, scope.marking_sets, scope.audience_keys)
            snap_memo = snap.setdefault("visible_ids", {}).setdefault(snap_key, {})
            missing = [oid for oid in ids if oid not in snap_memo]
            if not missing:
                return {oid for oid in ids if snap_memo.get(oid)}
        else:
            missing = ids
        check = self._gate_checks.get(scope.gate)
        if check is None:
            rows = self.store.conn.execute(
                "SELECT o.object_id FROM objects o WHERE o.object_id IN "
                f"(SELECT value FROM json_each(:ids)) AND {_visible_object('o', scope.gate)}",
                scope.params(ids=json.dumps(missing)))
            strict = {row[0] for row in rows}
        else:   # read once without the item gate, gated here (``_hop_reach``)
            rows = self.store.conn.execute(
                "SELECT o.object_id, (SELECT json_group_array(v3.l1_handle) FROM "
                f"object_versions v3 WHERE v3.object_id = o.object_id AND {_from_t('v3')}) "
                "AS x_handles FROM objects o WHERE o.object_id IN "
                f"(SELECT value FROM json_each(:ids)) AND {_visible_object('o', None)}",
                scope.params(ids=json.dumps(missing)))
            strict = {row[0] for row in rows if _all_pass(check, row[1])}
        if admitted is not None and admitted[0] == l8:
            return strict & set(admitted[1])
        visible_now = strict & set(self.base._visible_versions(l8, sorted(strict))) if strict else set()
        if snap_memo is not None:
            for oid in missing:
                snap_memo[oid] = oid in visible_now
            return {oid for oid in ids if snap_memo.get(oid)}
        return visible_now

    def _captured_after(self, scope: _Scope, ids: Iterable[str]) -> set[str]:
        """Those of ``ids`` this reader may read now whose every version was recorded
        after T: nothing was known of them at T. An unreadable recording time never
        counts as later (it stays not visible, for the reason the caller states)."""
        ids = sorted(set(ids))
        if not ids:
            return set()
        later = {row[0] for row in self.store.conn.execute(
            "SELECT o.object_id FROM objects o WHERE o.object_id IN "
            "(SELECT value FROM json_each(:ids)) AND EXISTS (SELECT 1 FROM object_versions v "
            "WHERE v.object_id = o.object_id) AND NOT EXISTS (SELECT 1 FROM object_versions v "
            "WHERE v.object_id = o.object_id AND (plx_l9_time(v.recorded_at) IS NULL "
            "OR plx_l9_time(v.recorded_at) <= :t))", scope.params(ids=json.dumps(ids)))}
        if not later:
            return later
        now = self.base.clock().astimezone(dt.timezone.utc)
        return later & self._visible_ids(replace(scope, at=now, t=_fixed(now),
                                                 explicit_at=False), later)

    def _versions_at(self, scope: _Scope, ids: Sequence[str]) -> dict[str, sqlite3.Row]:
        """Version live at T of each (already visible) object."""
        if not ids:
            return {}
        uniq = sorted(set(ids))
        snap = current_snapshot()
        if snap is None:
            return {row["object_id"]: row for row in self.store.conn.execute(
                "SELECT * FROM object_versions v WHERE v.object_id IN "
                f"(SELECT value FROM json_each(:ids)) AND {_live('v')}",
                scope.params(ids=json.dumps(uniq)))}
        memo = snap.setdefault("versions_at", {}).setdefault((id(self.store), scope.t), {})
        missing = [oid for oid in uniq if oid not in memo]
        if missing:
            found = {row["object_id"]: row for row in self.store.conn.execute(
                "SELECT * FROM object_versions v WHERE v.object_id IN "
                f"(SELECT value FROM json_each(:ids)) AND {_live('v')}",
                scope.params(ids=json.dumps(missing)))}
            for oid in missing:
                memo[oid] = found.get(oid)
        return {oid: memo[oid] for oid in uniq if memo.get(oid) is not None}

    def _absence_state(self, scope: _Scope, object_types: Iterable[str], kind: str,
                       names: Iterable[str]) -> str:
        """``absent_in_source`` only when the reader's scope covers the whole slice
        and the answer is about now with complete, fresh sources; else ``unknown``.

        The slice: every audience unit holding objects of ``object_types`` is
        readable and none is item-gated (mail, SharePoint, originals); every
        marking on those objects' versions and on the rows of the ``kind`` (link or
        event) types ``names``, at any time, is held, and none of those rows cites an
        item-gated handle. Read from the per-store-state facts ``_slice_trimmed`` reads
        (``_audiences``, ``_slices``), so a call does no store read here. Nothing here
        reaches the answer except the resulting state, which depends only on the
        reader's own grants."""
        if scope.explicit_at:
            return "unknown"
        audiences = self._audiences()
        keys = sorted({k for name in set(object_types) for k in audiences.get(name, ())})
        if not keys or any(k.split(":", 1)[0] in _GATED_AUDIENCES for k in keys):
            return "unknown"
        if not all(self.policy.may_read(scope.actor, k) for k in keys):
            return "unknown"
        sources = {_AUDIENCE_SOURCE.get(k.split(":", 1)[0]) for k in keys} - {None}
        if not sources:
            return "unknown"
        for entry in self.base._freshness(self.base._store_meta(), sources):
            if entry.get("completeness") != "complete" or entry.get("stale"):
                return "unknown"
        def covered(slices_of: Callable[[str, set[str]], dict]) -> bool:
            marks: set[str] = set()
            for slice_kind, wanted in (("object", set(object_types)), (kind, set(names))):
                slices = slices_of(slice_kind, wanted)
                for name in wanted & slices.keys():
                    kept_marks, kept_handles = slices[name]
                    marks.update(kept_marks)
                    if slice_kind != "object" and (kept_handles is None or kept_handles):
                        return False
            return marks <= set(scope.marking_sets)

        # the facts of an earlier store state, while this state's are still being kept,
        # decide only the weaker claim (``_slices_or_stale``)
        stale = self._stale_reader()
        if stale is not None and not covered(stale):
            return "unknown"
        if not covered(self._slices_of):
            return "unknown"
        return "absent_in_source"

    @staticmethod
    def _used_sources(scope: _Scope, sources: Iterable[str | None]) -> set[str]:
        """The source families an answer is about: those it read, else the reader's."""
        return {s for s in sources if s} or set(scope.sources)

    def _meta(self, scope: _Scope, sources: Iterable[str | None], types: Iterable[str] = (),
              link_types: Iterable[str] = ()) -> tuple[dict, list[dict]]:
        """Meta and freshness gaps. Sources beyond what ``meta.freshness`` can list
        (the contract's 8) are stated with their total in a ``freshness_truncated``
        gap, never dropped silently. ``types`` and ``link_types``: what the answer's
        records are and the links it walked, so a source read only in part elsewhere
        says so (``OntologyTools._freshness_gaps``)."""
        store_meta = self.base._store_meta()
        used = self._used_sources(scope, sources)
        meta = self.base._meta(store_meta, scope.at, used)
        gaps = self.base._freshness_gaps(meta, store_meta, types, link_types)
        listed = len(meta["freshness"])
        if len(used) > listed:
            gaps.append(_gap("unknown", "freshness_truncated", "meta.freshness",
                             f"{len(used)} sources fed this answer; meta.freshness lists "
                             f"{listed}, so the capture state of the other "
                             f"{len(used) - listed} is not shown"))
        return meta, gaps

    def _listed_meta(self, scope: _Scope, sources: Iterable[str | None],
                     types: Iterable[str] = (), link_types: Iterable[str] = ()
                     ) -> tuple[dict, list[dict], dict[str, Any]]:
        """``_meta`` plus ``freshness_coverage``: how many sources fed the answer and
        whether ``meta.freshness`` lists them all, in the output itself (the gap list
        is capped and may not carry the ``freshness_truncated`` gap)."""
        used = self._used_sources(scope, sources)
        meta, gaps = self._meta(scope, used, types, link_types)
        listed = len(meta["freshness"])
        return meta, gaps, {"total": len(used), "listed": listed,
                            "truncated": len(used) > listed}

    def _displays(self, scope: _Scope, ids: Sequence[str]) -> dict[str, dict | None]:
        """Display envelopes from visible values of the schema's display properties,
        else the visible primary identifier's raw text."""
        if not ids:
            return {}
        display = self.schema.display() if self.schema else {}
        limit = self.limits["max_untrusted_text_chars"]
        params = scope.params(ids=json.dumps(sorted(set(ids))))
        # only the display properties of these objects' types are read (an order's every
        # value, each item-gated, was 16 s of a customer's 38-order margin on Postgres)
        shown = sorted({p for object_id in set(ids)
                        for p in display.get(object_id.split(":", 1)[0], ())})
        # With the call's gate known in Python each row is read once without the item
        # gate and gated here on its own handle, in the same order (``_hop_reach``).
        check = self._gate_checks.get(scope.gate)
        gate = None if check is not None else scope.gate
        allowed = (lambda row: True) if check is None else \
            (lambda row: _all_pass(check, [row["l1_handle"]]))
        by_object: dict[str, dict[str, sqlite3.Row]] = {}
        for row in self.store.conn.execute(
                "SELECT v.* FROM object_values v WHERE v.object_id IN "
                f"(SELECT value FROM json_each(:ids)) AND v.value IS NOT NULL AND "
                "v.property IN (SELECT value FROM json_each(:shown)) AND "
                f"{_visible_value('v', gate)} ORDER BY v.object_id, v.property, "
                "v.authority_rank IS NULL, v.authority_rank, v.l1_handle, v.field_path",
                dict(params, shown=json.dumps(shown))) if shown else ():
            if allowed(row):
                by_object.setdefault(row["object_id"], {}).setdefault(row["property"], row)
        idents: dict[str, sqlite3.Row] = {}
        gated = "" if gate is None else f"AND {_item_gate_sql(gate, 'i.l1_handle')} "
        for row in self.store.conn.execute(
                "SELECT i.* FROM identifiers i WHERE i.object_id IN "
                f"(SELECT value FROM json_each(:ids)) AND i.role = 'primary' AND {_live('i')} "
                f"AND i.markings IN (SELECT value FROM json_each(:marks)) "
                f"{gated}ORDER BY i.object_id, i.identifier_kind, "
                "i.l1_handle, i.field_path", params):
            if allowed(row):
                idents.setdefault(row["object_id"], row)
        out: dict[str, dict | None] = {}
        for object_id in ids:
            values = by_object.get(object_id, {})
            row = next((values[p] for p in display.get(object_id.split(":", 1)[0], ())
                        if p in values), None)
            if row is not None:
                out[object_id] = _envelope(row["value"], row["l1_handle"], row["field_path"],
                                           limit)
            elif object_id in idents:
                ident = idents[object_id]
                out[object_id] = _envelope(ident["raw"], ident["l1_handle"],
                                           ident["field_path"], limit)
            else:
                out[object_id] = None
        return out

    def _object_refs(self, scope: _Scope, ids: Sequence[str]) -> list[dict[str, Any]]:
        visible = self._visible_ids(scope, ids)
        versions = {k: v for k, v in self._versions_at(scope, ids).items() if k in visible}
        displays = self._displays(scope, ids)
        content = content_keys(self.store.conn, scope, [oid for oid in ids if oid in versions],
                               self._gate_checks.get(scope.gate))
        return [{"object_id": oid, "object_type": oid.split(":", 1)[0],
                 "display": displays.get(oid), "lineage": versions[oid]["lineage"],
                 **({"content": content[oid]} if oid in content else {})}
                for oid in ids if oid in versions]

    # ------------------------------------------------------------------ plx.around

    def _validate_path(self, root_types: set[str], path: Sequence[Mapping[str, str]]
                       ) -> list[tuple[str, str, str, str]]:
        """(link_type, direction, source type, target type) per hop, or a refusal."""
        if self.schema is None:
            raise ToolError("schema_unavailable", "the compiled ontology schema is not loaded, "
                            "so declared link types cannot be checked",
                            "install the schema loader (lane L4) and domain files")
        hops = []
        current: set[str] | None = root_types
        for index, step in enumerate(path):
            if "link" in step:
                link_type, direction = self._navigate(current, step["link"], index)
            else:
                link_type, direction = step["link_type"], step["direction"]
            link = self.schema.link_types.get(link_type)
            if link is None:
                raise ToolError("undeclared_link", f"{link_type} is not a declared "
                                "link type", _walkable_hint(self.schema, current,
                                                            str(link_type)))
            forward = direction == "forward"
            source, target = (link["from"], link["to"]) if forward else (link["to"], link["from"])
            if current is not None and source not in current:
                raise ToolError("path_type_mismatch",
                                f"hop {index + 1} ({link_type} {direction}) "
                                f"starts at {source}, but the previous step yields "
                                f"{', '.join(sorted(current)) or 'nothing'}",
                                "use the link's other direction or another link type")
            hops.append((link_type, direction, source, target))
            current = {target}
        return hops

    def _navigate(self, current: set[str] | None, name: str, index: int) -> tuple[str, str]:
        """The one (link type, direction) navigation name ``name`` walks from the types
        ``current`` holds (None: an empty start set, any type), or a refusal: no such
        name there, or several links it could mean (never one picked by guess)."""
        types = current if current is not None else {
            link[end] for link in self.schema.link_types.values() for end in ("from", "to")}
        found = sorted({hop for type_id in types
                        for hop in navigation_hops(self.schema, type_id, name)})
        where = ", ".join(sorted(types)) if current is not None else "any type"
        if not found:
            raise ToolError("undeclared_link", f"hop {index + 1}: no link is named {name} on "
                            f"{where or 'nothing'}", _walkable_hint(self.schema, current, name))
        if len(found) > 1:
            raise ToolError("ambiguous_link",
                            f"hop {index + 1}: {name} on {where} names "
                            + ", ".join(f"{lt} {d}" for lt, d in found),
                            "give the hop's link_type and direction")
        return found[0]

    def _owner_open(self) -> bool:
        """Whether this call's reader is the owner-open reader (``ReadPolicy.unrestricted``:
        the owner's full-read grant over every source and marking, usable now). Their item
        gate holds back only what the people exclusion names (or what cannot be resolved),
        so whether it hid anything is decided on what a hop reached (``_owner_hidden``),
        never on a whole message type's handles, which no call can check."""
        return getattr(self.policy, "unrestricted", False) is True

    def _owner_hidden(self, scope: _Scope, link_type: str, direction: str,
                      frontier: Sequence[str], seen: int) -> bool:
        """For the owner-open reader: whether the item gate held back a link or an object
        of this hop (the people exclusion, or an item that cannot be resolved): the same
        reach read with every item open (``OPEN_GATE``) is larger than the ``seen`` rows.
        A reach past ``HOP_SCAN_CAP`` with items open counts as held back (fail closed).
        Says only that something was held back, never what or how much."""
        try:
            return len(self._hop_edges(scope, link_type, direction, frontier,
                                       gate=OPEN_GATE)) != seen
        except ToolError:
            return True

    def _hop_reach(self, scope: _Scope, link_type: str, direction: str,
                   frontier: Sequence[str]) -> tuple[list[sqlite3.Row], bool | None]:
        """A hop's rows as ``_hop_edges`` reads them for this reader, and whether the
        item gate held back any row (None: not known, ask ``_owner_hidden``). With the
        call's gate known in Python the reach is read once without the item gate and the
        gate applied here to each row's evidence handles and to the handles of the
        reached object's versions from T on: the rows the SQL gate keeps, in the same
        order, in one statement (on Postgres a gated statement runs again for the
        handles it has not decided, and the reach with every item open was a third).
        A reach past ``HOP_SCAN_CAP`` before the gate is read gated as before and counts
        as held back (``_owner_hidden``'s rule); an unreadable handle list fails closed."""
        check = self._gate_checks.get(scope.gate)
        if check is None:
            return self._hop_edges(scope, link_type, direction, frontier), None
        reach = self._hop_edges(scope, link_type, direction, frontier, gate=None,
                                _open=True)
        if reach is None:   # past the cap before the gate
            return self._hop_edges(scope, link_type, direction, frontier), True
        kept = [row for row in reach
                if _all_pass(check, row["evidence_handles"])
                and _all_pass(check, row["x_handles"])]
        return kept, len(kept) != len(reach)

    def _hop_edges(self, scope: _Scope, link_type: str, direction: str,
                   frontier: Sequence[str], *, gate: str | None = None,
                   _open: bool = False) -> list[sqlite3.Row] | None:
        """The links of one hop from ``frontier`` this reader may read at T, with the
        reached object readable (``gate``: the item gate's SQL function, the scope's by
        default). ``_open``: no item gate at all, each row with ``x_handles`` (the
        reached object's version handles from T on), None past the cap."""
        anchor, other = (("from_object", "to_object") if direction == "forward"
                         else ("to_object", "from_object"))
        if not _open:
            gate = scope.gate if gate is None else gate
        evidence = ("" if _open else f"""AND NOT EXISTS (SELECT 1 FROM json_each(l.evidence_handles) h
                                WHERE NOT {_item_gate_sql(gate, 'h.value')})""")
        handles = (f""", (SELECT json_group_array(v3.l1_handle) FROM object_versions v3
                     WHERE v3.object_id = x.object_id AND {_from_t('v3')}) AS x_handles"""
                   if _open else "")
        # inside ``call_limits.facts_cut`` (a briefing's involvement checks, 4 s) the hop
        # ends at the SQL deadline like a fact read: one cold walk of a root set held a
        # suggestions read 33-38 s with nothing checked
        # the reached ends bound on the link row (``l.<end>``), never on ``objects``: a long
        # list on the link's end is bound as an array (``sqlite_compat._bound_lists``), the
        # same list on ``x.object_id`` became a temporary key set the planner hash-joined
        # with a sequential scan of every object (12-17 live: PETRA-1's 2,984
        # RelSageArPjd.customer links, 22M objects read, 956k blocks, 40 s; as an array
        # the same rows are read by index in under a second). The same rows: ``x`` is
        # joined on that end. The link types read (``:link_types``: this hop's one) let the
        # planner read only their partition of the links, not probe every partition for
        # each link id (13 partitions, 3-6 s of cold index reads for 2,984 ids).
        rows = self._cut_read(lambda: self._link_pages(
            scope,
            f"""l.link_type = :lt AND l.{anchor} IN (SELECT value FROM json_each(:frontier))
                AND {_live('l')} AND l.markings IN (SELECT value FROM json_each(:marks))""",
            f"""SELECT l.*{handles},
                  (SELECT v.lineage FROM object_versions v WHERE v.object_id = l.from_object
                     AND {_live('v')}) AS from_lineage,
                  (SELECT v.lineage FROM object_versions v WHERE v.object_id = l.to_object
                     AND {_live('v')}) AS to_lineage
                FROM links l JOIN objects x ON x.object_id = l.{other}
                WHERE l.link_id IN (SELECT value FROM json_each(:link_ids))
                AND l.link_type IN (SELECT value FROM json_each(:link_types))
                AND l.{other} IN (SELECT value FROM json_each(:{other.split('_')[0]}_ids))
                AND {_live('l')} AND l.markings IN (SELECT value FROM json_each(:marks))
                {evidence}
                AND {_visible_object('x', None if _open else gate)}
                ORDER BY l.link_id""",
            {"lt": link_type, "frontier": json.dumps(list(frontier))}, HOP_SCAN_CAP,
            HOP_RAW_PAGES))
        if rows is None or len(rows) > HOP_SCAN_CAP:
            if _open:
                return None
            raise ToolError("fan_out_refused",
                            f"{link_type} {direction} reaches more than {HOP_SCAN_CAP} links "
                            "from this root" + ("" if rows is not None else
                                                " (read up to "
                                                f"{HOP_RAW_PAGES * (HOP_SCAN_CAP + 1)} "
                                                "links before this reader's checks)"),
                            "narrow the root set, add filters or raise tier_floor")
        return rows

    def _link_pages(self, scope: _Scope, reach: str, keep: str, params: Mapping[str, Any],
                    cap: int, pages: int | None) -> list[sqlite3.Row] | None:
        """The rows of ``keep`` (one statement over the link ids ``:link_ids`` and their
        ends ``:from_ids`` and ``:to_ids``, ``ORDER BY l.link_id``) for the links ``reach``
        names (terms on the link row ``l`` alone): every one when at most ``cap`` are kept,
        in ``keep``'s order, else ``cap + 1`` of them (the caller's "past the cap"). The
        same answer as one statement joining ``reach`` to ``keep``'s objects and gates under
        ``ORDER BY link_id LIMIT cap + 1`` whenever at most ``cap`` are kept; past the cap
        which ``cap + 1`` rows is not the lowest ids.

        The reach is read first, link ids and ends only, never joined to the objects:
        ``cap + 1`` of them (a reach that size or smaller is whole), and only when those
        keep at most ``cap`` rows, up to ``pages`` times ``cap + 1`` (None: all of it);
        ``keep`` reads them ``cap + 1`` links a statement and stops once past the cap.
        Joined in one statement, a reach the planner thought large (182,671 loose name
        mentions of the customers under ``Email.mentions_customer``) was hash-joined to
        every readable object (8 M) and sorted: 2-4 GB of temp files a call, 221 GB in one
        evening live. None: the reach holds more than ``pages`` times ``cap + 1`` links and
        those read keep at most ``cap`` (not read further: the caller refuses the hop,
        never answers in part)."""
        conn = self.store.conn

        def reached(limit: int | None) -> list[tuple[str, str, str, str]]:
            return [(r[0], r[1], r[2], r[3]) for r in conn.execute(
                f"SELECT l.link_id, l.from_object, l.to_object, l.link_type FROM links l WHERE {reach}"
                + ("" if limit is None else " LIMIT :reach_cap"),
                scope.params(**params, **({} if limit is None else {"reach_cap": limit})))]

        wants_types = ":link_types" in keep

        def read(links: Sequence[tuple[str, str, str, str]]) -> list[sqlite3.Row]:
            # the ends bound too: with the link ids alone the planner, guessing a few
            # thousand links per partition, merge-joined them to every object (10 s live)
            extra_p: dict[str, Any] = {
                "link_ids": json.dumps([x[0] for x in links]),
                "from_ids": json.dumps(sorted({x[1] for x in links})),
                "to_ids": json.dumps(sorted({x[2] for x in links})),
            }
            if wants_types:
                extra_p["link_types"] = json.dumps(sorted({x[3] for x in links}))
            return conn.execute(keep, scope.params(**params, **extra_p)).fetchall()

        def kept(links: Sequence[tuple[str, str, str, str]], rows: list[sqlite3.Row]) -> int:
            reads = 0
            for at in range(0, len(links), cap + 1):
                if len(rows) > cap:
                    break
                rows += read(links[at:at + cap + 1])
                reads += 1
            return reads

        first = reached(cap + 1)
        rows: list[sqlite3.Row] = []
        reads = kept(first, rows)
        if len(first) > cap and len(rows) <= cap:
            bound = None if pages is None else pages * (cap + 1)
            more = reached(None if bound is None else bound + 1)
            seen = {x[0] for x in first}
            reads += kept([x for x in more if x[0] not in seen], rows)
            if bound is not None and len(more) > bound and len(rows) <= cap:
                return None
        if len(rows) > cap:
            return sorted(rows, key=lambda r: r["link_id"])[:cap + 1]
        if reads > 1 and rows:
            # already read in pages with identical visibility gates: sort in memory instead
            # of paying a redundant full re-read of every link and its end visibility checks
            rows.sort(key=lambda r: r["link_id"])
        return rows

    def _twin_route(self, hops: Sequence[tuple], empty_at: int | None, filtered: bool
                    ) -> dict | None:
        """The next route of a walk that reached nothing (``twin_route`` gap, read from the
        schema only, nothing about any record): the identity link of the type whose records
        the filters emptied (their copies in another system may hold the value asked
        about), else of the type the empty hop started from (its copies may carry the
        link); None when that type declares none."""
        if self.schema is None:
            return None
        kind = hops[-1][3] if filtered and empty_at is None else \
            hops[empty_at if empty_at is not None else -1][2]
        links = getattr(self.schema, "link_types", None) or {}
        found = sorted(link_id for link_id, spec in links.items()
                       if spec.get("from") == kind and identity_link_type(spec))
        if not found:
            return None
        return _gap("unknown", "twin_route", found[0],
                    f"nothing was reached; the {kind} records' copies in other systems "
                    f"({found[0]}, walked both directions with tier_floor lead) may hold "
                    "what this hop asked for: plx.query walks through them when a hop "
                    "reaches nothing; what a lead twin reaches is a likely match, said as "
                    "a lead")

    def _around(self, arguments: Mapping[str, Any], actor: Actor, gate: str) -> dict[str, Any]:
        lap = self._laps("around")
        fingerprint = _fingerprint(arguments, actor)
        offset, pinned, cursor_set = 0, None, None
        if arguments.get("cursor") is not None:
            offset, pinned, cursor_set = _read_cursor(arguments["cursor"], fingerprint)
        scope = self._scope(actor, arguments, gate, pinned)
        root = arguments["from"]
        roots, root_gaps = self._root(scope, root)
        root_types = {oid.split(":", 1)[0] for oid in roots}
        hops = self._validate_path(root_types if not root.startswith("set:") or roots
                                   else None, arguments["path"])
        floor = arguments.get("tier_floor", DEFAULT_TIER_FLOOR)
        floor_rank = _TIER_RANK[floor]
        filters = list(arguments.get("filters", ()))
        if filters and self.schema is not None:
            target = hops[-1][3]
            declared = {p["name"] for p in self.schema.object_types.get(target, {})
                        .get("properties", ())}
            unknown = sorted({f["property"] for f in filters} - declared)
            if unknown:
                from operating.ontology_tools import property_hint
                raise ToolError("unknown_property", f"{target} declares no property "
                                f"{', '.join(unknown)}",
                                property_hint(self.schema, target, unknown))
        frontier = sorted({oid for oid in roots if oid.split(":", 1)[0] == hops[0][2]})
        # The records reached along solid links only (every hop at or above
        # ``DEFAULT_TIER_FLOOR`` from a record reached the same way): what a lowered
        # ``tier_floor`` adds beyond them is possibly related, never in the answer's set.
        solid: set[str] = set(frontier)
        lap("root")
        gaps: list[dict] = list(root_gaps)
        hop_out: list[dict] = []
        # Per hop: reached object -> [(effective tier, edge row)] at or above the floor.
        parents: list[dict[str, list[tuple[str, sqlite3.Row]]]] = []
        best: dict[str, str] = {}
        empty_at: int | None = None
        frontiers: list[list[str]] = []
        owner_open = self._owner_open()
        owner_hidden = False
        specific: dict[str, tuple[int, int, int]] = {}   # the last hop's (_specificity)
        for index, (link_type, direction, _source, target) in enumerate(hops):
            frontiers.append(list(frontier))
            rows, held_back = (self._hop_reach(scope, link_type, direction, frontier)
                               if frontier else ([], False))
            if owner_open and frontier and not owner_hidden:
                owner_hidden = (held_back if held_back is not None else
                                self._owner_hidden(scope, link_type, direction, frontier,
                                                   len(rows)))
            self._read_corroboration(scope, rows)
            reached: dict[str, list[tuple[str, sqlite3.Row]]] = {}
            best_any: dict[str, str] = {}
            solid_next: set[str] = set()
            last = index == len(hops) - 1
            for row in rows:
                tier = self._reader_tier(scope, row)
                forward = direction == "forward"
                other = row["to_object"] if forward else row["from_object"]
                if other not in best_any or _TIER_RANK[tier] < _TIER_RANK[best_any[other]]:
                    best_any[other] = tier
                if _TIER_RANK[tier] <= floor_rank:
                    reached.setdefault(other, []).append((tier, row))
                    if last:
                        key = _specificity(row)
                        if other not in specific or key < specific[other]:
                            specific[other] = key
                    if _TIER_RANK[tier] <= SOLID_RANK and (
                            row["from_object"] if forward else row["to_object"]) in solid:
                        solid_next.add(other)
            solid = solid_next
            # A document's repeated mentions of one record are one edge, at the best
            # occurrence's tier (``mention_pair_key``): never the same citation listed
            # once per occurrence, crowding other records' edges out of the page.
            reached = {oid: collapse_mention_rows(items) for oid, items in reached.items()}
            tiers: dict[str, int] = {}
            for tier in best_any.values():
                tiers[tier] = tiers.get(tier, 0) + 1
            hop_out.append({"link_type": link_type, "direction": direction,
                            "count": len(solid),
                            "tiers": dict(sorted(tiers.items(), key=lambda kv: _TIER_RANK[kv[0]]))})
            parents.append(reached)
            if not reached and empty_at is None and frontier:
                empty_at = index
                below = len(best_any)
                if below:
                    gaps.append(_gap("unknown", "below_tier_floor", f"{link_type} {direction}",
                                     f"{below} object(s) are linked only below tier {floor}; "
                                     "ask again with a lower tier_floor to see them"))
            best = {oid: min((t for t, _ in items), key=_TIER_RANK.__getitem__)
                    for oid, items in reached.items()}
            frontier = sorted(reached)
        final = frontier
        lap("hops")
        undecided: set[str] = set()
        if filters and final:
            unfiltered = list(final)
            passing, undecided = self._filter_objects(scope, final, filters)
            final = sorted(passing)
            if undecided:
                gaps.extend(_filter_gaps(hops[-1][3], undecided))
            # A property only some sources record leaves the other sources' records
            # out of the match: the listing is then not every member, never an exact count
            # (asked of the sources the walked records come from).
            gaps.extend(self.base.unsourced_filter_gaps(hops[-1][3], filters,
                                                        members=unfiltered))
        # Some of what this path reaches may be hidden from this reader (a marking it
        # lacks, an audience it may not read, an item it may not open): what it sees is
        # then not the whole answer. Decided on the reader's grants over the path's link
        # and object types, never on which objects are hidden or how many.
        # A filter undecided on a withheld value trims the answer the same way.
        # The owner-open reader's items are decided on what each hop reached
        # (``_owner_hidden``); audiences and markings still per type.
        trimmed = bool(undecided) or owner_hidden or (
            bool(frontiers and frontiers[0])
            and self._path_trimmed(scope, hops, reach_checked=owner_open))
        lap("trimmed")
        # Only what solid links reach is the answer (its set, count and listing); what a
        # lowered floor reaches beyond it is a separate lead set, said as possibly related.
        leads = [oid for oid in final if oid not in solid]
        final = [oid for oid in final if oid in solid]
        # Same tier: the most specific link first (the number in the document's own
        # name, then a document naming fewer records, then named earlier in it), so a
        # record's own PDF comes before a tracker listing 300 records within the limit
        # and the plan's max_each (11-14 audit CC-NY-3); read off the hop's own rows.
        def rank(oid: str) -> tuple:
            return (_TIER_RANK[best[oid]], specific.get(oid, _MOST_SPECIFIC), oid)
        ranked = sorted(final, key=rank)
        leads.sort(key=rank)
        total = len(ranked)
        if total and offset >= total:
            raise ToolError("invalid_cursor", "the cursor is past the end of this result",
                            "repeat the call without cursor")
        # A set made from a trimmed answer stays marked, so whatever reads it next
        # (a further hop, plx.timeline, plx.aggregate) never takes it as whole.
        lost = trimmed or any(g["reason"] in PERMISSION_LOSSES for g in gaps)
        # A set walked from a lead set is a lead set too: its records' connection to the
        # start rests on a lead link however firm the later hops are.
        root_lead = root.startswith("set:") and bool(
            getattr(self.sets, "is_lead", None) and self.sets.is_lead(root, actor))
        # The links walked to these records: the root set's own (unknown: None, so no
        # partly read source is ever taken as read in full for them) and this path's.
        walked = self.set_links(root, actor)
        if walked is not None:
            walked = walked | {hop[0] for hop in hops}
        handle = None
        if cursor_set is not None and self.sets.resolve(cursor_set, actor) == tuple(ranked):
            handle = cursor_set
        # Every match is in the set unless the root lost some (an incomplete root set,
        # members not in the projection): then what it reaches is a lower bound too.
        whole = not any(g["reason"] in (SET_INCOMPLETE, "not_in_projection")
                        for g in root_gaps)
        if handle is None:
            handle = self.sets.new(actor, ranked, withheld=lost, lead=root_lead,
                                   links=walked, complete=whole,
                                   total=len(ranked) if whole else None)
        related: dict[str, Any] | None = None
        if leads:
            lead_handle = self.sets.new(actor, leads, withheld=lost, lead=True,
                                        links=walked, complete=whole,
                                        total=len(leads) if whole else None)
            related = {"set": lead_handle, "count": len(leads)}
            gaps.append(_gap("unknown", POSSIBLY_RELATED, lead_handle,
                             f"{len(leads)} more record(s) are reached only through "
                             "lead-tier links: possibly related, not confirmed, and not in "
                             "this answer's set, count or listing; say them apart as "
                             "possibly related (likely matches), never added to a count or "
                             "total (this set handle lists them)"))
        detailed = arguments.get("response_format") == "detailed"
        limit = arguments.get("limit", DEFAULT_LIMIT)
        page = ranked[offset:offset + limit]
        refs = {ref["object_id"]: ref for ref in self._object_refs(scope, page)}
        edges, edge_gaps, edge_sources = self._page_edges(scope, page, parents, detailed)
        # Unknown kinds concern the whole answer, not one edge: the gap heads the list
        # with the root's, so no cap (MAX_GAPS, edge_cap) cuts it.
        unkinded = [g for g in edge_gaps if g["reason"] == "process_graphs_unavailable"]
        gaps[len(root_gaps):len(root_gaps)] = unkinded
        gaps.extend(g for g in edge_gaps if g["reason"] != "process_graphs_unavailable")
        sources = {_source_of(row["l1_handle"], row["lineage"])
                   for row in self._versions_at(scope, page + list(roots[:1])).values()}  # guard-ok: the traversal origin is one root by design, not a cap
        if related is not None:
            # the first few lead records, with the links' reasons, shown apart
            shown = min(arguments.get("limit", DEFAULT_LIMIT), RELATED_OBJECTS)
            lead_page = leads[:shown]
            lead_edges, _, _ = self._page_edges(scope, lead_page, parents, detailed)
            lead_refs = {ref["object_id"]: ref for ref in self._object_refs(scope, lead_page)}
            while True:
                related.update(objects=[lead_refs[o] for o in lead_page if o in lead_refs],
                               edges=_edges_for(lead_edges, set(lead_page), parents,
                                                detailed)[:2 * len(lead_page)])  # guard-ok: the byte-fitting loop shrinks edges to the envelope; reasons drop only when the page cannot fit them
                if _envelope_bytes(related) <= self.limits["max_result_bytes"] // 2:
                    break
                if related["edges"]:
                    related["edges"] = []   # the records first, their reasons if room
                    if _envelope_bytes(related) <= self.limits["max_result_bytes"] // 2 \
                            or len(lead_page) <= 1:
                        break
                if len(lead_page) <= 1:
                    break
                lead_page = lead_page[:len(lead_page) // 2]
        # the records walked: the roots' and each hop's type, over the hops' links
        meta, fresh_gaps, coverage = self._listed_meta(
            scope, sources | edge_sources,
            {oid.split(":", 1)[0] for oid in roots} | {hop[3] for hop in hops}
            if walked is not None else (), walked or ())
        lap("page")
        if empty_at is not None and not any(g["reason"] == "below_tier_floor" for g in gaps):
            link_type, direction, _, target = hops[empty_at]
            gaps.append(self._no_link_gap(scope, link_type, direction, target, floor,
                                          frontiers[empty_at],
                                          [(h[0], h[3]) for h in hops[:empty_at]]))
        elif filters and frontier and not ranked and not leads:
            gaps.append(_gap("unknown", "no_match", f"{hops[-1][3]} where "
                             + ", ".join(f"{f['property']} {f['op']}" for f in filters),
                             "no reached object passes the filters this reader can evaluate"))
        if not ranked and frontiers and frontiers[0] \
                and not any(g["state"] == "absent_in_source" for g in gaps):
            twin = self._twin_route(hops, empty_at, bool(filters and frontier))
            if twin is not None:
                gaps.append(twin)
        # Nothing readable was reached, but some of the path may be hidden from this
        # reader: the answer is no count of zero. Something readable was reached: it is
        # what this reader may see, never the whole (or exact) total.
        path_subject = " / ".join(f"{h[0]} {h[1]}" for h in hops)
        if trimmed and not ranked:
            gaps.append(_gap("unknown", "marking_withheld", path_subject,
                             "this path carries what this reader may not read (a marking, "
                             "an audience or an item it lacks): it is not counted, so this "
                             "is not absence from the source"))
        elif trimmed:
            gaps.append(_gap("inaccessible", WITHHELD, path_subject,
                             "this path carries what this reader may not read (a marking, "
                             "an audience or an item it lacks): the objects shown are those "
                             "it may read, not necessarily all there are"))
        gaps.extend(self.base._dropped_version_gaps(list(roots) + list(page)))
        gaps.extend(fresh_gaps)
        # a reached record its source no longer holds at T is labelled, as plx.object
        # labels it (a soft-deleted card, a record missing from its source): reached
        # through a link still live, it is not a live record
        from operating.ontology_tools_identity import removal_gap
        listed = [o for o in page if o in refs] + (
            [o for o in lead_page if o in lead_refs] if related is not None else [])
        removed = self.store.removals(sorted(set(listed)), scope.t)
        gaps.extend(removal_gap(basis, since, oid) for oid, (basis, since)
                    in sorted(removed.items())[:REMOVED_GAPS])  # guard-ok: the overflow is stated in the follow-on gap with its count
        if len(removed) > REMOVED_GAPS:
            gaps.append(_gap("absent_in_source", "missing_from_source",
                             f"{len(removed)} of the {len(set(listed))} objects listed",
                             f"{len(removed) - REMOVED_GAPS} more objects listed are "
                             "no longer held by their sources at T (deleted or missing); "
                             "plx.object on one says which"))
        lap("gaps")
        result: dict[str, Any] = {
            "set": handle, "hops": hop_out, "edges": [], "objects": [],
            "gaps": gaps if len(gaps) <= MAX_GAPS else gaps[:MAX_GAPS - 1] + [
                _gap("unknown", "further_gaps_not_listed", path_subject,
                     f"{len(gaps) - MAX_GAPS + 1} further gap(s) arose on this page; "
                     f"the first {MAX_GAPS - 1} are listed")],
            # Constant by design: plx.around never reveals what the reader's grants removed.
            "withheld": {"properties": None, "objects": None, "reason": "marking_and_audience"},
            "freshness_coverage": coverage, "meta": meta}
        if related is not None:
            result["possibly_related"] = related

        max_bytes = self.limits["max_result_bytes"]

        def finish(count: int, edge_limit: int = MAX_EDGES) -> dict[str, Any]:
            shown = page[:count]
            reaching = _edges_for(edges, set(shown), parents, detailed)
            out = dict(result, objects=[refs[o] for o in shown if o in refs],
                       edges=reaching[:edge_limit])
            if len(reaching) > edge_limit:
                # Honest cap: which object, how many shown of how many (best first).
                out["gaps"] = result["gaps"][:MAX_GAPS - 1] + [_gap(
                    "unknown", "edge_cap", (shown[0] if count == 1 else
                                            f"{len(shown)} objects of this page"),
                    f"{edge_limit} of {len(reaching)} reaching edges are shown (by hop, "
                    "tier, link id); traverse from a smaller root set to see the rest")]
            more = offset + count < total
            nxt = _write_cursor(offset + count, scope.at, fingerprint, handle,
                                scope.explicit_at) if more else None
            out["completeness"] = _incomplete_if(root_gaps, _completeness(
                count, total, more, "paged" if count == len(page) else "result_size", nxt))
            if trimmed:
                out["completeness"].update(complete=False, total=None,
                                           reason=out["completeness"].get("reason")
                                           or ("marking_withheld" if not ranked
                                               else WITHHELD))
            return out

        def too_big(out: Mapping[str, Any]) -> bool:
            return _envelope_bytes(out) > max_bytes

        count = len(page)
        out = finish(count)
        while count > 1 and (too_big(out) or len(
                _edges_for(edges, set(page[:count]), parents, detailed)) > MAX_EDGES):
            count -= 1
            out = finish(count)
        if too_big(out):
            # One object whose reaching edges alone overflow a response: keep the
            # most edges that fit (binary search) and say how many were left out.
            low, high = 0, min(MAX_EDGES, len(out["edges"]))
            best = finish(count, 0)
            while low <= high:
                mid = (low + high) // 2
                trial = finish(count, mid)
                if too_big(trial):
                    high = mid - 1
                else:
                    best, low = trial, mid + 1
            out = best
        lap("fit")
        # A listing of every member, as known now, is itself the members' exact count
        # (the answer gate binds a count claim citing them to it: claim_checks).
        from operating.claim_checks_counts import listing_count
        listed = listing_count(arguments, out)
        if listed is not None:
            out["exact_count"] = len(listed)
        return out

    def _path_trimmed(self, scope: _Scope, hops: Sequence[tuple[str, str, str, str]], *,
                      reach_checked: bool = False) -> bool:
        """Whether this reader's grants may hide a link of a hop's link type or an
        object of a hop's target type (``_slice_trimmed``). ``reach_checked``: the
        caller decided the item gate on what each hop reached (the owner-open reader,
        ``_owner_hidden``), so the types' item handles are not checked again here."""
        return self._slice_trimmed(scope, [h[3] for h in hops], links=[h[0] for h in hops],
                                   items=not reach_checked)

    def _slice_trimmed(self, scope: _Scope, object_types: Iterable[str], *,
                       links: Iterable[str] = (), events: Iterable[str] = (),
                       items: bool = True) -> bool:
        """Whether this reader's grants may hide part of a slice: objects of
        ``object_types`` with a version live at T or later, and the links of the link
        types ``links`` and the events of the event types ``events`` live at T or
        later. True when an audience unit of those objects is not readable, a marking on
        them or the rows is not held, or an item-gated handle among them fails (or, past
        ``HOP_SCAN_CAP`` of them, cannot be checked by) the item gate. The answer depends
        only on the reader's grants and the slice's types, never on which objects are
        hidden or how many, so the reader learns no more than ``_absence_state`` already
        says. The per-type facts are read once per store state (``_slices``).
        ``items`` False: the item gate is not decided here (its caller decided it on the
        rows it reached); audiences and markings still are."""
        object_types = set(object_types)
        reads_all = self._reads_every_unit(scope)
        if not items and reads_all:
            # Nothing a type's audiences or markings say can hide a row from a reader who
            # reads every audience key the store holds and every marking set a row can
            # carry (``store_ddl.MARKING_SETS``: the column's CHECK, the delta layers'
            # DDL, and ``markings_text`` in Postgres's in-place migrations), and its
            # caller decided the item gate: the per-type facts are never read (after a
            # delta layer, a minute and more a big link type, 112 s of one customer
            # margin's identity check on 2026-11-13).
            return False
        audiences = self._audiences()
        if not reads_all and not all(self.policy.may_read(scope.actor, key)
                                     for name in object_types
                                     for key in audiences.get(name, ())):
            return True
        if reads_all:
            # Reader already holds every audience and every marking set: only object types
            # (and event types) whose audiences or bindings include an item-gated scheme
            # can carry item-gated handles. Skipping pure ERP object & event types avoids
            # multi-second cold object_versions / events heap scans on Postgres.
            def _type_gated(name: str) -> bool:
                return any(k.split(":", 1)[0] in _GATED_AUDIENCES
                           for k in audiences.get(name, ()))

            object_types = {name for name in object_types if _type_gated(name)}
            if events and self.schema is not None and getattr(self.store.conn, "postgres", False):
                _, by_event = self._event_type_maps()
                gated_bindings = ("graph_mail.", "sharepoint.", "teams.", "meetings.",
                                  "planner.", "original.")
                kept_events: list[str] = []
                for ev in events:
                    spec = self.schema.event_types.get(ev)
                    if spec is None:
                        kept_events.append(ev)
                        continue
                    rel_types = set(by_event.get(ev, ()))
                    if spec.get("object_type"):
                        rel_types.add(spec["object_type"])
                    t_spec = spec.get("time")
                    binding = t_spec.get("binding") if isinstance(t_spec, Mapping) else None
                    if (any(_type_gated(ot) for ot in rel_types)
                            or (isinstance(binding, str) and binding.startswith(gated_bindings))):
                        kept_events.append(ev)
                events = kept_events
            if not object_types and not links and not events:
                return False
        links, events = list(links), list(events)
        stale = self._stale_reader()
        if stale is not None and self._slice_marks_trimmed(scope, object_types, links,
                                                           events, items, stale):
            # the facts of an earlier store state, while this state's are still being
            # kept, decide only "may hide" (``_slices_or_stale``)
            return True
        return self._slice_marks_trimmed(scope, object_types, links, events, items,
                                         self._slices_of, exact=True)

    def _slice_marks_trimmed(self, scope: _Scope, object_types: set[str],
                             links: Iterable[str], events: Iterable[str], items: bool,
                             slices_of: Callable[[str, set[str]], dict], *,
                             exact: bool = False) -> bool:
        """``_slice_trimmed`` on the slice facts ``slices_of`` gives. Not ``exact`` (an
        earlier store state's facts): True only from the facts themselves, never from the
        item gate of their handles (False: not decided)."""
        marks: set[str] = set()
        handles: set[str] = set()
        for kind, names in (("object", object_types), ("link", set(links)),
                            ("event", set(events))):
            slices = slices_of(kind, names)
            for name in names & slices.keys():
                kept_marks, kept_handles = slices[name]
                if kept_handles is None and items:
                    return True
                # Live at T or later: never superseded, unreadable end, or ended after T.
                marks.update(m for m, until in kept_marks.items() if until > scope.t)
                if items:
                    handles.update(h for h, until in kept_handles.items() if until > scope.t)
        if len(handles) > HOP_SCAN_CAP:
            return True
        if not marks <= set(scope.marking_sets):
            return True
        if not handles or not exact:
            return False
        listed = json.dumps(sorted(handles))
        conn = self.store.conn
        digest = hashlib.sha256(listed.encode()).hexdigest()
        # the handles themselves are the slice's state (a new capture is a new handle).
        # Tools whose host declares what decides its gate (``item_gate_scope``) share the
        # result in this process over the same store file (every reader's runtime of one
        # server); any other keeps its own, on this connection's state.
        shared = getattr(self.base, "item_gate_scope", None)
        kept = _store_identity(conn) if shared is not None else None
        if kept is not None:
            cache, lock = _SHARED_SLICE_GATE, _SHARED_SLICE_GATE_LOCK
            # the people exclusion now (``item_gate_stamp``): a person excluded since is a
            # new key, never a slice the old list let through
            stamp = getattr(self.base, "item_gate_stamp", None)
            key: tuple = (shared, stamp() if callable(stamp) else None, scope.actor,
                          json.dumps(kept[1], sort_keys=True), digest)
        else:
            cache, lock = self._slice_gate, _SHARED_SLICE_GATE_LOCK
            key = (scope.actor, _data_version(self.store, conn), digest)
        now = time.monotonic()
        with lock:
            held = cache.get(key)
        if held is not None and held[0] > now:
            return held[1]
        # what the gate reads of each handle read ahead in batches (decides nothing: every
        # handle is still gated one by one below), instead of one read per handle
        self.base.prefetch_items(scope.actor, sorted(handles))
        failed = conn.execute(f"SELECT 1 FROM json_each(?) WHERE NOT {_item_gate_sql(scope.gate, 'value')} "
                              "LIMIT 1", (listed,)).fetchone() is not None
        with lock:
            if len(cache) >= SLICE_GATE_KEPT:
                for stale in [k for k, v in cache.items() if v[0] <= now]:
                    del cache[stale]
            if len(cache) < SLICE_GATE_KEPT:
                cache[key] = (now + SLICE_GATE_SECONDS, failed)
        return failed

    def _reads_every_unit(self, scope: _Scope) -> bool:
        """Whether ``scope``'s reader holds every marking set and may read every audience
        key of the store's objects as the store holds them now (``_slice_trimmed``)."""
        if not set(store_ddl.MARKING_SETS) <= set(scope.marking_sets):
            return False
        readable = set(scope.audience_keys)   # the keys the policy lets it read
        return all(key in readable for key in self._audience_keys())

    def _audiences(self) -> dict[str, tuple[str, ...]]:
        """Object type -> the audience keys its objects carry, once per store state. On
        Postgres the type and audience index read (``StoreReader.type_audience_keys``,
        0.2 s; the scan took 10 s), never a wait for a new store state's facts read in
        the background (32-64 s of one customer margin, 2026-11-13)."""
        conn = self.store.conn
        if getattr(conn, "postgres", False):
            def read_pg() -> dict[str, tuple[str, ...]]:
                stamp = (_data_version(self.store, conn), conn.total_changes)
                ttl = _PG_SLICE_TTL_S if _pg_table_has_at_least(
                    conn, "objects", _PG_FAST_MIN_EVENTS) else 0.0
                return _PG_FACTS_CACHE.get_or_compute(
                    ("audiences", _pg_conn_key(conn), stamp),
                    lambda: _grouped(self.store.type_audience_keys()),
                    ttl=ttl,
                    copy_value=dict,
                )
            return self._store_cached("audiences", read_pg, wait=False)
        return self._store_cached("audiences", lambda: _grouped(self.store.conn.execute(
            "SELECT object_type, audience_key FROM objects GROUP BY 1, 2")))

    def _compute_event_type_maps_sql(
        self, *, only_event_types: Sequence[str] | None = None,
    ) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
        by_object: dict[str, set[str]] = {}
        by_event: dict[str, set[str]] = {}
        if only_event_types is not None:
            if not only_event_types:
                return by_object, by_event
            rows = self.store.conn.execute(
                "SELECT DISTINCT o.object_type, e.event_type FROM events e "
                "JOIN event_objects eo ON eo.event_id = e.event_id "
                "JOIN objects o ON o.object_id = eo.object_id "
                "WHERE e.event_type IN (SELECT value FROM json_each(?))",
                (json.dumps(list(only_event_types)),),
            )
        else:
            rows = self.store.conn.execute(
                "SELECT DISTINCT o.object_type, e.event_type FROM events e "
                "JOIN event_objects eo ON eo.event_id = e.event_id "
                "JOIN objects o ON o.object_id = eo.object_id"
            )
        for object_type, event_type in rows:
            by_object.setdefault(object_type, set()).add(event_type)
            by_event.setdefault(event_type, set()).add(object_type)
        return by_object, by_event

    def _compute_pg_event_type_maps(
        self, *, large: bool, schema_obj: Any = None,
    ) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
        if schema_obj is None:
            schema_obj = self.schema
        if schema_obj is None and large:
            try:
                from operating.ontology_tools import shared_schema
                schema_obj = shared_schema()
            except Exception:  # noqa: BLE001
                schema_obj = None
        if not large or schema_obj is None:
            return self._compute_event_type_maps_sql()
        conn = self.store.conn
        col_row = conn.execute(
            "SELECT datcollate FROM pg_database WHERE datname = current_database()"
        ).fetchone()
        if not col_row or col_row[0] not in _PG_C_COLLATIONS:
            return self._compute_event_type_maps_sql()
        ets = [r[0] for r in conn.execute(
            "WITH RECURSIVE t(event_type) AS ("
            "(SELECT event_type FROM events ORDER BY event_type LIMIT 1) "
            "UNION ALL "
            "SELECT (SELECT e.event_type FROM events e WHERE e.event_type > t.event_type "
            "ORDER BY e.event_type LIMIT 1) FROM t WHERE t.event_type IS NOT NULL"
            ") SELECT event_type FROM t WHERE event_type IS NOT NULL"
        )]
        if not ets:
            return {}, {}
        eo_ots = {r[0] for r in conn.execute(
            "WITH RECURSIVE t(ot) AS ("
            "(SELECT split_part(object_id, ':', 1) FROM event_objects ORDER BY object_id LIMIT 1) "
            "UNION ALL "
            "SELECT split_part(nx.object_id, ':', 1) FROM t CROSS JOIN LATERAL ("
            "SELECT eo.object_id FROM event_objects eo WHERE eo.object_id >= (t.ot || ';') "
            "ORDER BY eo.object_id LIMIT 1) nx WHERE t.ot IS NOT NULL"
            ") SELECT ot FROM t WHERE ot IS NOT NULL"
        )}
        schema_events = getattr(schema_obj, "event_types", None) or {}
        by_object: dict[str, set[str]] = {}
        by_event: dict[str, set[str]] = {}
        unknown_ets: list[str] = []
        for et_id in ets:
            ev_def = schema_events.get(et_id)
            if not isinstance(ev_def, Mapping):
                unknown_ets.append(et_id)
                continue
            cand_ots: set[str] = set()
            if ev_def.get("object_type"):
                cand_ots.add(str(ev_def["object_type"]))
            for q in ev_def.get("qualifiers") or ():
                if isinstance(q, Mapping) and q.get("object_type"):
                    cand_ots.add(str(q["object_type"]))
            for ot in cand_ots & eo_ots:
                by_object.setdefault(ot, set()).add(et_id)
                by_event.setdefault(et_id, set()).add(ot)
        if unknown_ets:
            extra_o, extra_e = self._compute_event_type_maps_sql(only_event_types=unknown_ets)
            for ot, et_set in extra_o.items():
                by_object.setdefault(ot, set()).update(et_set)
            for et_id, ot_set in extra_e.items():
                by_event.setdefault(et_id, set()).update(ot_set)
        return by_object, by_event

    def _event_type_maps(self) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
        """(object type -> the event types relating an object of it, event type -> the
        object types its events relate), over every event, once per store state."""
        def read() -> tuple[dict[str, set[str]], dict[str, set[str]]]:
            conn = self.store.conn
            if getattr(conn, "postgres", False):
                stamp = (_data_version(self.store, conn), conn.total_changes)
                large = _pg_table_has_at_least(conn, "events", _PG_FAST_MIN_EVENTS)
                schema_obj = self.schema
                if schema_obj is None and large:
                    try:
                        from operating.ontology_tools import shared_schema
                        schema_obj = shared_schema()
                    except Exception:  # noqa: BLE001
                        schema_obj = None
                schema_digest = getattr(schema_obj, "digest", None)
                ttl = _PG_EVENT_TYPES_TTL_S if large else 0.0
                key = ("event_types", _pg_conn_key(conn), stamp, schema_digest, large)
                return _PG_FACTS_CACHE.get_or_compute(
                    key,
                    lambda: self._compute_pg_event_type_maps(large=large, schema_obj=schema_obj),
                    ttl=ttl,
                    copy_value=_copy_event_type_maps,
                )
            return self._compute_event_type_maps_sql()

        return self._store_cached("event_types", read,
                                  wait=not getattr(self.store.conn, "postgres", False))

    def _stale_reader(self) -> Callable[[str, set[str]], dict] | None:
        """``_slices_or_stale`` as a ``slices_of`` for a decision taken on it first, on
        Postgres while this state's facts are read in the background (``prime_lazily``);
        None otherwise."""
        if not getattr(self.store.conn, "postgres", False):
            return None
        # only while this state's facts are being kept in the background: with no such
        # read (or once it is done) the exact decision reads or loads them, so the weaker
        # claim never outlives the read it stands in for
        self._current_facts(("slices", "object"), wait=False)
        pending = getattr(self, "_pending", None)
        if pending is None or pending[2].is_set():
            return None
        return lambda kind, names: self._slices_or_stale(kind, names)

    def _slices_or_stale(self, kind: str, names: Iterable[str]
                         ) -> dict[str, tuple[dict[str, str], dict[str, str] | None]]:
        """The slice facts of these types for a decision that is kept only when it is the
        weaker one ("may hide", "unknown"): this store state's when they are held (no read,
        no wait), else those of an earlier store state of the same database and fact
        code, held by this process before the data moved (``_stash_stale``) or kept beside
        the database's marker for an earlier data version (``_stale_kept_slices``: a new
        process after a migration or any load state written that is no layer's, which no
        fold carries). Such facts may miss a marking, audience or gated handle the data
        has since gained, so they can show that a reader may be trimmed, never that it is
        not: the exact decision then reads this state's facts as before (a wait for the
        fold, else a read of the types it needs, 8 s + 18 s of a customer margin on
        2026-11-13), and an answer the earlier facts already decide waits for neither."""
        names = set(names)
        held = self._current_facts(("slices", kind), wait=False)
        whole = held.get(("slices", kind))
        if whole is not None:
            return {name: whole[name] for name in names if name in whole}
        if all(("slice_of", kind, name) in held for name in names):
            out: dict[str, tuple[dict[str, str], dict[str, str] | None]] = {}
            for name in names:
                out.update(held[("slice_of", kind, name)])
            return out
        sources = [getattr(self.store, "stale_slices", None) or {}]
        try:
            kept = _store_identity(self.store.conn)
        except sqlite3.Error:
            kept = None
        if kept is not None:
            sources.append(_stale_kept_slices(kept[0]))
        out = {}
        for name in names:
            for source in sources:
                found = _stale_slice(source, kind, name)
                if found is not None:
                    out[name] = found
                    break
        return out

    def _slices_of(self, kind: str, names: Iterable[str]
                   ) -> dict[str, tuple[dict[str, str], dict[str, str] | None]]:
        """``_slices(kind)`` of these type names (a name of no row is absent). On the
        Postgres ontology each type is read alone by its type index and kept per store
        state (``_store_cached``): no facts are kept beside a file there and every delta
        layer is a new store state, so the whole-table read (minutes over its 25M links,
        each composing its evidence text) ran again in every process after every layer;
        a type's own rows are the same rows ``_slices`` aggregates for it.

        The whole slice is served when the facts of the store state are kept
        (``_current_facts``: one process of the host folds them per data version, the
        others wait for the kept file): read per type in every process, a big type's
        versions (a minute's scan) ran again in every host after every layer, all at
        once."""
        if not getattr(self.store.conn, "postgres", False):
            return self._slices(kind)
        held = self._current_facts(("slices", kind), wait=False)
        whole = held.get(("slices", kind))
        if whole is not None:
            return {name: whole[name] for name in set(names) if name in whole}
        out = {}
        read = False
        conn = self.store.conn
        for name in sorted(set(names)):
            key = ("slice_of", kind, name)
            read = read or key not in held
            if kind in ("object", "event", "link"):
                def read_pg(name: str = name) -> dict[str, tuple[dict[str, str], dict[str, str] | None]]:
                    stamp = (_data_version(self.store, conn), conn.total_changes)
                    tbl = "objects" if kind == "object" else ("events" if kind == "event" else "objects")
                    ttl = _PG_SLICE_TTL_S if _pg_table_has_at_least(
                        conn, tbl, _PG_FAST_MIN_EVENTS) else 0.0
                    return _PG_FACTS_CACHE.get_or_compute(
                        ("slice_of", _pg_conn_key(conn), stamp, kind, name),
                        lambda name=name: self._read_slices(kind, name),
                        ttl=ttl,
                        copy_value=_copy_slices,
                    )
                found = self._store_cached(key, read_pg, wait=False)
            else:
                found = self._store_cached(key, lambda name=name: self._read_slices(kind, name),
                                           wait=False)
            out.update(found)
        if read:
            _trim_heap()   # a big type's rows read and dropped: their pages handed back
        return out

    def _pg_grouped_slices_fast(
        self, kind: str, name: str,
    ) -> dict[str, tuple[dict[str, str], dict[str, str] | None]] | None:
        """Fast Postgres slice path for large stores: runs a 20-row sample check first
        (~0.4-5.8 ms) before checking ``OFFSET 5000`` on gated types (skipping huge scans on
        ERP tables), uses a single-pass ``CASE WHEN split_part(...)`` query without building
        multi-MB concatenated handle strings, and caps multi-million-row gated types past
        ``HOP_SCAN_CAP`` with a bounded ``LIMIT 5001`` probe."""
        if kind not in ("event", "object") or not GATED_SCHEMES:
            return None
        conn = self.store.conn
        schemes_sql = ", ".join(f"'{s}'" for s in sorted(GATED_SCHEMES))
        if kind == "event":
            has_sample_gated = conn.execute(
                f"SELECT 1 FROM (SELECT l1_handle FROM events WHERE event_type = :name LIMIT 20) _s "
                f"WHERE split_part(l1_handle, ':', 1) IN ({schemes_sql}) LIMIT 1",
                {"name": name},
            ).fetchone() is not None
            open_pred = "(CASE WHEN superseded_at IS NULL THEN true ELSE plx_l9_time(superseded_at) IS NULL END)"
            until_expr = f"MAX(CASE WHEN superseded_at IS NULL THEN '{_OPEN}' WHEN plx_l9_time(superseded_at) IS NULL THEN '{_OPEN}' ELSE plx_l9_time(superseded_at) END)"
            if has_sample_gated:
                many = conn.execute(
                    f"SELECT 1 FROM events WHERE event_type = :name OFFSET {_PG_FAST_MIN_SLICE_ROWS} LIMIT 1",
                    {"name": name},
                ).fetchone() is not None
                if many:
                    probe_limit = (HOP_SCAN_CAP + 1) * 2
                    over_row = conn.execute(
                        f"SELECT COUNT(*) FROM (SELECT DISTINCT e.l1_handle FROM ("
                        f"SELECT l1_handle, superseded_at FROM events "
                        f"WHERE event_type = :name LIMIT {probe_limit}) e "
                        f"WHERE {open_pred.replace('superseded_at', 'e.superseded_at')} "
                        f"AND split_part(e.l1_handle, ':', 1) IN ({schemes_sql}) "
                        f"LIMIT {HOP_SCAN_CAP + 1}) _gated_cap",
                        {"name": name},
                    ).fetchone()
                    if over_row and int(over_row[0]) > HOP_SCAN_CAP:
                        # Past HOP_SCAN_CAP gated handles, kept_handles is None (which already
                        # forces conservative trimmed/unknown answers); avoid scanning millions
                        # of rows just to list markings by bounding with every schema marking set.
                        return {name: ({m: _OPEN for m in store_ddl.MARKING_SETS}, None)}
            if not _pg_table_has_at_least(conn, "objects", _PG_FAST_MIN_EVENTS):
                return None
            rows = conn.execute(
                f"SELECT event_type, markings, "
                f"CASE WHEN split_part(l1_handle, ':', 1) IN ({schemes_sql}) THEN l1_handle END, "
                f"{until_expr} FROM events WHERE event_type = :name GROUP BY 1, 2, 3",
                {"name": name},
            )
        else:
            has_sample_gated = conn.execute(
                f"SELECT 1 FROM (SELECT ov.l1_handle FROM objects o "
                f"JOIN object_versions ov ON ov.object_id = o.object_id "
                f"WHERE o.object_type = :name LIMIT 20) _s "
                f"WHERE split_part(l1_handle, ':', 1) IN ({schemes_sql}) LIMIT 1",
                {"name": name},
            ).fetchone() is not None
            ov_open = "(CASE WHEN ov.superseded_at IS NULL THEN true ELSE plx_l9_time(ov.superseded_at) IS NULL END)"
            ov_until = f"MAX(CASE WHEN ov.superseded_at IS NULL THEN '{_OPEN}' WHEN plx_l9_time(ov.superseded_at) IS NULL THEN '{_OPEN}' ELSE plx_l9_time(ov.superseded_at) END)"
            if has_sample_gated:
                many = conn.execute(
                    f"SELECT 1 FROM objects WHERE object_type = :name OFFSET {_PG_FAST_MIN_SLICE_ROWS} LIMIT 1",
                    {"name": name},
                ).fetchone() is not None
                if many:
                    probe_limit = (HOP_SCAN_CAP + 1) * 2
                    over_row = conn.execute(
                        f"SELECT COUNT(*) FROM (SELECT DISTINCT ov.l1_handle "
                        f"FROM (SELECT object_id FROM objects "
                        f"WHERE object_type = :name LIMIT {probe_limit}) o "
                        f"JOIN object_versions ov ON ov.object_id = o.object_id "
                        f"WHERE {ov_open} "
                        f"AND split_part(ov.l1_handle, ':', 1) IN ({schemes_sql}) "
                        f"LIMIT {HOP_SCAN_CAP + 1}) _gated_cap",
                        {"name": name},
                    ).fetchone()
                    if over_row and int(over_row[0]) > HOP_SCAN_CAP:
                        # Past HOP_SCAN_CAP gated handles, kept_handles is None (which already
                        # forces conservative trimmed/unknown answers); avoid scanning millions
                        # of rows just to list markings by bounding with every schema marking set.
                        return {name: ({m: _OPEN for m in store_ddl.MARKING_SETS}, None)}
            if not _pg_table_has_at_least(conn, "objects", _PG_FAST_MIN_EVENTS):
                return None
            rows = conn.execute(
                f"SELECT o.object_type, ov.markings, "
                f"CASE WHEN split_part(ov.l1_handle, ':', 1) IN ({schemes_sql}) THEN ov.l1_handle END, "
                f"{ov_until} FROM objects o "
                f"JOIN object_versions ov ON ov.object_id = o.object_id "
                f"WHERE o.object_type = :name GROUP BY 1, 2, 3",
                {"name": name},
            )
        out_exact: dict[str, tuple[dict[str, str], dict[str, str]]] = {}
        for found, markings, gated_handle, until in rows:
            kept_marks, kept_handles = out_exact.setdefault(found, ({}, {}))
            kept_marks[markings] = max(until, kept_marks.get(markings, until))
            if gated_handle is not None:
                kept_handles[gated_handle] = max(until, kept_handles.get(gated_handle, until))
        return {
            found: (
                kept_marks,
                None if sum(u == _OPEN for u in kept_handles.values()) > HOP_SCAN_CAP else kept_handles,
            )
            for found, (kept_marks, kept_handles) in out_exact.items()
        }

    def _read_slices(self, kind: str, name: str | None = None
                     ) -> dict[str, tuple[dict[str, str], dict[str, str] | None]]:
        """``_slices``' read, of every type of ``kind`` or of the type ``name`` alone."""
        native = getattr(self.store, "slice_rows", None)
        odd_links = getattr(self.store, "link_odd", None)
        if kind == "link" and name is not None and native is not None \
                and odd_links is not None:
            # Check kept link_marks first before paying a full-table link_odd scan.
            link_marks_fn = getattr(self.store, "link_marks", None)
            kept_marks = link_marks_fn(sorted(GATED_SCHEMES), name) if callable(link_marks_fn) else None
            if kept_marks is not None:
                return _folded_slices(kept_marks)
            # Postgres: the type's own rows by its index, without composing each
            # evidence text through the ``links`` view (a big type's read held a host
            # for minutes and gigabytes). The links with an odd slot text are the same
            # for every type: read once per store state (a whole-table scan, measured
            # 2026-11-11 as most of a cold customer margin when it ran per type), never
            # read again over a layer (``_carried`` adds the layer's own). None: too many odd
            # links, every type is read the composed way below.
            odd = self._store_cached(_LINK_ODD, odd_links)
            found = None if odd is None else native(kind, sorted(GATED_SCHEMES), name=name,
                                                    odd=odd)
            if found is not None:
                return _folded_slices(found)
        if name is not None and kind in ("object", "event") \
                and getattr(self.store.conn, "postgres", False):
            fast = self._pg_grouped_slices_fast(kind, name)
            if fast is not None:
                return fast
        rows = _SLICE_ROWS[kind] if name is None else \
            f"{_SLICE_ROWS[kind]} WHERE {_SLICE_NAMES[kind]} = :name"
        return self._grouped_slices(rows, {} if name is None else {"name": name})

    def _grouped_slices(self, rows: str, params: Mapping[str, Any]
                        ) -> dict[str, tuple[dict[str, str], dict[str, str] | None]]:
        """The slice facts per type name of the rows ``rows`` selects (``_slices``)."""
        return _folded_slices(self.store.conn.execute(
            f"SELECT name, markings, {_GATED_SQL}, MAX(CASE WHEN "
            f"superseded_at IS NULL OR plx_l9_time(superseded_at) IS NULL THEN "
            f"'{_OPEN}' ELSE plx_l9_time(superseded_at) END) "
            f"FROM ({rows}) GROUP BY 1, 2, 3", params))

    def _slices(self, kind: str) -> dict[str, tuple[dict[str, str], dict[str, str] | None]]:
        """Per type of ``kind`` (object, link or event): {markings: last end} and
        {item-gated handle: last end} over its rows (an object type's versions), where
        an end is the fixed-width time a row was superseded, ``_OPEN`` when it was not or
        the time does not parse (``_from_t``: such a row is live at every T). The
        handles are None when more than ``HOP_SCAN_CAP`` are open: past that cap no T
        lets them be checked. One read of the table per store state, for every reader."""
        def read() -> dict[str, tuple[dict[str, str], dict[str, str] | None]]:
            out: dict[str, tuple[dict[str, str], dict[str, str] | None]] = {}
            # Postgres reads the link slice without composing every evidence text
            native = getattr(self.store, "slice_rows", None)
            rows = native(kind, sorted(GATED_SCHEMES)) if native is not None else None
            if rows is None:
                rows = self.store.conn.execute(
                    f"SELECT name, markings, {_GATED_SQL}, MAX(CASE WHEN "
                    f"superseded_at IS NULL OR plx_l9_time(superseded_at) IS NULL THEN "
                    f"'{_OPEN}' ELSE plx_l9_time(superseded_at) END) "
                    f"FROM ({_SLICE_ROWS[kind]}) GROUP BY 1, 2, 3")
            for name, markings, gated, until in rows:
                kept_marks, kept_handles = out.setdefault(name, ({}, {}))
                kept_marks[markings] = max(until, kept_marks.get(markings, until))
                for handle in json.loads(gated) if gated else ():
                    kept_handles[handle] = max(until, kept_handles.get(handle, until))
            return {name: (kept_marks, None if sum(until == _OPEN for until in
                                                   kept_handles.values()) > HOP_SCAN_CAP
                           else kept_handles)
                    for name, (kept_marks, kept_handles) in out.items()}

        return self._store_cached(("slices", kind), read)

    def cell_span(self, family: str) -> tuple[tuple[int, int], ...] | None:
        """The value-cell rowid runs ((lowest, highest), ascending) of the objects whose
        audience family is ``family`` (the part of the audience key before its first
        colon), every version: on SQLite one run, the family's lowest to highest cell; on
        Postgres the family's sources split at their widest gaps (``family_cell_span``).
        None when they hold no cell. A word-index search narrowed to these runs reads the
        same rows of that family: no cell of it lies outside them. One read per store
        state, for every reader."""
        def read() -> tuple[int, int] | None:
            # the word index's own rowids (Postgres: its word rows', ``PgStoreReader``,
            # bounded there: ``family_cell_span``)
            bounded = getattr(self.store, "family_cell_span", None)
            if bounded is not None and getattr(self.store, "cell_span_sql", None):
                return bounded(family)
            sql = getattr(self.store, "cell_span_sql", None) or _CELL_SPAN_SQL
            row = self.store.word_conn.execute(
                sql, {"family": family, "low": family + ":",
                      "high": family + chr(ord(":") + 1)}).fetchone()
            return None if row is None or row[0] is None else ((int(row[0]), int(row[1])),)

        return self._store_cached(("cell_span", family), read)

    def chunk_span(self, family: str, *, patient: bool = False
                   ) -> tuple[tuple[int, int], ...] | None:
        """The document-text chunk id runs ((lowest, highest), ascending) of the objects
        whose audience family is ``family``, every version, when the document word index
        is read on Postgres (``PgStoreReader.family_chunk_span``): ``()`` when they hold
        no chunk; None when not known (a SQLite store, whose chunk runs
        ``ontology.chunk_families`` keeps beside the file; the index not read on
        Postgres; the bulk family past its time limit): the search reads every match. No
        chunk of the family lies outside its runs, so narrowing to them reads the same
        rows of it; a run may hold another family's chunks (the audience term drops them).
        One read per store state, for every reader; kept and folded per delta layer with
        the other facts (``_merged_facts``). ``patient``: off the request path (the
        follower's facts read), the exact read's limit is ``CHUNK_SPAN_PATIENT_MS``."""
        def read() -> tuple[tuple[int, int], ...] | None:
            bounded = getattr(self.store, "family_chunk_span", None)
            if bounded is None:
                return None
            if not patient:
                return bounded(family)
            from operating.pg.ontology_reader import CHUNK_SPAN_PATIENT_MS
            return bounded(family, limit_ms=CHUNK_SPAN_PATIENT_MS)

        return self._store_cached(("chunk_span", family), read)

    def _no_link_gap(self, scope: _Scope, link_type: str, direction: str, target: str,
                     floor: str, frontier: Sequence[str],
                     earlier: Sequence[tuple[str, str]] = ()) -> dict[str, Any]:
        """The gap of a hop that reached nothing. Absence is claimed only for link
        bindings read from the binding the frontier objects were projected from
        (per-binding applicability from the compiled schema), with every key path
        of those bindings readable in the build report, and with the reader's
        scope covering the slice (``_absence_state``) of this hop and of every
        ``earlier`` hop (link type, target type) on the path: a hop this reader saw
        only in part may have left out the objects this one would reach from."""
        subject = f"{link_type} {direction}"
        searched = {"sources": list(scope.sources) or ["projection"],
                    "queries": [f"{link_type} {direction} tier>={floor}"]}
        anchor_key = "from_binding" if direction == "forward" else "to_binding"
        declared = list(enumerate(self.schema.link_types[link_type].get("bindings", ())))
        bindings = sorted({oid.split(":", 2)[1] for oid in frontier})
        named = all(isinstance(lb.get(anchor_key), str) for _, lb in declared)
        applicable = [(i, lb) for i, lb in declared if lb.get(anchor_key) in bindings]
        if named and not applicable:
            sources = sorted({lb[anchor_key] for _, lb in declared})
            return _gap("unknown", "not_applicable_to_source", subject,
                        f"{link_type} is read only from {', '.join(sources) or 'no binding'}, "
                        f"not from {', '.join(bindings)}: these records cannot carry it "
                        "(follow a same-record link first)", searched)
        if not named:
            state, why = "unknown", "the schema does not name the binding of every source"
        else:
            state, why = self._link_readability(link_type, applicable, direction, frontier)
        if state == "unreadable":
            return _gap("unknown", "unreadable_in_source", subject,
                        "the source holds a key value of this link the projector could not "
                        "read; it is a gap, not an absence", searched)
        if state is None:
            state = self._absence_state(scope, [target, *(t for _, t in earlier)], "link",
                                        [link_type, *(lt for lt, _ in earlier)])
        detail = f"no {target} is linked at tier {floor} or stronger"
        return _gap(state, "no_match", subject, f"{detail}; {why}" if why else detail,
                    searched)

    def _link_readability(self, link_type: str, applicable: Sequence[tuple[int, Mapping]],
                          direction: str, frontier: Sequence[str]
                          ) -> tuple[str | None, str | None]:
        """From the build report: (None, None) when nothing the projector reported
        could hide a link of these bindings; ("unreadable", ...) when a frontier
        record's own key value could not be read; else a non-absent state and why."""
        report = self._build_gaps()
        if report is None:
            return "unknown", "the projection's build report is unavailable"
        keys_reported = self._link_keys_reported()
        anchor_key = "from_binding" if direction == "forward" else "to_binding"
        anchor_handles = set().union(*self._handles(frontier).values()) if frontier else set()
        for index, lb in applicable:
            if any(g["where"] == f"{link_type}#{index}" for g in report):
                return "not_ingested", "a declared binding of this link was not projected"
            for binding, path, role in _binding_paths(lb, anchor_key):
                if role != "anchor":
                    for g in report:
                        if g["where"] == binding and g["code"] == "source_not_captured":
                            return "not_ingested", f"{binding} was not captured"
                        if g["where"] == binding and g["code"] in _RECORD_DROP_CODES:
                            return "unknown", f"some {binding} records were not projected"
                wheres = self._sources_for(binding, path)
                if keys_reported:
                    wheres += (f"{link_type}#{index}@{binding}.{path}",)
                if not wheres:
                    return "unknown", (f"the projector does not report unreadable values of "
                                       f"{binding} {path}")
                for where in wheres:
                    problem = _report_problem(report, where, _UNREAD_CODES,
                                              anchor_handles if role == "anchor" else set())
                    if problem == "unreadable":
                        return "unreadable", None
                    if problem or role != "anchor" and any(
                            g["where"] == where and g["code"].startswith(_UNREAD_CODES)
                            for g in report):
                        return "unknown", (f"some {binding} {path} values could not be "
                                           "read by the projector")
        return None, None

    def _build_gaps(self) -> list[dict[str, Any]] | None:
        """The projector's build-report gaps (``store_meta.build_report``), or None
        when the report is absent or malformed (absence is then never claimed)."""
        try:
            report = json.loads(self.base._store_meta().get("build_report", ""))
        except ValueError:
            return None
        gaps = report.get("gaps") if isinstance(report, dict) else None
        if not isinstance(gaps, list):
            return None
        out = []
        for gap in gaps:
            if not (isinstance(gap, dict) and isinstance(gap.get("code"), str)
                    and isinstance(gap.get("where"), str)
                    and isinstance(gap.get("count"), int)
                    and isinstance(gap.get("samples", []), list)):
                return None
            out.append({"code": gap["code"], "where": gap["where"], "count": gap["count"],
                        "samples": {h for h in gap.get("samples", []) if isinstance(h, str)}})
        return out

    def _link_keys_reported(self) -> bool:
        """Whether the build report names every compared link key the projector could
        not read (``<link>#<index>@<binding>.<path>``, ``build_report.link_keys``): only
        then does a key path no property reads have a report to rule absence out by."""
        try:
            report = json.loads(self.base._store_meta().get("build_report", ""))
        except ValueError:
            return False
        return isinstance(report, dict) and report.get("link_keys") == "reported"

    def _handles(self, ids: Sequence[str]) -> dict[str, set[str]]:
        """Every L1 handle of each object's versions (to match build-report samples)."""
        out: dict[str, set[str]] = {oid: set() for oid in ids}
        if ids:
            for row in self.store.conn.execute(
                    "SELECT object_id, l1_handle FROM object_versions WHERE object_id IN "
                    "(SELECT value FROM json_each(?))", (json.dumps(sorted(set(ids))),)):
                out.setdefault(row[0], set()).add(row[1])
        return out

    def _sources_for(self, binding: str, path: str) -> tuple[str, ...]:
        """Build-report ``where`` names (``Type.property@binding``) of the declared
        property sources that read ``path`` of ``binding``."""
        if self._source_index is None:
            index: dict[tuple[str, str], list[str]] = {}
            for tid, spec in (self.schema.object_types.items() if self.schema else ()):
                for prop in spec.get("properties", ()):
                    for source in prop.get("sources", ()):
                        if isinstance(source, Mapping) and "binding" in source:
                            index.setdefault((source["binding"], source.get("path")), []).append(
                                f"{tid}.{prop['name']}@{source['binding']}")
            self._source_index = {k: tuple(v) for k, v in index.items()}
        return self._source_index.get((binding, path), ())

    def _filter_objects(self, scope: _Scope, ids: Sequence[str],
                        filters: Sequence[Mapping[str, Any]]) -> tuple[set[str], set[str]]:
        """(objects every filter holds on, the filtered properties a verdict was
        undecided on): a value withheld from this reader (a marking it lacks, now or
        later, or a refused item) is never read as missing (L8 ``_filter_objects``)."""
        params = scope.params(ids=json.dumps(list(ids)),
                              props=json.dumps(sorted({f["property"] for f in filters})))
        values: dict[str, dict[str, list[tuple[str, Any]]]] = {}
        for row in self.store.conn.execute(
                "SELECT v.object_id, v.property, v.value_type, v.value FROM object_values v "
                "WHERE v.object_id IN (SELECT value FROM json_each(:ids)) AND v.property IN "
                f"(SELECT value FROM json_each(:props)) AND {_visible_value('v', scope.gate)}",
                params):
            values.setdefault(row["object_id"], {}).setdefault(row["property"], []).append(
                (row["value_type"], row["value"]))
        withheld: dict[str, set[str]] = {}
        for row in self.store.conn.execute(
                "SELECT DISTINCT w.object_id, w.property FROM object_values w "
                "WHERE w.object_id IN (SELECT value FROM json_each(:ids)) AND w.property IN "
                f"(SELECT value FROM json_each(:props)) AND {_from_t('w')} AND "
                "(w.markings NOT IN (SELECT value FROM json_each(:marks)) "
                f"OR ({_live('w')} AND NOT {_item_gate_sql(scope.gate, 'w.l1_handle')}))", params):
            withheld.setdefault(row["object_id"], set()).add(row["property"])
        passing: set[str] = set()
        undecided: set[str] = set()
        for oid in ids:
            verdict, unsure = _filters_verdict(values.get(oid, {}), withheld.get(oid, set()),
                                               filters)
            if verdict:
                passing.add(oid)
            undecided |= unsure
        return passing, undecided

    def _page_edges(self, scope: _Scope, page: Sequence[str],
                    parents: Sequence[Mapping[str, list[tuple[str, sqlite3.Row]]]],
                    detailed: bool) -> tuple[dict[str, dict], list[dict], set[str | None]]:
        """Contract edges (by link id) on every path that reaches a page object,
        with feature citations filtered to what the reader may see."""
        chosen = _backtrack(set(page), parents, detailed)
        l8_scope = self._l8_scope(scope)
        citations = _PageCitations(self.base, l8_scope, [row for _, _, row in chosen.values()])
        out: dict[str, dict] = {}
        gaps: list[dict] = []
        sources: set[str | None] = set()
        pegging = _pegging_links() if chosen else frozenset()
        unkinded: set[str] = set()
        reviews: dict[str, dict[str, Any]] = {}
        # every mention link's ambiguity on this page, one read per mentioning object
        ambiguous = self._mentions_ambiguous(
            scope, [row for _, _, row in chosen.values() if row["binding_kind"] == "mention"])
        for link_id, (index, tier, row) in chosen.items():
            # A mention link's, or any corroborated link's, reader tier is applied with its
            # view below (reader_view): a corroborated purchase-order twin cites its
            # supplier record too (ontology.identity_scoring.corroborate_po_twins).
            mention = row["binding_kind"] == "mention" or row["tier"] == "corroborated"
            edge = _edge(row, _effective_tier(row) if mention else tier)
            if edge is not None and mention:
                shown, reason, why_not = reader_view(
                    edge["tier"], edge["reason"], edge["why_not"],
                    self._corroboration_readable(scope, row))
                edge.update(tier=shown, reason=reason, why_not=why_not)
            if edge is None:
                gaps.append(_gap("unknown", "malformed_link", link_id,
                                 "a stored link could not be shown in the contract shape"))
                continue
            kind = self._link_kind(row, pegging)
            if kind is None:
                unkinded.add(row["link_type"])
            else:
                edge["kind"] = kind
            if row["binding_kind"] == "mention" and self._mention_ambiguous(
                    scope, row, ambiguous):
                edge["why_not"] = (edge["why_not"]
                                   + [{"feature": "ambiguous", "agrees": False}])
            # L8's citation rule (plx.object): a citation is kept only when it names
            # a value of one of the two ends that this reader may read at T.
            edge = citations.trim(edge)
            if row["binding_kind"] == "reviewed":   # one store read per review, not per link
                key = str(row["review_action_id"])
                if key not in reviews:
                    reviews[key] = link_review(self.base, l8_scope, row["review_action_id"],
                                               link=row)
                edge["review"] = dict(reviews[key])
                if "withheld" in edge["review"]:   # its id carries the review id and time
                    edge["link_id"] = "rvw-withheld-" + hashlib.sha256(
                        row["link_id"].encode("utf-8")).hexdigest()[:32]  # guard-ok: fixed-length derived identifier, not content
            out[link_id] = dict(edge, _hop=index)
            sources |= {_source_of(h) for h in _json_list(row["evidence_handles"])
                        if isinstance(h, str)}
        if unkinded:
            gaps.append(_gap("unknown", "process_graphs_unavailable",
                             ", ".join(sorted(unkinded)),
                             "the process graphs do not load, so whether these links peg a "
                             "prerequisite (dependency) or are references is not known; "
                             "their edges carry no kind"))
        return out, gaps, sources

    def review(self, review_id: str, actor: Actor, as_known_at: str | None = None
               ) -> dict[str, Any] | None:
        """``link_review`` of one review for ``actor`` as known at ``as_known_at`` (None:
        now), under the policy the host decided for this call: the re-read
        ``plx.investigate`` hands a plan engine. None when the time does not parse or the
        projection cannot be read."""
        at = (self.base.clock() if as_known_at is None
              else _parse_time(as_known_at, end_of_day=True))
        if at is None:
            return None
        with self.store.lock:
            try:
                return link_review(self.base, self.base._scope(
                    actor, at.astimezone(dt.timezone.utc)), review_id)
            except sqlite3.Error:
                return None

    def _link_kind(self, row: Mapping[str, Any], pegging: frozenset[str] | None
                   ) -> str | None:
        """The one ``LINK_KINDS`` entry of a stored link: its own review first (a
        person's allocation), then what its declared type is (``LINK_KINDS`` docstring).
        ``pegging`` is ``_pegging_links()``; when the graphs did not load (None) a link
        that is neither an allocation nor an identity has no kind (None), never a guess.
        A link type the schema does not declare is refused."""
        declared = self.schema.link_types.get(row["link_type"]) if self.schema else None
        if declared is None:
            raise ToolError("undeclared_link", f"{row['link_type']} is not a declared link "
                            "type, so what it links is not known", "rebuild the projection")
        if row["binding_kind"] == "reviewed" and any(
                isinstance(f, dict) and f.get("feature") == ALLOCATED
                for f in _json_list(row["reason"])):
            return "allocation"
        if identity_link_type(declared):
            return "identity"
        if pegging is None:
            return None
        return "dependency" if row["link_type"] in pegging else "reference"

    def _read_corroboration(self, scope: _Scope, rows: Sequence[Mapping[str, Any]]) -> None:
        """``_corroboration_readable`` of every corroborated link among ``rows``
        in two reads (the cited handles' objects, then their visibility), so a hop's cost
        does not grow by a read per link."""
        pending = [row for row in rows if row["tier"] == "corroborated"
                   and row["link_id"] not in scope.corroboration]
        cited = {row["link_id"]: corroboration_handles(_json_list(row["reason"]))
                 for row in pending}
        unknown = sorted({h for handles in cited.values() for h in handles or ()}
                         - set(scope.handles))
        if unknown:
            # One object per handle, the least id: what a lookup of one handle returns.
            scope.handles.update(dict.fromkeys(unknown))
            scope.handles.update(self.store.conn.execute(
                "SELECT l1_handle, MIN(object_id) FROM object_versions WHERE l1_handle IN "
                "(SELECT value FROM json_each(?)) GROUP BY l1_handle", (json.dumps(unknown),)))
        objects = {row["link_id"]: corroboration_objects(self.store.conn, _json_list(row["reason"]),
                                                         scope.handles) for row in pending}
        visible = self._visible_ids(scope, {o for ids in objects.values() for o in ids or ()})
        for link_id, ids in objects.items():
            scope.corroboration[link_id] = ids is not None and ids <= visible

    def _corroboration_readable(self, scope: _Scope, row: Mapping[str, Any]) -> bool:
        """Whether this reader may read every record the corroborating features of a
        stored corroborated link cite (``ontology.mentions.reader_view``; a mention link
        or a purchase-order twin, ``ontology.identity_scoring``)."""
        if row["tier"] != "corroborated":
            return True
        if row["link_id"] not in scope.corroboration:
            cited = corroboration_objects(self.store.conn, _json_list(row["reason"]),
                                          scope.handles)
            scope.corroboration[row["link_id"]] = cited is not None and \
                cited <= self._visible_ids(scope, cited)
        return scope.corroboration[row["link_id"]]

    def _reader_tier(self, scope: _Scope, row: Mapping[str, Any]) -> str:
        """The tier this reader is shown: the effective tier, a lead for a corroborated
        mention link whose corroboration it may not read."""
        tier = _effective_tier(row)
        if not self._corroboration_readable(scope, row) and \
                _TIER_RANK[tier] < _TIER_RANK["lead"]:
            return "lead"
        return tier

    @staticmethod
    def _mention_group(row: Mapping[str, Any]) -> str | None:
        """The ``mention_group`` a stored mention link belongs to, or None."""
        group = next((f.get("mention_group") for f in _json_list(row["reason"])
                      if isinstance(f, dict) and f.get("feature") == "identifier_mention"),
                     None)
        return group if isinstance(group, str) and group else None

    def _ambiguity_memo(self, scope: _Scope) -> dict[Any, bool] | None:
        # The same reader's decision for the rest of a plan run (``run_memo``): its calls
        # read the same mail through each twin, page and retry of the run.
        return run_memo_for(("mention_ambiguous", id(self), scope.actor, scope.audience_keys,
                             scope.held, scope.marking_sets, scope.sources,
                             scope.t if scope.explicit_at else None))

    def _mentions_ambiguous(self, scope: _Scope, rows: Sequence[Mapping[str, Any]]
                            ) -> dict[tuple[str, str], bool]:
        """``_mention_ambiguous`` of every mention link of ``rows`` at once, by
        (mentioning object, mention group): one store read for the page, not one per link.
        The same visibility rules."""
        kept = self._ambiguity_memo(scope)
        wanted: dict[str, set[str]] = {}
        out: dict[tuple[str, str], bool] = {}
        for row in rows:
            group = self._mention_group(row)
            if group is None:
                continue
            key = (row["from_object"], group)
            if kept is not None and key in kept:
                out[key] = kept[key]
            else:
                wanted.setdefault(row["from_object"], set()).add(group)
        if wanted:
            # every mentioning object's groups in one statement (was one read each: 94, 11.8 s).
            # Filter mention_group (and partition-pruning link_type when present) inside a
            # materialized CTE BEFORE joining objects/object_versions so a mega-spreadsheet
            # with thousands of outgoing mentions only checks visibility on matching groups.
            seen = {(f, grp): 0 for f, groups in wanted.items() for grp in groups}
            ltypes = sorted({str(r["link_type"]) for r in rows
                             if self._mention_group(r) is not None and r["link_type"]})
            lt_clause = "AND l.link_type IN (SELECT value FROM json_each(:ltypes))" if ltypes else ""
            q_params: dict[str, Any] = {
                "froms": json.dumps(sorted(wanted)),
                "groups": json.dumps(sorted({g for groups in wanted.values() for g in groups})),
            }
            if ltypes:
                q_params["ltypes"] = json.dumps(ltypes)
            for from_object, grp, count in self.store.conn.execute(
                    f"""WITH cand AS MATERIALIZED (
                            SELECT l.from_object, l.to_object, l.evidence_handles,
                                   json_extract(f.value, '$.mention_group') AS grp
                            FROM links l, json_each(l.reason) f
                            WHERE l.from_object IN (SELECT value FROM json_each(:froms))
                            {lt_clause}
                            AND l.binding_kind = 'mention'
                            AND {_live('l')} AND l.markings IN (SELECT value FROM json_each(:marks))
                            AND json_extract(f.value, '$.mention_group') IN (SELECT value FROM json_each(:groups))
                        )
                        SELECT c.from_object, c.grp, COUNT(DISTINCT c.to_object)
                        FROM cand c JOIN objects x ON x.object_id = c.to_object
                        WHERE NOT EXISTS (SELECT 1 FROM json_each(c.evidence_handles) h
                                          WHERE NOT {_item_gate_sql(scope.gate, 'h.value')})
                        AND {_visible_object('x', scope.gate)}
                        GROUP BY 1, 2""",
                    scope.params(**q_params)
                    ).fetchall():
                if (from_object, grp) in seen:
                    seen[(from_object, grp)] = count
            for key, count in seen.items():
                out[key] = count >= 2
                if kept is not None:
                    kept[key] = count >= 2
        return out

    def _mention_ambiguous(self, scope: _Scope, row: Mapping[str, Any],
                           known: Mapping[tuple[str, str], bool] | None = None) -> bool:
        """Whether this reader can see two or more candidates of the mention a stored
        mention link belongs to (its ``mention_group``, ``ontology/mentions.py``).
        Decided per reader: a candidate the reader cannot see (other end, marking,
        evidence handle or time) is never counted, so nobody learns that a hidden
        object carries the same identifier. ``known``: the page's decisions
        (``_mentions_ambiguous``)."""
        group = self._mention_group(row)
        if group is None:
            return False
        key = (row["from_object"], group)
        if known is not None and key in known:
            return known[key]
        return self._mentions_ambiguous(scope, [row]).get(key, False)

    # ------------------------------------------------------------------ plx.timeline

    def _timeline(self, arguments: Mapping[str, Any], actor: Actor, gate: str
                  ) -> dict[str, Any]:
        lap = self._laps("timeline")
        fingerprint = _fingerprint(arguments, actor)
        offset, pinned = 0, None
        if arguments.get("cursor") is not None:
            offset, pinned, _ = _read_cursor(arguments["cursor"], fingerprint)
        scope = self._scope(actor, arguments, gate, pinned)
        event_types = arguments.get("event_types")
        if event_types is not None:
            if self.schema is None:
                raise ToolError("schema_unavailable", "the compiled ontology schema is not "
                                "loaded, so declared event types cannot be checked")
            unknown = [e for e in event_types if e not in self.schema.event_types]
            if unknown:
                raise ToolError("undeclared_event_type", f"{', '.join(unknown)} is not a "
                                "declared event type", "call plx.schema with section events")
        since = _parse_time(arguments["since"]) if "since" in arguments else None
        until = (_parse_time(arguments["until"], end_of_day=len(arguments["until"]) == 10)
                 if "until" in arguments else None)
        if since and until and until < since:
            raise ToolError("invalid_input", "until is before since")
        roots, root_gaps = self._root(scope, arguments["from"])
        lap("root")
        trimmed = self._events_trimmed(scope, roots, event_types)
        lap("trimmed")
        # The window first, conservatively, so a long history never hides a narrow window
        # behind the scan cap: an event is left out here only when its time is written as
        # a date (YYYY-MM-DD...) a whole day past the bound (an instant's offset moves its
        # day by under one); ``_outside`` then decides exactly, and a time that does not
        # read is kept (an unreadable event, said in a gap).
        since_day, until_day = _day_past(since, -1), _day_past(until, 1)
        rows = list(self.store.conn.execute(
            f"""SELECT e.* FROM events e
                WHERE e.event_id IN (SELECT eo.event_id FROM event_objects eo
                                     WHERE eo.object_id IN (SELECT value FROM json_each(:roots)))
                AND (:types IS NULL OR e.event_type IN (SELECT value FROM json_each(:types)))
                AND (:since_day IS NULL OR NOT (
                     substr(coalesce(e.window_end, e.time), 1, 10) GLOB '{_DAY_GLOB}'
                     AND substr(coalesce(e.window_end, e.time), 1, 10) < :since_day))
                AND (:until_day IS NULL OR NOT (
                     substr(coalesce(e.window_start, e.time), 1, 10) GLOB '{_DAY_GLOB}'
                     AND substr(coalesce(e.window_start, e.time), 1, 10) > :until_day))
                AND {_live('e')} AND e.markings IN (SELECT value FROM json_each(:marks))
                AND {_item_gate_sql(gate, 'e.l1_handle')}
                AND NOT EXISTS (SELECT 1 FROM event_objects eo2 JOIN objects o
                                ON o.object_id = eo2.object_id WHERE eo2.event_id = e.event_id
                                AND NOT ({_visible_object('o', gate)}))
                ORDER BY e.event_id LIMIT :cap""",
            scope.params(roots=json.dumps(roots), cap=EVENT_SCAN_CAP + 1,
                         types=json.dumps(event_types) if event_types else None,
                         since_day=since_day, until_day=until_day)))
        if len(rows) > EVENT_SCAN_CAP:
            raise ToolError("result_too_large", f"more than {EVENT_SCAN_CAP} events relate to "
                            "this root" + (" in this window" if since or until else ""),
                            "narrow with event_types, a shorter since/until window or a "
                            "smaller set")
        relations: dict[str, list[tuple[str, str]]] = {}
        if rows:
            for rel in self.store.conn.execute(
                    "SELECT event_id, object_id, qualifier FROM event_objects WHERE event_id IN "
                    "(SELECT value FROM json_each(?)) ORDER BY event_id, object_id, qualifier",
                    (json.dumps([r["event_id"] for r in rows]),)):
                relations.setdefault(rel[0], []).append((rel[1], rel[2]))
        root_set = set(roots)
        gaps: list[dict] = list(root_gaps)
        events: list[tuple[tuple, dict, tuple[dt.datetime, dt.datetime]]] = []
        unreadable = 0
        unreadable_types: set[str] = set()
        for row in rows:
            span = _interval(row)
            event = _event_out(row, relations.get(row["event_id"], []), root_set)
            if span is None or event is None:
                unreadable += 1
                unreadable_types.add(row["event_type"])
                continue
            if _outside(row, span, (arguments.get("since"), since),
                        (arguments.get("until"), until)):
                continue
            key = (order_class(row["time_basis"], row["lineage"]), span[0], span[1],
                   row["event_type"], row["event_id"])
            events.append((key, event, span))
        events.sort(key=lambda item: item[0])
        if unreadable:
            gaps.append(_gap("unknown", "unreadable_event", "events",
                             f"{unreadable} event(s) had a time or citation that could not "
                             "be read and were left out"))
        conflicts = _window_conflicts(events)
        lap("events")
        total = len(events)
        if total and offset >= total:
            raise ToolError("invalid_cursor", "the cursor is past the end of this result",
                            "repeat the call without cursor")
        sources = {_source_of(e["citation"]["l1_handle"], e["citation"]["lineage"])
                   for _, e, _ in events}
        sources |= {_source_of(r["l1_handle"], r["lineage"])
                    for r in self._versions_at(scope, roots[:1]).values()}  # guard-ok: the traversal origin is one root by design, not a cap
        meta, fresh_gaps, coverage = self._listed_meta(scope, sources)
        lap("page")
        if since is None and until is None:
            gaps.extend(self._missing_event_gaps(scope, roots, events, event_types,
                                                 unreadable_types))
        if trimmed:
            gaps.append(_gap("unknown" if not events else "inaccessible",
                             "marking_withheld" if not events else WITHHELD,
                             arguments["from"],
                             "events of these types can carry what this reader may not "
                             "read (a marking, an audience or an item it lacks): the events "
                             "shown are those it may read, not necessarily all there are"))
        if not events and not gaps:
            gaps.append(_gap("unknown", "no_match", arguments["from"],
                             "no event visible to this reader relates to this root",
                             {"sources": list(scope.sources) or ["projection"]}))
        gaps.extend(self.base._dropped_version_gaps(list(roots)))
        gaps.extend(fresh_gaps)
        lap("gaps")
        limit = arguments.get("limit", DEFAULT_LIMIT)
        page = [event for _, event, _ in events[offset:offset + limit]]
        base_result = {"conflicts": conflicts, "gaps": gaps if len(gaps) <= MAX_GAPS else gaps[:MAX_GAPS - 1] + [
            {"state": "unknown", "reason": "further_gaps_not_listed", "subject": "events",
             "detail": f"{len(gaps) - MAX_GAPS + 1} further gap(s) arose; the first "
                       f"{MAX_GAPS - 1} are listed"}],
                       "withheld": {"properties": None, "objects": None,
                                    "reason": "marking_and_audience"},
                       "freshness_coverage": coverage, "meta": meta}

        def finish(count: int) -> dict[str, Any]:
            more = offset + count < total
            nxt = (_write_cursor(offset + count, scope.at, fingerprint, None, scope.explicit_at)
                   if more else None)
            completeness = _incomplete_if(root_gaps, _completeness(
                count, total, more, "paged" if count == len(page) else "result_size", nxt))
            if trimmed:
                completeness.update(complete=False, total=None, reason=completeness.get(
                    "reason") or ("marking_withheld" if not events else WITHHELD))
            return dict(base_result, events=page[:count], completeness=completeness)

        count = len(page)
        out = finish(count)
        while count > 1 and _envelope_bytes(out) > self.limits["max_result_bytes"]:
            count -= 1
            out = finish(count)
        lap("fit")
        return out

    def _events_trimmed(self, scope: _Scope, roots: Sequence[str],
                        event_types: Sequence[str] | None) -> bool:
        """Whether this reader's grants may hide an event of a type the roots' object
        types carry (or of ``event_types``), or an object such events relate
        (``_slice_trimmed``, decided per type, never per event)."""
        if not roots:
            return False
        by_object, by_event = self._event_type_maps()
        kinds = {kind for object_type in {r.split(":", 1)[0] for r in roots}
                 for kind in by_object.get(object_type, ())}
        if event_types:
            kinds &= set(event_types)
        if not kinds:
            return False
        related = {object_type for kind in kinds for object_type in by_event[kind]}
        return self._slice_trimmed(scope, related, events=kinds)

    def _missing_event_gaps(self, scope: _Scope, roots: Sequence[str],
                            events: Sequence[tuple], event_types: Sequence[str] | None,
                            unreadable_types: set[str]) -> list[dict]:
        """Declared date-column events of a root's own type with no visible event for
        that root (e.g. a blank required date): typed gaps.

        Only event types read from the binding the root was projected from apply
        to it (the event's ``time.binding``); the others are listed once per root
        as ``not_applicable_to_source``, never as absent. A value the projector
        could not parse (``store_meta.build_report`` ``event_time_*``) or a stored
        event whose time could not be read is ``unreadable_in_source``. Otherwise
        absence is claimed only when the reader's scope proves it."""
        if self.schema is None or len(roots) > MAX_GAPS:
            return []
        seen = {(event["event_type"], o["object_id"]) for _, event, _ in events
                for o in event["objects"]}
        report = self._build_gaps()
        handles = self._handles(roots)
        out: list[dict] = []
        elsewhere_out: list[dict] = []
        for oid in roots:
            object_type, binding = oid.split(":", 2)[:2]  # guard-ok: object_id shape (type:binding), not content
            elsewhere: dict[str, list[str]] = {}
            for eid, spec in sorted(self.schema.event_types.items()):
                if spec.get("object_type") != object_type or spec.get("time_basis") == \
                        "capture_observed" or (event_types and eid not in event_types):
                    continue
                if not any(q.get("via") == "self" for q in spec.get("qualifiers", ())):
                    continue
                if (eid, oid) in seen:
                    continue
                subject = f"{oid} {eid}"
                source = (spec.get("time") or {}).get("binding")
                if isinstance(source, str) and source != binding:
                    elsewhere.setdefault(source, []).append(eid)
                    continue
                problem = (_report_problem(report, eid, ("event_time_",), handles[oid])
                           if report is not None else None)
                if problem == "unreadable" or eid in unreadable_types:
                    out.append(_gap("unknown", "unreadable_in_source", subject,
                                    "the source holds a time for this event that could not "
                                    "be read (e.g. a zero or malformed date): a gap, not an "
                                    "absence"))
                    continue
                if not isinstance(source, str) or report is None or problem:
                    state = "unknown"
                else:
                    types = [object_type] + [q["object_type"] for q in spec.get("qualifiers", ())]
                    state = self._absence_state(scope, types, "event", [eid])
                out.append(_gap(state, "no_event", subject,
                                "no event of this declared type is visible for this object"))
            if elsewhere:
                names = sorted(e for group in elsewhere.values() for e in group)
                elsewhere_out.append(_gap(
                    "unknown", "not_applicable_to_source", f"{oid} {' '.join(names)}",
                    f"these declared event types are read from {', '.join(sorted(elsewhere))}"
                     f", not from {binding}: this record cannot carry them (follow a "
                     "same-record link to the record that does)"))
        return out + elsewhere_out


# --------------------------------------------------------------------------- pure helpers

def walkable(schema: Any, types: Iterable[str]) -> list[tuple[str, str, str]]:
    """(link type, direction, its navigation name) of every declared link an object of
    one of ``types`` can walk: forward from its from type (its ``name``), reverse from its
    to type (its ``reverse_name``); links records hold before mentions read in text."""
    out = []
    for link_id, link in sorted((getattr(schema, "link_types", None) or {}).items(),
                                key=lambda item: (_text_only(item[1]), item[0])):
        for direction, end, key in (("forward", "from", "name"),
                                    ("reverse", "to", "reverse_name")):
            if link.get(end) in types:
                out.append((link_id, direction, str(link.get(key) or "")))
    return out


def _text_only(link: Mapping[str, Any]) -> bool:
    """Whether every binding of ``link`` is a mention read in text."""
    kinds = {b.get("kind") for b in link.get("bindings") or () if isinstance(b, Mapping)}
    return bool(kinds) and kinds <= {"mention"}


def _walkable_hint(schema: Any, types: set[str] | None, asked: str = "",
                   room: int = 590) -> str:
    """A refused hop's hint: the links the start types can walk (``walkable``), the ones
    whose names are closest to the name ``asked`` first, as ``link_type direction``, within
    the contract's hint length (``room``); the schema section when the start types are
    unknown or walk nothing."""
    import difflib
    found = walkable(schema, types) if types else []
    if not found:
        return "call plx.schema with section links"
    words = asked.lower()

    def near(entry: tuple[str, str, str]) -> float:
        link_type, _direction, name = entry
        return max(difflib.SequenceMatcher(None, words, text.lower()).ratio()
                   for text in (name, link_type.split(".", 1)[-1], link_type))
    closest = sorted(found, key=near, reverse=True) if words else []
    ordered = closest + [entry for entry in found if entry not in closest]
    head = f"links from {', '.join(sorted(types))}: "
    shown: list[str] = []
    for n, (link_type, direction, _name) in enumerate(ordered):
        more = f"; and {len(ordered) - n} more (plx.schema section links)"
        item = f"{link_type} {direction}"
        if len(head) + len("; ".join(shown + [item])) + len(more) > room:
            return head + "; ".join(shown) + more
        shown.append(item)
    return head + "; ".join(shown)


def navigation_hops(schema: Any, type_id: str, name: str) -> list[tuple[str, str]]:
    """The (link type, direction) pairs navigation name ``name`` walks from an object of
    ``type_id``: a link's ``name`` on its from type (forward), its ``reverse_name`` on its
    to type (reverse). The schema loader keeps these unique per type, so more than one is
    a view no loader checked: callers refuse it."""
    return [(link_id, direction) for link_id, link in sorted(schema.link_types.items())
            for direction, end, key in (("forward", "from", "name"),
                                        ("reverse", "to", "reverse_name"))
            if link.get(end) == type_id and link.get(key) == name]


def _binding_paths(lb: Mapping[str, Any], anchor_key: str) -> list[tuple[str, str, str]]:
    """(binding, path, role) of every key path a link binding compares; role is
    ``anchor`` for the side the traversal starts from, else ``other``/``via``."""
    def role(key: str) -> str:
        return "anchor" if key == anchor_key else "other"

    out: list[tuple[str, str, str]] = []
    via = lb.get("via")
    if isinstance(via, Mapping):
        for pair in via.get("from_pairs", ()):
            out += [(lb.get("from_binding"), pair.get("from"), role("from_binding")),
                    (via.get("binding"), pair.get("to"), "via")]
        for pair in via.get("to_pairs", ()):
            out += [(via.get("binding"), pair.get("from"), "via"),
                    (lb.get("to_binding"), pair.get("to"), role("to_binding"))]
    else:
        for pair in lb.get("pairs", ()):
            out += [(lb.get("from_binding"), pair.get("from"), role("from_binding")),
                    (lb.get("to_binding"), pair.get("to"), role("to_binding"))]
    return out


def _report_problem(report: Sequence[Mapping[str, Any]], where: str,
                    prefixes: tuple[str, ...], handles: set[str]) -> str | None:
    """Whether the build report says a value at ``where`` could not be read for one
    of ``handles``: ``unreadable`` (a sample names it), ``possible`` (more values
    failed than were sampled, so it cannot be ruled out) or None."""
    found = None
    for gap in report:
        if gap["where"] != where or not gap["code"].startswith(prefixes):
            continue
        if handles & gap["samples"]:
            return "unreadable"
        if gap["count"] > len(gap["samples"]):
            found = "possible"
    return found


def _pegging_links() -> frozenset[str] | None:
    """The link types the process graphs declare as pegging a prerequisite
    (``pegged_by``): a served dependency. Read again whenever a graph file is added,
    removed or changed (its name or content hash: an edit that keeps size and
    modification time is still seen); None when they do not load."""
    from operating import ontology_tools_process as process

    directory = process.PROCESS_DIR
    try:
        stamp = tuple(sorted((path.name, hashlib.sha256(path.read_bytes()).hexdigest())
                             for path in directory.glob("*.json")))
    except OSError:
        return None
    return _pegging_links_at(str(directory), stamp)


@lru_cache(maxsize=1)
def _pegging_links_at(directory: str, stamp: tuple) -> frozenset[str] | None:
    from operating.ontology_tools_process_graphs import load_graphs

    try:
        graphs = load_graphs(directory)
    except (OSError, ValueError):   # ProcessGraphError is a ValueError
        return None
    return frozenset(link for graph in graphs.values() for stage in graph["stages"]
                      for pre in stage.get("prerequisites", ())
                      for link in pre.get("pegged_by", ()))


def _gated(text: Any) -> list[str]:
    """The item-gated handles of a JSON handle list."""
    return [h for h in _json_list(text)
            if isinstance(h, str) and h.split("://", 1)[0] in GATED_SCHEMES]


def _gated_sql(column: str) -> str:
    """SQL: ``plx_l9_gated(column)``, called only on a text that holds a gated scheme
    name followed by a colon (or a JSON unicode escape, which could spell one): a text
    without one holds no gated handle, so a whole-table read skips the Python call and
    its JSON parse for every other row."""
    if not all(re.fullmatch(r"[a-z][a-z0-9-]*", scheme) for scheme in GATED_SCHEMES):
        raise ValueError("a gated scheme name is not a plain SQL literal")
    probes = [f"{scheme}:" for scheme in sorted(GATED_SCHEMES)] + ["\\u"]
    held = " OR ".join(f"instr({column}, '{probe}') > 0" for probe in probes)
    return f"(CASE WHEN {held} THEN plx_l9_gated({column}) END)"


def _gated_text(text: Any) -> str | None:
    """``_gated`` as SQL (``plx_l9_gated``): a sorted JSON list, None when there are none."""
    gated = _gated(text)
    return json.dumps(sorted(set(gated))) if gated else None


_GATED_SQL = _gated_sql("handles")
# ``cell_span``: the family's audience keys (``family:`` up to the character after the
# colon) and the bare key. CROSS JOIN keeps the objects first: one pass over them, then
# only that family's versions, sources and cells by index (left to the planner, it scans
# every value source and reads each one's version and object).
_CELL_SPAN_SQL = (
    "SELECT MIN(c.rowid), MAX(c.rowid) FROM objects o "
    "CROSS JOIN object_versions v ON v.object_id = o.object_id "
    "CROSS JOIN value_sources s ON s.ver = v.rowid CROSS JOIN value_cells c ON c.src = s.src "
    "WHERE (o.audience_key >= :low AND o.audience_key < :high) OR o.audience_key = :family")

# ---------------------------------------------------------------- kept store facts
# The facts ``prime`` reads, kept beside the store file (``facts_path``) under the file's
# identity and a digest of the code that reads them: a changed file, a pending WAL or a
# change to that code reads them anew.
FACTS_FORMAT = "plx-store-facts/v1"
FACTS_MAX_BYTES = 512 << 20
FACTS_PREFIX = ".store-facts-"


def facts_path(store_file: str | Path) -> Path:
    """Where the facts of ``store_file`` are kept: its directory, named by the file's
    device and inode, so every hard link to one generation in a directory (the served
    path, a run's pin) shares one file."""
    path = Path(store_file)
    stat = os.stat(path)
    return path.with_name(f"{FACTS_PREFIX}{stat.st_dev}-{stat.st_ino}.json")


def _prune_facts(directory: Path) -> None:
    """Drop the kept facts of store files no longer in ``directory`` (a replaced served
    generation, a swept pin)."""
    try:
        entries = list(os.scandir(directory))
        held = {f"{FACTS_PREFIX}{e.stat(follow_symlinks=False).st_dev}-"
                f"{e.stat(follow_symlinks=False).st_ino}.json"
                for e in entries if not e.name.startswith(FACTS_PREFIX)
                and e.is_file(follow_symlinks=False)}
        for entry in entries:
            name = entry.name[:-len(".lock")] + ".json" \
                if entry.name.endswith(".lock") else entry.name
            if re.fullmatch(re.escape(FACTS_PREFIX) + r"\d+-\d+\.json", name) \
                    and name not in held:
                os.unlink(entry.path)
    except OSError:
        pass


def _store_identity(conn: sqlite3.Connection) -> tuple[str, dict[str, Any]] | None:
    """(the main database file, its identity: device, inode, size, change time, the
    SQLite header's change counter, and the fact code's digest). None for an in-memory
    or temporary store, a store with frames in its write-ahead log (its file is not yet
    all of it) or anything unreadable: such a store keeps no facts. The identity names no
    path: a hard link to the same file (a run's pin of a generation) is the same store.

    A Postgres store (``sqlite_compat``: no file) is named by its database and keeps its
    facts under ``_pg_store_identity``'s data version instead."""
    if getattr(conn, "_pg", None) is not None:
        return _pg_store_identity(conn)
    try:
        path = next((row[2] for row in conn.execute("PRAGMA database_list")
                     if row[1] == "main"), "")
        if not path:
            return None
        wal = Path(path + "-wal")
        if wal.exists() and wal.stat().st_size > 0:
            return None
        stat = os.stat(path)
        with open(path, "rb") as handle:
            header = handle.read(100)
    except (OSError, sqlite3.Error):
        return None
    code = _facts_code_digest()
    if code is None or len(header) < 100 or not header.startswith(b"SQLite format 3\x00"):
        return None
    return path, {"device": stat.st_dev, "inode": stat.st_ino, "size": stat.st_size,
                  "mtime_ns": stat.st_mtime_ns,
                  "change_counter": int.from_bytes(header[24:28], "big"), "code": code}


def _pg_store_identity(conn: Any) -> tuple[str, dict[str, Any]] | None:
    """A Postgres store's place and identity for its kept facts: a marker file per
    database (cluster system identifier and database name) in ``PLX_PG_FACTS_DIR`` (default
    ``~/.cache/plx/pg-facts``; the delta follower and every API host must share one, set
    alike in their environments, or the follower's folded facts are never found), and the
    data version Postgres holds now
    (``ontology.sq_data_version``: every load and delta layer moves it), so facts read
    before a change are never read after it. None when any of it cannot be read."""
    try:
        with conn._lock, conn._pg.cursor() as cur:
            return _pg_identity(cur)
    except Exception:  # noqa: BLE001 - no facts kept, the store is read as before
        return None


_PG_IDENTITY_SQL = (
    "SELECT (SELECT system_identifier FROM pg_control_system()), current_database(), "
    "ontology.sq_data_version(), (SELECT value ->> 'content_digest' FROM ontology.load_state "
    "WHERE name = 'generation')")


def _pg_identity(cur: Any, version: Any = None) -> tuple[str, dict[str, Any]] | None:
    """``_pg_store_identity`` read on a psycopg cursor; ``version``: that data version in
    place of the one Postgres holds now (the facts a layer was applied over)."""
    code = _facts_code_digest()
    if code is None:
        return None
    cur.execute(_PG_IDENTITY_SQL)
    system, database, now, digest = cur.fetchone()
    name = hashlib.sha256(f"{system}/{database}".encode()).hexdigest()[:24]  # guard-ok: fixed-length derived identifier, not content
    folder = Path(os.environ.get("PLX_PG_FACTS_DIR")
                  or Path.home() / ".cache" / "plx" / "pg-facts")
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    marker = folder / f"pg-{name}"
    if not marker.exists():
        marker.touch(mode=0o600)
    return str(marker), {"postgres": name,
                         "data_version": str(now if version is None else version),
                         "generation": digest, "code": code}


_PG_FAST_MIN_EVENTS = 5000
_PG_FAST_MIN_SLICE_ROWS = 5000
_PG_EVENT_TYPES_TTL_S = 300.0
_PG_SLICE_TTL_S = 300.0
_PG_C_COLLATIONS = frozenset({"C", "C.UTF-8", "POSIX"})


class _SingleFlightEntry:
    __slots__ = ("event", "value", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.value: Any = None
        self.error: BaseException | None = None


class _ProcessFactsCache:
    """Process-wide single-flight + bounded version-keyed cache for schema/slice metadata.

    Coalesces concurrent cold reads across worker threads (preventing identical Postgres
    scans from stampeding) and caches large-store results by ``(store_id, data_version,
    total_changes, ...)`` up to ``ttl`` seconds."""

    def __init__(self, max_entries: int = 512) -> None:
        self._lock = threading.Lock()
        self._entries: dict[Any, tuple[float, Any]] = {}
        self._inflight: dict[Any, _SingleFlightEntry] = {}
        self._max_entries = max_entries

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def get_or_compute(
        self,
        key: Any,
        compute: Callable[[], Any],
        *,
        ttl: float,
        copy_value: Callable[[Any], Any] | None = None,
    ) -> Any:
        while True:
            now = time.monotonic()
            with self._lock:
                if ttl > 0:
                    hit = self._entries.get(key)
                    if hit is not None:
                        stored_at, val = hit
                        if now - stored_at < ttl:
                            self._entries[key] = self._entries.pop(key)
                            return copy_value(val) if copy_value is not None else val
                        self._entries.pop(key, None)
                flight = self._inflight.get(key)
                if flight is None:
                    flight = _SingleFlightEntry()
                    self._inflight[key] = flight
                    leader = True
                else:
                    leader = False
            if not leader:
                flight.event.wait()
                if flight.error is not None:
                    raise flight.error
                return copy_value(flight.value) if copy_value is not None else flight.value
            try:
                val = compute()
            except BaseException as exc:
                with self._lock:
                    self._inflight.pop(key, None)
                    flight.error = exc
                    flight.event.set()
                raise
            with self._lock:
                self._inflight.pop(key, None)
                if ttl > 0:
                    self._entries[key] = (time.monotonic(), val)
                    while len(self._entries) > self._max_entries:
                        self._entries.pop(next(iter(self._entries)))
                flight.value = val
                flight.event.set()
            return copy_value(val) if copy_value is not None else val


_PG_FACTS_CACHE = _ProcessFactsCache(max_entries=512)


def _pg_conn_key(conn: Any) -> Any:
    """Stable identifier for a Postgres connection's database target (isolates test DBs)."""
    dsn = getattr(conn, "dsn", None)
    if dsn:
        return dsn
    return id(conn)


def _pg_table_has_at_least(conn: Any, table: str, offset: int) -> bool:
    """Cheap O(offset) check whether ``table`` exceeds ``offset`` rows (0.3-1 ms)."""
    try:
        return conn.execute(f"SELECT 1 FROM {table} OFFSET {int(offset)} LIMIT 1").fetchone() is not None
    except Exception:
        return False


def _copy_event_type_maps(pair: tuple[dict[str, set[str]], dict[str, set[str]]]
                          ) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    by_object, by_event = pair
    return (
        {k: set(v) for k, v in by_object.items()},
        {k: set(v) for k, v in by_event.items()},
    )


def _copy_slices(slices: Mapping[str, tuple[dict[str, str], dict[str, str] | None]]
                 ) -> dict[str, tuple[dict[str, str], dict[str, str] | None]]:
    return {
        name: (dict(marks), None if handles is None else dict(handles))
        for name, (marks, handles) in slices.items()
    }


@lru_cache(maxsize=1)
def _facts_code_digest() -> str | None:
    """A digest of what decides the kept facts: their SQL, the gated schemes and caps, and
    the source of every function that reads or shapes them; None when that source cannot
    be read (no facts are kept then)."""
    import inspect
    parts = [FACTS_FORMAT, json.dumps(_SLICE_ROWS, sort_keys=True), _GATED_SQL, _CELL_SPAN_SQL,
             _OPEN, str(HOP_SCAN_CAP), json.dumps(sorted(GATED_SCHEMES))]
    try:
        from operating.pg import ontology_reader as pg_reader
        parts += [pg_reader.LINK_SLICE_SQL, pg_reader.LINK_ODD_SQL, pg_reader.LINK_ODD_ROWS_SQL,
                  pg_reader.CELL_SPAN_SQL, str(pg_reader.CELL_RUNS), pg_reader.CHUNK_SPAN_SQL,
                  inspect.getsource(pg_reader.PgStoreReader.slice_rows)]
    except ImportError:   # no psycopg: no Postgres reader to read the link slice
        pass
    try:
        parts += [inspect.getsource(item) for item in (
            _store_time, _parse_time, _gated, _gated_text, _json_list, _grouped,
            TraverseTools._audience_keys, TraverseTools._audiences,
            TraverseTools._event_type_maps, TraverseTools._slices, TraverseTools.cell_span,
            TraverseTools.chunk_span, _encode_facts, _decode_facts, StoreReader.audience_keys)]
    except (OSError, TypeError):
        return None
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()


def _fact_name(key: Any) -> str | None:
    if key in ("audience_keys", "audiences", "event_types"):
        return key
    if isinstance(key, tuple) and len(key) == 2 and key[0] in ("slices", *SPAN_FACTS):
        return f"{key[0]}.{key[1]}"
    return None


def _encode_facts(facts: Mapping[Any, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in facts.items():
        name = _fact_name(key)
        if name is None:
            continue
        if name == "audience_keys":
            out[name] = list(value)
        elif name == "audiences":
            out[name] = {k: list(v) for k, v in value.items()}
        elif name == "event_types":
            out[name] = [{k: sorted(v) for k, v in part.items()} for part in value]
        elif name.startswith("slices."):
            out[name] = {k: [marks, handles] for k, (marks, handles) in value.items()}
        else:
            out[name] = None if value is None else [list(run) for run in value]
    return out


def _strings(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def _ends(value: Any) -> bool:
    return isinstance(value, dict) and all(isinstance(v, str) for v in value.values())


def _decode_facts(encoded: Any) -> dict[Any, Any] | None:
    """The facts of ``_encode_facts`` in the shapes the readers build; None when any of
    them is not that shape."""
    if not isinstance(encoded, dict):
        return None
    out: dict[Any, Any] = {}
    for name, value in encoded.items():
        if name == "audience_keys" and _strings(value):
            out[name] = tuple(value)
        elif name == "audiences" and isinstance(value, dict) \
                and all(_strings(v) for v in value.values()):
            out[name] = {k: tuple(v) for k, v in value.items()}
        elif name == "event_types" and isinstance(value, list) and len(value) == 2 \
                and all(isinstance(p, dict) and all(_strings(v) for v in p.values())
                        for p in value):
            out[name] = tuple({k: set(v) for k, v in part.items()} for part in value)
        elif name.startswith("slices.") and name[len("slices."):] in _SLICE_ROWS \
                and isinstance(value, dict) and all(
                    isinstance(v, list) and len(v) == 2 and _ends(v[0])
                    and (v[1] is None or _ends(v[1])) for v in value.values()):
            out[("slices", name[len("slices."):])] = {k: (v[0], v[1]) for k, v in value.items()}
        elif name.startswith("cell_span.") and (value is None or (
                isinstance(value, list) and value and all(
                    isinstance(run, list) and len(run) == 2 and all(
                        isinstance(v, int) and not isinstance(v, bool) for v in run)
                    for run in value))):
            out[("cell_span", name[len("cell_span."):])] = None if value is None \
                else tuple((int(a), int(b)) for a, b in value)
        elif name.startswith("chunk_span.") and (value is None or (
                isinstance(value, list) and all(
                    isinstance(run, list) and len(run) == 2 and all(
                        isinstance(v, int) and not isinstance(v, bool) for v in run)
                    for run in value))):
            # ``chunk_span``: an empty list is a family holding no chunk, None not known
            out[("chunk_span", name[len("chunk_span."):])] = None if value is None \
                else tuple((int(a), int(b)) for a, b in value)
        else:
            return None
    return out


def _load_facts(store: str, identity: Mapping[str, Any]) -> dict[Any, Any] | None:
    """The facts kept for ``store`` with this ``identity`` (a fresh dict each call: a
    reader adds facts to it), decoded once per process per identity: every reader's host
    in a serving process opens the same generation and the same delta layers. The last
    ``_LOADED_KEPT`` store files are held (the served generation and its layers: keeping
    one alone made a generation and a layer evict each other on every call), and of each
    store file only its two newest identities (hosts on either side of a layer switch):
    the kept file beside a store holds one identity, so an older one can never be read
    again, and over Postgres every delta layer moves the identity every few minutes
    (eight dead versions of ~20 MB facts each were held)."""
    key = (store, json.dumps(dict(identity), sort_keys=True))
    with _LOADED_LOCK:
        held = _LOADED.pop(key, None)
        if held is not None:
            _LOADED[key] = held   # most recently used last
    if held is None:
        held = _read_facts(store, identity)
        if held is not None:
            with _LOADED_LOCK:
                # the newest two of a store (a layer switch: a host on each side)
                for older in [k for k in _LOADED if k[0] == store and k != key][:-1]:
                    del _LOADED[older]
                _LOADED[key] = held
                while len(_LOADED) > _LOADED_KEPT:
                    _LOADED.pop(next(iter(_LOADED)))
    return None if held is None else dict(held)


_LOADED: dict[tuple[str, str], dict[Any, Any]] = {}
_LOADED_LOCK = threading.Lock()
_LOADED_KEPT = 8


def kept_audience_keys(store: "StoreReader") -> bool:
    """Remember ``store``'s audience keys from the facts kept beside its file (``prime``),
    when they were read from this very file by this code, so a reader's host never scans
    every object for them; False (nothing remembered) otherwise."""
    try:
        with store.lock:
            kept = _store_identity(store.conn)
            facts = _load_facts(*kept) if kept is not None else None
            if not facts or not isinstance(facts.get("audience_keys"), (list, tuple)):
                return False
            store.remember_audience_keys(facts["audience_keys"])
            return True
    except sqlite3.Error:
        return False


def _read_facts(store: str, identity: Mapping[str, Any]) -> dict[Any, Any] | None:
    try:
        path = facts_path(store)
        if path.stat().st_size > FACTS_MAX_BYTES:
            return None
        kept = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(kept, dict) or kept.get("format") != FACTS_FORMAT \
            or kept.get("store") != dict(identity):
        return None
    return _decode_facts(kept.get("facts"))


def _save_facts(store: str, identity: Mapping[str, Any], facts: Mapping[Any, Any]) -> None:
    """Keep ``facts`` beside the store file, written whole or not at all (owner-only, a
    temporary file renamed over it); a directory this process may not write keeps
    nothing, and the next process reads the store again."""
    try:
        path = facts_path(store)
    except OSError:
        return
    # the layer mark is this reader's note of the load state its facts were read under
    # (``_carried``), not a fact: a kept file holds the facts only
    facts = {key: value for key, value in facts.items() if key != _LAYER_MARK}
    text = json.dumps({"format": FACTS_FORMAT, "store": dict(identity),
                       "facts": _encode_facts(facts)}, sort_keys=True)
    if len(text) > FACTS_MAX_BYTES:
        return
    # the writer's pid in the name: a facts process stopped mid-write has its own removed
    # (``_keep_pg_facts_apart``)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        return
    _prune_facts(path.parent)


def _fact_keys(cell_families: Sequence[str]) -> list[Any]:
    """The keys of every fact ``TraverseTools.prime`` reads, in its order."""
    return ["audience_keys", "audiences", "event_types",
            *(("slices", kind) for kind in _SLICE_ROWS),
            *((kind, family) for family in cell_families for kind in SPAN_FACTS)]


def _read_fact(store: str, key: Any) -> Any:
    """One store fact of ``prime`` read by its own reader over ``store`` (read-only): the
    same ``TraverseTools`` method ``prime`` calls, so the same value."""
    from operating import ontology_tools

    conn = sqlite3.connect(f"file:{store}?mode=ro", uri=True, check_same_thread=False)
    try:
        tools = ontology_tools.OntologyTools(ontology_tools.StoreReader(conn),
                                             ontology_tools.ReadPolicy(tenant="plx",
                                                                       audiences={}))
        traverse = TraverseTools(tools)
        if key == "audience_keys":
            return traverse._audience_keys()
        if key == "audiences":
            return traverse._audiences()
        if key == "event_types":
            return traverse._event_type_maps()
        if key[0] == "slices":
            return traverse._slices(key[1])
        if key[0] == "chunk_span":
            return traverse.chunk_span(key[1])
        return traverse.cell_span(key[1])
    finally:
        conn.close()


# A slice read in key ranges (``prime_store_facts``): each kind's rows by the key that
# leads its table's primary key; the slices of the ranges merge into the whole one's (each
# end is a maximum, over rows that partition the table).
_SLICE_KEYS = {"object": "ov.object_id", "link": "link_id", "event": "event_id"}
# The type name column of each kind's rows (``_SLICE_ROWS``): read by its type index.
_SLICE_NAMES = {"object": "o.object_type", "link": "link_type", "event": "event_type"}
_SLICE_KEY_SOURCES = {"object": ("object_versions", "object_id"),
                      "link": ("link_rows", "link_id"), "event": ("events", "event_id")}
SLICE_RANGES_PER_WORKER = 3


def _slice_bounds(store: str, kind: str, pieces: int) -> list[Any]:
    """[None, k1, ..., None]: keys cutting ``kind``'s rows into about ``pieces`` ranges."""
    table, column = _SLICE_KEY_SOURCES[kind]
    conn = sqlite3.connect(f"file:{store}?mode=ro", uri=True)
    try:
        total = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        every = max(1, -(-total // max(1, pieces)))
        found = conn.execute(
            f"SELECT k FROM (SELECT {column} AS k, row_number() OVER (ORDER BY {column}) AS n "
            f"FROM {table}) WHERE (n - 1) % ? = 0 AND n > 1 ORDER BY k", (every,)).fetchall()
    finally:
        conn.close()
    keys = sorted({row[0] for row in found})
    return [None, *keys, None]


def _read_slice_part(store: str, kind: str, low: Any, high: Any
                     ) -> dict[str, tuple[dict[str, str], dict[str, str]]]:
    """``TraverseTools._slices(kind)``'s read of the rows whose key is in [``low``,
    ``high``) (None: unbounded), before its handle cap: name -> ({markings: last end},
    {gated handle: last end})."""
    from operating import ontology_tools

    conn = sqlite3.connect(f"file:{store}?mode=ro", uri=True, check_same_thread=False)
    try:
        tools = ontology_tools.OntologyTools(ontology_tools.StoreReader(conn),
                                             ontology_tools.ReadPolicy(tenant="plx",
                                                                       audiences={}))
        TraverseTools(tools)   # its SQL functions (plx_l9_time, plx_l9_gated) on ``conn``
        where, args = [], []
        if low is not None:
            where.append(f"{_SLICE_KEYS[kind]} >= ?")
            args.append(low)
        if high is not None:
            where.append(f"{_SLICE_KEYS[kind]} < ?")
            args.append(high)
        rows = _SLICE_ROWS[kind] + (f" WHERE {' AND '.join(where)}" if where else "")
        out: dict[str, tuple[dict[str, str], dict[str, str]]] = {}
        for name, markings, gated, until in conn.execute(
                f"SELECT name, markings, {_GATED_SQL}, MAX(CASE WHEN "
                f"superseded_at IS NULL OR plx_l9_time(superseded_at) IS NULL THEN "
                f"'{_OPEN}' ELSE plx_l9_time(superseded_at) END) "
                f"FROM ({rows}) GROUP BY 1, 2, 3", args):
            kept_marks, kept_handles = out.setdefault(name, ({}, {}))
            kept_marks[markings] = max(until, kept_marks.get(markings, until))
            for handle in json.loads(gated) if gated else ():
                kept_handles[handle] = max(until, kept_handles.get(handle, until))
        return out
    finally:
        conn.close()


# The key of a Postgres store state's load mark among its facts (``_pg_layer_mark``).
_LAYER_MARK = ("layer_mark",)

# Slice facts of an earlier store state (``TraverseTools._slices_or_stale``).
_STALE_SLICE_KEYS = (("slices",), ("slice_of",))


def _slice_facts(facts: Mapping[Any, Any]) -> dict[Any, Any]:
    return {key: value for key, value in facts.items()
            if isinstance(key, tuple) and key[:1] in _STALE_SLICE_KEYS}  # guard-ok: tuple-prefix shape test, not content


def _stash_stale(store: Any, facts: Mapping[Any, Any]) -> None:
    """Hold the slice facts of the store state a reader leaves (a data change) beside it,
    over those of earlier states it held: a decision taken on them is kept only when it is
    the weaker one (``TraverseTools._slices_or_stale``)."""
    kept = _slice_facts(facts)
    if not kept:
        return
    try:
        store.stale_slices = {**(getattr(store, "stale_slices", None) or {}), **kept}
    except AttributeError:
        pass


def _stale_slice(source: Mapping[Any, Any], kind: str, name: str
                 ) -> tuple[dict[str, str], dict[str, str] | None] | None:
    """The type ``name``'s slice in earlier slice facts; None when they do not hold it."""
    one = source.get(("slice_of", kind, name))
    if isinstance(one, Mapping) and name in one:
        return one[name]
    whole = source.get(("slices", kind))
    if isinstance(whole, Mapping):
        return whole.get(name)
    return None


def _fold_expected(conn: Any, marker: str | Path) -> bool:
    """Whether the facts kept beside ``marker`` can be folded to the data version ``conn``
    sees (``catch_up_pg_facts``' test, read without the facts): kept by this fact code
    for the same generation, and nothing but delta layers written to the load state
    since. True when that cannot be read (the wait stays as it was)."""
    identity = _stale_kept(marker)[0]
    if identity is None:
        return True
    try:
        kept = _store_identity(conn)
        version = int(identity.get("data_version"))
        changed = _pg_changed_since(conn, version)
    except Exception:   # noqa: BLE001 - unknown: wait as before
        return True
    if kept is None or changed is None:
        return True
    now = kept[1]
    if any(identity.get(k) != now.get(k) for k in ("postgres", "generation", "code")):
        return False
    return all(name == "delta_layers" or name.startswith("delta:") for name in changed)


_STALE_KEPT: dict[tuple[str, int, int], tuple[dict[str, Any] | None, dict[Any, Any]]] = {}
_STALE_KEPT_LOCK = threading.Lock()


def _stale_kept_slices(marker: str | Path) -> dict[Any, Any]:
    """The slice facts kept beside ``marker`` (one database) for whatever data version
    they were read under, by this fact code."""
    return _stale_kept(marker)[1]


def _stale_kept(marker: str | Path) -> tuple[dict[str, Any] | None, dict[Any, Any]]:
    """(the identity, the slice facts) kept beside ``marker`` whatever data version they
    were read under, by this fact code; decoded once per kept file per process."""
    try:
        path = facts_path(marker)
        stat = path.stat()
    except OSError:
        return None, {}
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    with _STALE_KEPT_LOCK:
        held = _STALE_KEPT.get(key)
    if held is not None:
        return held
    out: tuple[dict[str, Any] | None, dict[Any, Any]] = (None, {})
    if stat.st_size <= FACTS_MAX_BYTES:
        try:
            kept = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            kept = None
        store = kept.get("store") if isinstance(kept, dict) \
            and kept.get("format") == FACTS_FORMAT else None
        if isinstance(store, dict) and store.get("code") == _facts_code_digest():
            facts = _decode_facts(kept.get("facts"))
            out = (dict(store), _slice_facts(facts) if isinstance(facts, dict) else {})
    with _STALE_KEPT_LOCK:
        if len(_STALE_KEPT) >= 4:   # a few databases (tests), the newest file of each
            _STALE_KEPT.pop(next(iter(_STALE_KEPT)))
        for older in [k for k in _STALE_KEPT if k[0] == key[0]]:
            del _STALE_KEPT[older]
        _STALE_KEPT[key] = out
    return out
# The links with an odd evidence slot text of a Postgres store state (``link_odd``).
_LINK_ODD = ("link_odd",)


def _data_version(store: Any, conn: Any) -> Any:
    """The store's data version, once per tool call (``StoreReader.data_version``)."""
    version = getattr(store, "data_version", None)
    return version() if version is not None else \
        conn.execute("PRAGMA data_version").fetchone()[0]


def _pg_layer_mark(conn: Any) -> dict[str, Any] | None:
    """What the Postgres ontology has loaded: its generation's content digest, the delta
    layers applied over it in order, and how many objects each replaced
    (``ontology.load_state``, as ``ontology_delta.apply_layer`` writes it). None when it
    cannot be read."""
    raw, lock = getattr(conn, "_pg", None), getattr(conn, "_lock", None)
    if raw is None or lock is None:
        return None
    try:
        with lock, raw.cursor() as cur:
            cur.execute("SELECT name, value FROM ontology.load_state WHERE name = "
                        "'generation' OR name = 'delta_layers' OR name LIKE 'delta:%%'")
            rows = {name: value for name, value in cur.fetchall()}
            # a migration (a schema or a step migration) rewrites rows across whole
            # bindings or link-id prefixes, and a step migration writes no load state:
            # its record and the served digests are part of the mark
            cur.execute("SELECT key, value FROM ontology.store_meta WHERE key IN "
                        "('schema_digest', 'steps_digest') ORDER BY key")
            served = tuple(tuple(row) for row in cur.fetchall())
            cur.execute("SELECT to_regclass('ontology.schema_migrations') IS NOT NULL")
            applied: tuple = (None, None)
            if cur.fetchall()[0][0]:
                cur.execute("SELECT count(*), max(applied_at)::text "
                            "FROM ontology.schema_migrations")
                applied = tuple(cur.fetchall()[0])
    except Exception:   # noqa: BLE001 - no mark: nothing is carried over
        return None
    rows = {name: json.loads(value) if isinstance(value, str) else value
            for name, value in rows.items()}
    generation = rows.get("generation")
    digest = generation.get("content_digest") if isinstance(generation, Mapping) else None
    layers = rows.get("delta_layers") or []
    if not isinstance(digest, str) or not isinstance(layers, list) \
            or not all(isinstance(layer, str) for layer in layers):
        return None
    owned = {name[6:]: (value or {}).get("owned") for name, value in rows.items()
             if name.startswith("delta:") and isinstance(value, Mapping)}
    return {"digest": digest, "layers": tuple(layers), "owned": owned,
            "migrations": (served, applied)}


def _pg_changed_since(conn: Any, version: Any) -> set[str] | None:
    """The load-state rows written after the store state ``version``
    (``ontology.sq_data_version``: milliseconds of the latest write); None when unread."""
    raw, lock = getattr(conn, "_pg", None), getattr(conn, "_lock", None)
    if raw is None or lock is None or not isinstance(version, int):
        return None
    with lock, raw.cursor() as cur:
        cur.execute("SELECT name FROM ontology.load_state WHERE "
                    "(extract(epoch FROM updated_at) * 1000)::bigint > %s", (version,))
        return {row[0] for row in cur.fetchall()}


def _pg_owned(conn: Any, layers: Sequence[str], mark: Mapping[str, Any]
              ) -> list[str] | None:
    """The objects these delta layers replaced (``ontology.applied_owned``); None unless
    every layer's recorded objects are exactly as many as its load state says."""
    raw, lock = getattr(conn, "_pg", None), getattr(conn, "_lock", None)
    if raw is None or lock is None:
        return None
    out: list[str] = []
    with lock, raw.cursor() as cur:
        for layer in layers:
            cur.execute("SELECT object_id FROM ontology.applied_owned WHERE layer = %s",
                        (layer,))
            found = [row[0] for row in cur.fetchall()]
            if len(set(found)) != mark["owned"].get(layer):
                return None
            out.extend(found)
    return sorted(set(out))


def _layer_change(before: Mapping[str, Any], after: Mapping[str, Any],
                  changed: set[str] | None) -> list[str] | None:
    """The delta layers applied between two load marks (``_pg_layer_mark``), when they
    are all that changed: the same generation, no migration applied (the same migration
    record and served schema and step digests), the earlier layers in the same order
    ahead of the new ones, each new layer's replaced-object count recorded, and no load
    state written since but the layer list and the layers' own entries. None for any
    other change (nothing can be carried over it)."""
    if changed is None or before.get("digest") != after.get("digest") \
            or "migrations" not in before or before["migrations"] != after.get("migrations"):
        return None
    old, new = tuple(before.get("layers") or ()), tuple(after.get("layers") or ())
    if new[:len(old)] != old:
        return None
    added = list(new[len(old):])
    allowed = {"delta_layers", *(f"delta:{layer}" for layer in new)}
    if not changed <= allowed:
        return None
    if any(not isinstance(after.get("owned", {}).get(layer), int) for layer in added):
        return None
    return added


def _patched_slices(kept: Mapping[str, tuple[dict[str, str], dict[str, str] | None]],
                    patch: Mapping[str, tuple[dict[str, str], dict[str, str] | None]],
                    name: str | None) -> dict[str, tuple[dict[str, str], dict[str, str] | None]]:
    """Slice facts (``_slices``) with the facts of more rows added (``name``: of that type
    alone): each marking and item-gated handle keeps its latest end, and a type's handles
    are None once either side is or past ``HOP_SCAN_CAP`` open ones."""
    out = {key: (dict(marks), None if handles is None else dict(handles))
           for key, (marks, handles) in kept.items()}
    for found, (marks, handles) in patch.items():
        if name is not None and found != name:
            continue
        kept_marks, kept_handles = out.setdefault(found, ({}, {}))
        for markings, until in marks.items():
            kept_marks[markings] = max(until, kept_marks.get(markings, until))
        if kept_handles is None or handles is None:
            out[found] = (kept_marks, None)
            continue
        for handle, until in handles.items():
            kept_handles[handle] = max(until, kept_handles.get(handle, until))
        if sum(until == _OPEN for until in kept_handles.values()) > HOP_SCAN_CAP:
            out[found] = (kept_marks, None)
    return out


def _merged_slices(parts: Iterable[Mapping[str, tuple[dict[str, str], dict[str, str]]]]
                   ) -> dict[str, tuple[dict[str, str], dict[str, str] | None]]:
    """The slices of a kind from those of its key ranges (``_read_slice_part``), with
    ``_slices``' handle cap."""
    out: dict[str, tuple[dict[str, str], dict[str, str]]] = {}
    for part in parts:
        for name, (marks, handles) in part.items():
            kept_marks, kept_handles = out.setdefault(name, ({}, {}))
            for markings, until in marks.items():
                kept_marks[markings] = max(until, kept_marks.get(markings, until))
            for handle, until in handles.items():
                kept_handles[handle] = max(until, kept_handles.get(handle, until))
    return {name: (kept_marks, None if sum(until == _OPEN for until in
                                           kept_handles.values()) > HOP_SCAN_CAP
                   else kept_handles)
            for name, (kept_marks, kept_handles) in out.items()}


def prime_store_facts(store: str | Path, cell_families: Sequence[str] = (), *,
                      workers: int = 1, also: Iterable[str | Path] = ()) -> bool:
    """Read the facts ``TraverseTools.prime`` reads of the store file ``store`` and keep
    them beside it (``facts_path``), each fact read by its own process when ``workers`` is
    above one (every fact is one scan of a table; read side by side they take the longest
    one's time, not the sum): the same values as ``prime``, kept under the same identity.
    ``also``: other paths of the same file (hard links, as the served path of a
    generation) whose directories keep the facts too. False, keeping nothing, when the
    store has a format problem, cannot be identified or a read fails."""
    from operating import ontology_tools

    store = str(store)
    conn = sqlite3.connect(f"file:{store}?mode=ro", uri=True, check_same_thread=False)
    try:
        if ontology_tools.StoreReader(conn).format_problem() is not None:
            return False
        kept = _store_identity(conn)
    except sqlite3.Error:
        return False
    finally:
        conn.close()
    if kept is None:
        return False
    keys = _fact_keys(cell_families)
    with _facts_lock(kept[0]):
        # one read per store file across processes: every host that opens a new layer
        # (and the delta cycle that published it) asks at once; the first reads, the
        # others find its facts kept when they get the lock
        held = _read_facts(*kept)
        if held is not None and set(keys) <= set(held):
            for other in also:
                share_facts(kept[0], other)
            return True
        return _prime_store_facts(store, kept, keys, workers=workers, also=also)


# How long a process waits for another's read of the same store's facts before it reads
# them whole itself (a stuck holder never stalls every host that opens the layer).
FACTS_LOCK_WAIT_SECONDS = 600.0


@contextmanager
def _facts_lock(store: str, *, wait: float | None = None) -> Iterator[None]:
    """An exclusive lock on reading ``store``'s facts, shared by every process (a lock file
    beside the kept facts); a directory this process may not write locks nothing. After
    ``wait`` seconds (``FACTS_LOCK_WAIT_SECONDS``) without the lock it yields anyway: the
    caller then reads the whole set itself, never a part of one."""
    import fcntl
    import time
    limit = FACTS_LOCK_WAIT_SECONDS if wait is None else wait
    try:
        lock = facts_path(store).with_suffix(".lock")
        fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        yield
        return
    try:
        end = time.monotonic() + limit
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= end:
                    break
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def _prime_store_facts(store: str, kept: tuple[str, Mapping[str, Any]], keys: list[Any], *,
                       workers: int, also: Iterable[str | Path]) -> bool:
    try:
        if workers > 1:
            import concurrent.futures as futures
            import multiprocessing

            from ontology.store import main_not_imported
            # Every slice in key ranges (each kind's bounds read by a worker), the other
            # facts whole beside them.
            pieces = workers * SLICE_RANGES_PER_WORKER
            with main_not_imported(), futures.ProcessPoolExecutor(
                    max_workers=workers,
                    mp_context=multiprocessing.get_context("spawn"),
                    **parent_watch.pool_init()) as pool:
                ranges = {kind: pool.submit(_slice_bounds, store, kind, pieces)
                          for kind in _SLICE_ROWS}
                whole = {key: pool.submit(_read_fact, store, key) for key in keys
                         if not (isinstance(key, tuple) and key[0] == "slices")}
                split = {kind: [pool.submit(_read_slice_part, store, kind, low, high)
                                for low, high in zip(bounds, bounds[1:])]
                         for kind, held in ranges.items() for bounds in [held.result()]}
                values = [_merged_slices(f.result() for f in split[key[1]])
                          if isinstance(key, tuple) and key[0] == "slices"
                          else whole[key].result() for key in keys]
        else:
            values = [_read_fact(store, key) for key in keys]
    except sqlite3.Error:
        return False
    facts = dict(zip(keys, values))
    path, identity = kept
    _save_facts(path, identity, facts)
    for other in also:
        share_facts(path, other)
    return True


# Below this store size the facts are read at once (a minute's scan only above it).
LAZY_MIN_BYTES = 256 * 1024 * 1024
# How long a call waits for facts read in the background (``prime_lazily``) before it
# reads the one it needs itself.
BACKGROUND_WAIT_SECONDS = 1800
# How long a call on Postgres waits for the facts being kept for its version (a fold over
# the layers since: seconds) before it reads the ones it needs itself. A fold that is not
# done by then is a whole read (a load state written that is no layer's): on 2026-11-13
# every customer margin Ask waited the whole 30 s twice, then read its slices anyway.
PG_REQUEST_WAIT_SECONDS = 8


def _pg_request_wait(marker: str | Path, *, deadline: bool = False, conn: Any = None) -> float:
    """How long a Postgres call waits for its version's facts: ``PG_REQUEST_WAIT_SECONDS``
    when facts of an earlier version are kept for this database (the background folds
    them over the layers since: seconds), else none: with nothing kept the background
    reads them in full (half an hour and more), so the wait only delayed the call that
    reads its own slices after it (an Ask's first call paid 30 s on every new host
    process, 2026-11-13). ``deadline``: at most the time left before the thread's SQL
    deadline (a briefing's 4 s involvement checks each waited the whole 30 s)."""
    try:
        wait = PG_REQUEST_WAIT_SECONDS if facts_path(marker).exists() else 0.0
    except OSError:
        wait = PG_REQUEST_WAIT_SECONDS
    if wait and conn is not None and not _fold_expected(conn, marker):
        # facts kept for an earlier version that no fold carries to this one (a load, a
        # migration or any load state written that is no layer's): the background reads
        # them whole, so the wait only delayed the call (8 s of each customer margin
        # call after the 11-13 in-place changes)
        wait = 0.0
    if deadline:   # ``deadline``: never past the thread's SQL deadline (``sql_deadline``)
        from .call_limits import seconds_left
        left = seconds_left()
        if left is not None:
            wait = max(0.0, min(wait, left))
    return wait


_BACKGROUND: dict[str, threading.Event] = {}
_BACKGROUND_LOCK = threading.Lock()


def _background_prime(kept: tuple[str, Mapping[str, Any]], cell_families: Sequence[str],
                      read: Callable[[Sequence[str]], None] | None = None
                      ) -> threading.Event:
    """The event set once the facts of the store file ``kept`` names (path, identity) are
    read and kept by a background thread (started once per file per process): each fact
    read by its own worker process (``PLX_FACTS_WORKERS``, default half the CPUs)."""
    path, identity = kept
    name = json.dumps([path, dict(identity), sorted(cell_families)], sort_keys=True)
    with _BACKGROUND_LOCK:
        done = _BACKGROUND.get(name)
        if done is not None:
            return done
        done = _BACKGROUND[name] = threading.Event()
    try:
        workers = int(os.environ.get("PLX_FACTS_WORKERS") or 0)
    except ValueError:
        workers = 0
    workers = workers if workers > 0 else max(1, (os.cpu_count() or 2) // 2)

    def run() -> None:
        try:
            if read is not None:
                read(cell_families)
            else:
                prime_store_facts(path, cell_families, workers=workers)
        except Exception:  # noqa: BLE001 - a failed read leaves each call to read its own
            pass
        finally:
            done.set()
    threading.Thread(target=run, name="plx-store-facts", daemon=True).start()
    return done


# ---------------------------------------------------------------- Postgres kept facts
# A fact read on Postgres is one statement over a whole table (the link slice reads 25M
# links through their text function): past a reader's statement limit, which ended it on
# the real ontology, so a prime never kept them. Off the request path it gets an hour.
FACTS_STATEMENT_TIMEOUT_MS = 3_600_000
# The temporary file space each statement of a facts read may write (``temp_file_limit``,
# ``PLX_FACTS_TEMP_LIMIT`` to change it): side by side over ``_facts_workers`` sessions a
# read without it spilled its sorts and hashes to many gigabytes and filled the database's
# disk (2026-11-12). Past it the statement fails and nothing is kept; the disk stays.
FACTS_TEMP_LIMIT = "1GB"


def _facts_temp_limit() -> str:
    value = (os.environ.get("PLX_FACTS_TEMP_LIMIT") or "").strip()
    return value if re.fullmatch(r"[0-9]{1,9}(kB|MB|GB)", value) else FACTS_TEMP_LIMIT
# Postgres keeps no file to keep facts beside, and every delta layer moves its data version
# (``_pg_store_identity``): read again in full, the facts are a scan of every object,
# version, link and event (minutes on 15M objects). The delta follower keeps them instead:
# a layer's facts are folded into the facts of the version it was applied over
# (``fold_layer_facts``), and a version with none kept (a load, a migration, a fold that
# could not tell what else changed) is read in full by the follower (``prime_pg_facts``),
# never by a request.


def _merged_facts(old: Mapping[Any, Any], new: Mapping[Any, Any]) -> dict[Any, Any] | None:
    """``old`` widened by ``new`` (a layer's facts): every audience key, type, marking,
    gated handle and value-cell span of either, each end the later one. A row a layer
    replaced keeps what it gave: the facts only ever hold more than the rows (a slice
    trimmed, an absence not claimed, a span searched wider), never less. None when
    ``new`` lacks a fact ``old`` holds."""
    out: dict[Any, Any] = {}
    for key, value in old.items():
        if key not in new:
            return None
        more = new[key]
        if key == "audience_keys":
            out[key] = tuple(sorted(set(value) | set(more)))
        elif key == "audiences":
            out[key] = {name: tuple(sorted(set(value.get(name, ())) | set(more.get(name, ()))))
                        for name in sorted(set(value) | set(more))}
        elif key == "event_types":
            out[key] = tuple({name: set(part.get(name, ())) | set(extra.get(name, ()))
                              for name in set(part) | set(extra)}
                             for part, extra in zip(value, more))
        elif isinstance(key, tuple) and key[0] == "slices":
            merged: dict[str, Any] = {}
            for name in set(value) | set(more):
                marks_a, handles_a = value.get(name, ({}, {}))
                marks_b, handles_b = more.get(name, ({}, {}))
                marks = {m: max(u, marks_b.get(m, u)) for m, u in marks_a.items()}
                marks.update({m: u for m, u in marks_b.items() if m not in marks})
                if handles_a is None or handles_b is None:
                    handles = None
                else:
                    handles = {h: max(u, handles_b.get(h, u)) for h, u in handles_a.items()}
                    handles.update({h: u for h, u in handles_b.items() if h not in handles})
                    if sum(u == _OPEN for u in handles.values()) > HOP_SCAN_CAP:
                        handles = None
                merged[name] = (marks, handles)
            out[key] = merged
        elif isinstance(key, tuple) and key[0] == "cell_span":
            # every run of either, joined: a cell in a run of the version before or of
            # the layer stays in one (``merge_runs`` only widens past its cap)
            from operating.pg.ontology_reader import merge_runs
            runs = [run for part in (value, more) if part is not None for run in part]
            out[key] = merge_runs(runs) if runs else None
        elif isinstance(key, tuple) and key[0] == "chunk_span":
            # the family's runs read whole by the fold (``_layer_spans``: the version
            # before had them not known) are the new version's; else not known on either
            # side stays not known (every match read); else every run of either joined,
            # as the cells'
            from operating.pg.ontology_reader import merge_runs
            out[key] = tuple(more) if isinstance(more, _WholeRuns) \
                else None if value is None or more is None \
                else merge_runs([*value, *more])
        else:
            return None
    return out


def _layer_facts(layer: str | Path, families: Sequence[str],
                 spans: Mapping[Any, tuple[tuple[int, int], ...] | None]) -> dict[Any, Any]:
    """The facts ``prime`` reads, over the rows of the delta layer store ``layer`` (its
    owned objects, their versions, links and events); an event's object a layer does not
    own is typed by its id's type part. ``spans``: each family's value-cell span over the
    layer's rows as Postgres numbered them."""
    from operating import ontology_tools
    store = ontology_tools.StoreReader.open(layer)
    try:
        tools = TraverseTools(ontology_tools.OntologyTools(
            store, ontology_tools.ReadPolicy("facts", {})))
        with store.lock:
            tools._audience_keys()
            tools._audiences()
            by_object, by_event = tools._event_type_maps()
            for object_id, event_type in store.conn.execute(
                    "SELECT DISTINCT eo.object_id, e.event_type FROM events e "
                    "JOIN event_objects eo ON eo.event_id = e.event_id "
                    "WHERE eo.object_id NOT IN (SELECT object_id FROM objects)"):
                object_type = str(object_id).split(":", 1)[0]
                by_object.setdefault(object_type, set()).add(event_type)
                by_event.setdefault(event_type, set()).add(object_type)
            for kind in _SLICE_ROWS:
                tools._slices(kind)
            facts = dict(store.facts[1])
    finally:
        store.conn.close()
    facts.update(_span_facts(families, spans))
    return facts


def fold_layer_facts(dsn: str, layer: str | Path, owned: Sequence[str], before: Any,
                     ours: Sequence[str]) -> bool:
    """After the delta layer ``layer`` was applied (``operating.pg.ontology_delta``) over
    data version ``before``: keep the facts of the version it made, the facts kept for
    ``before`` widened by the layer's (``_merged_facts``). Only when nothing but the
    apply's own ``load_state`` rows (``ours``) changed since ``before``: a load, a
    migration or another layer in between leaves the version for ``prime_pg_facts``.
    ``owned``: the objects the layer replaced (their value-cell spans are read here). False
    when nothing was kept."""
    import psycopg
    try:
        with psycopg.connect(dsn, connect_timeout=10) as pg, pg.cursor() as cur:
            cur.execute("SET LOCAL jit = off")
            cur.execute("SELECT ontology.sq_data_version(), (SELECT count(*) FROM "
                        "ontology.load_state WHERE (extract(epoch FROM updated_at) * 1000)"
                        "::bigint > %s AND NOT name = ANY(%s))", (int(before), list(ours)))
            now, others = cur.fetchone()
            if others or int(now) <= int(before):
                return False
            old_kept = _pg_identity(cur, version=before)
            new_kept = _pg_identity(cur, version=now)
            if old_kept is None or new_kept is None:
                return False
            old = _load_facts(*old_kept)
            if not old:
                return False
            families = _span_families(old)
            spans = _layer_spans(cur, families, owned, _not_known_chunks(old, families))
        merged = _merged_facts(old, _layer_facts(layer, families, spans))
        if merged is None:
            return False
        _save_facts(*new_kept, merged)
        return True
    except Exception:  # noqa: BLE001 - nothing kept: the follower reads the version whole
        return False


def _span_families(facts: Mapping[Any, Any]) -> list[str]:
    return [key[1] for key in facts if isinstance(key, tuple) and key[0] == "cell_span"]


def _span_facts(families: Sequence[str], spans: Mapping[Any, Any]) -> dict[Any, Any]:
    """The span facts of a layer's or the owned objects' rows (``_layer_spans``): each
    family's value-cell runs (None: no cell) and its chunk runs (absent: not read, so not
    known; ``chunk_span``)."""
    out: dict[Any, Any] = {}
    for family in families:
        out[("cell_span", family)] = spans.get(family)
        out[("chunk_span", family)] = spans.get(("chunk_span", family))
    return out


class _WholeRuns(tuple):
    """A family's chunk runs read over the whole family by a fold (``_layer_spans``
    ``whole``), not over a layer's objects: the merge takes them as they are."""


def _not_known_chunks(facts: Mapping[Any, Any], families: Sequence[str]) -> list[str]:
    """The families whose chunk runs ``facts`` hold as not known (None)."""
    return [f for f in families
            if ("chunk_span", f) in facts and facts[("chunk_span", f)] is None]


def _layer_spans(cur: Any, families: Sequence[str], owned: Sequence[str],
                 whole: Collection[str] = ()) -> dict[Any, tuple[tuple[int, int], ...] | None]:
    """Each family's value-cell runs over the ``owned`` objects as Postgres numbered them
    (``cell_runs_sql`` over them alone; key: the family) and their chunk runs
    (``chunk_runs_sql``; key: ("chunk_span", family)); neither read without its word index
    in Postgres (a host's runs are then of its SQLite generation's word index, which no
    layer changes: cell runs are kept as they are, chunk runs stay not known). A family
    of ``whole`` (its runs not known in the version before) has its chunk runs read over
    the whole family instead (``_WholeRuns``), within ``CHUNK_SPAN_PATIENT_MS``; past it
    they stay not known."""
    spans: dict[Any, tuple[tuple[int, int], ...] | None] = {}
    from operating.pg.ontology_reader import (
        _WORDS_SQL, CELL_RUNS, cell_runs, cell_runs_sql, chunk_runs_sql)
    cur.execute(_WORDS_SQL)
    values, chunks = cur.fetchone()
    for family in families:
        params = {"family": family, "low": family + ":", "high": family + chr(ord(":") + 1),
                  "owned": list(owned), "runs": CELL_RUNS}
        if values:
            cur.execute(cell_runs_sql("ontology.", owned=True), params)
            spans[family] = cell_runs(cur.fetchall())
        if chunks and family in whole:
            whole_runs = _whole_chunk_runs(cur, params)
            if whole_runs is not None:
                spans[("chunk_span", family)] = whole_runs
        elif chunks:
            # the owned objects' chunk runs (every version: a layer's new ones and any
            # moved into the family), joined to the version before's by the fold
            cur.execute(chunk_runs_sql("ontology.", owned=True), params)
            spans[("chunk_span", family)] = cell_runs(cur.fetchall(), 0) or ()
    return spans


# The whole-family read joins most of the family's chunks (mail: 24.2M of 28.5M, the
# planner guessed 9.8M) and is read whole by hashes: the nested loop the planner chose
# walked every chunk by key with a probe of its field and object each, past 405 s on the
# s7d3d standby and past CHUNK_SPAN_PATIENT_MS on the box every time, so the runs stayed
# not known and every fold read the whole family again (133 such reads cancelled at 300 s
# in 40 h, 12-01/02, two at once from plx-delta and plx-ontology-pg-follow). By hashes: 109 s
# on the standby, 3.9 GB of temporary files at 256 MB, so it gets more memory to spill less.
LOG = logging.getLogger(__name__)
WHOLE_RUNS_SETTINGS = (("enable_nestloop", "off"), ("enable_mergejoin", "off"),
                       ("work_mem", "512MB"))


def _text_chunks_unit_ready(cur: Any) -> bool:
    """Whether ``ontology.text_chunks.unit`` and ``ontology.text_fields.unit`` exist,
    ``biz.comms_units`` is selectable by this role, and all 5 cascade triggers maintaining
    ``unit`` across ``objects``, ``text_fields``, and ``text_chunks`` are installed and
    enabled (fast metadata check)."""
    cur.execute(
        "SELECT (CASE WHEN to_regclass('biz.comms_units') IS NOT NULL "
        "THEN has_table_privilege('biz.comms_units', 'SELECT') ELSE false END) "
        "AND EXISTS (SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = 'ontology' AND table_name = 'text_chunks' "
        "AND column_name = 'unit') "
        "AND EXISTS (SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = 'ontology' AND table_name = 'text_fields' "
        "AND column_name = 'unit') "
        "AND (SELECT count(DISTINCT (c.relname, t.tgname)) = 5 "
        "FROM pg_trigger t "
        "JOIN pg_class c ON c.oid = t.tgrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'ontology' AND NOT t.tgisinternal AND t.tgenabled <> 'D' "
        "AND (c.relname, t.tgname) IN ("
        "('text_chunks', 'text_unit'), "
        "('text_fields', 'text_unit'), "
        "('text_fields', 'text_unit_moved'), "
        "('objects', 'text_units_new'), "
        "('objects', 'text_units_moved')))"
    )
    row = cur.fetchone()
    return bool(row and row[0])


def _whole_chunk_runs(cur: Any, params: Mapping[str, Any]) -> "_WholeRuns | None":
    """The family's chunk runs over all its objects (``chunk_runs_by_unit_sql`` when
    ``text_chunks.unit`` is trigger-maintained and has no null/unmapped units, else
    ``chunk_runs_sql``; read by hashes: ``WHOLE_RUNS_SETTINGS``), within
    ``CHUNK_SPAN_PATIENT_MS``; None past it or past the session's temporary-file limit,
    said in the log (the transaction goes on: a savepoint)."""
    import psycopg
    from operating.pg.ontology_reader import (
        CHUNK_SPAN_PATIENT_MS, cell_runs, chunk_runs_by_unit_sql, chunk_runs_sql)
    use_units = _text_chunks_unit_ready(cur)
    names = ("statement_timeout",) + tuple(name for name, _ in WHOLE_RUNS_SETTINGS)
    cur.execute("SELECT " + ", ".join(f"current_setting('{n}')" for n in names))
    before = dict(zip(names, cur.fetchone()))
    cur.execute("SAVEPOINT plx_whole_chunks")
    cur.execute(f"SET LOCAL statement_timeout = {CHUNK_SPAN_PATIENT_MS}")
    for name, value in WHOLE_RUNS_SETTINGS:
        cur.execute(f"SET LOCAL {name} = '{value}'")
    started = time.monotonic()
    sql = chunk_runs_by_unit_sql("ontology.") if use_units else chunk_runs_sql("ontology.")
    try:
        cur.execute(sql, params)
        rows = cur.fetchall()
        if use_units:
            if any(len(r) > 3 and r[3] for r in rows):
                LOG.warning(
                    "whole chunk runs of %s saw null/unmapped unit; falling back to "
                    "objects/text_fields join", params.get("family"))
                cur.execute(chunk_runs_sql("ontology."), params)
                rows = cur.fetchall()
            else:
                rows = [(r[0], r[1], r[2]) for r in rows]
    except (psycopg.errors.QueryCanceled, psycopg.errors.ConfigurationLimitExceeded) as exc:
        cur.execute("ROLLBACK TO SAVEPOINT plx_whole_chunks")   # its SET LOCAL too
        LOG.warning("whole chunk runs of %s not read (%s after %.0f s): kept not known",
                    params.get("family"), type(exc).__name__, time.monotonic() - started)
        return None
    cur.execute("RELEASE SAVEPOINT plx_whole_chunks")
    for name, value in before.items():
        cur.execute("SELECT set_config(%s, %s, true)", (name, value))
    LOG.info("whole chunk runs of %s read in %.0f s", params.get("family"),
             time.monotonic() - started)
    return _WholeRuns(cell_runs(rows, 0) or ())


def _layer_owned(cur: Any, layer: Path) -> list[str]:
    """The objects the applied layer replaced: as its apply logged them
    (``ontology.applied_owned``), else every object the layer file holds (what an apply
    replaces)."""
    cur.execute("SELECT to_regclass('ontology.applied_owned') IS NOT NULL")
    if cur.fetchone()[0]:
        cur.execute("SELECT object_id FROM ontology.applied_owned WHERE layer = %s",
                    (layer.name,))
        owned = [row[0] for row in cur.fetchall()]
        if owned:
            return owned
    db = sqlite3.connect(f"file:{layer}?mode=ro", uri=True)
    try:
        return [row[0] for row in db.execute("SELECT object_id FROM objects")]
    finally:
        db.close()


def _kept_identity(marker: str) -> dict[str, Any] | None:
    """The identity the facts kept beside ``marker`` were read under, whatever version."""
    try:
        path = facts_path(marker)
        if path.stat().st_size > FACTS_MAX_BYTES:
            return None
        with open(path, "rb") as handle:   # the identity leads the sorted keys' text
            kept = json.loads(handle.read())
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    store = kept.get("store") if isinstance(kept, dict) \
        and kept.get("format") == FACTS_FORMAT else None
    return dict(store) if isinstance(store, dict) else None


def catch_up_pg_facts(dsn: str, layers: str | Path | None = None, *,
                      log: Any = None, why: dict[str, Any] | None = None) -> bool:
    """Keep the facts of the data version Postgres holds now, updated from the facts kept
    for an earlier version of the same database, generation and fact code: only the
    objects the delta layers applied since replaced are read (their versions, the links
    from or to them, the events relating them, their audience keys and value-cell spans,
    ``_owned_facts``), by index, over one snapshot, and widened into the kept facts
    (``_merged_facts``). The replaced objects are Postgres's own record of each apply
    (``ontology.applied_owned``, exactly as many as the layer's load state says); a
    layer whose record is short is read from its file in ``layers`` (the delta folder)
    when it is still there. Nothing is kept for any other change since (a load, a
    migration, any load state written that is no layer's), a record that is short with
    no file, or a failed read: the version is then read in full (``why["catch_up"]`` says
    which). Facts another writer kept meanwhile for this very version are kept (12-14: a fold
    kept them beside the delta's attempt, which then read them in full for hours)."""
    from operating import ontology_tools
    from operating.pg.ontology_reader import PgStoreReader
    folder = Path(layers) if layers is not None else None
    started = time.monotonic()
    try:
        reader = PgStoreReader.open(dsn, only=False,
                                    statement_timeout_ms=FACTS_STATEMENT_TIMEOUT_MS,
                                    temp_limit=_facts_temp_limit())
    except Exception as exc:  # noqa: BLE001 - nothing kept: the version is read in full
        return _refused(why, f"open:{type(exc).__name__}")
    try:
        with _one_snapshot(reader.conn):
            with reader.conn._lock, reader.conn._pg.cursor() as cur:
                now_kept = _pg_identity(cur)
                if now_kept is None:
                    return _refused(why, "no_identity")
                marker, identity = now_kept
                earlier = _kept_identity(marker)
                if earlier is None or {k: v for k, v in earlier.items()
                                       if k != "data_version"} \
                        != {k: v for k, v in identity.items() if k != "data_version"}:
                    return _refused(why, "none_kept_for_this_store_and_code")
                before, now = int(earlier["data_version"]), int(identity["data_version"])
                if before >= now:   # this version kept meanwhile; a later one: a restore
                    return before == now or _refused(why, "kept_for_a_later_version")
                cur.execute("SELECT name, value FROM ontology.load_state WHERE (extract(epoch "
                            "FROM updated_at) * 1000)::bigint > %s ORDER BY updated_at, name",
                            (before,))
                written = cur.fetchall()
                rows = [row for row in written if not _removal_only(*row)]
                names = [row[0] for row in rows]
                if any(name != "delta_layers" and not name.startswith("delta:")
                       for name in names):
                    return _refused(why, "load_or_migration_since")
                applied = [name.split(":", 1)[1] for name in names
                           if name.startswith("delta:")]
                if not applied and not rows and written:
                    # only removals since: the kept facts hold for this version as they are
                    old = _load_facts(marker, earlier)
                    if not old:
                        return _refused(why, "kept_facts_unreadable")
                    _save_facts(marker, identity, old)
                    _LOADED.clear()
                    if why is not None:
                        why["catch_up"] = "removals_only"
                    return True
                if not applied:
                    return _refused(why, "no_layer_since")
                counts = {name.split(":", 1)[1]: (json.loads(value) if isinstance(
                    value, str) else value or {}).get("owned") for name, value in rows
                    if name.startswith("delta:")}
                owned: set[str] = set()
                for layer in applied:
                    found = _recorded_owned(cur, layer, counts.get(layer))
                    if found is None and folder is not None and Path(layer).name == layer \
                            and (folder / layer).is_file():
                        found = _file_owned(folder / layer)
                    if found is None:
                        return _refused(why, f"owned_unknown:{layer}")
                    owned |= found
                old = _load_facts(marker, earlier)
                if not old:
                    return _refused(why, "kept_facts_unreadable")
                families = _span_families(old)
                spans = _layer_spans(cur, families, sorted(owned),
                                     _not_known_chunks(old, families))
            tools = TraverseTools(ontology_tools.OntologyTools(
                reader, ontology_tools.ReadPolicy("facts", {})))
            merged = _merged_facts(old, _owned_facts(tools, sorted(owned), families, spans))
        if merged is None:
            return _refused(why, "facts_not_mergeable")
        _save_facts(marker, identity, merged)
        _LOADED.clear()
        if log is not None:
            print(f"catch_up_pg_facts: version {now} from {before} over {len(applied)} "
                  f"layer(s), {len(owned)} objects, {time.monotonic() - started:.1f}s",
                  file=log, flush=True)
        return True
    except Exception as exc:  # noqa: BLE001 - nothing kept: the version is read in full
        return _refused(why, f"read_failed:{type(exc).__name__}: {str(exc)[:200]}")
    finally:
        reader.close()
        _trim_heap()


def _removal_only(name: str, value: Any) -> bool:
    """A Portal mass removal's progress row (``operating.pg.mass_removal``): it only marks
    objects ``missing_from_source_since`` and adds their removal rows; the objects, their
    versions and links stay as history, so the kept facts (which only ever hold more than
    the rows: ``_merged_facts``) stay true and need no re-read (12-18: scan 41's apply made
    plx-ontology-pg-follow re-read every link fact in one 46-min snapshot). Its re-projected
    objects reach the facts through the delta layer that projects them. An undo (objects
    served again) is not a removal: the version is then read in full."""
    if not name.startswith("mass_removal:"):
        return False
    held = json.loads(value) if isinstance(value, str) else value
    return isinstance(held, dict) and not held.get("undone")


def _refused(why: dict[str, Any] | None, reason: str) -> bool:   # never refused in silence
    if why is not None:
        why["catch_up"] = reason
    return False


def _recorded_owned(cur: Any, layer: str, count: Any) -> set[str] | None:
    """The objects ``layer``'s apply replaced as Postgres recorded them
    (``ontology.applied_owned``); None unless exactly ``count`` (its load state's)."""
    if not isinstance(count, int) or isinstance(count, bool):
        return None
    cur.execute("SELECT to_regclass('ontology.applied_owned') IS NOT NULL")
    if not cur.fetchone()[0]:
        return None
    cur.execute("SELECT DISTINCT object_id FROM ontology.applied_owned WHERE layer = %s",
                (layer,))
    found = {row[0] for row in cur.fetchall()}
    return found if len(found) == count else None


def _file_owned(path: Path) -> set[str] | None:
    """Every object the layer file holds (what an apply replaces); None when unreadable."""
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            return {row[0] for row in db.execute("SELECT object_id FROM objects")}
        finally:
            db.close()
    except sqlite3.Error:
        return None


def _owned_facts(tools: "TraverseTools", owned: Sequence[str], families: Sequence[str],
                 spans: Mapping[Any, tuple[tuple[int, int], ...] | None]) -> dict[Any, Any]:
    """Every fact ``prime`` reads, over the rows of the objects ``owned`` alone as the
    store holds them now: their audience keys and types, the event types of every event
    relating one of them (with every object type of that event), and their slices
    (``_read_slice_rows``: their versions, the links from or to them, those events).
    ``spans``: each family's value-cell span over them (``_layer_spans``)."""
    conn = tools.store.conn
    ids = {"ids": json.dumps(list(owned))}
    among = "(SELECT value FROM json_each(:ids))"
    facts: dict[Any, Any] = {}
    with tools.store.lock:
        facts["audience_keys"] = tuple(sorted({row[0] for row in conn.execute(
            f"SELECT DISTINCT audience_key FROM objects WHERE object_id IN {among}", ids)}))
        facts["audiences"] = _grouped(conn.execute(
            f"SELECT object_type, audience_key FROM objects WHERE object_id IN {among} "
            "GROUP BY 1, 2", ids))
        by_object: dict[str, set[str]] = {}
        by_event: dict[str, set[str]] = {}
        for object_type, event_type in conn.execute(
                "SELECT DISTINCT o.object_type, e.event_type FROM events e "
                "JOIN event_objects eo ON eo.event_id = e.event_id "
                "JOIN objects o ON o.object_id = eo.object_id WHERE e.event_id IN "
                f"(SELECT event_id FROM event_objects WHERE object_id IN {among})", ids):
            by_object.setdefault(object_type, set()).add(event_type)
            by_event.setdefault(event_type, set()).add(object_type)
        facts["event_types"] = (by_object, by_event)
        for kind in _SLICE_ROWS:
            facts[("slices", kind)] = tools._read_slice_rows(kind, owned) if owned else {}
    facts.update(_span_facts(families, spans))
    return facts


def _delta_folder(store: Any) -> Path | None:
    """The delta folder of the generation a Postgres reader keeps its word index in
    (``delta_overlay.pointer_path``); None without one."""
    text = getattr(store, "text_reader", None)
    try:
        path = next((row[2] for row in text.conn.execute("PRAGMA database_list")
                     if row[1] == "main"), "") if text is not None else ""
    except sqlite3.Error:
        return None
    if not path:
        return None
    from operating.delta_overlay import pointer_path
    folder = pointer_path(path).parent
    return folder if folder.is_dir() else None


@contextmanager
def _one_snapshot(conn: Any) -> Iterator[None]:
    """Every statement on the Postgres connection ``conn`` reads one snapshot (repeatable
    read): the facts and the data version they are kept under are of one version, however
    many layers are applied meanwhile. A SQLite connection reads as before."""
    pg = getattr(conn, "_pg", None)
    if pg is None:
        yield
        return
    with conn._lock:
        pg.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
    try:
        yield
    finally:
        with conn._lock:
            pg.execute("COMMIT")   # nothing written but the session's own temp rows


@contextmanager
def _marker_lock(marker: str | None, wait: bool = True) -> Iterator[None]:
    """One process at a time reads or folds a database's facts (an exclusive lock on a
    file beside its marker; ``wait`` False: BlockingIOError while another holds it)."""
    if marker is None:
        yield
        return
    import fcntl
    fd = os.open(f"{marker}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


class FactsNotKept(RuntimeError):
    """``prime_pg_facts`` kept no facts; the message says why (never silently: a host
    without them reads every fact on its first request)."""


# How many times ``prime_pg_facts`` reads the facts again when the data version moved
# while it read them (another writer: a migration, a second follower).
PG_PRIME_ATTEMPTS = 3


def _fact_value(tools: "TraverseTools", key: Any) -> Any:
    """The fact ``key`` (``_fact_keys``) as ``prime`` reads it."""
    if key == "audience_keys":
        return tools._audience_keys()
    if key == "audiences":
        return tools._audiences()
    if key == "event_types":
        return tools._event_type_maps()
    if key[0] == "slices":
        return tools._slices(key[1])
    if key[0] == "chunk_span":
        return tools.chunk_span(key[1], patient=True)
    return tools.cell_span(key[1])


def prime_pg_facts(dsn: str, cell_families: Sequence[str] | None = None, *,
                   text_store: str | Path | None = None,
                   attempts: int = PG_PRIME_ATTEMPTS, log: Any = None,
                   layers: str | Path | None = None, whole: bool = True,
                   why: dict[str, Any] | None = None) -> bool:
    """Keep the facts of the data version the Postgres ontology at ``dsn`` holds now: the
    delta follower's, after each cycle, so a host never reads them on a request. Already
    kept: nothing to do; kept for an earlier version with only delta layers since: those
    layers' objects alone are read (``catch_up_pg_facts``); else read in full, every fact
    and every key range of a slice side by side over one snapshot
    (``_read_pg_facts_parallel``). One process at a time per database (``_marker_lock``,
    shared with every host's background read): the others find them kept.
    ``text_store``: the served SQLite generation, whose word index a host reads (and so
    its value-cell spans) until Postgres has its own.

    True when kept (or already were); else :class:`FactsNotKept` with the reason, never
    False in silence, except ``whole`` False (``keep_pg_facts``: ``why`` says why).
    ``log``: each step reported. ``attempts``: kept for callers (one snapshot)."""
    return keep_pg_facts(dsn, cell_families, text_store=text_store, layers=layers,
                         only=False, log=log, loud=True, whole=whole, why=why)


# Below this many workers (``PLX_FACTS_WORKERS``, default the CPUs / 2) the full read runs
# its parts one after another; each worker is one Postgres connection on the snapshot.
FACTS_PARTS_PER_WORKER = 3
# A part of a whole read holds at most about this many of a table's rows, however few the
# workers: each statement's temporary files are bounded by ``FACTS_TEMP_LIMIT``, and live
# (2026-11-13) twelve parts of the 80M link rows (6.6M each) hashed past it after two
# hours of reading, so nothing was kept.
FACTS_ROWS_PER_PART = 1_000_000


def keep_pg_facts(dsn: str, cell_families: Sequence[str] | None = None, *,
                  text_store: str | Path | None = None, layers: str | Path | None = None,
                  only: bool = False, log: Any = None, loud: bool = False,
                  whole: bool = True, why: dict[str, Any] | None = None) -> bool:
    """``prime_pg_facts``' work; ``loud``: raise :class:`FactsNotKept`, not False. ``whole``
    False: kept or folded only (``catch_up_pg_facts``), never read in full, never waited."""
    from operating import ontology_tools_evidence
    from operating.pg.ontology_reader import PgStoreReader
    families = tuple(ontology_tools_evidence.STORE_DOCUMENT_FAMILIES
                     if cell_families is None else cell_families)
    started = time.monotonic()
    probe = PgStoreReader.open(dsn, only=only, text_store=text_store,
                               statement_timeout_ms=FACTS_STATEMENT_TIMEOUT_MS,
                               temp_limit=_facts_temp_limit())
    try:
        if not probe.words_loaded() and probe.text_reader is None:
            if loud:
                raise FactsNotKept("no word index: Postgres has none built and no SQLite "
                                   "generation was given (text_store)")
            return False
        kept = _store_identity(probe.conn)
    finally:
        probe.close()
    if kept is None:
        if loud:
            raise FactsNotKept("the store's identity (data version) cannot be read")
        return False
    try:   # a fold only (``whole`` False) never waits on another process's read
        lock = _marker_lock(kept[0], wait=whole)
        lock.__enter__()
    except BlockingIOError:
        return _refused(why, "busy: another process reads or folds them")
    with ExitStack() as held:
        held.push(lock)
        kept = _store_identity_of(dsn)
        if kept is not None and _read_facts(*kept) is not None \
                and set(_fact_keys(families)) <= set(_read_facts(*kept)):
            return True   # kept meanwhile (another process, or a fold)
        if catch_up_pg_facts(dsn, layers, log=log, why=why):
            return True
        if not whole:
            return False
        try:
            identity, facts = _read_pg_facts_parallel(
                dsn, families, text_store=text_store, only=only)
        except Exception as exc:  # noqa: BLE001 - reported with its kind
            if loud:
                raise FactsNotKept(f"a fact read failed: {type(exc).__name__}: "
                                   f"{str(exc)}") from exc
            return False
        finally:
            _trim_heap()
        _save_facts(*identity, facts)
        _LOADED.clear()
        if _load_facts(*identity) is None:
            if loud:
                raise FactsNotKept(f"the facts were read but could not be kept beside "
                                   f"{identity[0]} (unwritable, or over {FACTS_MAX_BYTES} "
                                   "bytes)")
            return False
        if log is not None:
            print(f"prime_pg_facts: kept version {identity[1].get('data_version')} in "
                  f"{time.monotonic() - started:.0f}s", file=log, flush=True)
        return True


# The host's background facts keeper (``prime_lazily`` on Postgres, a whole read in a
# process of its own): PLX_PG_FACTS_KEEPER=0 turns it off for a host's sessions (the
# simple Ask's hosts start with it off, ``simple_ask.host_for``: 11-18 every bench host
# started one and ~139 connections ran whole reads during a live rebuild); its calls then
# read what each needs itself, as while a read is pending. On, the keeper reads on at most
# ``KEEPER_CONNECTIONS`` Postgres connections (the leader and one worker), whatever any
# setting asks: no environment raises it.
FACTS_KEEPER_ENV = "PLX_PG_FACTS_KEEPER"
KEEPER_CONNECTIONS = 2


def facts_keeper_on(environ: Mapping[str, str] | None = None) -> bool:
    """Whether this host keeps the facts in the background (anything but "0": on)."""
    return (os.environ if environ is None else environ).get(FACTS_KEEPER_ENV,
                                                            "1").strip() != "0"


def keeper_workers(environ: Mapping[str, str] | None = None) -> int:
    """The keeper's worker connections beside its leader: ``KEEPER_CONNECTIONS`` - 1,
    always (``environ`` is not read: a setting never widens it)."""
    return KEEPER_CONNECTIONS - 1


# How long a whole facts read in its own process may take before it is stopped (its
# statements' own limit, and room to keep them).
FACTS_APART_SECONDS = FACTS_STATEMENT_TIMEOUT_MS / 1000 + 600


def _keep_pg_facts_apart(dsn: str, cell_families: Sequence[str] | None = None, *,
                         text_store: str | Path | None = None,
                         layers: str | Path | None = None, only: bool = False) -> bool:
    """``keep_pg_facts`` with a read in full in a process of its own, waited for: a read
    in full builds and drops gigabytes of rows, and a serving process that read them
    itself kept most of its peak resident even after ``_trim_heap`` (2.7-2.8 GB after a
    7.3 GB peak). The process ends with the read and hands all of it back; this one
    loads only the kept facts. A fold over the layers since the kept version (seconds,
    an earlier version's facts and the layers' objects) runs here first.

    The process gets this one's environment without any credential-shaped variable
    (``twin.credential_names.KEYLESS``; Postgres's own ``PG*`` settings stay: it reads
    Postgres), the DSN on its standard input, never on its command line, and
    ``FACTS_APART_SECONDS``: past that it is stopped and nothing is kept. Where no process
    can be started the read runs here."""
    import subprocess
    import sys
    try:
        if keep_pg_facts(dsn, cell_families, text_store=text_store, layers=layers,
                         only=only, whole=False):
            return True
    except Exception:  # noqa: BLE001 - not folded here: the process below reads it
        pass
    from twin.credential_names import KEYLESS
    root = str(Path(__file__).resolve().parents[1])
    env = {k: v for k, v in os.environ.items() if k.startswith("PG") or not KEYLESS.match(k)}
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (root, env.get("PYTHONPATH")) if p)
    # the keeper's connections: its leader and ``keeper_workers()`` (never the CPUs / 2
    # a deploy's own facts read takes)
    env["PLX_FACTS_WORKERS"] = str(keeper_workers())
    job = json.dumps({"dsn": dsn, "families": None if cell_families is None
                      else list(cell_families),
                      "text_store": None if text_store is None else str(text_store),
                      "layers": None if layers is None else str(layers), "only": bool(only),
                      "parent": os.getpid()})
    try:
        child = subprocess.Popen(
            [sys.executable, "-c", "from operating import ontology_tools_traverse as t; "
             "t._keep_pg_facts_child()"], stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, cwd=root)
    except OSError:
        return keep_pg_facts(dsn, cell_families, text_store=text_store, layers=layers,
                             only=only)
    try:
        child.communicate(job.encode(), timeout=FACTS_APART_SECONDS)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()
        _drop_temp_of(child.pid)
        return False
    return child.returncode == 0


def _drop_temp_of(pid: int) -> None:
    """Remove what a stopped facts process ``pid`` left half written in the facts folder
    (``_save_facts``' temporary files carry the writer's pid)."""
    folder = Path(os.environ.get("PLX_PG_FACTS_DIR")
                  or Path.home() / ".cache" / "plx" / "pg-facts")
    try:
        for left in folder.glob(f".{FACTS_PREFIX}*.{pid}.*.tmp"):
            left.unlink(missing_ok=True)
    except OSError:
        pass


def _keep_pg_facts_child() -> None:
    """The process ``_keep_pg_facts_apart`` starts: the job on standard input; exit 0
    when the facts are kept."""
    import sys
    from operating import parent_watch
    try:
        job = json.loads(sys.stdin.read())
        # ends with the process that waits for it, its half-written facts removed: the
        # read never goes on scanning (and its statements, ``CLIENT_CHECK``, stop too)
        parent = job.get("parent")
        parent_watch.die_with(parent if isinstance(parent, int) else os.getppid(),
                              cleanup=lambda: _drop_temp_of(os.getpid()))
        families = job["families"]
        kept = keep_pg_facts(job["dsn"], None if families is None else tuple(families),
                             text_store=job["text_store"], layers=job["layers"],
                             only=bool(job["only"]))
    except Exception:  # noqa: BLE001 - nothing kept, as a failed read in the host
        kept = False
    raise SystemExit(0 if kept else 1)


def _store_identity_of(dsn: str) -> tuple[str, dict[str, Any]] | None:
    import psycopg
    try:
        with psycopg.connect(dsn, connect_timeout=10, autocommit=True) as pg, \
                pg.cursor() as cur:
            return _pg_identity(cur)
    except Exception:  # noqa: BLE001 - unknown: read as if none were kept
        return None


def _facts_workers() -> int:
    try:
        workers = int(os.environ.get("PLX_FACTS_WORKERS") or 0)
    except ValueError:
        workers = 0
    workers = workers if workers > 0 else max(1, (os.cpu_count() or 2) // 2)
    day = _facts_day_cap()
    return min(workers, day[0]) if day is not None else workers


# A whole facts read in the working day, by a process that sets ``PLX_FACTS_DAY_WORKERS``
# (the delta follower's unit): at most that many readers, each statement with at most
# ``PLX_FACTS_DAY_PARALLEL`` parallel workers (default 1), between ``PLX_FACTS_DAY_HOURS``
# (default "7-19", US Eastern, every day). Unbounded (8 readers, 4 parallel workers each)
# it held the box at load 43-54 for 10+ minutes in the day (11-21 10:15 AM ET), the API's
# reads queued behind it; at night it reads as fast as it can, as before.
FACTS_DAY_HOURS = (7, 19)


def _facts_day_cap(now: "dt.datetime | None" = None) -> "tuple[int, int] | None":
    """(readers, parallel workers per statement) while the working-day cap holds, else None."""
    raw = os.environ.get("PLX_FACTS_DAY_WORKERS", "").strip()
    try:
        readers = int(raw) if raw else 0
    except ValueError:
        readers = 0
    if readers <= 0:
        return None
    try:
        lo, hi = (int(x) for x in (os.environ.get("PLX_FACTS_DAY_HOURS") or "").split("-"))
    except ValueError:
        lo, hi = FACTS_DAY_HOURS
    try:
        from zoneinfo import ZoneInfo
        hour = (now or dt.datetime.now(dt.timezone.utc)).astimezone(
            ZoneInfo("America/New_York")).hour
    except Exception:  # noqa: BLE001 - no zone data: the day cap holds (the safe side)
        hour = lo
    if not lo <= hour < hi:
        return None
    try:
        parallel = int(os.environ.get("PLX_FACTS_DAY_PARALLEL") or 1)
    except ValueError:
        parallel = 1
    return readers, max(0, parallel)


_RANGE_KEYS = {"object": ("object_versions", "object_id", "ov.object_id"),
               "link": ("link_rows", "link_id", "link_id"),
               "event": ("events", "event_id", "event_id")}


def _pg_key_bounds(cur: Any, kind: str, pieces: int) -> list[str | None]:
    """[None, k1, ..., None]: keys cutting ``kind``'s rows into about ``pieces`` ranges,
    and into at least one range per ``FACTS_ROWS_PER_PART`` rows the planner counts in the
    table (up to the histogram's bounds), from the planner's statistics (no scan), in byte
    order; [None, None] (one range) when there are none."""
    table, column, _ = _RANGE_KEYS[kind]
    cur.execute("SELECT reltuples FROM pg_class WHERE oid = %s::regclass",
                (f"ontology.{table}",))
    counted = cur.fetchone()
    rows = int(counted[0]) if counted and counted[0] and counted[0] > 0 else 0
    pieces = max(pieces, -(-rows // FACTS_ROWS_PER_PART))
    cur.execute("SELECT b FROM pg_stats, unnest(histogram_bounds::text::text[]) b "
                "WHERE schemaname = 'ontology' AND tablename = %s AND attname = %s "
                "ORDER BY b COLLATE \"C\"", (table, column))
    bounds = sorted({row[0] for row in cur.fetchall() if row[0] is not None},
                    key=lambda b: b.encode("utf-8"))
    if pieces <= 1 or not bounds:
        return [None, None]
    step = max(1, len(bounds) // pieces)
    return [None, *bounds[step::step][:pieces - 1], None]


# How many times a part of a whole read that spilled past the temp limit is halved again.
FACTS_SPLIT_DEPTH = 4


def _over_temp_limit(exc: BaseException) -> bool:
    """``exc`` (or what caused it) is Postgres refusing a statement's temporary files past
    ``temp_file_limit`` (SQLSTATE 53400)."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if getattr(exc, "sqlstate", None) == "53400":
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def _pg_middle_key(store: Any, kind: str, lo: str | None, hi: str | None,
                   c: str = ' COLLATE "C"') -> str | None:
    """The key halving ``kind``'s rows in [lo, hi) (byte order; ``c``: the collation that
    is, ``ontology.pg_byte_order.key_collate``), read off the key's index in the reader's
    snapshot; None when the range holds fewer than two rows."""
    table, column, _ = _RANGE_KEYS[kind]
    where = " AND ".join([f"{column}{c} >= %(lo)s"] * (lo is not None)
                         + [f"{column}{c} < %(hi)s"] * (hi is not None)) or "TRUE"
    params = {"lo": lo, "hi": hi}
    with store.conn._lock, store.conn._pg.cursor() as cur:
        cur.execute(f"SELECT count(*) FROM ontology.{table} WHERE {where}", params)
        rows = cur.fetchone()[0]
        if rows < 2:
            return None
        cur.execute(f"SELECT {column} FROM ontology.{table} WHERE {where} "
                    f"ORDER BY {column}{c} OFFSET %(half)s LIMIT 1",
                    {**params, "half": rows // 2})
        found = cur.fetchone()
    middle = found[0] if found else None
    return middle if middle is not None and middle != lo else None


def _range_slices(tools: "TraverseTools", kind: str, lo: str | None, hi: str | None,
                  odd: Sequence[str] | None, c: str = ' COLLATE "C"'
                  ) -> dict[str, tuple[dict[str, str], dict[str, str] | None]]:
    """``_slices(kind)`` of the rows whose key lies in [lo, hi) (byte order; ``c``: the
    collation that is, ``ontology.pg_byte_order.key_collate``)."""
    native = getattr(tools.store, "slice_rows", None)
    if kind == "link" and native is not None and odd is not None:
        return _folded_slices(native(kind, sorted(GATED_SCHEMES), key_range=(lo, hi), odd=odd))
    streamed = getattr(tools.store, "range_slice_folded", None)
    if kind in ("object", "event") and streamed is not None:
        over_fn = getattr(tools, "_over_for", None)
        over = over_fn(kind) if callable(over_fn) else ()
        found = streamed(kind, sorted(GATED_SCHEMES), lo, hi, collate=c, over=over,
                         cap=HOP_SCAN_CAP)
        if found is not None:
            return found
    column = _RANGE_KEYS[kind][2]
    where = " AND ".join(
        [f"{column}{c} >= :lo"] * (lo is not None)
        + [f"{column}{c} < :hi"] * (hi is not None)) or "1 = 1"
    return tools._grouped_slices(f"{_SLICE_ROWS[kind]} WHERE {where}",
                                 {k: v for k, v in (("lo", lo), ("hi", hi)) if v is not None})


def _range_event_types(tools: "TraverseTools", lo: str | None, hi: str | None,
                       c: str = ' COLLATE "C"'
                       ) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """``_event_type_maps`` of the events whose id lies in [lo, hi) (byte order; ``c`` as
    ``_range_slices``): each event's objects found by their keys (nested, by index), never
    a hash of every object, which spilled gigabytes to temp files per read."""
    where = " AND ".join(
        [f"e.event_id{c} >= %(lo)s"] * (lo is not None)
        + [f"e.event_id{c} < %(hi)s"] * (hi is not None)) or "TRUE"
    by_object: dict[str, set[str]] = {}
    by_event: dict[str, set[str]] = {}
    conn = tools.store.conn
    # the worker's snapshot transaction may carry another part's planner settings (a
    # link slice turns nested loops and sorts off for the rest of it): set all four here
    # and put them back after, on success (a failed statement's error is the one raised)
    plan = {"enable_hashjoin": "off", "enable_mergejoin": "off",
            "enable_nestloop": "on", "enable_sort": "on"}
    with conn._lock, conn._pg.cursor() as cur:
        before = {}
        for setting, value in plan.items():
            cur.execute(f"SELECT current_setting('{setting}')")
            before[setting] = cur.fetchone()[0]
            cur.execute(f"SET LOCAL {setting} = {value}")
        cur.execute("SELECT DISTINCT o.object_type, e.event_type FROM events e "
                    "JOIN event_objects eo ON eo.event_id = e.event_id "
                    f"JOIN objects o ON o.object_id = eo.object_id WHERE {where}",
                    {"lo": lo, "hi": hi})
        rows = cur.fetchall()
        for setting, value in before.items():
            cur.execute(f"SET LOCAL {setting} = {'on' if value == 'on' else 'off'}")
    for object_type, event_type in rows:
        by_object.setdefault(object_type, set()).add(event_type)
        by_event.setdefault(event_type, set()).add(object_type)
    return by_object, by_event


def _union_event_types(parts: Iterable[tuple[dict[str, set[str]], dict[str, set[str]]]]
                       ) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    by_object: dict[str, set[str]] = {}
    by_event: dict[str, set[str]] = {}
    for objects, events in parts:
        for name, found in objects.items():
            by_object.setdefault(name, set()).update(found)
        for name, found in events.items():
            by_event.setdefault(name, set()).update(found)
    return by_object, by_event


def _folded_slices(rows: Iterable[Sequence[Any]]
                   ) -> dict[str, tuple[dict[str, str], dict[str, str] | None]]:
    """``_slices``' facts of (name, markings, gated, until) rows, with its handle cap."""
    out: dict[str, tuple[dict[str, str], dict[str, str]]] = {}
    past: set[str] = set()   # types past the cap: their handles are None, not held
    opened: dict[str, int] = {}
    for name, markings, gated, until in rows:
        kept_marks, kept_handles = out.setdefault(name, ({}, {}))
        kept_marks[markings] = max(until, kept_marks.get(markings, until))
        if name in past:
            continue
        for handle in json.loads(gated) if gated else ():
            was = kept_handles.get(handle)
            kept_handles[handle] = max(until, was if was is not None else until)
            if until == _OPEN and was != _OPEN:   # an open end stays open (the latest)
                opened[name] = opened.get(name, 0) + 1
        if opened.get(name, 0) > HOP_SCAN_CAP:
            past.add(name)
            kept_handles.clear()
    return {name: (marks, None if name in past or sum(
        u == _OPEN for u in handles.values()) > HOP_SCAN_CAP else handles)
        for name, (marks, handles) in out.items()}


def _union_slices(parts: Iterable[Mapping[str, tuple[dict[str, str], dict[str, str] | None]]]
                  ) -> dict[str, tuple[dict[str, str], dict[str, str] | None]]:
    """One kind's slices from its key ranges' (each capped alone: a range past the cap
    puts its type past it, so the type's handles are None)."""
    out: dict[str, tuple[dict[str, str], dict[str, str] | None]] = {}
    for part in parts:
        out = _patched_slices(out, part, None)
    return out


def _read_pg_facts_parallel(dsn: str, families: Sequence[str], *,
                            text_store: str | Path | None = None, only: bool = False,
                            workers: int | None = None
                            ) -> tuple[tuple[str, dict[str, Any]], dict[Any, Any]]:
    """Every fact ``prime`` reads, of the data version Postgres holds now, read side by
    side: one leader exports its snapshot (``pg_export_snapshot``) and each worker reads
    on its own connection in that same snapshot, so every fact, and every key range of
    a slice (``_pg_key_bounds``, the planner's histogram), is of one version, the one
    the identity names. Read one after another, the facts took the sum of their scans
    (a whole read 30 minutes and more on the live ontology, run again after any change
    a fold could not take); side by side they take about the longest part's time.
    Returns (identity, facts); raises on any failed read (nothing is kept then)."""
    import concurrent.futures as futures
    from operating import ontology_tools
    from operating.pg.ontology_reader import PgStoreReader
    count = max(1, workers or _facts_workers())
    day = _facts_day_cap()

    def opened() -> PgStoreReader:
        reader = PgStoreReader.open(dsn, only=only, text_store=text_store,
                                    statement_timeout_ms=FACTS_STATEMENT_TIMEOUT_MS,
                                    temp_limit=_facts_temp_limit())
        if day is not None:   # the working day's cap on each statement's parallel workers
            with reader.conn._lock:
                reader.conn._pg.execute(
                    f"SET max_parallel_workers_per_gather = {int(day[1])}")
        return reader

    leader: PgStoreReader | None = opened()
    readers: list[PgStoreReader] = []
    try:
        with leader.conn._lock:
            leader.conn._pg.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
            snapshot = leader.conn._pg.execute("SELECT pg_export_snapshot()").fetchone()[0]
        with leader.conn._lock, leader.conn._pg.cursor() as cur:
            identity = _pg_identity(cur)
            if identity is None:
                raise FactsNotKept("the store's identity (data version) cannot be read")
            bounds = {kind: _pg_key_bounds(cur, kind, count * FACTS_PARTS_PER_WORKER)
                      for kind in _SLICE_ROWS}
            from ontology.pg_byte_order import key_collate
            collate = key_collate(cur)
        odd = leader.link_odd()
        # the link slice kept in Postgres (migration 0028, CC-P-07) in the leader's
        # snapshot: streamed and folded directly (never an 11M-row raw fetchall list in RAM);
        # None: read from link_rows as before
        marks_folded = getattr(leader, "link_marks_folded", None)
        kept_links: dict[str, tuple[dict[str, str], dict[str, str] | None]] | None = None
        if marks_folded is not None:
            kept_links = marks_folded(sorted(GATED_SCHEMES), cap=HOP_SCAN_CAP)
        else:
            marks = getattr(leader, "link_marks", None)
            raw_links = marks(sorted(GATED_SCHEMES)) if marks is not None else None
            if raw_links is not None:
                kept_links = _folded_slices(raw_links)
                del raw_links
        if kept_links is not None:
            bounds.pop("link")
        # the slices and the event types are read a key range at a time (one statement
        # over a whole table hashed or sorted gigabytes into temp files)
        tasks: list[tuple[Any, Any]] = [(key, None) for key in _fact_keys(families)
                                         if not (isinstance(key, tuple) and key[0] == "slices")
                                         and key != "event_types"]
        for kind, cuts in bounds.items():
            tasks += [(("slices", kind), (lo, hi)) for lo, hi in zip(cuts, cuts[1:])]
        cuts = bounds["event"]
        tasks += [("event_types", (lo, hi)) for lo, hi in zip(cuts, cuts[1:])]
        import queue
        worker_count = min(count, len(tasks)) if tasks else 0
        ready_tools: "queue.Queue[TraverseTools]" = queue.Queue()
        for _ in range(worker_count):
            reader = opened()
            readers.append(reader)
            with reader.conn._lock:
                reader.conn._pg.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
                reader.conn._pg.execute(f"SET TRANSACTION SNAPSHOT '{snapshot}'")
            ready_tools.put(TraverseTools(ontology_tools.OntologyTools(
                reader, ontology_tools.ReadPolicy("facts", {}))))
        # Every worker has imported the snapshot: end and close the leader's transaction
        # immediately so it never sits `idle in transaction` (e.g. on link_marks_vouched)
        # while the worker pool runs for minutes.
        try:
            with leader.conn._lock:
                leader.conn._pg.execute("COMMIT")
        finally:
            leader.close()
            leader = None
        local = threading.local()
        over_lock = threading.Lock()
        over_types: dict[str, set[str]] = {k: set() for k in _SLICE_ROWS}

        def over_for(kind: str) -> tuple[str, ...]:
            with over_lock:
                return tuple(over_types.get(kind, ()))

        def note_over(kind: str, got: Mapping[str, Any]) -> None:
            past = [n for n, (_, h) in got.items() if h is None]
            if past:
                with over_lock:
                    over_types[kind].update(past)

        def tools_here() -> "TraverseTools":
            tools = getattr(local, "tools", None)
            if tools is None:
                tools = local.tools = ready_tools.get_nowait()
                tools._over_for = over_for  # type: ignore[attr-defined]
            return tools

        def ranged(tools: "TraverseTools", key: Any, lo: str | None, hi: str | None,
                   depth: int = 0) -> Any:
            kind = "event" if key == "event_types" else key[1]
            try:
                if key == "event_types":
                    return _range_event_types(tools, lo, hi, collate)
                got = _range_slices(tools, kind, lo, hi, odd, collate)
                note_over(kind, got)
                return got
            except Exception as exc:
                # a part whose hashes spilled past the temp limit is read again as its
                # two halves (rows are not spread evenly over the histogram's ranges)
                if depth >= FACTS_SPLIT_DEPTH or not _over_temp_limit(exc):
                    raise
                middle = _pg_middle_key(tools.store, kind, lo, hi, collate)
                if middle is None:
                    raise
                halves = [ranged(tools, key, lo, middle, depth + 1),
                          ranged(tools, key, middle, hi, depth + 1)]
                return _union_event_types(halves) if key == "event_types" \
                    else _union_slices(halves)

        def run(task: tuple[Any, Any]) -> Any:
            key, span = task
            tools = tools_here()
            with tools.store.lock:
                if span is None:
                    return _fact_value(tools, key)
                return ranged(tools, key, span[0], span[1])

        facts: dict[Any, Any] = {}
        slice_acc: dict[str, dict[str, tuple[dict[str, str], dict[str, str] | None]]] = {
            k: {} for k in _SLICE_ROWS}
        event_acc: tuple[dict[str, set[str]], dict[str, set[str]]] = ({}, {})
        with futures.ThreadPoolExecutor(max_workers=max(1, worker_count),
                                        thread_name_prefix="plx-facts") as pool:
            pending = {pool.submit(run, task): task for task in tasks}
            try:
                for fut in futures.as_completed(pending):
                    key, span = pending.pop(fut)
                    value = fut.result()
                    if span is None:
                        facts[key] = value
                    elif key == "event_types":
                        event_acc = _union_event_types((event_acc, value))
                    else:
                        kind = key[1]
                        merged = _patched_slices(slice_acc[kind], value, None)
                        slice_acc[kind] = merged
                        note_over(kind, merged)
                    del value
            except BaseException:
                for rest in pending:
                    rest.cancel()
                raise
        for kind in _SLICE_ROWS:
            facts[("slices", kind)] = slice_acc[kind]
        if kept_links is not None:
            facts[("slices", "link")] = kept_links
        facts["event_types"] = event_acc
        return identity, facts
    finally:
        to_close = [*readers, *([leader] if leader is not None else [])]
        for reader in to_close:
            try:
                with reader.conn._lock:
                    reader.conn._pg.execute("COMMIT")   # read only: nothing to commit
            except Exception:  # noqa: BLE001 - closing anyway
                pass
            reader.close()


def _trim_heap() -> None:
    """Hand the C heap's free pages back to the system (glibc ``malloc_trim``): a facts
    read builds and drops gigabytes of rows, and without this a host kept its peak
    (measured 2.7-2.8 GB resident after a 7.3 GB peak, 2026-11-08). No-op elsewhere."""
    import gc
    gc.collect()
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):
        pass


def share_facts(store: str | Path, other: str | Path) -> bool:
    """Keep the facts kept beside ``store`` beside ``other`` too, when ``other`` is the same
    file (a hard link: the served path of a generation, or the temporary link a publish
    renames over it). False when there are none or ``other`` is another file."""
    try:
        if not os.path.samefile(store, other):
            return False
        source, target = facts_path(store), facts_path(other)
        if source == target:
            return source.is_file()
        text = source.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    tmp = target.with_name(f".{target.name}.{secrets.token_hex(4)}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, target)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        return False
    _prune_facts(target.parent)
    return True


def _grouped(rows: Iterable[Sequence[Any]]) -> dict[str, tuple[str, ...]]:
    out: dict[str, list[str]] = {}
    for name, value in rows:
        out.setdefault(name, []).append(value)
    return {name: tuple(values) for name, values in out.items()}


# No mention text to weigh (a key, posting or same-record link): as specific as a link is.
_MOST_SPECIFIC = (0, 0, 0)
# The document's own name: a file's name, a message's subject.
_TITLE_FIELDS = frozenset({"row.name", "row.subject"})


def _specificity(row: Mapping[str, Any]) -> tuple[int, int, int]:
    """How specific a link is to the record it names, lowest first: 0 when the mention is
    in the document's name (``PO #PO10002026.PDF``) else 1; how many records of the
    type the document lists (its ``list_file`` count, 0 when it lists fewer); the
    mention's offset. Read from the link's own reason and why_not, no other row."""
    if row["binding_kind"] != "mention":
        return _MOST_SPECIFIC
    mention = next((f for f in _json_list(row["reason"]) if isinstance(f, dict)
                    and f.get("feature") == "identifier_mention"), None)
    if mention is None:
        return (1, 0, 0)
    cites = mention.get("citations")
    field = cites[0].get("field_path") if isinstance(cites, list) and cites \
        and isinstance(cites[0], dict) else mention.get("field_path")
    listed = 0
    why_not = row["why_not"]
    if isinstance(why_not, str) and '"list_file"' in why_not:
        listed = max((f.get("records") for f in _json_list(why_not) if isinstance(f, dict)
                      and f.get("feature") == "list_file"
                      and isinstance(f.get("records"), int)), default=0)
    span = mention.get("span")
    offset = span[0] if isinstance(span, list) and span and isinstance(span[0], int) \
        and not isinstance(span[0], bool) else 0
    return (0 if field in _TITLE_FIELDS else 1, listed, offset)


def _json_list(text: Any) -> list:
    try:
        value = json.loads(text) if isinstance(text, str) else None
    except ValueError:
        return []
    return value if isinstance(value, list) else []


_CITATION_SCHEMA: dict[str, Any] | None = None


def _citation_ok(cite: Any) -> bool:
    """A citation in the frozen ``$defs/value_citation`` shape."""
    global _CITATION_SCHEMA
    if _CITATION_SCHEMA is None:
        _CITATION_SCHEMA = {"$ref": "#/$defs/value_citation",
                            "$defs": load_contracts()["$defs"]}
    return not validate(cite, _CITATION_SCHEMA, root=_CITATION_SCHEMA, limit=1)


def _features(text: Any) -> list[dict] | None:
    items = _json_list(text)
    if not isinstance(text, str):
        return None
    out = []
    for item in items:
        if not isinstance(item, dict) or not _NAME.match(str(item.get("feature", ""))):
            return None
        feature: dict[str, Any] = {"feature": item["feature"],
                                   "agrees": item["agrees"] if isinstance(item.get("agrees"),
                                                                          bool) else None}
        weight = item.get("weight")
        if isinstance(weight, (int, float)) and not isinstance(weight, bool):
            feature["weight"] = weight
        cites = [c for c in item.get("citations", ()) if isinstance(c, dict)
                 and _citation_ok(c)]
        if cites:
            feature["citations"] = [{k: c[k] for k in ("l1_handle", "field_path", "digest",
                                                       "lineage")} for c in cites]
        out.append(feature)
    return out


def _edge(row: Mapping[str, Any], tier: str) -> dict[str, Any] | None:
    reason, why_not = _features(row["reason"]), _features(row["why_not"])
    if (not reason or why_not is None or not _LINK_TYPE.match(row["link_type"] or "")
            or not _OBJECT_ID.match(row["from_object"] or "")
            or not _OBJECT_ID.match(row["to_object"] or "")):
        return None
    if tier != row["tier"]:
        why_not = why_not + [{"feature": "never_authority_lineage", "agrees": None}]
    edge: dict[str, Any] = {"link_id": row["link_id"], "link_type": row["link_type"],
                            "from": row["from_object"], "to": row["to_object"], "tier": tier,
                            "reason": reason, "why_not": why_not}
    markings = sorted(set(_json_list(row["markings"])))
    if markings:
        edge["markings"] = markings
    return edge


_LINK_REVIEWS = frozenset({"accept_link", "reject_link", "allocate"})
# A reviewer as served (``$defs/link_review``): a policy principal, or the ``+``-joined
# principals of a ledger import; any other text is not served.
_REVIEWER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@+/-]{0,199}$")


def link_review(base: OntologyTools, scope: Any, review_id: Any,
                link: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The review behind a reviewed link, as ``scope`` (L8's) may see it at its time (see
    the module docstring): served, ``{"withheld": "not_readable"}`` or ``{"withheld":
    "not_served"}``. ``link``: the projected row, whose reviewer, time and pair the store's
    record must repeat (else not served: the projection and the store disagree)."""
    from operating.ontology_tools_review import _readable, _states
    reviews = base.reviews
    record = (reviews.get(scope.actor.tenant, review_id)
              if reviews is not None and isinstance(review_id, str) else None)
    at = instant(scope.at)
    if record is None or record["decision"] not in _LINK_REVIEWS or record["recorded_at"] > at \
            or not _REVIEWER.fullmatch(str(record["author"].get("principal"))) or (
                link is not None and (
                    link["reviewed_by"] != record["author"]["principal"]
                    or link["reviewed_at"] != record["recorded_at"]
                    or link["link_type"] != record.get("link_type")
                    or {link["from_object"], link["to_object"]}
                    != {record["subject"], record.get("target")})):
        return {"withheld": "not_served"}
    if not _readable(base, scope, record):
        return {"withheld": "not_readable"}
    history = [r for r in reviews.history(scope.actor.tenant, record["subject"])
               if r["recorded_at"] <= at]
    state, reason = _states(base, scope, history).get(review_id, ("unverified", None))
    out: dict[str, Any] = {"review_id": review_id, "decision": record["decision"],
                           "reviewed_by": record["author"]["principal"],
                           "reviewed_at": record["recorded_at"], "state": state}
    if reason is not None:
        out["state_reason"] = reason
    if state == "superseded":   # the decision now in force on its pair, if any
        pair = (record["link_type"], frozenset((record["subject"], record["target"])))
        current = max((r for r in effective(history).values()
                       if (r.get("link_type"), frozenset((r["subject"], r.get("target"))))
                       == pair), key=lambda r: r["seq"], default=None)
        if current is not None:
            out["superseded_by"] = (current["review_id"]
                                    if _readable(base, scope, current) else None)
    return out


class _PageCitations:
    """L8's citation rule (``OntologyTools._trim_citations``, plx.object's) over every edge
    of a page, read once for the page: the cited values of all its edges in one read, and
    the versions of all their ends in one more when an edge cites a cell no stored value
    holds. Each edge is then trimmed by L8's own code against exactly the rows its own
    reads would return (its citations' values, its two ends' versions), so the rule is
    one and the page costs two reads, not two per edge (the value read searches by
    handle: store v7's version key leads with it)."""

    def __init__(self, base: OntologyTools, scope: Any,
                 rows: Sequence[Mapping[str, Any]]) -> None:
        self.base, self.scope = base, scope
        self.ends = sorted({row[end] for row in rows for end in ("from_object", "to_object")})
        pairs = {(c.get("l1_handle"), c.get("field_path"))
                 for row in rows for f in _json_list(row["reason"]) + _json_list(row["why_not"])
                 if isinstance(f, dict) for c in f.get("citations") or ()
                 if isinstance(c, dict)}
        self.rows = base.store.values_by_citation(sorted(pairs, key=repr))
        self.versions: dict[str, Any] | None = None
        # The one store read ``_trim_citations`` makes; any other fails loudly.
        self.store = SimpleNamespace(values_by_citation=self.values_by_citation)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.base, name)

    def values_by_citation(self, pairs: Sequence[tuple[str, str]]) -> list[Any]:
        wanted = set(pairs)
        return [row for row in self.rows if (row["l1_handle"], row["field_path"]) in wanted]

    def _visible_versions(self, scope: Any, ids: Iterable[str]) -> dict[str, Any]:
        if self.versions is None:
            self.versions = self.base._visible_versions(self.scope, self.ends)
        return {oid: self.versions[oid] for oid in ids if oid in self.versions}

    def trim(self, edge: dict[str, Any]) -> dict[str, Any]:
        return OntologyTools._trim_citations(self, self.scope, edge, {edge["from"], edge["to"]})


def _backtrack(keep: set[str], parents: Sequence[Mapping[str, list]], detailed: bool
               ) -> dict[str, tuple[int, str, Any]]:
    """link_id -> (hop, effective tier, row) for the links on paths reaching
    ``keep``: the last hop only (concise) or every hop back to the root (detailed)."""
    chosen: dict[str, tuple[int, str, Any]] = {}
    wanted = set(keep)
    for index in range(len(parents) - 1, -1, -1):
        if not detailed and index < len(parents) - 1:
            break
        previous: set[str] = set()
        for oid in sorted(wanted):
            for tier, row in parents[index].get(oid, ()):
                chosen[row["link_id"]] = (index, tier, row)
                previous.add(row["from_object"] if row["to_object"] == oid
                             else row["to_object"])
        wanted = previous
    return chosen


def with_leads(answer: Any) -> Any:
    """A plx.around answer as a caller that labels leads itself reads it (a PO trail's
    follow-ups, a status card's lead links): its listing followed by what only lead links
    reach (``possibly_related``), each edge keeping its tier. Never for a count: the set,
    hop counts and exact_count stay the solid ones."""
    if not isinstance(answer, Mapping) or not isinstance(answer.get("possibly_related"),
                                                         Mapping):
        return answer
    apart = answer["possibly_related"]
    return dict(answer, objects=list(answer.get("objects") or ()) + list(
        apart.get("objects") or ()), edges=list(answer.get("edges") or ()) + list(
        apart.get("edges") or ()))


def _edges_for(edges: Mapping[str, dict], keep: set[str],
               parents: Sequence[Mapping[str, list]], detailed: bool) -> list[dict]:
    """The shown edges on paths reaching ``keep``, by hop, tier and id."""
    found = [edges[link_id] for link_id in _backtrack(keep, parents, detailed)
             if link_id in edges]
    found.sort(key=lambda e: (e["_hop"], _TIER_RANK[e["tier"]], e["link_id"]))
    return [{k: v for k, v in e.items() if k != "_hop"} for e in found]


def _event_out(row: Mapping[str, Any], relations: Sequence[tuple[str, str]],
               roots: set[str]) -> dict[str, Any] | None:
    citation = {"l1_handle": row["l1_handle"], "field_path": row["field_path"],
                "digest": row["digest"], "lineage": row["lineage"]}
    if not _citation_ok(citation) or not relations or not _LINK_TYPE.match(
            row["event_type"] or ""):
        return None
    if row["time_basis"] == "capture_observed":
        if not (_TIME.match(row["window_start"] or "") and _TIME.match(row["window_end"] or "")):
            return None
    elif not _TIME.match(row["time"] or ""):
        return None
    ordered = sorted(relations, key=lambda r: (r[0] not in roots, r[0], r[1]))
    objects = [{"object_id": oid, "qualifier": q} for oid, q in ordered
               if _NAME.match(q or "") and _OBJECT_ID.match(oid or "")][:MAX_EVENT_OBJECTS]
    if not objects:
        return None
    event: dict[str, Any] = {"event_id": row["event_id"], "event_type": row["event_type"],
                             "time_basis": row["time_basis"], "time": row["time"],
                             "objects": objects, "citation": citation}
    if row["time_basis"] == "capture_observed":
        event["time"] = None
        event["window"] = {"start": row["window_start"], "end": row["window_end"]}
    markings = sorted(set(_json_list(row["markings"])))
    if markings:
        event["markings"] = markings
    return event


def tool_specs(contracts: Mapping[str, Any]) -> list[dict[str, Any]]:
    """MCP tool listings (name, description, inputSchema) for these tools."""
    return [{"name": name, "description": contracts["tools"][name]["description"],
             "inputSchema": _inline_defs(contracts["tools"][name]["input"], contracts),
             "annotations": {"readOnlyHint": True}}
            for name in TOOL_NAMES]


def register(tool_table: MutableMapping[str, dict[str, Any]], tools: TraverseTools) -> None:
    """Add ``plx.around``/``plx.timeline`` to a case host's tool table:
    name -> {name, description, inputSchema, annotations, handler}; ``handler`` is
    ``handler(arguments, actor) -> result``. A name already present is refused."""
    for spec in tool_specs(tools.contracts):
        name = spec["name"]
        if name in tool_table:
            raise ValueError(f"tool already registered: {name}")
        tool_table[name] = dict(spec, handler=(lambda arguments, actor, _n=name:
                                               tools.call(_n, arguments, actor)))


__all__ = ["CAPTURED_AFTER", "DEFAULT_TIER_FLOOR", "GATED_SCHEMES", "HOP_SCAN_CAP", "EVENT_SCAN_CAP",
           "ETL_RECORDED_CLASS", "ORDER_CLASSES", "PERMISSION_LOSSES", "SetRegistry", "TOOL_NAMES",
           "TraverseTools", "WITHHELD",
           "link_review", "order_class", "register", "tool_specs"]


def _incomplete_if(gaps: Sequence[Mapping[str, Any]], completeness: dict[str, Any]
                   ) -> dict[str, Any]:
    """A traversal whose root lost objects (``not_in_projection``,
    ``policy_changed_since_handle``) is never complete; the first gap names why.
    Members first captured after as_known_at (``CAPTURED_AFTER``) were not known at T:
    the answer as known at T stays complete and that gap states how many.
    A root this reader's grants trimmed (``PERMISSION_LOSSES``) gives no total: what it
    reaches is what the reader may see, so an exact count (even 0) would read as whole."""
    lost = [g for g in gaps if g["reason"] != CAPTURED_AFTER]
    if not lost:
        return completeness
    out = dict(completeness)
    if any(g["reason"] in PERMISSION_LOSSES for g in lost):
        out["total"] = None
    if out.get("complete"):
        out.update(complete=False, reason=lost[0]["reason"])
    return out
