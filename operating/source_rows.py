"""``plx.source``: what each system holds, as captured: every captured table and every column
each connector read (the Portal reporting API's Portal, FileMaker and Sage relations in the
source mirror, Business Central, Mission Control, Teams, SharePoint lists, the organisation
directory, and for the owner the capture stores' own tables), each row with its capture times,
read through the person's door (owner 12-08: "Ask is supposed to have the same capabilities as
you, so why are we giving it different data?"; a fact-check of 21 live answers against the raw
rows found 5 wrong only because source columns never reach a view).

It is served to the Ask's workspace only (``operating.ask_shell``: ``plx-source`` and python's
``plx.source``), beside plx.sql's records and views, which stay the fast map: the broker calls
it on the session host as the session's person, never the model directly.

**Relations.** ``list`` names every relation the captures hold, each with its system, rows,
columns, capture time and what this reader may read of it (``access``):

* ``<schema>.<relation>`` (``public.*``, ``sage.*``, ``silver.*``): a source-mirror relation
  (``<state>/case-runtime/source-mirror.sqlite``, ``row_current``): the row as the Portal
  reporting API served it, its key, first and last capture, and the mirror's labels (missing
  from the source since, deleted in the source, lineage);
* ``<store>/<kind>`` (``bc-capture/bc``, ``mc-capture/mission_control``, ...): a generic
  capture store's current versions (``versions``: ``payload.row``), each with its ``unit``
  (its audience key) and path;
* ``file:<store>/<table>``: a capture store's own SQLite table as stored (the owner only).

**Who reads what** (the only fixed rule: staff read every business record; owner 11-17, 12-08):

* the owner (``ReadPolicy.owner``): everything, unfiltered;
* every relation has a class: business when an ontology type binds it (its records' access
  classes and markings exist: ``raw_markings.bound``), else the class ``ontology/
  source_classes.json`` gives it (every captured table no type binds and every capture-store
  kind, classified from what it holds: business, ``full_readers`` for others' private items
  (mail, chats, notifications, surveys, absences, personal settings), security or sign-in
  data and item-gated stores, ``owner`` for stores holding the partners' items). A relation
  in neither is unclassified: full readers only, and the ``source_classes`` alarm names it;
* a full reader who is not the owner reads business and ``full_readers`` relations whole
  (every marking held); the people rule still applies;
* a staff reader reads business relations: a bound one when the policy grants its audience
  key ``api:<relation>``, an unbound business one when the policy grants the Portal family
  whole (every bound relation's key: ``family_whole``), a capture-store row when the policy
  grants its unit. Each row is then marked as ``plx.read`` marks a raw row
  (``ontology.raw_markings.mark_row``: the column markings ``plx.object`` applies to what is
  projected from it, a money-named column of an unbound relation by the same name rules, a
  money column of unknown status withheld on a money relation, a row marking lacked
  withholds the row, twins withheld; a BC row by its entity set), plus the class's
  ``row_markings``; ``not_money`` gives back a quantity or label a money name rule withheld.
  A withheld column is absent from the row and named in its ``@withheld``;
* the people rule (owner 11-21): a row whose citation is one of ``ontology.
  people_excluded_objects``' handles (the partners' items) is the owner's alone. The set is
  read per call (standby first, ``standby_route``); when it cannot be read, no reader but
  the owner reads rows (``refused``, said). The door's ``ai_ok`` is true for every row since
  11-23 (Freightcom is read like any other), so no row is never-for-AI here.

A filter (``where``) is matched on the row as this reader may see it, so filtering on a column
withheld from them matches nothing (no oracle); it is pushed into SQLite only as a prefilter
every exact match satisfies (``integrations.source_mirror_query``), then decided exactly.

**Load (the WAL rule).** Live capture stores are SQLite in WAL mode; a long read transaction
pins their WAL (12-06: 42 GB of mail WAL behind one reader). Every statement here is one
autocommit SELECT over at most ``CHUNK`` stored rows by key order (keyset, on the primary key
or the store's own index), its cursor drained before the next: no transaction spans two
statements, so a checkpoint is never held past one chunk's read. On a Spark the state is
already a snapshot copy (``deploy/spark/spark_state_sync.py``).

**No limit on what is read.** A page holds ``PAGE`` matching rows and ``next`` continues it
until every row was read (paging is plumbing: the workspace client reads every page).

Evidence: isolated-fixture (``operating/tests/test_source_rows.py``); live-unverified.
"""
from __future__ import annotations

import base64
import json
import logging
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional, Sequence

LOG = logging.getLogger("operating.source_rows")

TOOL_NAME = "plx.source"
TOOL_NAMES = (TOOL_NAME,)
MIRROR = Path("case-runtime") / "source-mirror.sqlite"
PORTAL, BC = "portal_api", "bc"
# matching rows one answer holds (``next`` continues: every row is reachable)
PAGE = 2000
# stored rows one SQLite statement reads (one short autocommit read: the WAL rule)
CHUNK = 4000
FILE_PREFIX = "file:"
# the statuses ``list`` gives a relation for this reader (one definition)
OPEN, PARTIAL, REFUSED = "open", "open_with_withheld_columns", "refused"
ROW_META = ("@key", "@citation", "@first_captured", "@last_captured", "@missing_from_source_since",
            "@deleted_in_source", "@lineage", "@unit", "@withheld")
