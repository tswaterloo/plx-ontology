"""Row-delta updates of the served projection: changed capture rows queryable in minutes.

A generation build re-projects whole relations and copies the whole store (hours). This
module makes the rows the captures changed since the served generation queryable without
building one (architecture action #8):

1. **Changes** (:func:`discover`): the rows each capture holds that the served generation
   did not read, from the generation's own capture marks (``store_meta.source_freshness``
   ``last_capture_id`` per relation). Portal/Sage/FileMaker mirror: ``row_current`` rows
   whose ``capture_id`` is past the relation's mark (a changed row is deleted and inserted
   again, so it has a newer rowid: the scan starts at the first such rowid and each cycle
   continues where the last one stopped), and ``row_removal`` stretches opened or closed
   since the generation was built. Mail: message versions past the generation's
   ``version_id`` and attachment texts recorded since. BC: versions past the mark and
   removals since. Every captured mailbox is read, an excluded person's too (owner
   2026-12-13; the people set keeps their own mailbox the owner's alone,
   ``operating.pg.people_excluded``); no guard: no mail (the set could not mark it).
2. **Closure** (:func:`closure`): every record a full build reads to derive the changed
   records' objects, values, identifiers, links and mentions: the records at the other end
   of each link the served generation holds for them (and every record those links cite,
   so a ``via`` join record comes too), the records their own key and identifier values
   name through the schema's link bindings, every record holding one of their identifiers
   (a link or mention whose target is ambiguous stays ambiguous), the records the changed
   documents mention, and the lineage chains of all of those.
3. **Projection** (:func:`build_delta`): those records are copied, in their capture
   stores' own formats, into small capture files, and the one projector
   (``ontology.project.build_store``) with the one list of build steps
   (``operating.build_steps.post_project``) builds a delta store from them: same code, same
   rows as a full build for the changed records. ``delta_owned`` lists the objects of the
   changed records; only those replace the served generation's, the rest are context.
4. **Publish**: ``<delta dir>/CURRENT.json`` names the delta store and the served
   generation's content digest, replaced atomically; readers
   (``operating.delta_overlay``) apply it only over that generation.

Each cycle rebuilds the delta from every change since the served generation, so a cycle
is idempotent: nothing is applied twice and nothing is lost when one fails. A new served
generation resets the delta (its changes are in it).

**Files** (PDFs, Office files, containers) are read under a budget
(``ontology.reading_budget``, :data:`DOCUMENT_SECONDS`): a cycle reads the files no
layer or generation read before for up to that many seconds, each under
its own time limit, and publishes its rows either way. A file it did not read is pending,
never unreadable: nothing is kept for it, the records holding it are queued (held) and
later cycles take them back a batch at a time (:func:`take_held`), reading on, so a
cycle's work stays its new changes plus that batch (meanwhile the record's rows are
current, the
served generation's document objects stay served, and the layer's ``documents_pending``
meta and ``CURRENT.json``'s ``documents`` say which files and records are pending); a
file that timed out gets a longer limit there,
and after :data:`DOCUMENT_TIMEOUTS` time outs is left to the generation build. What is
read is kept in the delta directory (:func:`kept`) as it is read, so a cycle that is
killed loses none of it, and the next cycle takes in what one left in its work directory
(:func:`sweep`) and removes that directory.

Run: ``python3 -m ontology.delta run --state-dir /data/plx-state [--loop 300]``.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import functools
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import sys
import time
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence
from urllib.parse import unquote
from operating import declared_schema as _schemas
from operating.declared_schema import delta_held as _DELTA_HELD
from operating.declared_schema import delta_state as _DELTA_STATE
from ontology import delta_kept
from ontology import parent_watch
from ontology import worker_peaks

FORMAT = "plx-delta/v1"
POINTER = "CURRENT.json"
# A lookup naming more objects than this is not followed further (counted).
LOOKUP_CAP = 64
# Lineage chains are followed this many hops from a context record.
LINEAGE_DEPTH = 3
# The capture-store sources (``integrations.capture_store``, ``plx-capture-store/v1``): a
# record is ``(kind, path)``, cited ``<scheme>://<path>@<generation>-<capture>``.
STORE_FAMILIES = ("bc", "teams", "mission_control", "meetings")
KIND_FAMILY = {"bc": "bc", "teams_channel": "teams", "teams_chat": "teams",
               "mission_control": "mission_control", "calendar_event": "meetings",
               "planner_task": "meetings", "meeting_transcript": "meetings"}
SCHEME_KIND = {"bc": "bc", "teams-channel": "teams_channel", "teams-chat": "teams_chat",
               "mc": "mission_control", "calendar-event": "calendar_event",
               "planner-task": "planner_task", "meeting-transcript": "meeting_transcript"}
KIND_SCHEME = {kind: scheme for scheme, kind in SCHEME_KIND.items()}
# The shape of ``state.sqlite`` (2: every capture-store record ``(kind, path)``).
STATE_FORMAT = 2
SOURCES = ("portal_api", "graph_mail") + STORE_FAMILIES + ("sharepoint",)
# SharePoint records: a drive item ``("item", drive id, item id)``, cited
# ``sharepoint://<drive>/<item>@<eTag>``, or a list item ``("sharepoint_list", path)``
# of the list-item capture store (``sharepoint-list://<path>@<generation>-<capture>``).
# A served object gaining a link is owned (projected with every partner) up to this many
# links; a hub keeps its served page until the next generation.
BACKLINK_CAP = 400
# A cycle needs at least this much room per record it follows, on top of
# ``PREFLIGHT_FLOOR`` each: lower bounds of the 11-11 catch-up (443k records: a work
# directory past 42 GB while projecting, temp sorts of whole attachment rows 3.8 GB per
# reader before they sorted keys alone, a closure peak of 13.8 GB). Below it the cycle is
# refused before its closure (``preflight``), its records stay open and its checkpoint
# kept, instead of failing "database or disk is full" or out of memory an hour in.
# ``PLX_DELTA_PREFLIGHT=0``: no check.
PREFLIGHT_DISK_PER_RECORD = 80_000
PREFLIGHT_TEMP_PER_RECORD = 2_000
PREFLIGHT_MEMORY_PER_RECORD = 20_000
PREFLIGHT_FLOOR = 1 << 30
# Layers served at once before a cycle folds them itself; the fold
# (``python3 -m ontology.delta compact``, hourly) normally folds them first, apart.
MAX_LAYERS = 48
# Reading captured files in a cycle (``ontology.reading_budget``): files not known yet are
# read for up to this many seconds once its reading starts (``PLX_DELTA_DOCUMENT_SECONDS``;
# 0 or less: unbounded), each for up to ``DOCUMENT_LIMIT`` seconds
# (``PLX_DELTA_DOCUMENT_LIMIT``), a file that timed out before ``DOCUMENT_GROWTH`` times
# longer per time out, and after ``DOCUMENT_TIMEOUTS`` time outs left to the generation
# build. A file not read is pending: the records holding it stay open and the next cycle
# projects them again, so its fields follow its rows a layer later.
DOCUMENT_SECONDS = 120.0
# Records held for a file not read yet wait in a queue (``State.hold``); a cycle takes back
# ``HELD_BATCH`` of them, the longest queued first (``PLX_DELTA_HELD_BATCH``: a fixed
# number, 0: none), less what it already follows, at least a quarter of it. The batch
# doubles while a cycle reads every file of the records it took and halves while it leaves
# most of them, between ``HELD_BATCH_MIN`` and ``HELD_BATCH_MAX``. A cycle's work is its new
# changes and this batch: 11-12 every held record (200k) was followed and projected with
# its closure every cycle, 3.2 h for 24 new changes, while the reading budget read a few
# thousand files.
HELD_BATCH = 2000
# Over a Postgres base a cycle follows at most this many open records (its new changes
# and held ones taken back), those open longest first; the rest stay open for the next
# cycles (``PLX_DELTA_MAX_FOLLOWED``; 0: no cap). 11-13: a 213,931-record catch-up was one
# cycle (667k objects owned, 4 h projecting, 18.8 GB peak) killed by the unit's timeout
# after it published; a 2,107-record cycle the same night peaked at 3.4 GB anonymous
# memory (14 workers' baseline) and projected in 3 min.
MAX_FOLLOWED = 20_000
HELD_BATCH_MIN = 250
HELD_BATCH_MAX = 20000
DOCUMENT_LIMIT = 60.0
DOCUMENT_GROWTH = 4
DOCUMENT_TIMEOUTS = 2
# A work directory whose cycle is gone (its ``.busy`` lock free) is swept this long after
# it was made (the lock is taken just after it is made).
WORK_GRACE = 60.0
# A work directory whose readings could not be taken in is left for later sweeps this many
# days, then removed (disk).
UNADOPTED_DAYS = 2
# Write-stamp properties: a change of these alone is a restamp, not a change
# (``operating.ontology_tools_changes.STAMPS``: the Portal ETL bumps updated_at every run).
STAMP_PROPERTIES = frozenset({"bc_last_modified_at", "fm_modified_at", "portal_updated_at"})
# Source columns that are write stamps: a property reading nothing else is a stamp too,
# whatever its name (the generated relation types name the Portal's ``updated_at``
# column after itself, the domain types call it ``portal_updated_at``).
STAMP_COLUMNS = {"portal_api": frozenset({"updated_at"})}


def _declared_stamps(source: Any, relation: Any) -> list[str]:
    """The write stamps ``ontology/schema/stamps.json`` declares for a source relation
    (``ontology.stamps``): a property reading only those is a stamp too."""
    from ontology.stamps import load
    held = load().get((source, relation))
    return held.names() if held is not None else []


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


from ontology.delta_io import _chunks, _ro  # noqa: E402,F401
from ontology.delta_awaited import AwaitedMixin, awaited_arrivals, projects_as, waits_of  # noqa
from ontology.delta_restamp import Restamps, _restamped, served_captures  # noqa: E402,F401
from ontology.delta_reproject import reproject_requests  # noqa: E402,F401


# --------------------------------------------------------------------------- records

def record_of_handle(handle: str) -> tuple[str, Any] | None:
    """(source family, record key) of an L1 handle: Portal ``(relation, key_json)``, mail
    ``(mailbox, message id)``, BC ``path``; None for a family the delta does not read."""
    if handle.startswith("api://"):
        from integrations.source_mirror import parse_citation
        try:
            relation, key_json, _key, _capture = parse_citation(handle)
        except ValueError:
            return None
        return "portal_api", (relation, key_json)
    if handle.startswith("graph-mail://"):
        rest = handle[len("graph-mail://"):].split("#", 1)[0]
        mailbox, _, tail = rest.partition("/")
        if tail.startswith("person/"):
            # a person's citation (``people_directory``: ``graph-mail://people/person/<key>``
            # for an outside contact, ``<object id>/person/<object id>`` for staff) names
            # no message: no mail record, and ``people`` is no mailbox to decide
            return None
        message = tail.rsplit("@", 1)[0]
        return ("graph_mail", (mailbox, message)) if mailbox and message else None
    scheme, sep, rest = handle.partition("://")
    if scheme == "sharepoint" and sep:
        body = rest.split("#", 1)[0].rsplit("@", 1)[0]
        drive, _, item = body.partition("/")   # quoted in the handle, raw in the capture
        return (("sharepoint", ("item", unquote(drive), unquote(item))) if drive and item
                else None)
    if scheme == "sharepoint-list" and sep:
        path = rest.split("#", 1)[0].rsplit("@", 1)[0]
        return ("sharepoint", ("sharepoint_list", path)) if path else None
    kind = SCHEME_KIND.get(scheme) if sep else None
    if kind is not None:
        path = rest.split("#", 1)[0].rsplit("@", 1)[0]
        return (KIND_FAMILY[kind], (kind, path)) if path else None
    return None


def portal_capture(handle: str) -> tuple[int, str | None] | None:
    """(capture id, minting mirror generation) of a Portal L1 handle; None when not one."""
    from integrations.source_mirror import _parse_handle
    try:
        return _parse_handle(handle)[3:5]
    except ValueError:
        return None


def handle_prefix(source: str, key: Any) -> str:
    """Every L1 handle of the record ``key`` starts with this (and no other record's)."""
    if source == "portal_api":
        from urllib.parse import quote
        relation, key_json = key
        return f"api://{relation}/{quote(key_json, safe='')}@"
    if source == "graph_mail":
        return f"graph-mail://{key[0]}/{key[1]}@"
    if source == "sharepoint":
        from urllib.parse import quote
        return (f"sharepoint://{quote(key[1], safe='')}/{quote(key[2], safe='')}@"
                if key[0] == "item" else f"sharepoint-list://{key[1]}@")
    return f"{KIND_SCHEME[key[0]]}://{key[1]}@"


# --------------------------------------------------------------------------- base

class Base:
    """The served generation, read-only: its marks and the lookups the closure needs.

    ``postgres`` (``PLX_DELTA_BASE_PG=1``): the Postgres ontology instead, the generation
    it holds with every delta layer applied in place (``operating.pg.ontology_delta``):
    the same lookups, read through ``operating.pg.sqlite_compat``, see every change a
    layer brought, so a cycle needs only its own changes and nothing is ever folded."""

    def __init__(self, path: Path, *, postgres: str | None = None,
                 workers: int = 1) -> None:
        self.path = Path(path)
        self.postgres = postgres is not None
        # over Postgres the chunked lookups run ``workers`` statements at a time, each on
        # its own connection (:meth:`_parts`); a SQLite base reads on its one connection
        self._dsn = postgres
        self.workers = max(1, int(workers)) if postgres is not None else 1
        self._pool: Any = None
        self._local: Any = None
        self._extra: list[Any] = []
        if postgres is not None:
            from operating.pg.sqlite_compat import PgCompatConnection
            self.conn = PgCompatConnection(postgres)
            self.conn.row_factory = sqlite3.Row
        else:
            self.conn = _ro(self.path)
        meta = {r["key"]: r["value"] for r in self.conn.execute(
            "SELECT key, value FROM store_meta WHERE key IN ('content_digest', "
            "'source_freshness', 'built_at', 'relation_completeness')")}
        self.digest = meta.get("content_digest")
        self.built_at = meta.get("built_at")
        self.freshness = json.loads(meta.get("source_freshness") or "{}")
        # source family -> the relations the generation's freshness was judged over (its
        # bound relations, ``Projector.relation_completeness``); None when not recorded
        try:
            judged = json.loads(meta.get("relation_completeness") or "null")
        except ValueError:
            judged = None
        self.bound = ({source: frozenset(rels) for source, rels in judged.items()
                       if isinstance(rels, dict)} if isinstance(judged, dict) else None)

    def close(self) -> None:
        if self._pool is not None:
            self._pool.shutdown(wait=True)
            self._pool = None
        for conn in self._extra:
            conn.close()
        self._extra = []
        self.conn.close()

    def _worker_conn(self) -> Any:
        """This lookup thread's own Postgres connection, opened on its first statement."""
        conn = getattr(self._local, "conn", None)
        if conn is None:
            from operating.pg.sqlite_compat import PgCompatConnection
            conn = PgCompatConnection(self._dsn)
            conn.row_factory = sqlite3.Row
            self._local.conn = conn
            self._extra.append(conn)
        return conn

    def _part(self, sql: str, params: Sequence[Any]) -> list[Any]:
        return list(self._worker_conn().execute(sql, params))

    def _parts(self, sql: str, params: Iterable[Sequence[Any]]) -> Iterator[list[Any]]:
        """The rows of ``sql`` run once per parameter tuple, one list per tuple in the
        order given: what the serial loop over the chunks reads, chunk by chunk. Over
        Postgres with ``workers`` > 1 the statements run on that many threads, each on
        its own connection (autocommit, like the base's own: each statement reads its own
        snapshot either way), at most two per thread ahead of the one consumed; a failed
        statement fails the lookup as it would serially. Delta cycle 3 (780k owned):
        the closure's link read alone was 1,077 s of one connection (11-15)."""
        params = list(params)
        if self.workers < 2 or len(params) < 2:
            for one in params:
                yield list(self.conn.execute(sql, one))
            return
        import collections
        from concurrent.futures import ThreadPoolExecutor
        import threading
        if self._pool is None:
            self._local = threading.local()
            self._pool = ThreadPoolExecutor(self.workers, thread_name_prefix="delta-lookup")
        ahead: collections.deque[Any] = collections.deque()
        todo = iter(params)
        try:
            for one in todo:
                ahead.append(self._pool.submit(self._part, sql, one))
                if len(ahead) >= 2 * self.workers:
                    break
            while ahead:
                rows = ahead.popleft().result()
                for one in todo:
                    ahead.append(self._pool.submit(self._part, sql, one))
                    break
                yield rows
        finally:
            for future in ahead:
                future.cancel()

    def meta_digest(self) -> str:
        """Digest of every ``store_meta`` row: what the base holds changes it (a layer
        applied, a migration, a load)."""
        import hashlib
        rows = sorted((str(r[0]), str(r[1])) for r in self.conn.execute(
            "SELECT key, value FROM store_meta"))
        return hashlib.sha256(json.dumps(rows).encode("utf-8")).hexdigest()

    def mark(self, source: str, relation: str) -> int | None:
        entry = (self.freshness.get(source) or {}).get(relation) or {}
        value = entry.get("last_capture_id")
        return int(value) if isinstance(value, int) else None

    def objects_of(self, source: str, keys: Iterable[Any]) -> dict[str, Any]:
        """object id -> record key, for the served objects of these records (an object
        of several records: the last of ``keys``). One read per 500 records: one per
        record was ~1 ms each over Postgres, minutes of a catch-up's closure (11-11)."""
        keys = list(keys)
        prefixes = [handle_prefix(source, key) for key in keys]
        held: dict[str, set[str]] = {}
        for rows in self._parts(
                "SELECT DISTINCT p.value, v.object_id FROM json_each(?) p JOIN "
                "object_versions v ON v.l1_handle >= p.value AND v.l1_handle < "
                "p.value || ?", ((json.dumps(list(part)), "\U0010ffff")
                                 for part in _chunks(sorted(set(prefixes))))):
            for prefix, oid in rows:
                held.setdefault(prefix, set()).add(oid)
        out: dict[str, Any] = {}
        for key, prefix in zip(keys, prefixes):
            for oid in held.get(prefix, ()):
                out[oid] = key
        return out

    def links_of(self, object_ids: Sequence[str]) -> list[sqlite3.Row]:
        rows: list[sqlite3.Row] = []
        for part in self._parts(
                "SELECT link_type, from_object, to_object, evidence_handles FROM links "
                "WHERE from_object IN (SELECT value FROM json_each(?)) UNION ALL "
                "SELECT link_type, from_object, to_object, evidence_handles FROM links "
                "WHERE to_object IN (SELECT value FROM json_each(?))",
                ((ids, ids) for ids in (json.dumps(list(part))
                                        for part in _chunks(list(object_ids))))):
            rows.extend(part)
        return rows

    def typed_links(self, object_ids: Sequence[str], link_types: Iterable[str]
                    ) -> list[sqlite3.Row]:
        """(link_type, from_object, to_object) of the links of these types either end of
        which is one of these objects: the stored columns, no packed text, and by the
        (end, type) indexes, so a hub's other links are never read (a lineage step
        reading a person's every link through ``links`` took most of a cycle, 11-11)."""
        types = json.dumps(sorted(set(link_types)))
        rows: list[sqlite3.Row] = []
        for part in self._parts(
                "SELECT link_type, from_object, to_object FROM link_rows WHERE from_object "
                "IN (SELECT value FROM json_each(?)) AND link_type IN (SELECT value FROM "
                "json_each(?)) UNION ALL SELECT link_type, from_object, to_object FROM "
                "link_rows WHERE to_object IN (SELECT value FROM json_each(?)) AND link_type "
                "IN (SELECT value FROM json_each(?))",
                ((ids, types, ids, types) for ids in (json.dumps(list(part))
                                                      for part in _chunks(list(object_ids))))):
            rows.extend(part)
        return rows

    def handles_of(self, object_ids: Iterable[str]) -> dict[str, str]:
        """object id -> one L1 handle of it (its records are found from it)."""
        out: dict[str, str] = {}
        for rows in self._parts(
                "SELECT object_id, l1_handle FROM object_versions WHERE object_id IN "
                "(SELECT value FROM json_each(?))",
                ((json.dumps(list(part)),) for part in _chunks(sorted(set(object_ids))))):
            for row in rows:
                out.setdefault(row[0], row[1])
        return out

    def exists(self, object_ids: Sequence[str]) -> set[str]:
        found: set[str] = set()
        for rows in self._parts(
                "SELECT object_id FROM objects WHERE object_id IN "
                "(SELECT value FROM json_each(?))",
                ((json.dumps(list(part)),) for part in _chunks(list(object_ids)))):
            found.update(r[0] for r in rows)
        return found

    def holders(self, keys: Iterable[tuple[str, str]], binding: str | None = None
                ) -> tuple[set[str], int]:
        """Objects holding one of these (kind, normalized) identifiers (of ``binding``),
        and how many lookups named more than ``LOOKUP_CAP`` (not followed)."""
        out: set[str] = set()
        capped = 0
        by_kind: dict[str, set[str]] = {}
        for kind, normalized in keys:
            by_kind.setdefault(kind, set()).add(normalized)
        # one read per kind and 500 values (a cycle looks up ~10^5-10^6 identifiers: one
        # round trip each was most of its closure, 11-11), each value's holders still
        # read no further than the cap + 1
        for rows in self._parts(
                "SELECT j.value, (SELECT json_group_array(h.object_id) FROM (SELECT "
                "DISTINCT i.object_id FROM identifiers i JOIN objects o ON "
                "o.object_id = i.object_id WHERE i.normalized = j.value AND "
                "i.identifier_kind = ? AND (? IS NULL OR o.binding_id = ?) LIMIT ?) h) "
                "FROM json_each(?) j",
                ((kind, binding, binding, LOOKUP_CAP + 1, json.dumps(list(part)))
                 for kind in sorted(by_kind)
                 for part in _chunks(sorted(by_kind[kind], key=str)))):
            for _value, held in rows:
                found = json.loads(held) if held else []
                if len(found) > LOOKUP_CAP:
                    capped += 1
                    continue
                out.update(found)
        return out, capped

    def degree(self, object_ids: Iterable[str], cap: int) -> dict[str, int]:
        """object id -> how many links it holds (either end), counted up to ``cap`` + 1
        per end: a caller asks only whether an object holds more than ``cap``, so a hub
        (160k links on a person) costs ``cap`` + 1 index entries per end, not its whole
        page; 500 objects a round trip."""
        out: dict[str, int] = {}
        for rows in self._parts(
                "SELECT j.value, (SELECT COUNT(*) FROM (SELECT 1 FROM link_rows WHERE "
                "from_object = j.value LIMIT ?)) + (SELECT COUNT(*) FROM (SELECT 1 FROM "
                "link_rows WHERE to_object = j.value LIMIT ?)) FROM json_each(?) j",
                ((cap + 1, cap + 1, json.dumps(list(part)))
                 for part in _chunks(sorted(set(object_ids))))):
            for row in rows:
                out[row[0]] = row[1]
        return out

    def identifiers_of(self, object_ids: Sequence[str]) -> set[tuple[str, str]]:
        out: set[tuple[str, str]] = set()
        for rows in self._parts(
                "SELECT identifier_kind, normalized FROM identifiers WHERE object_id IN "
                "(SELECT value FROM json_each(?)) AND superseded_at IS NULL",
                ((json.dumps(list(part)),) for part in _chunks(list(object_ids)))):
            out.update((r[0], r[1]) for r in rows)
        return out


LOOKUP_WORKERS_ENV = "PLX_DELTA_LOOKUP_WORKERS"
# Postgres connections the closure's and mention reads' lookups use at once (one each per
# thread; the server composes each link's text, so its cores do the work)
DEFAULT_LOOKUP_WORKERS = 8


def lookup_workers(environ: Mapping[str, str]) -> int:
    """The connections a Postgres base reads its chunked lookups on: ``PLX_DELTA_LOOKUP_
    WORKERS`` (1 reads serially), else at most ``DEFAULT_LOOKUP_WORKERS`` and the cores
    less two. A value that is not a whole number from 1 to 64 refuses the cycle."""
    raw = environ.get(LOOKUP_WORKERS_ENV)
    if raw is None or raw.strip() == "":
        return max(1, min(DEFAULT_LOOKUP_WORKERS, (os.cpu_count() or 2) - 2))
    raw = raw.strip()
    if not raw.isdigit() or not 1 <= int(raw) <= 64:
        raise ValueError(f"{LOOKUP_WORKERS_ENV}_invalid")
    return int(raw)


def served_store(state_dir: Path) -> Path:
    return state_dir / "projection" / "ontology.sqlite"


def pg_base_enabled(environ: Mapping[str, str]) -> bool:
    """Whether a cycle projects against the Postgres ontology (``Base(postgres=)``):
    ``PLX_DELTA_BASE_PG=1``, or Postgres the only store (``PLX_ONTOLOGY_PG=only``: no
    SQLite generation need exist; ``PLX_DELTA_BASE_PG=0`` cannot override that, a
    cycle never reads a generation nobody serves). In mode 1 (``PLX_ONTOLOGY_PG=1``) the
    SQLite generation stays the base unless asked: over Postgres the pointer keeps only
    ``PG_KEPT_LAYERS`` layers, so a SQLite overlay reader's answers say they are partial
    (``partial`` in the pointer)."""
    # ``operating.pg.ontology_reader.pg_only``, read here without importing the read tools
    return environ.get("PLX_DELTA_BASE_PG") == "1" or environ.get("PLX_ONTOLOGY_PG") == "only"


# --------------------------------------------------------------------------- state

# ``changed.closed``: open (a cycle follows it), done (a layer holds it as it reads now) or
# held (a layer holds its rows, a file it holds is not read yet: queued, :meth:`State.take`)
OPEN, DONE, HELD = 0, 1, 2


class State(AwaitedMixin):
    """``<delta dir>/state.sqlite``: the served generation the changes are counted from,
    each capture's scan position and every changed record since that generation; beside
    it ``held.sqlite``, the files each held record waits on."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.held_path = path.with_name("held.sqlite")
        self._held: sqlite3.Connection | None = None
        self.conn = sqlite3.connect(path, timeout=60, isolation_level=None)
        self.conn.execute("PRAGMA journal_mode=WAL")
        _schemas.apply(self.conn, _DELTA_STATE)
        # a changed record's input mark (``add``): a state written before it has none,
        # so its records are each taken once more and marked then
        if "mark" not in {r[1] for r in self.conn.execute("PRAGMA table_info(changed)")}:
            self.conn.execute("ALTER TABLE changed ADD COLUMN mark TEXT")
        if self.get("state_format") != STATE_FORMAT:
            self._upgrade()

    def _upgrade(self) -> None:
        """A state written before every capture-store record was ``(kind, path)``: a BC
        record kept as its path alone becomes ``["bc", path]`` in every table (one key
        shape per source, so keys sort and bind alike)."""
        with self.transaction():
            for table in ("changed", "context", "owned"):
                rows = self.conn.execute(
                    f"SELECT rowid, key FROM {table} WHERE source IN "
                    f"({', '.join('?' * len(STORE_FAMILIES))}) AND key NOT LIKE '[%'",
                    STORE_FAMILIES).fetchall()
                for rowid, key in rows:
                    path = json.loads(key)
                    upgraded = json.dumps(["bc", path]) if isinstance(path, str) else None
                    if upgraded is None:
                        self.conn.execute(f"DELETE FROM {table} WHERE rowid = ?", (rowid,))
                        continue
                    if table == "owned":
                        self.conn.execute("UPDATE owned SET key = ? WHERE rowid = ?",
                                          (upgraded, rowid))
                    else:   # the upgraded key may be held already (the newer shape)
                        self.conn.execute(f"UPDATE OR IGNORE {table} SET key = ? WHERE "
                                          "rowid = ?", (upgraded, rowid))
                        self.conn.execute(f"DELETE FROM {table} WHERE rowid = ? AND key = ?",
                                          (rowid, key))
            self.put("state_format", STATE_FORMAT)

    def held_files(self) -> sqlite3.Connection:
        """``held.sqlite`` (opened on first use): ``files`` (source, key, digest)."""
        if self._held is None:
            conn = sqlite3.connect(self.held_path, timeout=60, isolation_level=None)
            conn.execute("PRAGMA journal_mode=WAL")
            _schemas.apply(conn, _DELTA_HELD)
            self._held = conn
        return self._held

    def close(self) -> None:
        if self._held is not None:
            self._held.close()
            self._held = None
        self.conn.close()

    def get(self, name: str) -> Any:
        row = self.conn.execute("SELECT value FROM meta WHERE name = ?", (name,)).fetchone()
        return None if row is None else json.loads(row[0])

    def put(self, name: str, value: Any) -> None:
        self.conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (name, json.dumps(value)))

    def reset(self, digest: str) -> None:
        self.conn.execute("DELETE FROM changed")
        self.conn.execute("DELETE FROM context")
        self.conn.execute("DELETE FROM owned")
        self.conn.execute("DELETE FROM slow")
        self.conn.execute("DELETE FROM awaited")
        self.conn.execute("DELETE FROM meta")
        self.held_files().execute("DELETE FROM files")
        self.put("base_digest", digest)
        self.put("state_format", STATE_FORMAT)

    def add(self, source: str, keys: Iterable[Any],
            marks: Mapping[Any, str] | None = None, *, keep_place: bool = False) -> int:
        """Open ``keys`` (a record changed again is followed and projected again: its
        newest version); the number of records opened or reopened.

        ``marks``: each record's input mark as discovery read it (the capture version it
        was found at, its removal stretches...). A record already held under the same mark
        is not reopened: what its layer projected is what it still reads (a discovery
        scan that sees the same version or the same removal again, cycle after cycle,
        changes nothing). A record added without a mark is always reopened.

        ``keep_place``: a record already held keeps its time (the earlier one), so asking
        again every cycle never sends it behind the records opened since; the cycle cap
        takes the records open longest (REPROJ-1115b: the reproject queue, asked again
        each cycle, went to the back every time and never drained)."""
        now = _now()
        before = self.conn.total_changes
        marks = marks or {}
        seen = "min(changed.seen_at, excluded.seen_at)" if keep_place else "excluded.seen_at"
        self.conn.executemany("INSERT INTO changed (source, key, seen_at, mark) "
                              "VALUES (?, ?, ?, ?) "
                              "ON CONFLICT (source, key) DO UPDATE SET closed = 0, "
                              f"seen_at = {seen}, mark = excluded.mark "
                              "WHERE excluded.mark IS NULL OR changed.mark IS NULL "
                              "OR changed.mark != excluded.mark",
                              [(source, json.dumps(k), now, marks.get(k)) for k in keys])
        return self.conn.total_changes - before

    def marks(self, source: str) -> dict[Any, str | None]:
        """Every record of ``source`` held as changed, with its input mark (None: none)."""
        # add and hold serialize tuple keys as JSON arrays without surrounding
        # whitespace. Decode those directly, but never accept just a prefix.
        # Keep json.loads for other shapes and legacy encodings.
        decode = json.JSONDecoder().raw_decode
        found = {}
        for raw, mark in self.conn.execute(
                "SELECT key, mark FROM changed WHERE source = ?", (source,)):
            if isinstance(raw, str) and raw.startswith("["):
                value, end = decode(raw)
                if end != len(raw):
                    value = json.loads(raw)
            else:
                value = json.loads(raw)
            found[_tuple(value)] = mark
        return found

    def marks_for(self, source: str, keys: Sequence[Any]) -> dict[Any, str | None]:
        """Only the candidate records' marks, including held and closed rows.
        Match the stored key encoding of add and hold. A NULL mark is distinct
        from a key never seen, which is compared with the generation instead."""
        found = {}
        for batch in _chunks(keys):
            encoded = [json.dumps(k) for k in batch]
            slots = ",".join("?" for _ in encoded)
            for raw, mark in self.conn.execute(
                    f"SELECT key, mark FROM changed WHERE source = ? AND key IN ({slots})",
                    (source, *encoded)):
                found[_tuple(json.loads(raw))] = mark
        return found

    def restamp_marks(self, source: str, candidates: Sequence[Any]) -> dict[Any, str | None]:
        """Look up marks for restamping. May include non-candidates on a dense scan."""
        if not candidates:
            return {}
        # Each point lookup probes the key index and then the table for the mark.
        # Walk at most that many source index entries plus one, without fetching
        # any table rows. Only the read plan depends on this estimate.
        more = self.conn.execute(
            "SELECT 1 FROM changed WHERE source = ? LIMIT 1 OFFSET ?",
            (source, 2 * len(candidates))).fetchone()
        if more is None:
            return self.marks(source)
        return self.marks_for(source, candidates)

    def settle_marks(self, source: str, marks: Mapping[Any, str]) -> None:
        """Closed records with no mark take these (the baseline a restamp was judged by)."""
        self.conn.executemany(
            "UPDATE changed SET mark = ? WHERE source = ? AND key = ? AND mark IS NULL "
            "AND closed = 1", [(mark, source, json.dumps(k)) for k, mark in marks.items()])

    def counts(self) -> dict[str, int]:
        """source -> records held as changed since the generation (every state)."""
        found = dict(self.conn.execute("SELECT source, count(*) FROM changed GROUP BY source"))
        return {s: int(found.get(s, 0)) for s in SOURCES}

    def open_count(self, sources: Iterable[str] = SOURCES) -> int:
        wanted = json.dumps(sorted(sources))
        return int(self.conn.execute(
            "SELECT count(*) FROM changed WHERE closed = 0 AND source IN (SELECT value FROM "
            "json_each(?))", (wanted,)).fetchone()[0])

    def queued(self) -> dict[str, list[Any]]:
        """source -> the held records waiting in the queue (oldest first)."""
        out: dict[str, list[Any]] = {}
        for source, key in self.conn.execute(
                "SELECT source, key FROM changed WHERE closed = ? ORDER BY seen_at, source, "
                "key", (HELD,)):
            out.setdefault(source, []).append(_tuple(json.loads(key)))
        return out

    def take(self, count: int, sources: Iterable[str] = SOURCES) -> dict[str, list[Any]]:
        """Open again the ``count`` held records queued longest (of ``sources``): this
        cycle projects them, reading their files; one still held after it goes to the back
        of the queue (:meth:`hold`)."""
        if count <= 0:
            return {}
        rows = self.conn.execute(
            "SELECT source, key FROM changed WHERE closed = ? AND source IN (SELECT value "
            "FROM json_each(?)) ORDER BY seen_at, source, key LIMIT ?",
            (HELD, json.dumps(sorted(sources)), int(count))).fetchall()
        with self.transaction():
            self.conn.executemany("UPDATE changed SET closed = 0 WHERE source = ? AND key = ? "
                                  "AND closed = ?", [(s, k, HELD) for s, k in rows])
        out: dict[str, list[Any]] = {}
        for source, key in rows:
            out.setdefault(source, []).append(_tuple(json.loads(key)))
        return {s: sorted(v, key=_order) for s, v in out.items()}

    def oldest_open(self, count: int, sources: Iterable[str]) -> dict[str, set[str]]:
        """source -> the JSON keys of the ``count`` open records of ``sources`` open
        longest (``seen_at``, then source and key: the same records while none changes)."""
        out: dict[str, set[str]] = {}
        for source, key in self.conn.execute(
                "SELECT source, key FROM changed WHERE closed = ? AND source IN (SELECT value "
                "FROM json_each(?)) ORDER BY seen_at, source, key LIMIT ?",
                (OPEN, json.dumps(sorted(sources)), int(count))):
            out.setdefault(source, set()).add(key)
        return out

    def hold(self, held: Mapping[str, Mapping[Any, Iterable[str]]],
             projected: Mapping[str, Iterable[Any]]) -> None:
        """Queue the records a layer holds whose files (``held``: source -> key -> digests)
        it has not read: rows current, files pending. A record the cycle closed (or never
        held) is queued; one changed again meanwhile stays open, for the next cycle. The
        files of every record the layer projected (``projected``) are replaced by what it
        left pending."""
        now = _now()
        self.conn.executemany(
            "INSERT INTO changed (source, key, seen_at, closed) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (source, key) DO UPDATE SET closed = excluded.closed, "
            "seen_at = excluded.seen_at WHERE changed.closed = 1",
            [(source, json.dumps(k), now, HELD) for source, keys in held.items()
             for k in sorted(keys, key=_order)])
        files = self.held_files()
        files.execute("BEGIN IMMEDIATE")
        try:
            for source, keys in projected.items():
                files.executemany("DELETE FROM files WHERE source = ? AND key = ?",
                                  [(source, json.dumps(k)) for k in keys])
            files.executemany("INSERT OR IGNORE INTO files VALUES (?, ?, ?)",
                              [(source, json.dumps(k), d) for source, keys in held.items()
                               for k, digests in keys.items() for d in sorted(set(digests))])
        except BaseException:
            files.execute("ROLLBACK")
            raise
        files.execute("COMMIT")

    def pending_files(self, projected: Mapping[str, Iterable[Any]],
                      held: Mapping[str, Mapping[Any, Iterable[str]]]) -> int:
        """Distinct files pending once a layer projecting ``projected`` and holding ``held``
        publishes: those the other held records wait on, and the layer's own."""
        files = self.held_files()
        own = {d for keys in held.values() for digests in keys.values() for d in digests}
        files.execute("CREATE TEMP TABLE IF NOT EXISTS projected_now (source TEXT, key TEXT, "
                      "PRIMARY KEY (source, key))")
        try:
            files.executemany("INSERT OR IGNORE INTO temp.projected_now VALUES (?, ?)",
                              [(s, json.dumps(k)) for s, keys in projected.items()
                               for k in keys])
            others = {r[0] for r in files.execute(
                "SELECT DISTINCT digest FROM files f WHERE NOT EXISTS (SELECT 1 FROM "
                "temp.projected_now p WHERE p.source = f.source AND p.key = f.key)")}
        finally:
            files.execute("DROP TABLE IF EXISTS temp.projected_now")
        return len(others | own)

    def changed(self, source: str, *, open_only: bool = False, done_only: bool = False
                ) -> list[Any]:
        return [_tuple(json.loads(r[0])) for r in self.conn.execute(
            "SELECT key FROM changed WHERE source = ? AND (? = 0 OR closed = 0) "
            "AND (? = 0 OR closed = 1) ORDER BY key",
            (source, int(open_only), int(done_only)))]

    @contextlib.contextmanager
    def transaction(self) -> Iterator[None]:
        if self.conn.in_transaction:
            yield
            return
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    def opened(self, source: str, keys: Iterable[Any]) -> dict[str, list[Any]]:
        """(seen_at, mark) of each of these open records, by its JSON key: what a cycle
        read them as; a record changed again since is reopened under another."""
        out: dict[str, list[Any]] = {}
        for part in _chunks([json.dumps(k) for k in keys]):
            for key, seen, mark in self.conn.execute(
                    "SELECT key, seen_at, mark FROM changed WHERE source = ? AND closed = 0 "
                    "AND key IN (SELECT value FROM json_each(?))", (source, json.dumps(part))):
                out[key] = [seen, mark]
        return out

    def close_over(self, records: Mapping[str, Iterable[Any]],
                   closed: Mapping[str, Iterable[Any]],
                   read: Mapping[str, Mapping[str, Sequence[Any]]] | None = None) -> None:
        """Keep the closure of the changed records a published layer holds, and mark them
        done: a record's closure is read from the served generation once. ``read``
        (:meth:`opened`, per source): a record is closed only as the cycle read it; one
        changed again meanwhile stays open, for the next cycle to follow."""
        for source, keys in records.items():
            self.conn.executemany("INSERT OR IGNORE INTO context VALUES (?, ?)",
                                  [(source, json.dumps(k)) for k in keys])
        for source, keys in closed.items():
            if read is None:
                self.conn.executemany(
                    "UPDATE changed SET closed = 1 WHERE source = ? AND key = ?",
                    [(source, json.dumps(k)) for k in keys])
                continue
            held = read.get(source, {})
            self.conn.executemany(
                "UPDATE changed SET closed = 1 WHERE source = ? AND key = ? AND "
                "seen_at = ? AND mark IS ?",
                [(source, key, *held[key]) for key in map(json.dumps, keys) if key in held])

    def remember_owned(self, owned: Mapping[str, tuple[str, Any]]) -> None:
        self.conn.executemany("INSERT OR REPLACE INTO owned VALUES (?, ?, ?)",
                              [(oid, src, json.dumps(key)) for oid, (src, key) in owned.items()])

    def owned_records(self, object_ids: Iterable[str]) -> dict[str, tuple[str, Any]]:
        out = {}
        for part in _chunks(sorted(set(object_ids))):
            for row in self.conn.execute(
                    "SELECT object_id, source, key FROM owned WHERE object_id IN "
                    "(SELECT value FROM json_each(?))", (json.dumps(list(part)),)):
                out[row[0]] = (row[1], _tuple(json.loads(row[2])))
        return out

    def timed_out(self, digests: Iterable[str]) -> None:
        """Count one more time out of each of these files (read longer next time)."""
        self.conn.executemany("INSERT INTO slow VALUES (?, 1) ON CONFLICT (digest) DO "
                              "UPDATE SET timeouts = timeouts + 1",
                              [(d,) for d in sorted(set(digests))])

    def document_limits(self, limit: float) -> dict[str, float]:
        """digest -> seconds a file that timed out before may take (0: left to the
        generation build)."""
        return {d: (0.0 if n >= DOCUMENT_TIMEOUTS else limit * DOCUMENT_GROWTH ** n)
                for d, n in self.conn.execute("SELECT digest, timeouts FROM slow")}

    def context(self, source: str) -> set[Any]:
        return {_tuple(json.loads(r[0])) for r in self.conn.execute(
            "SELECT key FROM context WHERE source = ?", (source,))}


