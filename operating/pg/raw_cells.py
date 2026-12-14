"""The cells of the raw relational records (``Rel*`` types: one record per row of a source
system's own relation) a business-view build reads, taken from the source systems' own rows
(``operating.pg.raw_sources``: ``portal.*``, ``filemaker.*``, ``sage.*``) instead of their
copies in ``value_cells`` (owner 12-14: the ``Rel*`` copies, ~80 GB of ``value_cells``, go
once nothing reads them).

**What stays read from the store.** The records themselves: ``objects`` (id, binding,
audience), their current versions (handle, version markings, lineage) and ``value_sources``
(each statement's capture time and lineage), and the removal predicate. Only each cell
(value, number, field path, markings) is made from the raw row the record's id names
(``ontology.project.native_key_of``: the row's ``_key``), the projection's way
(``ontology.project.Projector._value``):

* the property's one source column of the binding (``path``), its copy's text exactly as
  served (``raw_sources.cell``: a string as is, anything else its JSON text; a text never
  parsed into an object: an object the source served reads as its served JSON text, not the
  store's canonical form, as ``operating.rel_values`` reads it), parsed by its declared
  parser (``project._parse``) and checked by its value type (``project._TYPE_CHECKS``); a parse or type problem is no cell, as the
  projection writes none (its gap);
* the field path ``row.<path>`` (``_Version.field``); ``value_num`` as the loader computes it
  for a numeric kind (``ontology_load._number``);
* the markings: the type's and the property's (``_prop_marks``) and the record's row marks,
  which ride its version's markings (``project._write_versions``: type marks | row marks),
  written as ``store.markings_text``.

**Citations.** A cell cites the record's current version (its handle), as the stored cell did,
unless the raw copy says which captured version its row is (a ``_capture`` meta column: the
mirror's capture id) and that is another one: then the cell cites the raw row's own handle
(``source_mirror.make_citation``: the row's source key and that capture, in the version's
mirror generation), never the older version's. The copies carry no ``_capture`` yet
(``raw_sources``, WP1's file): until they do, every cell cites its version, as ``operating.rel_values`` does, and the
build note says so.

**Freshness.** A raw copy holds the source's rows as of the relation's last refresh
(``raw_store.relations.source_refreshed_at``); a record whose statement the store recorded
after that is newer in the store than in the copy, and is read from its stored cells, counted
(``RawCells.newer``) and said; a copy whose refresh time is unknown is read for no record.
Every other record's cells come from the copy, which is then as new as the store or newer
(measured 12-14: stored copies weeks behind the source, e.g. paid Sage invoices still open).

**Which types.** A raw relational type: a type the schema generated (``origin_of_type``:
``generated``, one record per source row), never a curated one, with one binding of the
Portal reporting API over a mirror relation (``raw_sources.SYSTEMS``) that keeps every row
(no ``where`` / ``stands_for``, not ``ETL_REINSERTED``), whose raw copy the catalog
(``raw_store.relations``) lists keyed by the binding's key (a record's native key is then
its row's ``_key``) with every column it reads, whose every property reads one top-level column of it by a parser whose
text read is the parser's read of the served value (``TEXT_SAFE``), with no unit, currency,
tax basis, row test or placeholder rule and no JSON or money/quantity value
(``mapping``, ``RawCells.plan``). A curated type is read from ``value_cells`` as always; a
generated one that cannot be read raw is read from them too, and said: ``RawCells.why`` per type,
the build's ``rel_reads`` note per view, a log line.

**Permissions.** The build reads every cell, as it read every stored cell: the raw rows are
read as a full reader through the source systems' own door (``plx_sql_reader`` with the
whole-reader settings of ``raw_sources.reader_settings``), and every cell carries the
markings the store would have given it; the view's access columns are made from those as
before (``classify``).

Evidence: isolated-fixture (``operating/tests/test_raw_cells.py``); the row-for-row parity of
every view reading one of these types is measured on a Spark's standby by
``tools/raw_cells_parity.py``."""
from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Iterable, Mapping, Optional, Sequence

LOG = logging.getLogger("operating.pg.raw_cells")