OPS = ("eq", "in", "prefix", "gte", "lte", "is_null")

DESCRIPTION = (
    "What each system holds, as captured: every table and column each connector read "
    "(Portal, FileMaker and Sage relations of the Portal reporting API, Business Central, "
    "Mission Control, ...), each row with when it was captured. {\"list\": true}: every "
    "relation, its system, rows, columns, capture time and what this person may read of it. "
    "{\"relation\": R, \"where\": [[column, op, value], ...], \"columns\": [...]}: its rows "
    "(op eq, in, prefix, gte, lte, is_null), a page at a time (pass next as after).")
INPUT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "list": {"type": "boolean"},
        "relation": {"type": "string"},
        "where": {"type": "array"},
        "columns": {"type": "array", "items": {"type": "string"}},
        "include_missing": {"type": "boolean"},
        "after": {"type": "string"},
    },
}
TOOL = {"name": TOOL_NAME, "description": DESCRIPTION, "inputSchema": INPUT_SCHEMA,
        "annotations": {"readOnlyHint": True}}


class Refused(Exception):
    """A read this reader may not make, or one that cannot be made (typed, said)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


# ---------------------------------------------------------------------------------- the door

CLASSES_FILE = Path(__file__).resolve().parent.parent / "ontology" / "source_classes.json"
BUSINESS, FULL_READERS, OWNER_ONLY = "business", "full_readers", "owner"
CLASS_NAMES = (BUSINESS, FULL_READERS, OWNER_ONLY)


def load_classes(path: Path | str = CLASSES_FILE) -> dict[str, Any]:
    """``ontology/source_classes.json`` checked (an unknown class or shape fails loudly: a
    door never runs on a misread classification)."""
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    if doc.get("format") != "plx-source-classes/v1":
        raise ValueError("source_classes: unknown format")
    entries = list((doc.get("relations") or {}).values()) + \
        list((doc.get("kinds") or {}).values()) + [doc.get("files") or {}]
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("class") not in CLASS_NAMES:
            raise ValueError(f"source_classes: an entry has no known class ({entry.get('class') if isinstance(entry, dict) else type(entry).__name__!r})")
        for name in ("row_markings", "not_money"):
            if not isinstance(entry.get(name, []), list):
                raise ValueError(f"source_classes: {name} is a list")
    return doc


def unclassified(state_dir: Path | str, classes: Optional[Mapping[str, Any]] = None,
                 bound: Optional[Callable[[str, str], bool]] = None) -> list[str]:
    """Every captured relation and capture-store kind under ``state_dir`` no ontology type
    binds and ``source_classes.json`` does not name (the ``source_classes`` alarm). Short
    reads only (one statement each)."""
    classes = classes if classes is not None else load_classes()
    bound = bound or _bound
    named, kinds = classes.get("relations") or {}, classes.get("kinds") or {}
    out: list[str] = []
    for store, path in capture_stores(Path(state_dir)):
        conn = _connect(path)
        try:
            tables = _tables(conn)
            if path.name == MIRROR.name:
                out += [r[0] for r in conn.execute("SELECT relation FROM relation_state")
                        if r[0] not in named and not bound(PORTAL, r[0])]
            elif _versioned(tables):
                out += [f"{store}/{r[0]}" for r in conn.execute(
                    "SELECT DISTINCT kind FROM versions") if f"{store}/{r[0]}" not in kinds]
        finally:
            conn.close()
    return sorted(out)


@dataclass
class Door:
    """One reader's door over raw captured rows, decided once per call.

    ``owner``: the owner (everything, unfiltered). ``full``: a full reader (every marking
    held; the people rule still applies). ``may_read(key)``: the read policy's audience
    decision. ``held``: the markings held. ``excluded``: the people rule's raw handles
    (without their ``@version``), or None when the set could not be read (then only the
    owner reads rows). ``classes``: ``source_classes.json``. ``bound(source, relation)``:
    whether an ontology type binds it (its records' classes and markings exist)."""

    owner: bool
    full: bool
    may_read: Callable[[str], bool]
    held: frozenset[str]
    excluded: Optional[frozenset[str]]
    classes: Mapping[str, Any] = field(default_factory=dict)
    state_dirs: tuple[str, ...] = ()
    bound: Callable[[str, str], bool] = field(default=lambda s, r: _bound(s, r))
    excluded_why: str = ""
    # whether every bound mirror relation's ``api:`` key is granted (``family_whole``)
    portal_whole: Optional[bool] = None

    def entry(self, relation: str) -> Optional[Mapping[str, Any]]:
        return (self.classes.get("relations") or {}).get(relation)

    def class_of(self, source: str, relation: str) -> tuple[Optional[str], str]:
        """(class, why): business for a bound relation, the file's for a named one, None
        for one neither (unclassified: full readers only)."""
        if self.bound(source, relation):
            return BUSINESS, "an ontology type binds it: read by its records' markings"
        got = self.entry(relation) if source == PORTAL else None
        if got is None:
            return None, ("not classified yet: full readers only until it is (the "
                          "source_classes alarm names it)")
        return got["class"], got.get("why") or ""

    def kind_class(self, name: str) -> tuple[Optional[str], str]:
        got = (self.classes.get("kinds") or {}).get(name)
        if got is None:
            return None, ("not classified yet: full readers only until it is (the "
                          "source_classes alarm names it)")
        return got["class"], got.get("why") or ""

    def kind_source(self, name: str) -> Optional[str]:
        """The ontology source a kind's rows are marked by (``bc``), else None (its rows
        carry no column markings: business without money columns)."""
        got = (self.classes.get("kinds") or {}).get(name) or {}
        return got.get("source")

    def gate(self, klass: Optional[str], why: str) -> Optional[str]:
        """Why this reader may not read a relation of ``klass``, or None."""
        if self.owner:
            return None
        if klass == OWNER_ONLY:
            return why + " (the owner's only)"
        if klass in (None, FULL_READERS) and not self.full:
            return why + (" (full readers only)" if klass else "")
        if self.excluded is None:
            return "the people rule could not be read: " + self.excluded_why
        return None

    def relation(self, source: str, relation: str, audience: str,
                 columns: Sequence[str] = ()) -> tuple[str, str]:
        """(status, why) of a whole mirror relation for this reader (``list``; ``columns``:
        its captured columns, each decided as a row's would be)."""
        if self.owner:
            return OPEN, "the owner reads everything"
        klass, why = self.class_of(source, relation)
        refused = self.gate(klass, why)
        if refused:
            return REFUSED, refused
        if self.full:
            return OPEN, "every marking held"
        if self.bound(source, relation):
            if not self.may_read(audience):
                return REFUSED, f"this person's access does not include {audience}"
        elif not self.portal_whole:
            return REFUSED, ("this person is not granted the whole Portal family, which "
                             "an unbound business relation is read under")
        marks = self._marks(source, relation)
        if not marks.row <= self.held:
            return REFUSED, ("its rows carry markings this person does not hold: "
                             + ", ".join(sorted(marks.row - self.held)))
        from ontology import raw_markings
        entry = None if self.bound(source, relation) else self.entry(relation)
        back = set((entry or {}).get("not_money") or ())
        hidden = sorted({c for c, m in marks.columns.items() if not m <= self.held} | {
            c for c in columns if c not in back and not raw_markings.column_markings(
                source, relation, c, None, self.state_dirs) <= self.held} - back)
        if hidden:
            return PARTIAL, "withheld from this person: " + ", ".join(hidden)
        return OPEN, "no marking withholds a column from this person"

    def _marks(self, source: str, relation: str) -> Any:
        from ontology import raw_markings
        found = raw_markings.relation_markings(source, relation, None, self.state_dirs)
        entry = None if self.bound(source, relation) else self.entry(relation)
        if entry and entry.get("row_markings"):
            from dataclasses import replace
            found = replace(found, row=found.row | frozenset(entry["row_markings"]))
        return found

    def row(self, source: str, relation: str, handle: str, row: Mapping[str, Any]
            ) -> tuple[Optional[dict[str, Any]], frozenset[str]]:
        """(the row as this reader may see it, its withheld columns); None: withheld whole.
        Call only for a relation ``relation`` let this reader read."""
        if self.owner:
            return dict(row), frozenset()
        if self.excluded is None or _stem(handle) in self.excluded:
            return None, frozenset()
        if self.full:
            return dict(row), frozenset()
        from ontology import raw_markings
        marks = self._marks(source, relation)
        if not marks.row <= self.held:
            return None, frozenset()
        shown, hidden = raw_markings.mark_row(source, relation, row, self.held, None,
                                              self.state_dirs)
        if shown is None:
            return None, frozenset()
        entry = None if self.bound(source, relation) else self.entry(relation)
        back = set((entry or {}).get("not_money") or ()) & set(hidden)
        if back:   # a quantity or label a money name rule withheld (classified not money)
            shown.update({c: row[c] for c in back})
            hidden = frozenset(hidden - back)
        return shown, hidden


def _stem(handle: str) -> str:
    return str(handle or "").split("@", 1)[0]


def _bound(source: str, relation: str) -> bool:
    from ontology import raw_markings
    return raw_markings.bound(source, relation)


def family_whole(may_read: Callable[[str], bool], state_dir: Path | str,
                 bound: Optional[Callable[[str, str], bool]] = None,
                 relations: Optional[Iterable[str]] = None) -> bool:
    """Whether every bound mirror relation's ``api:<relation>`` key is granted: the reader
    reads the Portal family whole (staff, business rule 11-17), under which an unbound business
    relation (it has no key of its own) is read. ``relations``: the mirror's relations as
    another copy lists them (``operating.pg.raw_sources``), else read from the mirror."""
    bound = bound or _bound
    if relations is not None:
        names = list(relations)
    else:
        path = Path(state_dir) / MIRROR
        if not path.is_file():
            return False
        conn = _connect(path)
        try:
            names = [r[0] for r in conn.execute("SELECT relation FROM relation_state")]
        finally:
            conn.close()
    keys = [f"api:{n}" for n in names if bound(PORTAL, n)]
    return bool(keys) and all(may_read(k) for k in keys)


def excluded_handles(dsn: Optional[str] = None) -> frozenset[str]:
    """The people rule's handles of raw rows (``api://`` and ``bc://``, without their
    ``@version``) from ``ontology.people_excluded_objects``, read on the Ask's standby when it
    is current (``standby_route``), else the primary. Raises when it cannot be read; a read
    the standby's replay cancelled is read again on a new session (``standby_route.survive``)."""
    from operating import standby_route
    from operating.pg import config, pool
    primary = dsn or config.dsn()
    where, _why = standby_route.route(primary)

    def read() -> list[Any]:
        conn = pool.connect(where, attach_keys=False)
        try:
            conn.execute("SET statement_timeout = '60s'")   # system protection only
            return conn.execute(
                "SELECT l1_handle FROM ontology.people_excluded_objects WHERE "
                "(l1_handle >= 'api://' AND l1_handle < 'api:/0') OR "
                "(l1_handle >= 'bc://' AND l1_handle < 'bc:/0')").fetchall()
        finally:
            conn.close()
    rows = standby_route.survive(read, what="the people rule's raw handles")
    return frozenset(_stem(r[0]) for r in rows)


def door_for(policy: Any, actor: Any, state_dir: Path | str, state_dirs: Iterable[str] = (),
             excluded: Optional[Callable[[], frozenset[str]]] = None,
             classes: Optional[Mapping[str, Any]] = None,
             relations: Optional[Iterable[str]] = None) -> Door:
    """The door of ``actor`` under ``policy`` (``ReadPolicy``) now. ``relations``: the
    mirror's relations as a copy of it lists them (``family_whole``)."""
    owner = bool(getattr(policy, "owner", False)) and bool(getattr(policy, "unrestricted", False))
    full = bool(getattr(policy, "unrestricted", False))
    found: Optional[frozenset[str]] = None
    why = ""
    if not owner:
        try:
            found = (excluded or excluded_handles)()
        except Exception as exc:  # noqa: BLE001 - said in every answer, never silent
            why = f"{type(exc).__name__}: {exc}"
            LOG.warning(json.dumps({"source_rows_people_rule_unread": why}))

    def may_read(key: str) -> bool:
        return bool(policy.may_read(actor, key))
    door = Door(owner=owner, full=full, may_read=may_read,
                held=frozenset(policy.held_markings(actor)), excluded=found,
                classes=classes if classes is not None else load_classes(),
                state_dirs=tuple(state_dirs), excluded_why=why)
    if not owner and not full:
        door.portal_whole = family_whole(may_read, state_dir, door.bound, relations)
    return door


# ---------------------------------------------------------------------------------- stores

def _connect(path: Path) -> sqlite3.Connection:
    """A read-only autocommit connection: every SELECT its own short read."""
    if not path.is_file():
        raise Refused("not_captured", f"{path.name} is not held on this host")
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=30.0,
                           isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def capture_stores(state_dir: Path) -> list[tuple[str, Path]]:
    """(store name, SQLite file) of every capture store under ``state_dir``: each
    ``*-capture/capture.{sqlite,db}`` and the source mirror."""
    out: list[tuple[str, Path]] = []
    for folder in sorted(p for p in Path(state_dir).glob("*-capture") if p.is_dir()):
        for name in ("capture.sqlite", "capture.db"):
            if (folder / name).is_file():
                out.append((folder.name, folder / name))
                break
    mirror = Path(state_dir) / MIRROR
    if mirror.is_file():
        out.append(("case-runtime/source-mirror", mirror))
    return out


def _tables(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
        "ORDER BY name")]