def _tuple(value: Any) -> Any:
    return tuple(value) if isinstance(value, list) else value


def _order(key: Any) -> tuple[bool, str]:
    """A total order over record keys of mixed shapes (a text key beside a tuple key in
    one source made a cycle fail with ``'<' not supported``)."""
    return (isinstance(key, (tuple, list)), repr(key))


# --------------------------------------------------------------------------- discovery

def _first_after(conn: sqlite3.Connection, table: str, column: str, after: str) -> int:
    """The first rowid of an append-only ``table`` whose ``column`` is past ``after``."""
    low = 0
    high = (conn.execute(f"SELECT MAX(rowid) FROM {table}").fetchone()[0] or 0) + 1
    while low < high:
        mid = (low + high) // 2
        row = conn.execute(f"SELECT {column} FROM {table} WHERE rowid >= ? ORDER BY rowid "
                           "LIMIT 1", (mid,)).fetchone()
        if row is not None and row[0] > after:
            high = mid
        else:
            low = mid + 1
    return low


def _first_rowid(conn: sqlite3.Connection, floor: int) -> int:
    """The first ``row_current`` rowid whose capture is past ``floor`` (rows are inserted
    in capture order: a changed row is deleted and inserted again)."""
    low = 0
    high = (conn.execute("SELECT MAX(rowid) FROM row_current").fetchone()[0] or 0) + 1
    while low < high:
        mid = (low + high) // 2
        row = conn.execute("SELECT capture_id FROM row_current WHERE rowid >= ? "
                           "ORDER BY rowid LIMIT 1", (mid,)).fetchone()
        if row is not None and row[0] > floor:
            high = mid
        else:
            low = mid + 1
    return low


def _first_in_flight(conn: sqlite3.Connection) -> int | None:
    """The lowest capture the mirror holds in progress (``capture_state``), None when none
    is or the mirror keeps no capture state (an older mirror: its captures are written
    whole, in capture order)."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND "
                    "name = 'capture_state'").fetchone() is None:
        return None
    return conn.execute("SELECT MIN(capture_id) FROM capture_state "
                        "WHERE state = 'in_progress'").fetchone()[0]


def portal_changes(mirror: Path, base: Base, state: State, plan: "Plan", *,
                   workers: int = 1) -> int:
    bound = plan.relations("portal_api")
    conn = _ro(mirror)
    try:
        marks = {rel: base.mark("portal_api", rel) for rel in bound}
        # rows are scanned from the first one past the capture cursor (a rowid is not a
        # cursor: the last row deleted and inserted again keeps it)
        seen = state.get("portal_capture")
        if seen is None:
            known = [m for m in marks.values() if m is not None]
            seen = min(known) if known else 0
        start = _first_rowid(conn, seen)
        keys: set[tuple[str, str]] = set()
        captured: dict[tuple[str, str], int] = {}   # each key's newest version found
        newest = seen
        # The captures in progress and the rows, one snapshot. A capture's id is taken when
        # it starts and its rows are written when it ends, so captures end out of id order:
        # one still running (12-14: sage.ap_tcr 19:31-23:05) writes rows of a lower id
        # after a later capture's. The cursor never passes a capture in progress, so every
        # row written after this scan is of a capture past it and the next scan's start
        # (``_first_rowid``) lands at or before it (12-14: two Sage invoice-line captures
        # written behind the cursor were never read; 18 invoices served without lines).
        conn.execute("BEGIN")
        try:
            in_flight = _first_in_flight(conn)
            for row in conn.execute("SELECT relation, key_json, capture_id FROM row_current "
                                    "WHERE rowid >= ?", (start,)):
                newest = max(newest, row[2])
                if row[0] not in bound or row[1] is None:
                    continue
                mark = marks.get(row[0])
                if row[2] > (-1 if mark is None else mark):
                    key = (row[0], row[1])
                    keys.add(key)
                    captured[key] = max(captured.get(key, row[2]), row[2])
        finally:
            if conn.in_transaction:
                conn.execute("COMMIT")
        cursor = newest if in_flight is None else min(newest, in_flight - 1)
        # removal stretches opened or closed since the generation may have read the mirror
        # (``read_since``: its build time is later than its reads; a stretch found again
        # under the same mark reopens nothing)
        since = read_since(base, "portal_api")
        stretches: dict[tuple[str, str], list[list[Any]]] = {}
        # An absence a key scan opened (``integrations.source_mirror_absence``: one start,
        # the scan's close time, for every key it found gone) is not followed record by
        # record: ``operating.pg.mass_removal`` applies a scan's removals set-based (12-09:
        # one scan found 2.6M and one 6.6M gone keys; at MAX_FOLLOWED a cycle they would
        # have held every other change back for days). Once it ends (the key came back)
        # the stretch is followed as any other.
        for row in conn.execute(
                "SELECT relation, key_json, basis, since, until FROM row_removal WHERE "
                "(since > ? OR until > ?) AND NOT (until IS NULL AND basis = ? AND "
                "json_array(relation, since) IN (SELECT value FROM json_each(?)))",
                (since, since, KEY_SCAN_BASIS,
                 json.dumps(key_scan_starts(conn), separators=(",", ":")))):
            if row[0] in bound:
                keys.add((row[0], row[1]))
                stretches.setdefault((row[0], row[1]), []).append(list(row[2:]))
        for key in sorted(stretches):   # a mark names the version, whichever scan found it
            if key not in captured:
                captured[key] = conn.execute(
                    "SELECT MAX(capture_id) FROM row_current WHERE relation = ? AND "
                    "key_json = ?", key).fetchone()[0]
        # A row whose every field the ontology reads (write stamps aside) equals the
        # version the served generation holds is restamped (the Portal ETL bumps
        # updated_at on every run): the served objects already say what it says. A record
        # a layer already holds is compared with the version that layer was made from
        # (its mark), so an ETL run that restamps it again projects nothing.
        # A removal is never a restamp. Only candidates consume marks, even
        # when the cheaper read plan returns the whole source map.
        candidates = (sorted(key for key in keys if key not in stretches)
                      if stretches else sorted(keys))
        held = state.restamp_marks("portal_api", candidates)
        # A record opened without a discovery mark (reproject queue, back-link) is
        # judged against the version served for it (``delta_restamp.served_captures``).
        unmarked = [key for key in candidates if key in held and held[key] is None]
        served = served_captures(base, conn, unmarked) if unmarked else {}
        restamped = set()
        settled: dict[tuple[str, str], str] = {}
        has_reason = any(r[1] == "reason" for r in conn.execute("PRAGMA table_info(capture)"))
        checks = Restamps(state, plan, has_reason)
        # Each candidate's comparison (``Restamps.same_many``: at once by worker
        # processes when there are many, each over its own key; 12-15 a Portal ETL run
        # restamps 5,682 orders and 305k order lines at once), then decided in order.
        jobs: list[tuple[tuple[str, str], int | None, int]] = []
        baseline: dict[tuple[str, str], int] = {}
        for key in candidates:
            if key not in held:
                jobs.append((key, marks.get(key[0]), captured[key]))
                continue
            was = _mark_capture(held[key])
            if was is None:
                was = served.get(key)
            if was is not None and key in captured:
                baseline[key] = was
                if captured[key] > was:
                    jobs.append((key, was, captured[key]))
        same = dict(zip((job[0] for job in jobs),
                        checks.same_many(conn, mirror, jobs, workers=workers)))
        for key in candidates:
            if key not in held:
                if same[key]:
                    restamped.add(key)
                continue
            if key in baseline and (captured[key] <= baseline[key] or same[key]):
                restamped.add(key)
                if held[key] is None:   # the baseline it was judged by, kept as its mark
                    settled[key] = json.dumps([baseline[key], []])
        found = sorted(keys - restamped, key=_order)
        input_marks = {key: json.dumps([captured.get(key),
                                        sorted(stretches.get(key, []), key=str)])
                       for key in found}
        with state.transaction():   # the keys and the cursor past them, at once
            checks.save()
            state.settle_marks("portal_api", settled)
            # this scan's count, for the cycle report (``discover``)
            state.put("portal_unmarked", {"judged": len(unmarked), "served": len(served),
                                          "settled": len(settled)})
            state.put("portal_restamped", (state.get("portal_restamped") or 0) + len(restamped))
            state.put("portal_compared", dict(checks.compared, restamped=len(restamped)))
            state.put("portal_capture", cursor)
            return state.add("portal_api", found, input_marks)
    finally:
        conn.close()


# The removal basis a key scan opens its absences under (``row_removal.basis``).
KEY_SCAN_BASIS = "missing_from_source"


def key_scan_starts(conn: sqlite3.Connection) -> list[list[str]]:
    """[relation, start] of every absence the mirror's key scans opened: each scan's close
    time (``absence_scan.finish_json`` ``at``, the ``since`` of every removal it opened);
    none for a mirror without key scans (its table absent)."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND "
                    "name = 'absence_scan'").fetchone() is None:
        return []
    return [[relation, at] for relation, at in conn.execute(
        "SELECT DISTINCT relation, json_extract(finish_json, '$.at') FROM absence_scan "
        "WHERE json_extract(finish_json, '$.at') IS NOT NULL")]