# a type the schema generated (one record per source row): ``CompiledSchema.origin_of_type``
GENERATED = "generated"
NOT_RAW = "not a generated raw relational type"
# the raw copy's meta column holding the mirror capture id of a row (``make_citation``)
CAPTURE = "_capture"
# the parsers whose read of a value's served text (``raw_sources.cell``: a string as is,
# anything else its JSON) is their read of the value itself, for the value kinds below
TEXT_SAFE = frozenset({"as_is", "trim", "integer_text", "decimal_text", "iso_date",
                       "yyyymmdd_date", "iso_timestamp", "boolean_text", "identifier"})
# value types a cell is made for here (money, quantity and JSON need what a text read lacks:
# a unit, a currency, a tax basis, the served structure)
VALUE_TYPES = frozenset({"text", "integer", "decimal", "boolean", "date", "timestamp",
                         "enum", "identifier"})
SOURCE_KEYS = frozenset({"binding", "path", "parser", "naive_zone", "wall_clock_zone"})
PROP_KEYS = frozenset({"name", "value_type", "sources", "markings", "description",
                       "evidence", "enum_values", "identifier_kind", "identifies"})
BINDING_KEYS = frozenset({"id", "source", "relation", "key", "object_type", "evidence",
                          "lineage", "note", "marking_rules", "value_storage"})
# the whole-reader settings of the source systems' door (``raw_sources.reader_settings``
# for an owner): every row and cell of the relations named in ``plx.raw_read``
READER_ROLE = "plx_sql_reader"
BATCH = 20_000


@dataclass(frozen=True)
class Prop:
    name: str
    column: str
    parser: str
    value_type: str
    zone: Mapping[str, Any]
    marks: frozenset[str]      # the type's and the property's (``_prop_marks``)
    kind: Optional[str] = None   # an identifier's kind (``identifier_kind``)


@dataclass(frozen=True)
class RawType:
    type: str
    binding: str
    relation: str              # the mirror relation (``sage.gl_pjd``, ``public.x``)
    view: str                  # its view (``sage.gl_pjd``, ``portal.x``)
    props: Mapping[str, Prop]


def mapping(schema: Any, type_id: str) -> tuple[Optional[RawType], Optional[str]]:
    """(how ``type_id``'s cells are made from its raw rows, None) or (None, why they are not:
    then they are read from ``value_cells``)."""
    from ontology.project import ETL_REINSERTED
    from operating.pg import raw_sources
    if schema is None:
        return None, "no schema"
    origin = getattr(schema, "origin_of_type", None)
    if not isinstance(origin, Mapping):
        return None, NOT_RAW + " (the schema does not say which types it generated)"
    if origin.get(type_id) != GENERATED:
        return None, NOT_RAW
    t = (schema.object_types or {}).get(type_id)
    if t is None:
        return None, "type not in the schema"
    # the type's own bindings (a compiled schema and a ``SchemaView`` both list them there)
    bindings = [(b.get("id"), b) for b in t.get("bindings") or ()]
    if len(bindings) != 1:
        return None, f"{len(bindings)} bindings"
    bid, b = bindings[0]
    extra = sorted(set(b) - BINDING_KEYS)
    if extra:
        return None, f"binding {bid} declares {', '.join(extra)}"
    if b.get("source") != "portal_api":
        return None, f"source {b.get('source')} has no mirror relation"
    relation = str(b.get("relation") or "")
    mirror, dot, table = relation.partition(".")
    if not dot or mirror not in raw_sources.SYSTEMS or not table:
        return None, f"relation {relation!r} is no mirror relation"
    if relation in (ETL_REINSERTED.get("portal_api") or {}):
        return None, "its rows are collapsed by natural key (ETL_REINSERTED)"
    if any("from_lines" not in r and "when" not in r for r in b.get("marking_rules") or ()):
        return None, "a marking rule of another shape"
    tmarks = frozenset(t.get("markings") or ())
    props: dict[str, Prop] = {}
    for p in t.get("properties") or ():
        srcs = [s for s in p.get("sources") or () if s.get("binding") == bid]
        if not srcs:
            continue
        name = p["name"]
        if len(srcs) != 1:
            return None, f"{name}: {len(srcs)} sources"
        s = srcs[0]
        why = None
        if set(p) - PROP_KEYS:
            why = f"declares {', '.join(sorted(set(p) - PROP_KEYS))}"
        elif set(s) - SOURCE_KEYS:
            why = f"its source declares {', '.join(sorted(set(s) - SOURCE_KEYS))}"
        elif not isinstance(s.get("path"), str) or "." in s["path"] or not s["path"]:
            why = f"source path {s.get('path')!r} is no column"
        elif s.get("parser", "as_is") not in TEXT_SAFE:
            why = f"parser {s.get('parser')}"
        elif p.get("value_type") not in VALUE_TYPES:
            why = f"value type {p.get('value_type')}"
        if why is not None:
            return None, f"{name}: {why}"
        props[name] = Prop(name, s["path"], s.get("parser", "as_is"), p["value_type"],
                           {k: s[k] for k in ("naive_zone", "wall_clock_zone") if k in s},
                           tmarks | frozenset(p.get("markings") or ()),
                           p.get("identifier_kind"))
    view = f"{raw_sources.SYSTEMS[mirror]}.{table}"
    return RawType(type_id, bid, relation, view, props), None