def _versioned(tables: Sequence[str]) -> bool:
    """A generic capture store (``integrations.capture_store``): current versions by unit."""
    return "versions" in tables and "unit_acl" in tables


# ---------------------------------------------------------------------------------- filters

def check_where(where: Any) -> list[tuple[str, str, Any]]:
    """``where`` as (column, op, value) clauses; a malformed one is refused by name."""
    if where is None:
        return []
    if isinstance(where, (str, bytes)) or not isinstance(where, Sequence):
        raise Refused("invalid_where", "where is a list of [column, op, value]")
    out = []
    for clause in where:
        if isinstance(clause, (str, bytes)) or not isinstance(clause, Sequence) \
                or len(clause) != 3 or not isinstance(clause[0], str) or not clause[0]:
            raise Refused("invalid_where", "each where clause is [column, op, value]")
        column, op, value = clause
        if op not in OPS:
            raise Refused("invalid_where", f"op is one of {', '.join(OPS)}")
        if op == "is_null":
            value = True if value is None else value
            if not isinstance(value, bool):
                raise Refused("invalid_where", "is_null takes true or false")
        elif op == "in":
            if isinstance(value, (str, bytes)) or not isinstance(value, Sequence) or not value \
                    or any(isinstance(v, bool) or not isinstance(v, (str, int, float))
                           for v in value):
                raise Refused("invalid_where", "in takes a non-empty list of strings or numbers")
            value = list(value)
        elif op == "prefix":
            if not isinstance(value, str) or not value:
                raise Refused("invalid_where", "prefix takes a non-empty string")
        elif isinstance(value, bool) or not isinstance(value, (str, int, float)):
            raise Refused("invalid_where", f"{op} takes a string or number")
        out.append((column, op, value))
    return out