def _mark_capture(mark: str | None) -> int | None:
    """The capture version an input mark (``State.add``) records (None: none)."""
    try:
        value = json.loads(mark)[0] if mark else None
    except (ValueError, TypeError, IndexError, KeyError):
        return None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


# The mail scan positions count from when the generation read the capture (``read_since``).
MAIL_EVENT_BASIS = "read_since"
# How far before the stalest recorded refresh the first scan of a generation starts: the
# generation's relations are read at different times of a build, none recorded (the
# recoveries missed on 2026-11-05 began before the mail refresh it recorded). Following a
# message again is idempotent; missing one is a document never searchable.
READ_MARGIN_S = 24 * 3600


def read_since(base: Any, source: str) -> str:
    """The earliest time the generation may have read ``source`` at: its build time, or
    the stalest refresh any of the source's relations recorded if earlier, less
    ``READ_MARGIN_S`` (the generation read its relations before its ``built_at``, at
    times it does not record). No stamp at all: from the start."""
    built = base.built_at or ""
    stamps = [entry.get("last_refresh_at") for entry in
              ((base.freshness or {}).get(source) or {}).values() if isinstance(entry, dict)]
    stamps = [s for s in stamps if isinstance(s, str) and s]
    earliest = min([built, *stamps]) if built and stamps else (built or min(stamps, default=""))
    try:
        at = dt.datetime.fromisoformat(earliest.replace("Z", "+00:00"))
    except ValueError:
        return ""   # an unreadable stamp: scan from the start (nothing missed)
    return (at - dt.timedelta(seconds=READ_MARGIN_S)).isoformat().replace("+00:00", "Z")


def mail_changes(mail_db: Path, base: Base, state: State, exclusion: Any) -> int:
    """Message versions past the generation's, and attachment texts and message events
    since the generation read the mail capture (``read_since``), in every mailbox (an
    excluded person's own is marked the owner's by the people set after the apply;
    ``exclusion`` decides nothing here any more). A state counted from the build time
    instead (before ``MAIL_EVENT_BASIS``) scans again from the read: an attachment
    recovered between the read and the build (2026-11-05: 28,042, never projected) was in
    neither."""
    conn = _ro(mail_db)
    rescan = state.get("mail_event_basis") != MAIL_EVENT_BASIS
    read_at = read_since(base, "graph_mail")
    try:
        start = state.get("mail_version")
        if start is None:
            start = base.mark("graph_mail", "messages") or 0
        keys: set[tuple[str, str]] = set()
        last = start
        for row in conn.execute("SELECT version_id, mailbox_id, message_id FROM messages "
                                "WHERE version_id > ?", (start,)):
            last = max(last, row[0])
            keys.add((row[1], row[2]))
        since = (None if rescan else state.get("mail_text_since")) or read_at
        newest = since
        for row in conn.execute(
                "SELECT t.recorded_at, m.mailbox_id, m.message_id FROM attachment_text_versions t "
                "JOIN attachments a ON a.l1_handle = t.l1_handle JOIN messages m ON "
                "m.l1_handle = a.message_handle WHERE t.recorded_at > ?", (since,)):
            newest = max(newest, row[0])
            keys.add((row[1], row[2]))
        # a message's events since (removed from the source, attachments recovered, ...)
        # change its projected rows in place: the event log is append-only
        event = None if rescan else state.get("mail_event")
        if event is None:
            event = _first_after(conn, "message_events", "at", read_at)
        newest_event = event
        for row in conn.execute("SELECT rowid, l1_handle FROM message_events WHERE rowid >= ?",
                                (event,)):
            newest_event = max(newest_event, row[0] + 1)
            hit = record_of_handle(row[1])
            if hit is not None and hit[0] == "graph_mail":
                keys.add(hit[1])
        kept = set(keys)   # ``exclusion`` decides no mailbox out (owner 2026-12-13)
        with state.transaction():
            state.put("mail_event", newest_event)
            state.put("mail_version", last)
            state.put("mail_text_since", newest)
            state.put("mail_event_basis", MAIL_EVENT_BASIS)
            return state.add("graph_mail", sorted(kept, key=_order))
    finally:
        conn.close()


def discover(mirror: Path, state_dir: Path, base: Base, state: State, plan: "Plan",
             stores: Mapping[str, Path], exclusion: Any, unavailable: str | None,
             report: dict[str, Any]) -> dict[str, int]:
    """Every source's changes since the served generation, kept in ``state``.
    ``report["read_from"]``: per source, when its scan began (taken before its capture is
    opened: everything its capture committed by then is found), or, for mail skipped,
    when it would have (:func:`cycle_reads`)."""
    read_from = report.setdefault("read_from", {})
    refreshed = report.setdefault("refreshed_at", {})
    overdue = report.setdefault("refresh_overdue", {})
    from ontology import project

    def began(source: str, opener: Callable[[], Any]) -> None:
        # the capture's own last refresh from its system, read before its scan begins
        refreshed[source], overdue[source] = capture_refresh_state(source, opener, base.bound)
        read_from[source] = _now()
    # each source's scan seconds (12-15: discovery took 51-1,459 s a cycle, unattributed)
    took = report.setdefault("discover_seconds", {})
    clock = [time.monotonic()]

    def lap(source: str) -> None:
        now = time.monotonic()
        took[source] = round(now - clock[0], 2)
        clock[0] = now
    began("portal_api", lambda: project.MirrorCaptures(mirror))
    from ontology import project_parallel as par
    # the restamp comparisons' workers, sized and measured as every pool's
    with PEAKS.stage("restamps"):
        added = {"portal_api": portal_changes(
            mirror, base, state, plan,
            workers=fit_workers(par.workers(None), report, "restamps"))}
    report["portal_unmarked"] = state.get("portal_unmarked")
    report["portal_compared"] = state.get("portal_compared")
    lap("portal_api")
    began("graph_mail", lambda: project.MailCaptures(state_dir))
    if unavailable is None:
        added["graph_mail"] = mail_changes(state_dir / "mail-capture" / "capture.db",
                                           base, state, exclusion)
    else:   # no people-exclusion guard: mail is never read (fail closed)
        report["mail_skipped"] = unavailable
    lap("graph_mail")
    for family, path in stores.items():
        began(family, lambda family=family, path=path: project.capture_source(family, path))
        added[family] = store_changes(family, path, base, state)
        lap(family)
    drive, lists = sharepoint_paths(state_dir)
    if drive.is_file() or lists.is_file():
        began("sharepoint", lambda: project.SharePointCaptures(state_dir))
        added["sharepoint"] = sharepoint_changes(drive, lists, base, state)
        lap("sharepoint")
    return added


# How old a unit's last refresh may be before it is OVERDUE against its own cadence, by source
# (seconds; others ``DEFAULT_CADENCE_SECONDS``): a mail folder is read every cycle; a Teams
# conversation with no message in the last ``active_days`` is read again only once its last
# read is ``refresh_hours`` old (at most 24 h: ``capture_teams`` scope bound), so a dormant
# chat read twice a day is current, not late, until 24 h plus a 2 h grace have passed.
CADENCE_SECONDS = {"graph_mail": 6 * 3600.0, "teams": 26 * 3600.0}
DEFAULT_CADENCE_SECONDS = 36 * 3600.0


def _refresh_times(source: str, described: Any, bound: Mapping[str, Any] | None
                   ) -> list[Any] | None:
    """Every unit's last refresh the capture states (``unit_times`` of a relation, else its
    ``last_refresh_at``) over the relations the generation judged; None when one is
    unreadable."""
    from ontology.store import instant
    relations = described.get("relations") if isinstance(described, Mapping) else None
    if not isinstance(relations, Mapping):
        return None
    judged = (bound or {}).get(source)
    times = []
    for relation, state in relations.items():
        if judged is not None and relation not in judged:
            continue
        if not isinstance(state, Mapping):
            continue
        many = state.get("unit_times")
        for at in (many if isinstance(many, (list, tuple)) else [state.get("last_refresh_at")]):
            if not at:
                continue
            try:
                times.append(instant(at))
            except Exception:  # noqa: BLE001 - an unreadable time: no capture time
                return None
    return times


def _described(source: str, opener: Callable[[], Any]) -> Any:
    try:
        with contextlib.closing(opener()) as captures:
            return (_mail_refreshes(captures) if source == "graph_mail"
                    else _teams_refreshes(captures) if source == "teams"
                    else _portal_refreshes(captures) if source == "portal_api"
                    else captures.describe())
    except Exception:  # noqa: BLE001 - not readable: no capture time
        return None


def capture_refreshed(source: str, opener: Callable[[], Any],
                      bound: Mapping[str, Any] | None) -> str | None:
    """The ``refreshed_at`` of :func:`capture_refresh_state` (None when unknown)."""
    return capture_refresh_state(source, opener, bound)[0]


def judge_refreshes(source: str, times: Sequence[str]) -> tuple[str | None, bool]:
    """``(newest, overdue)`` of units' last refresh times (``capture_refresh_state``)."""
    limit = CADENCE_SECONDS.get(source, DEFAULT_CADENCE_SECONDS)
    now = dt.datetime.now(dt.timezone.utc)

    def age(at: str) -> float:
        parsed = dt.datetime.fromisoformat(at.replace("Z", "+00:00"))
        return (now - (parsed if parsed.tzinfo else parsed.replace(
            tzinfo=dt.timezone.utc))).total_seconds()
    try:
        overdue = any(age(at) > limit for at in times)
    except ValueError:   # an unreadable time: nothing is claimed current
        return None, False
    return max(times), overdue


def capture_refresh_state(source: str, opener: Callable[[], Any],
                          bound: Mapping[str, Any] | None) -> tuple[str | None, bool]:
    """``(refreshed_at, overdue)`` of ``source``'s capture, read from the live capture store
    (``describe``; mail without its whole-capture listing check, which scans every message).

    ``refreshed_at``: the NEWEST last refresh of any unit of the relations the generation
    judged: a unit is counted by its own cadence, so a dormant chat read every 12 h does not
    hold the source's time 12 h back. A delta cycle's read reaches no further than this into
    what the source holds. ``overdue``: some unit's last refresh is older than the source's
    cadence (``CADENCE_SECONDS``): the capture stopped, or a unit stopped being read (mail's
    10 h outage, a chat no longer tried); the served freshness is stale then whatever the
    newest time says. (None, False) when the store cannot be opened or states no refresh
    time (the served freshness then does not move)."""
    times = _refresh_times(source, _described(source, opener), bound)
    if not times:
        return None, False
    return judge_refreshes(source, times)


def _mail_refreshes(captures: Any) -> dict[str, Any]:
    """The mail capture's refresh time as ``MailCaptures.describe`` states it (the stalest
    run of a folder it still reads: a folder with a terminal reason is never read again),
    without describe's whole-capture listing check, which scans every message: read here
    from the capture's own snapshot connection, so the derivation's code is not touched."""
    from integrations.capture_mail import terminal_reason
    runs = [row["last_run_at"] for row in captures._conn.execute(
        "SELECT reason, last_run_at FROM folders").fetchall()
        if row["last_run_at"] and not terminal_reason(row["reason"])]
    from ontology.project import NOTICE_REFERENCES, NOTICE_RELATION
    state = {"last_refresh_at": min(runs) if runs else None, "unit_times": list(runs)}
    return {"relations": {name: dict(state) for name in (
        "messages", "attachments", "people", NOTICE_RELATION, NOTICE_REFERENCES)}}


def _teams_refreshes(captures: Any) -> dict[str, Any]:
    """The Teams capture's refresh time as ``TeamsCaptures.describe`` states it (the
    stalest latest run of a captured channel or chat), less the units whose latest run
    is settled not readable (``capture_teams.NOT_READABLE``: a chat hosted in another
    tenant; nothing of its content is claimed captured, and a chat no listing names any
    more is never tried again, so its run is the capture's last word on it: one such chat
    held served Teams freshness days old while every other unit read within hours). A
    unit read again starts a new run and counts as before. Read from the capture's own
    snapshot connection, so the derivation's code is not touched."""
    from integrations.capture_teams import NOT_READABLE
    described = captures.describe()
    relations = described.get("relations")
    if not isinstance(relations, dict):
        return described
    for relation, kind in captures.kinds.items():
        if relation not in relations:
            continue
        settled = {row[0] for row in captures._conn.execute(
            "SELECT r.unit FROM runs r JOIN (SELECT unit, MAX(run_id) AS run_id FROM runs "
            "WHERE kind = ? GROUP BY unit) l ON l.run_id = r.run_id WHERE r.reason = ? "
            "OR r.reason LIKE ?", (kind.name, NOT_READABLE, NOT_READABLE + ":%"))}
        times = [state["refreshed_at"] for unit, state in captures._units[relation].items()
                 if unit not in settled]
        relations[relation] = {**relations[relation],
                               "last_refresh_at": min(times) if times else None,
                               "unit_times": list(times)}
    return described


def _portal_refreshes(captures: Any) -> Any:
    """The Portal mirror's refresh times as ``MirrorCaptures.describe`` states them, less
    the relations the Portal's current catalog no longer offers (``upstream_catalog``):
    the mirror never reads one again, so its last read is the capture's last word on it
    (12-15: ``public.app_agent_access``, dropped from the catalog, held served Portal
    freshness at 12-05 and "stale" while every other relation read within the hour). Its
    rows stay served as they were and ``source_checked`` says it is no longer offered. An
    unreadable catalog leaves every relation counted."""
    described = captures.describe()
    relations = described.get("relations") if isinstance(described, Mapping) else None
    offered = portal_offered(captures._conn)
    if not isinstance(relations, dict) or offered is None:
        return described
    return {**described, "relations": {r: state for r, state in relations.items()
                                       if r in offered}}


def portal_offered(conn: Any) -> set[str] | None:
    """The relations the Portal's newest catalog read offers (the mirror's
    ``upstream_catalog``), or None when it cannot be read."""
    try:
        row = conn.execute("SELECT relations_json FROM upstream_catalog ORDER BY id DESC "
                           "LIMIT 1").fetchone()
        catalog = json.loads(row[0]) if row and row[0] else None
    except Exception:  # noqa: BLE001 - unreadable: nothing is left out
        return None
    return set(catalog) if isinstance(catalog, dict) and catalog else None


# What a cycle read of each source, kept in its layer's ``store_meta`` (``READS_KEY``)
# and, once Postgres applied it, in ``ontology.store_meta`` (``operating.pg.ontology_delta
# .note_reads``): how far the served data reaches into each capture (the Trust page).
READS_KEY = "delta_reads"
# the one reason a source is skipped today: mail without the people-exclusion guard (the
# guard's own code is never kept: a reader is told the reason in words)
SKIP_REASONS = {"graph_mail": "people_exclusion_unavailable"}


def cycle_reads(report: Mapping[str, Any], left_open: Mapping[str, int]
                ) -> dict[str, dict[str, Any]]:
    """Per source this cycle scanned: ``read_from`` (when its scan began, ``discover``)
    and ``state``: ``complete`` (every record found by then is followed into this cycle's
    layer or an earlier one), ``capped`` (``left`` records stay open for later cycles: the
    cycle cap, a mailbox the guard could not decide) or ``skipped`` (not read at all,
    ``reason``). A source not scanned (no capture store, a fold, a re-derivation check) is
    not named: nothing is said of it. ``refreshed_at``: the capture's own last refresh
    from its system when the scan began (``capture_refreshed``), None when unknown."""
    out: dict[str, dict[str, Any]] = {}
    for source, at in (report.get("read_from") or {}).items():
        if source not in SOURCES or not isinstance(at, str):
            continue
        if source == "graph_mail" and report.get("mail_skipped"):
            out[source] = {"read_from": at, "state": "skipped", "left": 0,
                           "reason": SKIP_REASONS[source]}
            continue
        left = max(int(left_open.get(source) or 0), 0)
        out[source] = {"read_from": at, "state": "capped" if left else "complete",
                       "left": left}
    for source, entry in out.items():
        # the capture's own last refresh, read before the scan (``capture_refreshed``)
        stamp = (report.get("refreshed_at") or {}).get(source)
        entry["refreshed_at"] = stamp if isinstance(stamp, str) else None
        entry["refresh_overdue"] = (report.get("refresh_overdue") or {}).get(source) is True
    return out


def _drive_digests(state: Path) -> list[str]:
    drive = sharepoint_paths(state)[0]
    if not drive.is_file():
        return []
    with contextlib.closing(_ro(drive)) as conn:
        return [r[0] for r in conn.execute(
            "SELECT content_sha256 FROM items WHERE content_sha256 IS NOT NULL")]


def sharepoint_paths(state_dir: Path) -> tuple[Path, Path]:
    from ontology.project import SharePointCaptures
    return SharePointCaptures.stores(state_dir)


def sharepoint_changes(drive: Path, lists: Path, base: Base, state: State) -> int:
    """Drive-item versions past the generation's mark, items whose interval closed since
    it was built, and every item whose newest version the source no longer holds
    (``absent_after_resync``, whenever it was removed: a generation built before removed
    files were marked ``missing_from_source_since`` serves them unmarked, and its delta
    marks them), and list-item versions past its mark."""
    keys: set[tuple[str, ...]] = set()
    since = read_since(base, "sharepoint")
    item_mark = state.get("sharepoint_item") or base.mark("sharepoint", "driveItems") or 0
    list_mark = state.get("sharepoint_list") or base.mark("sharepoint", "listItems") or 0
    last_item, last_list = item_mark, list_mark
    # an item's mark is its newest version, newest supersession and version count: an
    # item whose version was superseded after the generation is found again by every
    # scan, and is reopened only when a version or a supersession is new
    captured: dict[tuple[str, ...], Any] = {}
    stretches: dict[tuple[str, ...], list[list[Any]]] = {}
    if drive.is_file():
        with contextlib.closing(_ro(drive)) as conn:
            items = set()
            for row in conn.execute("SELECT version_id, drive_id, item_id FROM items WHERE "
                                    "version_id > ? OR superseded_at > ? OR removed_reason "
                                    "= 'absent_after_resync'", (item_mark, since)):
                last_item = max(last_item, row[0])
                items.add(("item", row[1], row[2]))
            for key in items:
                captured[key] = list(conn.execute(
                    "SELECT MAX(version_id), MAX(superseded_at), COUNT(*) FROM items "
                    "WHERE drive_id = ? AND item_id = ?", key[1:]).fetchone())
            keys |= items
    if lists.is_file():
        with contextlib.closing(_ro(lists)) as conn:
            for row in conn.execute("SELECT capture_id, kind, path FROM versions WHERE "
                                    "capture_id > ?", (list_mark,)):
                last_list = max(last_list, row[0])
                keys.add((row[1], row[2]))
                captured[(row[1], row[2])] = max(captured.get((row[1], row[2]), row[0]),
                                                 row[0])
            removed = _store_removals(conn, None, since)
            keys.update(removed)
            stretches.update(removed)
            _newest_versions(conn, removed, captured)
    with state.transaction():
        state.put("sharepoint_item", last_item)
        state.put("sharepoint_list", last_list)
        return state.add("sharepoint", sorted(keys, key=_order), _input_marks(keys, captured, stretches))


_MEETING_RELATIONS = {"calendar_event": "calendarEvents", "planner_task": "plannerTasks",
                      "meeting_transcript": "meetings"}


def record_relation(source: str, key: Any) -> str | None:
    """The relation of the record ``key`` its bindings are declared over (``Plan``
    ``by_relation``): a Portal relation, or a capture store's (a Teams conversation's own
    record is of the conversation relation, its messages of the message one)."""
    if source == "portal_api":
        return key[0]
    if source == "teams":
        from integrations.capture_teams import CONVERSATION, CONVERSATION_RELATIONS, RELATIONS
        if key[1].rpartition("/")[2] == CONVERSATION:
            return CONVERSATION_RELATIONS.get(key[0])
        return RELATIONS.get(key[0])
    if source in STORE_FAMILIES:
        return _store_relation(source, key[0], key[1])
    return None


def _store_relation(family: str, kind: str, path: str) -> str | None:
    """The relation a capture-store record belongs to, as ``source_freshness`` names it."""
    parts = path.split("/")
    if family == "bc":   # production/<company>/<entity set>/<id>
        return parts[2] if len(parts) >= 3 else None
    if family == "teams":
        from integrations.capture_teams import RELATIONS
        return RELATIONS.get(kind)
    if family == "mission_control":   # <view>/<collection>/<id>
        return parts[1] if len(parts) >= 2 else None
    if family == "meetings":
        return _MEETING_RELATIONS.get(kind)
    return None


def store_changes(family: str, db: Path, base: Base, state: State) -> int:
    """Versions of a capture-store source past the generation's marks, removal stretches
    opened or closed, and records a complete run found missing from the source (an open
    absence is a mark on the version, no new version and no removal row) since the
    generation may have read the store (``read_since``)."""
    conn = _ro(db)
    try:
        marks = {name: entry.get("last_capture_id") for name, entry in
                 (base.freshness.get(family) or {}).items() if isinstance(entry, dict)}
        known = [m for m in marks.values() if isinstance(m, int)]
        start = state.get(f"{family}_capture")
        if start is None:
            start = min(known) if known else 0
        floor = min(known) if known else 0
        keys: set[tuple[str, str]] = set()
        captured: dict[tuple[str, str], int] = {}
        last = start
        for row in conn.execute("SELECT capture_id, kind, path FROM versions "
                                "WHERE capture_id > ?", (start,)):
            last = max(last, row[0])
            if KIND_FAMILY.get(row[1]) != family:
                continue
            # past the mark of its own relation (one the generation names no mark for:
            # past the family's lowest, so nothing is missed)
            mark = marks.get(_store_relation(family, row[1], row[2]))
            if row[0] > (mark if isinstance(mark, int) else floor):
                keys.add((row[1], row[2]))
                captured[(row[1], row[2])] = max(captured.get((row[1], row[2]), row[0]),
                                                 row[0])
        stretches = _store_removals(conn, family, read_since(base, family))
        keys.update(stretches)
        _newest_versions(conn, stretches, captured)
        with state.transaction():
            state.put(f"{family}_capture", last)
            return state.add(family, sorted(keys, key=_order), _input_marks(keys, captured, stretches))
    finally:
        conn.close()