def cell_of(prop: Prop, served: Optional[str], version_marks: str
            ) -> Optional[tuple[Optional[str], Optional[Decimal], str]]:
    """(value, value_num, markings) of ``prop``'s cell of a row whose column holds
    ``served`` (its text exactly as served, read as that text: never parsed into an object), on a version marked ``version_marks``; None when
    the projection writes no cell (a parse or type problem)."""
    from ontology import project
    from ontology.store import markings_text
    from operating.pg.ontology_load import NUMERIC, _number
    text, problem = project._parse(prop.parser, served, kind=prop.kind,
                                   normalizer=_normalizer() if prop.parser == "identifier"
                                   else None, zone=prop.zone)
    if problem is None and text is not None and prop.value_type in project._TYPE_CHECKS \
            and not project._TYPE_CHECKS[prop.value_type](text):
        problem = f"not_{prop.value_type}"
    if problem is not None:
        return None
    num = _number(text) if prop.value_type in NUMERIC else None
    try:
        row_marks = json.loads(version_marks or "[]")
    except ValueError:
        raise RawCellsError(f"version markings not a JSON list: {version_marks[:80]!r}") \
            from None
    return text, (Decimal(num) if num is not None else None), \
        markings_text(prop.marks | frozenset(row_marks))


def citation(m: "RawType", key: str, capture: Any, version_handle: str) -> str:
    """The handle a cell of ``m``'s raw row ``key`` cites: the record's version handle when the
    row is that version (``capture`` None: the copy does not say, or the version's capture),
    else the raw row's own (``source_mirror.make_citation`` in the version's generation)."""
    from integrations.source_mirror import citation_generation, make_citation, parse_citation
    if capture is None:
        return version_handle
    try:
        _rel, _canon, _key, held = parse_citation(version_handle)
        generation = citation_generation(version_handle)
    except ValueError:
        raise RawCellsError(f"{m.type}: a version handle that is no mirror citation: "
                            f"{str(version_handle)[:120]!r}") from None
    if int(capture) == int(held):
        return version_handle
    return make_citation(m.relation, json.loads(key), int(capture), generation)


_NORMALIZER: list[Any] = []


def _normalizer() -> Any:
    """The projection's identifier normalizer (``project._default_normalizer``), once."""
    if not _NORMALIZER:
        from ontology import project
        _NORMALIZER.append(project._default_normalizer())
    return _NORMALIZER[0]


def _instant(text: Any) -> Any:
    import datetime as dt
    if isinstance(text, dt.datetime):
        got = text
    else:
        got = dt.datetime.fromisoformat(str(text).strip().replace("Z", "+00:00"))
    return got if got.tzinfo else got.replace(tzinfo=dt.timezone.utc)