def _matches(row: Mapping[str, Any], clauses: Sequence[tuple[str, str, Any]]) -> bool:
    from integrations.source_mirror_query import _matches as one
    return all(one(row, c, op, v) for c, op, v in clauses)


def _prefilter(clauses: Sequence[tuple[str, str, Any]]) -> tuple[str, list[Any]]:
    """A SQLite condition over ``row_json`` every exact match satisfies (pushed down only
    where SQLite can bind it; the exact check decides every row)."""
    from integrations.source_mirror_query import _sql_prefilter
    parts, params = [], []
    for column, op, value in clauses:
        if '"' in column or (op == "in" and len(value) > 500):
            continue   # decided by the exact check alone
        clause, values = _sql_prefilter(column, op, value)
        parts.append(clause)
        params.extend(values)
    return (" AND ".join(parts) if parts else "1"), params


def _cursor(after: Any) -> Optional[list[Any]]:
    if after in (None, ""):
        return None
    try:
        got = json.loads(base64.urlsafe_b64decode(str(after).encode()).decode())
    except (ValueError, TypeError):
        raise Refused("invalid_after", "after is the next value of an earlier page") from None
    if not isinstance(got, list):
        raise Refused("invalid_after", "after is the next value of an earlier page")
    return got


def _encode(cursor: Sequence[Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(list(cursor)).encode()).decode()


# ---------------------------------------------------------------------------------- reads

class SourceRows:
    """The reads, over the capture stores under ``state_dir``, for one door at a time."""

    def __init__(self, state_dir: Path | str, *, chunk: int = CHUNK, page: int = PAGE) -> None:
        self.state_dir = Path(state_dir)
        self.chunk, self.page = int(chunk), int(page)

    # ---- list
    def catalog(self, door: Door) -> dict[str, Any]:
        relations: list[dict[str, Any]] = []
        unreadable: list[dict[str, Any]] = []
        for store, path in capture_stores(self.state_dir):
            try:
                conn = _connect(path)
            except (Refused, sqlite3.Error) as exc:
                unreadable.append({"store": store, "error": type(exc).__name__})
                continue
            try:
                tables = _tables(conn)
                if path.name == MIRROR.name:
                    relations += self._mirror_list(conn, door)
                elif _versioned(tables):
                    relations += self._versions_list(conn, store, door)
                relations += [self._file_entry(conn, store, t, door) for t in tables]
            except sqlite3.Error as exc:
                unreadable.append({"store": store, "error": f"{type(exc).__name__}: {exc}"})
                LOG.warning(json.dumps({"source_rows_list_failed": store,
                                        "error": type(exc).__name__}))
            finally:
                conn.close()
        refused = [r["relation"] for r in relations if r["access"] == REFUSED]
        return {"relations": relations, "count": len(relations),
                "refused_count": len(refused), "unreadable_stores": unreadable,
                "people_rule": ("applied" if door.excluded is not None else
                                ("owner" if door.owner else "unread: " + door.excluded_why)),
                "note": ("Relations marked refused are listed so you know they exist; this "
                         "person may not read their rows." if refused else None)}

    def _mirror_list(self, conn: sqlite3.Connection, door: Door) -> list[dict[str, Any]]:
        out = []
        for r in conn.execute(
                "SELECT relation, columns_json, key_columns_json, row_count, absent_count, "
                "last_refresh_at, last_full_traversal_at FROM relation_state ORDER BY relation"):
            status, why = door.relation(PORTAL, r["relation"], f"api:{r['relation']}",
                                        json.loads(r["columns_json"]))
            out.append({"relation": r["relation"], "system": "Portal reporting API "
                        "(source mirror)", "rows": r["row_count"],
                        "rows_missing_from_source": r["absent_count"],
                        "key": json.loads(r["key_columns_json"]),
                        "columns": json.loads(r["columns_json"]),
                        "captured_at": r["last_refresh_at"],
                        "last_full_read_at": r["last_full_traversal_at"],
                        "access": status, "why": why})
        return out

    def _versions_list(self, conn: sqlite3.Connection, store: str, door: Door
                       ) -> list[dict[str, Any]]:
        out = []
        for r in conn.execute(
                "SELECT kind, count(*) AS n, count(DISTINCT unit) AS units, "
                "max(last_seen_at) AS seen FROM versions WHERE superseded_at IS NULL "
                "GROUP BY kind ORDER BY kind"):
            name = f"{store}/{r['kind']}"
            klass, why = door.kind_class(name)
            refused = door.gate(klass, why)
            status, why = (REFUSED, refused) if refused else (
                OPEN, "the owner reads everything" if door.owner else
                why + "; each row by its unit's access" + (
                    " and its entity set's markings" if door.kind_source(name) else ""))
            sample = conn.execute(
                "SELECT payload FROM versions WHERE kind = ? AND superseded_at IS NULL "
                "LIMIT 1", (r["kind"],)).fetchone()
            columns: list[str] = []
            if sample is not None:
                try:
                    got = json.loads(sample[0]).get("row")
                    columns = sorted(got) if isinstance(got, dict) else []
                except (ValueError, AttributeError):
                    columns = []
            out.append({"relation": name, "system": store, "rows": r["n"],
                        "units": r["units"], "columns_of_one_row": columns,
                        "captured_at": r["seen"], "access": status, "why": why})
        return out

    @staticmethod
    def _file_entry(conn: sqlite3.Connection, store: str, table: str, door: Door
                    ) -> dict[str, Any]:
        columns = [c[1] for c in conn.execute(f'PRAGMA table_info("{table}")')]
        files = door.classes.get("files") or {}
        refused = door.gate(files.get("class"), files.get("why") or "")
        return {"relation": f"{FILE_PREFIX}{store}/{table}", "system": store,
                "columns": columns, "access": REFUSED if refused else OPEN,
                "why": refused or "the owner reads everything"}

    # ---- rows
    def rows(self, door: Door, relation: str, where: Any = None,
             columns: Optional[Sequence[str]] = None, include_missing: bool = False,
             after: Any = None) -> dict[str, Any]:
        if not isinstance(relation, str) or not relation.strip():
            raise Refused("invalid_relation", "relation names one relation of list")
        clauses = check_where(where)
        if columns is not None and (isinstance(columns, (str, bytes)) or any(
                not isinstance(c, str) for c in columns)):
            raise Refused("invalid_columns", "columns is a list of column names")
        cursor = _cursor(after)
        started = time.monotonic()
        if relation.startswith(FILE_PREFIX):
            got = self._file_rows(door, relation, clauses, cursor)
        elif "/" in relation:
            got = self._versions_rows(door, relation, clauses, cursor)
        else:
            got = self._mirror_rows(door, relation, clauses, cursor, include_missing)
        if columns:
            keep = set(columns) | set(ROW_META)
            got["rows"] = [{k: v for k, v in r.items() if k in keep} for r in got["rows"]]
        got.update(relation=relation, where=[list(c) for c in clauses],
                   returned=len(got["rows"]), seconds=round(time.monotonic() - started, 3))
        return got

    def _scan(self, conn: sqlite3.Connection, select: str, params: Sequence[Any],
              cursor: Optional[list[Any]], keyset: str, width: int,
              keep: Callable[[sqlite3.Row], Optional[dict[str, Any]]]
              ) -> tuple[list[dict[str, Any]], Optional[list[Any]], int, int]:
        """Read ``select`` (``@AFTER@`` its keyset condition ``keyset`` over the first
        ``width`` selected columns, ``@LIMIT@`` the chunk) chunk by chunk, each one
        autocommit statement drained at once, until ``page`` rows are kept or the relation
        ends. (rows, next cursor, rows read, rows withheld)."""
        out: list[dict[str, Any]] = []
        read = withheld = 0
        position = cursor
        while True:
            if position is None:
                sql, args = select.replace("@AFTER@", "1"), list(params)
            else:
                if len(position) != width:
                    raise Refused("invalid_after", "after is the next value of an earlier "
                                                   "page of this relation")
                sql = select.replace("@AFTER@", keyset)
                args = [*params, *_keyset_args(width, position)]
            sql = sql.replace("@LIMIT@", str(self.chunk))
            chunk = conn.execute(sql, args).fetchall()   # drained: the read ends here
            for i, record in enumerate(chunk):
                read += 1
                position = [record[k] for k in range(width)]
                got = keep(record)
                if got is None:
                    continue
                if got.get("@withheld_row"):
                    withheld += 1
                    continue
                out.append(got)
                if len(out) >= self.page:
                    more = i + 1 < len(chunk) or len(chunk) == self.chunk
                    return out, (position if more else None), read, withheld
            if len(chunk) < self.chunk:
                return out, None, read, withheld

    def _mirror_rows(self, door: Door, relation: str, clauses: Sequence[tuple[str, str, Any]],
                     cursor: Optional[list[Any]], include_missing: bool) -> dict[str, Any]:
        from integrations.source_mirror import make_citation
        status, why = door.relation(PORTAL, relation, f"api:{relation}")
        if status == REFUSED:
            raise Refused("refused", f"{relation}: {why}")
        conn = _connect(self.state_dir / MIRROR)
        try:
            state = conn.execute("SELECT last_refresh_at, row_count FROM relation_state "
                                 "WHERE relation = ?", (relation,)).fetchone()
            if state is None:
                raise Refused("unknown_relation", f"{relation} is not captured "
                                                  "(list names every relation)")
            meta = conn.execute("SELECT value FROM mirror_meta WHERE name = 'generation'"
                                ).fetchone()
            generation = meta[0] if meta is not None else None
            pre, pre_args = _prefilter(clauses)
            present = "" if include_missing else \
                " AND absent_since_capture IS NULL AND deleted_in_source IS NULL"
            select = ("SELECT key_json, run_index, CASE WHEN " + pre + " THEN row_json END "
                      "AS row_json, capture_id, first_seen_at, last_seen_at, "
                      "missing_from_source_since, deleted_in_source, lineage FROM row_current "
                      "WHERE relation = ? AND @AFTER@" + present +
                      " ORDER BY key_json, run_index LIMIT @LIMIT@")
            withheld_cols: set[str] = set()

            def keep(record: sqlite3.Row) -> Optional[dict[str, Any]]:
                if record["row_json"] is None:
                    return None
                row = json.loads(record["row_json"])
                key = json.loads(record["key_json"])
                handle = make_citation(relation, key, record["capture_id"], generation) \
                    if generation else make_citation(relation, key, record["capture_id"])
                shown, hidden = door.row(PORTAL, relation, handle, row)
                if shown is None:
                    return {"@withheld_row": True}
                if not _matches(shown, clauses):
                    return None
                withheld_cols.update(hidden)
                return {**shown, "@key": key, "@citation": handle,
                        "@first_captured": record["first_seen_at"],
                        "@last_captured": record["last_seen_at"],
                        "@missing_from_source_since": record["missing_from_source_since"],
                        "@deleted_in_source": record["deleted_in_source"],
                        "@lineage": record["lineage"], "@withheld": sorted(hidden)}
            rows, nxt, read, withheld = self._scan(
                conn, select, [*pre_args, relation], cursor,
                "(key_json, run_index) > (?, ?)", 2, keep)
        finally:
            conn.close()
        return {"system": "Portal reporting API (source mirror)", "captured_at":
                state["last_refresh_at"], "relation_rows": state["row_count"],
                "rows": rows, "read": read, "rows_withheld": withheld,
                "columns_withheld": sorted(withheld_cols), "access": status, "why": why,
                "next": _encode(nxt) if nxt is not None else None}

    def _store_path(self, store: str) -> Path:
        for name, path in capture_stores(self.state_dir):
            if name == store:
                return path
        raise Refused("unknown_relation", f"no capture store {store} on this host")

    def _versions_rows(self, door: Door, relation: str,
                       clauses: Sequence[tuple[str, str, Any]],
                       cursor: Optional[list[Any]]) -> dict[str, Any]:
        store, _, kind = relation.rpartition("/")
        klass, why = door.kind_class(relation)
        refused = door.gate(klass, why)
        if refused:
            raise Refused("refused", f"{relation}: {refused}")
        source = door.kind_source(relation)
        conn = _connect(self._store_path(store))
        try:
            if not _versioned(_tables(conn)):
                raise Refused("unknown_relation", f"{store} keeps no versions by unit")
            pre, pre_args = _prefilter(clauses)
            pre = pre.replace("row_json", "json_extract(payload, '$.row')")
            select = ("SELECT path, CASE WHEN " + pre + " THEN payload END AS payload, "
                      "unit, recorded_at, last_seen_at, missing_from_source_since, lineage "
                      "FROM versions WHERE kind = ? AND superseded_at IS NULL AND @AFTER@ "
                      "ORDER BY kind, path LIMIT @LIMIT@")
            withheld_cols: set[str] = set()

            def keep(record: sqlite3.Row) -> Optional[dict[str, Any]]:
                if record["payload"] is None:
                    return None
                payload = json.loads(record["payload"])
                row = payload.get("row") if isinstance(payload, dict) else None
                meta = payload.get("meta") if isinstance(payload, dict) else None
                if not isinstance(row, dict):
                    row = {"payload": payload}
                handle = str((meta or {}).get("live_citation") or "")
                if door.owner:
                    shown, hidden = dict(row), frozenset()
                elif not door.full and not door.may_read(record["unit"]):
                    return {"@withheld_row": True}
                elif source is not None:
                    entity = str((meta or {}).get("entity_set") or "")
                    if not entity or not door.bound(source, entity) or not handle:
                        return {"@withheld_row": True}   # no markings to read it by
                    shown, hidden = door.row(source, entity, handle, row)
                    if shown is None:
                        return {"@withheld_row": True}
                elif door.excluded is None or (handle and _stem(handle) in door.excluded):
                    return {"@withheld_row": True}
                else:
                    shown, hidden = dict(row), frozenset()
                if not _matches(shown, clauses):
                    return None
                withheld_cols.update(hidden)
                return {**shown, "@key": record["path"], "@unit": record["unit"],
                        "@citation": handle or None,
                        "@first_captured": record["recorded_at"],
                        "@last_captured": record["last_seen_at"],
                        "@missing_from_source_since": record["missing_from_source_since"],
                        "@lineage": record["lineage"], "@withheld": sorted(hidden)}
            rows, nxt, read, withheld = self._scan(
                conn, select, [*pre_args, kind], cursor, "path > ?", 1, keep)
        finally:
            conn.close()
        return {"system": store, "rows": rows, "read": read, "rows_withheld": withheld,
                "columns_withheld": sorted(withheld_cols),
                "next": _encode(nxt) if nxt is not None else None}

    def _file_rows(self, door: Door, relation: str, clauses: Sequence[tuple[str, str, Any]],
                   cursor: Optional[list[Any]]) -> dict[str, Any]:
        files = door.classes.get("files") or {}
        refused = door.gate(files.get("class"), files.get("why") or "")
        if refused:
            raise Refused("refused", f"{relation}: {refused}")
        store, _, table = relation[len(FILE_PREFIX):].rpartition("/")
        conn = _connect(self._store_path(store))
        try:
            if table not in _tables(conn):
                raise Refused("unknown_relation", f"{store} has no table {table}")
            select = (f'SELECT rowid AS "@rowid", * FROM "{table}" WHERE @AFTER@ '
                      'ORDER BY rowid LIMIT @LIMIT@')

            def keep(record: sqlite3.Row) -> Optional[dict[str, Any]]:
                row = {k: _cell(record[k]) for k in record.keys()}
                return row if _matches(row, clauses) else None
            try:
                rows, nxt, read, _ = self._scan(conn, select, [], cursor, "rowid > ?", 1,
                                                keep)
            except sqlite3.OperationalError as exc:
                raise Refused("unreadable", f"{relation}: {exc}") from None
        finally:
            conn.close()
        return {"system": store, "rows": rows, "read": read, "rows_withheld": 0,
                "columns_withheld": [], "next": _encode(nxt) if nxt is not None else None}


def _keyset_args(width: int, position: Sequence[Any]) -> list[Any]:
    """The parameters of a keyset condition over ``width`` key columns (a row value, which
    SQLite reads as one range of the key's index: an ``OR`` form scanned the relation from
    its start on every chunk)."""
    return list(position[:width])


def _cell(value: Any) -> Any:
    if isinstance(value, bytes):
        return {"bytes": len(value)}
    return value


# ---------------------------------------------------------------------------------- the tool

def call(rows: SourceRows, door: Door, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """One ``plx.source`` call (``INPUT_SCHEMA``); a refusal is an ``error`` said by name."""
    args = dict(arguments or {})
    unknown = sorted(set(args) - set(INPUT_SCHEMA["properties"]))
    try:
        if unknown:
            raise Refused("invalid_request", "unknown argument(s): " + ", ".join(unknown))
        if args.get("list"):
            if set(args) - {"list"}:
                raise Refused("invalid_request", "list goes alone")
            return rows.catalog(door)
        return rows.rows(door, args.get("relation"), args.get("where"), args.get("columns"),
                         bool(args.get("include_missing")), args.get("after"))
    except Refused as exc:
        return {"error": {"code": exc.code, "message": exc.message}}
    except sqlite3.Error as exc:
        LOG.warning(json.dumps({"source_rows_read_failed": type(exc).__name__}))
        return {"error": {"code": "unreadable", "message": f"{type(exc).__name__}: {exc}"}}


def register(table: dict[str, dict[str, Any]], tools: Any, runtime: Any) -> None:
    """``plx.source`` on a host tool table (internal: the workspace's broker calls it, as the
    session's person, under the policy the host set on ``tools`` for the call)."""
    from ontology import raw_markings
    state_dir = getattr(runtime, "state_dir", None)
    if TOOL_NAME in table:
        raise ValueError(f"tool already registered: {TOOL_NAME}")

    def handler(arguments: Any, actor: Any) -> dict[str, Any]:
        if state_dir is None:
            return {"error": {"code": "not_ready", "message": "this host reads no state"}}
        door = door_for(tools.policy, actor, state_dir, raw_markings.state_dirs_of(runtime))
        return call(SourceRows(state_dir), door, arguments if isinstance(arguments, Mapping)
                    else {})
    table[TOOL_NAME] = dict(TOOL, handler=handler)


__all__ = ["DESCRIPTION", "Door", "OPEN", "PARTIAL", "REFUSED", "Refused", "SourceRows",
           "TOOL", "TOOL_NAME", "TOOL_NAMES", "call", "capture_stores", "check_where",
           "door_for", "excluded_handles", "register"]