def _store_removals(conn: sqlite3.Connection, family: str | None, since: str
                    ) -> dict[tuple[str, str], list[list[Any]]]:
    """The removal stretches of a capture store opened or closed after ``since``, and its
    records marked missing after it, by record (``family``: only that family's kinds)."""
    out: dict[tuple[str, str], list[list[Any]]] = {}
    columns = [r[1] for r in conn.execute("PRAGMA table_info(removals)")]
    rest = [c for c in columns if c not in ("kind", "path")]
    for row in conn.execute(f"SELECT kind, path{''.join(', ' + c for c in rest)} FROM "
                            "removals WHERE since > ? OR until > ?", (since, since)):
        if family is None or KIND_FAMILY.get(row[0]) == family:
            out.setdefault((row[0], row[1]), []).append(list(row[2:]))
    # An open absence (a complete run did not find the record) is a mark on its current
    # version, no removal row until it returns: part of the record's mark, so found again
    # under the same mark it reopens nothing, and returned it is a new stretch.
    for kind, path, missing in conn.execute(
            "SELECT kind, path, missing_from_source_since FROM versions WHERE "
            "missing_from_source_since > ? AND superseded_at IS NULL", (since,)):
        if family is None or KIND_FAMILY.get(kind) == family:
            out.setdefault((kind, path), []).append(["missing", missing])
    return out


def _newest_versions(conn: sqlite3.Connection, keys: Iterable[tuple[str, str]],
                     captured: dict[Any, Any]) -> None:
    """The newest version of each capture-store record found by its removals alone (a
    mark names the version, whichever scan found the record)."""
    for key in keys:
        if key not in captured:
            captured[key] = conn.execute("SELECT MAX(capture_id) FROM versions WHERE "
                                         "kind = ? AND path = ?", key).fetchone()[0]


def _input_marks(keys: Iterable[Any], captured: Mapping[Any, Any],
                 stretches: Mapping[Any, Sequence[Any]]) -> dict[Any, str]:
    """Each record's input mark (``State.add``): the newest version discovery found it
    at and its removal stretches since the generation."""
    return {key: json.dumps([captured.get(key), sorted(stretches.get(key, ()), key=str)],
                            default=str) for key in keys}


# --------------------------------------------------------------------------- schema

class Plan:
    """What the schema says the closure follows: bindings by (source, relation), the link
    bindings each binding is an end (or join) of, and each binding's lineage link types."""

    def __init__(self, schema: Any) -> None:
        self.schema = schema
        self.bindings: dict[str, tuple[str, Mapping[str, Any]]] = {}
        self.by_relation: dict[tuple[str, str], list[str]] = {}
        for tid, spec in schema.object_types.items():
            for b in spec.get("bindings", ()) or ():
                self.bindings[b["id"]] = (tid, b)
                self.by_relation.setdefault((b.get("source"), b.get("relation")), []).append(
                    b["id"])
        link_ids = set(schema.link_types)
        self.lineage: dict[str, set[str]] = {}
        for bid, (_tid, b) in self.bindings.items():
            self.lineage[bid] = {s for s in _strings(b.get("lineage")) if s in link_ids}
        self._paths: dict[str, set[str]] = {}
        # paths read through a link (``via_link``: the row at the link's other end, any
        # binding) and paths event types read: every binding counts the first, its own
        # bindings the second (a restamp check must never miss a path the build reads)
        self._through_links: set[str] = set()
        self._event_paths: dict[str, set[str]] = {}
        for found in _mappings(schema.object_types):
            if "via_link" in found:
                self._through_links |= _path_strings(found)
        for found in _mappings(getattr(schema, "event_types", {}) or {}):
            if isinstance(found.get("binding"), str):
                self._event_paths.setdefault(found["binding"], set()).update(
                    _path_strings(found))
        self.link_bindings: dict[str, list[tuple[str, Mapping[str, Any]]]] = {}
        for lid, lt in schema.link_types.items():
            for lb in lt.get("bindings", ()) or ():
                ends = {lb.get("from_binding"), lb.get("to_binding"),
                        (lb.get("via") or {}).get("binding")}
                for end in ends - {None}:
                    self.link_bindings.setdefault(end, []).append((lid, lb))

    def read_paths(self, bid: str) -> set[str]:
        """Every row path the projection of binding ``bid`` reads (its key, its
        properties' sources, the pairs of its link bindings, its lineage), except the
        sources of write-stamp properties (``STAMP_PROPERTIES``)."""
        cached = self._paths.get(bid)
        if cached is not None:
            return cached
        tid, b = self.bindings[bid]
        stamps = STAMP_COLUMNS.get(b.get("source"), frozenset()) | frozenset(
            _declared_stamps(b.get("source"), b.get("relation")))
        paths = set(b.get("key") or ()) | set(_strings(b.get("lineage")))
        # a binding's own filter decides whether a row becomes this object at all: a
        # change to a filtered column (e.g. which category a row is) is never a restamp
        paths |= set(_where_paths(b.get("where")))
        paths |= self._through_links | self._event_paths.get(bid, set())
        for prop in self.schema.object_types[tid].get("properties", ()) or ():
            if not isinstance(prop, Mapping) or prop.get("name") in STAMP_PROPERTIES:
                continue
            for src in prop.get("sources", ()) or ():
                if isinstance(src, Mapping) and src.get("binding") == bid:
                    read = _path_strings(src) | set(_strings(src.get("when")))
                    if read and read <= stamps:
                        continue   # a write stamp alone
                    paths |= read
        for _lid, lb in self.link_bindings.get(bid, ()):
            for _target, pairs in _hops(lb, bid):
                paths |= {mine for mine, _theirs, _pair in pairs}
            paths |= set(_strings(lb.get("where")))
        self._paths[bid] = paths
        return paths

    def relations(self, source: str) -> set[str]:
        return {rel for (src, rel) in self.by_relation if src == source}


def _path_strings(spec: Mapping[str, Any]) -> set[str]:
    """The row paths a source spec names: ``path`` and every ``*path`` or ``*_from`` key,
    in it and in every mapping it nests (``currency_from: {via_link, path}``)."""
    out: set[str] = set()
    for found in _mappings(spec):
        for k, v in found.items():
            if k == "path" or k.endswith("path") or k.endswith("_from"):
                out |= set(_strings(v)) if not isinstance(v, Mapping) else set()
    return out


def _mappings(value: Any) -> Iterator[Mapping[str, Any]]:
    """Every mapping in ``value``, itself included, depth first."""
    if isinstance(value, Mapping):
        yield value
        for item in value.values():
            yield from _mappings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _mappings(item)