def after(recorded_at: Any, refreshed: Any) -> bool:
    """Whether a statement the store recorded at ``recorded_at`` is newer than a raw copy
    of the source as of ``refreshed`` (None: the copy's time is unknown, so every record is
    taken as newer: none is read from a copy of unknown age)."""
    if refreshed is None:
        return True
    try:
        return _instant(recorded_at) > _instant(refreshed)
    except (TypeError, ValueError):
        raise RawCellsError(f"a capture time that is no instant: {str(recorded_at)[:40]!r}") \
            from None


class RawCellsError(RuntimeError):
    """A raw read that cannot be made as the store's cells would be (never a silent gap)."""


class SeveralSources(RawCellsError):
    """A record version holding cells of several statement sources: which source held which
    cell only ``value_cells`` says, so the type is read stored (``RawCells.refuse``)."""


class RawCells:
    """One build's raw reads (``Reader.records``' ``Rel*`` cells): per type its mapping or
    why it has none, the raw rows of the columns asked, by ``_key``. ``dsn``: the store's
    (None: a store without raw copies, as in a SQLite test; every type is read stored)."""

    def __init__(self, dsn: Optional[str], schema: Any) -> None:
        self.dsn = dsn
        self.schema = schema
        self.why: dict[str, str] = {}             # type -> why read stored ("" = read raw)
        self._maps: dict[str, Optional[RawType]] = {}
        self._columns: dict[str, Optional[frozenset[str]]] = {}
        self._cat: Optional[dict[str, dict[str, Any]]] = None
        self.newer: dict[str, int] = {}          # type -> records newer in the store
        self.as_of: dict[str, Optional[str]] = {}   # type -> its raw copy's refresh
        self._lock = threading.Lock()

    def plan(self, type_id: str, props: Sequence[str]) -> Optional[RawType]:
        """The mapping to read ``type_id``'s ``props`` raw by, or None (read stored; said)."""
        with self._lock:
            if type_id not in self._maps:
                got, why = mapping(self.schema, type_id)
                if got is not None and self.dsn is None:
                    got, why = None, "no raw copies on this store connection"
                if got is not None:
                    entry = self._catalog().get(got.relation)
                    binding = next(b for b in self.schema.object_types[type_id]["bindings"])
                    if entry is None:
                        got, why = None, f"no raw copy of {got.relation}"
                    elif tuple(entry["key"]) != tuple(binding.get("key") or ()):
                        got, why = None, (f"the raw copy of {got.relation} is keyed by "
                                          f"{list(entry['key'])}, its records by "
                                          f"{list(binding.get('key') or ())}")
                    else:
                        missing = sorted({p.column for p in got.props.values()}
                                         - set(entry["columns"]))
                        if missing:
                            got, why = None, (f"the raw copy of {got.relation} lacks "
                                              f"{', '.join(missing[:5])}")
                self._maps[type_id] = got
                if why != NOT_RAW:   # a curated type is no raw read: nothing to say
                    if got is None:
                        LOG.warning("raw_cells: %s read from value_cells: %s", type_id, why)
                    self.why[type_id] = "" if got is not None else str(why)
            got = self._maps[type_id]
        if got is None:
            return None
        unknown = sorted(set(props) - set(got.props))
        if unknown:
            # a property the binding does not feed has no cell in the store either
            LOG.info("raw_cells: %s has no source column for %s", type_id, ", ".join(unknown))
        return got

    def _catalog(self) -> dict[str, dict[str, Any]]:
        """The raw copies (``raw_store.relations``): relation -> its key columns, columns and
        source refresh time; none when the store has no catalog (said by ``plan``)."""
        if self._cat is None:
            import psycopg
            try:
                with self._connect() as pg:
                    rows = pg.execute("SELECT relation, key_columns, columns, "
                                      "source_refreshed_at FROM raw_store.relations").fetchall()
            except psycopg.errors.UndefinedTable:
                LOG.warning("raw_cells: the store has no raw copies catalog (migration 0128)")
                rows = []
            self._cat = {r[0]: {"key": tuple(r[1] or ()), "columns": tuple(r[2] or ()),
                                "refreshed": r[3] or None} for r in rows}
        return self._cat

    def refreshed(self, m: RawType) -> Any:
        """When the source's rows the raw copy of ``m`` holds were read from the source (the
        mirror's refresh of the relation, ``raw_store.relations.source_refreshed_at``);
        None when the catalog does not say."""
        return (self._catalog().get(m.relation) or {}).get("refreshed")

    def captures(self, m: RawType) -> bool:
        """Whether ``m``'s raw copy says which captured version each row is (``CAPTURE``)."""
        return CAPTURE in (self._view_columns(m.view) or ())

    def note(self, type_id: str, refreshed: Any, newer: int) -> None:
        """Say how ``type_id``'s read went: raw, as of the copy's refresh, and how many
        records the store holds newer than the copy (read stored)."""
        with self._lock:
            self.why[type_id] = ""
            self.newer[type_id] = max(newer, self.newer.get(type_id, 0))
            self.as_of[type_id] = str(refreshed) if refreshed is not None else None
        if newer:
            LOG.warning("raw_cells: %s: %d records newer in the store than the raw copy of "
                        "%s (as of %s) read from value_cells", type_id, newer, type_id,
                        refreshed)

    def said(self, type_id: str) -> str:
        """The build note of ``type_id``'s read (``rel_reads``)."""
        why = self.why.get(type_id)
        if why:
            return why
        newer = self.newer.get(type_id, 0)
        m = self._maps.get(type_id)
        cites = ("" if m is not None and self.captures(m)
                 else "; cites versions: the copy has no capture ids")
        return (f"raw (copy as of {self.as_of.get(type_id)}"
                + (f"; {newer} records newer in the store read from value_cells" if newer
                   else "") + cites + ")")

    def refuse(self, type_id: str, why: str) -> None:
        """Read ``type_id`` stored from now on in this build, and say why."""
        with self._lock:
            self._maps[type_id] = None
            self.why[type_id] = why
        LOG.warning("raw_cells: %s read from value_cells: %s", type_id, why)

    def _connect(self) -> Any:
        import psycopg
        return psycopg.connect(self.dsn, autocommit=True,
                               application_name="business-views-raw-cells")

    def _view_columns(self, view: str) -> Optional[frozenset[str]]:
        if view in self._columns:
            return self._columns[view]
        schema_name, _, name = view.partition(".")
        with self._connect() as pg:
            rows = pg.execute(
                "SELECT a.attname FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = %s AND "
                "c.relname = %s AND a.attnum > 0 AND NOT a.attisdropped",
                (schema_name, name)).fetchall()
        got = frozenset(r[0] for r in rows) if rows else None
        self._columns[view] = got
        return got

    def rows(self, m: RawType, columns: Iterable[str]) -> dict[str, tuple[Any, ...]]:
        """``_key`` -> (its capture id or None, then the values of ``columns`` in that order)
        of every row of ``m``'s raw copy, read whole as a full reader in one read-only
        snapshot."""
        from psycopg import sql as S
        cols = [CAPTURE if self.captures(m) else None, *columns]
        out: dict[str, tuple[Any, ...]] = {}
        settings = {"plx.raw_read": json.dumps([m.relation]), "plx.raw_held": "[]",
                    "plx.raw_whole": "on", "plx.raw_owner": "on", "plx.raw_units": "[]"}
        schema_name, _, name = m.view.partition(".")
        query = S.SQL("SELECT v._key{} FROM {}.{} v").format(
            S.SQL("").join(S.SQL(", NULL") if c is None else
                           S.SQL(", v.{}").format(S.Identifier(c)) for c in cols),
            S.Identifier(schema_name), S.Identifier(name))
        with self._connect() as pg:
            with pg.transaction():
                pg.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                pg.execute(S.SQL("SET LOCAL ROLE {}").format(S.Identifier(READER_ROLE)))
                for k, v in settings.items():
                    pg.execute("SELECT set_config(%s, %s, true)", (k, v))
                with pg.cursor(name="raw_cells") as cur:
                    cur.itersize = BATCH
                    cur.execute(query)
                    for row in cur:
                        if row[0] is None:
                            raise RawCellsError(f"{m.view}: a row read without its _key")
                        out[row[0]] = tuple(row[1:])
        return out