def _where_paths(value: Any) -> Iterator[str]:
    """The row paths a binding's ``where`` filter reads (every ``path`` in its conditions,
    nested any/all groups included)."""
    if isinstance(value, Mapping):
        if isinstance(value.get("path"), str):
            yield value["path"]
        for item in value.values():
            if isinstance(item, (Mapping, list, tuple)):
                yield from _where_paths(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _where_paths(item)


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


# --------------------------------------------------------------------------- live rows

class Captures:
    """Read-only access to the live capture stores the delta reads records from."""

    def __init__(self, state_dir: Path, mirror: Path) -> None:
        self.state_dir = state_dir
        self.mirror_path = mirror
        self.mail_path = state_dir / "mail-capture" / "capture.db"
        self.mirror = _ro(mirror)
        self.mail = _ro(self.mail_path) if self.mail_path.is_file() else None
        self.stores = {family: _ro(path) for family, path in store_paths(state_dir).items()
                       if path.is_file()}

    def close(self) -> None:
        for conn in (self.mirror, self.mail, *self.stores.values()):
            if conn is not None:
                conn.close()

    def rows(self, source: str, key: Any) -> list[dict[str, Any]]:
        """The current captured row(s) of a record, as the projector reads them."""
        if source == "portal_api":
            return [json.loads(r[0]) for r in self.mirror.execute(
                "SELECT row_json FROM row_current WHERE relation = ? AND key_json = ? "
                "ORDER BY run_index", key)]
        if source == "graph_mail" and self.mail is not None:
            from ontology.project import MailCaptures
            row = self.mail.execute(
                "SELECT record FROM messages WHERE mailbox_id = ? AND message_id = ? "
                "ORDER BY version_id DESC LIMIT 1", key).fetchone()
            return [MailCaptures._message_row(row[0])] if row else []
        if source in self.stores:
            row = self.stores[source].execute(
                "SELECT payload FROM versions WHERE kind = ? AND path = ? "
                "ORDER BY capture_id DESC LIMIT 1", key).fetchone()
            if row:
                try:
                    payload = json.loads(row[0])
                except ValueError:
                    return []
                return [payload] if isinstance(payload, dict) else []
        return []


def _relation_of(source: str, key: Any) -> str | None:
    if source == "portal_api":
        return key[0]
    if source == "graph_mail":
        return "messages"
    if source == "bc":   # production/<company>/<entity set>/<id>
        parts = key[1].split("/")
        return parts[2] if len(parts) >= 3 else None
    return None   # its bindings' link values are not read from the capture here


def _key_target_ids(ttid: str, target: str, theirs: str, value: Any,
                    kind: str | None) -> set[str]:
    """Candidate object ids for a key-matched link hop ``mine -> theirs``.

    * For ``prefixed_int`` identifiers (e.g. ``fm_bulk_product_id``, ``fm_finished_product_id``,
      ``fm_supplier_id``) where Portal stores ``fm-bulk-<N>`` while the target table is keyed
      on bare integer ``id`` = ``<N>``, parse with ``identifiers`` and emit only the bare
      integer/string key forms; values of another prefix/family parse as ``None`` and emit no
      impossible awaited target.
    * For identifiers declaring ``source_prefixes`` (e.g. ``sage_ord_uniq`` with ``MAKE:``)
      whose value carries a synthetic source prefix (``MAKE:8032769``), skip emitting an
      impossible prefixed target id (real holders are still resolved via ``wanted`` /
      ``identifiers.normalize``).
    """
    from ontology import identifiers
    from ontology.project import object_id_of

    if kind:
        try:
            spec = identifiers.kind_spec(kind)
        except KeyError:
            spec = None
        if spec is not None:
            if spec.get("normalizer") == "prefixed_int":
                parsed = identifiers.parse(kind, value)
                if parsed is None:
                    return set()
                raw_val = parsed.part("value") or ""
                prefix = str(spec.get("id_prefix") or "")
                if prefix and raw_val.lower().startswith(prefix.lower()):
                    raw_val = raw_val[len(prefix):]
                if not raw_val.isdigit():
                    return set()
                return {object_id_of(ttid, target, {theirs: f}) for f in (int(raw_val), raw_val)}
            if isinstance(value, str) and spec.get("source_prefixes"):
                stripped = value.strip()
                for prefix in spec["source_prefixes"]:
                    if prefix and stripped[:len(prefix)].upper() == str(prefix).upper():
                        return set()

    forms: set[Any] = {value, str(value)}
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        forms.add(int(value))
    return {object_id_of(ttid, target, {theirs: f}) for f in forms}


# --------------------------------------------------------------------------- closure

def closure(plan: Plan, base: Base, captures: Captures, changed: Mapping[str, list[Any]],
            report: dict[str, Any], state: "State | None" = None, *,
            keep: Mapping[str, set[Any]] | None = None) -> dict[str, set[Any]]:
    """Every record (source -> keys) the projection of the changed records reads; the link
    partners of the records ``keep`` names are not (their served links stay:
    ``ontology.delta_kept``)."""
    from ontology import identifiers
    from ontology.project import _cell, object_id_of

    records: dict[str, set[Any]] = {s: set(changed.get(s, ())) for s in SOURCES}
    counts = report.setdefault("closure", {})
    counts["unsupported_records"] = 0
    counts["capped_lookups"] = 0
    # seconds per step: where a long closure goes (11-11: 17 min, not broken down)
    took = counts.setdefault("seconds", {})
    clock = [time.monotonic()]

    def timed(step: str) -> None:
        now = time.monotonic()
        took[step] = round(took.get(step, 0.0) + now - clock[0], 2)
        clock[0] = now

    def add_handles(handles: Iterable[str]) -> list[tuple[str, Any]]:
        new = []
        for handle in handles:
            found = record_of_handle(handle)
            if found is None:
                counts["unsupported_records"] += 1
                continue
            if found[1] not in records[found[0]]:
                records[found[0]].add(found[1])
                new.append(found)
        return new

    # objects of the changed records the generation already holds
    owned_base: dict[str, Any] = {}
    for source in SOURCES:
        for oid, key in base.objects_of(source, changed.get(source, ())).items():
            owned_base[oid] = (source, key)
    counts["changed_objects_in_base"] = len(owned_base)
    timed("objects")

    # 1. the other end of every link they hold, and every record those links cite (but
    # of the records that keep their served links)
    partners: set[str] = set()
    cited: set[str] = set()
    keeping = {oid for oid, (source, key) in owned_base.items()
               if key in (keep or {}).get(source, ())}
    counts["links_kept"] = counts.get("links_kept", 0) + len(keeping)
    for link in base.links_of(sorted(set(owned_base) - keeping)):
        partners.update((link["from_object"], link["to_object"]))
        try:
            cited.update(h for h in json.loads(link["evidence_handles"] or "[]")
                         if isinstance(h, str))
        except ValueError:
            pass
    partners -= set(owned_base)
    timed("links")

    # 2. the records their own values name through the schema's link bindings
    named: set[str] = set()
    kept_named: set[str] = set()   # what kept records name: awaited targets only
    idkeys: set[tuple[str, str]] = set()
    wanted: dict[str, set[tuple[str, str]]] = {}
    # per record the forms of each object it names by key, and what the records project as:
    # a record read before such an object waits for it (``ontology.delta_awaited``)
    keyed: dict[str, dict[Any, list[set[str]]]] = {}
    arriving: set[str] = set()
    for source in SOURCES:
        for key in changed.get(source, ()):
            kept_record = key in (keep or {}).get(source, ())
            into = kept_named if kept_record else named
            relation = _relation_of(source, key)
            bids = plan.by_relation.get((source, relation), [])
            rows = captures.rows(source, key) if bids else []
            hops = keyed.setdefault(source, {}).setdefault(key, [])
            for bid in bids:
                for row in rows:
                    arriving |= projects_as(plan.bindings[bid], row)
                    for lid, lb in plan.link_bindings.get(bid, ()):
                        for target, pairs in _hops(lb, bid):
                            if target not in plan.bindings:
                                continue
                            ttid, tb = plan.bindings[target]
                            for mine, theirs, pair in pairs:
                                present, value = _cell(row, mine)
                                if not present or value in (None, "") or isinstance(
                                        value, (dict, list)):
                                    continue
                                kind = pair.get("identifier_kind")
                                if list(tb.get("key") or ()) == [theirs]:
                                    ids = _key_target_ids(ttid, target, theirs, value, kind)
                                    if ids:
                                        into.update(ids)
                                        hops.append(ids)
                                if kind and not kept_record:
                                    try:
                                        normalized = identifiers.normalize(kind, value)
                                    except Exception:  # noqa: BLE001 - unparsed: no lookup
                                        normalized = None
                                    if normalized:
                                        wanted.setdefault(target, set()).add(
                                            (kind, normalized))
    timed("values")
    # their holders, read together per binding (each lookup once, however many rows name it)
    for target in sorted(wanted):
        found, capped = base.holders(wanted[target], target)
        counts["capped_lookups"] += capped
        named.update(found)
    # an object the generation does not hold may be one an earlier cycle projected
    asked = named | kept_named
    earlier = state.owned_records(asked) if state is not None and asked else {}
    for _oid, (source, key) in earlier.items():
        if _oid in named:   # a kept record's targets stay as served: no context
            records[source].add(key)
    held_kept = base.exists(sorted(kept_named - named)) if kept_named - named else set()
    named = base.exists(sorted(named)) if named else set()
    report["_awaits"] = waits_of(keyed, named | held_kept | set(earlier))
    report["_arriving"] = arriving
    counts["awaiting_records"] = sum(1 for k in report["_awaits"].values() for w in k.values() if w)
    timed("named")

    # 3. every object holding one of their identifiers (ambiguity stays ambiguous)
    idkeys |= base.identifiers_of(sorted(owned_base))
    holders, capped = base.holders(sorted(idkeys))
    counts["capped_lookups"] += capped
    timed("holders")

    context = (partners | named | holders) - set(owned_base)
    # served objects a changed record's values now name that it was not linked with:
    # they gain a link (an order's new line), so the caller owns them too
    report["_gaining"] = sorted(named - partners - set(owned_base))
    counts["link_partners"] = len(partners)
    counts["named_by_values"] = len(named)
    counts["identifier_holders"] = len(holders)
    handles = base.handles_of(context)
    add_handles(handles.values())
    add_handles(cited)
    timed("handles")

    # 4. lineage chains of the context records
    frontier = set(context)
    seen = set(context) | set(owned_base)
    for _depth in range(LINEAGE_DEPTH):
        types: dict[str, set[str]] = {}
        for oid in frontier:
            parts = oid.split(":", 2)
            if len(parts) == 3 and plan.lineage.get(parts[1]):
                types[oid] = plan.lineage[parts[1]]
        if not types:
            break
        nxt: set[str] = set()
        for link in base.typed_links(sorted(types), set().union(*types.values())):
            for here, there in ((link["from_object"], link["to_object"]),
                                (link["to_object"], link["from_object"])):
                if link["link_type"] in types.get(here, ()) and there not in seen:
                    nxt.add(there)
        seen |= nxt
        add_handles(base.handles_of(nxt).values())
        frontier = nxt
    timed("lineage")
    counts["records"] = {s: len(v) for s, v in records.items()}
    return records


def _hops(lb: Mapping[str, Any], bid: str
          ) -> Iterator[tuple[str, list[tuple[str, str, Mapping[str, Any]]]]]:
    """(binding at the other end, [(my path, its path, pair)]) of one link binding read
    from binding ``bid``."""
    via = lb.get("via") or {}
    src, dst = lb.get("from_binding"), lb.get("to_binding")
    pairs = lb.get("pairs") or ()
    if pairs:
        if bid == src:
            yield dst, [(p["from"], p["to"], p) for p in pairs]
        if bid == dst:
            yield src, [(p["to"], p["from"], p) for p in pairs]
    if via:
        vb = via.get("binding")
        fp, tp = via.get("from_pairs") or (), via.get("to_pairs") or ()
        if bid == vb:
            yield src, [(p["to"], p["from"], p) for p in fp]
            yield dst, [(p["from"], p["to"], p) for p in tp]
        if bid == src:
            yield vb, [(p["from"], p["to"], p) for p in fp]
        if bid == dst:
            yield vb, [(p["to"], p["from"], p) for p in tp]


_WORKER_SOURCE: Any = None
_WORKER_VIEWS: list[Any] = []


def _open_mail(state: str, domains: Sequence[str], kept: Sequence[Any] = (),
               family: str = "graph_mail") -> None:
    """A mention worker: the capture files, and read-only views of the cycle's kept
    readings (``ontology.project_parallel``'s): a file a build or an earlier cycle parsed
    is not parsed again, and what this worker parses is handed back to be kept."""
    global _WORKER_SOURCE, _WORKER_VIEWS
    from ontology import project_parallel as par
    from ontology.project import MailCaptures, SharePointCaptures
    _WORKER_SOURCE = (MailCaptures(state, internal_domains=domains) if family == "graph_mail"
                      else SharePointCaptures(state))
    _WORKER_VIEWS = par._kept_views(kept) if kept else []


def _group_keys(method: str, args: tuple[Any, ...]
                ) -> tuple[list[tuple[str, str]], list[tuple[list[str], list[Any]]]]:
    from ontology.mentions import candidate_keys, document_mentions
    documents, _remembered = getattr(_WORKER_SOURCE, method)(*args)
    keys = sorted({key for document in documents for mention in document_mentions(document)
                   for key in candidate_keys(mention)})
    return keys, [view.take() for view in _WORKER_VIEWS]


def _worker_function(name: str) -> Any:
    """A worker function as ``ontology.delta`` names it: a spawned worker imports it by
    module, which ``__main__`` (``python3 -m ontology.delta``) is not."""
    import importlib
    return getattr(importlib.import_module("ontology.delta"), name)


def mention_targets(mail_state: Path, base: Base, report: dict[str, Any], *,
                    domains: Sequence[str] = (), workers: int | None = None,
                    family: str = "graph_mail") -> set[str]:
    """Handles of the objects the changed documents mention (every holder of each
    identifier a document names), so the mentions step resolves them as a full build
    does. The documents are read by worker processes (each opens the same capture files);
    the readings they make are kept by this process (the cycle's kept readings must be
    open: ``kept``), so the build that follows parses nothing again."""
    from concurrent.futures import ProcessPoolExecutor
    import multiprocessing
    from ontology import project_parallel as par
    from ontology.project import MailCaptures, SharePointCaptures

    keys: set[tuple[str, str]] = set()
    began = time.monotonic()
    opened = (MailCaptures(mail_state, internal_domains=domains) if family == "graph_mail"
              else SharePointCaptures(mail_state))
    with opened as source:
        groups = [load.portable() for _key, load in source.document_groups()]
    count = fit_workers(par.workers(workers), report, f"mentions_{family}")
    if count > 1 and len(groups) > 8:
        specs = par._kept_stores()
        with PEAKS.stage(f"mentions_{family}"), ProcessPoolExecutor(min(count, len(groups)),
                                 mp_context=multiprocessing.get_context("spawn"),
                                 **parent_watch.pool_init(
                                     _worker_function("_open_mail"),
                                     (str(mail_state), tuple(domains), specs, family))) as pool:
            for found, takes in pool.map(_worker_function("_group_keys"), *zip(*groups),
                                         chunksize=4):
                keys.update(tuple(k) for k in found)
                for (module, memo, *_rest), (used, kept) in zip(specs, takes):
                    par._kept_memo(module, memo).backing.absorb(used, kept)
    else:
        _open_mail(str(mail_state), tuple(domains), (), family)
        try:
            for method, args in groups:
                keys.update(_group_keys(method, args)[0])
        finally:
            _WORKER_SOURCE.close()
    read_at = time.monotonic()
    found, capped = base.holders(sorted(keys))
    report.setdefault("closure", {})[f"mentioned_objects_{family}"] = len(found)
    report["closure"]["capped_lookups"] = report["closure"].get("capped_lookups", 0) + capped
    handles = set(base.handles_of(found).values())
    _mention_seconds(report, family, read_at - began, time.monotonic() - read_at)
    return handles


def _mention_seconds(report: dict[str, Any], family: str, documents: float,
                     lookups: float) -> None:
    """Where a cycle's mention reading goes, per family: reading the documents, and the
    holder and handle lookups (``closure.seconds``, beside the closure's own steps)."""
    took = report.setdefault("closure", {}).setdefault("seconds", {})
    for step, value in ((f"mentions_{family}_documents", documents),
                        (f"mentions_{family}_lookups", lookups)):
        took[step] = round(took.get(step, 0.0) + value, 2)


def store_mention_targets(family: str, live: Path, keys: Sequence[tuple[str, str]],
                          work: Path, base: Base, report: dict[str, Any]) -> set[str]:
    """Handles of every holder of each identifier the changed records of a capture-store
    source mention as documents (Teams messages, Mission Control tasks), when its
    projection reads them as documents."""
    from ontology import project
    from ontology.mentions import candidate_keys, document_mentions

    began = time.monotonic()
    out = work / f"mentions-{family}.sqlite"
    store_subset(live, out, keys)
    found_keys: set[tuple[str, str]] = set()
    with project.capture_source(family, out) as source:
        documents = getattr(source, "documents", None)
        if documents is None:
            return set()
        for document in documents():
            for mention in document_mentions(document):
                found_keys.update(candidate_keys(mention))
    read_at = time.monotonic()
    found, capped = base.holders(sorted(found_keys))
    counts = report.setdefault("closure", {})
    counts[f"mentioned_objects_{family}"] = len(found)
    counts["capped_lookups"] = counts.get("capped_lookups", 0) + capped
    out.unlink(missing_ok=True)
    handles = set(base.handles_of(found).values())
    _mention_seconds(report, family, read_at - began, time.monotonic() - read_at)
    return handles


# --------------------------------------------------------------------------- subsets

from ontology.delta_subsets import (  # noqa: E402,F401
    _attach_copy, _copy_schema, mail_subset, sharepoint_subset, store_subset)
from ontology import delta_subsets as _subsets  # noqa: E402
from ontology.delta_subsets import build_all as build_subsets  # noqa: E402


def _snapshot_mark(conn: sqlite3.Connection, schema: str) -> tuple[Any, ...] | None:
    """What every write a projection reads moves in the live mirror (its change epoch and
    the count and sum of its change counters, ``integrations.source_mirror``
    ``relation_change``), read in ``conn``'s open transaction (``schema``: where the live
    mirror is attached); None when the file has no counters that cover every such write
    (a counter trigger missing, no epoch)."""
    from integrations.source_mirror import CHANGE_EPOCH, CHANGE_TRIGGERS
    names = {row[0] for row in conn.execute(
        f"SELECT name FROM {schema}.sqlite_master WHERE type IN ('trigger', 'table')")}
    if not CHANGE_TRIGGERS <= names or "relation_change" not in names:
        return None
    epoch = conn.execute(f"SELECT value FROM {schema}.mirror_meta WHERE name = ?",
                         (CHANGE_EPOCH,)).fetchone()
    if epoch is None:
        return None
    total = conn.execute(f"SELECT count(*), coalesce(sum(n), 0) FROM {schema}.relation_change"
                         ).fetchone()
    return (epoch[0], total[0], total[1])


def mirror_subset(live: Path, out: Path, keys: Iterable[tuple[str, str]]) -> dict[str, Any]:
    """``delta_subsets.mirror_subset`` read by several connections on one snapshot, each
    checked by the live mirror's change mark (:func:`_snapshot_mark`)."""
    return _subsets.mirror_subset(live, out, keys, mark=_snapshot_mark)


# --------------------------------------------------------------------------- build

def build_delta(state_dir: Path, mirror: Path, delta_dir: Path, *, tenant: str = "plx",
                base_path: Path | None = None, environ: Mapping[str, str] | None = None,
                publish: bool = True, force_changed: Mapping[str, Sequence[Any]] | None = None,
                schema: Any = None, normalizer: Any = None, post_project: Any = None,
                workers: int | None = None, compact_only: bool = False) -> dict[str, Any]:
    """One cycle: discover changes since the served generation, project them with their
    closure into a new delta store and publish it. Returns the cycle report.

    ``compact_only``: fold every published layer into one (every change since the
    generation, open ones included, and their closure, read from the captures now); it
    discovers nothing and marks nothing done. Run apart from the cycles
    (``python3 -m ontology.delta compact``), so a cycle never waits for it."""
    from integrations.people_exclusion import ExclusionUnavailable, PeopleExclusion
    from ontology import project
    from ontology.schema import load_schema
    from operating import build_steps

    started = time.monotonic()
    report: dict[str, Any] = {"format": FORMAT, "started_at": _now(), "seconds": {}}

    def lap(name: str, since: float) -> float:
        now = time.monotonic()
        report["seconds"][name] = round(now - since, 2)
        return now

    environ = os.environ if environ is None else environ
    pg_base = None
    if pg_base_enabled(environ):
        from operating.pg import config as pg_config
        pg_base = pg_config.dsn(environ)
    base = Base(base_path or served_store(state_dir), postgres=pg_base,
                workers=lookup_workers(environ))
    state = State(delta_dir / "state.sqlite")
    # every pool this cycle opens is sized by the worker peak the last cycles measured
    PEAKS.peaks.clear()   # this cycle's stages' own
    peak = worker_peak(state)
    report["workers_sized"] = {"peak_bytes": peak["peak_bytes"], "peak_basis": peak["basis"],
                               "stage_peaks": peak["stage_peaks"]}
    captures: Captures | None = None
    busy = contextlib.ExitStack()
    from ontology.reading_budget import BUDGET_ENV
    budget_was = os.environ.get(BUDGET_ENV)
    documents: Path | None = None
    held: dict[str, dict[Any, set[str]]] = {}
    taken: dict[str, list[Any]] = {}
    timed: list[str] = []
    try:
        # what a killed cycle read is taken in, and its work directory removed
        report["swept"] = sweep(delta_dir)
        if state.get("base_digest") != base.digest:
            state.reset(base.digest)
            drop_kept(delta_dir)   # the new generation's readings are seeded instead
        readings = contextlib.ExitStack()
        readings.enter_context(kept(delta_dir, [state_dir / "mail-capture" / "blobs"]))
        report["base_digest"] = base.digest
        if base.postgres and not force_changed and not compact_only:
            # over Postgres the closure reads every earlier change from it: a listed layer
            # it has not applied is applied first, and while one stays unapplied (a stall,
            # a load) no layer is built over the incomplete base; the changes stay open
            behind = postgres_behind(state, base, environ, report)
            if behind:
                report["layer"] = "none: Postgres behind the published layers"
                report["status"] = "postgres_behind"
                report["postgres_behind"] = behind
                report["seconds"]["total"] = round(time.monotonic() - started, 2)
                return report
        schema = load_schema() if schema is None else schema
        plan = Plan(schema)
        try:
            exclusion = PeopleExclusion.from_env(environ)
            unavailable = exclusion.unavailable or (None if exclusion.count else
                                                    "exclusion_empty")
        except Exception as exc:  # noqa: BLE001 - no guard: mail is skipped, the rest runs
            exclusion, unavailable = None, f"exclusion_unreadable:{type(exc).__name__}"

        undecided: set[str] = set()
        decided: dict[str, bool] = {}

        def excluded(mailbox: str) -> bool:
            """Whether a mailbox's mail is left out of this cycle: every mailbox without
            the guard (the people set could not mark an excluded person's own mailbox the
            owner's); one the guard cannot decide now too (its mail is never read, and
            counted). An excluded person's own mailbox is read like any other (owner
            2026-12-13). The changed mail itself was decided when it was found (``discover``
            refuses before the closure); a mailbox only the closure or a back-link
            brought in (a thread's context) no longer fails the cycle after its
            closure was paid for (CC-P-01: 10.4 CPU-h of failed cycles). A followed
            message of such a mailbox stays open when the layer publishes: the first
            cycle that can decide its mailbox reads it."""
            if unavailable is not None:
                return True
            if mailbox in undecided:
                return True
            if mailbox in decided:
                return decided[mailbox]
            try:
                if exclusion.decides(mailbox):
                    exclusion.is_excluded(mailbox)   # an undecidable one raises: left out
                    decided[mailbox] = False
                    return False
            except ExclusionUnavailable:
                pass
            undecided.add(mailbox)
            return True
        t = time.monotonic()
        stores = {family: path for family, path in store_paths(state_dir).items()
                  if path.is_file()}
        if force_changed:   # a re-derivation check: only the records named, nothing found
            state.reset(base.digest)
            added = {}
        elif compact_only:
            added = {}
        else:
            added = discover(mirror, state_dir, base, state, plan, stores, exclusion,
                             unavailable, report)
            step = time.monotonic()
            reproject_requests(state, base, environ, report, excluded)
            report["discover_seconds"]["reproject"] = round(time.monotonic() - step, 2)
            step = time.monotonic()
            awaited_arrivals(state, base, report)
            report["discover_seconds"]["awaited"] = round(time.monotonic() - step, 2)
            # held records come back from their queue a batch a cycle, never all at once
            step = time.monotonic()
            taken = take_held(state, environ, report,
                              skip=("graph_mail",) if unavailable is not None else ())
            report["discover_seconds"]["held"] = round(time.monotonic() - step, 2)
        if unavailable is not None:   # mail is never read without the guard, forced or not
            report["mail_skipped"] = unavailable
        # records whose links are projected again whatever their content: a migration's
        # (reproject queue) and the held documents' (``ontology.delta_kept``)
        never_keep: dict[str, set[Any]] = {src: set() for src in SOURCES}
        for src, keys in (report.pop("_reprojected", None) or {}).items():
            never_keep.setdefault(src, set()).update(_tuple(k) for k in keys)
        for src, keys in (taken or {}).items():
            never_keep.setdefault(src, set()).update(_tuple(k) for k in keys)
        t = lap("discover", t)
        snapshot = [dict(layer) for layer in state.get("layers") or []]
        if compact_only and base.postgres:
            # nothing to fold over Postgres: the fold lets go of the layers it holds
            # (the count, size, age and byte-budget rules of a cycle), so the delta
            # folder shrinks hourly even when no cycle publishes (GA-F5)
            report["layer"] = "none: Postgres holds every layer"
            try:
                report["released"] = release_applied(state_dir, delta_dir, state, base,
                                                     environ, report)
            except Exception as exc:  # noqa: BLE001 - housekeeping: the fold never fails on it
                report["released"] = {"error": f"{type(exc).__name__}: {exc}"[:200]}
            return report
        if compact_only and len(snapshot) < 2:
            report["layer"] = "none: nothing to fold"
            return report
        # A fold holds every change since the generation, the ones a cycle has not
        # published yet too (their layer may never come): it replaces the layers it read,
        # so a change it left out would fall back to the served version.
        # Over Postgres no layer is cumulative: only the count of every change since the
        # generation is reported, never the changes read (they grow with every cycle).
        changed: dict[str, list[Any]] | None = None
        if base.postgres and not compact_only and not force_changed:
            report["changed"] = state.counts()
        else:
            changed = {s: state.changed(s) for s in SOURCES}
            if force_changed:
                for source, keys in force_changed.items():
                    changed[source] = sorted(set(changed.get(source, ())) | {_tuple(k) for k in keys}, key=_order)
            report["changed"] = {s: len(v) for s, v in changed.items()}
            if report.get("mail_skipped"):
                changed["graph_mail"] = []
        report["new_changes"] = added
        captures = Captures(state_dir, mirror)
        # open changes are followed here; a fold follows them too but marks nothing done
        fresh = {s: state.changed(s, open_only=True) for s in SOURCES}
        if force_changed:
            for source, keys in force_changed.items():
                fresh[source] = sorted(set(fresh.get(source, ())) | {_tuple(k) for k in keys}, key=_order)
        if report.get("mail_skipped"):
            fresh["graph_mail"] = []
        if base.postgres and not force_changed and not compact_only:
            # a backlog is followed a part a cycle, oldest first; the rest stays open
            fresh = cap_followed(state, fresh, environ, report)
        report["followed"] = {s: len(v) for s, v in fresh.items()}
        if not force_changed and not compact_only:
            short = preflight(sum(report["followed"].values()), delta_dir, environ)
            if short is not None:
                report["layer"] = "none: no room for this cycle"
                report["status"] = "preflight_refused"
                report["preflight"] = short
                report["seconds"]["total"] = round(time.monotonic() - started, 2)
                return report
        # over Postgres a cycle keeps its closure and mention listing until it publishes:
        # one that failed after them resumes from them, and closes (and reads the mentions
        # of) only the records opened or changed again since
        checkpoint = (_checkpoint_key(base, state, environ) if base.postgres and publish
                      and not force_changed and not compact_only else None)
        resumed = _resume(delta_dir, checkpoint, state) if checkpoint else None
        opened_as: dict[str, dict[str, Any]] | None = (
            {s: state.opened(s, fresh[s]) for s in SOURCES} if checkpoint else None)

        # owned records whose content did not change keep their served links (owner
        # decision 12-15, ``ontology.delta_kept``): over Postgres, in a publishing cycle
        keeping = bool(base.postgres) and publish and not force_changed and not compact_only
        own_rows = delta_kept.own_rows_bindings(schema) if keeping else frozenset()
        judge = delta_kept.Judge(plan, own_rows, mirror, stores) if keeping else None
        kept_records: dict[str, dict[Any, int]] = {}   # source -> record -> served capture
        kept_counts = {"candidates": 0, "kept": 0, "lost_on_recheck": 0}

        def keepable(part: Mapping[str, Iterable[Any]]) -> dict[str, set[Any]]:
            """The records of ``part`` that keep their links (``delta_kept``)."""
            if judge is None:
                return {}
            out: dict[str, set[Any]] = {}
            for src in delta_kept.KEPT_SOURCES:
                keys = [_tuple(k) for k in part.get(src, ())
                        if _tuple(k) not in never_keep.get(src, set())
                        and delta_kept.eligible(plan, own_rows, src, _tuple(k))]
                if not keys:
                    continue
                served = delta_kept.served_captures(base, src, keys)
                kept_counts["candidates"] += len(served)
                same = judge.same(src, keys, served)
                if same:
                    out[src] = same
                    kept_records.setdefault(src, {}).update({k: served[k] for k in same})
            return out

        def close(part: Mapping[str, list[Any]], counts: dict[str, Any]) -> dict[str, set[Any]]:
            """The closure of ``part`` (records of ``fresh``) with its back-links; a
            back-linked record is opened and joins ``fresh``."""
            got = closure(plan, base, captures, part, counts, state, keep=keepable(part))
            awaits = [counts.pop("_awaits", {})]
            # records waiting on an object these project as: projected with it (a back-link)
            waiting = state.waiting_on(counts.pop("_arriving", set()))
            counts["closure"]["awaited_met"] = sum(len(v) for v in waiting.values())
            # Back-links: a served object a changed record now links to is projected again
            # with all its partners and owned, so it lists the new link (up to BACKLINK_CAP
            # links: a hub's page keeps the served links until the next generation).
            gaining = counts.pop("_gaining", [])
            degrees = base.degree(gaining, BACKLINK_CAP)
            linked = [oid for oid in gaining if degrees[oid] <= BACKLINK_CAP]
            counts["closure"]["backlinked"] = len(linked)
            counts["closure"]["backlink_hubs_skipped"] = len(gaining) - len(linked)
            following = {s: set(fresh.get(s, ())) for s in SOURCES}
            extra: dict[str, list[Any]] = {}
            for handle in base.handles_of(linked).values():
                hit = record_of_handle(handle)
                if hit is not None and hit[1] not in following[hit[0]]:
                    extra.setdefault(hit[0], []).append(hit[1])
            for source, keys in waiting.items():
                extra.setdefault(source, []).extend(sorted(
                    set(keys) - following[source] - set(extra[source]), key=_order))
            if extra:
                again: dict[str, Any] = {}
                more = closure(plan, base, captures, extra, again, state,
                               keep=keepable(extra))
                awaits.append(again.pop("_awaits", {}))
                for source in SOURCES:
                    got[source] |= more[source]
                    if extra.get(source):
                        keys = sorted(set(extra[source]), key=_order)
                        if not force_changed:
                            state.add(source, keys)
                            if opened_as is not None:
                                opened_as[source].update(state.opened(source, keys))
                        fresh[source] = sorted(following[source] | set(keys), key=_order)
                        if changed is not None and source in changed:
                            changed[source] = sorted(set(changed[source]) | set(keys), key=_order)
            for found_waits in (awaits if publish and not force_changed else ()):
                state.await_targets(found_waits)
            return got

        # the records whose mentions this cycle reads: all it follows, or on a resume
        # after the mention listing only those opened or changed again since
        to_mention = fresh
        if resumed is not None:
            assert opened_as is not None
            since = {s: [k for k in fresh[s] if opened_as[s].get(json.dumps(k))
                         != resumed["read"][s].get(json.dumps(k))] for s in SOURCES}
            report["resumed"] = resumed["stage"]
            report["resumed_since"] = {s: len(v) for s, v in since.items() if v}
            report["closure"] = resumed["closure"]
            report["readings_seeded"] = resumed["readings_seeded"]
            found = resumed["found"]
            if any(since.values()):
                again: dict[str, Any] = {}
                for source, keys in close(since, again).items():
                    found[source] |= keys
                report["closure"]["resumed_since"] = again.get("closure", {})
                if resumed["stage"] == "mentions":   # opened by the back-links too
                    since = {s: [k for k in fresh[s] if opened_as[s].get(json.dumps(k))
                                 != resumed["read"][s].get(json.dumps(k))] for s in SOURCES}
            if resumed["stage"] == "mentions":
                to_mention = since
            report["followed"] = {s: len(v) for s, v in fresh.items()}
            t = lap("resumed", t)
        else:
            found = close(fresh, report)
            if checkpoint:
                _save_checkpoint(delta_dir, checkpoint, "closure", fresh, found, opened_as, report)
        # Closure is the only stage that reads through ``captures``; close all live capture
        # DB handles now so mail-capture/mirror SQLite WALs can checkpoint during the long
        # mentions, projection, and Postgres apply stages (prevents multi-GB WAL stalls).
        captures.close()
        captures = None
        read_at = time.monotonic()
        report["seconds"]["closure_read"] = round(read_at - t, 2)
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%f")
        work = delta_dir / f"work-{stamp}"
        work.mkdir(parents=True)
        busy.enter_context(_locked(work / ".busy"))   # prune leaves a busy work dir
        # files are read from here on (mentions, then the projection): under the budget,
        # except for a re-derivation check, which reads every file
        documents = None if force_changed else bound_reading(work, state, environ)
        if unavailable is not None:   # no mail at all, not even as a link partner
            found["graph_mail"] = set()
        # only the changed mail is read for mentions (a context message is never served),
        # and on a resume after the mention listing only the records not listed yet
        new_mail = sorted(k for k in to_mention["graph_mail"] if not excluded(k[0]))
        if new_mail and to_mention["graph_mail"]:
            # the identifiers the new mail names: every holder comes too (mentions)
            mail_subset(state_dir, work / "mentions", new_mail)
            readings.close()
            report["readings_seeded"] = report.get("readings_seeded", 0) + seed_readings(
                state_dir, delta_dir, _mail_digests(work / "mentions"))
            readings.enter_context(kept(delta_dir, [state_dir / "mail-capture" / "blobs"]))
            for handle in mention_targets(work / "mentions", base, report,
                                          domains=_internal_domains(environ),
                                          workers=workers):
                hit = record_of_handle(handle)
                if hit is not None and hit[0] != "graph_mail":
                    found[hit[0]].add(hit[1])
            shutil.rmtree(work / "mentions", ignore_errors=True)
        if to_mention.get("sharepoint"):
            # the identifiers the changed files name: every holder comes too (mentions)
            mentions = work / "mentions-sharepoint"
            sharepoint_subset(state_dir, mentions, to_mention["sharepoint"])
            readings.close()
            report["readings_seeded"] = report.get("readings_seeded", 0) + seed_readings(
                state_dir, delta_dir, _drive_digests(mentions))
            readings.enter_context(kept(delta_dir, [sharepoint_paths(state_dir)[0].parent
                                                    / "blobs"]))
            for handle in mention_targets(mentions, base, report, family="sharepoint",
                                          workers=workers):
                hit = record_of_handle(handle)
                if hit is not None:
                    found[hit[0]].add(hit[1])
            shutil.rmtree(mentions, ignore_errors=True)
        for family, live in stores.items():
            if to_mention.get(family):
                for handle in store_mention_targets(family, live, to_mention[family], work,
                                                    base, report):
                    hit = record_of_handle(handle)
                    if hit is not None:
                        found[hit[0]].add(hit[1])
        report["seconds"]["mentions_read"] = round(time.monotonic() - read_at, 2)
        if checkpoint:
            _save_checkpoint(delta_dir, checkpoint, "mentions", fresh, found, opened_as, report)
        # A layer projects only the changes no earlier layer holds (with their closure);
        # every MAX_LAYERS layers (or with nothing published yet) one cumulative layer
        # replaces them all.
        layers = snapshot if publish and not force_changed else []
        layers = [layer for layer in layers if Path(layer["store"]).is_file()]
        # over Postgres every earlier change is in the base already: never cumulative.
        # Over SQLite after a Postgres base dropped layers (``pointer_partial``): the
        # layers no longer hold every change, so the next one holds them all again.
        compact = compact_only or (not base.postgres and (
            not layers or len(layers) >= MAX_LAYERS or bool(state.get("pointer_partial"))))
        if compact:
            assert changed is not None
            records = {s: (state.context(s) | set(changed[s]) | found[s]) for s in SOURCES}
            mine = changed
        else:
            records = {s: set(found[s]) for s in SOURCES}
            mine = fresh
            if not any(fresh.values()):
                report["seconds"]["total"] = round(time.monotonic() - started, 2)
                report["layer"] = "none: nothing new"
                if publish and not force_changed and (
                        environ.get("PLX_DELTA_PG") == "1" or base.postgres):
                    # every record each source's scan found is in a published layer: in
                    # the served data once Postgres holds them all (``note_reads``)
                    report["reads"] = _note_reads_now(
                        environ, cycle_reads(report, _left_open(report, fresh, undecided)),
                        [Path(item["store"]).name for item in state.get("layers") or []])
                (delta_dir / CHECKPOINT).unlink(missing_ok=True)
                shutil.rmtree(work, ignore_errors=True)
                return report
        report["layer"] = "compacted" if compact else "added"
        t = lap("closure", t)

        sub_state = work / "state"
        for key in fresh["graph_mail"]:   # each followed message's mailbox is decided or kept
            excluded(key[0])
        sources: dict[str, Any] = {}
        outs: dict[str, Path] = {}

        def subset_jobs() -> tuple[dict[str, Callable[[], Any]], set[Any]]:
            """The subset builds of ``records`` (each its own file: ``build_all``) and the
            mail records among them."""
            jobs: dict[str, Callable[[], Any]] = {}
            mail = {k for k in records["graph_mail"] if not excluded(k[0])}
            if mail:
                jobs["graph_mail"] = functools.partial(
                    mail_subset, state_dir, sub_state, sorted(mail, key=_order))
            if records["portal_api"]:
                jobs["portal_api"] = functools.partial(
                    mirror_subset, mirror, work / "mirror.sqlite",
                    sorted(records["portal_api"], key=_order))
            if records["sharepoint"]:
                jobs["sharepoint"] = functools.partial(
                    sharepoint_subset, state_dir, sub_state,
                    sorted(records["sharepoint"], key=_order))
            outs.clear()
            for family, live in stores.items():
                if records[family]:
                    outs[family] = out = sub_state / live.relative_to(state_dir)
                    out.parent.mkdir(parents=True, exist_ok=True)
                    jobs[family] = functools.partial(
                        store_subset, live, out, sorted(records[family], key=_order))
            return jobs, mail
        with contextlib.ExitStack() as stack:
            # the subset files are built at once, then seeded and opened in the order they
            # always were
            jobs, mail_keys = subset_jobs()
            report["subsets"] = build_subsets(jobs)
            if kept_records:
                # the kept records judged again on this snapshot, the one the projection
                # reads: one whose captures moved since is closed with its partners
                again = delta_kept.Judge(
                    plan, own_rows, work / "mirror.sqlite" if records["portal_api"] else None,
                    dict(outs))
                lost: dict[str, list[Any]] = {}
                for src, served in kept_records.items():
                    same = again.same(src, served, served)
                    lost_keys = sorted(set(served) - same, key=_order)
                    if lost_keys:
                        lost[src] = lost_keys
                        for key in lost_keys:
                            del served[key]
                if lost:
                    kept_counts["lost_on_recheck"] = sum(len(v) for v in lost.values())
                    reread = Captures(state_dir, mirror)
                    try:
                        more = closure(plan, base, reread, lost, {}, state)
                    finally:
                        reread.close()
                    for src in SOURCES:
                        found[src] |= more[src]
                        records[src] |= more[src]
                    jobs, mail_keys = subset_jobs()
                    report["subsets_again"] = build_subsets(jobs)
            kept_counts["kept"] = sum(len(v) for v in kept_records.values())
            report["links_kept"] = dict(kept_counts)
            if undecided:   # a count only: the mailboxes are people's addresses
                report["mail_undecided_mailboxes"] = len(undecided)
            if mail_keys:
                readings.close()
                report["readings_seeded"] = report.get("readings_seeded", 0) + seed_readings(
                    state_dir, delta_dir, _mail_digests(sub_state))
                sources["graph_mail"] = stack.enter_context(project.MailCaptures(
                    sub_state, internal_domains=_internal_domains(environ)))
            if records["portal_api"]:
                sources["portal_api"] = stack.enter_context(
                    project.MirrorCaptures(work / "mirror.sqlite"))
            if records["sharepoint"]:
                readings.close()
                report["readings_seeded"] = report.get("readings_seeded", 0) + seed_readings(
                    state_dir, delta_dir, _drive_digests(sub_state))
                sources["sharepoint"] = stack.enter_context(project.SharePointCaptures(sub_state))
            for family, out in outs.items():
                sources[family] = stack.enter_context(project.capture_source(family, out))
            report["records"] = {s: len(v) for s, v in records.items()}
            t = lap("subset", t)
            readings.close()   # the build keeps its own readings (the same files)
            store = delta_dir / f"delta-{stamp}.sqlite"
            steps = (build_steps.post_project(state_dir, tenant, scratch=work / "scratch")
                     if post_project is None else post_project)
            built = project_layer(store, schema, sources, steps, work=work,
                                  delta_dir=delta_dir, normalizer=normalizer,
                                  workers=workers, report=report, environ=environ)
            report["projected"] = {k: built.get("counts", {}).get(k) for k in
                                   ("objects", "versions", "values", "links", "identifiers")}
            if documents is not None:
                held, timed = held_documents(documents, sub_state, mine, report)
            t = lap("project", t)
        reads = None
        if not force_changed and not compact_only:
            reads = cycle_reads(report, _left_open(report, fresh, undecided))
        owned_ids = finish_store(store, base, mine, reads,
                                 through={"portal_api": state.get("portal_capture")})
        if kept_records:
            # the owned objects whose served links to unowned objects stay as served
            # (``ontology.delta_kept``; read by ``operating.pg.ontology_delta``)
            keeps = sorted(oid for oid, (src, key) in owned_ids.items()
                           if _tuple(key) in kept_records.get(src, {}))
            delta_kept.note_kept(store, keeps)
            report["links_kept"]["objects"] = len(keeps)
        # the files pending are those of every held record, queued or held by this layer
        projected = {s: {_tuple(k) for k in keys} for s, keys in mine.items()}
        waiting = {s: [k for k in keys if k not in projected.get(s, set())]
                   for s, keys in state.queued().items()}
        if documents is not None or any(waiting.values()):
            documents_report = report.setdefault(
                "documents", {"pending": 0, "timed_out": 0, "left_to_generation": 0,
                              "held_open": {}})
            documents_report["pending"] = state.pending_files(mine, held)
            documents_report["queued"] = sum(len(v) for v in waiting.values())
            listed = {s: sorted(set(waiting.get(s, ())) | set(held.get(s, {})), key=_order)
                      for s in SOURCES}
            note_documents(store, documents_report, {s: v for s, v in listed.items() if v})
        report["owned"] = owned = len(owned_ids)
        t = lap("finish", t)
        shutil.rmtree(work, ignore_errors=True)
        report["store"] = str(store)
        report["seconds"]["total"] = round(time.monotonic() - started, 2)
        if publish:
            layer = {"store": str(store.resolve()), "owned": owned}
            with _locked(delta_dir / ".layers.lock"), state.transaction():
                # the layers as they are now (a fold or a cycle may have published since
                # this one read them): a new layer goes on top; a fold replaces the
                # layers it read and keeps the ones added since on top of it
                now = [dict(item) for item in state.get("layers") or []]
                read = {item["store"] for item in layers}
                newer = [item for item in now if item["store"] not in read]
                if compact_only:      # the fold under the layers added since it began
                    layers = newer + [layer]
                elif compact:         # a cycle folding inline holds the newest changes too
                    layers = [layer] + newer
                elif base.postgres:   # layers Postgres holds leave the pointer (kept: a few)
                    released: dict[str, Any] = {}
                    layers = [layer] + _not_in_postgres(
                        now, base.conn, keep=PG_KEPT_LAYERS,
                        release=_release_rule(state_dir, environ, released))
                    if released:
                        report["released"] = released
                else:
                    layers = [layer] + now
                # whether the layers still hold every change since the generation: a fold
                # or cumulative layer does; a Postgres base dropping one makes them partial
                kept_stores = {item["store"] for item in layers}
                if compact:
                    partial = False
                else:
                    partial = bool(state.get("pointer_partial")) or any(
                        item["store"] not in kept_stores for item in now)
                publish_pointer(delta_dir, layers, base, report, partial=partial)
                state.put("layers", layers)
                state.put("pointer_partial", partial)
                # only now are the changes this layer holds marked done: a cycle that
                # fails before this leaves them open, and the next cycle projects them
                # a message of a mailbox the guard could not decide was never read: it
                # stays open (and out of the kept context), for the first cycle that can
                # decide its mailbox (CC-P-01 review)
                for source in ("graph_mail",):
                    for keys in (fresh, found):
                        if source in keys and undecided:
                            keys[source] = type(keys[source])(
                                k for k in keys[source] if k[0] not in undecided)
                if not force_changed and not compact_only:
                    state.close_over(found, fresh, opened_as)
                state.remember_owned(owned_ids)
                state.settle_awaited(owned_ids)
                # a record holding a file not read yet is queued (a fold re-projecting a
                # queued one keeps it there): a later cycle takes it back with its reading
                state.hold(held, mine)
                adapt_held_batch(state, environ, taken, held, report)
                state.timed_out(timed)
            (delta_dir / CHECKPOINT).unlink(missing_ok=True)   # its records are closed
            report["pruned"] = prune(delta_dir, keep={Path(item["store"]) for item in layers})
            if environ.get("PLX_DELTA_PG") == "1" or base.postgres:
                # the same layer into the Postgres ontology, over the generation it holds
                # (``operating.pg.ontology_delta``), with any listed layer an earlier cycle
                # failed to apply, oldest first; a failure there never fails the cycle
                try:
                    from operating.pg import config as pg_config
                    from operating.pg.ontology_delta import apply_listed
                    report["postgres"] = apply_listed(
                        [item["store"] for item in layers], pg_config.dsn(environ),
                        state_dir=state_dir, environ=environ)
                    if report["postgres"].get("stalled"):   # loud: the cycle's status too
                        report["status"] = "postgres_stalled"
                    # the traverse facts of the version Postgres holds now, folded over
                    # the layers since the kept version; never read in full in the cycle
                    # (12-14: hours under the unit's memory bound, the next cycle waiting):
                    # the follower reads them in full when no fold can (``_keep_facts``)
                    from operating.pg.ontology_delta import _keep_facts
                    _keep_facts(pg_config.dsn(environ), report["postgres"],
                                base.path if base.path.is_file() else None, whole=False)
                except Exception as exc:  # noqa: BLE001 - reported; SQLite layers serve
                    report["postgres"] = {"applied": False,
                                          "error": f"{type(exc).__name__}"[:120]}
            t = lap("postgres", t)
            # the facts are read and kept after the Postgres apply: a layer is served
            # from Postgres first, and a slow facts read never delays its apply
            report["layer_facts"] = keep_layer_facts(layer["store"],
                                                   workers=report.get("workers") or 1)
            t = lap("layer_facts", t)
            if isinstance(report.get("postgres"), dict):
                # once per cycle, after everything a reader waits on: the bare mentions of
                # the records this cycle changed (SQL rechecks, changed mails read again,
                # bounded); its seconds count in the apply cost (``ops_alarms``)
                from operating.pg import config as pg_config
                from operating.pg.ontology_delta import refresh_bare_cycle
                report["bare_mentions"] = refresh_bare_cycle(
                    pg_config.dsn(environ), report["postgres"],
                    [item["store"] for item in layers])
                t = lap("bare_mentions", t)
        return report
    finally:
        if budget_was is None:
            os.environ.pop(BUDGET_ENV, None)
        else:
            os.environ[BUDGET_ENV] = budget_was
        if captures is not None:
            captures.close()
        if "readings" in locals():
            readings.close()
        busy.close()
        base.close()
        try:
            note_worker_peak(state, report)
        except sqlite3.Error as exc:   # said in the journal; the next cycle sizes by the last kept
            print(f"delta: worker peak not kept: {type(exc).__name__}: {exc}",
                  file=sys.stderr, flush=True)
        finally:
            PEAKS.peaks.clear()   # one cycle's: kept in the state above, never carried on
        state.close()


KEPT = ("readings.sqlite", "member-readings.sqlite", "fields.sqlite")
# Over a Postgres base: the newest layers the pointer keeps after Postgres applied them,
# as many as a SQLite base serves at once. Its readers take each layer by name (the search
# index follower, the incremental proactive pass, the AI watcher): over a SQLite base a
# fold presents every change again, over Postgres a layer dropped is never presented
# again, so a reader gets this many cycles (with something new: about 8 h) to take it in.
PG_KEPT_LAYERS = MAX_LAYERS - 1
# A layer Postgres has applied leaves the pointer before ``PG_KEPT_LAYERS`` newer ones
# exist when it is big (``RELEASE_BYTES`` or more, ``PLX_DELTA_RELEASE_BYTES``) or old
# (``RELEASE_DAYS``, ``PLX_DELTA_RELEASE_DAYS``) and every reader following the layers
# by name has taken it in (``layer_holders``): 11-12 the 37.9 GB catch-up layer, folded
# into Postgres hours before, was kept on disk until 47 newer layers came. 0 or less (or
# a value that is no number): that kind of release is off, layers kept by count alone.
RELEASE_BYTES = 1 << 30
RELEASE_DAYS = 2.0
# The bytes of applied layers kept on disk at most besides the newest
# (``PLX_DELTA_KEEP_BYTES``; 0 or no number: no bound): past it the oldest applied layers
# go even while a stalled reader holds them (GA-F5, 11-13: 23 layers, 23 GB, held by an
# incremental proactive pass that had not run for 16 h; target 1-3 GB): a reader whose
# last run is older than ``STALE_READER_HOURS`` holds none past the budget. Such a reader
# skips a layer that went (``proactive_incremental`` reads a layer's owned ids and skips one
# it cannot open; its whole pass judges those records); the report names the layers let go
# and the stalled readers that held them (``over_budget``, ``over_budget_stalled``), and
# those a running reader still holds (``over_budget_held``).
KEEP_BYTES = 3 << 30
# Past the budget a layer still goes only when every reader holding it is stalled: its
# last run older than this (``PLX_DELTA_STALE_READER_HOURS``); a reader running now keeps
# its layers whatever the budget (the search follower reads only the layers the pointer
# lists, so a layer dropped before it took it in would never be indexed).
STALE_READER_HOURS = 4.0
# A reader whose last run is older than this is not following the layers: it holds none
# (the count rule never waited for a stopped reader either: ``PG_KEPT_LAYERS`` cycles).
READER_IDLE_HOURS = 24.0


def exclusion_journal(state_dir: Path, environ: Mapping[str, str]
                      ) -> dict[str, Any] | None:
    """After each cycle or fold, when Postgres serves: the rows of mail a capture run
    withheld after it was projected (its journalled handles) removed from Postgres
    (``operating.pg.ontology_delta.purge_exclusion_journal``), whether or not the cycle
    changed anything. None when Postgres is not served; ``{"error": ...}`` when the
    journal or Postgres cannot be read (the caller fails the cycle loudly)."""
    if not (environ.get("PLX_DELTA_PG") == "1" or pg_base_enabled(environ)):
        return None
    try:
        from operating.pg import config as pg_config
        from operating.pg.ontology_delta import purge_exclusion_journal
        return purge_exclusion_journal(state_dir, pg_config.dsn(environ))
    except Exception as exc:  # noqa: BLE001 - reported: the cycle line's error
        return {"error": type(exc).__name__[:120]}


def postgres_behind(state: "State", base: Base, environ: Mapping[str, str],
                    report: dict[str, Any]) -> list[str]:
    """The published layers (``state``'s, names) Postgres has not applied, after applying
    them (``apply_listed``, oldest first) when there are any; none: the base is current."""
    stores = [item["store"] for item in state.get("layers") or []
              if Path(item["store"]).is_file()]
    if not stores:
        return []

    def missing() -> list[str]:
        names = [Path(store).name for store in stores]
        applied = {row[0] for row in base.conn.execute(
            "SELECT substr(name, 7) FROM load_state WHERE name IN (SELECT 'delta:' || value "
            "FROM json_each(?))", (json.dumps(names),))}
        return [name for name in names if name not in applied]

    if not missing():
        return []
    try:
        from operating.pg import config as pg_config
        from operating.pg.ontology_delta import apply_listed
        report["postgres_before"] = apply_listed(stores, pg_config.dsn(environ))
    except Exception as exc:  # noqa: BLE001 - reported; the cycle waits for Postgres
        report["postgres_before"] = {"applied": False, "error": f"{type(exc).__name__}"[:120]}
    return missing()


def _not_in_postgres(layers: Sequence[Mapping[str, Any]], conn: Any, *, keep: int,
                     release: Any = None) -> list[dict[str, Any]]:
    """``layers`` (newest first) without those Postgres has applied, past the newest
    ``keep``, and without the applied ones ``release`` (applied names -> names to let
    go, :func:`_release_rule`) lets go of within them."""
    names = [Path(item["store"]).name for item in layers]
    applied = {row[0] for row in conn.execute(
        "SELECT substr(name, 7) FROM load_state WHERE name IN (SELECT 'delta:' || value "
        "FROM json_each(?))", (json.dumps(names),))}
    # only those the count keeps (past it they go, as before)
    let_go = set(release([n for n in names[:keep] if n in applied], layers)) \
        if release is not None else set()
    return [dict(item) for n, item in enumerate(layers)
            if Path(item["store"]).name not in applied
            or (n < keep and Path(item["store"]).name not in let_go)]


def _env_number(environ: Mapping[str, str], name: str, default: float) -> float:
    """``environ[name]`` as a number (``default`` when unset); no number: 0 (off)."""
    raw = environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        return 0.0
    return value   # NaN, negative, infinite: never reached (off)


def _release_rule(state_dir: Path, environ: Mapping[str, str], out: dict[str, Any]) -> Any:
    """The rule letting go of applied layers early (``RELEASE_BYTES``/``RELEASE_DAYS``):
    a function of (applied names, the layers) returning the names to let go; what it
    decided goes into ``out`` (released, and held with the readers holding them)."""
    big = _env_number(environ, "PLX_DELTA_RELEASE_BYTES", RELEASE_BYTES)
    days = _env_number(environ, "PLX_DELTA_RELEASE_DAYS", RELEASE_DAYS)
    budget = _env_number(environ, "PLX_DELTA_KEEP_BYTES", KEEP_BYTES)
    stale = _env_number(environ, "PLX_DELTA_STALE_READER_HOURS", STALE_READER_HOURS)

    def rule(applied: Sequence[str], layers: Sequence[Mapping[str, Any]]) -> set[str]:
        now = time.time()
        over = _over_budget(applied, layers, budget)
        if over:
            running = layer_holders(state_dir, sorted(over), now=now,
                                    idle_hours=stale if stale > 0 else READER_IDLE_HOURS)
            anyone = layer_holders(state_dir, sorted(over), now=now)
            held_over = {name: sorted(who) for name, who in running.items() if who}
            stalled = {name: sorted(anyone[name] - running[name]) for name in over
                       if anyone[name] - running[name]}
            over = {name for name in over if name not in held_over}
            if over:
                out["over_budget"] = sorted(over)
            if stalled:
                out["over_budget_stalled"] = {n: w for n, w in stalled.items() if n in over}
            if held_over:
                out["over_budget_held"] = held_over
        due = []
        for item in layers:
            path = Path(item["store"])
            if path.name not in applied:
                continue
            try:
                st = path.stat()
            except OSError:
                continue   # gone already: the count rule decides, as before
            if (big > 0 and st.st_size >= big) or \
                    (days > 0 and now - st.st_mtime >= days * 86400):
                due.append(path.name)
        if not due:
            return over
        holders = layer_holders(state_dir, due, now=now)
        held = {name: sorted(who) for name, who in holders.items() if who}
        free = {name for name in due if name not in held}
        if free:
            out["layers"] = sorted(free)
        if held:
            out["held"] = held
        return free | over

    return rule


def release_applied(state_dir: Path, delta_dir: Path, state: "State", base: "Base",
                    environ: Mapping[str, str], report: dict[str, Any]) -> dict[str, Any]:
    """Drop from the pointer the published layers Postgres holds that a cycle would drop
    (:func:`_not_in_postgres` with :func:`_release_rule`), then prune their files; the
    pointer is marked partial when any went (its newest layer and everything else it says
    unchanged). Returns what was decided."""
    released: dict[str, Any] = {}
    with _locked(delta_dir / ".layers.lock"), state.transaction():
        now = [dict(item) for item in state.get("layers") or []]
        if not now:
            return released
        kept = _not_in_postgres(now, base.conn, keep=PG_KEPT_LAYERS,
                                release=_release_rule(state_dir, environ, released))
        if now[0] not in kept:   # the newest layer always stays served
            kept.insert(0, dict(now[0]))
        if len(kept) == len(now):
            return released
        # the published pointer as it is (its newest layer, times and counts), less the
        # layers let go: nothing new is served, so nothing else of it changes
        try:
            body = json.loads((delta_dir / POINTER).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            body = None
        if not isinstance(body, dict) or body.get("base_digest") != base.digest:
            released["skipped"] = "pointer_unreadable"
            return released
        names = {item["store"] for item in kept}
        body["layers"] = [item for item in body.get("layers") or [] if item.get("store") in names]
        body["partial"] = True
        _write_durable(delta_dir / POINTER, json.dumps(body, sort_keys=True))
        state.put("layers", kept)
        state.put("pointer_partial", True)
    released["dropped"] = sorted(Path(item["store"]).name for item in now if item not in kept)
    report["pruned"] = prune(delta_dir, keep={Path(item["store"]) for item in kept})
    return released


def _over_budget(applied: Sequence[str], layers: Sequence[Mapping[str, Any]],
                 budget: float) -> set[str]:
    """The applied layers (names) past ``budget`` bytes: ``layers`` newest first (the
    cycle's new layer is not among them; the fold keeps its newest itself), applied ones
    kept newest first while their sizes sum to at most ``budget``; the older applied ones
    are over it. A layer not applied is never counted or let go; a size that cannot be
    read counts as 0 (it is gone already)."""
    if not budget or budget <= 0:
        return set()
    applied = set(applied)
    total, over = 0, set()
    for item in layers:
        name = Path(item["store"]).name
        if name not in applied:
            continue
        try:
            total += Path(item["store"]).stat().st_size
        except OSError:
            continue
        if total > budget:
            over.add(name)
    return over


# The readers taking each layer in by name (beside the Postgres follower, whose applied
# layers are ``load_state``'s): what each has taken in is read from its own state, where
# it keeps it. Paths as the readers name them (``operating.embed.follow``: cursor
# ``<state>/search/follow.json``; ``operating.proactive_incremental``: ``<inbox>``
# ``.changes.sqlite`` beside the served store's inbox; ``operating.ai_watcher``:
# ``<state>/ai-watcher/``); read here without importing them (this module is the cycle's).
SEARCH_CURSOR = ("search", "follow.json")
PROACTIVE_CHANGES_SUFFIX = ".gap-inbox.sqlite.changes.sqlite"
WATCHER_DIR = "ai-watcher"


def _when(text: Any) -> float | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        moment = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    return moment.timestamp()


def _reader_state(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)


def _search_taken(state_dir: Path) -> tuple[float | None, set[str]] | str | None:
    """(last run, layers taken in) of the search follower (a cursor of another
    generation names none of these layers: it holds them); None: no cursor or an
    unreadable one (it holds every layer); "absent" (the others): not set up."""
    path = state_dir.joinpath(*SEARCH_CURSOR)
    if not path.exists():
        return None   # the follower serves search wherever layers are: no cursor holds all
    try:
        cursor = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(cursor, dict) or not isinstance(cursor.get("layers") or [], list):
        return None
    partial = cursor.get("partial") if isinstance(cursor.get("partial"), dict) else {}
    taken = {Path(str(p)).name for p in cursor.get("layers") or []}
    taken.discard(Path(str(partial.get("layer") or "")).name)   # stopped inside it
    return _when(cursor.get("updated_at")), taken


def _proactive_taken(state_dir: Path) -> tuple[float | None, set[str]] | str | None:
    store = served_store(state_dir)
    inbox = store.with_name(store.name + ".gap-inbox.sqlite")
    changes = store.with_name(store.name + PROACTIVE_CHANGES_SUFFIX)
    if not changes.exists():
        # no inbox: the incremental pass returns at once (the full pass makes one)
        return "absent" if not inbox.exists() else None
    try:
        with contextlib.closing(_reader_state(changes)) as conn:
            reader = dict(conn.execute("SELECT key, value FROM meta").fetchall()).get("reader")
            if reader is not None and json.loads(reader) == "generation_only":
                return "absent"   # it reads the generation alone: no layer is its
            last = conn.execute("SELECT max(at) FROM passes").fetchone()[0]
            taken = {Path(str(r[0])).name for r in conn.execute("SELECT layer FROM layers")}
    except (sqlite3.Error, ValueError, TypeError):
        return None
    return _when(last), taken


def _watcher_taken(state_dir: Path) -> tuple[float | None, set[str]] | str | None:
    folder = state_dir / WATCHER_DIR
    try:   # the watcher's own reading: unset or unreadable is off (its service exits)
        switch = json.loads((folder / "switch.json").read_text(encoding="utf-8")).get("state")
    except (OSError, ValueError, AttributeError):
        switch = "off"
    if switch not in ("on", "dry"):
        return "absent"
    store = folder / "watcher.sqlite"
    if not store.exists():
        return None   # on, not run yet: its first run takes in every layer listed
    try:
        with contextlib.closing(_reader_state(store)) as conn:
            last = conn.execute("SELECT max(run_at) FROM runs").fetchone()[0]
            rows = conn.execute("SELECT rowid, store, seen_at FROM layers").fetchall()
    except sqlite3.Error:
        return None
    if rows:
        latest = max(rows, key=lambda r: (_when(r[2]) or 0.0, r[0]))[1]
        if isinstance(latest, str) and latest.startswith(("feed:", "postgres:")):
            return "absent"   # follows Postgres / change_feed, not .sqlite delta files
    taken = {Path(str(r[1])).name for r in rows}
    return _when(last), taken


LAYER_READERS = (("search_follow", _search_taken), ("proactive_incremental", _proactive_taken),
                 ("ai_watcher", _watcher_taken))


def layer_holders(state_dir: Path, names: Iterable[str], *, now: float | None = None,
                  idle_hours: float = READER_IDLE_HOURS) -> dict[str, set[str]]:
    """For each layer name, the readers still holding it: a reader set up and following
    (a run within ``READER_IDLE_HOURS``, or no run yet) that has not taken it in, or whose
    state is unreadable (it holds every layer: fail closed)."""
    now = time.time() if now is None else now
    names = list(names)
    out: dict[str, set[str]] = {name: set() for name in names}
    for reader, taken_of in LAYER_READERS:
        try:
            found = taken_of(state_dir)
        except Exception:  # noqa: BLE001 - unreadable: it holds every layer
            found = None
        if found == "absent":
            continue
        if found is None:
            for name in names:
                out[name].add(reader)
            continue
        last, taken = found
        if last is not None and now - last > idle_hours * 3600:
            continue   # stopped: not following the layers
        for name in names:
            if name not in taken:
                out[name].add(reader)
    return out


def seed_readings(state_dir: Path, delta_dir: Path, digests: Iterable[str]) -> int:
    """Copy into the delta's own kept readings (PDF text, container members, document
    fields) the rows the generation builds kept for these file digests, read without
    writing the builds' files: a cycle parses only files no build parsed, and the delta's
    files hold only what its layers read (pruned by use as a build's are). Returns rows
    copied."""
    copied = 0
    wanted = sorted({d for d in digests if isinstance(d, str) and len(d) == 64})
    if not wanted:
        return 0
    for name in KEPT:
        source = state_dir / "projection" / name
        if not source.is_file():
            continue
        target = delta_dir / name
        with contextlib.closing(sqlite3.connect(target, timeout=60)) as dst:
            os.chmod(target, 0o600)
            dst.execute("ATTACH DATABASE ? AS kept", (f"file:{source}?mode=ro",))
            tables = [(r[0], r[1]) for r in dst.execute(
                "SELECT name, sql FROM kept.sqlite_master WHERE type = 'table' AND "
                "name NOT LIKE 'sqlite_%' AND name != 'meta'")]
            dst.execute("BEGIN")
            for table, sql in tables:
                dst.execute(sql.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
                columns = [r[1] for r in dst.execute(f"PRAGMA kept.table_info({table})")]
                if "key" not in columns:
                    continue
                for digest in wanted:   # keys lead with the file's digest
                    low = json.dumps([digest])[:-1]
                    copied += dst.execute(
                        f"INSERT OR IGNORE INTO main.{table} SELECT * FROM kept.{table} "
                        "WHERE key >= ? AND key < ?", (low, low + "\uffff")).rowcount
            dst.execute("COMMIT")
    return copied


def _mail_digests(mail_state: Path) -> list[str]:
    db = mail_state / "mail-capture" / "capture.db"
    if not db.is_file():
        return []
    with contextlib.closing(_ro(db)) as conn:
        return [r[0] for r in conn.execute(
            "SELECT content_sha256 FROM attachments WHERE content_sha256 IS NOT NULL")]


@contextlib.contextmanager
def kept(delta_dir: Path, blobs: Sequence[Any]) -> Iterator[None]:
    """While open, files are read through the delta's kept readings, member readings and
    document fields (``KEPT`` in ``delta_dir``), and new ones kept there: read in place by
    every cycle and its build (never moved into a work directory, where a killed cycle
    would strand them), committed every few seconds (``reading_budget.BoundedReadings``)
    and never pruned by use, so they hold every file a layer read since the served
    generation (dropped with the state when it changes: :func:`drop_kept`)."""
    from integrations import captured_text
    from integrations.kept_members import kept_members
    from ontology import document_fields
    from ontology.project import derivation_code
    from ontology.reading_budget import BoundedFields, BoundedReadings
    readings = BoundedReadings(delta_dir / KEPT[0], captured_text.readings_code())
    try:
        fields = BoundedFields(delta_dir / KEPT[2], derivation_code())
    except BaseException:
        readings.close(prune=False)
        raise
    captured_text._CACHE.backing, document_fields._FIELDS.backing = readings, fields
    try:
        with kept_members(delta_dir / KEPT[1], blobs, build=False):
            yield
    finally:
        captured_text._CACHE.backing = document_fields._FIELDS.backing = None
        readings.close(prune=False)
        fields.close(prune=False)


def drop_kept(delta_dir: Path) -> None:
    """Remove the delta's kept readings (a new served generation: its own are seeded)."""
    for name in KEPT:
        for suffix in ("", "-wal", "-shm"):
            (delta_dir / (name + suffix)).unlink(missing_ok=True)


def bound_reading(work: Path, state: State, environ: Mapping[str, str]) -> Path | None:
    """Bound the cycle's reading of captured files (``ontology.reading_budget``, through
    this process's environment, so the build's workers inherit it): for
    ``DOCUMENT_SECONDS`` from now (when the cycle's reading starts, so every cycle reads
    some files however long its discovery took), each file up to its limit
    (:meth:`State.document_limits`). Returns the log of the files left pending; None when
    reading is unbounded."""
    from ontology import reading_budget

    def number(name: str, default: float) -> float:
        try:
            return float(environ.get(name, default))
        except (TypeError, ValueError):
            return default
    seconds = number("PLX_DELTA_DOCUMENT_SECONDS", DOCUMENT_SECONDS)
    if seconds <= 0:
        return None
    limit = number("PLX_DELTA_DOCUMENT_LIMIT", DOCUMENT_LIMIT)
    limits = work / "document-limits.json"
    limits.write_text(json.dumps(state.document_limits(max(limit, 0.0)), sort_keys=True),
                      encoding="utf-8")
    log = work / "documents-pending.tsv"
    os.environ[reading_budget.BUDGET_ENV] = json.dumps({
        "deadline": time.time() + seconds,
        "limit": limit if limit > 0 else None, "log": str(log), "limits": str(limits)})
    reading_budget.install()
    return log


def held_batch(state: State, environ: Mapping[str, str]) -> tuple[int, bool]:
    """(records a cycle takes back from the held queue, whether the number is fixed by
    ``PLX_DELTA_HELD_BATCH``)."""
    raw = environ.get("PLX_DELTA_HELD_BATCH")
    if raw is not None and raw.strip():
        try:
            return max(int(float(raw)), 0), True
        except ValueError:
            pass   # not a number: the adaptive batch
    kept = state.get("held_batch")
    if isinstance(kept, int) and not isinstance(kept, bool):
        return min(max(kept, HELD_BATCH_MIN), HELD_BATCH_MAX), False
    return HELD_BATCH, False


def take_held(state: State, environ: Mapping[str, str], report: dict[str, Any], *,
              skip: Iterable[str] = ()) -> dict[str, list[Any]]:
    """Open again a batch of the held records (:meth:`State.take`): the batch less the
    records already open, and at least a quarter of it (one at least), so a burst of
    changes delays the queue without stopping it. ``skip``: sources this cycle does not follow."""
    batch, _fixed = held_batch(state, environ)
    sources = [s for s in SOURCES if s not in set(skip)]
    count = max(batch - state.open_count(sources), batch // 4, 1) if batch else 0
    taken = state.take(count, sources)
    report["held_queue"] = {"batch": batch, "taken": sum(len(v) for v in taken.values())}
    return taken


def cycle_cap(environ: Mapping[str, str]) -> int:
    """The most open records a cycle over a Postgres base follows (``MAX_FOLLOWED``,
    ``PLX_DELTA_MAX_FOLLOWED``); 0: no cap (``0`` or less). A value that is no number is
    the default, never no cap."""
    raw = environ.get("PLX_DELTA_MAX_FOLLOWED")
    if raw is None or not raw.strip():
        return MAX_FOLLOWED
    try:
        return max(int(float(raw)), 0)
    except (ValueError, OverflowError):
        return MAX_FOLLOWED


def cap_followed(state: State, fresh: Mapping[str, list[Any]], environ: Mapping[str, str],
                 report: dict[str, Any]) -> dict[str, list[Any]]:
    """``fresh`` (source -> open records to follow) cut to the cycle's cap
    (:func:`cycle_cap`): the ones open longest first (:meth:`State.oldest_open`, the
    order a resumed cycle reads them in again). The rest stay open, untouched, for the
    next cycles: a catch-up is several layers, each published and applied before the next
    one's closure reads the base (11-13: 213,931 records in one cycle, 667k objects, 4 h of
    projection, an 18.8 GB peak, killed after it). ``report["deferred"]``: per source,
    the records left open."""
    cap = cycle_cap(environ)
    total = sum(len(v) for v in fresh.values())
    report["followed_cap"] = cap
    if not cap or total <= cap:
        return dict(fresh)
    chosen = state.oldest_open(cap, [s for s, keys in fresh.items() if keys])
    out = {s: [k for k in keys if json.dumps(k) in chosen.get(s, ())]
           for s, keys in fresh.items()}
    report["deferred"] = {s: len(fresh[s]) - len(out[s]) for s in fresh
                          if len(fresh[s]) != len(out[s])}
    return out


def adapt_held_batch(state: State, environ: Mapping[str, str],
                     taken: Mapping[str, Sequence[Any]],
                     held: Mapping[str, Mapping[Any, Any]], report: dict[str, Any]) -> None:
    """After a layer: double the batch when every record it took back had its files read,
    halve it when most of them are held again (the budget had no time for them)."""
    count = sum(len(v) for v in taken.values())
    batch, fixed = held_batch(state, environ)
    if fixed or not count:
        return
    again = sum(len(set(map(_tuple, keys)) & set(held.get(source, {})))
                for source, keys in taken.items())
    if again == 0:
        batch = min(batch * 2, HELD_BATCH_MAX)
    elif 2 * again > count:
        batch = max(batch // 2, HELD_BATCH_MIN)
    state.put("held_batch", batch)
    report.setdefault("held_queue", {})["next_batch"] = batch


def pending_records(state: Path, digests: Sequence[str]) -> dict[str, dict[Any, set[str]]]:
    """source -> the records of the capture subset in ``state`` (a cycle's) holding one
    of these files, each with the ones it holds: a mail message by an attachment's bytes
    or OCR text, a SharePoint item by its bytes."""
    out: dict[str, dict[Any, set[str]]] = {}
    if not digests:
        return out
    wanted = json.dumps(sorted(set(digests)))
    for db, sql in (
            (state / "mail-capture" / "capture.db",
             "SELECT message_handle, content_sha256 FROM attachments WHERE content_sha256 "
             "IN (SELECT value FROM json_each(:w)) UNION SELECT message_handle, text_sha256 "
             "FROM attachments WHERE text_sha256 IN (SELECT value FROM json_each(:w))"),
            (sharepoint_paths(state)[0],
             "SELECT l1_handle, content_sha256 FROM items WHERE content_sha256 IN (SELECT "
             "value FROM json_each(:w))")):
        if not db.is_file():
            continue
        with contextlib.closing(_ro(db)) as conn:
            for handle, digest in conn.execute(sql, {"w": wanted}):
                hit = record_of_handle(handle) if isinstance(handle, str) else None
                if hit is not None:
                    out.setdefault(hit[0], {}).setdefault(_tuple(hit[1]), set()).add(digest)
    return out


def note_documents(store: Path, documents: Mapping[str, Any],
                   held: Mapping[str, Sequence[Any]]) -> None:
    """Record in the layer's ``store_meta`` (``documents_pending``) the files it has not
    read yet and the records holding them: those records are current, their document
    fields pending (the served generation's document objects stay served until a later
    layer reads the file)."""
    body = dict(documents, records={s: [list(k) if isinstance(k, tuple) else k
                                         for k in keys] for s, keys in sorted(held.items())})
    with contextlib.closing(sqlite3.connect(store)) as conn:
        conn.execute("INSERT OR REPLACE INTO store_meta (key, value) VALUES (?, ?)",
                     ("documents_pending", json.dumps(body, sort_keys=True)))
        conn.commit()


def held_documents(log: Path, state: Path, owned: Mapping[str, Iterable[Any]],
                   report: dict[str, Any]
                   ) -> tuple[dict[str, dict[Any, set[str]]], list[str]]:
    """The records this layer owns that hold a file left pending (``log``, the cycle's
    budget's), by source, each with those files, to queue (:meth:`State.hold`); and the
    files that timed out."""
    from ontology import reading_budget as rb
    found = rb.pending(log)
    retry = sorted(d for d, why in found.items() if why - {rb.GENERATION})
    timed = sorted(d for d, why in found.items() if rb.TIMED_OUT in why)
    holders = pending_records(state, retry)
    held: dict[str, dict[Any, set[str]]] = {}
    for source, keys in owned.items():
        mine = holders.get(source, {})
        got = {k: mine[k] for k in sorted({_tuple(k) for k in keys} & set(mine), key=_order)}
        if got:
            held[source] = got
    report["documents"] = {"pending": len(retry), "timed_out": len(timed),
                           "left_to_generation": len(found) - len(retry),
                           "held_open": {s: len(v) for s, v in sorted(held.items())}}
    return held, timed


# Worker counts (one definition for every process pool a cycle opens: the mention reading,
# the projection and its build steps). A pool gets the workers the memory left at its start
# holds, never more than its ceiling (``--workers``, else ``PLX_BUILD_WORKERS``, else the
# CPUs less two up to ``project_parallel.MAX_WORKERS``):
#   workers = clamp((room - WORKER_RESERVE_BYTES) // peak, 1, ceiling)
# ``room`` (:func:`memory_room`, bound "high") is the least of the system's available memory
# and, at the unit's cgroup and every slice above it with a bound, that bound (memory.high,
# else memory.max) less what it holds (``ontology.cgroup_room``: anonymous, shared and
# active file pages; the views refresh sizes its workers by the same room, so the two in
# plx-bg.slice see each other's hot memory and not each other's cold cache); ``peak`` is the
# stage's own: the largest of its workers over the last ``WORKER_PEAKS_KEPT`` cycles that ran
# it (``ontology.worker_peaks``, kept as ``worker_stage_peaks``; 12-15: one mention or
# finishing worker's 3.78 GB had sized the projection, whose workers peak at 0.6 GB, to 2),
# else the largest child of those cycles (``resource.getrusage``, ``worker_peaks``), else
# :data:`WORKER_PEAK_BYTES`. Each pool's count, its room and its peak are in the cycle
# record (``workers_sized``).
# Measured 12-15 on the box (3 s cgroup samples of plx-delta.service, 597 samples of one
# cycle, 14 workers under a 13G High): a worker peaked at 0.47 GB (11-13: 0.7 GB, the prior
# below), the cycle process held 4.3 GB anonymous at its pools' start and grew to 6.7 GB,
# and its own hot file pages were 2.2 GB (p50) to 4.2 GB (p90); under a 10G High those
# pages were reclaimed and read again (memory.pressure "full" 32-83%, cycles 16-56 min).
# ``WORKER_RESERVE_BYTES`` keeps the process's growth (2.4 GB) and those pages (p50)
# resident beside the workers.
WORKER_PEAK_BYTES = 700 << 20
# This process's stages' worker peaks (one cycle's: cleared as each cycle begins).
PEAKS = worker_peaks.Watch()
WORKER_RESERVE_BYTES = 9 << 29   # 4.5 GiB
WORKER_PEAKS_KEPT = 10


def memory_room(bound: str = "max", *, proc: Path = Path("/proc"),
                cgroup_root: Path = Path("/sys/fs/cgroup")) -> int | None:
    """Bytes this process may still take (``ontology.cgroup_room``, the one definition the
    views refresh sizes its workers by too): the system's available memory, within what its
    cgroup and every cgroup above it leave under their bound (``bound`` "high": memory.high
    where one is set, else memory.max; "max": memory.max) less what each holds (anonymous,
    shared and active file pages; cold file cache is reclaimed first and is not held).
    None when the system does not say its available memory."""
    from ontology import cgroup_room
    system = cgroup_room.available(proc / "meminfo")
    if system is None:
        return None
    return cgroup_room.room(bound, system=system, cgroup_file=proc / "self" / "cgroup",
                            root=cgroup_root)[0]


def worker_peak(state: "State") -> dict[str, Any]:
    """The per-worker memory the next pools are sized by: ``stage_peaks``, each stage's
    largest worker of the last ``WORKER_PEAKS_KEPT`` cycles that measured it
    (``ontology.worker_peaks``: its own workers), by which a stage that has one is sized;
    else ``peak_bytes``, the largest child of the last cycles (any pool's), else
    :data:`WORKER_PEAK_BYTES`."""
    by_stage = state.get("worker_stage_peaks") or {}
    stage_peaks = {stage: max(v for v in values if isinstance(v, int) and v > 0)
                   for stage, values in sorted(by_stage.items())
                   if isinstance(values, list)
                   and any(isinstance(v, int) and v > 0 for v in values)}
    kept = [int(v) for v in (state.get("worker_peaks") or []) if isinstance(v, int) and v > 0]
    if kept:
        return {"peak_bytes": max(kept), "basis": f"measured_last_{len(kept)}",
                "stage_peaks": stage_peaks}
    return {"peak_bytes": WORKER_PEAK_BYTES, "basis": "prior", "stage_peaks": stage_peaks}


def note_worker_peak(state: "State", report: dict[str, Any]) -> None:
    """Keep the largest worker this cycle ran (its children's peak resident memory), when
    one of its pools ran workers, for the next cycles' sizing."""
    import resource
    sized = report.get("workers_sized") or {}
    if not any(isinstance(v, dict) and v.get("workers", 0) > 1 for v in sized.values()):
        return
    peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss * 1024   # KiB on Linux
    if peak <= 0:
        return
    report["worker_peak_measured"] = peak
    kept = [int(v) for v in (state.get("worker_peaks") or []) if isinstance(v, int)]
    state.put("worker_peaks", (kept + [peak])[-WORKER_PEAKS_KEPT:])
    # each stage's own workers (``ontology.worker_peaks``), the stages that ran
    staged = dict(PEAKS.peaks)
    if staged:
        report["worker_stage_peaks_measured"] = staged
        held = dict(state.get("worker_stage_peaks") or {})
        for stage, value in staged.items():
            values = [int(v) for v in (held.get(stage) or []) if isinstance(v, int)]
            held[stage] = (values + [int(value)])[-WORKER_PEAKS_KEPT:]
        state.put("worker_stage_peaks", held)


def fit_workers(ceiling: int, report: dict[str, Any], stage: str, *,
                room: int | None | object = ...) -> int:
    """``ceiling`` workers cut to what the memory left now holds (module note above), at
    least one; the count, its room and its peak go in ``report["workers_sized"][stage]``.
    A host that does not say its memory runs the ceiling, said so (``room`` None)."""
    sized = report.setdefault("workers_sized", {})
    own = (sized.get("stage_peaks") or {}).get(stage)
    peak = int(own or sized.get("peak_bytes") or WORKER_PEAK_BYTES)
    if room is ...:
        room = memory_room("high")
    if room is None:
        count = ceiling
    else:
        count = max(1, min(ceiling, int((room - WORKER_RESERVE_BYTES) // peak)))
    sized[stage] = {"ceiling": ceiling, "room_bytes": room, "workers": count,
                    "peak_bytes": peak, "peak_basis": "stage" if own else "cycle"}
    return count


def project_layer(store: Path, schema: Any, sources: Mapping[str, Any], steps: Any, *,
                  work: Path, delta_dir: Path, normalizer: Any, workers: int | None,
                  report: dict[str, Any],
                  environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Project the copied records into ``store`` with the one projector: a cold
    ``build_generation`` in a scratch state directory, projected and its build steps run
    by worker processes (``ontology.project_parallel``, ``finish_parallel``), reading
    the delta's kept readings in place (:func:`kept`). One worker:
    ``build_store`` in this process."""
    from ontology import project
    from ontology.project_incremental import build_generation
    from ontology.project_parallel import workers as worker_count

    # --workers (else the configured count) is the ceiling; the memory left decides
    count = fit_workers(worker_count(workers), report, "project")
    report["workers"] = count
    if count < 2:
        with kept(delta_dir, []):
            return project.build_store(store, schema, sources, normalizer=normalizer,
                                       post_project=steps)
    gen = work / "gen"
    gen.mkdir()
    with PEAKS.stage("project"):   # its pools: the projection, documents, finishing steps
        generation = build_generation(gen, schema, sources, previous=None,
                                      normalizer=normalizer, post_project=steps,
                                      workers=count,
                                      kept=lambda blobs: kept(delta_dir, blobs))
    # the projection's longest tasks (a cycle ends on its longest: 12-15 two link units
    # over the Portal orders' and products' histories ran 30 min after the rest were done)
    try:
        tasks = ((json.loads((generation.store.parent / "units.json").read_text(
            encoding="utf-8")).get("parallel") or {}).get("seconds") or {})
        report["project_tasks"] = {
            "count": len(tasks), "longest": dict(sorted(tasks.items(),
                                                        key=lambda kv: -kv[1])[:10])}
    except (OSError, ValueError, AttributeError) as exc:
        report["project_tasks"] = {"unreadable": type(exc).__name__}
    os.replace(generation.store, store)
    report["build_seconds"] = dict(generation.seconds)
    # the build's stages and steps of a second or more, in the cycle record (where a long
    # cycle's projection went)
    report["build_slow"] = {k: v for k, v in sorted(generation.seconds.items())
                            if isinstance(v, (int, float)) and v >= 1}
    return generation.report


def store_paths(state_dir: Path) -> dict[str, Path]:
    """family -> the capture-store file the host reads it from (``state_capture_paths``)."""
    from operating.host import state_capture_paths
    paths = state_capture_paths(state_dir)
    return {family: Path(paths[family]) for family in STORE_FAMILIES if family in paths}


def _internal_domains(environ: Mapping[str, str]) -> Sequence[str]:
    from integrations import capture_mail
    scope = environ.get("PLX_DELTA_MAIL_SCOPE") or capture_mail.DEFAULT_SCOPE
    try:
        return capture_mail.CaptureScope.from_file(scope).internal_domains
    except (OSError, ValueError):
        return ()


def _reinserted_bindings() -> dict[str, list[tuple[str, str]]]:
    """Portal relation the ETL re-inserts (``ontology.project.ETL_REINSERTED``) -> the
    (object type, binding id) of every binding over it; none when the schema does not
    load (nothing is then owned beyond the store's own objects)."""
    from ontology.project import ETL_REINSERTED
    relations = ETL_REINSERTED.get("portal_api", {})
    try:
        from ontology.schema import load_schema
        schema = load_schema()
    except Exception:  # noqa: BLE001 - no schema: no copies owned
        return {}
    out: dict[str, list[tuple[str, str]]] = {}
    for type_id, spec in schema.object_types.items():
        for binding in spec.get("bindings") or ():
            if binding.get("source") == "portal_api" and binding.get("relation") in relations \
                    and binding.get("key") == ["id"]:
                out.setdefault(binding["relation"], []).append((type_id, binding["id"]))
    return out


def _copy_object_id(type_id: str, binding_id: str, key_json: str) -> str:
    """The object id a mirror record's key names under a binding keyed on ``id``."""
    from ontology.project import object_id_of
    key = json.loads(key_json)
    return object_id_of(type_id, binding_id, {"id": key.get("id")} if isinstance(
        key, Mapping) else {"id": None})


def _left_open(report: Mapping[str, Any], fresh: Mapping[str, Sequence[Any]],
               undecided: Iterable[str]) -> dict[str, int]:
    """Per source, the open records this cycle leaves open: those past the cycle cap
    (``report["deferred"]``) and the followed mail of a mailbox the guard could not
    decide (closed only by a cycle that can, ``build_delta``)."""
    left = {s: int(n) for s, n in (report.get("deferred") or {}).items()}
    undecided = set(undecided)
    if undecided:
        held = sum(1 for k in fresh.get("graph_mail", ()) if k[0] in undecided)
        left["graph_mail"] = left.get("graph_mail", 0) + held
    return left


def _note_reads_now(environ: Mapping[str, str], reads: Mapping[str, Any],
                    layers: Sequence[str]) -> dict[str, Any]:
    """A cycle that publishes nothing still says what it read, into Postgres
    (``operating.pg.ontology_delta.note_reads``); never fails the cycle."""
    try:
        from operating.pg import config as pg_config
        from operating.pg.ontology_delta import note_reads
        return note_reads(pg_config.dsn(environ), reads, layers)
    except Exception as exc:  # noqa: BLE001 - reported; the served position waits a cycle
        return {"noted": False, "error": f"{type(exc).__name__}"[:120]}


def create_owned(conn: sqlite3.Connection) -> None:
    """A delta layer's ``delta_owned`` table (the objects whose rows it replaces), the one
    DDL of it: :func:`finish_store`'s and ``operating.pg.people_directory_scope``'s layers."""
    conn.execute("CREATE TABLE delta_owned (object_id TEXT PRIMARY KEY)")


def cap_marks(fresh: Mapping[str, Any], through: Mapping[str, Any] | None
              ) -> dict[str, Any]:
    """``source_freshness`` with each relation's ``last_capture_id`` of a family in
    ``through`` no later than that family's scanned-through capture (an int; anything else
    caps nothing). Pure; a lowered mark only lets the next scan find a row again."""
    out = {family: (dict(rels) if isinstance(rels, Mapping) else rels)
           for family, rels in fresh.items()}
    for family, limit in (through or {}).items():
        rels = out.get(family)
        if not isinstance(limit, int) or isinstance(limit, bool) or not isinstance(rels, dict):
            continue
        for rel, entry in rels.items():
            mark = entry.get("last_capture_id") if isinstance(entry, Mapping) else None
            if isinstance(mark, int) and mark > limit:
                rels[rel] = {**entry, "last_capture_id": limit}
    return out


def finish_store(store: Path, base: Base, changed: Mapping[str, Sequence[Any]],
                 reads: Mapping[str, Any] | None = None,
                 through: Mapping[str, Any] | None = None) -> dict[str, tuple[str, Any]]:
    """Mark the objects of the changed records as owned and give the delta store the served
    generation's meta (its digest, so readers apply it only over that generation), with the
    delta's own capture freshness for the families it read, and what the cycle read of
    each source (``reads``, :func:`cycle_reads`; none: no ``READS_KEY``, never the base's
    copy).

    ``through``: per family, the capture its discovery has scanned through (the Portal
    mirror's cursor, ``portal_capture``). The layer's freshness never claims a capture past
    it (:func:`cap_marks`): the projection reads the mirror's ``relation_state`` minutes
    after the scan, and a capture that ended between the two was claimed as served
    without a row of it discovered; the next scan skipped its rows as at or below the
    mark (12-17 23:39 UTC: 159 Sage invoice lines of 44 invoices, never served)."""
    conn = sqlite3.connect(store, isolation_level=None)
    try:
        conn.execute("BEGIN")
        create_owned(conn)
        owned: dict[str, tuple[str, Any]] = {}
        copies = _reinserted_bindings()
        for source in SOURCES:
            for key in changed.get(source, ()):
                prefix = handle_prefix(source, key)
                found = conn.execute("SELECT DISTINCT object_id FROM object_versions WHERE "
                                     "l1_handle >= ? AND l1_handle < ?",
                                     (prefix, prefix + "\U0010ffff")).fetchall()
                for row in found:
                    owned[row[0]] = (source, key)
                if not found and source == "portal_api" and key[0] in copies:
                    # A changed record of an ETL re-inserted relation the projection
                    # dropped as a copy of a row it keeps (``project._collapse_reinserted``):
                    # its object is owned with no rows, so the served one goes, as a full
                    # build would drop it (CC-NY-2: a removed copy beside its present one).
                    for type_id, binding_id in copies[key[0]]:
                        owned.setdefault(_copy_object_id(type_id, binding_id, key[1]),
                                         (source, key))
        conn.executemany("INSERT OR IGNORE INTO delta_owned VALUES (?)",
                         [(oid,) for oid in sorted(owned)])
        mine = {r[0]: r[1] for r in conn.execute("SELECT key, value FROM store_meta")}
        theirs = {r["key"]: r["value"] for r in base.conn.execute(
            "SELECT key, value FROM store_meta")}
        merged = dict(theirs)
        families = set()
        try:
            fresh = cap_marks(json.loads(mine.get("source_freshness") or "{}"), through)
            families = set(fresh)
            base_fresh = json.loads(theirs.get("source_freshness") or "{}")
            for family, rels in fresh.items():
                base_fresh.setdefault(family, {}).update(rels)
            merged["source_freshness"] = json.dumps(base_fresh, sort_keys=True)
            entries = {e["source"]: e for e in json.loads(theirs.get("freshness") or "[]")}
            for entry in json.loads(mine.get("freshness") or "[]"):
                if entry.get("captured_at"):
                    entries[entry["source"]] = entry
            merged["freshness"] = json.dumps([entries[k] for k in sorted(entries)])
            unmet = json.loads(theirs.get("source_condition_unmet") or "{}")
            for where, handles in json.loads(mine.get("source_condition_unmet") or "{}").items():
                unmet[where] = sorted(set(unmet.get(where, ())) | set(handles))
            merged["source_condition_unmet"] = json.dumps(unmet, sort_keys=True)
            # per-relation completeness of a family this delta read is the delta's, or
            # none (a build-time fact never vouches for a newer partial read)
            completeness = json.loads(theirs.get("relation_completeness") or "{}")
            layer = json.loads(mine.get("relation_completeness") or "{}")
            for family in families:
                if isinstance(layer, dict) and isinstance(layer.get(family), dict):
                    completeness[family] = layer[family]
                else:
                    completeness.pop(family, None)
            merged["relation_completeness"] = json.dumps(completeness, sort_keys=True)
        except (ValueError, TypeError, AttributeError):
            merged.pop("relation_completeness", None)   # unreadable: vouches for nothing
        # the delta's own format and schema: a reader applies it only when both are the
        # served generation's (a delta built by other code is never read as this one)
        for own in ("format", "schema_digest"):
            if own in mine:
                merged[own] = mine[own]
        from ontology.step_migrate import steps_digest
        merged["steps_digest"] = steps_digest()   # the build steps' code (step migrations)
        merged["delta_built_at"] = mine.get("built_at") or _now()
        merged["delta_families"] = json.dumps(sorted(families))
        merged.pop(READS_KEY, None)
        if reads:
            merged[READS_KEY] = json.dumps(reads, sort_keys=True)
        conn.execute("DELETE FROM store_meta")
        conn.executemany("INSERT INTO store_meta (key, value) VALUES (?, ?)",
                         sorted(merged.items()))
        conn.execute("COMMIT")
        return owned
    finally:
        conn.close()


@contextlib.contextmanager
def _locked(path: Path, *, wait: bool = True) -> Iterator[bool]:
    """An exclusive flock on ``path``; with ``wait`` False, yields False when another
    process holds it."""
    import fcntl
    with open(path, "a+") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def publish_pointer(delta_dir: Path, layers: Sequence[Mapping[str, Any]], base: Base,
                    report: Mapping[str, Any], *, partial: bool = False) -> None:
    """``layers``: newest first; an object is read from the newest layer owning it.
    ``store``/``owned`` name the newest (a reader of one layer reads that one).
    ``partial``: the layers no longer hold every change since the generation (a Postgres
    base dropped some it applied): a SQLite overlay reader says its answers may be older
    (``delta_overlay.PARTIAL``)."""
    # each new layer names the step code that projected it, and the pointer the code its
    # documents were read by (``operating.derived_status``: a layer of older code is
    # stale until a fold, ``compact``, projects every change again)
    # A failed version lookup never fails the publish: the layer is published unstamped and
    # reads as stale (older code) until a fold stamps it, never as current.
    try:
        from operating import derived_status
        code = layers[0].get("code") or derived_status.version("delta-layers")
    except Exception:  # noqa: BLE001 - the publish matters more than the stamp
        code = None
    layers = [dict(layers[0], code=code,
                   derivation=layers[0].get("derivation") or _derivation_code()),
              *layers[1:]]
    body = {"format": FORMAT, "base_digest": base.digest, "store": layers[0]["store"],
            "owned": layers[0]["owned"], "layers": list(layers), "built_at": _now(),
            "changed": report.get("changed"), "seconds": report.get("seconds"),
            "documents": report.get("documents"), "partial": bool(partial),
            "base": "postgres" if base.postgres else "sqlite"}
    _write_durable(delta_dir / POINTER, json.dumps(body, sort_keys=True))


def _write_durable(path: Path, text: str) -> None:
    """Publish ``text`` at ``path`` whole or not at all, and on disk before the name
    changes (the file's bytes, then the directory entry; the generation's
    ``project_incremental._write_json`` does the same): a power loss never leaves the
    pointer naming a layer whose bytes were not written."""
    from ontology.store import _fsync_dir
    temp = path.with_name(f".{path.name}.tmp")
    with open(temp, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)
    _fsync_dir(path.parent)


def keep_layer_facts(store: str | Path, *, workers: int = 1) -> bool:
    """Read the new layer's store facts (``operating.ontology_tools_traverse.
    prime_store_facts``: the audiences, gated handles and event types every reader's
    plx.around / plx.timeline of a layer object starts from) and keep them beside it, so
    no host reads them on a reader's first call (five minutes on one thread for a layer of
    millions of rows). A host that opened the layer first reads them once for all (one
    read per file across processes). Never fails the cycle: False when nothing was kept."""
    try:
        from operating.ontology_tools_evidence import STORE_DOCUMENT_FAMILIES
        from operating.ontology_tools_traverse import prime_store_facts
        return prime_store_facts(store, STORE_DOCUMENT_FAMILIES, workers=max(1, workers))
    except Exception:  # noqa: BLE001 - hosts read them as they open the layer
        return False


def _derivation_code() -> str | None:
    try:
        from ontology.project import derivation_code
        return derivation_code()
    except Exception:  # noqa: BLE001 - unknown: the readings count as older code's
        return None


# A cycle's closure and mention listing (17+ min on 11-11), kept until its layer is
# published: a cycle that fails after them resumes from here (``_resume``).
CHECKPOINT = "cycle-checkpoint.json.gz"
CHECKPOINT_FORMAT = 1


def _checkpoint_key(base: Base, state: "State", environ: Mapping[str, str]) -> str:
    """What a checkpoint was read from: this code and the code projections read with, the
    base's contents, the published layers and the people exclusion (its digest only)."""
    import hashlib
    from ontology.project import derivation_code
    return hashlib.sha256(json.dumps([
        CHECKPOINT_FORMAT, hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        derivation_code(), base.digest, base.meta_digest(), state.get("layers") or [],
        hashlib.sha256(environ.get("PLX_EXCLUDED_PEOPLE_OIDS", "").encode()).hexdigest(),
    ], sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _save_checkpoint(delta_dir: Path, key: str, stage: str, fresh: Mapping[str, list[Any]],
                     found: Mapping[str, set[Any]], read: Mapping[str, Mapping[str, Any]],
                     report: Mapping[str, Any]) -> None:
    """The cycle's change set as it read it, its closure (``stage`` ``closure``) and its
    mention targets (``mentions``), written whole or not at all."""
    import gzip
    body = {"format": CHECKPOINT_FORMAT, "key": key, "stage": stage,
            "fresh": {s: list(v) for s, v in fresh.items()},
            "found": {s: sorted(v, key=_order) for s, v in found.items()},
            "read": read, "closure": report.get("closure", {}),
            "followed": report.get("followed", {}),
            "readings_seeded": report.get("readings_seeded", 0)}
    tmp = delta_dir / (CHECKPOINT + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=3) as out:
        json.dump(body, out, default=list)
    os.replace(tmp, delta_dir / CHECKPOINT)


def _resume(delta_dir: Path, key: str, state: "State") -> dict[str, Any] | None:
    """The checkpoint of a cycle that failed after its closure, when it still holds: the
    same key (:func:`_checkpoint_key`) and every record it read still open (one changed
    again since is closed again by the resuming cycle: ``read`` holds the version the
    checkpoint read). Otherwise it is removed and None returned (the cycle reads
    everything again)."""
    import gzip
    path = delta_dir / CHECKPOINT
    if not path.is_file():
        return None
    try:
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            body = json.load(fh)
        if not isinstance(body, dict) or body.get("format") != CHECKPOINT_FORMAT or \
                body.get("key") != key or body.get("stage") not in ("closure", "mentions"):
            raise ValueError("another cycle's checkpoint")
        read = {s: dict(body["read"].get(s) or {}) for s in SOURCES}
        found = {s: {_tuple(k) for k in body["found"].get(s, [])} for s in SOURCES}
        for source in SOURCES:   # a record closed since: its layer was published
            if len(state.opened(source, map(json.loads, read[source]))) != len(read[source]):
                raise ValueError("a record closed since")
        resumed = {"stage": body["stage"], "found": found, "read": read,
                   "closure": dict(body["closure"]),
                   "readings_seeded": int(body.get("readings_seeded") or 0)}
    except (OSError, ValueError, EOFError, KeyError, TypeError, AttributeError):
        path.unlink(missing_ok=True)
        return None
    return resumed


def preflight(records: int, delta_dir: Path, environ: Mapping[str, str]
              ) -> dict[str, Any] | None:
    """None when a cycle following ``records`` records has room (``PREFLIGHT_*``): free
    disk where its work directory and its temp files go (summed when one file system holds
    both) and memory; else what it needs and has, per place. A place whose room cannot be
    read is not held against the cycle (said in the log by its absence)."""
    import tempfile
    if environ.get("PLX_DELTA_PREFLIGHT") == "0":
        return None
    temp = Path(environ.get("SQLITE_TMPDIR") or environ.get("TMPDIR") or tempfile.gettempdir())
    wanted: dict[int, list[Any]] = {}
    for place, per_record in ((delta_dir, PREFLIGHT_DISK_PER_RECORD),
                              (temp, PREFLIGHT_TEMP_PER_RECORD)):
        need = PREFLIGHT_FLOOR + per_record * records
        try:
            dev = place.stat().st_dev
            free = shutil.disk_usage(place).free
        except OSError:
            continue
        held = wanted.setdefault(dev, [str(place), 0, free])
        held[1] += need
    short = {f"disk:{where}": {"need": want, "free": free}
             for where, want, free in wanted.values() if free < want}
    memory = memory_room("max")
    want = PREFLIGHT_FLOOR + PREFLIGHT_MEMORY_PER_RECORD * records
    if memory is not None and memory < want:
        short["memory"] = {"need": want, "free": memory}
    return ({"records": records, "short": short} if short else None)


def open_files() -> set[Path] | None:
    """The files any process of this user holds open (``/proc/<pid>/fd``); None where
    there is no ``/proc``. A process of another user, or one gone mid-read, is skipped:
    the layer files are this user's and only its services read them."""
    proc = Path("/proc")
    if not (proc / "self" / "fd").is_dir():
        return None
    out: set[Path] = set()
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            fds = list((entry / "fd").iterdir())
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(fd)
            except OSError:
                continue
            if target.startswith("/"):
                out.add(Path(target.removesuffix(" (deleted)")))
    return out


def prune(delta_dir: Path, keep: set[Path], *, grace: float = 900.0) -> dict[str, Any]:
    """Remove earlier delta stores (after ``grace`` seconds, so a reader holding one open
    finishes; one a process still holds open stays to the next prune: its disk is freed
    only once it is closed, and a reader that read the pointer before it changed still
    opens it) and abandoned work directories (:func:`sweep`). Returns the stores removed
    and those left open."""
    now = time.time()
    out: dict[str, Any] = {"removed": [], "held_open": []}
    held: set[Path] | None = None
    for path in sorted(delta_dir.iterdir()):
        if path.resolve() in keep or path.name in (POINTER, "state.sqlite", "state.sqlite-wal",
                                         "state.sqlite-shm", "cycles.jsonl"):
            continue
        stamp = path.name[len("delta-"):-len(".sqlite")]
        if path.name.startswith("delta-") and path.is_file() and \
                now - path.stat().st_mtime > grace and \
                not (delta_dir / f"work-{stamp}").is_dir():   # its cycle still running
            if held is None:
                held = open_files() or set()
            if path.resolve() in held:
                out["held_open"].append(path.name)
                continue
            path.unlink(missing_ok=True)
            out["removed"].append(path.name)
    try:   # the kept facts and lock files of layers that no longer exist go with them
        from operating.ontology_tools_traverse import _prune_facts
        _prune_facts(delta_dir)
    except Exception:  # noqa: BLE001 - housekeeping; the next prune retries
        pass
    sweep(delta_dir)
    return out


# A build file a cycle writes beside its store (``.delta-<stamp>.sqlite.build-*`` and the
# like): owned by the work directory of the same stamp.
_STAMPED = re.compile(r"^\.+delta-(\d{8}T\d{12})\.sqlite\.")


def sweep(delta_dir: Path, *, grace: float = WORK_GRACE) -> dict[str, int]:
    """Remove every work directory no cycle or fold owns any more (its ``.busy`` lock
    free, made over ``grace`` seconds ago), first taking into the delta's kept readings
    what its cycle read (:func:`adopt`: a killed cycle's readings are not read again), and
    every build file such a cycle left beside the stores. Returns what it removed."""
    now = time.time()
    out = {"work_dirs": 0, "files": 0, "adopted": 0, "left": 0}
    gone: set[str] = set()
    for path in sorted(delta_dir.iterdir()):
        if not (path.name.startswith("work-") and path.is_dir()):
            continue
        try:
            if now - path.stat().st_mtime <= grace:
                continue
        except OSError:
            continue
        with _locked(path / ".busy", wait=False) as free:
            if not free:
                continue   # a cycle or a fold still works in it
            added, whole = adopt(path, delta_dir)
            out["adopted"] += added
            if not whole and now - path.stat().st_mtime <= UNADOPTED_DAYS * 86400:
                out["left"] += 1   # taken in by a later sweep (removed after the days)
                continue
            shutil.rmtree(path, ignore_errors=True)
        out["work_dirs"] += 1
        gone.add(path.name[len("work-"):])
    for path in delta_dir.iterdir():
        m = _STAMPED.match(path.name)
        if m is None or not path.is_file():
            continue
        owner = delta_dir / f"work-{m.group(1)}"
        try:
            old = now - path.stat().st_mtime > grace
        except OSError:
            continue
        if old and (m.group(1) in gone or not owner.is_dir()):
            path.unlink(missing_ok=True)
            out["files"] += 1
    return out


def adopt(work: Path, delta_dir: Path) -> tuple[int, bool]:
    """Copy into the delta's kept readings (``KEPT``) every entry a cycle's work directory
    holds (a cycle that was killed while its build held them there); returns the entries
    added and whether every file was taken in (False: one could not be read now).
    Entries already kept stay (a reading is the same under the same code)."""
    added, whole = 0, True
    for name in KEPT:
        for source in (work / "gen" / name, work / name):
            if not source.is_file():
                continue
            target = delta_dir / name
            try:
                with contextlib.closing(sqlite3.connect(target, timeout=60)) as dst:
                    os.chmod(target, 0o600)
                    dst.execute("ATTACH DATABASE ? AS old", (str(source),))
                    tables = dst.execute(
                        "SELECT name, sql FROM old.sqlite_master WHERE type = 'table' AND "
                        "name NOT LIKE 'sqlite_%' AND name != 'meta'").fetchall()
                    dst.execute("BEGIN")
                    for table, sql in tables:
                        dst.execute(sql.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ",
                                                1))
                        added += dst.execute(f'INSERT OR IGNORE INTO main."{table}" '
                                             f'SELECT * FROM old."{table}"').rowcount
                    dst.execute("COMMIT")
            except sqlite3.Error:
                whole = False
    return added, whole


# --------------------------------------------------------------------------- equivalence

from ontology.delta_compare import (  # noqa: E402,F401
    _OBJECT_ROWS, _VERSION_NAMING, _unnamed, compare, current_rows, object_rows)


# --------------------------------------------------------------------------- CLI

def _mirror_path(state_dir: Path) -> Path:
    return state_dir / "case-runtime" / "source-mirror.sqlite"


def _terminated(signum: int, _frame: Any) -> None:
    raise SystemExit(128 + signum)


def _temp_beside(delta_dir: Path, environ: Any) -> Path:
    """SQLite's and Python's temp files of a cycle (its sorts spill gigabytes, and its
    workers inherit the environment) on the delta's own file system unless the unit
    names a place: 11-11, a cycle on a unit without TMPDIR sorted to /tmp on the small
    root disk and failed "database or disk is full"."""
    if not environ.get("SQLITE_TMPDIR") or not environ.get("TMPDIR"):
        temp = delta_dir / "tmp"
        temp.mkdir(mode=0o700, exist_ok=True)
        environ.setdefault("SQLITE_TMPDIR", str(temp))
        environ.setdefault("TMPDIR", str(temp))
        import tempfile
        tempfile.tempdir = None   # read TMPDIR again
    return Path(environ.get("SQLITE_TMPDIR") or environ["TMPDIR"])


def _window_skip(job: str, state_dir, unguard: bool = False) -> dict | None:
    """The window lock's skip line (ontology/window_lock.py), or None to run; a broken
    window lock never stops a cycle."""
    try:
        from ontology import window_lock
        if unguard:
            window_lock.unguard(job)
            return None
        return window_lock.skip_report(job, state_dir=state_dir)
    except Exception as exc:  # noqa: BLE001 - logged, the cycle runs
        print(f"{job}: window check failed, running anyway: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
        return None


# What a cycle's record in ``cycles.jsonl`` keeps of its report (one definition: the alarms,
# ``operating.ops_alarms_holds`` and ``ops_alarms_delta``, read these). ``discover_seconds``
# (each source's scan and each discovery step) and ``subsets`` (each source's mirror subset)
# say where a slow cycle's time went: 12-17, discovery took 1,000-4,000 s of 1,300-6,300 s
# cycles and the record said only the total, though the report had the split since 12-15.
CYCLE_RECORD_KEYS = (
    "started_at", "layer", "changed", "new_changes", "records", "owned",
    "projected", "seconds", "discover_seconds", "subsets", "mail_skipped", "closure",
    "postgres", "bare_mentions", "documents", "swept", "status", "resumed", "resumed_since",
    "preflight", "followed", "deferred", "held_queue", "released",
    "workers", "workers_sized", "worker_peak_measured", "build_slow",
    "pruned", "reproject", "awaited",
    "portal_unmarked")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m ontology.delta")
    sub = parser.add_subparsers(dest="command", required=True)
    fold = sub.add_parser("compact", help="fold the published layers into one")
    fold.add_argument("--state-dir", default="/data/plx-state")
    fold.add_argument("--mirror", default=None)
    fold.add_argument("--delta-dir", default=None)
    fold.add_argument("--tenant", default="plx")
    fold.add_argument("--workers", type=int, default=None)
    run = sub.add_parser("run", help="one delta cycle (or a loop of them)")
    run.add_argument("--state-dir", default="/data/plx-state")
    run.add_argument("--mirror", default=None)
    run.add_argument("--delta-dir", default=None,
                     help="default: <state>/projection/delta")
    run.add_argument("--base", default=None, help="served store (default: the state's)")
    run.add_argument("--tenant", default="plx")
    run.add_argument("--loop", type=float, default=0.0, help="seconds between cycles")
    run.add_argument("--no-publish", action="store_true")
    run.add_argument("--workers", type=int, default=None,
                     help="projection processes (default: PLX_BUILD_WORKERS or the CPUs less two)")
    args = parser.parse_args(argv)
    state_dir = Path(args.state_dir)
    delta_dir = Path(args.delta_dir) if args.delta_dir else state_dir / "projection" / "delta"
    delta_dir.mkdir(parents=True, exist_ok=True)
    _temp_beside(delta_dir, os.environ)
    mirror = Path(args.mirror) if args.mirror else _mirror_path(state_dir)
    folding = args.command == "compact"
    # stopped (a unit's timeout): unwind, so what the cycle kept is committed and its
    # work directory unlocked for the next cycle to take in
    signal.signal(signal.SIGTERM, _terminated)
    job = "delta-compact" if folding else "delta"
    while True:
        # a migration or maintenance window holding this job: no cycle, the loop ends
        held = _window_skip(job, state_dir)
        if held:
            held["command"] = args.command
            with open(delta_dir / "cycles.jsonl", "a", encoding="utf-8") as log:
                log.write(json.dumps(held, sort_keys=True, default=str) + "\n")
            print(json.dumps(held, sort_keys=True, default=str), flush=True)
            return 0
        try:
            # one cycle or one fold at a time, on one lock: a fold waits for a running
            # cycle; a cycle skips while a fold (or another cycle) runs
            with _locked(delta_dir / ".run.lock", wait=folding) as free:
                if not free:
                    line = {"started_at": _now(), "skipped": "already_running",
                            "command": args.command}
                else:
                    report = build_delta(
                        state_dir, mirror, delta_dir, tenant=args.tenant,
                        base_path=Path(getattr(args, "base", None))
                        if getattr(args, "base", None) else None,
                        publish=not getattr(args, "no_publish", False),
                        workers=args.workers, compact_only=folding)
                    line = {k: report.get(k) for k in CYCLE_RECORD_KEYS}
                    line["command"] = args.command
                    purged = exclusion_journal(state_dir, os.environ)
                    if purged is not None:
                        line["exclusion_purge"] = purged
                        if "error" in purged:   # loud, and the unit fails: seen
                            line["error"] = "exclusion_purge_failed: " + purged["error"]
                            print("PEOPLE EXCLUSION JOURNAL PURGE FAILED: "
                                  + purged["error"], file=sys.stderr, flush=True)
                    if report.get("status") == "preflight_refused":   # the unit fails: seen
                        line["error"] = "preflight_refused: " + json.dumps(
                            report["preflight"]["short"], sort_keys=True)
        except Exception as exc:  # noqa: BLE001 - the last published delta stays served
            import traceback
            trace = traceback.format_exc()
            print(trace, file=sys.stderr, flush=True)   # the journal keeps the whole trace
            line = {"started_at": _now(), "error": f"{type(exc).__name__}: {exc}"[:500],
                    "traceback": trace[-4000:]}
        with open(delta_dir / "cycles.jsonl", "a", encoding="utf-8") as log:
            log.write(json.dumps(line, sort_keys=True, default=str) + "\n")
        print(json.dumps(line, sort_keys=True, default=str), flush=True)
        if getattr(args, "loop", 0) <= 0:
            return 0 if "error" not in line else 1
        _window_skip(job, None, unguard=True)   # between cycles a window need not wait
        time.sleep(args.loop)


if __name__ == "__main__":
    sys.exit(main())
